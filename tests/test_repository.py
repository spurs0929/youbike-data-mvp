"""Tests for src/repository.py（API-1）：參數驗證、LIKE 跳脫、距離與方框計算。

不連資料庫。資料庫查詢的整合測試見 tests/test_repository_db.py。
"""

import math
import random
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest
from psycopg_pool import PoolClosed, PoolTimeout

import repository as repo
from repository import (
    EARTH_RADIUS_M,
    MAX_KEYWORD_LENGTH,
    MAX_RADIUS_M,
    MAX_RESULTS,
    InvalidQueryError,
    PooledStationRepository,
    PostgresStationRepository,
    RepositoryUnavailableError,
    TrackedPool,
    bounding_box,
    escape_like,
    haversine_m,
    run_on_pool,
)

NOW = datetime(2026, 11, 21, 8, 30, tzinfo=timezone.utc)


class _NoDatabase:
    """任何存取都直接失敗：用來證明參數錯誤時不會碰資料庫。"""

    def __getattr__(self, name):
        raise AssertionError(f"參數錯誤時不應存取資料庫（{name}）")


@pytest.fixture
def no_db_repo():
    return PostgresStationRepository(_NoDatabase(), clock=lambda: NOW)


# ================================================================ 參數驗證


@pytest.mark.parametrize("limit", [0, -1, MAX_RESULTS + 1, 100])
def test_limit_out_of_range_rejected_not_truncated(no_db_repo, limit):
    with pytest.raises(InvalidQueryError):
        no_db_repo.search_by_name("捷運", limit=limit)
    with pytest.raises(InvalidQueryError):
        no_db_repo.find_nearby(25.04, 121.56, limit=limit)


@pytest.mark.parametrize("limit", [True, 1.0, "5", None])
def test_limit_must_be_int(no_db_repo, limit):
    with pytest.raises(InvalidQueryError):
        no_db_repo.search_by_name("捷運", limit=limit)


def test_limit_bounds_accepted():
    assert repo.validate_limit(1) == 1
    assert repo.validate_limit(MAX_RESULTS) == MAX_RESULTS


@pytest.mark.parametrize("radius", [0, -1, MAX_RADIUS_M + 0.001, math.inf, math.nan])
def test_radius_out_of_range_rejected(no_db_repo, radius):
    with pytest.raises(InvalidQueryError):
        no_db_repo.find_nearby(25.04, 121.56, radius_m=radius)


@pytest.mark.parametrize("radius", [True, "500", None])
def test_radius_must_be_number(no_db_repo, radius):
    with pytest.raises(InvalidQueryError):
        no_db_repo.find_nearby(25.04, 121.56, radius_m=radius)


def test_radius_bounds_accepted():
    assert repo.validate_radius(MAX_RADIUS_M) == MAX_RADIUS_M
    assert repo.validate_radius(0.1) == 0.1


@pytest.mark.parametrize(
    ("lat", "lng"),
    [
        (90.0001, 121.0),
        (-90.0001, 121.0),
        (25.0, 180.0001),
        (25.0, -180.0001),
        (math.nan, 121.0),
        (25.0, math.inf),
        ("25", 121.0),
        (25.0, None),
        (True, 121.0),
    ],
)
def test_coordinates_rejected(no_db_repo, lat, lng):
    with pytest.raises(InvalidQueryError):
        no_db_repo.find_nearby(lat, lng)


@pytest.mark.parametrize(("lat", "lng"), [(90, 180), (-90, -180), (0, 0), (25.04, 121)])
def test_coordinates_bounds_accepted(lat, lng):
    assert repo.validate_coordinates(lat, lng) == (float(lat), float(lng))


@pytest.mark.parametrize("keyword", ["", "   ", "\t\n", None, 123])
def test_keyword_rejected(no_db_repo, keyword):
    with pytest.raises(InvalidQueryError):
        no_db_repo.search_by_name(keyword)


