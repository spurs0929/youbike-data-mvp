"""Tests for src/line_dispatch.py（C2b-2a）：有界分派器的名額生命週期、滿載拒絕、關閉與競態。

名額必須在四種情況都剛好釋放一次：正常完成、任務丟例外、submit 本身失敗、排隊中被取消。
競態測試用 Event／Barrier 讓關鍵交錯確實發生，不只靠隨機排程碰撞；壓力測試通過不代表競態不存在。
所有等待都有 timeout，測試卡住時會失敗而不是無限等待。
"""

import logging
import threading
import time
from concurrent.futures import Future

import pytest

from line_dispatch import (
    MAX_IN_FLIGHT,
    MAX_WORKERS,
    BoundedDispatcher,
    InlineDispatcher,
    _SlotRelease,
)

WAIT = 5.0


class Gate:
    """讓任務停在 started 之後，直到 release()。"""

    def __init__(self):
        self.started = threading.Event()
        self._release = threading.Event()

    def task(self):
        self.started.set()
        assert self._release.wait(WAIT)

    def release(self):
        self._release.set()


def wait_until(predicate, timeout=WAIT):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def free_slots(dispatcher: BoundedDispatcher) -> int:
    """目前可取得的名額數（不改變狀態：取得多少就還多少）。"""
    taken = 0
    while dispatcher._slots.acquire(blocking=False):
        taken += 1
    for _ in range(taken):
        dispatcher._slots.release()
    return taken


@pytest.fixture
def dispatchers():
    created = []

    def make(**kwargs):
        kwargs.setdefault("shutdown_wait_s", 2.0)
        dispatcher = BoundedDispatcher(**kwargs)
        created.append(dispatcher)
        return dispatcher

    yield make
    for dispatcher in created:
        dispatcher.shutdown()


def test_default_limits_are_the_approved_values():
    assert (MAX_WORKERS, MAX_IN_FLIGHT) == (4, 16)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_workers": 0},
        {"max_workers": True},
        {"max_workers": 2.0},
        {"max_workers": 4, "max_in_flight": 3},
        {"max_workers": 1, "max_in_flight": True},
    ],
)
def test_constructor_rejects_invalid_limits(kwargs):
    with pytest.raises(ValueError):
        BoundedDispatcher(**kwargs)


# ---------------------------------------------------------------- 四種釋放路徑


def test_normal_completion_releases_slot(dispatchers):
    dispatcher = dispatchers(max_workers=1, max_in_flight=2)
    done = threading.Event()
    assert dispatcher.submit(done.set)
    assert done.wait(WAIT)
    assert wait_until(lambda: dispatcher.in_flight == 0)
    assert free_slots(dispatcher) == 2


def test_task_exception_releases_slot_and_logs_only_type(dispatchers, caplog):
    dispatcher = dispatchers(max_workers=1, max_in_flight=2)

    def boom():
        raise RuntimeError("sk-should-not-appear-in-log")

    with caplog.at_level(logging.WARNING, logger="line_dispatch"):
        assert dispatcher.submit(boom)
        assert wait_until(lambda: dispatcher.in_flight == 0)
        assert wait_until(lambda: "RuntimeError" in caplog.text)
    assert free_slots(dispatcher) == 2
    assert "sk-should-not-appear-in-log" not in caplog.text


def test_submit_failure_releases_slot(dispatchers, monkeypatch):
    dispatcher = dispatchers(max_workers=1, max_in_flight=2)

    def broken_submit(*args, **kwargs):
        raise RuntimeError("cannot schedule new futures")

    monkeypatch.setattr(dispatcher._executor, "submit", broken_submit)
    ran = []
    assert dispatcher.submit(lambda: ran.append(1)) is False
    assert dispatcher.submit(lambda: ran.append(2)) is False
    assert ran == []
    assert free_slots(dispatcher) == 2
    assert dispatcher.in_flight == 0


