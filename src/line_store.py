"""LINE Bot 的事件冪等、事件狀態與每日額度（LINE-2b；資料表見 migrations/002、docs/schema.md 第八節）。

本模組是設計文件第二節的契約 SQL 的唯一來源：webhook 與 tests/test_schema_002.py 都匯入這裡的常數，
不另寫一份。

- `LineEventStore`：webhook 依賴的介面（typing.Protocol）。
- `PooledLineEventStore`：正式環境；每個動作向連線池借一條連線，以 `BEGIN READ WRITE` 開一個短交易。
  `youbike_api` 角色預設唯讀交易（deploy/api-db-role.sql），寫入時必須明確開讀寫交易；
  交易結束後把連線的 read_only 還原為 None，歸還後其他查詢仍是預設的唯讀交易。
- `InMemoryLineEventStore`：測試用，不需要資料庫，狀態轉移規則與 SQL 相同。
- 每日額度：`take_quota(conn, …)` 在呼叫端的交易內原子扣除（固定先全站、再個人）；
  `LineEventStore.consume_quota(…)` 是給 webhook／LLM 用的完整一次扣除，交易由 store 統一管理：
  PostgreSQL 版以 `_write()` 包 `take_quota`，額度不足時 `QuotaExhausted` 讓交易回滾，在交易外轉成結果。
  不在 `conn.transaction()` 區塊內呼叫 commit()／rollback()（psycopg 不允許）。
  額度日期以 `taipei_date()` 計算（Asia/Taipei）。介面已完成，接進 LLM 路徑在 LLM 階段。
- 額度上限的驗證分兩層（只接受明確合法的值）：
  1. 設定層 `load_quota_limits(environ)`：環境變數必須是 1～6 位 ASCII 數字（`re.fullmatch`），
     解析後在 0～`QUOTA_LIMIT_MAX` 之間，且個人上限 ≤ 全站上限；任何一項不符合就回傳不可用
     （fail-closed：呼叫端不呼叫 LLM），不會退回預設值。
  2. 入口層 `_check_quota_args`：`take_quota` 與兩個 `consume_quota` 在取得連線、執行 SQL 之前都先檢查，
     上限必須是 int（不接受 bool、float），範圍與大小關係同上。
  `QUOTA_LIMIT_MAX` 是設定值的絕對上限（configuration ceiling），不是成本保證。

處理保證：at-most-once。每個 webhookEventId 最多處理一次（主鍵擋重送）；不保證 exactly-once，
也不保證每個事件都處理成功：程序在處理途中中斷、或狀態逾時改為 failed 的事件不會重試
（LINE 後台的 Webhook redelivery 也維持關閉）。

狀態：received → processing → done／failed。done、failed 為終止狀態，所有 UPDATE 都以
`WHERE … AND status = …` 條件式更新，晚到的寫入不會覆蓋終止狀態；影響 0 列時回傳 False，由呼叫端寫日誌。
重送一律由主鍵擋下（`record` 回傳 False），不會因為狀態是 failed 就重新處理。

錯誤：連不到資料庫 → RepositoryUnavailableError（與站點查詢相同，見 repository.run_on_pool）；
其他錯誤（例如 migration 002 尚未套用、權限不足）照原樣丟出。
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Protocol, runtime_checkable

from line_commands import TAIPEI
from repository import run_on_pool

# ---------------------------------------------------------------- 常數

MAX_EVENT_ID_LENGTH = 64  # 與 line_events_id_chk 相同（LINE 為 26 字元 ULID）
MAX_EVENT_TYPE_LENGTH = 32  # 與 line_events_type_chk 相同
OPEN_TIMEOUT = timedelta(
    minutes=5
)  # received／processing 超過這個時間 → failed（不重試）

# 每日 LLM 額度上限的絕對上限（configuration ceiling）：設定值超過它一律視為設定錯誤。
# 只限制「可以設定多大」，不代表實際成本安全；成本另由部署時的實際額度與供應商預算控制。
QUOTA_LIMIT_MAX = 1000
ENV_GLOBAL_LIMIT = "LLM_DAILY_GLOBAL_LIMIT"
ENV_USER_LIMIT = "LLM_DAILY_USER_LIMIT"
_LIMIT_TEXT_RE = re.compile(r"[0-9]{1,6}")  # 只接受 ASCII 數字；用 fullmatch，不用 ^…$

STATUS_RECEIVED = "received"
STATUS_PROCESSING = "processing"
STATUS_DONE = "done"
STATUS_FAILED = "failed"
TERMINAL_STATUSES = frozenset({STATUS_DONE, STATUS_FAILED})

# ---------------------------------------------------------------- 契約 SQL（設計文件第二節）

# 冪等：插入 0 列（沒有回傳列）代表重送
INSERT_EVENT = """
    INSERT INTO line_webhook_events (webhook_event_id, user_hash, event_type, is_redelivery)
    VALUES (%s, %s, %s, %s)
    ON CONFLICT (webhook_event_id) DO NOTHING
    RETURNING webhook_event_id
