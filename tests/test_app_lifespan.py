"""Patch 2a 的 lifespan 順序、停止預算與資源關閉。"""

import importlib.metadata
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace
from urllib.request import urlopen

import httpx2
import pytest
from fastapi.testclient import TestClient
from test_api import FakePool, OrderedPool, RecordingDispatcher, unused_tcp_port
from test_line_webhook import (
    CONFIG,
    NOW,
    USER_HASH_KEY,
    SpyReply,
    payload,
    post,
    sign,
    text_event,
)
from test_llm_openai import FAKE_KEY, message_item, response_body

import app_main
import line_webhook
import llm_openai
from line_commands import LineCommandHandler, TextQueryKind, TextQueryResult
from line_dispatch import BoundedDispatcher, InlineDispatcher
from line_llm import AdmitRejection, LlmGate, _GatedModelClient
from line_store import InMemoryLineEventStore
from llm_guard import SAFE_REPLY
from llm_openai import OpenAiCallError, _create_openai_client
from rate_limiter import InMemoryRateLimiter
from repository import InMemoryStationRepository, TrackedPool

WAIT = 5


def warnings_from_lifespan(caplog):
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "app_main" and record.levelno == logging.WARNING
    ]


@pytest.mark.parametrize("busy", [False, True])
def test_l1_pool_closes_only_when_dispatcher_drains(monkeypatch, caplog, busy):
    pool = FakePool()
    dispatcher = BoundedDispatcher()
    entered = threading.Event()
    release = threading.Event()

    def task():
        entered.set()
        assert release.wait(WAIT)

    # 逾時分支立即取剩餘任務數，避免每次測試實際等 8 秒。
    if busy:
        real_wait = dispatcher.wait
        monkeypatch.setattr(dispatcher, "wait", lambda timeout: real_wait(0))
    app = app_main.create_app_with_pool(pool, dispatcher=dispatcher)
    try:
        with TestClient(app):
            if busy:
                assert dispatcher.submit(task)
                assert entered.wait(WAIT)
        assert pool.close_calls == int(not busy)
        assert app.state.pool.stats().closing is not busy
        assert len(warnings_from_lifespan(caplog)) == int(busy)
    finally:
        release.set()
        if busy:
            assert real_wait(WAIT) == 0


def test_w3_active_borrow_keeps_real_pool_open(caplog):
    pool = FakePool()
    app = app_main.create_app_with_pool(pool)
    tracked = app.state.pool

    # 在 lifespan 結束後才歸還，讓真實 TrackedPool.wait(1) 得到 1。
    with tracked.connection():
        with TestClient(app):
            pass
        assert tracked.stats().closing
        assert tracked.stats().borrowed == 1
        assert pool.close_calls == 0
        [warning] = warnings_from_lifespan(caplog)
        assert "借用=1" in warning
    assert tracked.stats().borrowed == 0


def test_c2_query_events_ready_and_state_share_tracked_pool(monkeypatch):
    real = FakePool()
    route_args = {}
    ready_checks = []
    route_factory = app_main.create_line_router
    app_factory = app_main.create_app
    connection = TrackedPool.connection

    def line_router(*args, **kwargs):
        route_args.update(kwargs)
        return route_factory(*args, **kwargs)

    def create_with_readiness(repository, *, readiness_check, lifespan):
        assert repository is readiness_check.__self__
        return app_factory(
            repository, readiness_check=readiness_check, lifespan=lifespan
        )

    @contextmanager
    def recording_connection(tracked):
        ready_checks.append(tracked)
        with connection(tracked) as conn:
            yield conn

    monkeypatch.setattr(app_main, "create_line_router", line_router)
    monkeypatch.setattr(app_main, "create_app", create_with_readiness)
    monkeypatch.setattr(TrackedPool, "connection", recording_connection)

    app = app_main.create_app_with_pool(real)
    tracked = app.state.pool
    assert isinstance(tracked, TrackedPool)
    assert route_args["repository"]._pool is tracked
    assert route_args["event_store"]._pool is tracked
    with TestClient(app) as http:
        assert http.get("/ready").status_code == 200
    assert ready_checks == [tracked]
    assert real.borrowed == real.returned == real.close_calls == 1


