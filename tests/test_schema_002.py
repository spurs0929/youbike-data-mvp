"""LINE-2a：驗證 migrations/002_line_events_quota.sql 的資料表、約束、狀態轉移與額度扣除。

需要 PostgreSQL 測試資料庫（與 tests/test_schema.py 相同）：

    YOUBIKE_TEST_DATABASE_URL=postgresql://youbike_test@localhost:5432/youbike_test_db

- 未設定時，本檔所有測試自動 skip。
- 已設定但無法連線、或資料庫名稱不含 "test" 時，測試直接失敗。
- 密碼不寫在連線字串中，請用 PGPASSWORD 或 pgpass 檔提供。

隔離方式：每次執行建立隨機命名的 schema，依序套用 001、002，結束時只刪除這個 schema。
一般測試包在 transaction 中並於結束時回滾；併發測試需要已提交的資料，改用獨立連線，
每個測試使用不同的日期與使用者，結束時刪除自己寫入的列。

本檔的冪等插入、狀態轉移與額度扣除 SQL（INSERT_EVENT、TO_PROCESSING、FINISH、EXPIRE_OPEN、
take_quota）是設計文件第二節的契約，從 src/line_store.py 匯入，與 webhook 用的是同一份。
檔案最後一節另以 PooledLineEventStore（連線池＋預設唯讀交易）驗證 webhook 實際走的路徑。
"""

import os
import shutil
import subprocess
import threading
import time
import uuid
from datetime import date, timedelta
from pathlib import Path

import pytest

from line_store import (
    EXPIRE_OPEN,
    FINISH,
    INSERT_EVENT,
    TO_PROCESSING,
    PooledLineEventStore,
    QuotaExhausted,
    take_quota,
)
from repository import RepositoryUnavailableError

try:
    import psycopg
    from psycopg import errors
except ImportError:  # 未設定測試資料庫時允許不安裝；已設定時由 schema fixture 報錯
    psycopg = errors = None

DB_URL = os.environ.get("YOUBIKE_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not DB_URL, reason="未設定 YOUBIKE_TEST_DATABASE_URL，略過資料庫測試"
)

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"
MIGRATION_001 = MIGRATIONS / "001_init.sql"
MIGRATION_002 = MIGRATIONS / "002_line_events_quota.sql"
LINE_TABLES = {
    "line_webhook_events",
    "line_user_daily_usage",
    "line_global_daily_usage",
}
LINE_INDEXES = {"line_events_received_at_idx", "line_events_open_idx"}

ULID = "01H810YECXQQZ37VAXPF6H9E6T"  # LINE 文件範例的 webhookEventId（26 字元）
HASH_A = "a" * 64
HASH_B = "b" * 64

# 併發測試的等待上限：鎖等待最多 10 秒、單一敘述最多 15 秒、執行緒最多等 20 秒。
# 正常情況下每個測試在 1 秒內結束；超過代表死結或程式卡住，測試失敗而不是無限等待。
LOCK_TIMEOUT = "10s"
STATEMENT_TIMEOUT = "15s"
THREAD_JOIN_SECONDS = 20.0
WAIT_SECONDS = 10.0


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


def _require_test_database(conn):
    database = conn.execute("SELECT current_database()").fetchone()[0]
    if "test" not in database.lower():
        pytest.fail(
            f"拒絕在資料庫 {database!r} 執行測試：名稱必須包含 'test'，避免誤用正式資料庫"
        )


@pytest.fixture(scope="module")
def schema():
    """建立隨機命名的 schema，依序套用 001、002，結束時只刪除這個 schema。"""
    if psycopg is None:
        pytest.fail(
            "已設定 YOUBIKE_TEST_DATABASE_URL 但未安裝 psycopg，"
            "請執行 pip install -r requirements-dev.txt"
        )
    name = f"youbike_test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(DB_URL, autocommit=True) as conn:
        _require_test_database(conn)
        conn.execute(f'CREATE SCHEMA "{name}"')
        try:
            conn.execute(f'SET search_path TO "{name}"')
            conn.execute(MIGRATION_001.read_text(encoding="utf-8"))
            conn.execute(MIGRATION_002.read_text(encoding="utf-8"))
            yield name
        finally:
            conn.execute("ROLLBACK")
            conn.execute(f'DROP SCHEMA "{name}" CASCADE')


@pytest.fixture
def conn(schema):
    """每個測試一條連線、一個 transaction，結束時回滾。"""
    with psycopg.connect(DB_URL) as c:
        c.execute(f'SET search_path TO "{schema}"')
        yield c
        c.rollback()


@pytest.fixture
def connect(schema):
    """併發測試用：開立獨立連線（非 autocommit），設定逾時；結束時全部關閉。"""
    opened = []

    def _connect():
        c = psycopg.connect(DB_URL)
        c.execute(f'SET search_path TO "{schema}"')
        c.execute(f"SET lock_timeout = '{LOCK_TIMEOUT}'")
        c.execute(f"SET statement_timeout = '{STATEMENT_TIMEOUT}'")
        c.commit()
        opened.append(c)
        return c

    yield _connect
    for c in opened:
        c.rollback()
        c.close()


