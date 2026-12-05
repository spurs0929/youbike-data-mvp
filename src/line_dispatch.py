"""LINE 事件的背景分派器（C2b-2a）：不必在回 200 前完成的工作交給這裡。

時序：submit() 之後任務可能立刻在分派器的執行緒開始，不保證在回 200 之後才開始。
保證的是「回 200 不等背景任務完成」，不是「背景任務在回 200 之後才開始」。

為什麼不用 FastAPI BackgroundTasks：同一個請求的背景任務依序執行；一個 webhook 有多個事件時，
前一個事件處理太久會讓後一個的 reply token 超過 1 分鐘期限。

BoundedDispatcher：
- 全服務共用一個 ThreadPoolExecutor（app 建立時建立、lifespan 結束時 shutdown），不在每次 webhook 建立。
- 名額（執行中＋排隊中）以 BoundedSemaphore 限制；取不到名額時 submit() 立刻回傳 False，
  任務不會執行、不排隊（由呼叫端決定事件狀態）。
- 名額在四種情況都剛好釋放一次：正常完成、任務丟例外、submit 本身失敗、排隊中被取消（服務關閉）。
- 任務漏出來的例外只記類型，不記訊息（可能含使用者輸入或連線字串）。
- done callback（_on_done）只釋放名額、移除 Future、呼叫取消通知，不做 I/O。
- close()：停止接受新任務、取消排隊中的任務（各自呼叫 on_cancel）；不等待。可重複呼叫。
- wait(timeout)：等執行中的任務結束，最多 timeout 秒，回傳還沒結束的任務數；必須在 close()
  之後呼叫，否則丟 RuntimeError（_closed 與 Futures 快照在同一次取得鎖時讀取）。
  timeout 必填、有限（lifespan 用同一個 deadline 分配預算，C2b-2a Patch 2a）。
- shutdown()＝close()＋wait(shutdown_wait_s)，超過時寫 WARNING；之後不再等待
  （執行中的任務不會被強制終止）。可重複呼叫。
  注意：executor.shutdown(cancel_futures=True) 會在呼叫端的執行緒同步觸發 done callback，
  而 _on_done 要取得 self._lock；所以呼叫 executor.shutdown 時不能持有 self._lock（否則死鎖）。

數值（12/3 核准的初始配置，未經壓力測試，MVP 規模）：
- MAX_WORKERS 4 與連線池 max_size 4 相同；但執行緒與連線都和其他工作共用，
  不保證固定查詢一定有可用的執行緒或連線。
- MAX_IN_FLIGHT 16：限制排隊事件佔用的記憶體與等待時間。
- 這些限制都是「每個程序」：目前 uvicorn --workers 1 等於全域；改成 N 個 worker 就乘以 N。
- submit() 回傳 False 有三種情況：名額不足、分派器已關閉、executor 提交失敗。

InlineDispatcher：在呼叫端的執行緒直接執行（只供測試，讓結果在請求返回前就確定）。
"""

from __future__ import annotations

import logging
import math
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import wait as wait_futures
from typing import Protocol

logger = logging.getLogger(__name__)

MAX_WORKERS = 4
MAX_IN_FLIGHT = 16
SHUTDOWN_WAIT_S = 5.0
THREAD_NAME_PREFIX = "line-event"

Task = Callable[[], None]


class Dispatcher(Protocol):
    def submit(self, task: Task, on_cancel: Task | None = None) -> bool:
        """送出任務；名額不足或已關閉時回傳 False（任務不會執行）。"""
        ...

    def close(self) -> None: ...

    def wait(self, timeout: float) -> int: ...

    def shutdown(self) -> None: ...


def _check_timeout(timeout: object) -> float:
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout < 0
    ):
        raise ValueError("timeout 必須是有限的非負數")
    return timeout


class _SlotRelease:
    """一個名額的釋放動作；重複呼叫只釋放一次。"""

    __slots__ = ("_done", "_lock", "_semaphore")

    def __init__(self, semaphore: threading.BoundedSemaphore):
        self._semaphore = semaphore
        self._lock = threading.Lock()
        self._done = False

    def __call__(self) -> None:
        with self._lock:
            if self._done:
                return
            self._done = True
        self._semaphore.release()


def _call_quietly(callback: Task | None, label: str) -> None:
    if callback is None:
        return
    try:
        callback()
    except Exception as exc:  # noqa: BLE001 — callback 失敗不能影響名額釋放
        logger.warning("LINE 分派：%s失敗（%s）", label, type(exc).__name__)


