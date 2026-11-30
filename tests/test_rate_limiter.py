"""Tests for src/rate_limiter.py（LINE-2c）。

不需要真的 Redis：Redis 實作用 fakeredis（在記憶體裡模擬 Redis 指令，含 MULTI／EXEC 與 EXPIRE NX）。
真 Redis 的整合測試之後放在 GitHub Actions。
"""

import fakeredis
import pytest
import redis
from redis.connection import UnixDomainSocketConnection

from rate_limiter import (
    KEY_TTL_SECONDS,
    POOL_WAIT_SECONDS,
    RATE_LIMIT_MAX,
    REDIS_MAX_CONNECTIONS,
    InMemoryRateLimiter,
    RateLimitDecision,
    RateLimiter,
    RateLimiterUnavailableError,
    RedisRateLimiter,
    build_redis_client,
    decide,
    rate_limit_key,
    read_redis_url,
    validate_redis_url,
    window_of,
)

HASH_A = "a" * 64
HASH_B = "b" * 64
# 2026-11-30 00:10:30 UTC 的 Unix 秒數；÷ 60 ＝ 29,933,290.5 → 時間窗 29,933,290
NOW = 1_795_997_430.0
WINDOW = 29_933_290

ALLOWED = RateLimitDecision.ALLOWED
FIRST = RateLimitDecision.EXCEEDED_FIRST
EXCEEDED = RateLimitDecision.EXCEEDED


@pytest.fixture
def fake():
    return fakeredis.FakeRedis()


@pytest.fixture(params=["redis", "memory"])
def limiter_factory(request, fake):
    """兩種實作跑同一組規則測試。"""

    def make(limit=RATE_LIMIT_MAX):
        if request.param == "redis":
            return RedisRateLimiter(fake, limit=limit)
        return InMemoryRateLimiter(limit=limit)

    return make


# ================================================================ 純函式


def test_window_of_example_and_boundaries():
    assert window_of(NOW) == WINDOW
    start = WINDOW * 60  # 00:10:00
    assert window_of(start) == WINDOW
    assert window_of(start + 59.999) == WINDOW
    assert window_of(start + 60) == WINDOW + 1
    assert window_of(start - 0.001) == WINDOW - 1


@pytest.mark.parametrize(
    "count, expected",
    [(1, ALLOWED), (10, ALLOWED), (11, FIRST), (12, EXCEEDED), (1000, EXCEEDED)],
)
def test_decide_with_default_limit(count, expected):
    assert RATE_LIMIT_MAX == 10
    assert decide(count) is expected


def test_rate_limit_key_format_and_rejects_raw_user_id():
    assert rate_limit_key(HASH_A, WINDOW) == f"yb:rl:{HASH_A}:{WINDOW}"
    for bad in ("U" + "0" * 32, "A" * 64, "a" * 63, "", None):
        with pytest.raises(ValueError):
            rate_limit_key(bad, WINDOW)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"limit": 0},
        {"limit": True},
        {"window_seconds": 0},
        {"ttl_seconds": 30},  # 小於時間窗
        {"limit": 2.5},
    ],
)
def test_redis_limiter_rejects_bad_settings(fake, kwargs):
    with pytest.raises(ValueError):
        RedisRateLimiter(fake, **kwargs)


def test_read_redis_url():
    assert read_redis_url({}) is None
    assert read_redis_url({"YOUBIKE_REDIS_URL": "  "}) is None
    assert read_redis_url({"YOUBIKE_REDIS_URL": " unix:///x.sock "}) == "unix:///x.sock"


# ================================================================ 兩種實作共用的規則


def test_both_implementations_follow_protocol(fake):
    assert isinstance(RedisRateLimiter(fake), RateLimiter)
    assert isinstance(InMemoryRateLimiter(), RateLimiter)


def test_counts_within_window(limiter_factory):
    limiter = limiter_factory(limit=3)
    results = [limiter.hit(HASH_A, NOW) for _ in range(6)]
    assert results == [ALLOWED, ALLOWED, ALLOWED, FIRST, EXCEEDED, EXCEEDED]


def test_users_are_counted_separately(limiter_factory):
    limiter = limiter_factory(limit=1)
    assert limiter.hit(HASH_A, NOW) is ALLOWED
    assert limiter.hit(HASH_A, NOW) is FIRST
    assert limiter.hit(HASH_B, NOW) is ALLOWED


