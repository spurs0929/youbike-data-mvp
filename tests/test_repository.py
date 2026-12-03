"""Tests for src/repository.py（API-1）：參數驗證、LIKE 跳脫、距離與方框計算。

不連資料庫。資料庫查詢的整合測試見 tests/test_repository_db.py。
"""

import math
from datetime import datetime, timezone

import pytest

import repository as repo
from repository import (
    EARTH_RADIUS_M,
    MAX_KEYWORD_LENGTH,
    MAX_RADIUS_M,
    MAX_RESULTS,
    InvalidQueryError,
    PostgresStationRepository,
    bounding_box,
    escape_like,
    haversine_m,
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
