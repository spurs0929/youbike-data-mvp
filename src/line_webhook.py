"""LINE Messaging API webhook：簽章驗證、事件解析（LINE-0）、固定指令與定位查詢（LINE-1）、
Webhook 事件冪等與狀態（LINE-2b）。

分工：
- LINE 協定交給官方 SDK（line-bot-sdk v3）：X-Line-Signature 驗證與事件解析用
  linebot.v3.webhook.WebhookParser，回覆用 linebot.v3.messaging.MessagingApi。
- 本模組負責路由、安全邊界與錯誤處理；訊息內容轉成查詢與回覆文字在 line_commands.py。
- 事件冪等與狀態存 PostgreSQL（line_store.py、migration 002）。
- 每位使用者限流（rate_limiter.py，LINE-2c）：只計訊息事件；冪等之後、查詢之前檢查，LINE 重送不會重複計數。
- 額度、follow 歡迎訊息與 LLM 在後續階段加入。

每個事件的處理順序（LINE-2b）：
1. 沒有 webhookEventId（或超過 64 字）→ 無法做冪等，略過、寫 WARNING，不查詢也不回覆。
2. 冪等：record() 插入事件（received）。主鍵已存在 → 重送，直接略過（不查詢、不回覆）。
   寫入失敗：資料庫無法使用 → 訊息事件回「查詢服務暫時無法使用」；其他錯誤（例如 002 未套用、權限不足）
   → 回「查詢時發生錯誤」。兩者都不查詢，只記例外類型。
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
- 其他事件（加好友、封鎖等）→ 略過
- 資料庫無法使用 → 回覆「查詢服務暫時無法使用」；其他非預期錯誤 → 回覆「查詢時發生錯誤」，
  兩者都只記例外類型，HTTP 仍回 200。查詢與回覆在同一個執行緒池工作中完成，不卡住事件迴圈。

端點：POST /line/webhook

狀態碼：
- 200：簽章正確並處理完畢（包含 LINE 後台按 Verify 時送來的空事件、略過的事件、
  回覆失敗）。回覆失敗只寫日誌：回 500 會讓 LINE 重送，而目前還沒有冪等處理。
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

注意：
- 讀原始 body 需要 async 端點；SDK 的 MessagingApi 是同步 HTTP 呼叫，
  一律以 run_in_threadpool 執行，等待 LINE 回應時不會卡住事件迴圈（/health 等照常回應）。
- Reply API 明確設定 timeout（REPLY_TIMEOUT_S，連線／讀取）：SDK 預設不設 timeout，
  LINE 沒有回應時會一直佔住執行緒池（查詢 API 的同步端點也用同一個執行緒池）。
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
    LocationMessageContent,
    MessageEvent,
    TextMessageContent,
)
from starlette.concurrency import run_in_threadpool

from line_commands import (
    ERROR_TEXT,
    UNAVAILABLE_TEXT,
    UNSUPPORTED_TEXT,
    Clock,
    LineCommandHandler,
)
from line_store import (
    MAX_EVENT_ID_LENGTH,
    MAX_EVENT_TYPE_LENGTH,
    STATUS_DONE,
    STATUS_FAILED,
    LineEventStore,
)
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


def compose_reply(event, handler: LineCommandHandler) -> str | None:
    """依事件類型產生回覆文字；不需要回覆時回傳 None。會查詢資料庫（同步）。"""
    if not isinstance(event, MessageEvent) or not event.reply_token:
        return None
    message = event.message
    try:
        if isinstance(message, TextMessageContent):
            return handler.reply_for_text(message.text)
        if isinstance(message, LocationMessageContent):
            return handler.reply_for_location(message.latitude, message.longitude)
    except RepositoryUnavailableError:
        logger.warning("LINE webhook：資料庫暫時無法使用")
        return UNAVAILABLE_TEXT
    except Exception as exc:  # noqa: BLE001 — 查詢錯誤只回固定訊息，細節不給使用者
        logger.error("LINE webhook：查詢失敗（%s）", type(exc).__name__)
        return ERROR_TEXT
    return UNSUPPORTED_TEXT


def _error(status_code: int, detail: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"detail": detail})


RATE_LIMITED_TEXT = "訊息太頻繁了，請稍等一分鐘再試。"
BUSY_TEXT = "系統暫時無法處理，請稍後再試。"
UNAVAILABLE_LOG_INTERVAL_SECONDS = 60.0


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


def failure_reply(event, exc: BaseException) -> str | None:
    """冪等寫入失敗時的回覆：只回訊息事件（有 reply token），不查詢。"""
    if not isinstance(event, MessageEvent) or not event.reply_token:
        return None
    if isinstance(exc, RepositoryUnavailableError):
        return UNAVAILABLE_TEXT
    return ERROR_TEXT


def create_line_router(
    config: LineConfig | None,
    *,
    repository: StationRepository,
    event_store: LineEventStore,
    user_hash_key: bytes | None,
    rate_limiter: RateLimiter | None,
    reply_func: ReplyFunc | None = None,
    clock: Clock | None = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> APIRouter:
    """建立 webhook 路由。

    - config、user_hash_key 或 rate_limiter 為 None：路由仍存在，但一律回 503，不做任何處理（fail closed）。
    - rate_limiter：每位使用者限流（正式環境為 RedisRateLimiter）。
    - repository：站點查詢（與查詢 API 共用同一個實作）。
    - event_store：事件冪等與狀態（正式環境為 PooledLineEventStore，與查詢共用連線池）。
    - reply_func、clock、monotonic：只供測試注入；正式環境用 make_sdk_reply() 與目前時間。
      限流的時間窗以 clock()（帶時區）換算的 Unix 秒數計算。
    """
    router = APIRouter()
    handler = LineCommandHandler(repository, clock=clock)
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

    def _now() -> float:
        return clock().timestamp() if clock is not None else time.time()

    def _rate_limit(event, hashed: str | None) -> tuple[bool, str, str | None]:
        """回傳（是否繼續查詢, 不繼續時的事件狀態, 不繼續時要回覆的文字）。只限制訊息事件。"""
        if not isinstance(event, MessageEvent):
            return True, STATUS_DONE, None
        if hashed is None:
            logger.warning("LINE webhook：訊息事件沒有 userId，無法限流，略過")
            return False, STATUS_DONE, None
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
            return False, STATUS_FAILED, BUSY_TEXT
        if decision is RateLimitDecision.ALLOWED:
            return True, STATUS_DONE, None
        if decision is RateLimitDecision.EXCEEDED_FIRST:
            logger.info("LINE webhook：使用者超過頻率上限（rate_limited）")
            return False, STATUS_DONE, RATE_LIMITED_TEXT
        return False, STATUS_DONE, None

    def _finish(event_id: str, status: str) -> None:
        """寫入結束狀態；失敗或 0 列只寫日誌，不影響回覆結果。"""
        try:
            if not event_store.finish(event_id, status):
                logger.warning(
                    "LINE webhook：事件狀態未更新（event_state_conflict，event=%s，目標 %s）",
                    event_id,
                    status,
                )
        except Exception as exc:  # noqa: BLE001 — 狀態寫不進去不影響使用者，事件會逾時改為 failed
            logger.warning(
                "LINE webhook：事件狀態寫入失敗（%s，event=%s）",
                type(exc).__name__,
                event_id,
            )

    def _process_event(event) -> bool:
        """冪等檢查、查詢並回覆一個事件（在執行緒池執行）；有回覆時回傳 True。"""
        event_id = getattr(event, "webhook_event_id", None)
        if not event_id or len(event_id) > MAX_EVENT_ID_LENGTH:
            logger.warning("LINE webhook：事件沒有可用的 webhookEventId，略過")
            return False

        source = getattr(event, "source", None)
        hashed = user_hash(getattr(source, "user_id", None), user_hash_key)
        try:
            is_new = event_store.record(
                event_id,
                hashed,
                event_type_of(event),
                is_redelivery(event),
            )
            started = is_new and event_store.mark_processing(event_id)
        except Exception as exc:  # noqa: BLE001 — 冪等或狀態寫不進去就不查詢，只回固定訊息
            # 已寫入的 received 事件會由清理工作在 5 分鐘後改為 failed
            logger.warning(
                "LINE webhook：事件紀錄寫入失敗（%s），不處理此事件", type(exc).__name__
            )
            text = failure_reply(event, exc)
            if text is None:
                return False
            reply_func(event.reply_token, text)
            return True
        if not is_new:
            logger.info("LINE webhook：重送事件，略過（event=%s）", event_id)
            return False
        if not started:
            logger.warning(
                "LINE webhook：事件狀態未更新（event_state_conflict，event=%s，目標 processing）",
                event_id,
            )
            return False

        status = STATUS_FAILED
        try:
            proceed, limited_status, limited_text = _rate_limit(event, hashed)
            if not proceed:
                status = limited_status
                if limited_text is None or not event.reply_token:
                    return False
                reply_func(event.reply_token, limited_text)
                return True
            text = compose_reply(event, handler)
            # 走到這裡查詢已經結束；之後不論回覆成功或失敗都算 done
            status = STATUS_DONE
            if text is None:
                return False
            reply_func(event.reply_token, truncate_reply(text))
            return True
        finally:
            _finish(event_id, status)

    @router.post(WEBHOOK_PATH, include_in_schema=False)
    async def line_webhook(request: Request):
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

        replied = 0
        for event in events:
            source = getattr(event, "source", None)
            logger.info(
                "LINE webhook：事件 type=%s user=%s",
                getattr(event, "type", "-"),
                user_log_id(getattr(source, "user_id", None), user_log_key),
            )
            try:
                if await run_in_threadpool(_process_event, event):
                    replied += 1
            except Exception as exc:  # noqa: BLE001 — 刻意接住所有回覆錯誤，只寫日誌
                # 回覆失敗（LINE 回 4xx/5xx、網路錯誤）不影響其他事件，也不回 500：
                # 回 500 會讓 LINE 重送，而 reply token 已用過或過期，重送只會再失敗。
                logger.warning(
                    "LINE webhook：回覆失敗（%s，status=%s）",
                    type(exc).__name__,
                    getattr(exc, "status", "-"),
                )
        logger.info("LINE webhook：事件 %d 筆，回覆 %d 筆", len(events), replied)
        return {"status": "ok"}

    return router
