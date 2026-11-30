"""LINE Bot 的每位使用者限流（LINE-2c；設計文件 claude/youbike-notes-2026-11-29-line2-design.md 第三～五節）。

- 固定時間窗（fixed window）：每位使用者每 RATE_LIMIT_WINDOW_SECONDS 秒最多 RATE_LIMIT_MAX 則。
  時間窗編號 = floor(現在的 Unix 秒數 / 時間窗秒數)；換時間窗就換 key，計數自然從 0 開始。
  已知限制：時間窗邊界前後最多放行 2 倍上限（demo 可接受，見 README）。
- 判斷：計數 ≤ 上限 → ALLOWED；剛好上限 + 1 → EXCEEDED_FIRST（回一次「太頻繁」）；更大 → EXCEEDED（不回覆）。
- 後端無法使用 → 丟 RateLimiterUnavailableError，由 webhook fail-closed（回固定訊息、事件改為 failed）。

實作：
- `RedisRateLimiter`：正式環境。一個 `MULTI`／`EXEC` 交易送 `INCR` 與 `EXPIRE key 120 NX`。
  - Redis 交易沒有 rollback；`EXEC` 之前斷線則整批不執行。
  - `EXPIRE … NX`（Redis 7.0 起）：只有 key 還沒有過期時間時才設定，同一時間窗的後續訊息不會重設 TTL。
  - 任何 Redis 錯誤（連線失敗、逾時、`noeviction` 記憶體已滿、`EXEC` 結果不確定）都**不重試**，
    直接回報無法使用：重試可能讓 `INCR` 重複執行（INCR 不是冪等的），也會拖慢 fail-closed。
- `build_redis_client()`：redis-py 預設會自動重試（2026-11-30 實測 redis 8.2.0 預設 10 次），
  這裡明確傳入 `Retry(NoBackoff(), 0)`，並以測試確認連線錯誤時只嘗試 1 次。
  - URL 只接受 `unix://`（設計：只用 Unix socket、不開 TCP），query 只允許一個 `db`：
    redis-py 的 URL 參數優先於程式傳入的同名設定（例如 `?socket_timeout=5` 會蓋掉 0.2），所以一律拒絕。
    帳號密碼可寫在 URL（ACL 需要）；任何錯誤訊息都不含 URL。建立後再檢查一次實際生效的設定。
  - 連線池：BlockingConnectionPool，最多 REDIS_MAX_CONNECTIONS 條；借不到連線時最多等 POOL_WAIT_SECONDS，
    等不到 → 無法使用（fail-closed）。
  - 三個逾時各自獨立：借連線等待（0.2 秒）、建立連線（0.2 秒）、單次讀寫（0.2 秒）。
    一次 hit() 可能經過多個階段，**不保證整次在 0.2 秒內完成**；不另設整體期限。
- ACL：redis-py 的 `incr()` 送出的是 `INCRBY key 1`，所以 ACL 必須允許 `+incrby`（不需要 `+incr`）。
  2026-11-30 以真實 Redis 7.0.15 實測：只允許 `+incr` 時限流全部被拒（NoPermissionError）。
  建議的 ACL：`-@all +incrby +expire +multi +exec +ping ~yb:rl:* resetchannels`。
- `InMemoryRateLimiter`：測試用，規則相同，可模擬後端無法使用。

Key：`yb:rl:{user_hash 64 碼}:{時間窗編號}`。只放 HMAC 值，不放原始 LINE userId。

設定：`YOUBIKE_REDIS_URL`（例如 `unix:///run/redis/redis-server.sock?db=0`）。未設定時 webhook 一律 503，
REST API 照常運作（與 LINE 金鑰未設定相同；設計 4.3 原寫「啟動直接停止」，11/30 改為此行為，列入 v1.5）。
"""

from __future__ import annotations

import enum
import math
import os
import re
import threading
from collections.abc import Mapping
from typing import Protocol, runtime_checkable

RATE_LIMIT_MAX = 10  # 每位使用者每個時間窗最多幾則（暫定，2026-11-30）
RATE_LIMIT_WINDOW_SECONDS = 60
KEY_TTL_SECONDS = 120  # 時間窗再多留一個時間窗
KEY_PREFIX = "yb:rl:"
SOCKET_TIMEOUT_SECONDS = 0.2  # 建立連線、單次讀寫各自的上限
REDIS_MAX_CONNECTIONS = 8
POOL_WAIT_SECONDS = 0.2  # 連線池滿時等待可用連線的上限
REDIS_URL_ENV = "YOUBIKE_REDIS_URL"

