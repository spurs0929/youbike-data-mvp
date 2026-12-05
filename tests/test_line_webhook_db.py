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
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_line_webhook import (
    CONFIG,
    NOW,
    USER_HASH_KEY,
    SpyReply,
    WebhookModel,
    make_client,
    make_line_llm,
    outcomes,
    payload,
    post,
    text_event,
)

import app_main
from line_dispatch import BoundedDispatcher, InlineDispatcher
from line_llm import LlmGate
from line_store import PooledLineEventStore, taipei_date
from rate_limiter import InMemoryRateLimiter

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


class CountingInline(InlineDispatcher):
    """在請求內直接執行任務並計數；full=True 時一律拒絕。"""

    def __init__(self, full=False):
        super().__init__()
        self.full = full
        self.submitted = 0
        self.events = []

    def submit(self, task, on_cancel=None):
        self.submitted += 1
        if self.full:
            return False
        return super().submit(task, on_cancel)

    def close(self):
        self.events.append("dispatcher.close")
        super().close()

    def wait(self, timeout):
        self.events.append("dispatcher.wait")
        return super().wait(timeout)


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


def test_llm_quota_commits_before_model_and_replay_does_not_charge(schema):
    entered = threading.Event()
    release = threading.Event()
    event_id = ids("LLM", 1)[0]
    day = taipei_date(NOW)

    def usage():
        with psycopg.connect(DB_URL) as conn:
            conn.execute(f'SET search_path TO "{schema}"')
            return (
                conn.execute(
                    "SELECT llm_calls FROM line_global_daily_usage WHERE usage_date = %s",
                    (day,),
                ).fetchone(),
                conn.execute(
                    "SELECT llm_calls FROM line_user_daily_usage WHERE usage_date = %s",
                    (day,),
                ).fetchone(),
            )

    def before_answer():
        entered.set()
        assert release.wait(5)

    pool = make_pool(schema)
    try:
        model = WebhookModel(before_answer=before_answer)
        spy = SpyReply()
        client = make_client(
            reply=spy, store=PooledLineEventStore(pool), llm=make_line_llm(model)
        )
        event = text_event("測試查無站名", event_id=event_id)
        with ThreadPoolExecutor(max_workers=1) as executor:
            first = executor.submit(post, client, payload(event))
            try:
                assert entered.wait(5)
                assert usage() == ((1,), (1,))
                replay = {**event, "deliveryContext": {"isRedelivery": True}}
                assert post(client, payload(replay)).status_code == 200
                assert usage() == ((1,), (1,))
                assert len(model.calls) == 1
            finally:
                release.set()
            assert first.result(timeout=5).status_code == 200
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


@pytest.mark.parametrize("stubborn_model", [False, True], ids=["L2", "K3"])
def test_l2_k3_background_task_can_finish_during_or_after_drain(
    schema, monkeypatch, caplog, stubborn_model
):
    pool = make_pool(schema)
    release = threading.Event()
    entered = threading.Event()
    close_calls = []
    gate = LlmGate() if stubborn_model else None
    dispatcher = BoundedDispatcher()
    event_id = ids("DRAIN", 1)[0]
    original_router = app_main.create_line_router

    class Model:
        def create(self):
            entered.set()
            assert release.wait(timeout=10)

        def close(self):
            close_calls.append(threading.current_thread().daemon)

    model = Model() if stubborn_model else None

    def reply(_token, _text):
        if model is None:
            entered.set()
            assert release.wait(timeout=10)
        else:
            permit = gate.try_admit("test-user")
            try:
                with permit.model_call():
                    model.create()
            finally:
                permit.release()

    def router(*args, **kwargs):
        return original_router(*args, **kwargs, reply_func=reply)

    monkeypatch.setattr(app_main, "create_line_router", router)
    app = app_main.create_app_with_pool(
        pool,
        line_config=CONFIG,
        user_hash_key=USER_HASH_KEY,
        rate_limiter=InMemoryRateLimiter(limit=100),
        dispatcher=dispatcher,
        llm_gate=gate,
        llm_client=model,
    )
    original_wait = dispatcher.wait
    shutdown_counts = []

    def wait(timeout):
        assert not app.state.pool.stats().closing
        assert not pool.closed
        if model is None:
            release.set()
        remaining = original_wait(timeout if model is None else 0)
        shutdown_counts.append(remaining)
        if remaining == 0:
            assert status_of(schema, event_id) == "done"
        return remaining

    monkeypatch.setattr(dispatcher, "wait", wait)
    try:
        with TestClient(app) as client:
            assert (
                post(client, payload(text_event("說明", event_id=event_id))).status_code
                == 200
            )
            assert entered.wait(timeout=5)
            assert status_of(schema, event_id) == "processing"

        assert shutdown_counts == [int(stubborn_model)]
        assert pool.closed is not stubborn_model
        if stubborn_model:
            assert close_calls == [True]
            assert status_of(schema, event_id) == "processing"
            assert not app.state.pool.stats().closing
            assert (
                len(
                    [
                        record
                        for record in caplog.records
                        if record.name == "app_main"
                        and record.levelno == logging.WARNING
                    ]
                )
                == 1
            )
            release.set()
            assert original_wait(5) == 0
            assert gate.stats().active_calls == gate.stats().permits == 0
        assert status_of(schema, event_id) == "done"
        assert "PoolClosed" not in caplog.text
    finally:
        release.set()
        dispatcher.close()
        original_wait(5)
        pool.close()