@pytest.fixture
def cleanup(schema):
    """記錄要刪除的資料（日期、事件 ID），測試結束時以獨立連線刪除已提交的列。"""
    days: list[date] = []
    event_ids: list[str] = []
    yield days, event_ids
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute(f'SET search_path TO "{schema}"')
        for day in days:
            c.execute("DELETE FROM line_user_daily_usage WHERE usage_date = %s", (day,))
            c.execute(
                "DELETE FROM line_global_daily_usage WHERE usage_date = %s", (day,)
            )
        for event_id in event_ids:
            c.execute(
                "DELETE FROM line_webhook_events WHERE webhook_event_id = %s",
                (event_id,),
            )


def rejects(conn, error, sql, params=None):
    """在 savepoint 中執行 SQL，確認被資料庫以指定錯誤拒絕。"""
    with pytest.raises(error), conn.transaction():
        conn.execute(sql, params)


def accepts(conn, sql, params=None):
    with conn.transaction():
        return conn.execute(sql, params)


def wait_for(predicate, timeout=WAIT_SECONDS, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def blocked_by(observer, waiter_pid, holder_pid) -> bool:
    """waiter 是否正在等 holder 持有的鎖（pg_blocking_pids）：證明兩個交易確實重疊。"""
    row = observer.execute(
        "SELECT %s = ANY(pg_blocking_pids(%s))", (holder_pid, waiter_pid)
    ).fetchone()
    return bool(row[0])


class Worker(threading.Thread):
    """在另一個執行緒執行 fn(conn)，保存回傳值或例外。"""

    def __init__(self, fn, conn):
        super().__init__(daemon=True)
        self.fn, self.conn = fn, conn
        self.result = self.error = None

    def run(self):
        try:
            self.result = self.fn(self.conn)
        except BaseException as exc:  # noqa: BLE001 — 交給主執行緒判斷
            self.error = exc

    def finish(self):
        self.join(THREAD_JOIN_SECONDS)
        assert not self.is_alive(), "執行緒未在時限內結束（可能死結或鎖等待未逾時）"
        if self.error is not None:
            raise self.error
        return self.result


# ---------------------------------------------------------------------------
# 輔助函式（契約 SQL 本身在 src/line_store.py）
# ---------------------------------------------------------------------------


def consume_quota(conn, day, user_hash, global_limit, user_limit):
    """併發測試用：在連線自己的交易中扣一次並提交（正式程式用 PooledLineEventStore.consume_quota）。

    成功回傳 ("ok", 全站, 個人)；額度已滿則回滾並回傳 (scope, None, None)。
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


def usage(conn, day, user_hash):
    g = conn.execute(
        "SELECT llm_calls FROM line_global_daily_usage WHERE usage_date = %s", (day,)
    ).fetchone()
    u = conn.execute(
        "SELECT llm_calls FROM line_user_daily_usage WHERE usage_date = %s AND user_hash = %s",
        (day, user_hash),
    ).fetchone()
    return (g[0] if g else None), (u[0] if u else None)


def add_event(conn, event_id=ULID, status=None, age_minutes=0.0):
    """新增事件；status 與 age_minutes 用來建立「已在某狀態停留一段時間」的列。"""
    conn.execute(INSERT_EVENT, (event_id, HASH_A, "message", False))
    if status is not None or age_minutes:
        conn.execute(
            "UPDATE line_webhook_events"
            " SET status = coalesce(%s, status),"
            "     received_at = now() - make_interval(secs => %s),"
            "     updated_at  = now() - make_interval(secs => %s)"
            " WHERE webhook_event_id = %s",
            (status, age_minutes * 60, age_minutes * 60, event_id),
        )


def status_of(conn, event_id=ULID):
    return conn.execute(
        "SELECT status FROM line_webhook_events WHERE webhook_event_id = %s",
        (event_id,),
    ).fetchone()[0]


# ---------------------------------------------------------------------------
# migration
# ---------------------------------------------------------------------------


def _tables_in(conn, schema_name):
    return {
        r[0]
        for r in conn.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = %s",
            (schema_name,),
        )
    }


def _indexes_in(conn, schema_name):
    return {
        r[0]
        for r in conn.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname = %s", (schema_name,)
        )
    }


def test_migration_002_creates_tables_and_indexes(conn, schema):
    assert LINE_TABLES <= _tables_in(conn, schema)
    assert LINE_INDEXES <= _indexes_in(conn, schema)
    predicate = conn.execute(
        "SELECT pg_get_expr(i.indpred, i.indrelid) FROM pg_index i"
        " JOIN pg_class c ON c.oid = i.indexrelid"
        " JOIN pg_namespace n ON n.oid = c.relnamespace"
        " WHERE c.relname = 'line_events_open_idx' AND n.nspname = %s",
        (schema,),
    ).fetchone()[0]
    assert "received" in predicate and "processing" in predicate


def test_tokens_used_columns_are_bigint_not_null_default_zero(conn, schema):
    rows = conn.execute(
        "SELECT table_name, data_type, is_nullable, column_default"
        " FROM information_schema.columns"
        " WHERE table_schema = %s AND column_name = 'tokens_used' ORDER BY table_name",
        (schema,),
    ).fetchall()
    assert rows == [
        ("line_global_daily_usage", "bigint", "NO", "0"),
        ("line_user_daily_usage", "bigint", "NO", "0"),
    ]


@pytest.fixture
def scratch_schema():
    """migration 失敗測試用：只套用 001 的獨立 schema，結束時刪除。"""
    name = f"youbike_test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(DB_URL, autocommit=True) as c:
        _require_test_database(c)
        c.execute(f'CREATE SCHEMA "{name}"')
        try:
            c.execute(f'SET search_path TO "{name}"')
            c.execute(MIGRATION_001.read_text(encoding="utf-8"))
            yield name
        finally:
            c.execute("ROLLBACK")
            c.execute(f'DROP SCHEMA "{name}" CASCADE')


def test_migration_002_failure_midway_leaves_no_partial_changes(scratch_schema):
    """最後一張表已存在 → 前兩張表、兩個索引都必須一起回滾。"""
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute(f'SET search_path TO "{scratch_schema}"')
        c.execute("CREATE TABLE line_global_daily_usage (marker integer)")
        before_tables = _tables_in(c, scratch_schema)
        before_indexes = _indexes_in(c, scratch_schema)
        with pytest.raises(errors.DuplicateTable):
            c.execute(MIGRATION_002.read_text(encoding="utf-8"))
        c.execute("ROLLBACK")
        assert _tables_in(c, scratch_schema) == before_tables
        assert _indexes_in(c, scratch_schema) == before_indexes
        assert "line_webhook_events" not in before_tables
        # 原本存在的同名表沒有被改動
        columns = [
            r[0]
            for r in c.execute(
                "SELECT column_name FROM information_schema.columns"
                " WHERE table_schema = %s AND table_name = 'line_global_daily_usage'",
                (scratch_schema,),
            )
        ]
        assert columns == ["marker"]


def test_migration_002_failure_via_psql_is_atomic(scratch_schema):
    """與正式環境相同的執行方式（psql -v ON_ERROR_STOP=1 -f）：非零結束、不留下部分變更。"""
    psql = shutil.which("psql")
    if psql is None:
        pytest.skip("找不到 psql")
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute(f'SET search_path TO "{scratch_schema}"')
        c.execute("CREATE TABLE line_global_daily_usage (marker integer)")
        before = _tables_in(c, scratch_schema)
    env = {**os.environ, "PGOPTIONS": f"-c search_path={scratch_schema}"}
    proc = subprocess.run(
        [
            psql,
            "-X",
            "-q",
            "-v",
            "ON_ERROR_STOP=1",
            "-d",
            DB_URL,
            "-f",
            str(MIGRATION_002),
        ],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode != 0
    assert "already exists" in proc.stderr
    with psycopg.connect(DB_URL, autocommit=True) as c:
        assert _tables_in(c, scratch_schema) == before


def test_migration_002_rerun_fails_without_changes(schema):
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute(f'SET search_path TO "{schema}"')
        before = _tables_in(c, schema)
        with pytest.raises(errors.DuplicateTable):
            c.execute(MIGRATION_002.read_text(encoding="utf-8"))
        c.execute("ROLLBACK")
        assert _tables_in(c, schema) == before


# ---------------------------------------------------------------------------
# line_webhook_events：約束
# ---------------------------------------------------------------------------


def test_event_defaults(conn):
    accepts(conn, INSERT_EVENT, (ULID, None, "follow", False))
    row = conn.execute(
        "SELECT user_hash, status, is_redelivery, received_at = updated_at"
        " FROM line_webhook_events WHERE webhook_event_id = %s",
        (ULID,),
    ).fetchone()
    assert row == (None, "received", False, True)


def test_event_id_is_unique_and_on_conflict_returns_nothing(conn):
    first = accepts(conn, INSERT_EVENT, (ULID, HASH_A, "message", False)).fetchone()
    assert first == (ULID,)
    # 重送（isRedelivery=true、內容相同）：ON CONFLICT DO NOTHING，不回傳任何列、原資料不變
    again = accepts(conn, INSERT_EVENT, (ULID, HASH_B, "message", True)).fetchone()
    assert again is None
    assert conn.execute(
        "SELECT user_hash, is_redelivery FROM line_webhook_events WHERE webhook_event_id = %s",
        (ULID,),
    ).fetchone() == (HASH_A, False)
    # 不加 ON CONFLICT 時由主鍵擋下
    rejects(
        conn,
        errors.UniqueViolation,
        "INSERT INTO line_webhook_events (webhook_event_id, event_type) VALUES (%s, 'message')",
        (ULID,),
    )


@pytest.mark.parametrize(
    "event_id, user_hash, event_type, error",
    [
        ("", HASH_A, "message", "CheckViolation"),
        ("   ", HASH_A, "message", "CheckViolation"),
        ("x" * 65, HASH_A, "message", "CheckViolation"),
        (None, HASH_A, "message", "NotNullViolation"),
        (ULID, "A" * 64, "message", "CheckViolation"),  # 必須小寫
        (ULID, "a" * 63, "message", "CheckViolation"),
        (ULID, "g" * 64, "message", "CheckViolation"),
        (ULID, HASH_A, "", "CheckViolation"),
        (ULID, HASH_A, "x" * 33, "CheckViolation"),
        (ULID, HASH_A, None, "NotNullViolation"),
    ],
)
def test_event_rejects_invalid_rows(conn, event_id, user_hash, event_type, error):
    rejects(
        conn,
        getattr(errors, error),
        "INSERT INTO line_webhook_events (webhook_event_id, user_hash, event_type)"
        " VALUES (%s, %s, %s)",
        (event_id, user_hash, event_type),
    )


def test_event_accepts_64_char_id(conn):
    accepts(conn, INSERT_EVENT, ("x" * 64, HASH_A, "message", False))


def test_event_rejects_unknown_status_and_time_order(conn):
    add_event(conn)
    rejects(
        conn,
        errors.CheckViolation,
        "UPDATE line_webhook_events SET status = 'retrying' WHERE webhook_event_id = %s",
        (ULID,),
    )
    rejects(
        conn,
        errors.CheckViolation,
        "UPDATE line_webhook_events SET updated_at = received_at - interval '1 second'"
        " WHERE webhook_event_id = %s",
        (ULID,),
    )


# ---------------------------------------------------------------------------
# line_webhook_events：條件式狀態轉移
# ---------------------------------------------------------------------------


def test_normal_flow_received_processing_done(conn):
    add_event(conn)
    assert conn.execute(TO_PROCESSING, (ULID,)).rowcount == 1
    assert conn.execute(FINISH, ("done", ULID)).rowcount == 1
    assert status_of(conn) == "done"


@pytest.mark.parametrize("terminal", ["done", "failed"])
@pytest.mark.parametrize("late", ["done", "failed"])
def test_terminal_status_is_never_overwritten(conn, terminal, late):
    add_event(conn, status=terminal)
    assert conn.execute(TO_PROCESSING, (ULID,)).rowcount == 0
    assert conn.execute(FINISH, (late, ULID)).rowcount == 0
    assert conn.execute(EXPIRE_OPEN).rowcount == 0
    assert status_of(conn) == terminal


def test_finish_requires_processing(conn):
    add_event(conn)  # received
    assert conn.execute(FINISH, ("done", ULID)).rowcount == 0
    assert status_of(conn) == "received"


def test_to_processing_only_once(conn):
    add_event(conn)
    assert conn.execute(TO_PROCESSING, (ULID,)).rowcount == 1
    assert conn.execute(TO_PROCESSING, (ULID,)).rowcount == 0


def test_expire_marks_stale_received_and_processing_as_failed(conn):
    add_event(conn, "01STALERECEIVED0000000000", "received", age_minutes=6)
    add_event(conn, "01STALEPROCESSING00000000", "processing", age_minutes=6)
    add_event(conn, "01FRESHPROCESSING00000000", "processing", age_minutes=1)
    add_event(conn, "01OLDDONE0000000000000000", "done", age_minutes=60)
    add_event(conn, "01OLDFAILED00000000000000", "failed", age_minutes=60)
    assert conn.execute(EXPIRE_OPEN).rowcount == 2
    assert status_of(conn, "01STALERECEIVED0000000000") == "failed"
    assert status_of(conn, "01STALEPROCESSING00000000") == "failed"
    assert status_of(conn, "01FRESHPROCESSING00000000") == "processing"
    assert status_of(conn, "01OLDDONE0000000000000000") == "done"
    assert status_of(conn, "01OLDFAILED00000000000000") == "failed"


def test_expire_boundary_is_strictly_more_than_five_minutes(conn):
    add_event(conn, "01EXACTLYFIVE000000000000", "processing", age_minutes=5)
    add_event(conn, "01FIVEPLUS000000000000000", "processing", age_minutes=5 + 1 / 60)
    assert conn.execute(EXPIRE_OPEN).rowcount == 1
    assert status_of(conn, "01EXACTLYFIVE000000000000") == "processing"
    assert status_of(conn, "01FIVEPLUS000000000000000") == "failed"


def test_expired_event_is_not_revived_by_late_finish(conn):
    """逾時被標成 failed 之後，原本的請求才完成：不能覆蓋成 done。"""
    add_event(conn, status="processing", age_minutes=6)
    conn.execute(EXPIRE_OPEN)
    assert conn.execute(FINISH, ("done", ULID)).rowcount == 0
    assert status_of(conn) == "failed"


# ---------------------------------------------------------------------------
# 每日用量：約束與預設值
# ---------------------------------------------------------------------------

DAY = date(2026, 12, 1)


def test_usage_defaults_are_zero(conn):
    accepts(
        conn, "INSERT INTO line_global_daily_usage (usage_date) VALUES (%s)", (DAY,)
    )
    accepts(
        conn,
        "INSERT INTO line_user_daily_usage (usage_date, user_hash) VALUES (%s, %s)",
        (DAY, HASH_A),
    )
    assert conn.execute(
        "SELECT llm_calls, tokens_used FROM line_global_daily_usage WHERE usage_date = %s",
        (DAY,),
    ).fetchone() == (0, 0)
    assert conn.execute(
        "SELECT llm_calls, tokens_used FROM line_user_daily_usage WHERE usage_date = %s",
        (DAY,),
    ).fetchone() == (0, 0)


@pytest.mark.parametrize("table", ["line_global_daily_usage", "line_user_daily_usage"])
@pytest.mark.parametrize(
    "column, value, error",
    [
        ("llm_calls", -1, "CheckViolation"),
        ("tokens_used", -1, "CheckViolation"),
        ("llm_calls", None, "NotNullViolation"),
        ("tokens_used", None, "NotNullViolation"),
    ],
)
def test_usage_rejects_negative_or_null(conn, table, column, value, error):
    accepts(
        conn,
        "INSERT INTO line_user_daily_usage (usage_date, user_hash) VALUES (%s, %s)",
        (DAY, HASH_A),
    )
    accepts(
        conn, "INSERT INTO line_global_daily_usage (usage_date) VALUES (%s)", (DAY,)
    )
    rejects(
        conn,
        getattr(errors, error),
        f"UPDATE {table} SET {column} = %s WHERE usage_date = %s",
        (value, DAY),
    )


@pytest.mark.parametrize("table", ["line_global_daily_usage", "line_user_daily_usage"])
def test_tokens_used_accepts_values_beyond_integer_range(conn, table):
    accepts(
        conn,
        "INSERT INTO line_user_daily_usage (usage_date, user_hash) VALUES (%s, %s)",
        (DAY, HASH_A),
    )
    accepts(
        conn, "INSERT INTO line_global_daily_usage (usage_date) VALUES (%s)", (DAY,)
    )
    big = 2**40  # 超過 integer 上限（約 21 億），bigint 可存
    accepts(
        conn, f"UPDATE {table} SET tokens_used = %s WHERE usage_date = %s", (big, DAY)
    )
    assert conn.execute(
        f"SELECT tokens_used FROM {table} WHERE usage_date = %s", (DAY,)
    ).fetchone() == (big,)


def test_user_usage_rejects_invalid_hash_and_duplicate(conn):
    rejects(
        conn,
        errors.CheckViolation,
        "INSERT INTO line_user_daily_usage (usage_date, user_hash) VALUES (%s, %s)",
        (DAY, "U" + "0" * 32),  # 原始 LINE userId 格式：不得存入
    )
    accepts(
        conn,
        "INSERT INTO line_user_daily_usage (usage_date, user_hash) VALUES (%s, %s)",
        (DAY, HASH_A),
    )
    rejects(
        conn,
        errors.UniqueViolation,
        "INSERT INTO line_user_daily_usage (usage_date, user_hash) VALUES (%s, %s)",
        (DAY, HASH_A),
    )


# ---------------------------------------------------------------------------
# 額度扣除：單一連線
# ---------------------------------------------------------------------------


def _consume_in_savepoint(conn, day, user_hash, global_limit, user_limit):
    """單一連線測試用：在 savepoint 內扣額度，已滿時只回滾這個 savepoint。"""
    try:
        with conn.transaction():
            return take_quota(conn, day, user_hash, global_limit, user_limit)
    except QuotaExhausted as exc:
        return exc.scope


def test_quota_counts_up_to_user_limit_then_rolls_back(conn):
    assert _consume_in_savepoint(conn, DAY, HASH_A, 100, 2) == (1, 1)
    assert _consume_in_savepoint(conn, DAY, HASH_A, 100, 2) == (2, 2)
    assert _consume_in_savepoint(conn, DAY, HASH_A, 100, 2) == "user"
    # 個人額度滿時，全站那一筆也一起回滾，不會只扣一邊
    assert usage(conn, DAY, HASH_A) == (2, 2)


def test_quota_global_limit_blocks_other_users_without_creating_rows(conn):
    assert _consume_in_savepoint(conn, DAY, HASH_A, 1, 1) == (1, 1)
    assert _consume_in_savepoint(conn, DAY, HASH_B, 1, 1) == "global"
    assert usage(conn, DAY, HASH_B) == (1, None)  # 全站已滿：B 的個人列也沒有建立


def test_quota_is_per_day(conn):
    assert _consume_in_savepoint(conn, DAY, HASH_A, 1, 1) == (1, 1)
    assert _consume_in_savepoint(conn, DAY, HASH_A, 1, 1) == "global"
    assert _consume_in_savepoint(conn, DAY + timedelta(days=1), HASH_A, 1, 1) == (1, 1)


# ---------------------------------------------------------------------------
# 併發：兩條獨立連線，以 pg_blocking_pids 確認交易確實重疊
# ---------------------------------------------------------------------------


def _unique_day(cleanup):
    """每個併發測試用不同日期，避免彼此或與其他測試共用全站那一列。"""
    days, _ = cleanup
    day = date(2030, 1, 1) + timedelta(days=uuid.uuid4().int % 3650)
    while day in days:
        day += timedelta(days=1)
    days.append(day)
    return day


def _seed(conn, day, global_calls, user_hash=None, user_calls=None):
    conn.execute(
        "INSERT INTO line_global_daily_usage (usage_date, llm_calls) VALUES (%s, %s)",
        (day, global_calls),
    )
    if user_hash is not None:
        conn.execute(
            "INSERT INTO line_user_daily_usage (usage_date, user_hash, llm_calls)"
            " VALUES (%s, %s, %s)",
            (day, user_hash, user_calls),
        )
    conn.commit()


def _race(connect, holder_fn, waiter_fn):
    """holder 先在交易中取得鎖但不提交；waiter 在另一執行緒開始，確認它被 holder 擋住後，
    holder 提交，再收 waiter 的結果。回傳 (holder 結果, waiter 結果)。"""
    holder, waiter, observer = connect(), connect(), connect()
    observer.autocommit = True
    holder_result = holder_fn(holder)  # 交易仍開著，持有鎖
    worker = Worker(waiter_fn, waiter)
    worker.start()
    assert wait_for(
        lambda: blocked_by(observer, waiter.info.backend_pid, holder.info.backend_pid)
    ), "waiter 沒有在等 holder 的鎖：兩個交易沒有重疊，測試無效"
    holder.commit()
    return holder_result, worker.finish()


def test_concurrent_last_user_quota_only_one_wins(connect, cleanup):
    """個人額度剩 1：兩個請求同時扣，只能有一個成功。"""
    day = _unique_day(cleanup)
    setup = connect()
    _seed(setup, day, global_calls=0, user_hash=HASH_A, user_calls=2)  # 上限 3，剩 1

    holder_result, waiter_result = _race(
        connect,
        lambda c: take_quota(c, day, HASH_A, global_limit=100, user_limit=3),
        lambda c: consume_quota(c, day, HASH_A, global_limit=100, user_limit=3),
    )
    assert holder_result == (1, 3)
    # waiter 等到全站那一列的鎖後才繼續：全站仍有額度，但個人已滿 → 整筆回滾
    assert waiter_result == ("user", None, None)
    assert usage(setup, day, HASH_A) == (1, 3)


def test_concurrent_last_global_quota_only_one_wins(connect, cleanup):
    """全站額度剩 1：兩個不同使用者同時扣，只能有一個成功，輸的一方不留下個人列。"""
    day = _unique_day(cleanup)
    setup = connect()
    _seed(setup, day, global_calls=4)  # 上限 5，剩 1

    holder_result, waiter_result = _race(
        connect,
        lambda c: take_quota(c, day, HASH_A, global_limit=5, user_limit=5),
        lambda c: consume_quota(c, day, HASH_B, global_limit=5, user_limit=5),
    )
    assert holder_result == (5, 1)
    assert waiter_result == ("global", None, None)
    assert usage(setup, day, HASH_A) == (5, 1)
    assert usage(setup, day, HASH_B) == (5, None)


def test_concurrent_first_use_of_the_day_creates_single_global_row(connect, cleanup):
    """當天第一次使用（兩邊都要建立全站列）：第二個 INSERT 等第一個交易結束，不會重複或出錯。"""
    day = _unique_day(cleanup)
    holder_result, waiter_result = _race(
        connect,
        lambda c: take_quota(c, day, HASH_A, global_limit=10, user_limit=10),
        lambda c: consume_quota(c, day, HASH_B, global_limit=10, user_limit=10),
    )
    assert holder_result == (1, 1)
    assert waiter_result == ("ok", 2, 1)
    check = connect()
    assert check.execute(
        "SELECT count(*), sum(llm_calls) FROM line_global_daily_usage WHERE usage_date = %s",
        (day,),
    ).fetchone() == (1, 2)


def test_concurrent_many_requests_never_exceed_limit(connect, cleanup):
    """壓力測試：6 條連線同時扣同一位使用者（上限 3），成功次數恰好等於上限。"""
    day = _unique_day(cleanup)
    barrier = threading.Barrier(6, timeout=WAIT_SECONDS)

    def attempt(c):
        barrier.wait()
        return consume_quota(c, day, HASH_A, global_limit=100, user_limit=3)[0]

    workers = [Worker(attempt, connect()) for _ in range(6)]
    for w in workers:
        w.start()
    results = sorted(w.finish() for w in workers)
    assert results == ["ok", "ok", "ok", "user", "user", "user"]
    assert usage(connect(), day, HASH_A) == (3, 3)


def test_concurrent_duplicate_event_insert_has_exactly_one_winner(connect, cleanup):
    """同一個 webhookEventId 同時插入：第二個等第一個提交後回傳 0 列（冪等）。"""
    _, event_ids = cleanup
    event_id = f"01RACE{uuid.uuid4().hex[:20].upper()}"
    event_ids.append(event_id)

    def insert(c):
        return c.execute(INSERT_EVENT, (event_id, HASH_A, "message", False)).fetchone()

    def insert_and_commit(c):
        row = insert(c)
        c.commit()
        return row

    holder_result, waiter_result = _race(connect, insert, insert_and_commit)
    assert holder_result == (event_id,)
    assert waiter_result is None
    check = connect()
    assert check.execute(
        "SELECT count(*) FROM line_webhook_events WHERE webhook_event_id = %s",
        (event_id,),
    ).fetchone() == (1,)


# ---------------------------------------------------------------------------
# PooledLineEventStore：webhook 實際走的路徑（連線池＋預設唯讀交易）
# ---------------------------------------------------------------------------


@pytest.fixture
def readonly_pool(schema):
    """模擬 youbike_api：連線預設唯讀交易（default_transaction_read_only = on）。

    max_size=1：每次都借到同一條連線，才能確認交易結束後連線的 read_only 已還原。
    """
    from psycopg_pool import ConnectionPool

    options = f"-c search_path={schema} -c default_transaction_read_only=on"
    pool = ConnectionPool(
        DB_URL,
        min_size=1,
        max_size=1,
        timeout=5,
        kwargs={"options": options},
        open=False,
    )
    pool.open(wait=True, timeout=10)
    try:
        yield pool
    finally:
        pool.close()


def _event_row(schema, event_id):
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute(f'SET search_path TO "{schema}"')
        return c.execute(
            "SELECT user_hash, event_type, is_redelivery, status"
            " FROM line_webhook_events WHERE webhook_event_id = %s",
            (event_id,),
        ).fetchone()


def _new_event_id(cleanup):
    _, event_ids = cleanup
    event_id = f"01POOL{uuid.uuid4().hex[:20].upper()}"
    event_ids.append(event_id)
    return event_id


def test_readonly_pool_rejects_plain_writes(readonly_pool, cleanup):
    """前提確認：沒有明確開讀寫交易時，寫入會被拒（read-only transaction）。"""
    event_id = _new_event_id(cleanup)
    with readonly_pool.connection() as c, pytest.raises(errors.ReadOnlySqlTransaction):
        c.execute(INSERT_EVENT, (event_id, HASH_A, "message", False))


def test_pooled_store_records_once_and_transitions(readonly_pool, schema, cleanup):
    store = PooledLineEventStore(readonly_pool)
    event_id = _new_event_id(cleanup)
    assert store.record(event_id, HASH_A, "message", True) is True
    assert _event_row(schema, event_id) == (HASH_A, "message", True, "received")
    # 重送：回傳 False，原資料不變
    assert store.record(event_id, HASH_B, "follow", False) is False
    assert _event_row(schema, event_id) == (HASH_A, "message", True, "received")

    assert store.mark_processing(event_id) is True
    assert store.mark_processing(event_id) is False
    assert store.finish(event_id, "done") is True
    assert store.finish(event_id, "failed") is False  # 終止狀態不被覆蓋
    assert _event_row(schema, event_id)[3] == "done"


def test_pooled_store_restores_read_only_default(readonly_pool, cleanup):
    """寫入後連線歸還連線池，下一個借用者看到的仍是預設的唯讀交易。"""
    store = PooledLineEventStore(readonly_pool)
    store.record(_new_event_id(cleanup), None, "follow", False)
    with readonly_pool.connection() as c:
        assert c.read_only is None
        assert c.execute("SHOW transaction_read_only").fetchone() == ("on",)


def test_pooled_store_expire_open(readonly_pool, schema, cleanup):
    store = PooledLineEventStore(readonly_pool)
    stale, fresh = _new_event_id(cleanup), _new_event_id(cleanup)
    store.record(stale, HASH_A, "message", False)
    store.record(fresh, HASH_A, "message", False)
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute(f'SET search_path TO "{schema}"')
        c.execute(
            "UPDATE line_webhook_events SET received_at = now() - interval '6 minutes',"
            " updated_at = now() - interval '6 minutes' WHERE webhook_event_id = %s",
            (stale,),
        )
    # 其他測試留下的逾時事件也可能被改到，所以只確認至少這一筆
    assert store.expire_open() >= 1
    assert _event_row(schema, stale)[3] == "failed"
    assert _event_row(schema, fresh)[3] == "received"


def test_pooled_store_rejects_non_terminal_finish_status(readonly_pool):
    with pytest.raises(ValueError):
        PooledLineEventStore(readonly_pool).finish("01ANY", "processing")


def test_pooled_store_closed_pool_is_unavailable(readonly_pool):
    readonly_pool.close()
    with pytest.raises(RepositoryUnavailableError):
        PooledLineEventStore(readonly_pool).record("01CLOSED", None, "follow", False)


def test_pooled_store_missing_table_is_not_reported_as_unavailable(schema):
    """002 尚未套用（或權限不足）不是「連不到資料庫」：照原樣丟出，webhook 回「查詢時發生錯誤」。"""
    from psycopg_pool import ConnectionPool

    with (
        ConnectionPool(
            DB_URL,
            min_size=1,
            max_size=1,
            kwargs={"options": "-c search_path=pg_catalog"},
            open=True,
        ) as pool,
        pytest.raises(errors.UndefinedTable),
    ):
        PooledLineEventStore(pool).record("01NOTABLE", None, "follow", False)


def test_pooled_store_connection_is_clean_after_constraint_violation(
    readonly_pool, cleanup
):
    """寫入違反約束（交易回滾）後，同一條連線歸還時仍是唯讀預設，下一次寫入正常。"""
    store = PooledLineEventStore(readonly_pool)
    with pytest.raises(errors.CheckViolation):
        store.record(
            _new_event_id(cleanup), "X", "message", False
        )  # user_hash 格式錯誤
    with readonly_pool.connection() as c:
        assert c.read_only is None
        assert c.execute("SHOW transaction_read_only").fetchone() == ("on",)
    assert store.record(_new_event_id(cleanup), HASH_A, "message", False) is True


def test_pooled_store_connection_is_clean_after_statement_timeout(
    readonly_pool, cleanup
):
    """交易中查詢逾時（QueryCanceled）後，同一條連線歸還時仍是唯讀預設，下一次寫入正常。"""
    store = PooledLineEventStore(readonly_pool)

    def slow(conn):
        conn.execute("SET LOCAL statement_timeout = '100ms'")
        conn.execute("SELECT pg_sleep(2)")

    with pytest.raises(errors.QueryCanceled):
        store._write(slow)
    with readonly_pool.connection() as c:
        assert c.read_only is None
        assert c.execute("SHOW transaction_read_only").fetchone() == ("on",)
        assert c.execute("SHOW statement_timeout").fetchone() != ("100ms",)
    assert store.record(_new_event_id(cleanup), HASH_A, "message", False) is True


# ---------------------------------------------------------------------------
# PooledLineEventStore.consume_quota：交易由 store 管理（webhook／LLM 用的介面）
# ---------------------------------------------------------------------------


def test_pooled_consume_quota_counts_and_rolls_back_both_sides(
    readonly_pool, schema, cleanup
):
    store = PooledLineEventStore(readonly_pool)
    day = _unique_day(cleanup)
    first = store.consume_quota(day, HASH_A, global_limit=100, user_limit=2)
    assert (first.status, first.global_calls, first.user_calls) == ("ok", 1, 1)
    assert first.allowed
    assert store.consume_quota(day, HASH_A, 100, 2).user_calls == 2
    exhausted = store.consume_quota(day, HASH_A, 100, 2)
    assert (exhausted.status, exhausted.global_calls, exhausted.user_calls) == (
        "user",
        None,
        None,
    )
    assert not exhausted.allowed
    # 個人已滿：全站那一筆一起回滾
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute(f'SET search_path TO "{schema}"')
        assert usage(c, day, HASH_A) == (2, 2)


def test_pooled_consume_quota_global_exhausted_creates_no_user_row(
    readonly_pool, schema, cleanup
):
    store = PooledLineEventStore(readonly_pool)
    day = _unique_day(cleanup)
    assert store.consume_quota(day, HASH_A, global_limit=1, user_limit=1).allowed
    assert store.consume_quota(day, HASH_B, 1, 1).status == "global"
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute(f'SET search_path TO "{schema}"')
        assert usage(c, day, HASH_B) == (1, None)
    # 額度不足的交易回滾後，連線仍是唯讀預設
    with readonly_pool.connection() as c:
        assert c.read_only is None
        assert c.execute("SHOW transaction_read_only").fetchone() == ("on",)


def test_pooled_consume_quota_concurrent_never_exceeds_limit(schema, cleanup):
    """6 個執行緒經由連線池（6 條連線、預設唯讀交易）同時扣同一位使用者，上限 3：恰好 3 次成功。"""
    from psycopg_pool import ConnectionPool

    day = _unique_day(cleanup)
    options = (
        f"-c search_path={schema} -c default_transaction_read_only=on"
        f" -c lock_timeout={LOCK_TIMEOUT} -c statement_timeout={STATEMENT_TIMEOUT}"
    )
    with ConnectionPool(
        DB_URL, min_size=6, max_size=6, timeout=10, kwargs={"options": options}
    ) as pool:
        pool.wait(timeout=10)
        store = PooledLineEventStore(pool)
        barrier = threading.Barrier(6, timeout=WAIT_SECONDS)

        def attempt(_):
            barrier.wait()
            return store.consume_quota(day, HASH_A, global_limit=100, user_limit=3)

        workers = [Worker(attempt, None) for _ in range(6)]
        for w in workers:
            w.start()
        results = [w.finish() for w in workers]
    assert sorted(r.status for r in results) == ["ok"] * 3 + ["user"] * 3
    assert sorted(r.user_calls for r in results if r.allowed) == [1, 2, 3]
    with psycopg.connect(DB_URL, autocommit=True) as c:
        c.execute(f'SET search_path TO "{schema}"')
        assert usage(c, day, HASH_A) == (3, 3)


INVALID_QUOTA_ARGS = [
    ("", 1, 1),
    (None, 1, 1),
    (HASH_A, -1, 1),
    (HASH_A, 1, -1),
    (HASH_A, float("nan"), 1),
    (HASH_A, float("inf"), 1),
    (HASH_A, 10**20, 1),
    (HASH_A, 1001, 1),
    (HASH_A, 2.0, 1),
    (HASH_A, True, 1),
    (HASH_A, 5, float("nan")),
    (HASH_A, 5, 6),
]


@pytest.mark.parametrize("user_hash, global_limit, user_limit", INVALID_QUOTA_ARGS)
def test_take_quota_invalid_arguments_leave_no_rows(
    conn, user_hash, global_limit, user_limit
):
    """真實 PostgreSQL：不合法的額度參數在執行 SQL 前就拒絕，資料表沒有任何變化。"""
    with pytest.raises(ValueError):
        take_quota(conn, DAY, user_hash, global_limit, user_limit)
    assert usage(conn, DAY, HASH_A) == (None, None)


def test_take_quota_invalid_arguments_keep_existing_counts(conn):
    assert _consume_in_savepoint(conn, DAY, HASH_A, 5, 5) == (1, 1)
    for global_limit in (float("nan"), float("inf"), 10**20):
        with pytest.raises(ValueError):
            take_quota(conn, DAY, HASH_A, global_limit, 5)
    assert usage(conn, DAY, HASH_A) == (1, 1)


@pytest.mark.parametrize("user_hash, global_limit, user_limit", INVALID_QUOTA_ARGS)
def test_pooled_consume_quota_rejects_invalid_arguments(
    readonly_pool, user_hash, global_limit, user_limit
):
    with pytest.raises(ValueError):
        PooledLineEventStore(readonly_pool).consume_quota(
            DAY, user_hash, global_limit, user_limit
        )