def test_keyword_length_counted_after_strip(no_db_repo):
    text = "站" * MAX_KEYWORD_LENGTH
    assert repo.validate_keyword(f"  {text}  ") == text
    with pytest.raises(InvalidQueryError):
        no_db_repo.search_by_name(text + "站")


@pytest.mark.parametrize("station_id", ["", "  ", None, 500101001, "1" * 33])
def test_station_id_rejected(no_db_repo, station_id):
    with pytest.raises(InvalidQueryError):
        no_db_repo.get_station(station_id)


def test_invalid_query_error_is_value_error():
    assert issubclass(InvalidQueryError, ValueError)


# ================================================================ LIKE 跳脫


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("市政府", "市政府"),
        ("100%", "100\\%"),
        ("a_b", "a\\_b"),
        ("a\\b", "a\\\\b"),
        ("\\%", "\\\\\\%"),  # 先跳脫 \ 本身，再跳脫 %
    ],
)
def test_escape_like(text, expected):
    assert escape_like(text) == expected


# ================================================================ 距離


def test_haversine_zero_distance():
    assert haversine_m(25.04, 121.56, 25.04, 121.56) == 0.0


def test_haversine_one_degree_latitude():
    expected = EARTH_RADIUS_M * math.pi / 180
    assert haversine_m(25.0, 121.0, 26.0, 121.0) == pytest.approx(expected)


def test_haversine_across_antimeridian():
    # 179.999° 與 -179.999° 在赤道相距 0.002°，不是 359.998°
    expected = EARTH_RADIUS_M * math.radians(0.002)
    assert haversine_m(0, 179.999, 0, -179.999) == pytest.approx(expected)


def test_haversine_antipodal_does_not_fail():
    # 對蹠點的中間值可能因浮點誤差略大於 1，必須被限制在 [0, 1]
    assert haversine_m(0, 0, 0, 180) == pytest.approx(EARTH_RADIUS_M * math.pi)


# ================================================================ 方框


def _point_at(lat, lng, distance_m, bearing_deg):
    """從 (lat, lng) 沿方位角走 distance_m 後的位置（球面公式）。"""
    d = distance_m / EARTH_RADIUS_M
    b = math.radians(bearing_deg)
    p1, l1 = math.radians(lat), math.radians(lng)
    p2 = math.asin(
        math.sin(p1) * math.cos(d) + math.cos(p1) * math.sin(d) * math.cos(b)
    )
    l2 = l1 + math.atan2(
        math.sin(b) * math.sin(d) * math.cos(p1),
        math.cos(d) - math.sin(p1) * math.sin(p2),
    )
    lng2 = (math.degrees(l2) + 540) % 360 - 180
    return math.degrees(p2), lng2


def _in_box(box, lat, lng):
    if not box.lat_min <= lat <= box.lat_max:
        return False
    if box.lng_min is None:
        return True
    if box.wraps:
        return lng >= box.lng_min or lng <= box.lng_max
    return box.lng_min <= lng <= box.lng_max


@pytest.mark.parametrize(
    ("lat", "lng"),
    [
        (25.04, 121.56),
        (0.0, 0.0),
        (-33.9, 151.2),
        (60.0, 10.0),
        (0.0, 179.99),
        (0.0, -179.99),
    ],
)
def test_bounding_box_contains_whole_circle(lat, lng):
    radius = MAX_RADIUS_M
    box = bounding_box(lat, lng, radius)
    for bearing in range(0, 360, 5):
        p_lat, p_lng = _point_at(lat, lng, radius, bearing)
        assert _in_box(box, p_lat, p_lng), (bearing, p_lat, p_lng)


def test_bounding_box_wraps_east():
    box = bounding_box(0.0, 179.99, MAX_RADIUS_M)
    assert box.wraps
    assert box.lng_min < 180.0 and box.lng_max < -179.0


