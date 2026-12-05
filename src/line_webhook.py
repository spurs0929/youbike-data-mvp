"""LINE Messaging API webhook：簽章驗證、事件解析（LINE-0）、固定指令與定位查詢（LINE-1）、
Webhook 事件冪等與狀態（LINE-2b）、背景處理（C2b-2a，回 200 不等背景完成）。

分工：
- LINE 協定交給官方 SDK（line-bot-sdk v3）：X-Line-Signature 驗證與事件解析用
  linebot.v3.webhook.WebhookParser，回覆用 linebot.v3.messaging.MessagingApi。
- 本模組負責路由、安全邊界與錯誤處理；訊息內容轉成查詢與回覆文字在 line_commands.py。
- 事件冪等與狀態存 PostgreSQL（line_store.py、migration 002）。
- 每位使用者限流（rate_limiter.py，LINE-2c）：只計訊息事件；冪等之後、查詢之前檢查，LINE 重送不會重複計數。
- 合法站名查無時可分流到 LLM，由 line_llm.py 控制准入、額度及對話記憶。

兩個階段（C2b-2a）：LINE 要求 2 秒內回 200，reply token 要在收到後 1 分鐘內使用。
- 回 200 前（同步，整批在一個 run_in_threadpool 工作中）：簽章驗證、事件解析、第 1～3 步的冪等寫入，
  然後交給分派器（line_dispatch.BoundedDispatcher，有界執行緒池）。
- 背景（分派器的執行緒）：第 3a～5 步。HTTP 回應不等背景任務完成，但背景任務不一定在回 200 之後
  才開始：同一個請求內，先交給分派器的事件可能在後面事件還在做冪等寫入時就開始查詢、甚至呼叫
  Reply API，兩者會同時借用連線池。
- 正式不變量：只有 record 與 mark_processing 都成功完成的事件，才會交給分派器、才可能呼叫 Reply API。
  冪等寫入失敗（fail closed）：不交給分派器、不呼叫 Reply API、不查詢。
- 分派器拒絕接受任務（滿載、已關閉或 executor 提交失敗）：不排隊、不回覆，嘗試把事件寫成 failed（不重試）。
  - 寫 failed 沒有丟例外：outcome=dispatch_full。不保證資料庫狀態已是 failed：更新 0 列時
    （事件已不是 processing，例如被 expire_open() 或程式外修改；正常情況下極少發生，但無法嚴格排除）
    另記 event_state_conflict WARNING，不設定請求內的故障標記。
  - 寫 failed 丟例外：outcome=dispatch_full_unrecorded（WARNING）。例外不代表交易沒有提交，
    事件可能是 processing 或 failed；仍是 processing 的由清理工作 expire_open() 改為 failed。
- 請求內的資料庫故障標記（_BatchState.store_failure）：同一個請求內第一次寫入失敗
  （record、mark_processing、分派器拒絕後寫 failed，都是丟例外）之後，其餘事件不再存取資料庫、不交給分派器、不回覆，
  outcome 與第一次失敗相同。標記只存在於這一個請求，不影響其他請求；已交給分派器的事件照常處理。
- 期限（起點 received_at 是 handler 第一行的 monotonic()，在讀 body 之前，整批共用，回 200 前的
  冪等寫入與排隊時間都算在內）：背景任務開始時已超過 BACKGROUND_START_DEADLINE_S → 不限流、不查詢、
  不回覆、failed、deadline_expired；呼叫 Reply API 前已超過 REPLY_DEADLINE_S → 不回覆、reply_expired
  （事件狀態維持原本的結果）。
- 服務關閉時排隊中的事件被取消：outcome=dispatch_cancelled（取消通知只寫日誌，不存取資料庫），
  事件留在 processing，由清理工作改為 failed。
- 回 200 前的等待時間（已知限制）：每次資料庫操作有上限（借連線最多 POOL_TIMEOUT_S、借出時的連線檢查、
  SQL 受 statement_timeout 限制），但慢而成功的操作會累加，一批的事件數也沒有上限（只有 body 大小限制），
  所以整批請求沒有嚴格的時間上限，可能超過 LINE 的 2 秒。run_in_threadpool 解決的是事件迴圈不被阻塞，
  不是請求延遲上限。「後面不再存取資料庫」只在出現例外之後生效。

每個事件的處理順序（LINE-2b）：
1. 沒有 webhookEventId（或超過 64 字）→ 無法做冪等，略過、寫 WARNING，不查詢也不回覆。
2. 冪等：record() 插入事件（received）。主鍵已存在 → 重送，直接略過（不查詢、不回覆）。
   寫入失敗：outcome 依例外分成 store_unavailable（資料庫無法使用）與 store_error（其他錯誤，例如
   002 未套用、權限不足）；兩者都 fail closed（不交給分派器、不查詢、不回覆），只記例外類型。
3. received → processing（條件式更新；0 列只寫日誌，不處理）。
3a. 限流（只對訊息事件）：允許 → 繼續；剛好超過 → 回「太頻繁」、done；已超過 → 不回覆、done；
    沒有 userId 的訊息事件 → 不回覆、done；限流後端無法使用 → 回「系統暫時無法處理」、failed（fail-closed，不查詢）。
    後端無法使用的日誌每 60 秒最多一筆（附期間略過的次數），避免故障時日誌暴增。
4. 查詢並回覆（與 LINE-1 相同）。
5. processing → done：不需回覆、已回覆、回覆失敗都算 done（reply token 不能重用，重試沒有意義）。
   只有查詢途中發生非預期例外才是 failed。結束狀態寫入失敗只寫日誌，事件留在 processing，
   由清理工作在 5 分鐘後改為 failed。

事件處理（LINE-1）：
- 文字訊息 → LineCommandHandler.reply_for_text（說明、站號、站名搜尋）
- 位置訊息 → LineCommandHandler.reply_for_location（附近站點）
- 其他訊息（貼圖、圖片、語音、檔案等）→ 固定提示，不查詢
- 加好友（follow，含解除封鎖）→ 歡迎訊息＋隱私說明（WELCOME_TEXT，T1），不查詢、不限流、不進 AI 查詢
- 其他事件（封鎖等）→ 略過
- 資料庫無法使用 → 回覆「查詢服務暫時無法使用」；其他非預期錯誤 → 回覆「查詢時發生錯誤」，
  兩者都只記例外類型。查詢與回覆在分派器的執行緒中完成，不卡住事件迴圈，也不延後回 200。

端點：POST /line/webhook

狀態碼：
- 200：簽章正確、事件已解析（包含 LINE 後台按 Verify 時送來的空事件）。回 200 時背景處理可能尚未完成；
  略過的事件、冪等寫入失敗、分派器拒絕、回覆失敗也都回 200，不要求 LINE 重送：
  每個事件的結果看 outcome 行與資料庫狀態（未寫入、received、processing、failed 等），不是 HTTP 狀態碼。
  回 5xx 只會讓 LINE 重送整批（reply token 多半已失效），不能補救已經發生的失敗。
- 400：缺少或錯誤的 X-Line-Signature、body 不是 UTF-8 或不是合法的 webhook JSON。
  不處理任何事件。
- 413：body 超過 MAX_BODY_BYTES。Content-Length 超過時不讀 body；沒有 Content-Length（chunked）時
  以 request.stream() 邊讀邊累計，一超過就停止讀取，不會先把整個 body 讀進記憶體。
- 503：LINE 金鑰、YOUBIKE_USER_HMAC_KEY 或限流後端（YOUBIKE_REDIS_URL）未設定（fail closed）。不讀 body、不驗證簽章、不處理事件；
  不會用空字串當 secret 去驗證簽章，也不會改用其他金鑰計算 user_hash。

金鑰（環境變數，兩個都要有）：
- LINE_CHANNEL_SECRET：驗證簽章用。
- LINE_CHANNEL_ACCESS_TOKEN：呼叫 Reply API 用。
未設定或空白時 read_line_config() 回傳 None，webhook 一律 503；其餘 API 照常運作。
- YOUBIKE_USER_HMAC_KEY（LINE-2b）：資料庫用的 userId HMAC 金鑰，十六進位、至少 32 bytes（64 個字元）。
  未設定、空白或格式錯誤時 read_user_hash_key() 回傳 None，webhook 一律 503。
  與日誌用的金鑰（由 channel secret 衍生）分開：日誌的 16 碼不是資料庫 64 碼的前綴。

日誌：不記錄 secret、access token、reply token、簽章值、訊息內容、位置座標與 LINE userId。
除錯需要辨識使用者時，只記 user_log_id()：以 channel secret 衍生的金鑰對 userId 做 HMAC-SHA256，
取十六進位前 16 碼（64 bit）。同一個 userId 每次得到相同代碼，但無法由代碼反推 userId。

每事件結果（B1a）：每個解析出來的事件，不論走哪條路徑（含非預期例外、回覆失敗、分派器拒絕、取消），
都寫剛好一行（交給分派器的由背景任務或取消通知寫，其餘在回 200 前寫）

    LINE event outcome=<結果> reply=<sent|failed|none> type=<事件類型> event=<webhookEventId> user=<16 碼>

- outcome 是事件的處理結果（值見 OUTCOMES）；reply 是 Reply API 的結果，
  sent 只在 reply_func 正常返回（LINE 回 2xx）後才設定，呼叫途中丟例外就是 failed。
- 等級：reply=failed、outcome=internal_error 或 dispatch_full_unrecorded 為 WARNING，其餘 INFO。
- 簽章錯誤、格式錯誤、503、413 是請求層級，不寫 outcome 行（沿用原本的 WARNING）。
- 其他 WARNING 是診斷日誌（例外類型、狀態衝突），與 outcome 行並存。
- 資料庫寫入失敗（record、mark_processing、finish 三類；分派器拒絕後寫 failed 歸在 finish）的警告每類每 60 秒最多一筆，附期間略過的次數
  （ThrottledLog，程序內計數：多個 worker 時各自計算；只影響日誌，不改變處理與回覆）。

注意：
- 讀原始 body 需要 async 端點；冪等寫入（同步資料庫操作）以 run_in_threadpool 執行；
  SDK 的 MessagingApi 是同步 HTTP 呼叫，在分派器的執行緒執行，等待 LINE 回應時不會卡住事件迴圈。
- Reply API 明確設定 timeout（REPLY_TIMEOUT_S，連線／讀取）：SDK 預設不設 timeout，
  LINE 沒有回應時會一直佔住分派器的執行緒。
- LINE 以 UTF-16 code unit 計算文字長度（emoji 等 BMP 以外的字元算 2）；
  截斷一律用 truncate_utf16()，不用 Python 的字元數。
- InvalidSignatureError 必須從 linebot.v3.exceptions 匯入；舊版 linebot.exceptions
  的同名類別是不同的類別，接不到 v3 WebhookParser 丟出的例外。
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (
    ApiClient,
    Configuration,
    MessagingApi,
    ReplyMessageRequest,
    TextMessage,
)
from linebot.v3.webhook import WebhookParser
from linebot.v3.webhooks import (
    FollowEvent,
    LocationMessageContent,
    MessageEvent,
    TextMessageContent,
)
from starlette.concurrency import run_in_threadpool

from line_commands import (
    ERROR_TEXT,
    UNAVAILABLE_TEXT,
    UNSUPPORTED_TEXT,
    WELCOME_TEXT,
    Clock,
    LineCommandHandler,
    TextQueryKind,
)
from line_dispatch import Dispatcher
from line_llm import LLM_OUTCOMES, START_DEADLINE_S, LineLlm
from line_store import (
    MAX_EVENT_ID_LENGTH,
    MAX_EVENT_TYPE_LENGTH,
    STATUS_DONE,
    STATUS_FAILED,
    LineEventStore,
)
from llm_guard import MAX_INPUT_CHARS
from rate_limiter import RateLimitDecision, RateLimiter, RateLimiterUnavailableError
from repository import RepositoryUnavailableError, StationRepository

logger = logging.getLogger(__name__)

WEBHOOK_PATH = "/line/webhook"
SECRET_ENV = "LINE_CHANNEL_SECRET"
ACCESS_TOKEN_ENV = "LINE_CHANNEL_ACCESS_TOKEN"
SIGNATURE_HEADER = "X-Line-Signature"

# LINE 的 webhook body 通常只有幾 KB；設上限避免讀入過大的請求。
MAX_BODY_BYTES = 1024 * 1024
# LINE 文字訊息上限 5,000 字，以 UTF-16 code unit 計算（見 truncate_utf16）。
MAX_TEXT_LENGTH = 5000
# Reply API 的 (連線, 讀取) timeout 秒數；SDK 轉成 urllib3.Timeout(connect=…, read=…)。
REPLY_TIMEOUT_S = (3.0, 5.0)
# 日誌用的使用者代碼：HMAC 金鑰由 channel secret 衍生（加上用途標籤，與簽章驗證用途分開）
USER_LOG_KEY_LABEL = b"youbike-line-user-log-v1"
USER_LOG_ID_LENGTH = 16
# 資料庫用的 userId HMAC（冪等、額度、限流的 key）：獨立金鑰，輸出完整 64 碼
USER_HASH_KEY_ENV = "YOUBIKE_USER_HMAC_KEY"
MIN_USER_HASH_KEY_BYTES = 32
# reply token 必須在收到 webhook 後 1 分鐘內使用；起點是 handler 第一行的 monotonic()（12/3 核准的數值）
BACKGROUND_START_DEADLINE_S = 50.0  # 背景任務開始時超過 → 不處理（deadline_expired）
REPLY_DEADLINE_S = 50.0  # 呼叫 Reply API 前超過 → 不回覆（reply_expired）

ReplyFunc = Callable[[str, str], None]  # (reply_token, text) -> None


@dataclass(frozen=True)
class LineConfig:
    channel_secret: str
    channel_access_token: str

    def __post_init__(self) -> None:
        if not self.channel_secret or not self.channel_access_token:
            raise ValueError("LINE channel secret 與 access token 都不可為空")

    def __repr__(self) -> str:  # 避免金鑰出現在日誌或錯誤訊息
        return "LineConfig(channel_secret=***, channel_access_token=***)"


def read_line_config(environ: Mapping[str, str] | None = None) -> LineConfig | None:
    """讀 LINE 金鑰；任一個未設定或空白時回傳 None（webhook 將 fail closed）。"""
    env = os.environ if environ is None else environ
    secret = env.get(SECRET_ENV, "").strip()
    token = env.get(ACCESS_TOKEN_ENV, "").strip()
    if not secret or not token:
        return None
    return LineConfig(channel_secret=secret, channel_access_token=token)


def make_sdk_reply(channel_access_token: str) -> ReplyFunc:
    """以 SDK 的 MessagingApi 回覆一則文字訊息（同步，會發出 HTTP 請求）。"""
    configuration = Configuration(access_token=channel_access_token)

    def reply(reply_token: str, text: str) -> None:
        with ApiClient(configuration) as api_client:
            MessagingApi(api_client).reply_message(
                ReplyMessageRequest(
                    reply_token=reply_token, messages=[TextMessage(text=text)]
                ),
                _request_timeout=REPLY_TIMEOUT_S,
            )

    return reply


def derive_user_log_key(channel_secret: str) -> bytes:
    return hmac.new(
        channel_secret.encode("utf-8"), USER_LOG_KEY_LABEL, hashlib.sha256
    ).digest()


def user_log_id(user_id: str | None, key: bytes) -> str:
    """日誌用的使用者代碼：HMAC-SHA256(key, userId) 的前 16 碼；沒有 userId 時回傳 "-"。"""
    if not user_id:
        return "-"
    digest = hmac.new(key, user_id.encode("utf-8"), hashlib.sha256).hexdigest()
    return digest[:USER_LOG_ID_LENGTH]


def read_user_hash_key(environ: Mapping[str, str] | None = None) -> bytes | None:
    """讀資料庫用的 userId HMAC 金鑰；未設定、空白、不是十六進位或少於 32 bytes 時回傳 None。

    金鑰內容不會出現在日誌或例外訊息。
    """
    env = os.environ if environ is None else environ
    text = env.get(USER_HASH_KEY_ENV, "").strip()
    if not text:
        return None
    try:
        key = bytes.fromhex(text)
    except ValueError:
        return None
    if len(key) < MIN_USER_HASH_KEY_BYTES:
        return None
    return key


def user_hash(user_id: str | None, key: bytes) -> str | None:
    """資料庫用的使用者代碼：HMAC-SHA256(key, userId) 的完整 64 碼小寫十六進位；沒有 userId 時回傳 None。"""
    if not user_id:
        return None
    return hmac.new(key, user_id.encode("utf-8"), hashlib.sha256).hexdigest()


def event_type_of(event) -> str:
    """事件類型（存進資料庫用）：超過欄位上限時截斷，空白時記為 unknown。"""
    value = str(getattr(event, "type", "") or "").strip()
    return value[:MAX_EVENT_TYPE_LENGTH] or "unknown"


def is_redelivery(event) -> bool:
    context = getattr(event, "delivery_context", None)
    return bool(getattr(context, "is_redelivery", False))


def utf16_length(text: str) -> int:
    """LINE 計算的文字長度：UTF-16 code unit 數（BMP 以外的字元，例如多數 emoji，算 2）。"""
    return sum(2 if ord(char) > 0xFFFF else 1 for char in text)


def truncate_utf16(text: str, limit: int = MAX_TEXT_LENGTH) -> str:
    """依 LINE 的計算方式截斷到 limit 個 UTF-16 code unit 以內。

    以 Python 字元（code point）為單位捨棄，不會把一個 emoji 的兩個 code unit 切開；
    剩一個 code unit 的空間時遇到 emoji，整個捨棄。
    """
    units = 0
    for index, char in enumerate(text):
        units += 2 if ord(char) > 0xFFFF else 1
        if units > limit:
            return text[:index]
    return text


async def read_body_limited(request: Request, limit: int) -> bytes | None:
    """邊讀邊累計 body 大小；超過 limit 時立刻停止讀取並回傳 None。

    先檢查「已讀＋這一塊」是否超過 limit，再併入 body：超過時這一塊不會被複製進 body，
    記憶體最多只有 limit 加上目前這一塊。
    """
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            return None
        body += chunk
    return bytes(body)


def truncate_reply(text: str) -> str:
    """回覆文字超過 LINE 上限（UTF-16 code unit）時截斷。"""
    return truncate_utf16(text, MAX_TEXT_LENGTH)


def compose_reply(event, handler: LineCommandHandler) -> tuple[str | None, str]:
    """依事件類型產生（回覆文字, outcome）；不需要回覆時文字為 None。會查詢資料庫（同步）。"""
    text, outcome, _ = _compose_reply(event, handler)
    return text, outcome


def _compose_reply(
    event, handler: LineCommandHandler
) -> tuple[str | None, str, TextQueryKind | None]:
    if isinstance(event, FollowEvent) and event.reply_token:
        # 固定文字：不查詢資料庫、kind 為 None，所以不會進 AI 查詢
        return WELCOME_TEXT, OUTCOME_WELCOMED, None
    if not isinstance(event, MessageEvent) or not event.reply_token:
        return None, OUTCOME_IGNORED, None
    message = event.message
    try:
        if isinstance(message, TextMessageContent):
            query = handler.query_text(message.text)
            return query.text, OUTCOME_ANSWERED, query.kind
        if isinstance(message, LocationMessageContent):
            text = handler.reply_for_location(message.latitude, message.longitude)
            return text, OUTCOME_ANSWERED, None
    except RepositoryUnavailableError:
        logger.warning("LINE webhook：資料庫暫時無法使用")
        return UNAVAILABLE_TEXT, OUTCOME_QUERY_UNAVAILABLE, None
    except Exception as exc:  # noqa: BLE001 — 查詢錯誤只回固定訊息，細節不給使用者
        logger.error("LINE webhook：查詢失敗（%s）", type(exc).__name__)
        return ERROR_TEXT, OUTCOME_QUERY_ERROR, None
    return UNSUPPORTED_TEXT, OUTCOME_UNSUPPORTED, None


def _error(status_code: int, detail: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"detail": detail})


RATE_LIMITED_TEXT = "訊息太頻繁了，請稍等一分鐘再試。"
BUSY_TEXT = "系統暫時無法處理，請稍後再試。"
UNAVAILABLE_LOG_INTERVAL_SECONDS = 60.0
STORE_WARNING_INTERVAL_SECONDS = 60.0

# 每事件 outcome 的全部值（B1a）。新增路徑時一併加在這裡，測試會檢查日誌只出現這些值。
OUTCOME_NO_EVENT_ID = "no_event_id"  # 沒有可用的 webhookEventId，略過
OUTCOME_STORE_UNAVAILABLE = "store_unavailable"  # 冪等寫入時資料庫無法使用
OUTCOME_STORE_ERROR = "store_error"  # 冪等寫入其他錯誤（migration 未套用等）
OUTCOME_DUPLICATE = "duplicate"  # 重送（主鍵已存在）
OUTCOME_STATE_CONFLICT = "state_conflict"  # received → processing 更新 0 列
OUTCOME_NO_USER_ID = "no_user_id"  # 訊息事件沒有 userId，無法限流
OUTCOME_RATE_LIMITED = "rate_limited"  # 剛好超過上限，回「太頻繁」
OUTCOME_RATE_LIMITED_SILENT = "rate_limited_silent"  # 已超過，不回覆
OUTCOME_LIMITER_UNAVAILABLE = "limiter_unavailable"  # 限流後端無法使用（fail-closed）
OUTCOME_IGNORED = "ignored"  # 不需回覆的事件（unfollow 等，或沒有 reply token）
OUTCOME_WELCOMED = "welcomed"  # 加好友，回歡迎訊息＋隱私說明
OUTCOME_ANSWERED = "answered"  # 查詢完成（說明、站名、站號、位置，含查無結果）
OUTCOME_UNSUPPORTED = "unsupported"  # 貼圖、圖片等，回固定提示
OUTCOME_QUERY_UNAVAILABLE = "query_unavailable"  # 查詢時資料庫無法使用
OUTCOME_QUERY_ERROR = "query_error"  # 查詢時其他錯誤
OUTCOME_INTERNAL_ERROR = "internal_error"  # 非預期例外（不是回覆失敗）
OUTCOME_DISPATCH_FULL = "dispatch_full"  # 分派器拒絕，寫 failed 無例外，不回覆
OUTCOME_DISPATCH_FULL_UNRECORDED = (
    "dispatch_full_unrecorded"  # 分派器拒絕且寫 failed 丟例外，事件可能留在 processing
)
OUTCOME_DISPATCH_CANCELLED = (
    "dispatch_cancelled"  # 排隊中被取消（服務關閉），留在 processing
)
OUTCOME_DEADLINE_EXPIRED = "deadline_expired"  # 背景開始時已超過期限，failed，不處理
OUTCOME_REPLY_EXPIRED = "reply_expired"  # 回覆前已超過期限，不呼叫 Reply API
OUTCOMES = frozenset(
    {
        *LLM_OUTCOMES,
        OUTCOME_DISPATCH_FULL,
        OUTCOME_DISPATCH_FULL_UNRECORDED,
        OUTCOME_DISPATCH_CANCELLED,
        OUTCOME_DEADLINE_EXPIRED,
        OUTCOME_REPLY_EXPIRED,
        OUTCOME_NO_EVENT_ID,
        OUTCOME_STORE_UNAVAILABLE,
        OUTCOME_STORE_ERROR,
        OUTCOME_DUPLICATE,
        OUTCOME_STATE_CONFLICT,
        OUTCOME_NO_USER_ID,
        OUTCOME_RATE_LIMITED,
        OUTCOME_RATE_LIMITED_SILENT,
        OUTCOME_LIMITER_UNAVAILABLE,
        OUTCOME_IGNORED,
        OUTCOME_WELCOMED,
        OUTCOME_ANSWERED,
        OUTCOME_UNSUPPORTED,
        OUTCOME_QUERY_UNAVAILABLE,
        OUTCOME_QUERY_ERROR,
        OUTCOME_INTERNAL_ERROR,
    }
)
REPLY_SENT = "sent"
REPLY_FAILED = "failed"
REPLY_NONE = "none"


class ThrottledLog:
    """同一類警告每 interval 秒最多寫一筆，並附上期間略過的次數。執行緒安全。"""

    def __init__(
        self, interval: float, monotonic: Callable[[], float] = time.monotonic
    ):
        self._interval = interval
        self._monotonic = monotonic
        self._last: float | None = None
        self._suppressed = 0
        self._lock = threading.Lock()

    def check(self) -> tuple[bool, int]:
        """回傳（這次要不要寫日誌, 上一筆之後略過了幾次）。"""
        with self._lock:
            now = self._monotonic()
            if self._last is None or now - self._last >= self._interval:
                suppressed, self._suppressed = self._suppressed, 0
                self._last = now
                return True, suppressed
            self._suppressed += 1
            return False, 0


def store_failure_outcome(exc: BaseException) -> str:
    if isinstance(exc, RepositoryUnavailableError):
        return OUTCOME_STORE_UNAVAILABLE
    return OUTCOME_STORE_ERROR


class _BatchState:
    """一個 webhook 請求內的狀態；每個請求新建一個，不跨請求共用。"""

    __slots__ = ("store_failure",)

    def __init__(self) -> None:
        # 這個請求內第一次資料庫寫入失敗的例外；設定後其餘事件不再存取資料庫（見模組說明）
        self.store_failure: BaseException | None = None


class _EventLog:
    """一個事件的處理結果；依此寫一行 outcome（見 _accept_batch、_run_event）。"""

    __slots__ = ("outcome", "quota", "reply", "skip")

    def __init__(self) -> None:
        self.outcome = OUTCOME_INTERNAL_ERROR  # 沒有走到任何已知路徑就是非預期例外
        self.reply = REPLY_NONE
        self.quota = "none"
        self.skip = "-"


def create_line_router(
    config: LineConfig | None,
    *,
    repository: StationRepository,
    event_store: LineEventStore,
    user_hash_key: bytes | None,
    rate_limiter: RateLimiter | None,
    dispatcher: Dispatcher,
    llm: LineLlm | None = None,
    reply_func: ReplyFunc | None = None,
    clock: Clock | None = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> APIRouter:
    """建立 webhook 路由。

    - config、user_hash_key 或 rate_limiter 為 None：路由仍存在，但一律回 503，不做任何處理（fail closed）。
    - rate_limiter：每位使用者限流（正式環境為 RedisRateLimiter）。
    - repository：站點查詢（與查詢 API 共用同一個實作）。
    - event_store：事件冪等與狀態（正式環境為 PooledLineEventStore，與查詢共用連線池）。
    - dispatcher：背景處理（回 200 不等它完成；正式環境為 app 共用的 BoundedDispatcher；測試可用 InlineDispatcher）。
    - reply_func、clock、monotonic：只供測試注入；正式環境用 make_sdk_reply() 與目前時間。
      monotonic 同時用於期限（received_at）與日誌節流。
      限流的時間窗以 clock()（帶時區）換算的 Unix 秒數計算。
    """
    router = APIRouter()
    handler = LineCommandHandler(repository, clock=clock)
    quota_clock = clock or (lambda: datetime.now(timezone.utc))
    parser = WebhookParser(config.channel_secret) if config is not None else None
    user_log_key = (
        derive_user_log_key(config.channel_secret) if config is not None else b""
    )
    if config is not None and reply_func is None:
        reply_func = make_sdk_reply(config.channel_access_token)
    configured = (
        config is not None and user_hash_key is not None and rate_limiter is not None
    )
    unavailable_log = ThrottledLog(UNAVAILABLE_LOG_INTERVAL_SECONDS, monotonic)
    # 資料庫寫入失敗的警告：record（INSERT）、mark_processing（received → processing）、
    # finish（→ done／failed）三類各自計算（固定分類，不以例外訊息或使用者區分）
    record_failure_log = ThrottledLog(STORE_WARNING_INTERVAL_SECONDS, monotonic)
    mark_processing_failure_log = ThrottledLog(
        STORE_WARNING_INTERVAL_SECONDS, monotonic
    )
    finish_failure_log = ThrottledLog(STORE_WARNING_INTERVAL_SECONDS, monotonic)

    def _now() -> float:
        return clock().timestamp() if clock is not None else time.time()

    def _rate_limit(event, hashed: str | None) -> tuple[bool, str, str | None, str]:
        """回傳（是否繼續查詢, 不繼續時的事件狀態, 不繼續時要回覆的文字, 不繼續時的 outcome）。

        只限制訊息事件。
        """
        if not isinstance(event, MessageEvent):
            return True, STATUS_DONE, None, ""
        if hashed is None:
            logger.warning("LINE webhook：訊息事件沒有 userId，無法限流，略過")
            return False, STATUS_DONE, None, OUTCOME_NO_USER_ID
        try:
            decision = rate_limiter.hit(hashed, _now())
        except RateLimiterUnavailableError as exc:
            should_log, suppressed = unavailable_log.check()
            if should_log:
                logger.warning(
                    "LINE webhook：限流後端無法使用（rate_limiter_unavailable，%s），"
                    "回固定訊息；上一筆之後略過 %d 次",
                    exc,
                    suppressed,
                )
            return False, STATUS_FAILED, BUSY_TEXT, OUTCOME_LIMITER_UNAVAILABLE
        if decision is RateLimitDecision.ALLOWED:
            return True, STATUS_DONE, None, ""
        if decision is RateLimitDecision.EXCEEDED_FIRST:
            return False, STATUS_DONE, RATE_LIMITED_TEXT, OUTCOME_RATE_LIMITED
        return False, STATUS_DONE, None, OUTCOME_RATE_LIMITED_SILENT

    def _write_status(event_id: str, status: str) -> BaseException | None:
        """寫入結束狀態；失敗只寫日誌（不重試）並回傳例外，0 列只寫日誌。"""
        try:
            if not event_store.finish(event_id, status):
                logger.warning(
                    "LINE webhook：事件狀態未更新（event_state_conflict，event=%s，目標 %s）",
                    event_id,
                    status,
                )
        except Exception as exc:  # noqa: BLE001 — 狀態寫不進去不影響使用者，事件會逾時改為 failed
            should_log, suppressed = finish_failure_log.check()
            if should_log:
                logger.warning(
                    "LINE webhook：事件狀態寫入失敗（%s，event=%s）；上一筆之後略過 %d 次",
                    type(exc).__name__,
                    event_id,
                    suppressed,
                )
            return exc
        return None

    def _send(
        result: _EventLog, reply_token: str, text: str, received_at: float
    ) -> None:
        """呼叫 Reply API；超過期限則不呼叫（reply_expired）。

        正常返回才記為 sent，丟例外時記為 failed 並往外丟（由呼叫端記錄原因）。
        """
        if monotonic() - received_at > REPLY_DEADLINE_S:
            result.outcome = OUTCOME_REPLY_EXPIRED
            return
        result.reply = REPLY_FAILED
        reply_func(reply_token, text)
        result.reply = REPLY_SENT

    def _log_outcome(result: _EventLog, event, event_id: str | None) -> None:
        source = getattr(event, "source", None)
        level = (
            logging.WARNING
            if result.reply == REPLY_FAILED
            or result.outcome
            in (OUTCOME_INTERNAL_ERROR, OUTCOME_DISPATCH_FULL_UNRECORDED)
            else logging.INFO
        )
        logger.log(
            level,
            "LINE event outcome=%s reply=%s type=%s event=%s user=%s quota=%s llm_skip=%s",
            result.outcome,
            result.reply,
            event_type_of(event),
            # 超過長度上限的 id 不寫進日誌（可能是異常內容）；webhookEventId 是 LINE 產生的 ULID，不含個資
            event_id if event_id and len(event_id) <= MAX_EVENT_ID_LENGTH else "-",
            user_log_id(getattr(source, "user_id", None), user_log_key),
            result.quota,
            result.skip,
        )

    # ------------------------------------------------------------ 回 200 前（同步）

    def _accept_batch(events, received_at: float) -> int:
        """整批事件的冪等寫入與分派（在執行緒池執行）；回傳交給分派器的事件數。

        每個事件都寫剛好一行 outcome：交給分派器的由背景任務或取消通知寫，其餘在這裡寫。
        """
        state = _BatchState()
        handed = 0
        for event in events:
            result = _EventLog()
            event_id = getattr(event, "webhook_event_id", None)
            submitted = False
            try:
                submitted = _accept_event(event, event_id, result, state, received_at)
            except Exception as exc:  # noqa: BLE001 — 單一事件的非預期例外不影響其他事件
                logger.warning("LINE webhook：事件接收中斷（%s）", type(exc).__name__)
            finally:
                if not submitted:
                    _log_outcome(result, event, event_id)
            if submitted:
                handed += 1
        return handed

    def _accept_event(
        event, event_id, result: _EventLog, state: _BatchState, received_at: float
    ) -> bool:
        """一個事件的第 1～3 步與分派；交給分派器時回傳 True（outcome 由背景寫）。"""
        if not event_id or len(event_id) > MAX_EVENT_ID_LENGTH:
            logger.warning("LINE webhook：事件沒有可用的 webhookEventId，略過")
            result.outcome = OUTCOME_NO_EVENT_ID
            return False
        if state.store_failure is not None:
            # 同一個請求內已經寫入失敗：不再存取資料庫、不分派、不回覆（fail closed）
            result.outcome = store_failure_outcome(state.store_failure)
            return False

        source = getattr(event, "source", None)
        hashed = user_hash(getattr(source, "user_id", None), user_hash_key)
        # 記錄失敗發生在哪一步，只用於診斷日誌；兩步的處理（outcome、fail closed）相同
        step = "record"
        try:
            is_new = event_store.record(
                event_id,
                hashed,
                event_type_of(event),
                is_redelivery(event),
            )
            step = "mark_processing"
            started = is_new and event_store.mark_processing(event_id)
        except Exception as exc:  # noqa: BLE001 — 冪等或狀態寫不進去就 fail closed
            # record 失敗：事件可能沒有寫入。mark_processing 失敗：事件已寫入，但更新是否生效不確定
            # （例如連線在 COMMIT 前後中斷）。留在 received／processing 的事件由清理工作改為 failed。
            state.store_failure = exc
            result.outcome = store_failure_outcome(exc)
            if step == "record":
                throttle, message = record_failure_log, "事件紀錄寫入失敗"
            else:
                throttle, message = mark_processing_failure_log, "事件狀態更新失敗"
            should_log, suppressed = throttle.check()
            if should_log:
                logger.warning(
                    "LINE webhook：%s（%s，%s），不處理此事件；上一筆之後略過 %d 次",
                    message,
                    step,
                    type(exc).__name__,
                    suppressed,
                )
            return False
        if not is_new:
            result.outcome = OUTCOME_DUPLICATE
            return False
        if not started:
            logger.warning(
                "LINE webhook：事件狀態未更新（event_state_conflict，event=%s，目標 processing）",
                event_id,
            )
            result.outcome = OUTCOME_STATE_CONFLICT
            return False

        def task() -> None:
            _run_event(event, event_id, hashed, received_at)

        def on_cancel() -> None:
            # 只寫日誌、不存取資料庫（done callback 不做 I/O）；事件留在 processing
            cancelled = _EventLog()
            cancelled.outcome = OUTCOME_DISPATCH_CANCELLED
            _log_outcome(cancelled, event, event_id)

        if dispatcher.submit(task, on_cancel):
            return True
        # 分派器拒絕（滿載、已關閉或提交失敗）：不排隊、不回覆，嘗試寫 failed（不重試）。
        # 寫入沒有例外就是 dispatch_full（0 列由 _write_status 記 event_state_conflict，不算故障）。
        exc = _write_status(event_id, STATUS_FAILED)
        if exc is None:
            result.outcome = OUTCOME_DISPATCH_FULL
        else:
            state.store_failure = exc
            result.outcome = OUTCOME_DISPATCH_FULL_UNRECORDED
        return False

    # ------------------------------------------------------------ 背景（分派器的執行緒；不一定在回 200 之後才開始）

    def _run_event(
        event, event_id: str, hashed: str | None, received_at: float
    ) -> None:
        """第 3a～5 步。不論從哪裡結束（含例外），都寫剛好一行 outcome；例外不往外丟。"""
        result = _EventLog()
        try:
            _handle_event(event, event_id, hashed, result, received_at)
        except Exception as exc:  # noqa: BLE001 — 刻意接住所有例外，只寫日誌
            # 回覆失敗（LINE 回 4xx/5xx、網路錯誤）或非預期例外，不影響其他事件。
            # 是哪一種看同一事件的 outcome 行（reply=failed 或 outcome=internal_error）。
            logger.warning(
                "LINE webhook：事件處理中斷（%s，status=%s）",
                type(exc).__name__,
                getattr(exc, "status", "-"),
            )
        finally:
            _log_outcome(result, event, event_id)

    def _handle_event(
        event, event_id: str, hashed: str | None, result: _EventLog, received_at: float
    ) -> None:
        status = STATUS_FAILED
        try:
            if monotonic() - received_at > BACKGROUND_START_DEADLINE_S:
                result.outcome = OUTCOME_DEADLINE_EXPIRED
                return
            proceed, limited_status, limited_text, limited_outcome = _rate_limit(
                event, hashed
            )
            if not proceed:
                status = limited_status
                result.outcome = limited_outcome
                if limited_text is not None and event.reply_token:
                    _send(result, event.reply_token, limited_text, received_at)
                return
            text, outcome, kind = _compose_reply(event, handler)
            # 走到這裡查詢已經結束；之後不論回覆成功、失敗或逾期都算 done
            status = STATUS_DONE
            result.outcome = outcome
            if llm is not None and kind is TextQueryKind.NAME_NOT_FOUND:
                source = event.source
                raw_text = event.message.text
                if getattr(source, "type", None) != "user":
                    result.skip = "source"
                elif not hashed:
                    result.skip = "user"
                elif len(raw_text) > MAX_INPUT_CHARS:
                    result.skip = "length"
                elif monotonic() - received_at > START_DEADLINE_S:
                    result.skip = "deadline"
                else:
                    status = STATUS_FAILED

                    def send(reply: str, llm_outcome: str, quota: str) -> bool:
                        nonlocal status
                        status = STATUS_DONE
                        result.outcome = llm_outcome
                        result.quota = quota
                        _send(
                            result,
                            event.reply_token,
                            truncate_reply(reply),
                            received_at,
                        )
                        return result.reply == REPLY_SENT

                    llm.respond(
                        text=raw_text,
                        original_reply=text,
                        user_hash=hashed,
                        received_at=received_at,
                        clock=quota_clock,
                        event_store=event_store,
                        send=send,
                    )
                    return
            if text is not None:
                _send(result, event.reply_token, truncate_reply(text), received_at)
        finally:
            _write_status(event_id, status)

    @router.post(WEBHOOK_PATH, include_in_schema=False)
    async def line_webhook(request: Request):
        # 期限起點：第一行，在讀 body 之前（見模組說明）
        received_at = monotonic()
        if parser is None or reply_func is None or not configured:
            logger.warning("LINE webhook 收到請求，但金鑰未設定，回 503")
            return _error(503, "LINE webhook 未設定")

        signature = request.headers.get(SIGNATURE_HEADER, "")
        if not signature:
            logger.warning("LINE webhook：缺少 %s", SIGNATURE_HEADER)
            return _error(400, "缺少簽章")

        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
            return _error(413, "內容過大")
        raw = await read_body_limited(request, MAX_BODY_BYTES)
        if raw is None:
            return _error(413, "內容過大")

        try:
            body = raw.decode("utf-8")
            events = parser.parse(body, signature)
        except InvalidSignatureError:
            # 例外訊息含簽章值，不寫進日誌。
            logger.warning("LINE webhook：簽章驗證失敗")
            return _error(400, "簽章驗證失敗")
        except (ValueError, KeyError, TypeError):
            # 簽章正確但內容不是合法的 webhook JSON（UnicodeDecodeError、JSONDecodeError 都是 ValueError）。
            logger.warning("LINE webhook：內容格式錯誤")
            return _error(400, "內容格式錯誤")

        handed = await run_in_threadpool(_accept_batch, events, received_at)
        logger.info("LINE webhook：事件 %d 筆，交給背景處理 %d 筆", len(events), handed)
        return {"status": "ok"}

    return router
