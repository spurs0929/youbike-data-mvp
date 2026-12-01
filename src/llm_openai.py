"""OpenAI Responses API 轉接器（B2c）：把 SDK 包成 llm_agent.ModelClient。

本模組是唯一持有 OpenAI API key 的地方。設計目標是 key 不從任何管道流出：

一、建立 client（create_openai_client，不丟例外）
1. 先檢查環境變數，再 import SDK（lazy import）。SDK 在 import 時就會依 OPENAI_LOG 設定日誌，
   建立 client 時會讀 OPENAI_BASE_URL、OPENAI_CUSTOM_HEADERS（可加入任意 header，含 Authorization）、
   OPENAI_ORG_ID 等。因此除了 OPENAI_API_KEY 以外，只要有任何 OPENAI_*、AZURE_OPENAI_* 環境變數，
   或 SSLKEYLOGFILE（TLS 金鑰紀錄檔）存在，就不建立 client、不 import SDK（fail-closed）。
2. 回報（SetupResult）只含固定代碼：blocked_known 是本模組常數表 KNOWN_BLOCKED_ENV 裡的字串
   （程式碼字面值，不是環境裡的名稱），其他變數只回報數量 blocked_other。環境變數的原始名稱與值
   一律不回傳（名稱本身也可能被誤設成秘密）。
3. key 只從 OPENAI_API_KEY 讀取；缺少或格式不符 → 不建立 client。
4. 建立過程的任何 Exception 都在本模組內吸收，只回固定的 REASON_CLIENT_ERROR 結果，不保留原始例外。
   持有 key 或 SDK 的函式（_setup_with_key、_build_sdk）一定正常 return，因此它們的 frame
   不會出現在 Exception 的 traceback。SDK 建好後若後續步驟失敗，會關閉 SDK 釋放連線，
   關閉失敗也不讓例外逸出。
   安全邊界（本模組做不到的事）：
   - KeyboardInterrupt／SystemExit 等非 Exception 的 BaseException 刻意不攔截；在持有 key 的期間
     發生時，traceback 會包含持有 key 的 frame。
   - 執行中直接讀取 frame 或物件的工具（除錯器、sys.settrace／sys.setprofile、記憶體傾印、
     第四節列出的 locals 收集工具）不在防護範圍內；client 建立後，key 也一直存在 SDK 物件裡。

二、client 設定（SDK 3.61.0、httpx2 2.14.0 原始碼確認過的行為）
- base_url 固定為官方端點，不讓 SDK 讀 OPENAI_BASE_URL。max_retries=0。
- HTTP client：trust_env=False（不讀 HTTPS_PROXY、SSL_CERT_FILE、.netrc 等），
  follow_redirects=False（SDK 預設會跟隨轉址）。
- TLS：用 httpx2 的公開函式 create_ssl_context(verify=True, trust_env=False) 建立 context
  （與 httpx2 預設相同的 CA 與 hostname 驗證、各平台的系統憑證），在自己持有的物件上確認
  驗證模式、hostname 檢查、沒有 keylog 檔，再用公開參數 verify= 傳入；不讀第三方私有屬性。
- import SDK 之前把 openai、httpx2、httpcore2 logger 設成 WARNING：這些套件在 DEBUG／INFO
  會記錄請求網址、請求流程等資訊；不依賴 SDK 自己的 header 遮罩。

三、每次呼叫（create）：唯一的例外出口
- 已關閉檢查、組裝參數、呼叫 SDK、分類錯誤、轉換回應全部在 _invoke() 內完成，_invoke 不丟例外，
  回傳 (分類, 結果)。_invoke 結束後它的 frame 不會出現在任何 traceback。
- create() 刪掉 self 與輸入參數後，才在本模組唯一的 raise 丟出 OpenAiCallError(分類)：
  traceback 中本模組 frame 的 locals 只剩 max_output_tokens、timeout、category、result。
  例外的 __cause__、__context__ 都是 None，不帶 SDK 例外。
  實測：401 時 SDK 例外的訊息會原樣包含 API 回應內容（OpenAI 會在回應中回顯 key）。
- 錯誤分類本身失敗時，保底為 ERROR_UNEXPECTED（不讓原始 SDK 例外逸出）。
- 模型、reasoning effort none、store=False、include reasoning.encrypted_content
  （store=False 時若出現 reasoning 項目，下一輪必須帶加密內容才能回放）、timeout 由 llm_agent 傳入。

四、部署與使用規範（程式無法完全強制）
- 上一層 llm_agent 的 frame 仍可經由物件屬性走到 key；llm_agent 會吸收例外、不記錄。
  正式環境與評估腳本不得使用會收集 frame locals 的工具：APM／錯誤追蹤的 locals 收集
  （例如 Sentry include_local_variables，預設開啟）、rich.traceback(show_locals=True)、
  stackprinter、cgitb、pdb post-mortem；不得在 pytest 底下用真的 key 執行（-l／--showlocals）。
- _create_openai_client(_transport=...) 只給測試注入假 transport；正式程式只用 create_openai_client()。
  tests 有 AST 檢查防止誤用，這是工程紀律檢查，不是強制的安全隔離。

五、其他
- 本模組不寫任何日誌。__repr__ 不顯示 key；不可 pickle。
- secret_values 給 LlmAgent 做輸出掃描，是最後一道防線，不是主要防護。
- close() 釋放 HTTP 連線；可用 with。

不在 B2c：接進 webhook、額度扣除、VM 部署（C2）。
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import ssl
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from llm_agent import ModelResponse

if TYPE_CHECKING:  # 只用於型別標註（Python 3.10 的 typing 沒有 Self）
    from typing_extensions import Self

OPENAI_BASE_URL = "https://api.openai.com/v1"
MODEL = "gpt-6-luna"
REASONING_EFFORT = "none"
API_KEY_ENV = "OPENAI_API_KEY"

# 除了 API_KEY_ENV，這些前綴的環境變數只要存在就不啟用（SDK 會自動讀取其中一部分）
BLOCKED_ENV_PREFIXES = ("OPENAI_", "AZURE_OPENAI_")
# 回報時可以列出名稱的已知變數（程式碼常數）；SSLKEYLOGFILE 不屬於上面的前綴，單獨列入
KNOWN_BLOCKED_ENV = (
    "OPENAI_BASE_URL",
    "OPENAI_CUSTOM_HEADERS",
    "OPENAI_LOG",
    "OPENAI_ORG_ID",
    "OPENAI_PROJECT_ID",
    "OPENAI_ADMIN_KEY",
    "OPENAI_WEBHOOK_SECRET",
    "OPENAI_API_TYPE",
    "OPENAI_API_VERSION",
    "AZURE_OPENAI_ENDPOINT",
    "AZURE_OPENAI_API_KEY",
    "SSLKEYLOGFILE",
)

# 在 import SDK 之前設成 WARNING 的 logger
QUIET_LOGGERS = ("openai", "httpx2", "httpcore2")

# OpenAI key 格式（與 llm_guard 的金鑰樣式一致），長度上限避免異常輸入
_KEY_RE = re.compile(r"sk-[A-Za-z0-9_\-]{20,500}")

REASON_OK = "ok"
REASON_MISSING_KEY = "missing_key"
REASON_INVALID_KEY = "invalid_key"
REASON_UNSAFE_ENV = "unsafe_env"
REASON_CLIENT_ERROR = "client_error"

ERROR_TIMEOUT = "timeout"
ERROR_CONNECTION = "connection"
ERROR_AUTH = "auth"
ERROR_RATE_LIMIT = "rate_limit"
ERROR_SERVER = "server"
ERROR_BAD_REQUEST = "bad_request"
ERROR_INVALID_RESPONSE = "invalid_response"
ERROR_UNEXPECTED = "unexpected"
ERROR_CLOSED = "closed"


class OpenAiCallError(Exception):
    """模型呼叫失敗。只帶固定的分類代碼，不帶 SDK 訊息、回應內容或請求資料。"""

    def __init__(self, category: str) -> None:
        super().__init__(category)
        self.category = category


@dataclass(frozen=True)
class SetupResult:
    """create_openai_client 的結果。不含 key、環境變數的原始名稱或值。

    client 為 None 時 LLM 不啟用；reason 是固定代碼；
    blocked_known 只含 KNOWN_BLOCKED_ENV 的常數；blocked_other 是其他被擋變數的數量。
    """

    client: OpenAiModelClient | None
    reason: str
    blocked_known: tuple[str, ...] = ()
    blocked_other: int = 0


# ---------------------------------------------------------------- 建立前檢查


def blocked_environment(
    environ: Mapping[str, str] | None = None,
) -> tuple[tuple[str, ...], int]:
    """回傳 (已知名稱常數, 其他數量)。已知名稱取自 KNOWN_BLOCKED_ENV，不是環境裡的字串。"""
    env = os.environ if environ is None else environ
    present: set[str] = set()
    other = 0
    for name in env:
        if name == API_KEY_ENV:
            continue
        upper = name.upper()
        if upper in KNOWN_BLOCKED_ENV:
            present.add(upper)
        elif upper.startswith(BLOCKED_ENV_PREFIXES):
            other += 1
    known = tuple(constant for constant in KNOWN_BLOCKED_ENV if constant in present)
    return known, other


def is_valid_api_key(value: object) -> bool:
    return isinstance(value, str) and _KEY_RE.fullmatch(value) is not None


def quiet_third_party_loggers() -> None:
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


# 失敗時回傳事先建好的結果：處理失敗的路徑不需要再建立任何物件
_CLIENT_ERROR_RESULT = SetupResult(None, REASON_CLIENT_ERROR)


def create_openai_client() -> SetupResult:
    """正式程式使用的入口：檢查環境變數與 key，條件都成立才 import SDK 並建立 client。不丟例外。"""
    return _create_openai_client()


def _create_openai_client(*, _transport: Any = None) -> SetupResult:
    """_transport 只給測試注入假的 HTTP transport（見模組說明第四節）。不丟 Exception。

    本函式不持有 key；持有 key 與 SDK 的步驟都在 _setup_with_key()。
    """
    try:
        known, other = blocked_environment()
        if known or other:
            return SetupResult(None, REASON_UNSAFE_ENV, known, other)
    except Exception:  # noqa: BLE001 — 無法確認環境是否安全 → 不啟用
        return _CLIENT_ERROR_RESULT
    return _setup_with_key(_transport)


def _setup_with_key(transport: Any) -> SetupResult:
    """讀 key、建立 SDK 與 client。任何 Exception 都吸收並回固定結果，一定正常 return，
    因此本函式的 frame（含 key、sdk）不會出現在 Exception 的 traceback。

    SDK 建好之後若後續步驟失敗，關閉 SDK 釋放連線；關閉本身失敗也不讓例外逸出。
    KeyboardInterrupt／SystemExit 等非 Exception 的 BaseException 刻意不攔截。
    """
    sdk = None
    try:
        key = os.environ.get(API_KEY_ENV)
        if not key:
            return SetupResult(None, REASON_MISSING_KEY)
        if not is_valid_api_key(key):
            return SetupResult(None, REASON_INVALID_KEY)
        sdk = _build_sdk(key, transport)
        del key
        if sdk is None:
            return _CLIENT_ERROR_RESULT
        result = SetupResult(OpenAiModelClient(sdk, _BUILD_TOKEN), REASON_OK)
        sdk = None  # 成功：連線的所有權交給 OpenAiModelClient
        return result
    except Exception:  # noqa: BLE001 — 不保留例外內容
        _close_quietly(sdk)
        return _CLIENT_ERROR_RESULT


def _close_quietly(sdk: Any) -> None:
    if sdk is not None:
        with contextlib.suppress(Exception):
            sdk.close()


def _tls_context_is_safe(context: object) -> bool:
    return (
        isinstance(context, ssl.SSLContext)
        and context.verify_mode == ssl.CERT_REQUIRED
        and context.check_hostname is True
        and getattr(context, "keylog_filename", "missing") is None
    )


def _build_sdk(key: str, transport: Any) -> Any:
    """建立 SDK client；任何失敗都回 None，不丟例外（本函式持有 key）。"""
    http_client = None
    try:
        quiet_third_party_loggers()
        import httpx2  # lazy import：必須在環境變數檢查與 logger 設定之後
        import openai

        context = httpx2.create_ssl_context(verify=True, trust_env=False)
        if not _tls_context_is_safe(context):
            return None
        http_client = openai.DefaultHttpxClient(
            verify=context,
            trust_env=False,
            follow_redirects=False,
            transport=transport,
        )
        sdk = openai.OpenAI(
            api_key=key,
            base_url=OPENAI_BASE_URL,
            max_retries=0,
            http_client=http_client,
        )
        if str(sdk.base_url).rstrip("/") != OPENAI_BASE_URL:
            sdk = None
    except Exception:  # noqa: BLE001 — 不保留例外內容
        sdk = None
    if sdk is None and http_client is not None:
        with contextlib.suppress(Exception):
            http_client.close()
    return sdk


# ---------------------------------------------------------------- client

_BUILD_TOKEN = object()


class OpenAiModelClient:
    """llm_agent.ModelClient 的 OpenAI 實作。只能由 create_openai_client 建立。"""

    __slots__ = ("_closed", "_sdk")

    def __init__(self, sdk: Any, token: object) -> None:
        if token is not _BUILD_TOKEN:
            raise TypeError("請用 create_openai_client() 建立")
        self._sdk = sdk
        self._closed = False

    def __repr__(self) -> str:
        return f"OpenAiModelClient(model={MODEL!r}, closed={self._closed})"

    def __reduce__(self):
        raise TypeError("OpenAiModelClient 不可序列化")

    @property
    def secret_values(self) -> tuple[str, ...]:
        """給 LlmAgent(secret_values=...) 用：模型輸出或送出內容含 key 時攔下。"""
        return (self._sdk.api_key,)

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._sdk.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def create(
        self,
        *,
        instructions: str,
        input_items: list[dict[str, Any]],
        tools: Sequence[Mapping[str, Any]] | None,
        max_output_tokens: int,
        timeout: float,
    ) -> ModelResponse:
        category, result = _invoke(
            self, instructions, input_items, tools, max_output_tokens, timeout
        )
        # 唯一的例外出口：先移除可能含 key（經由 self）、canary、使用者訊息的 locals
        del self, instructions, input_items, tools
        if category is not None:
            raise OpenAiCallError(category)
        return result


# ---------------------------------------------------------------- 呼叫與轉換


def _invoke(
    client: OpenAiModelClient,
    instructions: str,
    input_items: list[dict[str, Any]],
    tools: Sequence[Mapping[str, Any]] | None,
    max_output_tokens: int,
    timeout: float,
) -> tuple[str | None, ModelResponse | None]:
    """呼叫一次模型。不丟例外：回傳 (錯誤分類, None) 或 (None, ModelResponse)。"""
    try:
        if client._closed:
            return ERROR_CLOSED, None
        kwargs: dict[str, Any] = {
            "model": MODEL,
            "instructions": instructions,
            "input": input_items,
            "max_output_tokens": max_output_tokens,
            "reasoning": {"effort": REASONING_EFFORT},
            "store": False,
            "include": ["reasoning.encrypted_content"],
            "timeout": timeout,
        }
        if tools is not None:
            kwargs["tools"] = [dict(tool) for tool in tools]
        try:
            response = client._sdk.responses.create(**kwargs)
        except Exception as exc:  # noqa: BLE001 — 只取分類，不保留例外
            return _safe_classify(exc), None
        try:
            return None, _to_model_response(response)
        except Exception:  # noqa: BLE001
            return ERROR_INVALID_RESPONSE, None
    except Exception:  # noqa: BLE001 — 參數組裝等非預期錯誤
        return ERROR_UNEXPECTED, None


def _safe_classify(exc: BaseException) -> str:
    try:
        category = _classify(exc)
    except Exception:  # noqa: BLE001 — 分類失敗不讓原始例外逸出
        return ERROR_UNEXPECTED
    return category if isinstance(category, str) else ERROR_UNEXPECTED


def _classify(exc: BaseException) -> str:
    import openai

    if isinstance(exc, openai.APITimeoutError):
        return ERROR_TIMEOUT
    if isinstance(exc, openai.APIConnectionError):
        return ERROR_CONNECTION
    if isinstance(exc, (openai.AuthenticationError, openai.PermissionDeniedError)):
        return ERROR_AUTH
    if isinstance(exc, openai.RateLimitError):
        return ERROR_RATE_LIMIT
    if isinstance(exc, openai.APIStatusError):
        status = getattr(exc, "status_code", None)
        if isinstance(status, int) and status >= 500:
            return ERROR_SERVER
        return ERROR_BAD_REQUEST
    if isinstance(exc, openai.APIResponseValidationError):
        return ERROR_INVALID_RESPONSE
    return ERROR_UNEXPECTED


def _dump(item: Any) -> dict[str, Any]:
    if hasattr(item, "model_dump"):
        data = item.model_dump(mode="json", exclude_none=True)
    elif isinstance(item, Mapping):
        data = dict(item)
    else:
        raise TypeError("output item 不是物件")
    if not isinstance(data, dict):
        raise TypeError("output item 不是物件")
    return data


def _count(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _to_model_response(response: Any) -> ModelResponse:
    output = getattr(response, "output", None)
    if not isinstance(output, list):
        raise TypeError("回應沒有 output")
    status = getattr(response, "status", None)
    usage = getattr(response, "usage", None)
    return ModelResponse(
        items=tuple(_dump(item) for item in output),
        status=status if isinstance(status, str) else "unknown",
        input_tokens=_count(getattr(usage, "input_tokens", None)),
        output_tokens=_count(getattr(usage, "output_tokens", None)),
    )
