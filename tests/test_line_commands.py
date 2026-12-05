"""Tests for src/line_commands.py（LINE-1）：固定指令、站號、站名搜尋、定位查詢的回覆文字。

只用 InMemoryStationRepository 或假 repository，不連網、不需要資料庫。
"""

import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from line_commands import (
    HELP_TEXT,
    INVALID_LOCATION_TEXT,
    KNOWN_DISTRICTS,
    MAX_QUERY_LENGTH,
    MAX_REPLY_STATIONS,
    NEARBY_RADIUS_M,
    PRIVACY_HINT,
    PRIVACY_TEXT,
    PRIVACY_WORDS,
    TOO_LONG_TEXT,
    WELCOME_TEXT,
    LineCommandHandler,
    TextQueryKind,
    display_name,
    format_station,
    format_status_line,
    format_time,
    strip_district_suffix,
)
from repository import (
    InMemoryStationRepository,
    InvalidQueryError,
    RepositoryUnavailableError,
    StationStatus,
)

NOW = datetime(2026, 11, 23, 7, 0, tzinfo=timezone.utc)  # 臺灣時間 11/23 15:00
SLOT = NOW - timedelta(minutes=5)


def station(station_id, name="YouBike2.0_測試站", lat=25.0330, lng=121.5654, **kw):
    status = StationStatus(
        station_id=station_id,
        station_name=name,
        district="信義區",
        address="某路",
        latitude=lat,
        longitude=lng,
        total_spaces=20,
        available_bikes=5,
        available_spaces=15,
        is_active=True,
        is_valid=True,
        invalid_reason=None,
        info_time=SLOT - timedelta(minutes=1),
        slot_time=SLOT,
    )
    return replace(status, **kw)


class SpyRepository:
    """記錄呼叫參數；回傳固定結果。"""

    def __init__(self, result=()):
        self.calls = []
        self.result = list(result)

    def get_station(self, station_id):
        self.calls.append(("get_station", station_id))  # 一律查無（隱含回傳 None）

    def search_by_name(self, keyword, limit=10):
        self.calls.append(("search_by_name", keyword, limit))
        return self.result

    def find_nearby(self, latitude, longitude, radius_m=500.0, limit=10):
        self.calls.append(("find_nearby", latitude, longitude, radius_m, limit))
        return self.result


def handler(stations=(), repository=None):
    repo = repository or InMemoryStationRepository(stations)
    return LineCommandHandler(repo, clock=lambda: NOW)


@pytest.mark.parametrize(
    ("text", "stations", "kind"),
    [
        ("說明", (), TextQueryKind.HELP),
        ("隱私", (), TextQueryKind.PRIVACY),
        ("站" * 51, (), TextQueryKind.INVALID),
        ("\0", (), TextQueryKind.INVALID),
        ("101", (), TextQueryKind.ID_NOT_FOUND),
        ("101", (station("42", "101廣場"),), TextQueryKind.FOUND),
        ("台大", (), TextQueryKind.NAME_NOT_FOUND),
        ("台大", (station("42", "臺大"),), TextQueryKind.FOUND),
    ],
)
def test_structured_query_classification(text, stations, kind):
    command = handler(stations)
    result = command.query_text(text)
    assert result.kind is kind
    assert result.text == command.reply_for_text(text)


# ================================================================ 說明與輸入限制


@pytest.mark.parametrize(
    "text", ["說明", "使用說明", "幫助", "help", "HELP", "?", "？", "", "   ", " 說明 "]
)
def test_help_words_and_empty_text_show_help(text):
    repo = SpyRepository()
    assert handler(repository=repo).reply_for_text(text) == HELP_TEXT
    assert repo.calls == []


def test_too_long_text_is_rejected_without_query():
    repo = SpyRepository()
    assert (
        handler(repository=repo).reply_for_text("站" * (MAX_QUERY_LENGTH + 1))
        == TOO_LONG_TEXT
    )
    assert repo.calls == []


def test_max_length_text_is_searched():
    repo = SpyRepository()
    handler(repository=repo).reply_for_text("站" * MAX_QUERY_LENGTH)
    assert repo.calls == [
        ("search_by_name", "站" * MAX_QUERY_LENGTH, MAX_REPLY_STATIONS)
    ]


