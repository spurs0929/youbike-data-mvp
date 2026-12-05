"""LlmGate／Permit／_GatedModelClient（C2b-2a Patch 2a，Session 1）。

固定交錯測試用 Event／Barrier 讓執行緒停在指定位置；所有等待都有 timeout（T 秒），
突變讓程式卡住時，測試會失敗而不是永久等待。
"""

from __future__ import annotations

import random
import threading
import time

import pytest

from line_llm import (
    ADMITTED,
    CALL_ACTIVE,
    RELEASE_PENDING,
    RELEASED,
    AdmitRejection,
    ConversationMemory,
    LlmGate,
    LlmShuttingDown,
    Permit,
    PermitStateError,
    _GatedModelClient,
)
from llm_agent import OUTCOME_MODEL_ERROR, LlmAgent, Memory, ModelResponse, Turn
from repository import InMemoryStationRepository

T = 5.0  # 固定交錯中任何一次等待的上限
CANARY = "k3m9x2q8w7z1p4t6r5y0"
CALL_KWARGS = {
    "instructions": "x",
    "input_items": [],
    "tools": None,
    "max_output_tokens": 10,
    "timeout": 1.0,
}


def text_response(value="市政府站目前有 5 輛車。"):
    return ModelResponse(
        ({"type": "message", "content": [{"type": "output_text", "text": value}]},)
    )


def test_conversation_memory_expiry_and_oldest_write_eviction():
    now = [0.0]
    cache = ConversationMemory(lambda: now[0])
    older = Memory((Turn("第一站", "第一則回覆"),))
    newer = Memory((Turn("第二站", "第二則回覆"),))
    cache.put("oldest", older)
    for index in range(499):
        cache.put(str(index), newer)
    assert cache.get("oldest") == older
    assert cache.get("499") is None

    now[0] = 599.0
    cache.put("499", newer)
    assert cache.get("oldest") is None
    assert cache.get("0") == newer
    now[0] = 600.0
    assert cache.get("0") is None
    assert cache.get("499") == newer
    now[0] = 1199.0
    assert cache.get("499") is None


def check_invariants(gate: LlmGate):
    """0 ≤ active_calls ≤ permits ≤ global_limit；使用者計數加總等於 permits。"""
    s = gate.stats()
    assert 0 <= s.active_calls <= s.permits <= gate._global_limit
    assert sum(s.active_users.values()) == s.permits
    assert all(1 <= n <= gate._user_limit for n in s.active_users.values())
    return s


def assert_idle(gate: LlmGate):
    s = check_invariants(gate)
    assert (s.permits, s.active_calls, dict(s.active_users)) == (0, 0, {})


def admit(gate: LlmGate, user: str) -> Permit:
    result = gate.try_admit(user)
    assert isinstance(result, Permit), result
    return result


class Worker(threading.Thread):
    """daemon 執行緒；記錄回傳值或例外。join 一律帶 timeout。"""

    def __init__(self, fn):
        super().__init__(daemon=True)
        self.fn = fn
        self.result = None
        self.error: BaseException | None = None

    def run(self):
        try:
            self.result = self.fn()
        except BaseException as exc:  # noqa: BLE001
            self.error = exc

    def finish(self, timeout=T):
        self.join(timeout)
        assert not self.is_alive(), "執行緒沒有在期限內結束"
        return self


class FakeClient:
    """create() 記錄呼叫；可選擇停在 go 之前（模擬已取得准入、HTTP 尚未完成）。

    close() 模擬關閉 OpenAI client：讓卡住的 create() 立刻丟連線錯誤。
    """

    def __init__(self, block=False, response=None, error=None):
        self.block = block
        self.response = response if response is not None else text_response()
        self.error = error
        self.calls = 0
        self.entered = threading.Event()
        self.go = threading.Event()
        self.closed = False

    def create(self, **kwargs):
        self.calls += 1
        self.entered.set()
        if self.block and not self.go.wait(T):
            raise AssertionError("FakeClient 沒有被放行")
        if self.closed:
            raise ConnectionError("client closed")
        if self.error is not None:
            raise self.error
        return self.response

    def close(self):
        self.closed = True
        self.go.set()