def test_new_window_starts_from_zero(limiter_factory):
    limiter = limiter_factory(limit=1)
    start = WINDOW * 60
    assert limiter.hit(HASH_A, start + 59) is ALLOWED
    assert limiter.hit(HASH_A, start + 59.5) is FIRST
    # 已知限制：下一秒換時間窗，計數重來（邊界最多放行 2 倍）
    assert limiter.hit(HASH_A, start + 60) is ALLOWED


# ================================================================ Redis 實作


def test_redis_sets_ttl_once_with_nx(fake):
    limiter = RedisRateLimiter(fake)
    key = f"yb:rl:{HASH_A}:{WINDOW}"
    limiter.hit(HASH_A, NOW)
    assert fake.ttl(key) == KEY_TTL_SECONDS
    # 模擬時間經過：TTL 剩 50 秒。之後的訊息不可把 TTL 重設回 120（EXPIRE … NX）
    fake.expire(key, 50)
    limiter.hit(HASH_A, NOW)
    assert 0 < fake.ttl(key) <= 50
    assert int(fake.get(key)) == 2


def test_redis_uses_one_transaction(fake, monkeypatch):
    sent = []
    real_pipeline = fake.pipeline

    def spy_pipeline(*args, **kwargs):
        sent.append(kwargs.get("transaction", args[0] if args else True))
        return real_pipeline(*args, **kwargs)

    monkeypatch.setattr(fake, "pipeline", spy_pipeline)
    RedisRateLimiter(fake).hit(HASH_A, NOW)
    assert sent == [True]


def test_redis_connection_error_is_unavailable():
    server = fakeredis.FakeServer()
    server.connected = False
    limiter = RedisRateLimiter(fakeredis.FakeRedis(server=server))
    with pytest.raises(RateLimiterUnavailableError):
        limiter.hit(HASH_A, NOW)
    assert limiter.ping() is False


@pytest.mark.parametrize(
    "error",
    [
        redis.exceptions.ResponseError(
            "OOM command not allowed when used memory > 'maxmemory'"
        ),
        redis.exceptions.TimeoutError("Timeout reading from socket"),
        redis.exceptions.ConnectionError("Connection closed by server."),
        OSError("broken pipe"),
    ],
)
def test_redis_errors_are_unavailable_and_not_retried(fake, monkeypatch, error):
    calls = []

    class BrokenPipeline:
        def __init__(self, *args, **kwargs):
            pass

        def incr(self, key):
            pass

        def expire(self, key, ttl, nx=False):
            pass

        def execute(self):
            calls.append(1)
            raise error

    monkeypatch.setattr(fake, "pipeline", BrokenPipeline)
    with pytest.raises(RateLimiterUnavailableError) as info:
        RedisRateLimiter(fake).hit(HASH_A, NOW)
    assert len(calls) == 1  # 結果不確定時不重試
    assert "maxmemory" not in str(info.value)  # 只帶例外類型


def test_redis_ping(fake):
    assert RedisRateLimiter(fake).ping() is True


# ================================================================ 用戶端設定：不自動重試


def test_build_redis_client_settings():
    client = build_redis_client("unix:///run/redis/redis-server.sock?db=0")
    kwargs = client.connection_pool.connection_kwargs
    assert client.connection_pool.connection_class is UnixDomainSocketConnection
    assert kwargs["path"] == "/run/redis/redis-server.sock"
    assert kwargs["socket_timeout"] == 0.2
    assert kwargs["socket_connect_timeout"] == 0.2
    assert client.get_retry().get_retries() == 0
    assert kwargs["retry"].get_retries() == 0
    assert type(client.connection_pool) is redis.BlockingConnectionPool
    assert client.connection_pool.max_connections == REDIS_MAX_CONNECTIONS == 8
    assert client.connection_pool.timeout == POOL_WAIT_SECONDS == 0.2


def test_build_redis_client_tries_to_connect_only_once(monkeypatch):
    """redis-py 預設會自動重試（8.2.0 實測 10 次）；這裡必須只嘗試 1 次。"""
    attempts = []

    def refuse(self):
        attempts.append(1)
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr(UnixDomainSocketConnection, "_connect", refuse)
    limiter = RedisRateLimiter(build_redis_client("unix:///nonexistent/redis.sock"))
    with pytest.raises(RateLimiterUnavailableError):
        limiter.hit(HASH_A, NOW)
    assert len(attempts) == 1