"""

# received → processing
TO_PROCESSING = """
    UPDATE line_webhook_events SET status = 'processing', updated_at = now()
     WHERE webhook_event_id = %s AND status = 'received'
"""

# processing → done／failed
FINISH = """
    UPDATE line_webhook_events SET status = %s, updated_at = now()
     WHERE webhook_event_id = %s AND status = 'processing'
"""

# received／processing 超過 5 分鐘 → failed（不重試）
EXPIRE_OPEN = """
    UPDATE line_webhook_events SET status = 'failed', updated_at = now()
     WHERE status IN ('received', 'processing')
       AND updated_at < now() - interval '5 minutes'
"""

# 保存期限（docs/schema.md 第八節）：事件 7 天、每日用量 30 天；由清理工作 src/line_cleanup_job.py
# 以資料表擁有者 youbike 執行（youbike_api 沒有 DELETE 權限）。
EVENT_RETENTION_DAYS = 7
USAGE_RETENTION_DAYS = 30

# 只刪終止狀態、received_at 超過 7 天的事件（剛好 7 天仍保留）。
# 尚未結束的事件不刪：清理工作會先執行 EXPIRE_OPEN，把逾時的改為 failed。
PURGE_EVENTS = """
    DELETE FROM line_webhook_events
     WHERE status IN ('done', 'failed')
       AND received_at < now() - make_interval(days => %s)
"""

# 每日用量：參數是 usage_cutoff() 算出的臺北日期，早於它的列刪除（該日期本身保留）
PURGE_USER_USAGE = "DELETE FROM line_user_daily_usage WHERE usage_date < %s"
PURGE_GLOBAL_USAGE = "DELETE FROM line_global_daily_usage WHERE usage_date < %s"

# 額度：固定先全站、再個人（插入與加鎖都依這個順序），任一邊已滿就整筆回滾
_GLOBAL_ENSURE = "INSERT INTO line_global_daily_usage (usage_date) VALUES (%s) ON CONFLICT DO NOTHING"
_GLOBAL_TAKE = """
    UPDATE line_global_daily_usage SET llm_calls = llm_calls + 1
     WHERE usage_date = %s AND llm_calls < %s
    RETURNING llm_calls
"""
_USER_ENSURE = (
    "INSERT INTO line_user_daily_usage (usage_date, user_hash) VALUES (%s, %s)"
    " ON CONFLICT DO NOTHING"
)
_USER_TAKE = """
    UPDATE line_user_daily_usage SET llm_calls = llm_calls + 1
     WHERE usage_date = %s AND user_hash = %s AND llm_calls < %s
    RETURNING llm_calls
