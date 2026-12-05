"""LLM 准入與停止控制（C2b-2a Patch 2a，Session 1）：LlmGate、Permit、_GatedModelClient。

本模組只管「誰可以開始 LLM 任務、誰可以開始一次模型呼叫、停止時還有幾個呼叫在進行」，
不做任何 I/O，也還沒有接進 webhook（Patch 2b 才接）。

LlmGate：
- 一把 threading.Lock（加上同一把鎖的 Condition）保護全部計數與每個 Permit 的狀態。
  鎖內只做計數與狀態轉移，不呼叫模型、不碰資料庫、不寫日誌；模型呼叫一律在鎖外。
- 兩個線性化點：
  ① try_admit()：「檢查 closing／全站名額／個人名額＋登記」在同一次取得鎖時完成。
  ② Permit.model_call() 進入時：「檢查 closing＋登記 active_calls」在同一次取得鎖時完成。
  close() 也在同一把鎖內設定 closing，所以每個准入或模型呼叫只會是兩種情況之一：
  在 close() 之前已登記（停止流程用 wait_calls() 看得到），或在之後才來（一定被拒絕）。
- 保證的是「close() 之後不會有新的模型呼叫取得准入」，不保證「close() 之後不再送出 HTTP」：
  close() 之前已取得准入的呼叫，可能在 close() 之後才真正送出請求（由停止流程等待或盡力中止）。
- 名額都是「每個程序」：目前 uvicorn 只有一個 worker。
- wait_calls() 只等進行中的模型呼叫（active_calls），不等 Permit 釋放；timeout 必填、有限。

計數不變量（每次狀態轉移後都成立）：
    0 ≤ active_calls ≤ permits ≤ global_limit
    sum(active_users.values()) == permits，且每位使用者的計數在 1..user_limit 之間

Permit 狀態機（字串常數；轉移與計數在 gate 的同一把鎖內完成）：
    ADMITTED ──model_call() 進入──▶ CALL_ACTIVE ──離開（finally）──▶ ADMITTED
    ADMITTED ──release()──▶ RELEASED（終止狀態）
    CALL_ACTIVE ──release()──▶ RELEASE_PENDING ──離開（finally）──▶ RELEASED

    | 離開時狀態      | active_calls | permits／使用者計數 | 下一狀態 |
    | CALL_ACTIVE     | −1           | 不變                | ADMITTED |
    | RELEASE_PENDING | −1           | −1                  | RELEASED |
    | 其他            | 不變         | 不變                | 不變     |

- 進入模型呼叫時，Permit 不是 ADMITTED（RELEASED、CALL_ACTIVE、RELEASE_PENDING）→ PermitStateError
  （程式錯誤，不呼叫 client，計數不變）；gate 已 close → LlmShuttingDown（計數不變）。
- 呼叫中 release() 不提前釋放名額：改成 RELEASE_PENDING，等呼叫離開時才釋放。
- release() 可重複呼叫，第二次起是 no-op。

_GatedModelClient：包住共用的 ModelClient，每次 create() 都經過 permit.model_call()。
LlmShuttingDown 與 PermitStateError 由 llm_agent 當成模型呼叫失敗（model_error，只記類別名稱）。
"""

from __future__ import annotations

import math
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from typing import Any

from llm_agent import ModelClient, ModelResponse

DEFAULT_GLOBAL_LIMIT = 2  # 6.0a 核准：每個程序同時最多 2 個 LLM 任務
DEFAULT_USER_LIMIT = 1  # 6.0a 核准：每位使用者同時最多 1 個 LLM 任務

# Permit 狀態
ADMITTED = "admitted"
CALL_ACTIVE = "call_active"
RELEASE_PENDING = "release_pending"
RELEASED = "released"


class AdmitRejection(Enum):
    BUSY = "busy"  # 全站或個人名額已滿
    SHUTTING_DOWN = "shutting_down"  # gate 已 close


class LlmShuttingDown(RuntimeError):
    """gate 已 close：不准開始新的模型呼叫。"""


class PermitStateError(RuntimeError):
    """Permit 被誤用（已釋放後再呼叫、同一個 Permit 重入）。屬於程式錯誤。"""


@dataclass(frozen=True)
class GateStats:
    """同一次取得鎖時讀到的計數（一致的快照）。"""

    closing: bool
    permits: int
    active_calls: int
    active_users: Mapping[str, int]


def _check_limit(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} 必須是正整數")
    return value


