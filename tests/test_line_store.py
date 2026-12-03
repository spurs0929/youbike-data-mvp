"""Tests for src/line_store.py 的記憶體實作（不需要資料庫）。

InMemoryLineEventStore 是 webhook 單元測試的替身，規則必須與 PostgreSQL 版相同
（PostgreSQL 版的同一組規則在 tests/test_schema_002.py 以真資料庫驗證）。
"""

from datetime import date, datetime, timedelta, timezone

import pytest

from line_store import (
    ENV_GLOBAL_LIMIT,
    ENV_USER_LIMIT,
    QUOTA_LIMIT_MAX,
    InMemoryLineEventStore,
    LineEventStore,
    PooledLineEventStore,
    QuotaDecision,
    QuotaLimits,
    load_quota_limits,
    taipei_date,
    take_quota,
)

T0 = datetime(2026, 12, 1, 4, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(clock):
    return InMemoryLineEventStore(clock=clock)


def test_both_implementations_follow_the_protocol(store):
    assert isinstance(store, LineEventStore)
    assert isinstance(PooledLineEventStore(pool=None), LineEventStore)


def test_record_is_idempotent_and_keeps_original_row(store):
    assert store.record("E1", "a" * 64, "message", False) is True
    assert store.record("E1", "b" * 64, "follow", True) is False
    assert store.events["E1"]["user_hash"] == "a" * 64
    assert store.events["E1"]["event_type"] == "message"
    assert store.status_of("E1") == "received"


def test_normal_flow(store):
    store.record("E1", None, "message", False)
    assert store.mark_processing("E1") is True
    assert store.mark_processing("E1") is False
    assert store.finish("E1", "done") is True
    assert store.status_of("E1") == "done"


def test_finish_requires_processing(store):
    store.record("E1", None, "message", False)
    assert store.finish("E1", "done") is False
    assert store.status_of("E1") == "received"


@pytest.mark.parametrize("terminal", ["done", "failed"])
@pytest.mark.parametrize("late", ["done", "failed"])
def test_terminal_status_is_never_overwritten(store, clock, terminal, late):
    store.record("E1", None, "message", False)
    store.mark_processing("E1")
    store.finish("E1", terminal)
    clock.now += timedelta(hours=1)
    assert store.mark_processing("E1") is False
    assert store.finish("E1", late) is False
    assert store.expire_open() == 0
    assert store.status_of("E1") == terminal


def test_unknown_event_transitions_return_false(store):
    assert store.mark_processing("missing") is False
    assert store.finish("missing", "done") is False
    assert store.status_of("missing") is None


@pytest.mark.parametrize("status", ["received", "processing", "retrying"])
def test_finish_rejects_non_terminal_status(store, status):
    store.record("E1", None, "message", False)
    store.mark_processing("E1")
    with pytest.raises(ValueError):
        store.finish("E1", status)
    assert store.status_of("E1") == "processing"


def test_expire_open_is_strictly_more_than_five_minutes(store, clock):
    store.record("RECEIVED", None, "message", False)
    store.record("PROCESSING", None, "message", False)
    store.mark_processing("PROCESSING")
    clock.now += timedelta(minutes=5)
    assert store.expire_open() == 0  # 剛好 5 分鐘不算逾時
    clock.now += timedelta(seconds=1)
    assert store.expire_open() == 2
    assert store.status_of("RECEIVED") == "failed"
    assert store.status_of("PROCESSING") == "failed"
    # 逾時之後才完成的請求不能把 failed 改回 done
    assert store.finish("PROCESSING", "done") is False


def test_updated_at_moves_with_transitions(store, clock):
    store.record("E1", None, "message", False)
    clock.now += timedelta(minutes=4)
    store.mark_processing("E1")
    clock.now += timedelta(minutes=4)
    # 從 processing 起算才 4 分鐘：不逾時
    assert store.expire_open() == 0
    assert store.events["E1"]["received_at"] == T0
    assert store.events["E1"]["updated_at"] == T0 + timedelta(minutes=4)


# ================================================================ 每日額度（記憶體版，規則與 SQL 相同）

DAY = date(2026, 12, 1)
HASH_A, HASH_B = "a" * 64, "b" * 64


def test_quota_counts_up_to_user_limit_and_never_deducts_one_side(store):
    assert store.consume_quota(DAY, HASH_A, 100, 2) == QuotaDecision("ok", 1, 1)
    assert store.consume_quota(DAY, HASH_A, 100, 2) == QuotaDecision("ok", 2, 2)
    denied = store.consume_quota(DAY, HASH_A, 100, 2)
    assert denied == QuotaDecision("user") and not denied.allowed
    assert denied.global_calls is None and denied.user_calls is None
    # 個人已滿：全站也沒有扣
    assert store.global_usage[DAY] == 2


def test_quota_global_limit_checked_first_and_creates_no_user_entry(store):
    assert store.consume_quota(DAY, HASH_A, 1, 1).allowed
    assert store.consume_quota(DAY, HASH_B, 1, 1) == QuotaDecision("global")
    assert (DAY, HASH_B) not in store.user_usage
    # 全站與個人都已滿時回報 global（固定先檢查全站）
    assert store.consume_quota(DAY, HASH_A, 1, 1) == QuotaDecision("global")


def test_quota_is_per_day_and_per_user(store):
    assert store.consume_quota(DAY, HASH_A, 10, 1).allowed
    assert store.consume_quota(DAY, HASH_A, 10, 1).status == "user"
    assert store.consume_quota(DAY, HASH_B, 10, 1) == QuotaDecision("ok", 2, 1)
    assert store.consume_quota(DAY + timedelta(days=1), HASH_A, 10, 1).allowed


def test_quota_zero_limit_denies(store):
    # 0 代表禁止呼叫 LLM：永遠不會扣除成功
    assert store.consume_quota(DAY, HASH_A, 0, 0).status == "global"
    assert store.consume_quota(DAY, HASH_A, 5, 0).status == "user"
    assert DAY not in store.global_usage


# 額度上限的入口檢查：只接受 0～QUOTA_LIMIT_MAX 的 int，且個人 ≤ 全站
INVALID_LIMITS = [
    -1,
    QUOTA_LIMIT_MAX + 1,
    10**20,
    float("nan"),
    float("inf"),
    float("-inf"),
    0.5,
    2.0,
    True,
    False,
    None,
    "5",
]
INVALID_QUOTA_ARGS = (
    [("", 1, 1), (None, 1, 1)]
    + [(HASH_A, bad, 1) for bad in INVALID_LIMITS]
    + [(HASH_A, QUOTA_LIMIT_MAX, bad) for bad in INVALID_LIMITS]
    + [(HASH_A, 1, 2), (HASH_A, 0, 1)]  # 個人上限大於全站上限
)


@pytest.mark.parametrize("user_hash, global_limit, user_limit", INVALID_QUOTA_ARGS)
def test_quota_rejects_invalid_arguments(store, user_hash, global_limit, user_limit):
    with pytest.raises(ValueError):
        store.consume_quota(DAY, user_hash, global_limit, user_limit)
    assert store.global_usage == {} and store.user_usage == {}


def test_quota_limit_error_message_does_not_reflect_value(store):
    with pytest.raises(ValueError) as exc:
        store.consume_quota(DAY, HASH_A, 987654, 1)
    assert "987654" not in str(exc.value)


@pytest.mark.parametrize(
    "global_limit, user_limit", [(0, 0), (1, 1), (QUOTA_LIMIT_MAX, QUOTA_LIMIT_MAX)]
)
def test_quota_accepts_boundary_limits(store, global_limit, user_limit):
    decision = store.consume_quota(DAY, HASH_A, global_limit, user_limit)
    assert decision.allowed is (global_limit > 0)


class RecordingConn:
    """take_quota 的替身連線：記錄是否執行過 SQL。"""

    def __init__(self):
        self.executed = 0

    def execute(self, *args):
        self.executed += 1
        raise AssertionError("不合法的參數不應執行 SQL")


@pytest.mark.parametrize("user_hash, global_limit, user_limit", INVALID_QUOTA_ARGS)
def test_take_quota_rejects_before_any_sql(user_hash, global_limit, user_limit):
    conn = RecordingConn()
    with pytest.raises(ValueError):
        take_quota(conn, DAY, user_hash, global_limit, user_limit)
    assert conn.executed == 0


class ExplodingPool:
    """PooledLineEventStore 的替身連線池：借連線就記錄並失敗。"""

    def __init__(self):
        self.borrowed = 0

    def connection(self, *args, **kwargs):
        self.borrowed += 1
        raise AssertionError("不合法的參數不應取得連線")

    def getconn(self, *args, **kwargs):
        return self.connection()


@pytest.mark.parametrize("user_hash, global_limit, user_limit", INVALID_QUOTA_ARGS)
def test_pooled_quota_rejects_before_borrowing_connection(
    user_hash, global_limit, user_limit
):
    pool = ExplodingPool()
    with pytest.raises(ValueError):
        PooledLineEventStore(pool).consume_quota(
            DAY, user_hash, global_limit, user_limit
        )
    assert pool.borrowed == 0


# ================================================================ 額度設定（環境變數，fail-closed）


def env(global_text, user_text):
    values = {}
    if global_text is not None:
        values[ENV_GLOBAL_LIMIT] = global_text
    if user_text is not None:
        values[ENV_USER_LIMIT] = user_text
    return values


@pytest.mark.parametrize(
    "global_text, user_text, expected",
    [
        ("30", "5", QuotaLimits(30, 5)),
        ("0", "0", QuotaLimits(0, 0)),  # 0 代表停用 LLM，是合法設定
        ("1", "1", QuotaLimits(1, 1)),
        (str(QUOTA_LIMIT_MAX), str(QUOTA_LIMIT_MAX), QuotaLimits(1000, 1000)),
        ("000005", "000005", QuotaLimits(5, 5)),  # 前導零可接受
    ],
)
def test_load_quota_limits_accepts_valid_values(global_text, user_text, expected):
    config = load_quota_limits(env(global_text, user_text))
    assert config.usable and config.reason == "ok"
    assert config.limits == expected
    assert type(config.limits.global_limit) is int
    assert type(config.limits.user_limit) is int


INVALID_LIMIT_TEXTS = [
    ("", "invalid_format"),
    (" 5", "invalid_format"),
    ("5 ", "invalid_format"),
    ("\t5", "invalid_format"),
    ("5\n", "invalid_format"),
    ("5\r\n", "invalid_format"),
    ("5" + chr(0), "invalid_format"),  # NUL
    ("+5", "invalid_format"),
    ("-1", "invalid_format"),
    ("5_0", "invalid_format"),
    ("5.0", "invalid_format"),
    ("0.5", "invalid_format"),
    ("1e3", "invalid_format"),
    ("0x10", "invalid_format"),
    ("NaN", "invalid_format"),
    ("inf", "invalid_format"),
    ("Infinity", "invalid_format"),
    ("true", "invalid_format"),
    (chr(0xFF15), "invalid_format"),  # 全形 5
    (chr(0x0665), "invalid_format"),  # 阿拉伯文數字 5
    ("0000005", "invalid_format"),  # 超過 6 位
    ("1001", "out_of_range"),
    ("999999", "out_of_range"),
]


@pytest.mark.parametrize("text, reason", INVALID_LIMIT_TEXTS)
def test_load_quota_limits_rejects_invalid_global(text, reason):
    config = load_quota_limits(env(text, "1"))
    assert not config.usable and config.limits is None
    assert config.reason == reason


@pytest.mark.parametrize("text, reason", INVALID_LIMIT_TEXTS)
def test_load_quota_limits_rejects_invalid_user(text, reason):
    config = load_quota_limits(env(str(QUOTA_LIMIT_MAX), text))
    assert not config.usable and config.limits is None
    assert config.reason == reason


@pytest.mark.parametrize(
    "global_text, user_text", [(None, "5"), ("30", None), (None, None)]
)
def test_load_quota_limits_missing_is_fail_closed(global_text, user_text):
    config = load_quota_limits(env(global_text, user_text))
    assert config.limits is None and config.reason == "missing"


def test_load_quota_limits_rejects_user_above_global():
    config = load_quota_limits(env("5", "6"))
    assert config.limits is None and config.reason == "user_exceeds_global"


def test_load_quota_limits_never_falls_back_to_positive_default():
    for bad in [{}, env("abc", "5"), env("30", "abc"), env("5", "30")]:
        assert load_quota_limits(bad).limits is None


def test_load_quota_limits_result_works_with_store(store):
    limits = load_quota_limits(env("2", "1")).limits
    assert store.consume_quota(
        DAY, HASH_A, limits.global_limit, limits.user_limit
    ).allowed
    assert (
        store.consume_quota(DAY, HASH_A, limits.global_limit, limits.user_limit).status
        == "user"
    )


@pytest.mark.parametrize(
    "now, expected",
    [
        # UTC 15:59:59 = 臺灣 23:59:59（同一天）；UTC 16:00 = 臺灣隔天 00:00
        (datetime(2026, 11, 30, 15, 59, 59, tzinfo=timezone.utc), date(2026, 11, 30)),
        (datetime(2026, 11, 30, 16, 0, 0, tzinfo=timezone.utc), date(2026, 12, 1)),
        (
            datetime(2026, 12, 1, 0, 0, tzinfo=timezone(timedelta(hours=8))),
            date(2026, 12, 1),
        ),
    ],
)
def test_taipei_date_switches_at_taipei_midnight(now, expected):
    assert taipei_date(now) == expected


def test_taipei_date_rejects_naive_datetime():
    with pytest.raises(ValueError):
        taipei_date(T0.replace(tzinfo=None))