def test_bounding_box_wraps_west():
    box = bounding_box(0.0, -179.99, MAX_RADIUS_M)
    assert box.wraps
    assert box.lng_min > 179.0 and box.lng_max > -180.0


def test_bounding_box_no_wrap_in_taipei():
    box = bounding_box(25.04, 121.56, MAX_RADIUS_M)
    assert not box.wraps
    assert box.lng_min < 121.56 < box.lng_max


@pytest.mark.parametrize("lat", [89.99, -89.99, 90.0, -90.0])
def test_bounding_box_near_pole_has_no_longitude_limit(lat):
    box = bounding_box(lat, 0.0, MAX_RADIUS_M)
    assert box.lng_min is None and box.lng_max is None
    assert -90.0 <= box.lat_min <= box.lat_max <= 90.0


# ================================================================ clock


class _NoQuery:
    def transaction(self):
        raise AssertionError("不應執行到查詢")


def test_naive_clock_rejected():
    r = PostgresStationRepository(_NoQuery(), clock=lambda: NOW.replace(tzinfo=None))
    with pytest.raises(ValueError):
        r._cutoff()


def test_cutoff_uses_utc_and_window():
    r = PostgresStationRepository(_NoQuery(), clock=lambda: NOW)
    assert r._cutoff() == NOW - repo.FRESHNESS_WINDOW


# ================================================================ 站名正規化（C2）

NBSP = chr(0xA0)
IDEOGRAPHIC_SPACE = chr(0x3000)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("臺北車站(東三門)", "臺北車站東三門"),
        ("臺北車站（東三門）", "臺北車站東三門"),
        ("臺北車站 東三門", "臺北車站東三門"),
        (f"臺北車站{NBSP}東三門", "臺北車站東三門"),
        (f"臺北車站{IDEOGRAPHIC_SPACE}東三門", "臺北車站東三門"),
        ("臺北車站\t(東三門)\n", "臺北車站東三門"),
        ("台北車站", "臺北車站"),
        ("臺北車站", "臺北車站"),
        ("100%_\\", "100%_\\"),  # LIKE 特殊字元不在正規化範圍（交給 escape_like）
        ("YouBike2.0_捷運站", "YouBike2.0_捷運站"),
    ],
)
def test_normalize_name(text, expected):
    assert repo.normalize_name(text) == expected


def test_normalize_name_ignored_chars_are_all_removed():
    assert repo.normalize_name(repo.NAME_IGNORED_CHARS) == ""
    assert repo.NAME_UNIFY_FROM not in repo.NAME_IGNORED_CHARS


@pytest.mark.parametrize(
    "keyword",
    ["()", "（）", "( )", "(（ ）)", f"{IDEOGRAPHIC_SPACE}()", f"{NBSP}{NBSP}"],
)
def test_keyword_only_brackets_or_spaces_rejected(no_db_repo, keyword):
    # 正規化後為空字串：不得變成「全部比對」，也不碰資料庫
    with pytest.raises(InvalidQueryError):
        repo.validate_keyword(keyword)
    with pytest.raises(InvalidQueryError):
        no_db_repo.search_by_name(keyword)


def test_validate_keyword_returns_original_not_normalized():
    assert repo.validate_keyword("  台北車站(東三門) ") == "台北車站(東三門)"


def test_pooled_repository_rejects_empty_normalized_keyword_before_borrowing():
    with pytest.raises(InvalidQueryError):
        repo.PooledStationRepository(_NoDatabase()).search_by_name("( )")


def _status(station_id, name):
    return repo.StationStatus(
        station_id=station_id,
        station_name=name,
        district="中正區",
        address=None,
        latitude=None,
        longitude=None,
        total_spaces=10,
        available_bikes=3,
        available_spaces=7,
        is_active=True,
        is_valid=True,
        invalid_reason=None,
        info_time=NOW,
        slot_time=NOW,
    )


