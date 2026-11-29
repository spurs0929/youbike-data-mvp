"""LINE 固定指令與定位查詢（LINE-1）：把使用者訊息轉成站點查詢，組出純文字回覆。

不呼叫 LLM（定版 v1.4 8.4 第 4 點：固定指令與定位查詢直接走 Repository）。
所有查詢經由 StationRepository；本模組不碰 LINE SDK，可以只用 InMemoryStationRepository 測試。

指令：
- 「說明」「help」「?」等：使用說明。
- 純數字 1～32 碼：視為站號，查單站。
- 其他文字（去除前後空白後 1～50 字）：站名關鍵字搜尋，最多顯示 MAX_REPLY_STATIONS 站。
  查詢成功但 0 筆、且關鍵字含「台」或「臺」時，兩字互換後再查一次（最多多查一次）；
  查詢失敗（資料庫無法使用、逾時等例外）不會再查。站名一律照資料原樣顯示。
- 位置訊息：附近 NEARBY_RADIUS_M 公尺內，依距離最多 MAX_REPLY_STATIONS 站。
- 其他訊息（貼圖、圖片、語音、檔案等）：固定提示，不查詢（v1.4 8.6.1：不接收圖片）。

站點狀態的呈現：
- 有效：可借、可還數量。
- 過期（invalid_reason = stale）：數量標為「最後已知」並標註「資料可能過時」，
  搭配資料時間顯示，不當作即時可借／可還資訊。
- 暫停營運（inactive，或 is_active 為 False）：只顯示「暫停營運」。
- 其他無效原因：不顯示數量（數值不可信），只顯示「資料異常」。
- 每站附資料時間（info_time，缺少時用 slot_time），以臺灣時間顯示。

時間：臺灣沒有夏令時間，固定使用 UTC+8，不依賴 zoneinfo（Windows 沒有內建時區資料庫）。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from repository import InvalidQueryError, StationRepository, StationStatus

TAIPEI = timezone(timedelta(hours=8), "Asia/Taipei")

MAX_REPLY_STATIONS = 5
NEARBY_RADIUS_M = 500.0
MAX_QUERY_LENGTH = 50  # 與 repository.MAX_KEYWORD_LENGTH 相同
NAME_PREFIX = "YouBike2.0_"

# 「台」「臺」互換（雙向）：資料中的站名與使用者輸入可能用不同寫法
TAI_SWAP = str.maketrans({"台": "臺", "臺": "台"})

HELP_WORDS = frozenset({"說明", "使用說明", "幫助", "help", "?", "？"})
STATION_ID_PATTERN = re.compile(r"[0-9]{1,32}")

HELP_TEXT = (
    "YouBike 站點查詢\n"
    "・輸入站名關鍵字，例如：市政府\n"
    "・輸入站號，例如：500101001\n"
    "・傳送位置：查附近 500 公尺內的站點\n"
    "資料約每 5 分鐘更新，實際車數以現場為準。"
)
UNSUPPORTED_TEXT = "目前只支援文字與位置訊息。輸入「說明」查看用法。"
TOO_LONG_TEXT = f"關鍵字太長了（最多 {MAX_QUERY_LENGTH} 字）。輸入「說明」查看用法。"
INVALID_LOCATION_TEXT = "無法辨識這個位置，請重新傳送。"
UNAVAILABLE_TEXT = "查詢服務暫時無法使用，請稍後再試。"
ERROR_TEXT = "查詢時發生錯誤，請稍後再試。"

Clock = Callable[[], datetime]


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def display_name(status: StationStatus) -> str:
    name = status.station_name or f"站號 {status.station_id}"
    if name.startswith(NAME_PREFIX):
        name = name[len(NAME_PREFIX) :] or name
    return name


def format_time(moment: datetime, now: datetime) -> str:
    local = moment.astimezone(TAIPEI)
    if local.date() == now.astimezone(TAIPEI).date():
        return local.strftime("%H:%M")
    return local.strftime("%m/%d %H:%M")


def format_status_line(status: StationStatus) -> str:
    if status.invalid_reason == "inactive" or status.is_active is False:
        return "暫停營運"
    counts = f"可借 {status.available_bikes} 台｜可還 {status.available_spaces} 位"
    if status.is_valid:
        return counts
    if status.invalid_reason == "stale":
        return f"最後已知 {counts}（資料可能過時，非即時）"
    return "資料異常，暫不顯示車數"


def format_station(status: StationStatus, now: datetime) -> str:
    title = display_name(status)
    if status.district:
        title += f"（{status.district}）"
    if status.distance_m is not None:
        title += f" 約 {round(status.distance_m)} 公尺"
    moment = status.info_time or status.slot_time
    return "\n".join(
        [title, format_status_line(status), f"資料時間 {format_time(moment, now)}"]
    )


def format_station_list(
    header: str, stations: list[StationStatus], now: datetime
) -> str:
    blocks = [header] + [format_station(s, now) for s in stations]
    return "\n\n".join(blocks)


class LineCommandHandler:
    """把 LINE 訊息內容轉成回覆文字。repository 的例外在這裡轉成固定訊息。"""

    def __init__(self, repository: StationRepository, *, clock: Clock | None = None):
        self._repository = repository
        self._clock = clock or _now_utc

    def reply_for_text(self, text: str) -> str:
        query = (text or "").strip()
        if not query or query.casefold() in HELP_WORDS:
            return HELP_TEXT
        if len(query) > MAX_QUERY_LENGTH:
            return TOO_LONG_TEXT
        now = self._clock()
        if STATION_ID_PATTERN.fullmatch(query):
            return self._lookup_station_id(query, now)
        return self._search(query, now)

    def reply_for_location(self, latitude: float, longitude: float) -> str:
        now = self._clock()
        try:
            found = self._repository.find_nearby(
                latitude, longitude, radius_m=NEARBY_RADIUS_M, limit=MAX_REPLY_STATIONS
            )
        except InvalidQueryError:
            return INVALID_LOCATION_TEXT
        if not found:
            return f"附近 {round(NEARBY_RADIUS_M)} 公尺內沒有站點資料。"
        header = f"附近 {round(NEARBY_RADIUS_M)} 公尺內的站點（由近到遠）："
        return format_station_list(header, found, now)

    def _lookup_station_id(self, station_id: str, now: datetime) -> str:
        status = self._repository.get_station(station_id)
        if status is None:
            # 站號查無時再當作站名關鍵字找一次（站名可能含數字，例如「101」）
            return self._search(station_id, now, not_found=f"查無站號 {station_id}。")
        return format_station(status, now)

    def _search(
        self, keyword: str, now: datetime, *, not_found: str | None = None
    ) -> str:
        try:
            found = self._repository.search_by_name(keyword, limit=MAX_REPLY_STATIONS)
            variant = keyword.translate(TAI_SWAP)
            if not found and variant != keyword:
                # 只在查詢成功但 0 筆時多查一次；例外直接往外丟，不重試
                found = self._repository.search_by_name(
                    variant, limit=MAX_REPLY_STATIONS
                )
        except InvalidQueryError:
            return HELP_TEXT
        if not found:
            return (
                not_found or f"找不到符合「{keyword}」的站點。"
            ) + "\n輸入「說明」查看用法。"
        header = f"符合「{keyword}」的站點："
        if len(found) == MAX_REPLY_STATIONS:
            header = f"符合「{keyword}」的站點（只顯示前 {MAX_REPLY_STATIONS} 個，可輸入更完整的站名）："
        return format_station_list(header, found, now)
