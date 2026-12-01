"""OpenAI Responses API 轉接器（B2c）：把 SDK 包成 llm_agent.ModelClient。

本模組是唯一持有 OpenAI API key 的地方。設計目標是 key 不從任何管道流出：

一、建立 client 之前（create_openai_client）
1. 先檢查環境變數，再 import SDK（lazy import）。SDK 在 import 時就會依 OPENAI_LOG 設定日誌，
   建立 client 時會讀 OPENAI_BASE_URL、OPENAI_CUSTOM_HEADERS（可加入任意 header，含 Authorization）、
   OPENAI_ORG_ID 等。因此除了 OPENAI_API_KEY 以外，只要有任何 OPENAI_* 或 AZURE_OPENAI_* 環境變數
   存在，就不建立 client、不 import SDK（fail-closed）。回報時只列變數名稱，不含值。
2. key 只從 OPENAI_API_KEY 讀取；缺少或格式不符 → 不建立 client。任何回傳值、訊息都不含 key、
   key 的片段或長度。
3. 結果是 SetupResult：client 為 None 時代表 LLM 不啟用，呼叫端照常提供非 LLM 功能。

二、client 設定（SDK 3.61.0 原始碼確認過的行為）
- base_url 固定為官方端點，不讓 SDK 讀 OPENAI_BASE_URL。
- max_retries=0：不自動重試（重試次數與時間由 llm_agent 控制）。
- HTTP client：trust_env=False（不讀 HTTPS_PROXY、SSL_CERT_FILE、.netrc 等），
  follow_redirects=False（SDK 預設會跟隨轉址）。
- import SDK 之前把 openai、httpx2、httpcore2 logger 設成 WARNING：這些套件在 DEBUG／INFO
  會記錄請求網址、請求流程等資訊；不依賴 SDK 自己的 header 遮罩。

三、每次呼叫（create）
- 模型 MODEL、reasoning effort none、store=False、include reasoning.encrypted_content
  （store=False 時若出現 reasoning 項目，下一輪必須帶加密內容才能回放）、timeout 由 llm_agent 傳入。
- SDK 例外一律轉成 OpenAiCallError(分類)，而且在 except 區塊「之外」才丟出：
  新例外的 __cause__、__context__ 都是 None，traceback 不會帶出 SDK 例外。
  實測：401 時 SDK 例外的訊息會原樣包含 API 回應內容（OpenAI 會在回應中回顯 key）。
- 回應轉成 llm_agent.ModelResponse（items 為 dict，保留 call_id、reasoning 等協定欄位）。

四、其他
- 本模組不寫任何日誌。__repr__ 不顯示 key；不可 pickle。
- secret_values 給 LlmAgent 做輸出掃描，是最後一道防線，不是主要防護。
- close() 釋放 HTTP 連線；可用 with。

不在 B2c：接進 webhook、額度扣除、VM 部署（C2）。
"""

from __future__ import annotations

import logging
import os
import re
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
    """create_openai_client 的結果。不含 key。

    client 為 None 時 LLM 不啟用；reason 是固定代碼；blocked_env 只有環境變數名稱。
    """

    client: OpenAiModelClient | None
    reason: str
    blocked_env: tuple[str, ...] = ()


# ---------------------------------------------------------------- 建立前檢查


def blocked_environment(environ: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """回傳會讓 LLM 不啟用的環境變數名稱（排序過，不含值）。"""
    env = os.environ if environ is None else environ
    return tuple(
        sorted(
            name
            for name in env
            if name != API_KEY_ENV and name.upper().startswith(BLOCKED_ENV_PREFIXES)
        )
    )


def is_valid_api_key(value: object) -> bool:
    return isinstance(value, str) and _KEY_RE.fullmatch(value) is not None


def quiet_third_party_loggers() -> None:
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


def create_openai_client(*, transport: Any = None) -> SetupResult:
    """檢查環境變數與 key，條件都成立才 import SDK 並建立 client。

    一律檢查目前程序的 os.environ（SDK 讀的也是它）。不丟例外。
    transport 只給測試注入假的 HTTP transport；正式程式不傳。
    """
    blocked = blocked_environment()
    if blocked:
        return SetupResult(None, REASON_UNSAFE_ENV, blocked)
    key = os.environ.get(API_KEY_ENV)
    if not key:
        return SetupResult(None, REASON_MISSING_KEY)
    if not is_valid_api_key(key):
        return SetupResult(None, REASON_INVALID_KEY)
    client = None
    try:
        client = OpenAiModelClient(key, transport=transport)
    except Exception:  # noqa: BLE001 — 不保留例外內容，只回報固定代碼
        client = None
    if client is None:
        return SetupResult(None, REASON_CLIENT_ERROR)
    return SetupResult(client, REASON_OK)


# ---------------------------------------------------------------- client


class OpenAiModelClient:
    """llm_agent.ModelClient 的 OpenAI 實作。請用 create_openai_client 建立。"""

    __slots__ = ("_closed", "_sdk")

    def __init__(self, api_key: str, *, transport: Any = None) -> None:
        if not is_valid_api_key(api_key):
            raise ValueError("API key 格式不符")
        # 直接建立時也檢查（create_openai_client 已先檢查過一次）
        if blocked_environment():
            raise RuntimeError("存在不允許的 OPENAI_* 環境變數")
        quiet_third_party_loggers()
        import openai  # lazy import：必須在環境變數檢查與 logger 設定之後

        http_client = openai.DefaultHttpxClient(
            trust_env=False, follow_redirects=False, transport=transport
        )
        try:
            sdk = openai.OpenAI(
                api_key=api_key,
                base_url=OPENAI_BASE_URL,
                max_retries=0,
                http_client=http_client,
            )
        except Exception:  # noqa: BLE001
            sdk = None
        if sdk is None or str(sdk.base_url).rstrip("/") != OPENAI_BASE_URL:
            http_client.close()
            raise RuntimeError("OpenAI client 建立失敗")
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
        if self._closed:
            raise OpenAiCallError(ERROR_CLOSED)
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
        category = None
        response = None
        try:
            response = self._sdk.responses.create(**kwargs)
        except Exception as exc:  # noqa: BLE001 — 只取分類，不保留例外
            category = _classify(exc)
        if category is not None:
            # 在 except 區塊外丟出：不帶 SDK 例外（__context__ 為 None）
            raise OpenAiCallError(category)
        result = None
        try:
            result = _to_model_response(response)
        except Exception:  # noqa: BLE001
            result = None
        if result is None:
            raise OpenAiCallError(ERROR_INVALID_RESPONSE)
        return result


# ---------------------------------------------------------------- 轉換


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