def test_invalid_query_from_repository_shows_help():
    class Rejecting(SpyRepository):
        def search_by_name(self, keyword, limit=10):
            raise InvalidQueryError("bad")

    assert handler(repository=Rejecting()).reply_for_text("abc") == HELP_TEXT


# ================================================================ 站號


def test_station_id_lookup_returns_single_station():
    text = handler([station("500101001", "YouBike2.0_捷運市政府站")]).reply_for_text(
        "500101001"
    )
    assert text == "捷運市政府站（信義區）\n可借 5 台｜可還 15 位\n資料時間 14:54"


def test_unknown_station_id_falls_back_to_name_search():
    stations = [station("S1", "YouBike2.0_台北101")]
    text = handler(stations).reply_for_text("101")
    assert "台北101（信義區）" in text


def test_unknown_station_id_with_no_name_match():
    text = handler([station("S1")]).reply_for_text("999999999")
    assert text.startswith("查無站號 999999999。")
    assert "說明" in text


def test_explicit_station_id_miss_takes_precedence_over_keyword_shape():
    # 保護 _search 的結果分類契約。公開入口目前只把 ASCII 數字視為站號。
    command = handler(repository=SpyRepository())
    result = command._search("S1", NOW, not_found="查無站號 S1。")
    assert result.kind is TextQueryKind.ID_NOT_FOUND
    assert result.text.startswith("查無站號 S1。")


def test_digits_longer_than_station_id_are_searched_as_keyword():
    repo = SpyRepository()
    handler(repository=repo).reply_for_text("1" * 33)
    assert repo.calls == [("search_by_name", "1" * 33, MAX_REPLY_STATIONS)]


# ================================================================ 站名搜尋


def test_search_not_found_mentions_keyword():
    text = handler([station("S1")]).reply_for_text("不存在")
    assert text == "找不到符合「不存在」的站點。\n輸入「說明」查看用法。"


def test_search_lists_matches_with_header():
    stations = [station("S1", "YouBike2.0_市府A"), station("S2", "YouBike2.0_市府B")]
    text = handler(stations).reply_for_text("市府")
    blocks = text.split("\n\n")
    assert blocks[0] == "符合「市府」的站點："
    assert blocks[1].startswith("市府A（信義區）")
    assert blocks[2].startswith("市府B（信義區）")


def test_search_with_full_page_hints_more_results():
    stations = [
        station(f"S{i}", f"YouBike2.0_市府{i}") for i in range(MAX_REPLY_STATIONS + 2)
    ]
    text = handler(stations).reply_for_text("市府")
    blocks = text.split("\n\n")
    assert len(blocks) == 1 + MAX_REPLY_STATIONS
    assert f"只顯示前 {MAX_REPLY_STATIONS} 個" in blocks[0]


def test_search_passes_reply_limit_to_repository():
    repo = SpyRepository()
    handler(repository=repo).reply_for_text("  市府  ")
    assert repo.calls == [("search_by_name", "市府", MAX_REPLY_STATIONS)]


# ================================================================ 台／臺互換

TAI_CASES = [
    # (使用者輸入, 資料中的站名, 第二次查詢用的關鍵字)
    ("台大", "YouBike2.0_臺大資訊大樓", "臺大"),
    ("臺北101", "YouBike2.0_捷運台北101/世貿站", "台北101"),
]


@pytest.mark.parametrize("typed,name,variant", TAI_CASES)
def test_tai_variant_is_searched_once_when_no_match(typed, name, variant):
    text = handler([station("S1", name)]).reply_for_text(typed)
    # 站名照資料原樣顯示（只去掉前綴），不改寫成使用者的寫法
    assert name.removeprefix("YouBike2.0_") + "（信義區）" in text
    assert text.startswith(f"符合「{typed}」的站點：")


@pytest.mark.parametrize("typed,name,variant", TAI_CASES)
def test_tai_fallback_queries_at_most_once_more(typed, name, variant):
    repo = SpyRepository()  # 一律 0 筆
    text = handler(repository=repo).reply_for_text(typed)
    assert repo.calls == [
        ("search_by_name", typed, MAX_REPLY_STATIONS),
        ("search_by_name", variant, MAX_REPLY_STATIONS),
    ]
    assert text.startswith(f"找不到符合「{typed}」的站點。")