def make_agent(client):
    return LlmAgent(
        client=client,
        repository=InMemoryStationRepository([]),
        canary=CANARY,
        secret_values=("line-channel-secret-0123",),
    )


# ---------------------------------------------------------------- 建構與輸入驗證


@pytest.mark.parametrize(
    "kwargs",
    [
        {"global_limit": 0},
        {"global_limit": -1},
        {"global_limit": True},
        {"global_limit": 1.5},
        {"global_limit": "2"},
        {"user_limit": 0},
        {"user_limit": False},
        {"global_limit": 2, "user_limit": 3},
    ],
)
def test_invalid_limits_rejected(kwargs):
    with pytest.raises(ValueError):
        LlmGate(**kwargs)


def test_defaults_are_two_global_one_user():
    gate = LlmGate()
    assert (gate._global_limit, gate._user_limit) == (2, 1)


@pytest.mark.parametrize("user", ["", None, 1, b"u"])
def test_invalid_user_hash_rejected(user):
    gate = LlmGate()
    with pytest.raises(ValueError):
        gate.try_admit(user)
    assert_idle(gate)


@pytest.mark.parametrize("timeout", [None, -0.1, float("nan"), float("inf"), True, "1"])
def test_wait_calls_requires_finite_non_negative_timeout(timeout):
    with pytest.raises(ValueError):
        LlmGate().wait_calls(timeout)


# ---------------------------------------------------------------- G1／G2 名額


def test_g1_global_and_user_limits():
    gate = LlmGate()
    p1 = admit(gate, "u1")
    assert gate.try_admit("u1") is AdmitRejection.BUSY  # 個人 1
    check_invariants(gate)
    p2 = admit(gate, "u2")
    assert gate.try_admit("u3") is AdmitRejection.BUSY  # 全站 2
    assert check_invariants(gate).active_users == {"u1": 1, "u2": 1}
    p1.release()
    check_invariants(gate)
    p3 = admit(gate, "u3")
    assert gate.try_admit("u1") is AdmitRejection.BUSY  # 全站又滿
    p2.release()
    p3.release()
    assert_idle(gate)


def test_g1_user_limit_above_one_uses_per_user_count():
    gate = LlmGate(global_limit=3, user_limit=2)
    a = admit(gate, "u1")
    b = admit(gate, "u1")
    assert gate.try_admit("u1") is AdmitRejection.BUSY
    assert check_invariants(gate).active_users == {"u1": 2}
    a.release()
    assert check_invariants(gate).active_users == {"u1": 1}  # 另一個仍在
    c = admit(gate, "u1")
    d = admit(gate, "u2")
    assert gate.try_admit("u3") is AdmitRejection.BUSY
    for p in (b, c, d):
        p.release()
    assert_idle(gate)


def test_g2_release_exactly_once_normal_exception_and_repeat():
    gate = LlmGate()
    other = admit(gate, "other")

    p = admit(gate, "u1")
    try:
        pass
    finally:
        p.release()
    p.release()  # 重複：no-op
    assert check_invariants(gate).permits == 1

    def task():
        q = admit(gate, "u1")
        try:
            raise ValueError("任務失敗")
        finally:
            q.release()
            q.release()

    with pytest.raises(ValueError):
        task()
    assert check_invariants(gate).active_users == {"other": 1}
    other.release()
    assert_idle(gate)


def test_close_rejects_admission_and_is_idempotent():
    gate = LlmGate()
    p1 = admit(gate, "u1")
    admit(gate, "u2")
    gate.close()
    gate.close()
    assert gate.try_admit("u3") is AdmitRejection.SHUTTING_DOWN  # 名額滿也優先回停止中
    p1.release()
    assert gate.try_admit("u1") is AdmitRejection.SHUTTING_DOWN
    s = check_invariants(gate)
    assert s.closing and s.permits == 1


# ---------------------------------------------------------------- 每個狀態轉移都在鎖內


