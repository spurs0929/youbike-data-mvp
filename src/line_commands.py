"""LINE 固定指令與定位查詢（LINE-1）：把使用者訊息轉成站點查詢，組出純文字回覆。

不呼叫 LLM（定版 v1.4 8.4 第 4 點：固定指令與定位查詢直接走 Repository）。
所有查詢經由 StationRepository；本模組不碰 LINE SDK，可以只用 InMemoryStationRepository 測試。

指令：
- 「說明」「help」「?」等：使用說明（B1a 起不再列出站號範例：使用者不會記 9 碼站號，回覆也不顯示站號）。
  最後一行是隱私提示，指向「隱私」指令（T1，設計 v1.4 8.5 第 4 點）。
- 「隱私」「privacy」等：完整隱私說明（PRIVACY_TEXT），不查詢、不進 AI 查詢。
- 加好友（follow 事件，在 line_webhook 處理）：回 WELCOME_TEXT（用法＋隱私說明），不查詢、不進 AI 查詢。
- 純數字 1～32 碼：視為站號，查單站（功能保留，只是不寫在說明裡）。
- 其他文字（去除前後空白後 1～50 字）：站名關鍵字搜尋，最多顯示 MAX_REPLY_STATIONS 站。
  查詢前先去掉結尾的「（○○區）」或「(○○區)」（B1a，見 strip_district_suffix），
  讓使用者複製回覆裡的「站名（行政區）」再查也找得到。只處理 KNOWN_DISTRICTS 裡的名稱，
  站名本身的括號（例如「(3號出口)」「(天母校區)」）不受影響。
  附近查詢的標題「站名（行政區） 約 N 公尺」（format_station 產生的固定格式）也一起去掉（B1a-2）。
  已知限制：
  - 行政區只用來去掉尾綴，不當查詢條件：仍是站名子字串搜尋、依站名排序取前 MAX_REPLY_STATIONS 筆。
    跨區同名站會一起列出（每筆附行政區）；「站名前面多了字」的站有 5 個以上時，目標站可能不在前 5 筆。
  - 沒有行政區的站，附近查詢標題是「站名 約 N 公尺」，不處理（避免誤刪使用者輸入的「約…公尺」）。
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
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum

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

# 臺北市 YouBike 2.0 來源資料 sarea 欄位的全部值（12 個行政區＋臺大公館校區；2026-12-01 查證）。
# 回覆以「站名（district）」顯示，查詢前只去掉這些名稱的尾綴。
# 不在清單裡的名稱（例如新增區域）不會被去掉：查詢結果與 B1a 之前相同，不會誤刪。
KNOWN_DISTRICTS = frozenset(
    {
        "中正區",
        "大同區",
        "中山區",
        "松山區",
        "大安區",
        "萬華區",
        "信義區",
        "士林區",
        "北投區",
        "內湖區",
        "南港區",
        "文山區",
        "臺大公館校區",
    }
)
# 結尾的一組括號（全形或半形，可混用）；括號內不可再有括號。前面的站名至少 1 字。
# 括號後可接 format_station() 附近查詢的距離：「 約 N 公尺」（半形空白、ASCII 非負整數、不補 0）。
# 距離只在行政區符合時才一起去掉；負數、小數、全形數字、其他空白寫法都不符合，整段原樣。
DISTRICT_SUFFIX_PATTERN = re.compile(
    r"(.+?)\s*[(（]([^()（）]+)[)）](?: 約 (?:0|[1-9][0-9]*) 公尺)?"
)

PRIVACY_WORDS = frozenset({"隱私", "隱私說明", "隱私權", "privacy"})

USAGE_TEXT = (
    "・輸入站名關鍵字，例如：市政府\n"
    "・傳送位置：查附近 500 公尺內的站點\n"
    "資料約每 5 分鐘更新，實際車數以現場為準。"
)
PRIVACY_HINT = (
    "隱私：站名查不到時可能改用 AI 查詢，訊息會先遮蔽部分個資再送往 OpenAI；"
    "輸入「隱私」查看完整說明。"
)
HELP_TEXT = "YouBike 站點查詢\n" + USAGE_TEXT + "\n" + PRIVACY_HINT

# 隱私說明（T1，設計 v1.4 8.5 第 4 點）。每一項都要與程式和部署設定一致，
# tests/test_line_commands.py 會比對這裡的數字與對應常數；改其中一邊就要改另一邊。
# - 事件紀錄 7 天、每日用量 30 天：docs/schema.md 第八節、src/line_cleanup_job.py（每天清理一次）
# - 限流計數約 2 分鐘：rate_limiter.KEY_TTL_SECONDS
# - 系統日誌原則上不超過 14 天：deploy/journald-youbike.conf（MaxRetentionSec=14day，另有 200 MB 上限）；
#   outcome 行含 webhookEventId、事件類型、user_log_id（16 碼），見 line_webhook._log_outcome
# - 對話記憶 2 輪、10 分鐘：llm_agent.MEMORY_TURNS、line_llm.MEMORY_TTL_S；
#   過期項目是在下一次 AI 查詢（讀或寫記憶）時清除，服務重新啟動也會清空，所以不寫成「10 分鐘後刪除」
# - 遮蔽類別：llm_guard.mask_pii（電話、Email、身分證／居留證字號、信用卡號）；規則比對，姓名、地址不處理。
#   「不會附帶 LINE 使用者 ID」指程式不送出 userId（llm_agent 拿不到 userId；user_hash 只用於輸出掃描），
#   不保證使用者自己打在訊息裡的內容都會被遮蔽
# - OpenAI：官方文件 https://developers.openai.com/api/docs/guides/your-data（2026-12-05 查證）：
#   API 資料預設不用於訓練（除非組織自行選擇分享）；/v1/responses 濫用監控紀錄保存 30 天，
#   法律要求或為防止危害時可能更久。程式另以 store=False 呼叫，但不據此宣稱 OpenAI 不保存。
PRIVACY_TEXT = (
    "【隱私說明】\n"
    "1. 保存的資料\n"
    "・不保存 LINE 使用者 ID 原文，改用以金鑰雜湊產生的代碼。\n"
    "・每次事件（傳訊息、加好友等）記錄這個代碼、事件編號、類型、處理狀態與時間，"
    "用於避免重複處理，保存約 7 天。\n"
    "・使用 AI 查詢時，記錄每日使用次數，用於額度控制，保存約 30 天。\n"
    "・頻率限制的計數保存約 2 分鐘。\n"
    "・系統日誌記錄事件編號、類型、處理結果與另一組簡短代碼，用於除錯，"
    "原則上保存不超過 14 天。\n"
    "2. 訊息內容與位置\n"
    "・只用於查詢站點並回覆，不寫入資料庫或系統日誌。\n"
    "3. AI 查詢（OpenAI）\n"
    "・一對一聊天中，站名查不到時，可能改用 AI 查詢：訊息會先嘗試自動遮蔽可辨識的電話、"
    "Email、身分證／居留證字號及信用卡號，再送到 OpenAI；程式不會附帶 LINE 使用者 ID。\n"
    "・自動遮蔽無法涵蓋所有個人資料（例如姓名、地址），請不要在訊息中輸入個人資料。\n"
    "・為了接續對話，最近 2 輪（遮蔽後的訊息與 AI 回覆）暫存在伺服器記憶體，"
    "不寫入資料庫；超過 10 分鐘就不再使用，並在之後的 AI 查詢或服務重新啟動時清除。\n"
    "・依 OpenAI 官方說明，API 資料預設不用於訓練模型；"
    "OpenAI 會保存濫用監控紀錄最多 30 天，法律要求或為防止危害時可能更久。\n"
    "・站名查得到或傳送位置時，不會使用 AI 查詢，也不會送到 OpenAI。"
)
WELCOME_TEXT = (
    "歡迎使用 YouBike 站點查詢！\n"
    + USAGE_TEXT
    + "\n\n"
    + PRIVACY_TEXT
    + "\n\n之後輸入「隱私」可再次查看這份說明，輸入「說明」查看用法。"
)
UNSUPPORTED_TEXT = "目前只支援文字與位置訊息。輸入「說明」查看用法。"
TOO_LONG_TEXT = f"關鍵字太長了（最多 {MAX_QUERY_LENGTH} 字）。輸入「說明」查看用法。"
INVALID_LOCATION_TEXT = "無法辨識這個位置，請重新傳送。"
UNAVAILABLE_TEXT = "查詢服務暫時無法使用，請稍後再試。"
ERROR_TEXT = "查詢時發生錯誤，請稍後再試。"

Clock = Callable[[], datetime]


class TextQueryKind(Enum):
    HELP = "help"
    PRIVACY = "privacy"
    INVALID = "invalid"
    FOUND = "found"
    ID_NOT_FOUND = "id_not_found"
    NAME_NOT_FOUND = "name_not_found"


@dataclass(frozen=True, slots=True)
class TextQueryResult:
    kind: TextQueryKind
    text: str


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def display_name(status: StationStatus) -> str:
    name = status.station_name or f"站號 {status.station_id}"
    if name.startswith(NAME_PREFIX):
        name = name[len(NAME_PREFIX) :] or name
    return name


def strip_district_suffix(query: str) -> str:
    """去掉結尾的「（行政區）」「(行政區)」或「（行政區） 約 N 公尺」；括號內不是 KNOWN_DISTRICTS 時原樣回傳。

    例：「捷運市政府站(3號出口)（信義區）」→「捷運市政府站(3號出口)」；
    「捷運市政府站（信義區） 約 180 公尺」→「捷運市政府站」；
    「臺北市立大學(天母校區)」不變（天母校區不是行政區）；「（信義區）」本身不變（去掉後會是空字串）。
    只去掉一次，也不處理大小寫或台／臺（行政區名稱一律用資料原本的寫法）。
    """
    match = DISTRICT_SUFFIX_PATTERN.fullmatch(query)
    if match is None or match.group(2).strip() not in KNOWN_DISTRICTS:
        return query
    return match.group(1).strip() or query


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
        return self.query_text(text).text

    def query_text(self, text: str) -> TextQueryResult:
        query = (text or "").strip()
        if not query or query.casefold() in HELP_WORDS:
            return TextQueryResult(TextQueryKind.HELP, HELP_TEXT)
        if query.casefold() in PRIVACY_WORDS:
            return TextQueryResult(TextQueryKind.PRIVACY, PRIVACY_TEXT)
        # 先去行政區尾綴再檢查長度：複製來的「站名（行政區）」可能剛好超過 50 字
        query = strip_district_suffix(query)
        if len(query) > MAX_QUERY_LENGTH:
            return TextQueryResult(TextQueryKind.INVALID, TOO_LONG_TEXT)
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

    def _lookup_station_id(self, station_id: str, now: datetime) -> TextQueryResult:
        status = self._repository.get_station(station_id)
        if status is None:
            # 站號查無時再當作站名關鍵字找一次（站名可能含數字，例如「101」）
            return self._search(station_id, now, not_found=f"查無站號 {station_id}。")
        return TextQueryResult(TextQueryKind.FOUND, format_station(status, now))

    def _search(
        self, keyword: str, now: datetime, *, not_found: str | None = None
    ) -> TextQueryResult:
        try:
            found = self._repository.search_by_name(keyword, limit=MAX_REPLY_STATIONS)
            variant = keyword.translate(TAI_SWAP)
            if not found and variant != keyword:
                # 只在查詢成功但 0 筆時多查一次；例外直接往外丟，不重試
                found = self._repository.search_by_name(
                    variant, limit=MAX_REPLY_STATIONS
                )
        except InvalidQueryError:
            return TextQueryResult(TextQueryKind.INVALID, HELP_TEXT)
        if not found:
            # 過長的純數字仍照原本方式搜尋站名，查無時不進 AI 查詢。
            kind = (
                TextQueryKind.ID_NOT_FOUND
                if not_found or (keyword.isascii() and keyword.isdecimal())
                else TextQueryKind.NAME_NOT_FOUND
            )
            text = not_found or f"找不到符合「{keyword}」的站點。"
            return TextQueryResult(kind, text + "\n輸入「說明」查看用法。")
        header = f"符合「{keyword}」的站點："
        if len(found) == MAX_REPLY_STATIONS:
            header = f"符合「{keyword}」的站點（只顯示前 {MAX_REPLY_STATIONS} 個，可輸入更完整的站名）："
        return TextQueryResult(
            TextQueryKind.FOUND, format_station_list(header, found, now)
        )
