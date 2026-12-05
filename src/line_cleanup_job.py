"""LINE 清理排程：逾時事件改為 failed，並刪除超過保存期限的事件與每日用量。

用法（CLI，在 repo 根目錄；正式環境由 deploy/crontab.txt 以 youbike 使用者執行）::

    YOUBIKE_DATABASE_URL=postgresql:///youbike python src/line_cleanup_job.py expire
    YOUBIKE_DATABASE_URL=postgresql:///youbike python src/line_cleanup_job.py purge

- expire：received／processing 超過 5 分鐘的事件改為 failed（line_store.EXPIRE_OPEN；不重試）。
  排程每 5 分鐘一次。
- purge：先做一次 expire，再刪除終止狀態且 received_at 超過 7 天的事件，以及臺北日期早於
  「今天 − 30 天」的個人與全站每日用量（剛好 7 天、剛好 30 天前的那一天都保留）。排程每天一次。
- 必須以資料表擁有者（youbike）執行：API 角色 youbike_api 沒有 DELETE 權限（deploy/api-db-role.sql）。
- SQL 一律來自 line_store（契約 SQL 的唯一來源），本模組不另寫一份。

執行方式：

- 每一個資料步驟是一個獨立的短交易；某一步失敗時停止，不自動重試，前面已確認提交的步驟維持提交
  （每一步單獨重跑都安全）。
- 時間限制：連線 connect_timeout 10 秒；連線後以 set_config 設定 lock_timeout 5 秒、statement_timeout
  30 秒。這些都靠 libpq／PostgreSQL 執行，伺服器沒有回應時不一定有效；整體執行時間另由 crontab 外層的
  `timeout` 限制（見 deploy/README.md〈LINE 清理排程〉）。
- 每次執行輸出一行 JSON 到 stdout，只含步驟名稱、筆數與失敗資訊；失敗時只記例外類別與 SQLSTATE，
  不輸出例外訊息與 traceback（資料庫訊息可能帶出資料列內容或連線資訊）。
- 結束碼：成功 0、失敗 1、參數錯誤 2（argparse）。

失敗時的欄位（result = "failed"）：

- failed_step：connect（取得設定或建立連線）、configure（設定逾時）、expire、purge_events、
  purge_user_usage、purge_global_usage。
- commit_state（只有資料步驟才有）：
  - not_committed：失敗發生在 COMMIT 之前（BEGIN 或 SQL 執行），這一步沒有送出 COMMIT，不會生效。
  - unknown：SQL 已執行、失敗發生在 COMMIT 階段（例如連線中斷），無法確定伺服器是否已提交；
    不宣稱已提交或已回滾，重跑即可（條件式 UPDATE／DELETE）。
- 筆數欄位（expired、events_deleted、user_usage_deleted、global_usage_deleted）只記 COMMIT 已確認成功的步驟；
  失敗的步驟與之後沒有執行的步驟都不寫筆數。

除了 CLI 入口 main() 之外，本模組不讀取目前時間：「現在」由呼叫端傳入，方便測試臺北日期的邊界。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
from datetime import datetime, timezone

import psycopg

from line_store import (
    EVENT_RETENTION_DAYS,
    EXPIRE_OPEN,
    PURGE_EVENTS,
    PURGE_GLOBAL_USAGE,
    PURGE_USER_USAGE,
    usage_cutoff,
)

DATABASE_URL_ENV = "YOUBIKE_DATABASE_URL"

TASK_EXPIRE = "expire"
TASK_PURGE = "purge"
TASKS = (TASK_EXPIRE, TASK_PURGE)

RESULT_OK = "ok"
RESULT_FAILED = "failed"

STEP_CONNECT = "connect"
STEP_CONFIGURE = "configure"
STEP_EXPIRE = "expire"
STEP_PURGE_EVENTS = "purge_events"
STEP_PURGE_USER_USAGE = "purge_user_usage"
STEP_PURGE_GLOBAL_USAGE = "purge_global_usage"

COMMIT_NOT_COMMITTED = "not_committed"
COMMIT_UNKNOWN = "unknown"

# 正式環境是本機 Unix socket，10 秒內連不上就是異常；明確設定，不依賴 psycopg 版本的預設值。
CONNECT_TIMEOUT_S = 10
# 鎖等待與單一 SQL 的上限。逾時事件的 UPDATE 只掃部分索引、刪除走 received_at／主鍵，
# 正常情況遠低於這些值；超過就是異常（例如鎖被長時間占用），寧可失敗、等下一次排程。
LOCK_TIMEOUT_MS = 5_000
STATEMENT_TIMEOUT_MS = 30_000


class ConfigError(Exception):
    """執行設定不完整（例如沒有設定連線字串）。訊息由本模組產生，不含使用者資料，可以輸出。"""


def _steps(task: str, now: datetime) -> list[tuple[str, str, str, tuple]]:
    """(步驟名稱, 筆數欄位, SQL, 參數)。purge 一定先做 expire，讓卡住的舊事件也能在同一次被刪除。"""
    steps = [(STEP_EXPIRE, "expired", EXPIRE_OPEN, ())]
    if task == TASK_PURGE:
        cutoff = usage_cutoff(now)
        steps += [
            (
                STEP_PURGE_EVENTS,
                "events_deleted",
                PURGE_EVENTS,
                (EVENT_RETENTION_DAYS,),
            ),
            (STEP_PURGE_USER_USAGE, "user_usage_deleted", PURGE_USER_USAGE, (cutoff,)),
            (
                STEP_PURGE_GLOBAL_USAGE,
                "global_usage_deleted",
                PURGE_GLOBAL_USAGE,
                (cutoff,),
            ),
        ]
    return steps


def _new_report(task: str, now: datetime) -> dict:
    report: dict = {"task": task, "result": RESULT_OK}
    if task == TASK_PURGE:
        report["usage_cutoff"] = usage_cutoff(now).isoformat()
    return report


def run_cleanup(conn, task: str, now: datetime) -> dict:
    """在 conn（autocommit）上依序執行各步驟，回傳結果；執行中的例外都轉成 failed，不往外丟。"""
    if task not in TASKS:
        raise ValueError(f"未知的清理工作：{task!r}")
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now 必須是帶時區的 datetime")

    report = _new_report(task, now)
    step = STEP_CONFIGURE
    commit_state = None
    try:
        # 以參數化的 set_config 設定（is_local = false：整個連線有效），不組字串
        conn.execute(
            "SELECT set_config('lock_timeout', %s, false),"
            " set_config('statement_timeout', %s, false)",
            (f"{LOCK_TIMEOUT_MS}ms", f"{STATEMENT_TIMEOUT_MS}ms"),
        )
        for step, field, sql, params in _steps(task, now):
            commit_state = COMMIT_NOT_COMMITTED
            with conn.transaction():
                count = conn.execute(sql, params).rowcount
                # 區塊內已經沒有其他動作：之後的例外只可能來自離開區塊時的 COMMIT
                commit_state = COMMIT_UNKNOWN
            # 離開區塊沒有例外＝COMMIT 已確認成功，這時才記筆數
            commit_state = None
            report[field] = count
    except Exception as exc:  # noqa: BLE001 — 任何錯誤都轉成一行 failed 結果
        _mark_failed(report, exc, step, commit_state)
    return report


def _mark_failed(
    report: dict, exc: BaseException, step: str, commit_state: str | None = None
) -> None:
    report["result"] = RESULT_FAILED
    report["failed_step"] = step
    if commit_state is not None:
        report["commit_state"] = commit_state
    report["error"] = type(exc).__name__
    sqlstate = getattr(exc, "sqlstate", None)
    if sqlstate:
        report["sqlstate"] = sqlstate
    if isinstance(exc, ConfigError):
        report["detail"] = str(exc)


def format_report(report: dict) -> str:
    return json.dumps(report, ensure_ascii=False, separators=(",", ":"))


def _parse_args(argv) -> str:
    parser = argparse.ArgumentParser(description="LINE 事件逾時處理與保存期限清理")
    parser.add_argument(
        "task",
        choices=TASKS,
        help="expire：逾時事件改為 failed；purge：expire 後刪除超過保存期限的事件與每日用量",
    )
    return parser.parse_args(argv).task


def _connect():
    url = os.environ.get(DATABASE_URL_ENV)
    if not url:
        raise ConfigError(f"{DATABASE_URL_ENV} is not set")
    return psycopg.connect(url, autocommit=True, connect_timeout=CONNECT_TIMEOUT_S)


def main(argv=None, *, now=None, connect=None) -> int:
    """CLI 入口。now、connect 只供測試替換。"""
    task = _parse_args(argv)  # 參數錯誤時 argparse 以結束碼 2 結束
    if now is None:
        now = datetime.now(timezone.utc)

    try:
        conn = (connect or _connect)()
    except Exception as exc:  # noqa: BLE001 — 連不上也要留下一行 JSON 結果
        report = _new_report(task, now)
        _mark_failed(report, exc, STEP_CONNECT)
    else:
        try:
            report = run_cleanup(conn, task, now)
        finally:
            # 結果已經確定（每一步都已 COMMIT 或已記為失敗）；關閉失敗不改變結果
            with contextlib.suppress(Exception):
                conn.close()

    print(format_report(report))
    return 1 if report["result"] == RESULT_FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