def test_no_tai_fallback_when_first_search_has_results():
    repo = SpyRepository([station("S1", "YouBike2.0_台大")])
    handler(repository=repo).reply_for_text("台大")
    assert repo.calls == [("search_by_name", "台大", MAX_REPLY_STATIONS)]


def test_no_tai_fallback_without_tai_character():
    repo = SpyRepository()
    handler(repository=repo).reply_for_text("市府")
    assert repo.calls == [("search_by_name", "市府", MAX_REPLY_STATIONS)]


@pytest.mark.parametrize(
    "exc", [RepositoryUnavailableError("timeout"), RuntimeError("boom")]
)
def test_no_tai_fallback_when_search_fails(exc):
    class Failing(SpyRepository):
        def search_by_name(self, keyword, limit=10):
            self.calls.append(("search_by_name", keyword, limit))
            raise exc

    repo = Failing()
    with pytest.raises(type(exc)):  # 交給 webhook 轉成固定訊息
        handler(repository=repo).reply_for_text("台大")
    assert repo.calls == [("search_by_name", "台大", MAX_REPLY_STATIONS)]


def test_no_tai_fallback_when_query_is_rejected():
    class Rejecting(SpyRepository):
        def search_by_name(self, keyword, limit=10):
            self.calls.append(("search_by_name", keyword, limit))
            raise InvalidQueryError("bad")

    repo = Rejecting()
    assert handler(repository=repo).reply_for_text("台大") == HELP_TEXT
    assert len(repo.calls) == 1


# ================================================================ 定位查詢


def test_location_lists_nearby_by_distance():
    near = station("S1", "YouBike2.0_近", lat=25.0331, lng=121.5654)
    far = station("S2", "YouBike2.0_遠", lat=25.0360, lng=121.5654)
    outside = station("S3", "YouBike2.0_外", lat=25.0500, lng=121.5654)
    text = handler([far, near, outside]).reply_for_location(25.0330, 121.5654)
    blocks = text.split("\n\n")
    assert blocks[0] == "附近 500 公尺內的站點（由近到遠）："
    assert blocks[1].startswith("近（信義區） 約 11 公尺")
    assert blocks[2].startswith("遠（信義區） 約 334 公尺")
    assert len(blocks) == 3


def test_location_uses_fixed_radius_and_limit():
    repo = SpyRepository()
    handler(repository=repo).reply_for_location(25.0, 121.5)
    assert repo.calls == [
        ("find_nearby", 25.0, 121.5, NEARBY_RADIUS_M, MAX_REPLY_STATIONS)
    ]


def test_location_without_stations():
    assert (
        handler([]).reply_for_location(25.0, 121.5) == "附近 500 公尺內沒有站點資料。"
    )


@pytest.mark.parametrize(
    "lat,lng", [(91.0, 121.5), (25.0, 181.0), (float("nan"), 121.5)]
)
def test_invalid_location(lat, lng):
    assert (
        handler([station("S1")]).reply_for_location(lat, lng) == INVALID_LOCATION_TEXT
    )


# ================================================================ 狀態呈現


def test_status_line_valid():
    assert format_status_line(station("S1")) == "可借 5 台｜可還 15 位"


def test_status_line_stale_keeps_counts_with_warning():
    stale = station("S1", is_valid=False, invalid_reason="stale")
    assert (
        format_status_line(stale)
        == "最後已知 可借 5 台｜可還 15 位（資料可能過時，非即時）"
    )


def test_stale_station_reply_shows_last_known_counts_with_data_time():
    old = station(
        "S1",
        "YouBike2.0_市府站",
        is_valid=False,
        invalid_reason="stale",
        info_time=NOW - timedelta(hours=20),  # 臺灣 11/22 19:00，不是今天
    )
    text = handler([old]).reply_for_text("市府")
    assert "最後已知 可借 5 台｜可還 15 位（資料可能過時，非即時）" in text
    assert "資料時間 11/22 19:00" in text


