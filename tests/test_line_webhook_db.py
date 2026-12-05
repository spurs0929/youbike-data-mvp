"""C2b-2a：以真實 PostgreSQL 驗證 webhook 回 200 前的冪等寫入與故障注入（fail closed）。

需要 PostgreSQL 測試資料庫（與 tests/test_schema_002.py 相同）：

    YOUBIKE_TEST_DATABASE_URL=postgresql://youbike_test@localhost:5432/youbike_test_db

未設定時本檔所有測試自動 skip。每次執行建立隨機命名的 schema，套用 001、002，結束時刪除。

驗證重點：
- 只有 record 與 mark_processing 都成功的事件才交給分派器、才可能呼叫 Reply API。
- 連線池耗盡、statement timeout 時：不分派、不回覆、同一請求後面的事件不再存取資料庫。
- 分派器滿載時，事件在資料庫裡改為 failed。
時間數字只是本機參考值（不是壓力測試）。
"""

import logging
import os
import threading
import time
import uuid
from pathlib import Path

import pytest
from test_line_webhook import (
    SpyReply,
    make_client,
    outcomes,
    payload,
    post,
    text_event,
)

from line_store import PooledLineEventStore

try:
    import psycopg
    from psycopg_pool import ConnectionPool
except ImportError:  # 未設定測試資料庫時允許不安裝；已設定時由 schema fixture 報錯
    psycopg = ConnectionPool = None

DB_URL = os.environ.get("YOUBIKE_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not DB_URL, reason="未設定 YOUBIKE_TEST_DATABASE_URL，略過資料庫測試"
)

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"


@pytest.fixture(scope="module")
def schema():
    if psycopg is None:
        pytest.fail("已設定 YOUBIKE_TEST_DATABASE_URL 但未安裝 psycopg／psycopg-pool")
    name = f"youbike_test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(DB_URL, autocommit=True) as conn:
        database = conn.execute("SELECT current_database()").fetchone()[0]
        if "test" not in database.lower():
            pytest.fail(f"拒絕在資料庫 {database!r} 執行測試：名稱必須包含 'test'")
        conn.execute(f'CREATE SCHEMA "{name}"')
        try:
            conn.execute(f'SET search_path TO "{name}"')
            conn.execute((MIGRATIONS / "001_init.sql").read_text(encoding="utf-8"))
            conn.execute(
                (MIGRATIONS / "002_line_events_quota.sql").read_text(encoding="utf-8")
            )
            yield name
        finally:
            conn.execute(f'DROP SCHEMA "{name}" CASCADE')


def make_pool(schema, *, max_size=2, timeout=5.0, statement_timeout_ms=5000):
    options = f"-c search_path={schema} -c statement_timeout={statement_timeout_ms}"
    pool = ConnectionPool(
        DB_URL,
        min_size=1,
        max_size=max_size,
        timeout=timeout,
        kwargs={"options": options},
        open=False,
    )
    pool.open(wait=True)
    return pool


def status_of(schema, event_id):
    with psycopg.connect(DB_URL) as conn:
        conn.execute(f'SET search_path TO "{schema}"')
        row = conn.execute(
            "SELECT status FROM line_webhook_events WHERE webhook_event_id = %s",
            (event_id,),
        ).fetchone()
    return None if row is None else row[0]


class CountingInline:
    """在請求內直接執行任務並計數；full=True 時一律拒絕。"""

    def __init__(self, full=False):
        self.full = full
        self.submitted = 0

    def submit(self, task, on_cancel=None):
        self.submitted += 1
        if self.full:
            return False
        task()
        return True

    def shutdown(self):
        pass


def ids(prefix, n):
    return [f"{prefix}{uuid.uuid4().hex[:10]}{i}" for i in range(n)]


def test_normal_event_is_done(schema):
    pool = make_pool(schema)
    try:
        spy = SpyReply()
        (event_id,) = ids("OK", 1)
        client = make_client(
            reply=spy, store=PooledLineEventStore(pool), dispatcher=CountingInline()
        )
        response = post(client, payload(text_event("說明", event_id=event_id)))
        assert response.status_code == 200
        assert len(spy.calls) == 1
        assert status_of(schema, event_id) == "done"
    finally:
        pool.close()


