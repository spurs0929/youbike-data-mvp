"""LINE Bot 的事件冪等、事件狀態與每日額度（LINE-2b；資料表見 migrations/002、docs/schema.md 第八節）。

本模組是設計文件第二節的契約 SQL 的唯一來源：webhook 與 tests/test_schema_002.py 都匯入這裡的常數，
不另寫一份。

- `LineEventStore`：webhook 依賴的介面（typing.Protocol）。
- `PooledLineEventStore`：正式環境；每個動作向連線池借一條連線，以 `BEGIN READ WRITE` 開一個短交易。
  `youbike_api` 角色預設唯讀交易（deploy/api-db-role.sql），寫入時必須明確開讀寫交易；
  交易結束後把連線的 read_only 還原為 None，歸還後其他查詢仍是預設的唯讀交易。
- `InMemoryLineEventStore`：測試用，不需要資料庫，狀態轉移規則與 SQL 相同。
- `take_quota`、`consume_quota`：個人／全站每日額度的原子扣除（固定先全站、再個人）。
  LINE-2b 只把 SQL 搬到這裡；接進 LLM 路徑在之後的步驟。

狀態：received → processing → done／failed。done、failed 為終止狀態，所有 UPDATE 都以
`WHERE … AND status = …` 條件式更新，晚到的寫入不會覆蓋終止狀態；影響 0 列時回傳 False，由呼叫端寫日誌。
重送一律由主鍵擋下（`record` 回傳 False），不會因為狀態是 failed 就重新處理。

錯誤：連不到資料庫 → RepositoryUnavailableError（與站點查詢相同，見 repository.run_on_pool）；
其他錯誤（例如 migration 002 尚未套用、權限不足）照原樣丟出。
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from typing import Protocol, runtime_checkable

from repository import run_on_pool

# ---------------------------------------------------------------- 常數

MAX_EVENT_ID_LENGTH = 64  # 與 line_events_id_chk 相同（LINE 為 26 字元 ULID）
MAX_EVENT_TYPE_LENGTH = 32  # 與 line_events_type_chk 相同
OPEN_TIMEOUT = timedelta(
    minutes=5
)  # received／processing 超過這個時間 → failed（不重試）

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


class QuotaExhausted(Exception):
    def __init__(self, scope: str):
        super().__init__(scope)
        self.scope = scope  # "global" 或 "user"


def take_quota(conn, day: date, user_hash: str, global_limit: int, user_limit: int):
    """在呼叫端已開啟的交易中扣額度；額度已滿時丟 QuotaExhausted（由呼叫端回滾）。"""
    conn.execute(_GLOBAL_ENSURE, (day,))
    row = conn.execute(_GLOBAL_TAKE, (day, global_limit)).fetchone()
    if row is None:
        raise QuotaExhausted("global")
    conn.execute(_USER_ENSURE, (day, user_hash))
    user_row = conn.execute(_USER_TAKE, (day, user_hash, user_limit)).fetchone()
    if user_row is None:
        raise QuotaExhausted("user")
    return row[0], user_row[0]


def consume_quota(conn, day: date, user_hash: str, global_limit: int, user_limit: int):
    """完整的一次扣除：成功提交並回傳 ("ok", 全站, 個人)；額度已滿則回滾並回傳 (scope, None, None)。

    conn 必須處於可寫入的交易狀態（以 youbike_api 連線時要先設 read_only = False）；
    接進 LLM 路徑時由 PooledLineEventStore 包裝（之後的步驟）。
    """
    try:
        global_calls, user_calls = take_quota(
            conn, day, user_hash, global_limit, user_limit
        )
    except QuotaExhausted as exc:
        conn.rollback()
        return exc.scope, None, None
    conn.commit()
    return "ok", global_calls, user_calls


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


# ---------------------------------------------------------------- 記憶體（測試用）


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class InMemoryLineEventStore:
    """測試用：規則與上面的 SQL 相同（主鍵冪等、條件式狀態轉移、5 分鐘逾時）。執行緒安全。"""

    def __init__(self, *, clock: Callable[[], datetime] = _utc_now):
        self._clock = clock
        self._lock = threading.Lock()
        self.events: dict[str, dict] = {}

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

    def status_of(self, event_id: str) -> str | None:
        with self._lock:
            row = self.events.get(event_id)
            return None if row is None else row["status"]