@pytest.mark.parametrize(
    "overrides",
    [
        {"is_valid": False, "invalid_reason": "inactive", "is_active": False},
        {"is_valid": False, "invalid_reason": "capacity_invalid", "is_active": False},
    ],
)
def test_status_line_inactive(overrides):
    assert format_status_line(station("S1", **overrides)) == "暫停營運"


@pytest.mark.parametrize(
    "overrides",
    [
        {
            "is_valid": False,
            "invalid_reason": "capacity_invalid",
            "available_bikes": 99,
        },
        {"is_valid": False, "invalid_reason": "count_invalid", "available_bikes": -1},
        {
            "is_valid": False,
            "invalid_reason": "missing_field",
            "is_active": None,
            "available_bikes": None,
            "available_spaces": None,
        },
    ],
)
def test_status_line_invalid_hides_counts(overrides):
    line = format_status_line(station("S1", **overrides))
    assert line == "資料異常，暫不顯示車數"
    assert "None" not in line and "99" not in line


def test_display_name_strips_prefix_and_handles_missing_name():
    assert display_name(station("S1", "YouBike2.0_市府站")) == "市府站"
    assert display_name(station("S1", "一般站名")) == "一般站名"
    assert display_name(station("S1", None)) == "站號 S1"
    assert display_name(station("S1", "YouBike2.0_")) == "YouBike2.0_"


def test_station_without_district():
    text = handler([station("S1", "YouBike2.0_市府站", district=None)]).reply_for_text(
        "S1市府"
    )
    assert "找不到" in text  # 「S1市府」不是站名子字串
    text = handler([station("S1", "YouBike2.0_市府站", district=None)]).reply_for_text(
        "市府"
    )
    assert "\n市府站\n" in text


# ================================================================ 時間


def test_format_time_same_day_and_other_day_in_taipei():
    assert (
        format_time(datetime(2026, 11, 23, 6, 54, tzinfo=timezone.utc), NOW) == "14:54"
    )
    # UTC 11/22 17:30 ＝ 臺灣 11/23 01:30，與「現在」同一天
    assert (
        format_time(datetime(2026, 11, 22, 17, 30, tzinfo=timezone.utc), NOW) == "01:30"
    )
    # UTC 11/22 15:30 ＝ 臺灣 11/22 23:30，前一天
    assert (
        format_time(datetime(2026, 11, 22, 15, 30, tzinfo=timezone.utc), NOW)
        == "11/22 23:30"
    )


def test_missing_info_time_falls_back_to_slot_time():
    text = handler([station("S1", "YouBike2.0_市府站", info_time=None)]).reply_for_text(
        "市府"
    )
    assert "資料時間 14:55" in text


# ================================================================ 說明不列站號（B1a）


def test_help_text_has_no_station_id_example():
    assert "站號" not in HELP_TEXT
    assert (
        re.search(r"[0-9]{6,}", HELP_TEXT) is None
    )  # 「500 公尺」「5 分鐘」可以，站號不行
    assert "市政府" in HELP_TEXT  # 站名範例仍在


def test_station_id_lookup_still_works_after_help_change():
    stations = [station("500101001", "YouBike2.0_捷運市政府站")]
    assert handler(stations).reply_for_text("500101001").startswith("捷運市政府站")


# ================================================================ 查詢前去行政區尾綴（B1a）


@pytest.mark.parametrize(
    "typed,expected",
    [
        ("市政府（信義區）", "市政府"),  # 回覆實際的格式：全形
        ("市政府(信義區)", "市政府"),  # 半形
        ("市政府(信義區）", "市政府"),  # 混用
        ("市政府 （信義區）", "市政府"),  # 括號前有空白
        ("市政府（ 信義區 ）", "市政府"),  # 括號內有空白
        ("捷運市政府站(3號出口)（信義區）", "捷運市政府站(3號出口)"),  # 只去最後一組
        ("臺大圖書館（臺大公館校區）", "臺大圖書館"),  # sarea 的特殊區域
        ("捷運市政府站(3號出口)", "捷運市政府站(3號出口)"),  # 不是行政區
        (
            "臺北市立大學(天母校區)",
            "臺北市立大學(天母校區)",
        ),  # 真實站名，校區不是行政區
        (
            "國立臺灣戲曲學院(內湖校區)",
            "國立臺灣戲曲學院(內湖校區)",
        ),  # 「內湖校區」≠「內湖區」
        ("臺北市政府", "臺北市政府"),  # 沒有括號
        ("市府（板橋區）", "市府（板橋區）"),  # 未知區域（新北）：不去掉
        ("市府（信義）", "市府（信義）"),  # 不完整的名稱
        ("（信義區）", "（信義區）"),  # 去掉會是空字串：原樣
        ("　（信義區）", "　（信義區）"),  # 前面只有空白：原樣
        ("市政府（信義區）（信義區）", "市政府（信義區）"),  # 只去一次
        ("信義區", "信義區"),
        ("市政府（信義區）站", "市政府（信義區）站"),  # 不在結尾
        ("市政府((信義區))", "市政府((信義區))"),  # 巢狀括號不處理
    ],
)
def test_strip_district_suffix(typed, expected):
    assert strip_district_suffix(typed) == expected