class BoundedDispatcher:
    """有界的執行緒池分派器（見模組說明）。執行緒安全。"""

    def __init__(
        self,
        *,
        max_workers: int = MAX_WORKERS,
        max_in_flight: int = MAX_IN_FLIGHT,
        shutdown_wait_s: float = SHUTDOWN_WAIT_S,
    ):
        if type(max_workers) is not int or max_workers < 1:
            raise ValueError("max_workers 必須是正整數")
        if type(max_in_flight) is not int or max_in_flight < max_workers:
            raise ValueError("max_in_flight 必須是整數且不小於 max_workers")
        self._max_in_flight = max_in_flight
        self._slots = threading.BoundedSemaphore(max_in_flight)
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix=THREAD_NAME_PREFIX
        )
        self._shutdown_wait_s = shutdown_wait_s
        self._lock = threading.Lock()
        self._futures: set[Future] = set()
        self._closed = False

    def __repr__(self) -> str:
        return f"BoundedDispatcher(in_flight={self.in_flight}/{self._max_in_flight})"

    @property
    def in_flight(self) -> int:
        """目前佔用的名額數（執行中＋排隊中）；只供測試與診斷。"""
        with self._lock:
            return len(self._futures)

    def submit(self, task: Task, on_cancel: Task | None = None) -> bool:
        if not self._slots.acquire(blocking=False):
            return False
        release = _SlotRelease(self._slots)
        try:
            with self._lock:
                if self._closed:
                    raise RuntimeError("dispatcher 已關閉")
                future = self._executor.submit(task)
                self._futures.add(future)
        except Exception:  # noqa: BLE001 — submit 失敗：釋放名額，任務不會執行
            release()
            return False
        # Future 若在這之前已完成，callback 會在本執行緒立即執行；此時已不持有 self._lock
        future.add_done_callback(lambda done: self._on_done(done, release, on_cancel))
        return True

    def _on_done(
        self, future: Future, release: _SlotRelease, on_cancel: Task | None
    ) -> None:
        try:
            if future.cancelled():
                _call_quietly(on_cancel, "取消通知")
            else:
                exc = future.exception()
                if exc is not None:
                    logger.warning(
                        "LINE 分派：任務未處理的例外（%s）", type(exc).__name__
                    )
        finally:
            with self._lock:
                self._futures.discard(future)
            release()

    def close(self) -> None:
        """停止接受新任務、取消排隊中的任務；不等待執行中的任務。可重複呼叫。"""
        with self._lock:
            self._closed = True
        # 不持有 self._lock：cancel_futures=True 會在這個執行緒同步呼叫 _on_done（見模組說明）
        self._executor.shutdown(wait=False, cancel_futures=True)

    def wait(self, timeout: float) -> int:
        """等執行中的任務結束，最多 timeout 秒；回傳還沒結束的任務數。

        必須在 close() 之後呼叫，否則丟 RuntimeError：快照之後若還能送出新任務，
        回傳 0 也不代表沒有任務在執行。_closed 與快照在同一次取得鎖時讀取。
        """
        _check_timeout(timeout)
        with self._lock:
            if not self._closed:
                raise RuntimeError("wait() 必須在 close() 之後呼叫")
            running = list(self._futures)
        _, not_done = wait_futures(running, timeout=timeout)
        return len(not_done)

    def shutdown(self) -> None:
        """close()＋wait(shutdown_wait_s)；超過時寫 WARNING。可重複呼叫。"""
        self.close()
        remaining = self.wait(self._shutdown_wait_s)
        if remaining:
            logger.warning(
                "LINE 分派：關閉時仍有 %d 個任務執行中（等待 %.0f 秒後不再等待）",
                remaining,
                self._shutdown_wait_s,
            )


class InlineDispatcher:
    """在呼叫端的執行緒直接執行任務（只供測試：讓結果在請求返回前就確定）。

    與 BoundedDispatcher 相同：任務漏出來的例外只記類型，不往外丟。
    """

    def __init__(self) -> None:
        self.closed = False

    def submit(self, task: Task, on_cancel: Task | None = None) -> bool:
        if self.closed:
            return False
        try:
            task()
        except Exception as exc:  # noqa: BLE001
            logger.warning("LINE 分派：任務未處理的例外（%s）", type(exc).__name__)
        return True

    def close(self) -> None:
        self.closed = True

    def wait(self, timeout: float) -> int:
        """任務在 submit() 內就已執行完，沒有需要等待的任務。

        契約與 BoundedDispatcher 相同：必須在 close() 之後呼叫，否則丟 RuntimeError。
        """
        _check_timeout(timeout)
        if not self.closed:
            raise RuntimeError("wait() 必須在 close() 之後呼叫")
        return 0

    def shutdown(self) -> None:
        self.close()