NORMALIZE_STATIONS = [
    _status("1", "YouBike2.0_臺北車站(東三門)"),
    _status("2", "YouBike2.0_臺北車站（西二門）"),
    _status("3", "YouBike2.0_捷運西門站(6號出口)"),
    _status("4", "YouBike2.0_台大 醫院"),
    _status("5", "YouBike2.0_滿100%站"),
]


@pytest.mark.parametrize(
    ("keyword", "expected"),
    [
        ("臺北車站東三門", ["1"]),
        ("台北車站東三門", ["1"]),
        ("臺北車站（東三門）", ["1"]),
        ("臺北車站 西二門", ["2"]),
        ("西門站6號出口", ["3"]),
        ("臺大醫院", ["4"]),
        ("台大 醫院", ["4"]),
        ("(%)", ["5"]),  # 正規化後仍是一般字元 %
        ("臺北車站", ["1", "2"]),
        ("西門町", []),  # 不是子字串：正規化不做模糊比對
    ],
)
def test_in_memory_search_normalizes_both_sides(keyword, expected):
    mock = repo.InMemoryStationRepository(NORMALIZE_STATIONS)
    found = mock.search_by_name(keyword, 20)
    assert [s.station_id for s in found] == expected
    # 回傳的是原始站名，不是正規化後的字串
    assert all(s in NORMALIZE_STATIONS for s in found)


# ================================================================ NUL 字元（C2a）

NUL_KEYWORDS = [chr(0) + "市政府", "市" + chr(0) + "政府", "市政府" + chr(0), chr(0)]
NUL_STATION_IDS = [
    chr(0) + "500101001",
    "500" + chr(0) + "101001",
    "500101001" + chr(0),
]


def _assert_rejected_without_echo(call, raw):
    with pytest.raises(InvalidQueryError) as info:
        call()
    message = str(info.value)
    assert chr(0) not in message
    visible = raw.replace(chr(0), "")
    if visible:
        assert visible not in message  # 不反射使用者輸入


@pytest.mark.parametrize("keyword", NUL_KEYWORDS)
def test_keyword_with_nul_rejected_before_database(no_db_repo, keyword):
    _assert_rejected_without_echo(lambda: repo.validate_keyword(keyword), keyword)
    _assert_rejected_without_echo(lambda: no_db_repo.search_by_name(keyword), keyword)
    _assert_rejected_without_echo(
        lambda: repo.PooledStationRepository(_NoDatabase()).search_by_name(keyword),
        keyword,
    )
    mock = repo.InMemoryStationRepository(NORMALIZE_STATIONS)
    _assert_rejected_without_echo(lambda: mock.search_by_name(keyword), keyword)


@pytest.mark.parametrize("station_id", NUL_STATION_IDS)
def test_station_id_with_nul_rejected_before_database(no_db_repo, station_id):
    _assert_rejected_without_echo(
        lambda: repo.validate_station_id(station_id), station_id
    )
    _assert_rejected_without_echo(
        lambda: no_db_repo.get_station(station_id), station_id
    )
    _assert_rejected_without_echo(
        lambda: repo.PooledStationRepository(_NoDatabase()).get_station(station_id),
        station_id,
    )
    mock = repo.InMemoryStationRepository(NORMALIZE_STATIONS)
    _assert_rejected_without_echo(lambda: mock.get_station(station_id), station_id)


@pytest.mark.parametrize(
    ("keyword", "expected"),
    [
        ("臺北車站", ["1", "2"]),
        ("西門站6號出口", ["3"]),
        ("%", ["5"]),
        ("YouBike", None),
    ],
)
def test_normal_keywords_unaffected_by_nul_check(keyword, expected):
    mock = repo.InMemoryStationRepository(NORMALIZE_STATIONS)
    found = [s.station_id for s in mock.search_by_name(keyword, 20)]
    if expected is None:  # 全部站名都含 YouBike：依站名排序
        expected = [
            s.station_id
            for s in sorted(NORMALIZE_STATIONS, key=lambda s: s.station_name)
        ]
    assert found == expected