@pytest.mark.parametrize(
    "url",
    [
        "redis://127.0.0.1:6379/0",  # TCP
        "redis:///0",  # TCP（不寫主機時 redis-py 預設連 localhost:6379）
        "rediss://ybapi:secret@cache.example:6380/0",  # TLS
        "ftp://example/0",
        "unix://localhost/run/redis/redis-server.sock",  # 指定主機
        "unix://",
        "unix:///run/redis/",
        "unix://run/redis/redis-server.sock",  # 「run」會被當成主機
        "unix:///run/redis/redis-server.sock?socket_timeout=5",
        "unix:///run/redis/redis-server.sock?socket_connect_timeout=9",
        "unix:///run/redis/redis-server.sock?db=0&socket_timeout=5",
        "unix:///run/redis/redis-server.sock?retry_on_timeout=true",
        "unix:///run/redis/redis-server.sock?max_connections=1000",
        "unix:///run/redis/redis-server.sock?db=0&db=1",  # 重複
        "unix:///run/redis/redis-server.sock?db=a",
        "unix:///run/redis/redis-server.sock?db=-1",
        "unix:///run/redis/redis-server.sock?db",
        "unix:///run/redis/redis-server.sock#frag",
        "unix://[bad/x",
    ],
)
def test_redis_url_is_restricted_to_unix_socket(url):
    # 第一道：URL 驗證本身就要拒絕（不能只靠建立後的第二道檢查）
    with pytest.raises(ValueError) as info:
        validate_redis_url(url)
    assert "secret" not in str(info.value) and "cache.example" not in str(info.value)
    with pytest.raises(ValueError) as info:
        build_redis_client(url)
    assert "secret" not in str(info.value) and "cache.example" not in str(info.value)


@pytest.mark.parametrize(
    "url",
    [
        "unix:///run/redis/redis-server.sock",
        "unix:///run/redis/redis-server.sock?db=0",
        "unix:///run/redis/redis-server.sock?db=3",
        "unix://ybapi:p%40ss@/run/redis/redis-server.sock?db=0",  # ACL 帳號密碼
        "  unix:///run/redis/redis-server.sock?db=0  ",
    ],
)
def test_redis_url_accepts_unix_socket_with_db_and_credentials(url):
    validate_redis_url(url)
    client = build_redis_client(url)
    kwargs = client.connection_pool.connection_kwargs
    assert kwargs["path"] == "/run/redis/redis-server.sock"
    assert kwargs["socket_timeout"] == kwargs["socket_connect_timeout"] == 0.2


def test_redis_url_credentials_are_passed_to_client():
    client = build_redis_client("unix://ybapi:p%40ss@/run/redis/redis-server.sock?db=0")
    kwargs = client.connection_pool.connection_kwargs
    assert (kwargs["username"], kwargs["password"]) == ("ybapi", "p@ss")


def test_pool_exhaustion_fails_closed_after_short_wait(monkeypatch):
    """連線池 8 條都在使用中：第 9 個請求最多等 POOL_WAIT_SECONDS，之後回報無法使用。"""
    import time

    monkeypatch.setattr(UnixDomainSocketConnection, "connect", lambda self: None)
    client = build_redis_client("unix:///run/redis/redis-server.sock")
    pool = client.connection_pool
    held = [pool.get_connection() for _ in range(REDIS_MAX_CONNECTIONS)]
    started = time.monotonic()
    with pytest.raises(RateLimiterUnavailableError):
        RedisRateLimiter(client).hit(HASH_A, NOW)
    elapsed = time.monotonic() - started
    assert POOL_WAIT_SECONDS * 0.9 <= elapsed < 2
    for conn in held:
        pool.release(conn)


# ================================================================ 記憶體實作


def test_in_memory_unavailable():
    limiter = InMemoryRateLimiter(available=False)
    with pytest.raises(RateLimiterUnavailableError):
        limiter.hit(HASH_A, NOW)
    assert limiter.hits == 0


def test_effective_settings_are_checked_even_if_url_validation_is_bypassed(monkeypatch):
    """第二道檢查：就算 URL 驗證被拿掉，URL 參數蓋掉逾時、或改成 TCP，建立用戶端時仍會被拒。"""
    import rate_limiter

    monkeypatch.setattr(rate_limiter, "validate_redis_url", lambda url: None)
    for url in (
        "unix:///run/redis/redis-server.sock?socket_timeout=5",
        "redis://127.0.0.1:6379/0",
    ):
        with pytest.raises(ValueError):
            build_redis_client(url)