def test_queued_task_cancelled_on_shutdown_releases_slot_and_notifies_once(
    dispatchers,
):
    dispatcher = dispatchers(max_workers=1, max_in_flight=3, shutdown_wait_s=0.2)
    gate = Gate()
    cancelled = []
    ran = []
    assert dispatcher.submit(gate.task, on_cancel=lambda: cancelled.append("run"))
    assert gate.started.wait(WAIT)
    assert dispatcher.submit(
        lambda: ran.append(1), on_cancel=lambda: cancelled.append("q1")
    )
    assert dispatcher.submit(
        lambda: ran.append(2), on_cancel=lambda: cancelled.append("q2")
    )
    # 排隊中的兩個任務被取消：各通知一次；執行中的任務不會收到取消通知
    dispatcher.shutdown()
    gate.release()
    assert sorted(cancelled) == ["q1", "q2"]
    assert ran == []
    assert wait_until(lambda: dispatcher.in_flight == 0)
    assert free_slots(dispatcher) == 3


def test_cancel_callback_failure_still_releases_slot(dispatchers, caplog):
    dispatcher = dispatchers(max_workers=1, max_in_flight=2, shutdown_wait_s=0.2)
    gate = Gate()

    def broken_cancel():
        raise RuntimeError("secret-in-cancel")

    assert dispatcher.submit(gate.task)
    assert gate.started.wait(WAIT)
    assert dispatcher.submit(lambda: None, on_cancel=broken_cancel)
    with caplog.at_level(logging.WARNING, logger="line_dispatch"):
        dispatcher.shutdown()
    gate.release()
    assert wait_until(lambda: dispatcher.in_flight == 0)
    assert free_slots(dispatcher) == 2
    assert "取消通知失敗（RuntimeError）" in caplog.text
    assert "secret-in-cancel" not in caplog.text


def test_slot_release_is_idempotent():
    semaphore = threading.BoundedSemaphore(1)
    assert semaphore.acquire(blocking=False)
    release = _SlotRelease(semaphore)
    release()
    release()  # 第二次不能再 release（BoundedSemaphore 會丟 ValueError）
    assert semaphore.acquire(blocking=False)
    assert not semaphore.acquire(blocking=False)


# ---------------------------------------------------------------- 滿載與關閉


def test_full_dispatcher_rejects_without_queueing(dispatchers):
    dispatcher = dispatchers(max_workers=1, max_in_flight=2)
    gate = Gate()
    ran = []
    assert dispatcher.submit(gate.task)
    assert gate.started.wait(WAIT)
    assert dispatcher.submit(lambda: ran.append("queued"))
    assert dispatcher.submit(lambda: ran.append("rejected")) is False
    gate.release()
    assert wait_until(lambda: dispatcher.in_flight == 0)
    assert ran == ["queued"]
    # 名額回來之後可以再送
    done = threading.Event()
    assert dispatcher.submit(done.set)
    assert done.wait(WAIT)


def test_submit_after_shutdown_is_rejected(dispatchers):
    dispatcher = dispatchers(max_workers=1, max_in_flight=2)
    dispatcher.shutdown()
    ran = []
    assert dispatcher.submit(lambda: ran.append(1)) is False
    assert ran == []
    assert free_slots(dispatcher) == 2


def test_shutdown_waits_for_running_task_to_finish(dispatchers):
    dispatcher = dispatchers(max_workers=1, max_in_flight=1, shutdown_wait_s=5.0)
    finished = threading.Event()

    def task():
        time.sleep(0.2)
        finished.set()

    assert dispatcher.submit(task)
    dispatcher.shutdown()
    assert finished.is_set()


def test_shutdown_wait_is_bounded_and_logged(dispatchers, caplog):
    dispatcher = dispatchers(max_workers=1, max_in_flight=1, shutdown_wait_s=0.3)
    gate = Gate()
    assert dispatcher.submit(gate.task)
    assert gate.started.wait(WAIT)
    begin = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="line_dispatch"):
        dispatcher.shutdown()
    elapsed = time.monotonic() - begin
    gate.release()
    assert 0.25 <= elapsed < 2.0
    assert "仍有 1 個任務執行中" in caplog.text


def test_shutdown_is_repeatable(dispatchers):
    dispatcher = dispatchers(max_workers=1, max_in_flight=1)
    dispatcher.shutdown()
    dispatcher.shutdown()