# ---------------------------------------------------------------- TrackedPool（C2b-2a Patch 2a）
#
# 固定交錯用 Event 讓執行緒停在指定位置；所有等待都有 timeout（TP_T 秒），
# 突變讓程式卡住時，測試會失敗而不是永久等待。

TP_T = 5.0


class FakeRealPool:
    """模擬 psycopg_pool.ConnectionPool.connection()；可停在借連線中或歸還中，或在兩處丟例外。

    pause_enter／pause_exit：停在「等待連線」或「COMMIT／歸還連線」，直到對應的 go 被設定。
    """

    def __init__(self, *, enter_error=None, exit_error=None):
        self.enter_error = enter_error
        self.exit_error = exit_error
        self.pause_enter = False
        self.pause_exit = False
        self.entering = threading.Event()
        self.exiting = threading.Event()
        self.go_enter = threading.Event()
        self.go_exit = threading.Event()
        self.lock = threading.Lock()
        self.entered = 0  # 真實 connection() 被呼叫的次數
        self.active = 0  # 目前在真實 context manager 內的數量
        self.close_calls = 0

    @contextmanager
    def connection(self):
        with self.lock:
            self.entered += 1
            self.active += 1
        try:
            self.entering.set()
            if self.pause_enter:
                assert self.go_enter.wait(TP_T)
            if self.enter_error is not None:
                raise self.enter_error
            try:
                yield object()
            finally:
                self.exiting.set()
                if self.pause_exit:
                    assert self.go_exit.wait(TP_T)
                if self.exit_error is not None:
                    raise self.exit_error
        finally:
            with self.lock:
                self.active -= 1

    def close(self):
        self.close_calls += 1


class TpWorker(threading.Thread):
    def __init__(self, fn):
        super().__init__(daemon=True)
        self.fn = fn
        self.result = None
        self.error = None

    def run(self):
        try:
            self.result = self.fn()
        except BaseException as exc:  # noqa: BLE001
            self.error = exc

    def finish(self, timeout=TP_T):
        self.join(timeout)
        assert not self.is_alive(), "執行緒沒有在期限內結束"
        return self


def borrowed(tracked):
    return tracked.stats().borrowed


def test_tracked_pool_borrows_through_real_pool_and_returns():
    real = FakeRealPool()
    tracked = TrackedPool(real)
    seen = []
    assert run_on_pool(tracked, lambda conn: seen.append(borrowed(tracked)) or 7) == 7
    assert seen == [1]
    assert (real.entered, real.active, borrowed(tracked)) == (1, 0, 0)


def test_tracked_pool_exposes_no_pool_lifecycle_or_other_attributes():
    """真實連線池的 open／close 等只由持有者（lifespan）呼叫；包裝不轉發任何其他屬性。"""
    from psycopg_pool import ConnectionPool

    real = ConnectionPool("dbname=unused", open=False)  # 不開啟、不連線
    tracked = TrackedPool(real)
    for name in ("open", "getconn", "putconn", "get_stats", "check", "closed", "name"):
        assert hasattr(real, name), name
        assert not hasattr(tracked, name), name
    tracked.close()
    assert real.closed  # 從未開啟；TrackedPool.close() 也沒有去動它


def test_w1_borrow_after_close_is_rejected_without_touching_real_pool():
    real = FakeRealPool()
    tracked = TrackedPool(real)
    tracked.close()
    tracked.close()  # 可重複
    with pytest.raises(PoolClosed), tracked.connection():
        raise AssertionError("不應執行")
    with pytest.raises(RepositoryUnavailableError):
        run_on_pool(tracked, lambda conn: None)
    with pytest.raises(RepositoryUnavailableError):
        PooledStationRepository(tracked).ping()
    assert (real.entered, borrowed(tracked), real.close_calls) == (0, 0, 0)
    assert tracked.stats().closing