@pytest.mark.parametrize(
    "operation",
    ["close", "try_admit", "enter", "release", "release_pending_exit", "wait_calls"],
)
def test_state_changes_wait_for_gate_lock(operation):
    """測試持有 gate 的鎖時，每個操作都必須等待（確定性偵測「沒有取鎖」）。"""
    gate = LlmGate()
    permit = admit(gate, "u1")
    inside = threading.Event()
    leave = threading.Event()
    pending_worker = None
    if operation == "release_pending_exit":

        def call():
            with permit.model_call():
                inside.set()
                assert leave.wait(T)

        pending_worker = Worker(call)
        pending_worker.start()
        assert inside.wait(T)
        permit.release()  # → RELEASE_PENDING

    stepped = threading.Event()  # 操作本身完成後才設定（不含後續步驟）

    def run():
        result = None
        if operation == "close":
            gate.close()
        elif operation == "try_admit":
            result = gate.try_admit("u2")
        elif operation == "enter":
            permit._enter()
        elif operation == "release":
            permit.release()
        elif operation == "release_pending_exit":
            leave.set()
            pending_worker.finish()
        elif operation == "wait_calls":
            result = gate.wait_calls(0)
        stepped.set()
        if operation == "enter":
            permit._exit()
        return result

    gate._lock.acquire()
    try:
        worker = Worker(run)
        worker.start()
        worker.join(0.2)
        assert not stepped.is_set(), f"{operation} 沒有取得 gate 的鎖"
    finally:
        gate._lock.release()
    worker.finish()
    assert worker.error is None
    assert stepped.is_set()
    check_invariants(gate)


# ---------------------------------------------------------------- G3／G4 TOCTOU


def test_g3_admitted_then_closed_before_call_is_rejected():
    gate = LlmGate()
    client = FakeClient()
    gated = _GatedModelClient(client, admit(gate, "u1"))
    admitted = threading.Barrier(2, timeout=T)
    closed = threading.Event()

    def task():
        admitted.wait()  # 已通過 try_admit，停在模型呼叫之前
        assert closed.wait(T)
        return gated.create(**CALL_KWARGS)

    worker = Worker(task)
    worker.start()
    admitted.wait()
    gate.close()
    closed.set()
    worker.finish()
    assert isinstance(worker.error, LlmShuttingDown)
    assert client.calls == 0
    assert check_invariants(gate).active_calls == 0
    gated._permit.release()
    assert_idle(gate)


def test_g4_call_in_flight_is_seen_by_wait_and_aborted_by_client_close():
    gate = LlmGate()
    client = FakeClient(block=True)
    permit_a = admit(gate, "u1")
    permit_b = admit(gate, "u2")  # close 之前已取得准入，但還沒開始呼叫
    worker = Worker(lambda: _GatedModelClient(client, permit_a).create(**CALL_KWARGS))
    worker.start()
    assert client.entered.wait(T)

    gate.close()
    assert gate.wait_calls(0.2) == 1  # 停止流程看得到進行中的呼叫
    with pytest.raises(LlmShuttingDown):
        _GatedModelClient(client, permit_b).create(**CALL_KWARGS)
    assert client.calls == 1

    client.close()  # 盡力中止
    worker.finish()
    assert isinstance(worker.error, ConnectionError)
    assert gate.wait_calls(T) == 0
    assert permit_a.state == ADMITTED
    permit_a.release()
    permit_b.release()
    assert_idle(gate)


# ---------------------------------------------------------------- G5 壓力