class LlmGate:
    def __init__(
        self,
        global_limit: int = DEFAULT_GLOBAL_LIMIT,
        user_limit: int = DEFAULT_USER_LIMIT,
    ) -> None:
        self._global_limit = _check_limit("global_limit", global_limit)
        self._user_limit = _check_limit("user_limit", user_limit)
        if self._user_limit > self._global_limit:
            raise ValueError("user_limit 不可大於 global_limit")
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        self._closing = False
        self._permits = 0
        self._active_calls = 0
        self._active_users: dict[str, int] = {}  # 逐使用者計數（支援 user_limit > 1）

    def try_admit(self, user_hash: str) -> Permit | AdmitRejection:
        """非阻塞取得一個 LLM 任務名額；取不到就立刻回拒絕原因，不排隊。"""
        if not isinstance(user_hash, str) or not user_hash:
            raise ValueError("user_hash 必須是非空字串")
        with self._lock:  # 線性化點 ①
            if self._closing:
                return AdmitRejection.SHUTTING_DOWN
            held = self._active_users.get(user_hash, 0)
            if self._permits >= self._global_limit or held >= self._user_limit:
                return AdmitRejection.BUSY
            self._permits += 1
            self._active_users[user_hash] = held + 1
            return Permit(self, user_hash)

    def close(self) -> None:
        """之後的 try_admit() 與模型呼叫一律拒絕。可重複呼叫。"""
        with self._lock:
            self._closing = True
            self._changed.notify_all()

    def wait_calls(self, timeout: float) -> int:
        """等進行中的模型呼叫歸零，最多 timeout 秒；回傳還沒結束的呼叫數。

        只等 active_calls，不等 Permit 釋放（已取得准入但沒有在呼叫模型的任務不算）。
        """
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout < 0
        ):
            raise ValueError("timeout 必須是有限的非負數")
        with self._changed:
            self._changed.wait_for(lambda: self._active_calls == 0, timeout)
            return self._active_calls

    def stats(self) -> GateStats:
        with self._lock:
            return GateStats(
                closing=self._closing,
                permits=self._permits,
                active_calls=self._active_calls,
                active_users=dict(self._active_users),
            )

    # ---- 以下只在持有 self._lock 時呼叫

    def _free_slot_locked(self, user_hash: str) -> None:
        self._permits -= 1
        held = self._active_users[user_hash] - 1
        if held:
            self._active_users[user_hash] = held
        else:
            del self._active_users[user_hash]


class Permit:
    """一個 LLM 任務的名額。由 LlmGate.try_admit() 建立；任務最外層的 finally 必須 release()。"""

    __slots__ = ("_gate", "_state", "_user_hash")

    def __init__(self, gate: LlmGate, user_hash: str) -> None:
        self._gate = gate
        self._user_hash = user_hash
        self._state = ADMITTED

    @property
    def state(self) -> str:
        with self._gate._lock:
            return self._state

    @contextmanager
    def model_call(self) -> Iterator[None]:
        """包住一次模型呼叫；進入被拒絕時丟例外，不執行 with 區塊。"""
        self._enter()
        try:
            yield
        finally:
            self._exit()

    def release(self) -> None:
        gate = self._gate
        with gate._lock:
            if self._state == ADMITTED:
                gate._free_slot_locked(self._user_hash)
                self._state = RELEASED
                gate._changed.notify_all()
            elif self._state == CALL_ACTIVE:
                self._state = RELEASE_PENDING  # 呼叫結束時才釋放名額
            # RELEASE_PENDING、RELEASED：no-op

    def _enter(self) -> None:
        gate = self._gate
        with gate._lock:  # 線性化點 ②
            if self._state != ADMITTED:
                raise PermitStateError(f"Permit 狀態為 {self._state}，不能開始模型呼叫")
            if gate._closing:
                raise LlmShuttingDown("LLM 已停止接受新的模型呼叫")
            gate._active_calls += 1
            self._state = CALL_ACTIVE

    def _exit(self) -> None:
        gate = self._gate
        with gate._lock:
            if self._state == CALL_ACTIVE:
                gate._active_calls -= 1
                self._state = ADMITTED
            elif self._state == RELEASE_PENDING:
                gate._active_calls -= 1
                gate._free_slot_locked(self._user_hash)
                self._state = RELEASED
            else:
                return
            gate._changed.notify_all()


class _GatedModelClient:
    """每次 create() 都經過 permit.model_call()；client 可多個任務共用，Permit 每個任務一個。"""

    def __init__(self, client: ModelClient, permit: Permit) -> None:
        self._client = client
        self._permit = permit

    def create(
        self,
        *,
        instructions: str,
        input_items: list[dict[str, Any]],
        tools: Sequence[Mapping[str, Any]] | None,
        max_output_tokens: int,
        timeout: float,
    ) -> ModelResponse:
        with self._permit.model_call():
            return self._client.create(
                instructions=instructions,
                input_items=input_items,
                tools=tools,
                max_output_tokens=max_output_tokens,
                timeout=timeout,
            )