def test_shutdown_with_queued_tasks_does_not_deadlock():
    # 回歸：executor.shutdown(cancel_futures=True) 會在呼叫端同步觸發 _on_done（要取得 self._lock）；
    # 若 shutdown 持有 self._lock 時呼叫它就會死鎖。在另一條執行緒呼叫，設 timeout 偵測。
    dispatcher = BoundedDispatcher(max_workers=1, max_in_flight=4, shutdown_wait_s=0.2)
    gate = Gate()
    assert dispatcher.submit(gate.task)
    assert gate.started.wait(WAIT)
    for _ in range(3):
        assert dispatcher.submit(lambda: None)
    closer = threading.Thread(target=dispatcher.shutdown, daemon=True)
    closer.start()
    closer.join(WAIT)
    gate.release()
    assert not closer.is_alive(), "shutdown 卡住（可能死鎖）"
    assert wait_until(lambda: dispatcher.in_flight == 0)


def test_repr_has_no_task_details(dispatchers):
    dispatcher = dispatchers(max_workers=1, max_in_flight=2)
    assert repr(dispatcher) == "BoundedDispatcher(in_flight=0/2)"


# ---------------------------------------------------------------- 競態（同步機制確保交錯）


def test_future_finished_before_callback_registration_releases_slot(
    dispatchers, monkeypatch
):
    # 交錯：任務在 add_done_callback 之前就完成 → callback 在 submit 的執行緒立即執行。
    # 用 Event 讓 Future.add_done_callback 等到任務完成才註冊，確保這個交錯一定發生。
    dispatcher = dispatchers(max_workers=1, max_in_flight=1)
    finished = threading.Event()
    original = Future.add_done_callback

    def delayed_add(self, fn):
        assert finished.wait(WAIT)
        assert wait_until(self.done)
        return original(self, fn)

    monkeypatch.setattr(Future, "add_done_callback", delayed_add)
    assert dispatcher.submit(finished.set)
    monkeypatch.setattr(Future, "add_done_callback", original)
    # callback 已在 submit 內執行完畢：名額歸還、Future 已移除（沒有持鎖死鎖）
    assert dispatcher.in_flight == 0
    assert free_slots(dispatcher) == 1


def test_submit_racing_shutdown_is_either_run_or_rejected():
    # 交錯：shutdown 已把 _closed 設為 True、尚未呼叫 executor.shutdown 時，另一條執行緒 submit。
    # 用 Barrier 讓兩條執行緒在這個點同時出發；結果必須是「拒絕且從未執行」，名額全部歸還。
    dispatcher = BoundedDispatcher(max_workers=1, max_in_flight=2, shutdown_wait_s=1.0)
    barrier = threading.Barrier(2, timeout=WAIT)
    original_shutdown = dispatcher._executor.shutdown

    def paused_shutdown(*args, **kwargs):
        barrier.wait()  # _closed 已設定，submit 可以開始
        barrier.wait()  # 等 submit 回傳後才真的關閉 executor
        return original_shutdown(*args, **kwargs)

    dispatcher._executor.shutdown = paused_shutdown
    ran = []
    result = {}

    def submitter():
        barrier.wait()
        result["accepted"] = dispatcher.submit(lambda: ran.append(1))
        barrier.wait()

    thread = threading.Thread(target=submitter, daemon=True)
    thread.start()
    dispatcher.shutdown()
    thread.join(WAIT)
    assert not thread.is_alive()
    assert result == {"accepted": False}
    assert ran == []
    assert free_slots(dispatcher) == 2
    assert dispatcher.in_flight == 0


def test_task_accepted_just_before_shutdown_runs_or_is_cancelled_exactly_once():
    # 交錯：submit 已被接受（排在執行中任務後面）時 shutdown；
    # 被接受的任務只能「執行」或「收到取消通知」其中之一，剛好一次。
    dispatcher = BoundedDispatcher(max_workers=1, max_in_flight=2, shutdown_wait_s=1.0)
    gate = Gate()
    events = []
    assert dispatcher.submit(gate.task)
    assert gate.started.wait(WAIT)
    assert dispatcher.submit(
        lambda: events.append("ran"), on_cancel=lambda: events.append("cancelled")
    )
    closer = threading.Thread(target=dispatcher.shutdown, daemon=True)
    closer.start()
    assert wait_until(lambda: dispatcher._closed)
    gate.release()
    closer.join(WAIT)
    assert not closer.is_alive()
    assert events in (["ran"], ["cancelled"])
    assert wait_until(lambda: dispatcher.in_flight == 0)
    assert free_slots(dispatcher) == 2