def test_w2_borrow_in_progress_is_seen_by_wait_then_returns():
    real = FakeRealPool()
    tracked = TrackedPool(real)
    inside = threading.Event()
    leave = threading.Event()

    def action(conn):
        inside.set()
        assert leave.wait(TP_T)
        return "done"

    worker = TpWorker(lambda: run_on_pool(tracked, action))
    worker.start()
    assert inside.wait(TP_T)
    tracked.close()
    assert tracked.wait(0.1) == 1  # close 之前開始的借用被 wait 看見
    with pytest.raises(RepositoryUnavailableError):
        run_on_pool(tracked, lambda conn: None)  # 之後的借用被拒絕
    assert real.entered == 1
    leave.set()
    worker.finish()
    assert worker.result == "done"
    assert tracked.wait(TP_T) == 0
    assert real.close_calls == 0  # TrackedPool 不關閉真實連線池


def test_c1_borrow_counted_while_waiting_for_real_connection():
    real = FakeRealPool()
    real.pause_enter = True
    tracked = TrackedPool(real)
    worker = TpWorker(lambda: run_on_pool(tracked, lambda conn: "ok"))
    worker.start()
    assert real.entering.wait(TP_T)  # 還在等真實連線池給連線
    assert borrowed(tracked) == 1
    tracked.close()
    assert tracked.wait(0.05) == 1
    real.go_enter.set()
    worker.finish()
    assert worker.result == "ok"
    assert tracked.wait(TP_T) == 0


def test_c1_borrow_counted_until_real_context_manager_fully_exits():
    """COMMIT／ROLLBACK／歸還連線（真實 context manager 的退出）期間仍算借用中。"""
    real = FakeRealPool()
    real.pause_exit = True
    tracked = TrackedPool(real)
    worker = TpWorker(lambda: run_on_pool(tracked, lambda conn: "ok"))
    worker.start()
    assert real.exiting.wait(TP_T)  # action 已結束，正在歸還
    assert borrowed(tracked) == 1
    tracked.close()
    assert tracked.wait(0.05) == 1
    real.go_exit.set()
    worker.finish()
    assert worker.result == "ok"
    assert tracked.wait(TP_T) == 0
    assert real.active == 0


def test_c1_pool_timeout_does_not_leak_borrow():
    tracked = TrackedPool(FakeRealPool(enter_error=PoolTimeout("timeout")))
    with pytest.raises(RepositoryUnavailableError):
        run_on_pool(tracked, lambda conn: None)
    assert borrowed(tracked) == 0
    assert tracked.wait(0) == 0


def test_c1_transaction_exception_does_not_leak_borrow():
    tracked = TrackedPool(FakeRealPool())

    def action(conn):
        raise ValueError("交易內失敗")

    with pytest.raises(ValueError):
        run_on_pool(tracked, action)
    assert borrowed(tracked) == 0


@pytest.mark.parametrize("body_error", [None, ValueError("交易內失敗")])
def test_c1_exception_while_exiting_real_context_manager_does_not_leak_borrow(
    body_error,
):
    tracked = TrackedPool(FakeRealPool(exit_error=RuntimeError("歸還失敗")))

    def action(conn):
        if body_error is not None:
            raise body_error

    with pytest.raises(RuntimeError, match="歸還失敗"):
        run_on_pool(tracked, action)
    assert borrowed(tracked) == 0


def test_tracked_pool_count_supports_concurrent_borrows():
    real = FakeRealPool()
    tracked = TrackedPool(real)
    inside = threading.Barrier(3, timeout=TP_T)
    leave = threading.Event()

    def action(conn):
        inside.wait()
        assert leave.wait(TP_T)

    workers = [TpWorker(lambda: run_on_pool(tracked, action)) for _ in range(2)]
    for w in workers:
        w.start()
    inside.wait()
    assert borrowed(tracked) == 2
    assert tracked.wait(0.05) == 2
    leave.set()
    for w in workers:
        w.finish()
        assert w.error is None
    assert tracked.wait(TP_T) == 0