def test_known_districts_match_source_data():
    # 臺北市 12 區＋臺大公館校區（來源 sarea 的全部值，2026-12-01 查證）
    assert len(KNOWN_DISTRICTS) == 13
    assert "臺大公館校區" in KNOWN_DISTRICTS
    assert all(name.endswith("區") for name in KNOWN_DISTRICTS)


@pytest.mark.parametrize("district", ["信義區", "臺大公館校區"])
def test_copied_station_title_from_reply_finds_the_station(district):
    target = station("500101001", "YouBike2.0_捷運市政府站(3號出口)", district=district)
    stations = [target, station("500101002", "YouBike2.0_市府轉運站")]
    title = format_station(target, NOW).split("\n")[0]  # 回覆裡實際顯示的第一行
    assert title == f"捷運市政府站(3號出口)（{district}）"
    text = handler(stations).reply_for_text(title)
    assert "符合「捷運市政府站(3號出口)」的站點" in text
    assert "市府轉運站" not in text


def test_stripped_keyword_is_what_reaches_repository():
    repo = SpyRepository()
    handler(repository=repo).reply_for_text("  市政府（信義區） ")
    assert repo.calls[0] == ("search_by_name", "市政府", MAX_REPLY_STATIONS)


def test_suffix_only_input_does_not_become_empty_query():
    repo = SpyRepository()
    handler(repository=repo).reply_for_text("（信義區）")
    assert repo.calls[0] == ("search_by_name", "（信義區）", MAX_REPLY_STATIONS)


def test_name_with_campus_parentheses_is_searched_unchanged():
    repo = SpyRepository()
    handler(repository=repo).reply_for_text("臺北市立大學(天母校區)")
    assert repo.calls[0][1] == "臺北市立大學(天母校區)"


def test_copied_title_slightly_over_limit_is_accepted_after_stripping():
    name = "站" * MAX_QUERY_LENGTH
    repo = SpyRepository()
    handler(repository=repo).reply_for_text(name + "（信義區）")
    assert repo.calls[0][1] == name


def test_overlong_text_is_still_rejected_after_stripping():
    repo = SpyRepository()
    text = handler(repository=repo).reply_for_text(
        "站" * (MAX_QUERY_LENGTH + 1) + "（信義區）"
    )
    assert text == TOO_LONG_TEXT
    assert repo.calls == []


def test_station_id_with_district_suffix_is_looked_up_as_id():
    stations = [station("500101001", "YouBike2.0_捷運市政府站")]
    text = handler(stations).reply_for_text("500101001（信義區）")
    assert text.startswith("捷運市政府站（信義區）")


def test_reply_still_shows_district():
    text = handler([station("500101001", "YouBike2.0_捷運市政府站")]).reply_for_text(
        "捷運市政府站"
    )
    assert "捷運市政府站（信義區）" in text


# ================================================================ 附近查詢標題（B1a-2）