def _stress_round(round_index: int) -> None:
    dispatcher = BoundedDispatcher(max_workers=2, max_in_flight=6, shutdown_wait_s=2.0)
    start = threading.Barrier(5, timeout=WAIT)
    lock = threading.Lock()
    accepted, rejected, ran, cancelled = set(), set(), set(), set()

    def make_task(key, slow):
        def task():
            if slow:
                time.sleep(0.001)
            with lock:
                ran.add(key)

        return task

    def make_cancel(key):
        def on_cancel():
            with lock:
                cancelled.add(key)

        return on_cancel

    def submitter(worker):
        start.wait()
        for index in range(6):
            key = (worker, index)
            ok = dispatcher.submit(make_task(key, index % 2 == 0), make_cancel(key))
            with lock:
                (accepted if ok else rejected).add(key)

    threads = [
        threading.Thread(target=submitter, args=(n,), daemon=True) for n in range(4)
    ]
    for thread in threads:
        thread.start()
    start.wait()
    dispatcher.shutdown()
    for thread in threads:
        thread.join(WAIT)
    assert not any(t.is_alive() for t in threads), round_index
    assert wait_until(lambda: dispatcher.in_flight == 0), round_index
    assert free_slots(dispatcher) == 6, round_index
    assert ran.isdisjoint(cancelled), round_index
    assert ran | cancelled == accepted, round_index
    assert ran.isdisjoint(rejected), round_index


def test_submit_and_shutdown_stress():
    # 壓力測試（50 輪）：4 條執行緒同時 submit（一半是瞬間完成的任務）＋ shutdown。
    # 不變量：名額全部歸還；被接受的任務不是執行就是收到取消通知、且不會兩者都有；被拒絕的從未執行。
    # 通過不代表競態不存在（關鍵交錯由上面的 Barrier／Event 測試覆蓋）。
    for round_index in range(50):
        _stress_round(round_index)


# ---------------------------------------------------------------- D1 close／wait（C2b-2a Patch 2a）


def test_d1_close_rejects_new_tasks_and_cancels_queued_without_waiting(
    dispatchers, caplog
):
    dispatcher = dispatchers(max_workers=1, max_in_flight=3, shutdown_wait_s=5.0)
    gate = Gate()
    cancelled = []
    ran = []
    assert dispatcher.submit(gate.task, on_cancel=lambda: cancelled.append("run"))
    assert gate.started.wait(WAIT)
    assert dispatcher.submit(
        lambda: ran.append(1), on_cancel=lambda: cancelled.append("q1")
    )
    begin = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="line_dispatch"):
        dispatcher.close()
        dispatcher.close()  # 可重複
    assert time.monotonic() - begin < 1.0  # 不等執行中的任務（shutdown_wait_s 是 5 秒）
    assert caplog.text == ""  # close 本身不寫 WARNING
    assert cancelled == ["q1"]
    assert dispatcher.submit(lambda: ran.append(2)) is False
    assert dispatcher.in_flight == 1  # 執行中的任務還在
    gate.release()
    assert dispatcher.wait(WAIT) == 0
    assert ran == []
    assert wait_until(lambda: dispatcher.in_flight == 0)
    assert free_slots(dispatcher) == 3


def test_d1_wait_returns_remaining_running_tasks(dispatchers):
    dispatcher = dispatchers(max_workers=2, max_in_flight=2)
    first, second = Gate(), Gate()
    assert dispatcher.submit(first.task)
    assert dispatcher.submit(second.task)
    assert first.started.wait(WAIT) and second.started.wait(WAIT)
    dispatcher.close()
    begin = time.monotonic()
    assert dispatcher.wait(0.1) == 2
    assert dispatcher.wait(0) == 2  # timeout 0：不等待，只回報
    assert time.monotonic() - begin < 1.0
    first.release()
    assert wait_until(lambda: dispatcher.wait(0) == 1)
    second.release()
    assert dispatcher.wait(WAIT) == 0


def test_d1_wait_wakes_when_task_finishes(dispatchers):
    dispatcher = dispatchers(max_workers=1, max_in_flight=1)
    gate = Gate()
    assert dispatcher.submit(gate.task)
    assert gate.started.wait(WAIT)
    dispatcher.close()
    threading.Timer(0.05, gate.release).start()
    begin = time.monotonic()
    assert dispatcher.wait(WAIT) == 0
    assert time.monotonic() - begin < 2.0  # 任務結束就返回，不是等到 WAIT