@pytest.mark.parametrize("timeout", [None, -0.1, float("nan"), float("inf"), True, "1"])
def test_tracked_pool_wait_requires_finite_non_negative_timeout(timeout):
    with pytest.raises(ValueError):
        TrackedPool(FakeRealPool()).wait(timeout)


def test_tracked_pool_wait_wakes_when_borrow_returns():
    tracked = TrackedPool(FakeRealPool())
    inside = threading.Event()
    leave = threading.Event()

    def action(conn):
        inside.set()
        assert leave.wait(TP_T)

    worker = TpWorker(lambda: run_on_pool(tracked, action))
    worker.start()
    assert inside.wait(TP_T)
    threading.Timer(0.05, leave.set).start()
    start = time.monotonic()
    assert tracked.wait(TP_T) == 0
    assert time.monotonic() - start < 2.0  # 被通知喚醒，不是等到 TP_T
    worker.finish()


@pytest.mark.parametrize("operation", ["borrow", "return", "close", "wait"])
def test_tracked_pool_state_changes_wait_for_lock(operation):
    """測試持有 TrackedPool 的鎖時，每個操作都必須等待（確定性偵測「沒有取鎖」）。"""
    real = FakeRealPool()
    tracked = TrackedPool(real)
    inside = threading.Event()
    leave = threading.Event()
    returning = None
    if operation == "return":

        def hold(conn):
            inside.set()
            assert leave.wait(TP_T)

        returning = TpWorker(lambda: run_on_pool(tracked, hold))
        returning.start()
        assert inside.wait(TP_T)

    stepped = threading.Event()

    def run():
        if operation == "borrow":
            with tracked.connection():
                stepped.set()
            return
        if operation == "return":
            leave.set()
            returning.finish()
        elif operation == "close":
            tracked.close()
        elif operation == "wait":
            tracked.wait(0)
        stepped.set()

    tracked._lock.acquire()
    try:
        worker = TpWorker(run)
        worker.start()
        worker.join(0.2)
        assert not stepped.is_set(), f"{operation} 沒有取得 TrackedPool 的鎖"
    finally:
        tracked._lock.release()
    worker.finish()
    assert worker.error is None
    assert stepped.is_set()
    assert borrowed(tracked) == 0


def test_tracked_pool_operations_not_blocked_by_slow_real_pool():
    """鎖內不借連線、不做 I/O：真實連線池卡住時，close／stats／wait 仍立即完成。"""
    real = FakeRealPool()
    real.pause_enter = True
    tracked = TrackedPool(real)
    worker = TpWorker(lambda: run_on_pool(tracked, lambda conn: None))
    worker.start()
    assert real.entering.wait(TP_T)

    def others():
        stats = tracked.stats()
        remaining = tracked.wait(0)
        tracked.close()
        return stats.borrowed, remaining

    side = TpWorker(others)
    side.start()
    side.finish(1.0)
    assert side.error is None and side.result == (1, 1)
    real.go_enter.set()
    worker.finish()
    assert tracked.wait(TP_T) == 0