@pytest.mark.parametrize(
    "typed,expected",
    [
        ("捷運市政府站（信義區） 約 180 公尺", "捷運市政府站"),
        ("捷運市政府站（信義區） 約 0 公尺", "捷運市政府站"),  # 0 也是 round() 的結果
        ("捷運市政府站(3號出口)（信義區） 約 11 公尺", "捷運市政府站(3號出口)"),
        ("臺大圖書館（臺大公館校區） 約 499 公尺", "臺大圖書館"),
        # 以下維持原樣
        ("捷運市政府站（信義區） 約 -1 公尺", "捷運市政府站（信義區） 約 -1 公尺"),
        ("捷運市政府站（信義區） 約 1.5 公尺", "捷運市政府站（信義區） 約 1.5 公尺"),
        ("捷運市政府站（信義區） 約 012 公尺", "捷運市政府站（信義區） 約 012 公尺"),
        (
            "捷運市政府站（信義區） 約 １８０ 公尺",
            "捷運市政府站（信義區） 約 １８０ 公尺",
        ),
        ("捷運市政府站（信義區）約 180 公尺", "捷運市政府站（信義區）約 180 公尺"),
        ("捷運市政府站（信義區） 約180公尺", "捷運市政府站（信義區） 約180公尺"),
        ("捷運市政府站（信義區） 180 公尺", "捷運市政府站（信義區） 180 公尺"),
        ("捷運市政府站（信義區） 約 180 米", "捷運市政府站（信義區） 約 180 米"),
        ("市府（板橋區） 約 180 公尺", "市府（板橋區） 約 180 公尺"),  # 未知區域
        ("捷運市政府站 約 180 公尺", "捷運市政府站 約 180 公尺"),  # 沒有行政區
        ("臺北市立大學(天母校區) 約 180 公尺", "臺北市立大學(天母校區) 約 180 公尺"),
        ("仁愛路四段 300 公尺處", "仁愛路四段 300 公尺處"),  # 一般含「公尺」的文字
        ("（信義區） 約 180 公尺", "（信義區） 約 180 公尺"),  # 去掉會是空字串
    ],
)
def test_strip_nearby_title(typed, expected):
    assert strip_district_suffix(typed) == expected


@pytest.mark.parametrize("distance", [0.0, 0.4, 11.2, 180.0, 333.6, 499.9])
@pytest.mark.parametrize("district", ["信義區", "臺大公館校區"])
def test_nearby_title_round_trip(distance, district):
    target = station(
        "500101001",
        "YouBike2.0_捷運市政府站(3號出口)",
        district=district,
        distance_m=distance,
    )
    title = format_station(target, NOW).split("\n")[0]  # 附近查詢回覆實際顯示的第一行
    assert title.endswith(f"（{district}） 約 {round(distance)} 公尺")
    assert strip_district_suffix(title) == "捷運市政府站(3號出口)"
    stations = [
        replace(target, distance_m=None),
        station("500101002", "YouBike2.0_市府轉運站"),
    ]
    text = handler(stations).reply_for_text(title)
    assert "符合「捷運市政府站(3號出口)」的站點" in text
    assert "市府轉運站" not in text


def test_nearby_title_from_location_reply_round_trip():
    stations = [
        station("500101001", "YouBike2.0_捷運市政府站", lat=25.0410, lng=121.5654),
        station("500101002", "YouBike2.0_市府轉運站", lat=25.0412, lng=121.5654),
    ]
    reply = handler(stations).reply_for_location(25.0410, 121.5654)
    first_station_title = reply.split("\n\n")[1].split("\n")[0]
    assert " 約 " in first_station_title and first_station_title.endswith(" 公尺")
    text = handler(stations).reply_for_text(first_station_title)
    assert text.startswith("符合「捷運市政府站」的站點")
    assert "市府轉運站" not in text


@pytest.mark.parametrize(
    "text", [chr(0) + "市政府", "市" + chr(0) + "政府", "市政府" + chr(0)]
)
def test_text_with_nul_shows_help(text):
    assert handler([station("1")]).reply_for_text(text) == HELP_TEXT


# ================================================================ 隱私說明（T1，設計 v1.4 8.5 第 4 點）


@pytest.mark.parametrize("text", [*sorted(PRIVACY_WORDS), "PRIVACY", " 隱私 "])
def test_privacy_words_show_notice_without_query(text):
    repo = SpyRepository()
    result = handler(repository=repo).query_text(text)
    assert (result.kind, result.text) == (TextQueryKind.PRIVACY, PRIVACY_TEXT)
    assert repo.calls == []