def _stress_round(
    rng: random.Random, violations: list[str], counts: dict[str, int]
) -> None:
    gate = LlmGate()
    closed_done = threading.Event()
    stop_sampler = threading.Event()
    users = ["a", "b", "c"]
    in_call: dict[str, int] = {}
    track = threading.Lock()

    class Client:
        def create(self, **kwargs):
            time.sleep(0)
            return text_response()

    def sampler():
        while not stop_sampler.is_set():
            try:
                check_invariants(gate)
            except AssertionError as exc:
                violations.append(f"invariant: {exc}")
                return
            time.sleep(0)

    def worker_fn(seed):
        local = random.Random(seed)
        deadline = time.monotonic() + T
        while time.monotonic() < deadline:
            user = local.choice(users)
            result = gate.try_admit(user)
            if result is AdmitRejection.SHUTTING_DOWN:
                return
            if result is AdmitRejection.BUSY:
                continue
            try:
                started_after_close = closed_done.is_set()
                try:
                    with result.model_call():
                        if started_after_close:
                            violations.append("close 之後仍取得模型呼叫")
                        with track:
                            in_call[user] = in_call.get(user, 0) + 1
                            if in_call[user] > 1 or sum(in_call.values()) > 2:
                                violations.append("同一人或全站超過上限")
                        Client().create(**CALL_KWARGS)
                        with track:
                            in_call[user] -= 1
                            counts["calls"] += 1
                except LlmShuttingDown:
                    with track:
                        counts["shutdown_rejected"] += 1
            finally:
                result.release()
        violations.append("worker 沒有在期限內看到 SHUTTING_DOWN")

    sampler_thread = Worker(sampler)
    sampler_thread.start()
    seeds = [rng.random() for _ in range(8)]
    workers = [Worker(lambda s=seed: worker_fn(s)) for seed in seeds]
    for w in workers:
        w.start()
    time.sleep(rng.uniform(0, 0.003))
    gate.close()
    closed_done.set()
    for w in workers:
        w.finish()
        if w.error is not None:
            violations.append(repr(w.error))
    stop_sampler.set()
    sampler_thread.finish()
    if gate.wait_calls(T) != 0:
        violations.append("active_calls 沒有歸零")
    s = gate.stats()
    if (s.permits, s.active_calls, dict(s.active_users)) != (0, 0, {}):
        violations.append(f"計數沒有歸零：{s}")


def test_g5_stress_admit_call_release_with_concurrent_close():
    rng = random.Random(20261205)
    violations: list[str] = []
    counts = {"calls": 0, "shutdown_rejected": 0}
    for _ in range(50):
        _stress_round(rng, violations, counts)
    assert violations == []
    assert counts["calls"] > 0  # 壓力測試確實走過正常呼叫
    assert counts["shutdown_rejected"] > 0  # 也確實碰到准入後才 close 的交錯


# ---------------------------------------------------------------- G6 鎖內沒有外部呼叫


def test_g6_gate_operations_not_blocked_by_in_flight_call():
    gate = LlmGate()
    client = FakeClient(block=True)
    permit = admit(gate, "u1")
    worker = Worker(lambda: _GatedModelClient(client, permit).create(**CALL_KWARGS))
    worker.start()
    assert client.entered.wait(T)

    def others():
        p = gate.try_admit("u2")
        stats = gate.stats()
        remaining = gate.wait_calls(0)
        gate.close()
        return p, stats, remaining

    side = Worker(others)
    side.start()
    side.finish(1.0)  # create 卡住時，這些操作都不會被擋住
    assert side.error is None
    p2, stats, remaining = side.result
    assert isinstance(p2, Permit)
    assert (stats.active_calls, remaining) == (1, 1)

    client.go.set()
    worker.finish()
    assert worker.error is None
    permit.release()
    p2.release()
    assert_idle(gate)


# ---------------------------------------------------------------- G7 准入後、送出前的交錯


@pytest.mark.parametrize("variant", ["7a_client_open", "7b_client_closed"])
def test_g7_admitted_call_paused_before_http_through_agent(variant):
    gate = LlmGate()
    client = FakeClient(block=True)
    permit_a = admit(gate, "u1")
    permit_b = admit(gate, "u2")

    def task():
        try:
            return make_agent(_GatedModelClient(client, permit_a)).respond("市政府")
        finally:
            permit_a.release()

    worker = Worker(task)
    worker.start()
    assert client.entered.wait(T)  # 已登記 active_calls，HTTP 還沒完成

    gate.close()
    assert gate.wait_calls(0.1) == 1
    with pytest.raises(LlmShuttingDown), permit_b.model_call():
        pass

    if variant == "7a_client_open":
        client.go.set()
    else:
        client.close()
    worker.finish()
    assert worker.error is None
    result = worker.result
    if variant == "7a_client_open":
        assert result.outcome == "answered"
    else:
        assert (result.outcome, result.error_type) == (
            OUTCOME_MODEL_ERROR,
            "ConnectionError",
        )
    assert gate.wait_calls(T) == 0
    assert permit_a.state == RELEASED
    permit_b.release()
    assert_idle(gate)