def test_full_dispatcher_marks_event_failed_in_database(schema, caplog):
    pool = make_pool(schema)
    try:
        spy = SpyReply()
        (event_id,) = ids("FULL", 1)
        client = make_client(
            reply=spy,
            store=PooledLineEventStore(pool),
            dispatcher=CountingInline(full=True),
        )
        with caplog.at_level(logging.INFO, logger="line_webhook"):
            post(client, payload(text_event("說明", event_id=event_id)))
        assert spy.calls == []
        assert status_of(schema, event_id) == "failed"
        assert outcomes(caplog) == [("dispatch_full", "none", event_id)]
    finally:
        pool.close()


def test_pool_exhaustion_fails_closed_and_waits_only_once(schema, caplog):
    # 唯一的連線被佔住：第一個事件借連線逾時（0.5 秒）後，其餘事件不再借連線
    pool = make_pool(schema, max_size=1, timeout=0.5)
    try:
        spy = SpyReply()
        dispatcher = CountingInline()
        event_ids = ids("POOL", 3)
        client = make_client(
            reply=spy, store=PooledLineEventStore(pool), dispatcher=dispatcher
        )
        events = [
            text_event("說明", reply_token=f"rt-{i}", event_id=event_id)
            for i, event_id in enumerate(event_ids)
        ]
        with pool.connection(), caplog.at_level(logging.INFO, logger="line_webhook"):
            begin = time.monotonic()
            response = post(client, payload(*events))
            elapsed = time.monotonic() - begin
        assert response.status_code == 200
        assert 0.4 <= elapsed < 1.2  # 只等一次 timeout，不是 3 次
        assert dispatcher.submitted == 0
        assert spy.calls == []
        assert [o[:2] for o in outcomes(caplog)] == [("store_unavailable", "none")] * 3
        assert all(status_of(schema, event_id) is None for event_id in event_ids)
    finally:
        pool.close()


def test_statement_timeout_fails_closed_without_leaking_sql_message(schema, caplog):
    # 另一個交易插入同一主鍵但不提交：webhook 的 INSERT … ON CONFLICT 等待鎖，被 statement_timeout 取消
    pool = make_pool(schema, statement_timeout_ms=300)
    blocker = psycopg.connect(DB_URL)
    try:
        blocker.execute(f'SET search_path TO "{schema}"')
        first, second = ids("STMT", 2)
        blocker.execute(
            "INSERT INTO line_webhook_events (webhook_event_id, event_type) VALUES (%s, 'message')",
            (first,),
        )
        spy = SpyReply()
        dispatcher = CountingInline()
        client = make_client(
            reply=spy, store=PooledLineEventStore(pool), dispatcher=dispatcher
        )
        with caplog.at_level(logging.INFO, logger="line_webhook"):
            begin = time.monotonic()
            response = post(
                client,
                payload(
                    text_event("說明", event_id=first),
                    text_event("說明", reply_token="rt-2", event_id=second),
                ),
            )
            elapsed = time.monotonic() - begin
        assert response.status_code == 200
        assert elapsed < 2.0
        assert dispatcher.submitted == 0
        assert spy.calls == []
        assert [o[0] for o in outcomes(caplog)] == ["store_error", "store_error"]
        assert "QueryCanceled" in caplog.text
        assert "canceling statement" not in caplog.text
        assert "statement timeout" not in caplog.text
        assert status_of(schema, second) is None  # 後面的事件沒有寫入
    finally:
        blocker.rollback()
        blocker.close()
        pool.close()


def test_new_webhook_is_accepted_while_background_task_is_stuck(schema):
    # 背景任務卡在 Reply API 時，新的請求仍很快回 200 並寫入 processing
    from line_dispatch import BoundedDispatcher

    pool = make_pool(schema, max_size=3)
    release = threading.Event()

    def stuck_reply(reply_token, text):
        assert release.wait(timeout=10)

    dispatcher = BoundedDispatcher(max_workers=2, max_in_flight=4, shutdown_wait_s=5)
    first, second = ids("BG", 2)
    try:
        client = make_client(
            reply=stuck_reply, store=PooledLineEventStore(pool), dispatcher=dispatcher
        )
        assert (
            post(client, payload(text_event("說明", event_id=first))).status_code == 200
        )
        begin = time.monotonic()
        response = post(client, payload(text_event("說明", event_id=second)))
        assert response.status_code == 200
        assert time.monotonic() - begin < 2.0
        assert status_of(schema, second) in ("processing", "done")
    finally:
        release.set()
        dispatcher.shutdown()
        pool.close()
    assert status_of(schema, first) == "done"
    assert status_of(schema, second) == "done"