@pytest.mark.parametrize("text", ["隱私權政策", "我的隱私", "隱"])
def test_privacy_command_is_exact_match_only(text):
    # 只有完全相符才是指令；其他文字照常當站名搜尋
    assert handler().query_text(text).kind is not TextQueryKind.PRIVACY


def test_help_text_ends_with_privacy_hint():
    assert HELP_TEXT.endswith("\n" + PRIVACY_HINT)
    assert "OpenAI" in PRIVACY_HINT and "「隱私」" in PRIVACY_HINT
    assert all(word.casefold() == word for word in PRIVACY_WORDS)


def test_welcome_text_contains_usage_and_full_privacy_notice():
    assert WELCOME_TEXT.startswith("歡迎使用 YouBike 站點查詢！\n")
    assert PRIVACY_TEXT in WELCOME_TEXT
    assert "市政府" in WELCOME_TEXT and "「隱私」" in WELCOME_TEXT


def test_privacy_notice_matches_implementation_constants():
    # 說明文字裡的數字必須與實際程式／部署設定一致；改其中一邊時這個測試會失敗
    from line_llm import MEMORY_TTL_S
    from line_store import EVENT_RETENTION_DAYS, USAGE_RETENTION_DAYS
    from llm_agent import MEMORY_TURNS
    from rate_limiter import KEY_TTL_SECONDS

    assert f"保存約 {EVENT_RETENTION_DAYS} 天" in PRIVACY_TEXT
    assert f"保存約 {USAGE_RETENTION_DAYS} 天" in PRIVACY_TEXT
    assert f"保存約 {KEY_TTL_SECONDS // 60} 分鐘" in PRIVACY_TEXT
    assert KEY_TTL_SECONDS % 60 == 0
    assert f"最近 {MEMORY_TURNS} 輪" in PRIVACY_TEXT
    assert f"超過 {int(MEMORY_TTL_S // 60)} 分鐘" in PRIVACY_TEXT
    assert MEMORY_TTL_S % 60 == 0


def test_privacy_notice_log_retention_matches_journald_config():
    from pathlib import Path

    conf = (
        Path(__file__).resolve().parents[1] / "deploy" / "journald-youbike.conf"
    ).read_text(encoding="utf-8")
    match = re.search(r"^MaxRetentionSec=([0-9]+)day$", conf, re.MULTILINE)
    assert match is not None
    assert f"原則上保存不超過 {match.group(1)} 天" in PRIVACY_TEXT


def test_privacy_notice_covers_required_points_without_overclaiming():
    # 8.5 第 4 點：記錄哪些資料、用途、保存多久；AI 查詢會把遮罩後的訊息送往 OpenAI
    for phrase in (
        "不保存 LINE 使用者 ID 原文",
        "用於避免重複處理",
        "用於額度控制",
        "送到 OpenAI",
        "程式不會附帶 LINE 使用者 ID",
        "系統日誌記錄事件編號",
        "嘗試自動遮蔽可辨識的",
        "身分證／居留證字號",
        "無法涵蓋所有個人資料",
        "不用於訓練模型",
        "濫用監控紀錄最多 30 天",
        "可能更久",
    ):
        assert phrase in PRIVACY_TEXT, phrase
    # 不宣稱未經驗證的匿名化或「不保存」：雜湊代碼不是匿名，OpenAI 端有濫用監控紀錄
    for claim in ("匿名", "完全不保存", "不會保存任何", "零保留", "立即刪除"):
        assert claim not in WELCOME_TEXT, claim


@pytest.mark.parametrize("text", [HELP_TEXT, PRIVACY_TEXT, WELCOME_TEXT])
def test_fixed_privacy_texts_are_plain_and_fit_line_limit(text):
    # LINE 上限 5,000（UTF-16 code unit）；不含控制、格式（零寬、Bidi）或私用區字元，也不含網址
    import unicodedata

    from line_webhook import MAX_TEXT_LENGTH, utf16_length

    assert utf16_length(text) <= MAX_TEXT_LENGTH
    assert all(
        char == "\n" or unicodedata.category(char) not in {"Cc", "Cf", "Co"}
        for char in text
    )
    assert "http" not in text and "www." not in text