_USER_HASH_RE = re.compile(r"^[0-9a-f]{64}$")


class RateLimitDecision(enum.Enum):
    ALLOWED = "allowed"
    EXCEEDED_FIRST = "exceeded_first"  # 剛好超過上限的那一次：回「太頻繁」
    EXCEEDED = "exceeded"  # 已經超過：不回覆


class RateLimiterUnavailableError(Exception):
    """限流後端無法使用（連線失敗、逾時、記憶體已滿、結果不確定）。訊息不含連線字串。"""


@runtime_checkable
class RateLimiter(Protocol):
    def hit(self, user_hash: str, now: float) -> RateLimitDecision:
        """計入一則訊息並回傳判斷；後端無法使用時丟 RateLimiterUnavailableError。now 為 Unix 秒數。"""
        ...


def window_of(now: float, window_seconds: int = RATE_LIMIT_WINDOW_SECONDS) -> int:
    """時間窗編號：floor(now / window_seconds)。"""
    return math.floor(now / window_seconds)


def decide(count: int, limit: int = RATE_LIMIT_MAX) -> RateLimitDecision:
    """依 INCR 之後的計數判斷。"""
    if count <= limit:
        return RateLimitDecision.ALLOWED
    if count == limit + 1:
        return RateLimitDecision.EXCEEDED_FIRST
    return RateLimitDecision.EXCEEDED


def rate_limit_key(user_hash: str, window: int) -> str:
    if not isinstance(user_hash, str) or not _USER_HASH_RE.match(user_hash):
        raise ValueError(
            "user_hash 必須是 64 碼小寫十六進位（HMAC），不可傳入原始 LINE userId"
        )
    return f"{KEY_PREFIX}{user_hash}:{window}"


def _check_settings(limit: int, window_seconds: int, ttl_seconds: int) -> None:
    for name, value in (
        ("limit", limit),
        ("window_seconds", window_seconds),
        ("ttl_seconds", ttl_seconds),
    ):
        if type(value) is not int or value < 1:
            raise ValueError(f"{name} 必須是正整數")
    if ttl_seconds < window_seconds:
        raise ValueError("ttl_seconds 不可小於 window_seconds")


# ---------------------------------------------------------------- Redis


def read_redis_url(environ: Mapping[str, str] | None = None) -> str | None:
    """讀 YOUBIKE_REDIS_URL；未設定或空白時回傳 None。"""
    env = os.environ if environ is None else environ
    return env.get(REDIS_URL_ENV, "").strip() or None


def validate_redis_url(url: str) -> None:
    """只接受 unix://（可含帳號密碼）、絕對路徑、query 最多一個 db=<數字>。

    不合格時丟 ValueError；訊息只描述原因，不含 URL（可能帶密碼）。
    """
    from urllib.parse import parse_qsl, urlsplit

    try:
        parts = urlsplit(url.strip())
        query = parse_qsl(
            parts.query, keep_blank_values=True, strict_parsing=bool(parts.query)
        )
        hostname = parts.hostname
    except ValueError:
        raise ValueError("Redis URL 無法解析") from None
    if parts.scheme != "unix":
        raise ValueError("Redis URL 只允許 unix://（Unix socket），不允許 TCP 或 TLS")
    if hostname:
        raise ValueError("Unix socket URL 不可指定主機")
    if not parts.path.startswith("/") or parts.path.endswith("/"):
        raise ValueError("Unix socket 路徑必須是絕對路徑的檔案")
    if parts.fragment:
        raise ValueError("Redis URL 不可含 #")
    names = [name for name, _ in query]
    if any(name != "db" for name in names):
        raise ValueError("Redis URL 參數只允許 db（逾時等設定不可由 URL 覆寫）")
    if len(names) > 1:
        raise ValueError("Redis URL 參數 db 不可重複")
    if query and not query[0][1].isdigit():
        raise ValueError("Redis URL 參數 db 必須是非負整數")


