"""LINE-2c：真實 Redis（Unix socket＋ACL）整合測試。

fakeredis 無法驗證真實 Redis 的 ACL、Unix socket 權限與認證：2026-11-30 實測發現 redis-py 的 incr()
送出 INCRBY，只允許 +incr 的 ACL 會把限流全部擋掉，這種問題只有真實 Redis 測得出來。

需要兩個環境變數（與資料庫測試相同的規則）：

    YOUBIKE_TEST_REDIS_URL        API 使用的受限帳號，例如 unix://ybapi:<密碼>@/run/redis/redis-server.sock?db=0
    YOUBIKE_TEST_REDIS_ADMIN_URL  測試用的管理帳號（讀計數與 TTL、ACL DRYRUN），例如 unix://admin:<密碼>@/...

- 兩個都沒設定：整個檔案 skip（Windows 本機的預設情況）。
- 只設定其中一個、連不上、帳號密碼錯誤或 ACL 不符：測試失敗，不 skip。
- 不污染正式資料：每個測試用隨機產生的 64 碼 key（HMAC 格式），只寫 yb:rl:* 底下自己的 key，
  靠既有的 120 秒 TTL 自然消失；不執行 FLUSHDB／FLUSHALL，也不為測試放寬 API 帳號的 ACL。
- 破壞性指令（FLUSHALL、CONFIG SET、DEL、SET…）一律以管理帳號的 ACL DRYRUN 檢查「API 帳號能不能執行」，
  不實際執行：萬一 ACL 設錯，也不會真的清掉資料。
"""

import os
import secrets
import time
from urllib.parse import urlsplit

import pytest

from rate_limiter import (
    KEY_TTL_SECONDS,
    POOL_WAIT_SECONDS,
    REDIS_MAX_CONNECTIONS,
    RateLimitDecision,
    RateLimiterUnavailableError,
    RedisRateLimiter,
    build_redis_client,
    rate_limit_key,
    window_of,
)

API_URL = os.environ.get("YOUBIKE_TEST_REDIS_URL")
ADMIN_URL = os.environ.get("YOUBIKE_TEST_REDIS_ADMIN_URL")

pytestmark = pytest.mark.skipif(
    not API_URL and not ADMIN_URL,
    reason="未設定 YOUBIKE_TEST_REDIS_URL，略過真實 Redis 測試",
)

ALLOWED = RateLimitDecision.ALLOWED
FIRST = RateLimitDecision.EXCEEDED_FIRST
EXCEEDED = RateLimitDecision.EXCEEDED


@pytest.fixture(scope="module")
def api_client():
    if not API_URL or not ADMIN_URL:
        pytest.fail(
            "YOUBIKE_TEST_REDIS_URL 與 YOUBIKE_TEST_REDIS_ADMIN_URL 必須同時設定"
        )
    client = build_redis_client(API_URL)
    try:
        assert client.ping() is True
    except Exception as exc:  # noqa: BLE001 — 已設定卻連不上：失敗，不 skip
        pytest.fail(f"無法以 API 帳號連線 Redis（{type(exc).__name__}）")
    return client


@pytest.fixture(scope="module")
def admin():
    import redis

    client = redis.Redis.from_url(ADMIN_URL, socket_timeout=2, socket_connect_timeout=2)
    try:
        client.ping()
    except Exception as exc:  # noqa: BLE001
        pytest.fail(f"無法以管理帳號連線 Redis（{type(exc).__name__}）")
    return client


@pytest.fixture(scope="module")
def api_user():
    username = urlsplit(API_URL or "").username
    if not username:
        pytest.fail(
            "YOUBIKE_TEST_REDIS_URL 必須含 ACL 帳號（unix://<帳號>:<密碼>@/...）"
        )
    return username


def fresh_hash() -> str:
    """每個測試自己的使用者代碼（隨機 64 碼），不會碰到正式使用者的 key。"""
    return secrets.token_hex(32)


NOW = time.time()


# ================================================================ 限流行為


def test_counts_and_decisions_on_real_redis(api_client):
    limiter = RedisRateLimiter(api_client, limit=3)
    user = fresh_hash()
    results = [limiter.hit(user, NOW) for _ in range(5)]
    assert results == [ALLOWED, ALLOWED, ALLOWED, FIRST, EXCEEDED]


def test_ttl_is_set_once_with_nx(api_client, admin):
    limiter = RedisRateLimiter(api_client)
    user = fresh_hash()
    key = rate_limit_key(user, window_of(NOW))
    limiter.hit(user, NOW)
    assert admin.ttl(key) == KEY_TTL_SECONDS
    admin.expire(key, 50)  # 模擬時間經過
    limiter.hit(user, NOW)
    assert 0 < admin.ttl(key) <= 50
    assert int(admin.get(key)) == 2