# ---------------------------------------------------------------- 接進 agent


def test_agent_records_shutdown_as_model_error_without_calling_client():
    gate = LlmGate()
    permit = admit(gate, "u1")
    gate.close()
    client = FakeClient()
    result = make_agent(_GatedModelClient(client, permit)).respond("市政府")
    assert (result.outcome, result.error_type) == (
        OUTCOME_MODEL_ERROR,
        "LlmShuttingDown",
    )
    assert client.calls == 0
    permit.release()
    assert_idle(gate)


def test_agent_records_permit_misuse_as_model_error():
    gate = LlmGate()
    permit = admit(gate, "u1")
    permit.release()
    client = FakeClient()
    result = make_agent(_GatedModelClient(client, permit)).respond("市政府")
    assert (result.outcome, result.error_type) == (
        OUTCOME_MODEL_ERROR,
        "PermitStateError",
    )
    assert client.calls == 0
    assert_idle(gate)


def test_gated_client_passes_arguments_and_returns_response():
    gate = LlmGate()
    permit = admit(gate, "u1")
    seen = {}
    response = text_response("ok")

    class Client:
        def create(self, **kwargs):
            seen.update(kwargs)
            assert gate.stats().active_calls == 1
            return response

    assert _GatedModelClient(Client(), permit).create(**CALL_KWARGS) is response
    assert seen == CALL_KWARGS
    assert permit.state == ADMITTED
    permit.release()
    assert_idle(gate)


# ---------------------------------------------------------------- wait_calls 語意（S1-3）


def test_wait_calls_returns_immediately_with_admitted_permit_and_no_call():
    gate = LlmGate()
    permit = admit(gate, "u1")
    start = time.monotonic()
    assert gate.wait_calls(T) == 0  # 只等模型呼叫，不等 Permit 釋放
    assert time.monotonic() - start < 1.0
    assert check_invariants(gate).permits == 1
    permit.release()


def test_wait_calls_times_out_with_remaining_count():
    gate = LlmGate()
    client = FakeClient(block=True)
    permit = admit(gate, "u1")
    worker = Worker(lambda: _GatedModelClient(client, permit).create(**CALL_KWARGS))
    worker.start()
    assert client.entered.wait(T)
    start = time.monotonic()
    assert gate.wait_calls(0.05) == 1
    assert time.monotonic() - start < 1.0
    client.go.set()
    worker.finish()
    permit.release()
    assert_idle(gate)


def test_wait_calls_wakes_when_call_finishes():
    gate = LlmGate()
    client = FakeClient(block=True)
    permit = admit(gate, "u1")
    worker = Worker(lambda: _GatedModelClient(client, permit).create(**CALL_KWARGS))
    worker.start()
    assert client.entered.wait(T)
    threading.Timer(0.05, client.go.set).start()
    start = time.monotonic()
    assert gate.wait_calls(T) == 0
    assert time.monotonic() - start < 2.0  # 被通知喚醒，不是等到 T
    worker.finish()
    permit.release()
    assert_idle(gate)


# ---------------------------------------------------------------- P1～P7 Permit 狀態機


def test_p1_released_permit_cannot_call_model():
    gate = LlmGate()
    permit = admit(gate, "u1")
    permit.release()
    assert permit.state == RELEASED
    with pytest.raises(PermitStateError), permit.model_call():
        raise AssertionError("不應執行")
    assert_idle(gate)
    assert permit.state == RELEASED