"""


QUOTA_OK = "ok"
QUOTA_GLOBAL = "global"
QUOTA_USER = "user"


class QuotaExhausted(Exception):
    def __init__(self, scope: str):
        super().__init__(scope)
        self.scope = scope  # QUOTA_GLOBAL 或 QUOTA_USER


@dataclass(frozen=True)
class QuotaDecision:
    """一次額度扣除的結果。status 為 ok 時兩個計數是扣除後的值；額度已滿時兩者為 None、兩邊都沒有扣。"""

    status: str  # QUOTA_OK、QUOTA_GLOBAL（全站已滿）、QUOTA_USER（個人已滿）
    global_calls: int | None = None
    user_calls: int | None = None

    @property
    def allowed(self) -> bool:
        return self.status == QUOTA_OK


def taipei_date(now: datetime) -> date:
    """每日額度的日期（Asia/Taipei，設計定版第七節）。now 必須帶時區，避免把 UTC 誤當臺灣時間。"""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now 必須是帶時區的 datetime")
    return now.astimezone(TAIPEI).date()


def usage_cutoff(now: datetime) -> date:
    """每日用量的保留起點（臺北日期）：今天 − 30 天。早於它的列由清理工作刪除，這一天本身保留。"""
    return taipei_date(now) - timedelta(days=USAGE_RETENTION_DAYS)


def _is_valid_limit(value: object) -> bool:
    # type(...) is int：排除 bool（int 的子類別）與 float（含 NaN、Infinity）
    return type(value) is int and 0 <= value <= QUOTA_LIMIT_MAX


def _check_quota_args(user_hash: str, global_limit: int, user_limit: int) -> None:
    """額度參數的入口檢查：型別先於數值比較；不合法就丟 ValueError（訊息固定，不含參數值）。"""
    if not user_hash:
        raise ValueError("扣額度需要 user_hash（沒有 userId 的事件不呼叫 LLM）")
    if not (_is_valid_limit(global_limit) and _is_valid_limit(user_limit)):
        raise ValueError(f"額度上限必須是 0～{QUOTA_LIMIT_MAX} 的整數")
    if user_limit > global_limit:
        raise ValueError("個人額度上限不可大於全站額度上限")


@dataclass(frozen=True)
class QuotaLimits:
    global_limit: int
    user_limit: int


QUOTA_CONFIG_OK = "ok"
QUOTA_CONFIG_MISSING = "missing"
QUOTA_CONFIG_INVALID_FORMAT = "invalid_format"
QUOTA_CONFIG_OUT_OF_RANGE = "out_of_range"
QUOTA_CONFIG_USER_EXCEEDS_GLOBAL = "user_exceeds_global"


@dataclass(frozen=True)
class QuotaConfig:
    """設定解析結果。limits 為 None 代表不可用（fail-closed）；reason 是固定代碼，可以寫進日誌。"""

    limits: QuotaLimits | None
    reason: str

    @property
    def usable(self) -> bool:
        return self.limits is not None


def _parse_limit(text: object) -> tuple[int | None, str]:
    if text is None:
        return None, QUOTA_CONFIG_MISSING
    if not isinstance(text, str) or _LIMIT_TEXT_RE.fullmatch(text) is None:
        return None, QUOTA_CONFIG_INVALID_FORMAT
    value = int(text)
    if not _is_valid_limit(value):
        return None, QUOTA_CONFIG_OUT_OF_RANGE
    return value, QUOTA_CONFIG_OK


def load_quota_limits(environ: Mapping[str, str]) -> QuotaConfig:
    """從環境變數讀取每日 LLM 額度上限。任何問題都回傳不可用，不退回預設值（fail-closed）。"""
    global_limit, reason = _parse_limit(environ.get(ENV_GLOBAL_LIMIT))
    if global_limit is None:
        return QuotaConfig(None, reason)
    user_limit, reason = _parse_limit(environ.get(ENV_USER_LIMIT))
    if user_limit is None:
        return QuotaConfig(None, reason)
    if user_limit > global_limit:
        return QuotaConfig(None, QUOTA_CONFIG_USER_EXCEEDS_GLOBAL)
    return QuotaConfig(QuotaLimits(global_limit, user_limit), QUOTA_CONFIG_OK)


def take_quota(conn, day: date, user_hash: str, global_limit: int, user_limit: int):
    """在呼叫端已開啟的交易中扣額度；額度已滿時丟 QuotaExhausted（由呼叫端回滾）。
    參數不合法時，在執行任何 SQL 之前丟 ValueError。"""
    _check_quota_args(user_hash, global_limit, user_limit)
    conn.execute(_GLOBAL_ENSURE, (day,))
    row = conn.execute(_GLOBAL_TAKE, (day, global_limit)).fetchone()
    if row is None:
        raise QuotaExhausted("global")
    conn.execute(_USER_ENSURE, (day, user_hash))
    user_row = conn.execute(_USER_TAKE, (day, user_hash, user_limit)).fetchone()
    if user_row is None:
        raise QuotaExhausted("user")
    return row[0], user_row[0]


# ---------------------------------------------------------------- 介面


@runtime_checkable
class LineEventStore(Protocol):
    def record(
        self, event_id: str, user_hash: str | None, event_type: str, is_redelivery: bool
    ) -> bool:
        """新增事件（狀態 received）。新事件回傳 True；重送（主鍵已存在）回傳 False，原資料不變。"""
        ...

    def mark_processing(self, event_id: str) -> bool:
        """received → processing；不是 received 時回傳 False。"""
        ...

    def finish(self, event_id: str, status: str) -> bool:
        """processing → done／failed；不是 processing 時回傳 False（不覆蓋終止狀態）。"""
        ...

    def expire_open(self) -> int:
        """received／processing 超過 5 分鐘的事件改為 failed，回傳筆數（清理工作使用）。"""
        ...

    def consume_quota(
        self, day: date, user_hash: str, global_limit: int, user_limit: int
    ) -> QuotaDecision:
        """扣一次個人與全站額度（同一個交易，固定先全站、再個人）；任一邊已滿則兩邊都不扣。"""
        ...


def _check_finish_status(status: str) -> None:
    if status not in TERMINAL_STATUSES:
        raise ValueError(f"結束狀態只能是 done 或 failed：{status!r}")


# ---------------------------------------------------------------- PostgreSQL


class PooledLineEventStore:
    """以 psycopg_pool 連線池存取 line_webhook_events；每個動作一個短的讀寫交易。"""

    def __init__(self, pool):
        self._pool = pool

    def _write(self, action: Callable):
        def run(conn):
            # youbike_api 的 default_transaction_read_only = on：明確開 BEGIN READ WRITE。
            # 只對這一個交易生效；結束後還原，連線歸還後其他查詢仍是唯讀交易。
            conn.read_only = False
            try:
                with conn.transaction():
                    return action(conn)
            finally:
                if not (conn.broken or conn.closed):
                    conn.read_only = None

        return run_on_pool(self._pool, run)

    def record(
        self, event_id: str, user_hash: str | None, event_type: str, is_redelivery: bool
    ) -> bool:
        def action(conn):
            row = conn.execute(
                INSERT_EVENT, (event_id, user_hash, event_type, is_redelivery)
            ).fetchone()
            return row is not None

        return self._write(action)

    def mark_processing(self, event_id: str) -> bool:
        return self._write(
            lambda conn: conn.execute(TO_PROCESSING, (event_id,)).rowcount == 1
        )

    def finish(self, event_id: str, status: str) -> bool:
        _check_finish_status(status)
        return self._write(
            lambda conn: conn.execute(FINISH, (status, event_id)).rowcount == 1
        )

    def expire_open(self) -> int:
        return self._write(lambda conn: conn.execute(EXPIRE_OPEN).rowcount)

    def consume_quota(
        self, day: date, user_hash: str, global_limit: int, user_limit: int
    ) -> QuotaDecision:
        _check_quota_args(user_hash, global_limit, user_limit)
        try:
            # QuotaExhausted 從 transaction() 區塊丟出 → 整個交易回滾（兩邊都不扣），再在交易外轉成結果
            global_calls, user_calls = self._write(
                lambda conn: take_quota(conn, day, user_hash, global_limit, user_limit)
            )
        except QuotaExhausted as exc:
            return QuotaDecision(exc.scope)
        return QuotaDecision(QUOTA_OK, global_calls, user_calls)


# ---------------------------------------------------------------- 記憶體（測試用）


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class InMemoryLineEventStore:
    """測試用：規則與上面的 SQL 相同（主鍵冪等、條件式狀態轉移、5 分鐘逾時）。執行緒安全。"""

    def __init__(self, *, clock: Callable[[], datetime] = _utc_now):
        self._clock = clock
        self._lock = threading.Lock()
        self.events: dict[str, dict] = {}
        self.global_usage: dict[date, int] = {}
        self.user_usage: dict[tuple[date, str], int] = {}

    def record(
        self, event_id: str, user_hash: str | None, event_type: str, is_redelivery: bool
    ) -> bool:
        with self._lock:
            if event_id in self.events:
                return False
            now = self._clock()
            self.events[event_id] = {
                "user_hash": user_hash,
                "event_type": event_type,
                "is_redelivery": is_redelivery,
                "status": STATUS_RECEIVED,
                "received_at": now,
                "updated_at": now,
            }
            return True

    def _transition(self, event_id: str, expected: str, status: str) -> bool:
        with self._lock:
            row = self.events.get(event_id)
            if row is None or row["status"] != expected:
                return False
            row["status"] = status
            row["updated_at"] = self._clock()
            return True

    def mark_processing(self, event_id: str) -> bool:
        return self._transition(event_id, STATUS_RECEIVED, STATUS_PROCESSING)

    def finish(self, event_id: str, status: str) -> bool:
        _check_finish_status(status)
        return self._transition(event_id, STATUS_PROCESSING, status)

    def expire_open(self) -> int:
        with self._lock:
            now = self._clock()
            count = 0
            for row in self.events.values():
                if (
                    row["status"] in (STATUS_RECEIVED, STATUS_PROCESSING)
                    and row["updated_at"] < now - OPEN_TIMEOUT
                ):
                    row["status"] = STATUS_FAILED
                    row["updated_at"] = now
                    count += 1
            return count

    def consume_quota(
        self, day: date, user_hash: str, global_limit: int, user_limit: int
    ) -> QuotaDecision:
        _check_quota_args(user_hash, global_limit, user_limit)
        with self._lock:
            global_calls = self.global_usage.get(day, 0)
            if global_calls >= global_limit:
                return QuotaDecision(QUOTA_GLOBAL)
            user_calls = self.user_usage.get((day, user_hash), 0)
            if user_calls >= user_limit:
                return QuotaDecision(QUOTA_USER)
            self.global_usage[day] = global_calls + 1
            self.user_usage[(day, user_hash)] = user_calls + 1
            return QuotaDecision(QUOTA_OK, global_calls + 1, user_calls + 1)

    def status_of(self, event_id: str) -> str | None:
        with self._lock:
            row = self.events.get(event_id)
            return None if row is None else row["status"]