def test_redis_server_settings(admin):
    """設計 4.4：不開 TCP、不持久化、16 MB、noeviction。"""
    config = {
        name: admin.config_get(name)[name]
        for name in ("port", "save", "appendonly", "maxmemory", "maxmemory-policy")
    }
    assert config == {
        "port": "0",
        "save": "",
        "appendonly": "no",
        "maxmemory": str(16 * 1024 * 1024),
        "maxmemory-policy": "noeviction",
    }


# ================================================================ ACL（最小權限）

ALLOWED_COMMANDS = [
    ("INCRBY", "{key}", "1"),
    ("EXPIRE", "{key}", "120", "NX"),
    ("MULTI",),
    ("EXEC",),
    ("PING",),
]

DENIED_COMMANDS = [
    ("INCR", "{key}"),  # redis-py 用 INCRBY，不需要開放 INCR
    ("GET", "{key}"),
    ("SET", "{key}", "1"),
    ("DEL", "{key}"),
    ("TTL", "{key}"),
    ("KEYS", "*"),
    ("SCAN", "0"),
    ("EVAL", "return 1", "0"),
    ("XGROUP", "DESTROY", "{key}", "g"),
    ("CONFIG", "GET", "maxmemory"),
    ("CONFIG", "SET", "maxmemory", "0"),
    ("FLUSHALL",),
    ("FLUSHDB",),
    ("ACL", "LIST"),
    ("INCRBY", "other:key", "1"),  # yb:rl:* 以外的 key
    ("EXPIRE", "session:abc", "120"),
]


def _render(command, key):
    return [part.replace("{key}", key) for part in command]


@pytest.mark.parametrize("command", ALLOWED_COMMANDS, ids=lambda c: " ".join(c))
def test_acl_allows_only_what_the_limiter_needs(admin, api_user, command):
    key = rate_limit_key(fresh_hash(), window_of(NOW))
    result = admin.execute_command("ACL", "DRYRUN", api_user, *_render(command, key))
    assert result in (b"OK", "OK"), result


@pytest.mark.parametrize("command", DENIED_COMMANDS, ids=lambda c: " ".join(c))
def test_acl_denies_everything_else(admin, api_user, command):
    # ACL DRYRUN 只檢查權限、不執行；被拒時回傳說明文字
    key = rate_limit_key(fresh_hash(), window_of(NOW))
    result = admin.execute_command("ACL", "DRYRUN", api_user, *_render(command, key))
    assert result not in (b"OK", "OK"), " ".join(command)


def test_acl_denials_are_real_for_harmless_commands(api_client):
    """不具破壞性的指令實際執行一次，確認真的被拒（NoPermissionError）。"""
    import redis

    key = rate_limit_key(fresh_hash(), window_of(NOW))
    for command in (
        ("GET", key),
        ("INCR", key),
        ("TTL", key),
        ("EVAL", "return 1", "0"),
    ):
        with pytest.raises(redis.exceptions.NoPermissionError):
            api_client.execute_command(*command)


def test_wrong_password_fails_closed():
    parts = urlsplit(API_URL)
    netloc = f"{parts.username}:wrong-{secrets.token_hex(4)}@"
    url = parts._replace(netloc=netloc).geturl()
    with pytest.raises(RateLimiterUnavailableError):
        RedisRateLimiter(build_redis_client(url)).hit(fresh_hash(), NOW)


def test_default_user_without_credentials_fails_closed():
    parts = urlsplit(API_URL)
    url = f"unix://{parts.path}" + (f"?{parts.query}" if parts.query else "")
    with pytest.raises(RateLimiterUnavailableError):
        RedisRateLimiter(build_redis_client(url)).hit(fresh_hash(), NOW)


# ================================================================ 連線池


def test_pool_exhaustion_fails_closed_then_recovers():
    client = build_redis_client(API_URL)
    pool = client.connection_pool
    limiter = RedisRateLimiter(client)
    held = [pool.get_connection() for _ in range(REDIS_MAX_CONNECTIONS)]
    started = time.monotonic()
    with pytest.raises(RateLimiterUnavailableError):
        limiter.hit(fresh_hash(), NOW)
    assert time.monotonic() - started >= POOL_WAIT_SECONDS * 0.9
    for conn in held:
        pool.release(conn)
    assert limiter.hit(fresh_hash(), NOW) is ALLOWED