@pytest.mark.parametrize(
    "close_cost,gate_wait,join_budget,dispatch_wait",
    [
        (0.0, 1.0, 1.0, 6.0),
        (7.5, 0.5, 0.0, 0.0),
    ],
)
def test_c5_f3_stages_use_absolute_deadlines(
    monkeypatch, close_cost, gate_wait, join_budget, dispatch_wait
):
    events = []
    now = 100.0
    dispatcher = RecordingDispatcher(events)
    tracked_wait = TrackedPool.wait
    tracked_close = TrackedPool.close
    gate = LlmGate()
    gate_close = gate.close

    def close_gate():
        nonlocal now
        events.append("gate.close")
        now += close_cost
        gate_close()

    def wait_calls(timeout):
        nonlocal now
        assert gate.stats().closing
        events.append(("gate.wait_calls", timeout))
        now += timeout
        return 1  # 逾時仍須啟動 client close

    def wait_jobs(timeout):
        assert dispatcher.closed
        events.append(("dispatcher.wait", timeout))
        return 0

    def close_tracked(tracked):
        events.append("tracked.close")
        tracked_close(tracked)

    def wait_tracked(tracked, timeout):
        events.append(("tracked.wait", timeout))
        assert tracked.stats().closing
        return tracked_wait(tracked, timeout)

    class CloseThread:
        def __init__(self, *, target, name, daemon):
            assert daemon
            self.target = target

        def start(self):
            self.target()

        def join(self, timeout):
            nonlocal now
            events.append(("client.join", timeout))
            now += timeout

        def is_alive(self):
            return False

    monkeypatch.setattr(app_main, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(app_main, "threading", SimpleNamespace(Thread=CloseThread))
    monkeypatch.setattr(dispatcher, "wait", wait_jobs)
    monkeypatch.setattr(gate, "close", close_gate)
    monkeypatch.setattr(gate, "wait_calls", wait_calls)
    monkeypatch.setattr(TrackedPool, "close", close_tracked)
    monkeypatch.setattr(TrackedPool, "wait", wait_tracked)
    app = app_main.create_app_with_pool(
        OrderedPool(events),
        dispatcher=dispatcher,
        llm_gate=gate,
        llm_client=SimpleNamespace(close=lambda: events.append("client.close")),
    )

    with TestClient(app):
        pass

    assert events == [
        "gate.close",
        "dispatcher.close",
        ("gate.wait_calls", gate_wait),
        "client.close",
        ("client.join", join_budget),
        ("dispatcher.wait", dispatch_wait),
        "tracked.close",
        ("tracked.wait", 1.0),
        "pool.close",
    ]


def test_missing_llm_dependencies_in_production_close_pool(monkeypatch):
    pool = FakePool()

    def unexpected(*args, **kwargs):
        pytest.fail("LLM 設定缺失時不啟動 client close 執行緒")

    monkeypatch.setattr(app_main, "build_pool", lambda url: pool)
    monkeypatch.setattr(app_main, "_close_llm_client", unexpected)
    stop = app_main._stop_app

    def stop_without_llm(real, tracked, dispatcher, gate, client):
        assert gate is client is None
        stop(real, tracked, dispatcher, gate, client)

    monkeypatch.setattr(app_main, "_stop_app", stop_without_llm)
    with TestClient(
        app_main.create_production_app({"YOUBIKE_DATABASE_URL": "postgresql:///unused"})
    ):
        pass
    assert pool.close_calls == 1


def test_production_lifespan_closes_real_openai_client(monkeypatch):
    pool = FakePool()
    closed = []

    class Transport(httpx2.MockTransport):
        def close(self):
            closed.append(True)
            super().close()

    def no_network(request):
        pytest.fail("lifespan 不應呼叫 OpenAI")

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-FAKEkey" + "0123456789abcdef" * 3)
    setup = _create_openai_client(_transport=Transport(no_network))
    assert setup.client is not None
    monkeypatch.setattr(llm_openai, "create_openai_client", lambda: setup)
    monkeypatch.setattr(app_main, "build_pool", lambda url: pool)
    app = app_main.create_production_app(
        {
            "YOUBIKE_DATABASE_URL": "postgresql:///unused",
            "LINE_CHANNEL_SECRET": CONFIG.channel_secret,
            "LINE_CHANNEL_ACCESS_TOKEN": CONFIG.channel_access_token,
            "YOUBIKE_USER_HMAC_KEY": USER_HASH_KEY.hex(),
            "YOUBIKE_REDIS_URL": "unix:///tmp/fake-redis.sock",
            "LLM_DAILY_GLOBAL_LIMIT": "13",
            "LLM_DAILY_USER_LIMIT": "7",
        }
    )
    with TestClient(app):
        assert closed == []
    assert closed == [True]
    assert pool.close_calls == 1


def test_production_invalid_quota_disables_llm_without_logging_value(
    monkeypatch, caplog
):
    pool = FakePool()

    def unexpected():
        pytest.fail("額度不合法時不應建立 client")

    monkeypatch.setattr(app_main, "build_pool", lambda url: pool)
    monkeypatch.setattr(llm_openai, "create_openai_client", unexpected)
    with TestClient(
        app_main.create_production_app(
            {
                "YOUBIKE_DATABASE_URL": "postgresql:///unused",
                "LINE_CHANNEL_SECRET": CONFIG.channel_secret,
                "LINE_CHANNEL_ACCESS_TOKEN": CONFIG.channel_access_token,
                "YOUBIKE_USER_HMAC_KEY": USER_HASH_KEY.hex(),
                "YOUBIKE_REDIS_URL": "unix:///tmp/fake-redis.sock",
                "LLM_DAILY_GLOBAL_LIMIT": "malformed-test-value",
                "LLM_DAILY_USER_LIMIT": "5",
            }
        )
    ):
        pass
    assert "LLM disabled reason=invalid_format" in warnings_from_lifespan(caplog)
    assert "malformed-test-value" not in caplog.text
    assert pool.close_calls == 1


@pytest.fixture
def production_llm(monkeypatch):
    pool = FakePool()
    spy = SpyReply()
    requests = []
    clients = []
    gates = []
    reply = "請提供附近地標。"

    class Repository(InMemoryStationRepository):
        def ping(self):
            return True

    def send(request):
        requests.append(request)
        return httpx2.Response(200, json=response_body([message_item(reply)]))

    def create_model_client():
        setup = _create_openai_client(_transport=httpx2.MockTransport(send))
        assert setup.client is not None
        clients.append(setup.client)
        return setup

    def create_gate():
        gate = LlmGate()
        gates.append(gate)
        return gate

    store = InMemoryLineEventStore(clock=lambda: NOW)
    monkeypatch.setenv("OPENAI_API_KEY", FAKE_KEY)
    monkeypatch.setattr(llm_openai, "create_openai_client", create_model_client)
    monkeypatch.setattr(app_main, "build_pool", lambda url: pool)
    monkeypatch.setattr(
        app_main, "PooledStationRepository", lambda pool: Repository([])
    )
    monkeypatch.setattr(app_main, "PooledLineEventStore", lambda pool: store)
    monkeypatch.setattr(app_main, "build_redis_client", lambda url: object())
    monkeypatch.setattr(
        app_main, "RedisRateLimiter", lambda backend: InMemoryRateLimiter()
    )
    monkeypatch.setattr(app_main, "LlmGate", create_gate)
    monkeypatch.setattr(app_main, "BoundedDispatcher", InlineDispatcher)
    monkeypatch.setattr(line_webhook, "make_sdk_reply", lambda token: spy)
    environ = {
        "YOUBIKE_DATABASE_URL": "postgresql:///unused",
        "LINE_CHANNEL_SECRET": CONFIG.channel_secret,
        "LINE_CHANNEL_ACCESS_TOKEN": CONFIG.channel_access_token,
        "YOUBIKE_USER_HMAC_KEY": USER_HASH_KEY.hex(),
        "YOUBIKE_REDIS_URL": "unix:///tmp/fake-redis.sock",
        "LLM_DAILY_GLOBAL_LIMIT": "13",
        "LLM_DAILY_USER_LIMIT": "7",
    }
    return SimpleNamespace(
        environ=environ,
        requests=requests,
        clients=clients,
        gates=gates,
        spy=spy,
        reply=reply,
    )


def test_production_webhook_calls_sdk_and_closes_its_gate(production_llm, monkeypatch):
    setup = production_llm
    logger = logging.getLogger("line_llm")
    monkeypatch.setattr(logger, "level", logging.WARNING)
    monkeypatch.setattr(app_main, "new_canary", lambda: "k3m9x2q8w7z1p4t6r5y0")
    with TestClient(app_main.create_production_app(setup.environ)) as client:
        assert post(client, payload(text_event("陌生站"))).status_code == 200
        (request,) = setup.requests
        assert "k3m9x2q8w7z1p4t6r5y0" in json.loads(request.content)["instructions"]
        assert logger.level == logging.INFO
        assert setup.spy.calls == [("reply-token-1", setup.reply)]
        (gate,) = setup.gates
        assert not gate.stats().closing
    assert gate.stats().closing


@pytest.mark.parametrize(
    "setting",
    [
        "LINE_CHANNEL_SECRET",
        "LINE_CHANNEL_ACCESS_TOKEN",
        "YOUBIKE_USER_HMAC_KEY",
        "YOUBIKE_REDIS_URL",
    ],
)
def test_production_does_not_initialize_llm_when_line_unavailable(
    production_llm, setting
):
    setup = production_llm
    del setup.environ[setting]
    with TestClient(app_main.create_production_app(setup.environ)) as client:
        assert post(client, payload(text_event("陌生站"))).status_code == 503
    assert setup.clients == setup.requests == setup.gates == setup.spy.calls == []


@pytest.mark.parametrize(
    "secret",
    [
        CONFIG.channel_access_token,
        CONFIG.channel_secret,
        USER_HASH_KEY.hex(),
        FAKE_KEY,
    ],
    ids=["line-token", "line-secret", "hmac-key", "openai-key"],
)
def test_production_webhook_blocks_configured_secrets(
    production_llm, secret, monkeypatch, caplog
):
    setup = production_llm
    # 分段避開通用金鑰樣式，實際驗證設定值有交給 guard。
    text = " ".join(secret[index : index + 8] for index in range(0, len(secret), 8))
    if len(text) > 50:
        # 真實站名查詢會先拒絕長字串。只替換查詢結果，讓完整金鑰能走到 guard。
        monkeypatch.setattr(
            LineCommandHandler,
            "query_text",
            lambda self, text: TextQueryResult(
                TextQueryKind.NAME_NOT_FOUND, "站名查無"
            ),
        )
    with TestClient(app_main.create_production_app(setup.environ)) as client:
        assert post(client, payload(text_event(text))).status_code == 200
    assert len(setup.clients) == len(setup.gates) == 1
    assert setup.requests == []
    assert setup.spy.calls == [("reply-token-1", SAFE_REPLY)]
    assert secret not in caplog.text
    assert text not in caplog.text


def test_k1_client_close_exception_warns_once_and_keeps_pool(caplog):
    pool = FakePool()
    attempts = []

    def close():
        attempts.append(threading.current_thread().daemon)
        raise ValueError("sensitive test message")

    with TestClient(
        app_main.create_app_with_pool(
            pool, llm_gate=LlmGate(), llm_client=SimpleNamespace(close=close)
        )
    ):
        pass
    assert attempts == [True]
    assert pool.close_calls == 0
    [warning] = warnings_from_lifespan(caplog)
    assert "ValueError" in warning
    assert "sensitive test message" not in warning


def test_k2_client_close_stalls_without_retry(monkeypatch, caplog):
    pool = FakePool()
    release = threading.Event()
    stopped = threading.Event()
    attempts = []

    def close():
        attempts.append(threading.current_thread().daemon)
        try:
            assert release.wait(WAIT)
        finally:
            stopped.set()

    # C-5 的確切時間已由可控時鐘驗證，這裡驗證真實 daemon 未完成也能返回。
    monkeypatch.setattr(app_main, "_remaining_seconds", lambda deadline: 0.1)
    try:
        with TestClient(
            app_main.create_app_with_pool(pool, llm_client=SimpleNamespace(close=close))
        ):
            pass
        assert attempts == [True]
        assert not stopped.is_set()
        assert pool.close_calls == 1
        [warning] = warnings_from_lifespan(caplog)
        assert "client關閉未完成=1" in warning
    finally:
        release.set()
        assert stopped.wait(WAIT)


def test_l3a_lifespan_aborts_gated_call_and_releases_active_count():
    pool = FakePool()
    gate = LlmGate()
    dispatcher = BoundedDispatcher()
    entered = threading.Event()
    interrupted = threading.Event()
    results = []

    class Model:
        def create(self, **kwargs):
            entered.set()
            assert interrupted.wait(WAIT)
            raise OpenAiCallError("closed")

        def close(self):
            interrupted.set()

    model = Model()
    app = app_main.create_app_with_pool(
        pool, dispatcher=dispatcher, llm_gate=gate, llm_client=model
    )
    permit = gate.try_admit("test-user")
    gated = _GatedModelClient(model, permit)

    def run_model():
        try:
            gated.create(
                instructions="",
                input_items=[],
                tools=None,
                max_output_tokens=1,
                timeout=3,
            )
        except OpenAiCallError as exc:
            results.append(exc.category)
        finally:
            permit.release()

    try:
        with TestClient(app):
            assert dispatcher.submit(run_model)
            assert entered.wait(WAIT)
            assert gate.stats().active_calls == 1
        assert results == ["closed"]
        assert gate.stats().active_calls == gate.stats().permits == 0
        assert gate.try_admit("new-user") is AdmitRejection.SHUTTING_DOWN
        assert pool.close_calls == 1
    finally:
        interrupted.set()
        dispatcher.shutdown()


def test_real_pool_close_exception_warns_once_without_retry(caplog):
    class CloseFails(FakePool):
        def close(self):
            super().close()
            raise RuntimeError("sensitive test message")

    pool = CloseFails()
    with TestClient(app_main.create_app_with_pool(pool)):
        pass
    assert pool.close_calls == 1
    [warning] = warnings_from_lifespan(caplog)
    assert "分派任務=0" in warning and "借用=0" in warning
    assert "RuntimeError" in warning and "sensitive test message" not in warning


def _wait_for_child(process, condition):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        assert process.poll() is None, (
            "uvicorn exited before reaching the test condition"
        )
        if condition():
            return
        time.sleep(0.02)
    pytest.fail("timed out waiting for the uvicorn test condition")


@pytest.mark.skipif(
    sys.platform == "win32", reason="Windows 的 os.kill 不具 POSIX SIGTERM 語意"
)
@pytest.mark.parametrize("mode", ["L4", "W4"])
def test_uvicorn_sigterm(mode, tmp_path):
    if mode == "W4" and not os.environ.get("YOUBIKE_TEST_DATABASE_URL"):
        pytest.skip("W4 需要真實 PostgreSQL 測試資料庫")
    if importlib.metadata.version("uvicorn") != "0.55.0":
        pytest.skip("SIGTERM 路徑驗收使用 uvicorn 0.55.0")

    port = unused_tcp_port()
    path = tmp_path / "uvicorn.log"
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    with path.open("wb") as output:
        process = subprocess.Popen(
            [sys.executable, "-X", "utf8", __file__, mode, str(port)],
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
        )
        conn = HTTPConnection("127.0.0.1", port, timeout=2)
        try:

            def ready():
                try:
                    with urlopen(
                        f"http://127.0.0.1:{port}/health", timeout=0.2
                    ) as response:
                        return response.status == 200
                except OSError:
                    return False

            _wait_for_child(process, ready)
            body = payload(text_event("說明", event_id="shutdown-event"))
            conn.request(
                "POST",
                "/line/webhook",
                body,
                {"X-Line-Signature": sign(body), "Content-Type": "application/json"},
            )
            if mode == "L4":
                with conn.getresponse() as response:
                    assert response.status == 200
            _wait_for_child(
                process,
                lambda: (
                    "shutdown-test:work-entered" in path.read_text(encoding="utf-8")
                ),
            )

            started = time.monotonic()
            os.kill(process.pid, signal.SIGTERM)
            assert process.wait(timeout=15) == -signal.SIGTERM
            assert time.monotonic() - started < 15
            log = path.read_text(encoding="utf-8")

            assert "PoolClosed" not in log
            if mode == "W4":
                assert "shutdown-test:borrowed-before=1" in log
                assert "shutdown-test:pool-closed=False" in log
                assert "shutdown-test:real-close" not in log
                assert "分派任務=0 借用=1" in log
            else:
                assert "shutdown-test:event-status=done" in log
                assert "shutdown-test:pool-closed=True" in log
                assert "停止流程：" not in log
        finally:
            conn.close()
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)