def build_redis_client(url: str):
    """建立同步 redis 用戶端（不在這裡連線，第一個指令時才連）。

    驗證 URL → 有界連線池（停用自動重試、逾時 0.2 秒）→ 再檢查一次實際生效的設定。
    任何不符都丟 ValueError（訊息不含 URL）。
    """
    import redis
    from redis.backoff import NoBackoff
    from redis.connection import BlockingConnectionPool, UnixDomainSocketConnection
    from redis.retry import Retry

    validate_redis_url(url)
    pool = BlockingConnectionPool.from_url(
        url.strip(),
        max_connections=REDIS_MAX_CONNECTIONS,
        timeout=POOL_WAIT_SECONDS,
        retry=Retry(NoBackoff(), 0),
        retry_on_timeout=False,
        socket_timeout=SOCKET_TIMEOUT_SECONDS,
        socket_connect_timeout=SOCKET_TIMEOUT_SECONDS,
    )
    client = redis.Redis(connection_pool=pool, retry=Retry(NoBackoff(), 0))

    kwargs = pool.connection_kwargs
    if (
        pool.connection_class is not UnixDomainSocketConnection
        or kwargs.get("socket_timeout") != SOCKET_TIMEOUT_SECONDS
        or kwargs.get("socket_connect_timeout") != SOCKET_TIMEOUT_SECONDS
        or kwargs["retry"].get_retries() != 0
        or client.get_retry().get_retries() != 0
        or pool.max_connections != REDIS_MAX_CONNECTIONS
        or pool.timeout != POOL_WAIT_SECONDS
    ):
        raise ValueError("Redis 用戶端設定不符預期（Unix socket、逾時、重試或連線池）")
    return client


class RedisRateLimiter:
    """以 Redis 的 INCR＋EXPIRE NX 實作固定時間窗限流。"""

    def __init__(
        self,
        client,
        *,
        limit: int = RATE_LIMIT_MAX,
        window_seconds: int = RATE_LIMIT_WINDOW_SECONDS,
        ttl_seconds: int = KEY_TTL_SECONDS,
    ):
        _check_settings(limit, window_seconds, ttl_seconds)
        self._client = client
        self._limit = limit
        self._window_seconds = window_seconds
        self._ttl_seconds = ttl_seconds

    def hit(self, user_hash: str, now: float) -> RateLimitDecision:
        from redis.exceptions import RedisError

        key = rate_limit_key(user_hash, window_of(now, self._window_seconds))
        try:
            pipe = self._client.pipeline(transaction=True)
            pipe.incr(key)
            pipe.expire(key, self._ttl_seconds, nx=True)
            count, _ = pipe.execute()
        except (RedisError, OSError) as exc:
            # 不重試：EXEC 結果不確定時，INCR 可能已經生效
            raise RateLimiterUnavailableError(type(exc).__name__) from None
        if type(count) is not int:
            raise RateLimiterUnavailableError("unexpected INCR result")
        return decide(count, self._limit)

    def ping(self) -> bool:
        """後端是否可用（之後給 /ready/line 用）；任何錯誤都回傳 False。"""
        from redis.exceptions import RedisError

        try:
            return bool(self._client.ping())
        except (RedisError, OSError):
            return False


# ---------------------------------------------------------------- 記憶體（測試用）


class InMemoryRateLimiter:
    """測試用：規則與 RedisRateLimiter 相同；available=False 時模擬後端無法使用。執行緒安全。"""

    def __init__(
        self,
        *,
        limit: int = RATE_LIMIT_MAX,
        window_seconds: int = RATE_LIMIT_WINDOW_SECONDS,
        available: bool = True,
    ):
        _check_settings(limit, window_seconds, max(window_seconds, KEY_TTL_SECONDS))
        self._limit = limit
        self._window_seconds = window_seconds
        self.available = available
        self.counts: dict[str, int] = {}
        self.hits = 0
        self._lock = threading.Lock()

    def hit(self, user_hash: str, now: float) -> RateLimitDecision:
        key = rate_limit_key(user_hash, window_of(now, self._window_seconds))
        with self._lock:
            if not self.available:
                raise RateLimiterUnavailableError("unavailable")
            self.hits += 1
            self.counts[key] = self.counts.get(key, 0) + 1
            return decide(self.counts[key], self._limit)