def test_p2_reentry_while_call_active_is_rejected():
    gate = LlmGate()
    permit = admit(gate, "u1")
    with permit.model_call():
        assert permit.state == CALL_ACTIVE
        with pytest.raises(PermitStateError), permit.model_call():
            raise AssertionError("不應執行")
        s = check_invariants(gate)
        assert (s.permits, s.active_calls, permit.state) == (1, 1, CALL_ACTIVE)
    assert permit.state == ADMITTED
    assert check_invariants(gate).active_calls == 0
    permit.release()
    assert_idle(gate)


def test_p3_reentry_while_release_pending_is_rejected():
    gate = LlmGate()
    permit = admit(gate, "u1")
    with permit.model_call():
        permit.release()
        assert permit.state == RELEASE_PENDING
        with pytest.raises(PermitStateError), permit.model_call():
            raise AssertionError("不應執行")
        s = check_invariants(gate)
        assert (s.permits, s.active_calls, permit.state) == (1, 1, RELEASE_PENDING)
    assert permit.state == RELEASED
    assert_idle(gate)


def test_p4_release_during_call_defers_freeing_slot():
    gate = LlmGate()
    permit = admit(gate, "u1")
    with permit.model_call():
        permit.release()
        s = check_invariants(gate)
        assert (s.permits, s.active_calls, dict(s.active_users)) == (1, 1, {"u1": 1})
        assert gate.try_admit("u1") is AdmitRejection.BUSY  # 名額沒有提前釋放
    assert permit.state == RELEASED
    assert_idle(gate)
    second = admit(gate, "u1")
    second.release()


def test_p5_repeated_release_is_noop_in_every_state():
    gate = LlmGate()
    other = admit(gate, "other")
    permit = admit(gate, "u1")
    with permit.model_call():
        permit.release()
        permit.release()  # RELEASE_PENDING：no-op
        assert check_invariants(gate).permits == 2
    permit.release()  # RELEASED：no-op
    assert check_invariants(gate).active_users == {"other": 1}

    again = admit(gate, "u1")
    again.release()
    again.release()  # ADMITTED → RELEASED 後：no-op
    assert check_invariants(gate).active_users == {"other": 1}
    other.release()
    assert_idle(gate)


def test_p6_sdk_exception_returns_active_call():
    gate = LlmGate()
    permit = admit(gate, "u1")
    client = FakeClient(error=TimeoutError("slow"))
    with pytest.raises(TimeoutError):
        _GatedModelClient(client, permit).create(**CALL_KWARGS)
    s = check_invariants(gate)
    assert (s.permits, s.active_calls, permit.state) == (1, 0, ADMITTED)
    # 同一個 Permit 可以再呼叫（agent 一則訊息最多數次模型呼叫）
    client.error = None
    _GatedModelClient(client, permit).create(**CALL_KWARGS)
    permit.release()
    assert_idle(gate)


def test_p7_task_exception_paths_free_everything():
    gate = LlmGate()

    # 呼叫中先 release、再丟例外：RELEASE_PENDING 經由 finally 離開
    permit = admit(gate, "u1")
    with pytest.raises(ValueError), permit.model_call():
        permit.release()
        raise ValueError("SDK 失敗")
    assert permit.state == RELEASED
    assert_idle(gate)

    # 任務在模型呼叫之外丟例外：最外層 finally release
    def task():
        p = admit(gate, "u1")
        try:
            with p.model_call():
                pass
            raise KeyError("任務失敗")
        finally:
            p.release()

    with pytest.raises(KeyError):
        task()
    assert_idle(gate)


def test_stray_exit_outside_call_is_noop():
    gate = LlmGate()
    permit = admit(gate, "u1")
    permit._exit()  # ADMITTED
    s = check_invariants(gate)
    assert (s.permits, s.active_calls, permit.state) == (1, 0, ADMITTED)
    permit.release()
    permit._exit()  # RELEASED
    assert_idle(gate)
    assert permit.state == RELEASED


def test_permit_state_errors_leave_gate_usable_after_close():
    """停止中呼叫已釋放的 Permit：誤用優先回報為 PermitStateError，計數不變。"""
    gate = LlmGate()
    permit = admit(gate, "u1")
    permit.release()
    gate.close()
    with pytest.raises(PermitStateError), permit.model_call():
        pass
    assert_idle(gate)