def _serve_for_sigterm_test(mode, port):
    import uvicorn

    from line_store import InMemoryLineEventStore
    from rate_limiter import InMemoryRateLimiter

    unblocked = threading.Event()
    dispatcher = BoundedDispatcher()
    db_url = os.environ.get("YOUBIKE_TEST_DATABASE_URL")
    real = app_main.build_pool(db_url) if mode == "W4" else FakePool()
    original_router = app_main.create_line_router
    original_stop = app_main._stop_app
    original_close = real.close
    original_wait = dispatcher.wait
    store = InMemoryLineEventStore()
    close_calls = 0

    def marker(message):
        print(f"shutdown-test:{message}", flush=True)

    class SlowStore:
        def __init__(self, inner):
            self.inner = inner

        def record(self, *args):
            # _accept_batch 已在 HTTP worker 內。Uvicorn 取消 HTTP task 後，
            # worker 仍持有一條來自真實 PostgreSQL 的連線。
            with self.inner._pool.connection() as conn:
                assert conn.execute("SELECT 1").fetchone() == (1,)
                marker("work-entered")
                if not unblocked.wait(12):
                    raise TimeoutError("test borrow unexpectedly outlived child")
            return self.inner.record(*args)

        def mark_processing(self, *args):
            return self.inner.mark_processing(*args)

    def reply(_token, _message):
        marker("work-entered")
        assert unblocked.wait(10)

    def router(*args, **kwargs):
        kwargs["event_store"] = (
            SlowStore(kwargs["event_store"]) if mode == "W4" else store
        )
        return original_router(*args, **kwargs, reply_func=reply)

    def wait(timeout):
        if mode == "L4":
            unblocked.set()
        return original_wait(timeout)

    def record_close():
        nonlocal close_calls
        close_calls += 1
        marker("real-close")
        original_close()

    def stop(pool, tracked, *args):
        marker(f"borrowed-before={tracked.stats().borrowed}")
        original_stop(pool, tracked, *args)
        marker(f"pool-closed={bool(close_calls)}")
        if mode == "L4":
            marker(f"event-status={store.events['shutdown-event']['status']}")

    app_main.create_line_router = router
    app_main._stop_app = stop
    dispatcher.wait = wait
    real.close = record_close
    app = app_main.create_app_with_pool(
        real,
        dispatcher=dispatcher,
        line_config=CONFIG,
        user_hash_key=USER_HASH_KEY,
        rate_limiter=InMemoryRateLimiter(limit=100),
    )
    uvicorn.run(app, host="127.0.0.1", port=port, timeout_graceful_shutdown=1)


if __name__ == "__main__":
    _serve_for_sigterm_test(sys.argv[1], int(sys.argv[2]))