def test_d1_wait_with_nothing_running_returns_zero_immediately(dispatchers):
    dispatcher = dispatchers(max_workers=1, max_in_flight=1)
    dispatcher.close()
    begin = time.monotonic()
    assert dispatcher.wait(WAIT) == 0
    assert time.monotonic() - begin < 1.0


@pytest.mark.parametrize("kind", ["bounded", "inline"])
@pytest.mark.parametrize("timeout", [None, -0.1, float("nan"), float("inf"), True, "1"])
def test_d1_wait_requires_finite_non_negative_timeout(dispatchers, kind, timeout):
    dispatcher = dispatchers() if kind == "bounded" else InlineDispatcher()
    dispatcher.close()
    with pytest.raises(ValueError):
        dispatcher.wait(timeout)


def test_d1_shutdown_is_close_then_wait_with_shutdown_budget(dispatchers, monkeypatch):
    dispatcher = dispatchers(max_workers=1, max_in_flight=1, shutdown_wait_s=0.3)
    calls = []
    real_close, real_wait = dispatcher.close, dispatcher.wait
    monkeypatch.setattr(
        dispatcher, "close", lambda: (calls.append("close"), real_close())[1]
    )
    monkeypatch.setattr(
        dispatcher,
        "wait",
        lambda timeout: (calls.append(("wait", timeout)), real_wait(timeout))[1],
    )
    dispatcher.shutdown()
    assert calls == ["close", ("wait", 0.3)]


def test_d1_wait_before_close_raises_with_running_task(dispatchers):
    """F-1：未 close 就 wait → RuntimeError，不等待、不改變狀態。"""
    dispatcher = dispatchers(max_workers=1, max_in_flight=2)
    gate = Gate()
    assert dispatcher.submit(gate.task)
    assert gate.started.wait(WAIT)
    begin = time.monotonic()
    for timeout in (0, WAIT):
        with pytest.raises(RuntimeError):
            dispatcher.wait(timeout)
    assert time.monotonic() - begin < 1.0  # 直接丟例外，不等執行中的任務
    assert dispatcher.in_flight == 1
    assert not dispatcher._closed
    gate.release()
    assert wait_until(lambda: dispatcher.in_flight == 0)
    assert dispatcher.submit(lambda: None)  # 仍可正常使用
    dispatcher.close()
    assert dispatcher.wait(WAIT) == 0


@pytest.mark.parametrize("kind", ["bounded", "inline"])
def test_d1_wait_before_close_raises_when_empty(dispatchers, kind):
    """F-1：沒有任何任務時，未 close 就 wait 也丟 RuntimeError（不能靠空快照回 0）。"""
    dispatcher = dispatchers() if kind == "bounded" else InlineDispatcher()
    with pytest.raises(RuntimeError):
        dispatcher.wait(0)
    dispatcher.close()
    assert dispatcher.wait(0) == 0


def test_d1_inline_wait_before_close_raises_after_task():
    dispatcher = InlineDispatcher()
    ran = []
    assert dispatcher.submit(lambda: ran.append(1))
    with pytest.raises(RuntimeError):
        dispatcher.wait(WAIT)
    assert dispatcher.submit(lambda: ran.append(2))  # 狀態沒有改變
    dispatcher.close()
    assert dispatcher.wait(WAIT) == 0
    assert ran == [1, 2]


def test_d1_inline_dispatcher_close_and_wait():
    dispatcher = InlineDispatcher()
    ran = []
    assert dispatcher.submit(lambda: ran.append(1))
    dispatcher.close()
    dispatcher.close()
    assert dispatcher.submit(lambda: ran.append(2)) is False
    assert dispatcher.wait(0) == 0
    assert dispatcher.wait(WAIT) == 0
    assert ran == [1]


# ---------------------------------------------------------------- InlineDispatcher（測試用）


def test_inline_dispatcher_runs_immediately_and_swallows_exceptions(caplog):
    dispatcher = InlineDispatcher()
    ran = []
    assert dispatcher.submit(lambda: ran.append(1))
    assert ran == [1]

    def boom():
        raise RuntimeError("detail")

    with caplog.at_level(logging.WARNING, logger="line_dispatch"):
        assert dispatcher.submit(boom)
    assert "RuntimeError" in caplog.text and "detail" not in caplog.text
    dispatcher.shutdown()
    assert dispatcher.submit(lambda: ran.append(2)) is False
    assert ran == [1]