def test_tracked_pool_stress_close_while_borrowing():
    """8 執行緒反覆借用，同時 close：close 返回後才開始的借用都被拒絕；
    wait() 回 0 之後真實連線池不再被使用；計數不會負數、最後歸零。"""
    rng = random.Random(20261205)
    violations: list[str] = []
    totals = {"ok": 0, "rejected": 0}
    track = threading.Lock()
    for _ in range(30):
        real = FakeRealPool()
        tracked = TrackedPool(real)
        closed_done = threading.Event()

        def worker_fn(seed, real=real, tracked=tracked, closed_done=closed_done):
            local = random.Random(seed)
            deadline = time.monotonic() + TP_T
            while time.monotonic() < deadline:
                started_after_close = closed_done.is_set()
                try:
                    with tracked.connection():
                        if started_after_close:
                            violations.append("close 之後仍取得借用")
                        s = tracked.stats()
                        if s.borrowed < 1:
                            violations.append(f"借用數不一致：{s}")
                        if local.random() < 0.5:
                            time.sleep(0)
                    with track:
                        totals["ok"] += 1
                except PoolClosed:
                    with track:
                        totals["rejected"] += 1
                    return
            violations.append("worker 沒有在期限內看到 close")

        seeds = [rng.random() for _ in range(8)]
        workers = [TpWorker(lambda s=seed: worker_fn(s)) for seed in seeds]
        for w in workers:
            w.start()
        time.sleep(rng.uniform(0, 0.003))
        tracked.close()
        closed_done.set()
        if tracked.wait(TP_T) != 0:
            violations.append("wait 沒有回 0")
        entered_at_zero = real.entered
        for w in workers:
            w.finish()
            if w.error is not None:
                violations.append(repr(w.error))
        if real.entered != entered_at_zero:
            violations.append("wait 回 0 之後真實連線池仍被使用")
        if (borrowed(tracked), real.active) != (0, 0):
            violations.append("計數沒有歸零")
    assert violations == []
    assert totals["ok"] > 0 and totals["rejected"] > 0


class EntryGatedPool(FakeRealPool):
    """在「呼叫真實 pool.connection()」之前停住：TrackedPool 已登記借用，但借用流程還沒進入真實
    連線池（entered 仍是 0）。close() 記下當時真實連線池內的借用數。"""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.reached = threading.Event()
        self.go_call = threading.Event()
        self.active_at_close = None

    def connection(self):
        self.reached.set()
        assert self.go_call.wait(TP_T)
        return super().connection()

    def close(self):
        self.active_at_close = self.active
        super().close()


@pytest.mark.parametrize("outcome", ["completes", "fails"])
def test_c1_close_after_registration_before_real_pool_drains_first(outcome):
    """C-1 補強：借用已登記、尚未進入真實連線池時觸發 close。

    已登記的借用要被 wait 看見，並照常完成（或失敗）後才歸零；close 之後的新借用被拒絕；
    持有者（模擬 2-ii 的 lifespan：close → wait → 歸零才關閉真實 pool）在 drain 完成前不關閉真實 pool。
    """
    real = EntryGatedPool(
        enter_error=PoolTimeout("timeout") if outcome == "fails" else None
    )
    tracked = TrackedPool(real)
    worker = TpWorker(lambda: run_on_pool(tracked, lambda conn: "ok"))
    worker.start()
    assert real.reached.wait(TP_T)
    assert (borrowed(tracked), real.entered) == (1, 0)  # 已登記、還沒進入真實 pool

    tracked.close()  # 在已登記、未進入真實 pool 的位置觸發 close

    def holder():
        remaining = tracked.wait(TP_T)
        if remaining == 0:
            real.close()
        return remaining

    closer = TpWorker(holder)
    closer.start()
    with pytest.raises(RepositoryUnavailableError):
        run_on_pool(tracked, lambda conn: None)  # close 之後的新借用被拒絕
    assert tracked.wait(0.05) == 1  # 已登記的借用被看見
    assert closer.is_alive() and real.close_calls == 0  # drain 完成前不關閉真實 pool
    assert real.entered == 0

    real.go_call.set()
    worker.finish()
    closer.finish()
    if outcome == "completes":
        assert worker.error is None and worker.result == "ok"
    else:
        assert isinstance(worker.error, RepositoryUnavailableError)
    assert real.entered == 1  # 已登記的借用照常進入真實 pool（close 不會中途拒絕它）
    assert closer.result == 0
    assert (real.close_calls, real.active_at_close) == (1, 0)
    assert (borrowed(tracked), real.active) == (0, 0)
