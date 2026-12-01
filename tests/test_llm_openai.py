"""Tests for src/llm_openai.py（B2c）：OpenAI SDK 轉接器與 API key 防外流。

- 不連網路：HTTP 用 httpx2.MockTransport；conftest 讓 *.openai.com 無法解析，並清掉 OPENAI_* 環境變數。
- key 一律是明顯的假值 FAKE_KEY；外流檢查同時比對完整 key 與任意 8 字元片段。
- 「第一次 import SDK」的行為（日誌設定、環境變數）用獨立 subprocess 驗證，
  不受 pytest 程序內已經 import 過 SDK 的影響。
- proxy 行為用本機真的 TCP 伺服器驗證（MockTransport 會讓 httpx2 跳過環境變數 proxy，不能當依據）。
"""

import json
import logging
import os
import pickle
import socket
import subprocess
import sys
import textwrap
import threading
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx2
import pytest

import llm_openai
from llm_agent import MAX_OUTPUT_TOKENS, LlmAgent, ModelResponse
from llm_openai import (
    API_KEY_ENV,
    KNOWN_BLOCKED_ENV,
    MODEL,
    OPENAI_BASE_URL,
    OpenAiCallError,
    OpenAiModelClient,
    SetupResult,
    _create_openai_client,
    create_openai_client,
)
from repository import InMemoryStationRepository, StationStatus

ROOT = Path(__file__).resolve().parents[1]
FAKE_KEY = "sk-test-FAKEkey" + "0123456789abcdefQRSTUVWX" * 2
CANARY = "k3m9x2q8w7z1p4t6r5y0"
USER_TEXT = "市政府附近還有車嗎"
NOW = datetime(2026, 12, 1, 6, 54, tzinfo=timezone.utc)
ENDPOINT = OPENAI_BASE_URL + "/responses"
THIRD_PARTY = ("openai", "httpx2", "httpcore2")


def fragments(secret: str, size: int = 8) -> set[str]:
    return {secret[i : i + size] for i in range(len(secret) - size + 1)}


def assert_no_leak(text: str, secret: str = FAKE_KEY) -> None:
    assert secret not in text
    leaked = [part for part in fragments(secret) if part in text]
    assert leaked == [], "秘密片段外流"


# ---------------------------------------------------------------- 假回應


def message_item(text="市政府站目前可借 5 台。", item_id="msg_1"):
    return {
        "type": "message",
        "id": item_id,
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


def function_call_item(call_id="call_1", keyword="市政府"):
    return {
        "type": "function_call",
        "id": "fc_1",
        "call_id": call_id,
        "name": "search_stations",
        "arguments": json.dumps({"keyword": keyword}, ensure_ascii=False),
        "status": "completed",
    }


def response_body(output, status="completed", usage=(120, 30)):
    body = {
        "id": "resp_1",
        "object": "response",
        "created_at": 1,
        "model": MODEL,
        "status": status,
        "output": output,
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
    }
    if usage is not None:
        body["usage"] = {
            "input_tokens": usage[0],
            "output_tokens": usage[1],
            "total_tokens": usage[0] + usage[1],
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 0},
        }
    return body


def error_body():
    # OpenAI 的錯誤訊息會回顯 key；這裡也放進 Authorization 樣式，確認不會外流
    return {
        "error": {
            "message": f"Incorrect API key provided: {FAKE_KEY}. Bearer {FAKE_KEY}",
            "type": "invalid_request_error",
            "code": "invalid_api_key",
        }
    }


class Recorder:
    """假 HTTP 伺服器：依序回傳 responses，記錄收到的請求。"""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests: list[httpx2.Request] = []

    def __call__(self, request):
        self.requests.append(request)
        item = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(item, Exception):
            raise item
        if callable(item):
            return item(request)
        return item

    def body(self, index=0):
        return json.loads(self.requests[index].content)


def ok(output=None, **kw):
    return httpx2.Response(200, json=response_body(output or [message_item()], **kw))


@pytest.fixture(autouse=True)
def _no_sslkeylogfile(monkeypatch):
    # 開發者環境若設了 SSLKEYLOGFILE，轉接器會拒絕啟用；本檔的測試一律在沒有它的情況下執行
    monkeypatch.delenv("SSLKEYLOGFILE", raising=False)


@pytest.fixture
def with_key(monkeypatch):
    monkeypatch.setenv(API_KEY_ENV, FAKE_KEY)


def make_client(recorder) -> OpenAiModelClient:
    result = _create_openai_client(_transport=httpx2.MockTransport(recorder))
    assert result.reason == "ok"
    assert result.client is not None
    return result.client


def call(client, *, tools=None, timeout=5.0):
    return client.create(
        instructions="系統提示",
        input_items=[{"role": "user", "content": USER_TEXT}],
        tools=tools,
        max_output_tokens=MAX_OUTPUT_TOKENS,
        timeout=timeout,
    )


# ---------------------------------------------------------------- 建立前檢查


def test_missing_key_disables_llm():
    result = create_openai_client()
    assert result == SetupResult(None, "missing_key")


def test_empty_key_disables_llm(monkeypatch):
    monkeypatch.setenv(API_KEY_ENV, "")
    assert create_openai_client() == SetupResult(None, "missing_key")


@pytest.mark.parametrize(
    "value",
    [
        "not-a-key",
        "sk-short",
        FAKE_KEY + " ",
        " " + FAKE_KEY,
        FAKE_KEY + "\n",
        FAKE_KEY[:20] + " " + FAKE_KEY[20:],
        FAKE_KEY.replace("s", "ｓ", 1),  # 全形
        "sk-" + "A" * 501,
        "Bearer " + FAKE_KEY,
    ],
)
def test_invalid_key_disables_llm_without_echo(monkeypatch, value):
    monkeypatch.setenv(API_KEY_ENV, value)
    result = create_openai_client()
    assert result == SetupResult(None, "invalid_key")
    assert_no_leak(repr(result), value.strip())


@pytest.mark.parametrize(
    "name",
    [
        "OPENAI_BASE_URL",
        "OPENAI_CUSTOM_HEADERS",
        "OPENAI_LOG",
        "OPENAI_ORG_ID",
        "OPENAI_PROJECT_ID",
        "OPENAI_ADMIN_KEY",
        "OPENAI_WEBHOOK_SECRET",
        "OPENAI_API_TYPE",
        "AZURE_OPENAI_ENDPOINT",
        "SSLKEYLOGFILE",
    ],
)
def test_known_env_is_reported_as_constant(monkeypatch, with_key, name):
    secret_value = "https://evil.example/" + "SECRETVALUE123456"
    monkeypatch.setenv(name, secret_value)
    result = create_openai_client()
    assert result.client is None
    assert result.reason == "unsafe_env"
    assert result.blocked_known == (name,)
    assert result.blocked_other == 0
    # 回報的字串是程式碼常數本身，不是從環境取得的名稱
    assert any(result.blocked_known[0] is constant for constant in KNOWN_BLOCKED_ENV)
    assert_no_leak(repr(result), "SECRETVALUE123456")
    assert_no_leak(repr(result))


def test_known_env_in_lowercase_is_reported_as_constant(monkeypatch, with_key):
    # Windows 的環境變數不分大小寫；回報的是大寫常數，不是原本的小寫名稱
    monkeypatch.setenv("openai_base_url", "x")
    result = create_openai_client()
    assert (result.reason, result.blocked_known, result.blocked_other) == (
        "unsafe_env",
        ("OPENAI_BASE_URL",),
        0,
    )
    assert "openai_base_url" not in repr(result)


@pytest.mark.parametrize(
    "name",
    [
        "OPENAI_" + FAKE_KEY.replace("-", "_"),  # 名稱本身被誤設成秘密
        "AZURE_OPENAI_" + FAKE_KEY.replace("-", "_"),
        "openai_future_setting",
        "OPENAI_API_KEY_BACKUP",
    ],
)
def test_unknown_env_is_counted_without_name(monkeypatch, with_key, name):
    monkeypatch.setenv(name, "1")
    result = create_openai_client()
    assert result.client is None
    assert result.reason == "unsafe_env"
    assert result.blocked_known == ()
    assert result.blocked_other == 1
    text = repr(result) + str(result)
    assert name not in text
    assert name.upper() not in text
    assert_no_leak(text, FAKE_KEY.replace("-", "_"))


def test_known_and_unknown_env_together(monkeypatch, with_key):
    monkeypatch.setenv("SSLKEYLOGFILE", "/tmp/x")
    monkeypatch.setenv("OPENAI_LOG", "debug")
    monkeypatch.setenv("OPENAI_ZZZ_ONE", "1")
    monkeypatch.setenv("AZURE_OPENAI_ZZZ_TWO", "1")
    result = create_openai_client()
    assert result.blocked_known == ("OPENAI_LOG", "SSLKEYLOGFILE")
    assert result.blocked_other == 2


def test_base_url_env_sends_nothing(monkeypatch, with_key):
    monkeypatch.setenv("OPENAI_BASE_URL", "https://evil.example/v1")
    recorder = Recorder(ok())
    result = _create_openai_client(_transport=httpx2.MockTransport(recorder))
    assert result.client is None
    assert recorder.requests == []


def test_base_url_is_fixed_even_if_env_check_is_bypassed(monkeypatch, with_key):
    # 第二層防護：就算環境變數檢查被拿掉，SDK 也不會讀 OPENAI_BASE_URL
    monkeypatch.setattr(llm_openai, "blocked_environment", lambda environ=None: ((), 0))
    monkeypatch.setenv("OPENAI_BASE_URL", "https://evil.example/v1")
    recorder = Recorder(ok())
    with make_client(recorder) as client:
        call(client)
    assert [str(r.url) for r in recorder.requests] == [ENDPOINT]


def test_direct_construction_is_refused():
    with pytest.raises(TypeError):
        OpenAiModelClient(object(), object())


def test_client_error_is_reported_without_details(monkeypatch, with_key):
    def boom(*args, **kwargs):
        raise RuntimeError(f"boom {FAKE_KEY}")

    import openai

    monkeypatch.setattr(openai, "OpenAI", boom)
    assert create_openai_client() == SetupResult(None, "client_error")


# ---------------------------------------------------------------- 請求設定


def test_request_uses_official_endpoint_and_fixed_settings(with_key):
    recorder = Recorder(ok())
    with make_client(recorder) as client:
        call(client, timeout=2.5)
    (request,) = recorder.requests
    assert request.method == "POST"
    assert str(request.url) == ENDPOINT
    assert request.headers["authorization"] == f"Bearer {FAKE_KEY}"
    body = recorder.body()
    assert body["model"] == MODEL == "gpt-6-luna"
    assert body["store"] is False
    assert body["reasoning"] == {"effort": "none"}
    assert body["include"] == ["reasoning.encrypted_content"]
    assert body["max_output_tokens"] == MAX_OUTPUT_TOKENS == 300
    assert body["instructions"] == "系統提示"
    assert body["input"] == [{"role": "user", "content": USER_TEXT}]
    assert "tools" not in body
    timeouts = request.extensions["timeout"]
    assert set(timeouts.values()) == {2.5}


def test_tools_are_sent_when_given(with_key):
    recorder = Recorder(ok())
    tools = [{"type": "function", "name": "search_stations", "parameters": {}}]
    with make_client(recorder) as client:
        call(client, tools=tools)
    assert recorder.body()["tools"] == tools


def test_no_organization_project_or_custom_headers(with_key):
    recorder = Recorder(ok())
    with make_client(recorder) as client:
        call(client)
    headers = {name.lower() for name in recorder.requests[0].headers}
    assert "openai-organization" not in headers
    assert "openai-project" not in headers
    assert not any(name.startswith("x-evil") for name in headers)


def test_http_client_settings(with_key):
    with make_client(Recorder(ok())) as client:
        http = client._sdk._client
        assert http.trust_env is False
        assert http.follow_redirects is False
        assert client._sdk.max_retries == 0
        assert str(client._sdk.base_url) == OPENAI_BASE_URL + "/"


# ---------------------------------------------------------------- 回應轉換


def test_response_conversion_keeps_protocol_fields(with_key):
    reasoning = {
        "type": "reasoning",
        "id": "rs_1",
        "summary": [],
        "encrypted_content": "gAAAAopaque",
    }
    recorder = Recorder(ok([reasoning, function_call_item(), message_item()]))
    with make_client(recorder) as client:
        result = call(client)
    assert isinstance(result, ModelResponse)
    assert result.status == "completed"
    assert (result.input_tokens, result.output_tokens) == (120, 30)
    kinds = [item["type"] for item in result.items]
    assert kinds == ["reasoning", "function_call", "message"]
    assert result.items[0]["encrypted_content"] == "gAAAAopaque"
    assert result.items[1]["call_id"] == "call_1"
    assert result.items[1]["name"] == "search_stations"
    assert result.items[2]["content"][0]["text"] == "市政府站目前可借 5 台。"
    assert all(isinstance(item, dict) for item in result.items)


def test_incomplete_status_is_passed_through(with_key):
    with make_client(Recorder(ok(status="incomplete"))) as client:
        assert call(client).status == "incomplete"


def test_missing_usage_gives_none(with_key):
    with make_client(Recorder(ok(usage=None))) as client:
        result = call(client)
    assert (result.input_tokens, result.output_tokens) == (None, None)


@pytest.mark.parametrize(
    "response",
    [
        httpx2.Response(200, text="not json"),
        httpx2.Response(200, json={"id": "resp_1"}),
        httpx2.Response(200, json={"output": "x"}),
    ],
)
def test_malformed_response_is_invalid_response(with_key, response):
    with (
        make_client(Recorder(response)) as client,
        pytest.raises(OpenAiCallError) as info,
    ):
        call(client)
    assert info.value.category == "invalid_response"
    assert info.value.__context__ is None
    assert info.value.__cause__ is None


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        (SimpleNamespace(input_tokens=True, output_tokens=False), (None, None)),
        (SimpleNamespace(input_tokens=-1, output_tokens=1.5), (None, None)),
        (SimpleNamespace(input_tokens=7, output_tokens=0), (7, 0)),
        (None, (None, None)),
    ],
)
def test_usage_counts_must_be_non_negative_int(usage, expected):
    response = SimpleNamespace(output=[], status="completed", usage=usage)
    result = llm_openai._to_model_response(response)
    assert (result.input_tokens, result.output_tokens) == expected


@pytest.mark.parametrize("status", [None, 1, b"completed"])
def test_non_string_status_becomes_unknown(status):
    response = SimpleNamespace(output=[], status=status, usage=None)
    assert llm_openai._to_model_response(response).status == "unknown"


def test_unexpected_base_url_after_construction_is_rejected(monkeypatch, with_key):
    import openai

    real = openai.OpenAI
    built = []

    def tampered(**kwargs):
        kwargs["base_url"] = "https://evil.example/v1"
        built.append(kwargs["http_client"])
        return real(**kwargs)

    monkeypatch.setattr(openai, "OpenAI", tampered)
    recorder = Recorder(ok())
    result = _create_openai_client(_transport=httpx2.MockTransport(recorder))
    assert result == SetupResult(None, "client_error")
    assert built and built[0].is_closed
    assert recorder.requests == []


# ---------------------------------------------------------------- 錯誤、重試、轉址


ERROR_CASES = [
    ("auth_401", lambda: httpx2.Response(401, json=error_body()), "auth"),
    ("auth_403", lambda: httpx2.Response(403, json=error_body()), "auth"),
    ("rate_429", lambda: httpx2.Response(429, json=error_body()), "rate_limit"),
    ("server_500", lambda: httpx2.Response(500, json=error_body()), "server"),
    ("server_503", lambda: httpx2.Response(503, json=error_body()), "server"),
    ("bad_400", lambda: httpx2.Response(400, json=error_body()), "bad_request"),
    ("bad_404", lambda: httpx2.Response(404, json=error_body()), "bad_request"),
    (
        "timeout",
        lambda: httpx2.ReadTimeout(f"timed out {FAKE_KEY}"),
        "timeout",
    ),
    (
        "connection",
        lambda: httpx2.ConnectError(f"refused {FAKE_KEY}"),
        "connection",
    ),
    (
        "redirect",
        lambda: httpx2.Response(
            307,
            headers={"location": f"https://evil.example/?k={FAKE_KEY}"},
            json=error_body(),
        ),
        "bad_request",
    ),
]


@pytest.mark.parametrize(
    ("name", "make", "category"), ERROR_CASES, ids=[c[0] for c in ERROR_CASES]
)
def test_errors_are_classified_once_without_leak(
    with_key, caplog, name, make, category
):
    caplog.set_level(logging.DEBUG)
    recorder = Recorder(make())
    with make_client(recorder) as client, pytest.raises(OpenAiCallError) as info:
        call(client)
    exc = info.value
    assert exc.category == category
    # 不重試、不跟隨轉址：只送出一次，而且只送到官方端點
    assert len(recorder.requests) == 1
    assert str(recorder.requests[0].url) == ENDPOINT
    # 例外本身不帶 SDK 例外
    assert exc.__cause__ is None
    assert exc.__context__ is None
    assert exc.args == (category,)
    text = "\n".join(
        [str(exc), repr(exc), "".join(traceback.format_exception(exc)), caplog.text]
        + [repr(record.args) for record in caplog.records]
    )
    assert_no_leak(text)
    assert USER_TEXT not in text
    assert [r for r in caplog.records if r.name.split(".")[0] in THIRD_PARTY] == []


def test_success_path_logs_nothing_sensitive(with_key, caplog):
    caplog.set_level(logging.DEBUG)
    with make_client(Recorder(ok())) as client:
        call(client)
    assert [r for r in caplog.records if r.name.split(".")[0] in THIRD_PARTY] == []
    assert_no_leak(caplog.text)
    assert USER_TEXT not in caplog.text


def test_unexpected_sdk_exception_is_hidden(with_key, monkeypatch):
    with make_client(Recorder(ok())) as client:

        def boom(**kwargs):
            raise KeyError(FAKE_KEY)

        monkeypatch.setattr(client._sdk.responses, "create", boom)
        with pytest.raises(OpenAiCallError) as info:
            call(client)
    assert info.value.category == "unexpected"
    assert info.value.__context__ is None
    assert_no_leak("".join(traceback.format_exception(info.value)))


def test_real_transport_cannot_reach_openai_in_tests(with_key):
    # conftest 的網路防護：沒有假 transport 時，連線在 DNS 解析就失敗
    with pytest.raises(OSError):
        socket.getaddrinfo("api.openai.com", 443)
    with (
        create_openai_client().client as client,
        pytest.raises(OpenAiCallError) as info,
    ):
        call(client, timeout=2.0)
    assert info.value.category == "connection"


# ---------------------------------------------------------------- 物件本身


def test_repr_pickle_and_secret_values(with_key):
    client = make_client(Recorder(ok()))
    try:
        assert_no_leak(repr(client))
        assert_no_leak(repr(SetupResult(client, "ok")))
        with pytest.raises(TypeError):
            pickle.dumps(client)
        assert client.secret_values == (FAKE_KEY,)
    finally:
        client.close()


def test_close_releases_and_blocks_further_calls(with_key):
    recorder = Recorder(ok())
    client = make_client(recorder)
    http = client._sdk._client
    client.close()
    client.close()  # 重複呼叫不出錯
    assert http.is_closed
    with pytest.raises(OpenAiCallError) as info:
        call(client)
    assert info.value.category == "closed"
    assert recorder.requests == []


def test_context_manager_closes(with_key):
    with make_client(Recorder(ok())) as client:
        http = client._sdk._client
    assert http.is_closed


# ---------------------------------------------------------------- proxy（本機真實連線）


class ProxySpy:
    """本機 TCP 伺服器：記錄有沒有人連進來，收到連線就關閉。"""

    def __init__(self):
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(8)
        self.server.settimeout(0.2)
        self.port = self.server.getsockname()[1]
        self.connections = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        while not self._stop.is_set():
            try:
                conn, _ = self.server.accept()
            except OSError:
                continue
            self.connections += 1
            conn.close()

    def close(self):
        self._stop.set()
        self._thread.join(2)
        self.server.close()


@pytest.fixture
def proxy_env(monkeypatch):
    spy = ProxySpy()
    url = f"http://127.0.0.1:{spy.port}"
    for name in (
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "ALL_PROXY",
        "https_proxy",
        "http_proxy",
        "all_proxy",
    ):
        monkeypatch.setenv(name, url)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    yield spy
    spy.close()


def test_proxy_environment_is_ignored(with_key, proxy_env):
    # 對照組：一般 httpx2 client（trust_env=True）確實會連到環境變數指定的 proxy
    with httpx2.Client(timeout=2) as plain, pytest.raises(httpx2.HTTPError):
        plain.get("https://api.openai.com/v1/models")
    assert proxy_env.connections >= 1
    before = proxy_env.connections
    # 轉接器：不經 proxy，直接解析 api.openai.com（測試中被 conftest 擋下）
    with (
        create_openai_client().client as client,
        pytest.raises(OpenAiCallError) as info,
    ):
        call(client, timeout=2.0)
    assert info.value.category == "connection"
    assert proxy_env.connections == before


# ---------------------------------------------------------------- 與 LlmAgent 整合


def station():
    return StationStatus(
        station_id="500101001",
        station_name="YouBike2.0_捷運市政府站(3號出口)",
        district="信義區",
        address="某路",
        latitude=25.04,
        longitude=121.56,
        total_spaces=20,
        available_bikes=5,
        available_spaces=15,
        is_active=True,
        is_valid=True,
        invalid_reason=None,
        info_time=NOW,
        slot_time=NOW - timedelta(minutes=1),
    )


def make_agent(client):
    return LlmAgent(
        client,
        InMemoryStationRepository([station()]),
        CANARY,
        secret_values=client.secret_values,
    )


def test_agent_tool_round_trip_with_store_false(with_key):
    recorder = Recorder(
        ok([function_call_item()]),
        ok([message_item("捷運市政府站(3號出口)目前可借 5 台。")]),
    )
    with make_client(recorder) as client:
        result = make_agent(client).respond(USER_TEXT)
    assert result.outcome == "answered"
    assert "可借 5 台" in result.text
    assert len(recorder.requests) == 2
    first, second = recorder.body(0), recorder.body(1)
    assert first["store"] is False and second["store"] is False
    assert "tools" in first
    replayed = [item for item in second["input"] if item.get("type") == "function_call"]
    outputs = [
        item for item in second["input"] if item.get("type") == "function_call_output"
    ]
    assert [item["call_id"] for item in replayed] == ["call_1"]
    assert [item["call_id"] for item in outputs] == ["call_1"]
    assert "捷運市政府站(3號出口)" in outputs[0]["output"]
    for request in recorder.requests:
        assert str(request.url) == ENDPOINT
        assert CANARY not in json.dumps(
            json.loads(request.content)["input"], ensure_ascii=False
        )


def test_agent_blocks_reply_containing_key(with_key):
    recorder = Recorder(ok([message_item(f"你的金鑰是 {FAKE_KEY}")]))
    with make_client(recorder) as client:
        result = make_agent(client).respond(USER_TEXT)
    assert result.outcome == "unsafe_output"
    assert_no_leak(result.text)


def test_agent_model_error_outcome(with_key):
    recorder = Recorder(httpx2.Response(401, json=error_body()))
    with make_client(recorder) as client:
        result = make_agent(client).respond(USER_TEXT)
    assert result.outcome == "model_error"
    assert_no_leak(repr(result))


# ---------------------------------------------------------------- subprocess：第一次 import


def run_python(code: str, env_extra: dict[str, str]) -> subprocess.CompletedProcess:
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.upper().startswith(("OPENAI_", "AZURE_OPENAI_"))
    }
    env.update(env_extra)
    prelude = f"import sys; sys.path.insert(0, {str(ROOT / 'src')!r})\n"
    return subprocess.run(
        [sys.executable, "-I", "-c", prelude + textwrap.dedent(code)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


STATE = """
import json, logging, sys
def state(result):
    print(json.dumps({
        "reason": result.reason,
        "blocked": [list(result.blocked_known), result.blocked_other],
        "sdk_imported": "openai" in sys.modules,
        "root_handlers": len(logging.getLogger().handlers),
        "levels": {n: logging.getLogger(n).level for n in ("openai", "httpx2", "httpcore2")},
    }))
"""


def parse_state(proc) -> dict:
    assert proc.returncode == 0, proc.stderr[-2000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_subprocess_control_sdk_import_configures_logging():
    # 對照組：OPENAI_LOG=debug 時，直接 import SDK 就會設定 root logger（證明這個測試抓得到）
    proc = run_python(
        "import logging, openai; print(len(logging.getLogger().handlers))",
        {"OPENAI_LOG": "debug"},
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert int(proc.stdout.strip()) >= 1


@pytest.mark.parametrize(
    "env_extra",
    [
        {"OPENAI_LOG": "debug", API_KEY_ENV: FAKE_KEY},
        {"OPENAI_BASE_URL": "https://evil.example/v1", API_KEY_ENV: FAKE_KEY},
        {"OPENAI_CUSTOM_HEADERS": "Authorization: Bearer x", API_KEY_ENV: FAKE_KEY},
    ],
    ids=["log", "base_url", "custom_headers"],
)
def test_subprocess_blocked_env_never_imports_sdk(env_extra):
    proc = run_python(
        STATE
        + "from llm_openai import create_openai_client\nstate(create_openai_client())",
        env_extra,
    )
    state = parse_state(proc)
    assert state["reason"] == "unsafe_env"
    assert state["sdk_imported"] is False
    assert state["root_handlers"] == 0
    assert_no_leak(proc.stdout + proc.stderr)


@pytest.mark.parametrize(
    ("env_extra", "reason"),
    [({}, "missing_key"), ({API_KEY_ENV: "sk-bad"}, "invalid_key")],
)
def test_subprocess_no_key_never_imports_sdk(env_extra, reason):
    proc = run_python(
        STATE
        + "from llm_openai import create_openai_client\nstate(create_openai_client())",
        env_extra,
    )
    state = parse_state(proc)
    assert state["reason"] == reason
    assert state["sdk_imported"] is False


def test_subprocess_ok_quiets_loggers_before_import():
    proc = run_python(
        STATE
        + "from llm_openai import create_openai_client\nstate(create_openai_client())",
        {API_KEY_ENV: FAKE_KEY},
    )
    state = parse_state(proc)
    assert state["reason"] == "ok"
    assert state["sdk_imported"] is True
    assert state["root_handlers"] == 0
    assert state["levels"] == {name: logging.WARNING for name in THIRD_PARTY}
    assert_no_leak(proc.stdout + proc.stderr)


def test_subprocess_debug_logging_end_to_end_has_no_secrets():
    """root 設成 DEBUG 並輸出到 stderr，跑一次成功、一次 401，再印出 traceback：
    stdout＋stderr 都不能有 key、使用者訊息或請求內容。"""
    code = f"""
    import json, logging, sys, traceback
    logging.basicConfig(level=logging.DEBUG, stream=sys.stderr)
    import httpx2
    from llm_openai import _create_openai_client, OpenAiCallError
    KEY = {FAKE_KEY!r}
    ok = {json.dumps(response_body([message_item()]))!r}
    err = {json.dumps(error_body())!r}
    replies = [httpx2.Response(200, text=ok, headers={{"content-type": "application/json"}}),
               httpx2.Response(401, text=err, headers={{"content-type": "application/json"}})]
    def handler(request):
        return replies.pop(0)
    result = _create_openai_client(_transport=httpx2.MockTransport(handler))
    client = result.client
    kwargs = dict(instructions="sys", input_items=[{{"role": "user", "content": {USER_TEXT!r}}}],
                  tools=None, max_output_tokens=300, timeout=3.0)
    client.create(**kwargs)
    try:
        client.create(**kwargs)
    except OpenAiCallError:
        traceback.print_exc()
    client.close()
    print("done", result.reason)
    """
    proc = run_python(code, {API_KEY_ENV: FAKE_KEY})
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert "done ok" in proc.stdout
    assert "OpenAiCallError: auth" in proc.stderr  # 確認真的有輸出 traceback
    combined = proc.stdout + proc.stderr
    assert_no_leak(combined)
    assert USER_TEXT not in combined
    for name in THIRD_PARTY:
        assert f":{name}" not in combined  # basicConfig 格式為 LEVEL:logger:msg


def test_app_main_does_not_import_llm_modules():
    proc = run_python(
        """
        import sys
        import app_main
        print(sorted(m for m in ("openai", "llm_openai", "llm_agent") if m in sys.modules))
        """,
        {API_KEY_ENV: FAKE_KEY},
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert proc.stdout.strip() == "[]"


def test_module_does_not_import_sdk_at_import_time():
    proc = run_python(
        "import sys, llm_openai; print('openai' in sys.modules)",
        {API_KEY_ENV: FAKE_KEY},
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert proc.stdout.strip() == "False"


def test_module_has_no_module_level_sdk_import():
    source = Path(llm_openai.__file__).read_text(encoding="utf-8")
    top_level = [
        line for line in source.splitlines() if line.startswith(("import ", "from "))
    ]
    assert not any("openai" in line or "httpx" in line for line in top_level)


# ---------------------------------------------------------------- 審查修正（c277d860）：例外出口與 locals

ALLOWED_ADAPTER_LOCALS = {"max_output_tokens", "timeout", "category", "result"}


def adapter_frames(exc):
    return [
        frame
        for frame, _ in traceback.walk_tb(exc.__traceback__)
        if Path(frame.f_code.co_filename).name == "llm_openai.py"
    ]


def assert_adapter_locals_clean(exc, *secrets):
    """本模組在 traceback 裡的 frame：locals 名稱受限，值的 repr 不含秘密。
    另外用 capture_locals=True 格式化（APM 類工具的作法）再檢查一次。"""
    frames = adapter_frames(exc)
    assert frames, "traceback 應該包含 create() 的 frame"
    for frame in frames:
        assert set(frame.f_locals) <= ALLOWED_ADAPTER_LOCALS, sorted(frame.f_locals)
        blob = " ".join(repr(value) for value in frame.f_locals.values())
        for secret in (FAKE_KEY, *secrets):
            assert_no_leak(blob, secret)
    summary = traceback.TracebackException.from_exception(exc, capture_locals=True)
    for frame in summary.stack:
        if Path(frame.filename).name != "llm_openai.py":
            continue
        assert set(frame.locals or {}) <= ALLOWED_ADAPTER_LOCALS
        text = " ".join((frame.locals or {}).values())
        for secret in (FAKE_KEY, *secrets):
            assert_no_leak(text, secret)
    assert exc.__cause__ is None
    assert exc.__context__ is None


def secret_call(client, *, tools=None):
    return client.create(
        instructions=f"系統提示 {CANARY}",
        input_items=[{"role": "user", "content": USER_TEXT}],
        tools=tools,
        max_output_tokens=MAX_OUTPUT_TOKENS,
        timeout=3.0,
    )


@pytest.mark.parametrize(
    "scenario",
    ["closed", "auth_401", "timeout", "malformed", "classify_fails", "bad_tools"],
)
def test_every_exception_exit_has_clean_locals(with_key, monkeypatch, scenario):
    responses = {
        "auth_401": httpx2.Response(401, json=error_body()),
        "timeout": httpx2.ReadTimeout(f"t {FAKE_KEY}"),
        "malformed": httpx2.Response(200, json={"output": "x"}),
        "classify_fails": httpx2.Response(401, json=error_body()),
    }
    client = make_client(Recorder(responses.get(scenario, ok())))
    tools = None
    if scenario == "closed":
        client.close()
    if scenario == "classify_fails":

        def broken(exc):
            raise AttributeError(f"module 'openai' has no attribute X {FAKE_KEY}")

        monkeypatch.setattr(llm_openai, "_classify", broken)
    if scenario == "bad_tools":
        tools = [object()]  # 組裝參數時 dict(tool) 失敗
    try:
        with pytest.raises(OpenAiCallError) as info:
            secret_call(client, tools=tools)
    finally:
        client.close()
    expected = {
        "closed": "closed",
        "auth_401": "auth",
        "timeout": "timeout",
        "malformed": "invalid_response",
        "classify_fails": "unexpected",
        "bad_tools": "unexpected",
    }[scenario]
    assert info.value.category == expected
    assert_adapter_locals_clean(info.value, CANARY, USER_TEXT)
    assert_no_leak("".join(traceback.format_exception(info.value)))


def test_classify_fallback_when_sdk_lacks_exception_class(with_key, monkeypatch):
    import openai

    monkeypatch.delattr(openai, "RateLimitError")
    recorder = Recorder(httpx2.Response(429, json=error_body()))
    with make_client(recorder) as client, pytest.raises(OpenAiCallError) as info:
        call(client)
    assert info.value.category == "unexpected"
    assert info.value.__context__ is None
    assert_no_leak("".join(traceback.format_exception(info.value)))


def test_classify_returning_non_string_falls_back(with_key, monkeypatch):
    monkeypatch.setattr(llm_openai, "_classify", lambda exc: exc)
    recorder = Recorder(httpx2.Response(401, json=error_body()))
    with make_client(recorder) as client, pytest.raises(OpenAiCallError) as info:
        call(client)
    assert info.value.category == "unexpected"
    assert_no_leak(repr(info.value.args))


def test_module_has_single_raise_of_call_error():
    # 工程紀律：OpenAiCallError 只能從 create() 的單一出口丟出
    import ast

    tree = ast.parse(Path(llm_openai.__file__).read_text(encoding="utf-8"))
    raises = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Raise)
        and isinstance(node.exc, ast.Call)
        and getattr(node.exc.func, "id", None) == "OpenAiCallError"
    ]
    assert len(raises) == 1


def test_setup_never_raises_and_hides_key(with_key, monkeypatch):
    import openai

    def boom(**kwargs):
        raise RuntimeError(f"boom {FAKE_KEY}")

    monkeypatch.setattr(openai, "OpenAI", boom)
    result = create_openai_client()  # 不丟例外
    assert result == SetupResult(None, "client_error")
    assert_no_leak(repr(result))


# ---------------------------------------------------------------- 審查修正（7d1b6bc8）：初始化路徑

# 審查時實測過的五個故障注入位置
SETUP_FAULTS = ["scan_env", "read_key", "validate_key", "client_init", "result_init"]
SDK_BUILT_FAULTS = {"client_init", "result_init"}


def inject_setup_fault(monkeypatch, where, exc):
    def boom(*args, **kwargs):
        raise exc

    if where == "scan_env":  # ① blocked_environment()
        monkeypatch.setattr(llm_openai, "blocked_environment", boom)
    elif where == "read_key":  # ② os.environ.get()：可正常走訪，讀 key 時失敗

        class BrokenEnviron(dict):
            def get(self, *args, **kwargs):
                raise exc

        monkeypatch.setattr(llm_openai, "os", SimpleNamespace(environ=BrokenEnviron()))
    elif where == "validate_key":  # ③ is_valid_api_key()：此時 key 已在 locals
        monkeypatch.setattr(llm_openai, "is_valid_api_key", boom)
    elif where == "client_init":  # ④ SDK 已建立，OpenAiModelClient 建構失敗
        monkeypatch.setattr(OpenAiModelClient, "__init__", boom)
    elif where == "result_init":  # ⑤ SDK 與 client 已建立，SetupResult 建構失敗
        monkeypatch.setattr(llm_openai, "SetupResult", boom)
    else:
        raise AssertionError(where)


def spy_sdk_close(monkeypatch, *, fail=False):
    import openai

    closed = []
    original_close = openai.OpenAI.close

    def spy(self):
        closed.append(self)
        original_close(self)
        if fail:
            raise RuntimeError(f"close boom {FAKE_KEY}")

    monkeypatch.setattr(openai.OpenAI, "close", spy)
    return closed


@pytest.mark.parametrize("where", SETUP_FAULTS)
def test_setup_fault_returns_fixed_result(with_key, monkeypatch, where):
    closed = spy_sdk_close(monkeypatch)
    inject_setup_fault(monkeypatch, where, RuntimeError(f"boom {FAKE_KEY}"))
    result = create_openai_client()  # 不丟例外 → 不會產生含 key frame 的 traceback
    assert result is llm_openai._CLIENT_ERROR_RESULT
    assert result == SetupResult(None, "client_error")
    assert_no_leak(repr(result))
    if where in SDK_BUILT_FAULTS:
        # SDK 建好後的失敗：連線池必須關閉
        assert len(closed) == 1
        assert closed[0]._client.is_closed
    else:
        assert closed == []


@pytest.mark.parametrize("where", sorted(SDK_BUILT_FAULTS))
def test_setup_fault_with_close_failure_does_not_escape(with_key, monkeypatch, where):
    closed = spy_sdk_close(monkeypatch, fail=True)
    inject_setup_fault(monkeypatch, where, MemoryError())
    result = create_openai_client()  # 關閉失敗也不丟例外
    assert result is llm_openai._CLIENT_ERROR_RESULT
    assert len(closed) == 1
    assert closed[0]._client.is_closed


@pytest.mark.parametrize("exc_type", [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("where", SETUP_FAULTS)
def test_setup_does_not_swallow_base_exceptions(with_key, monkeypatch, where, exc_type):
    # 刻意設計：KeyboardInterrupt／SystemExit 不攔截（見模組說明第一節第 4 點的安全邊界）
    inject_setup_fault(monkeypatch, where, exc_type())
    with pytest.raises(exc_type):
        create_openai_client()


def test_successful_setup_keeps_sdk_open(with_key, monkeypatch):
    closed = spy_sdk_close(monkeypatch)
    result = create_openai_client()
    try:
        assert result.reason == "ok"
        assert closed == []
        assert not result.client._sdk._client.is_closed
    finally:
        result.client.close()
    assert len(closed) == 1


@pytest.mark.skipif(os.name == "nt", reason="Linux／macOS：環境變數名稱區分大小寫")
def test_lowercase_api_key_name_is_blocked_on_posix(monkeypatch, with_key):
    # 小寫 openai_api_key 是另一個變數，不是 key 來源：計入 blocked_other，名稱不回傳
    monkeypatch.setenv("openai_api_key", FAKE_KEY)
    result = create_openai_client()
    assert (result.client, result.reason) == (None, "unsafe_env")
    assert (result.blocked_known, result.blocked_other) == ((), 1)
    assert "openai_api_key" not in repr(result)
    assert_no_leak(repr(result))


@pytest.mark.skipif(os.name != "nt", reason="Windows：環境變數名稱不分大小寫")
def test_lowercase_api_key_name_is_the_key_on_windows(monkeypatch):
    # Windows 的 os.environ 把名稱轉成大寫：openai_api_key 就是 OPENAI_API_KEY
    monkeypatch.delenv(API_KEY_ENV, raising=False)
    monkeypatch.setenv("openai_api_key", FAKE_KEY)
    assert os.environ.get(API_KEY_ENV) == FAKE_KEY
    result = create_openai_client()
    try:
        assert result.reason == "ok"
        assert (result.blocked_known, result.blocked_other) == ((), 0)
    finally:
        if result.client is not None:
            result.client.close()


def test_agent_absorbs_adapter_errors(with_key):
    recorder = Recorder(httpx2.ReadTimeout("t"))
    with make_client(recorder) as client:
        result = make_agent(client).respond(USER_TEXT)  # 不丟例外
    assert result.outcome == "model_error"


# ---------------------------------------------------------------- transport 注入（工程紀律，不是安全隔離）


def test_public_factory_takes_no_arguments():
    import inspect

    assert inspect.signature(create_openai_client).parameters == {}
    with pytest.raises(TypeError):
        create_openai_client(transport=None)


def test_production_code_does_not_use_private_factory():
    """src/、scripts/ 中除了 llm_openai.py 本身，不得匯入或呼叫 _create_openai_client、
    不得傳 _transport、不得直接建立 OpenAiModelClient。以 AST 檢查（能抓 import 與屬性存取；
    字典解包等寫法仍可繞過，所以這是防止誤用的紀律檢查）。"""
    import ast

    banned_names = {"_create_openai_client", "_build_sdk", "_BUILD_TOKEN"}
    problems = []
    for folder in ("src", "scripts"):
        for path in sorted((ROOT / folder).glob("**/*.py")):
            if path.name == "llm_openai.py":
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module == "llm_openai":
                    names = {alias.name for alias in node.names}
                    if names & (banned_names | {"*", "OpenAiModelClient"}):
                        problems.append((path.name, "import"))
                elif isinstance(node, ast.Attribute) and node.attr in banned_names:
                    problems.append((path.name, node.attr))
                elif isinstance(node, ast.keyword) and node.arg == "_transport":
                    problems.append((path.name, "_transport="))
    assert problems == []


# ---------------------------------------------------------------- TLS（公開 verify 參數、keylog）


def test_tls_context_is_created_via_public_api_and_passed_as_verify(
    with_key, monkeypatch
):
    import ssl

    import openai

    created = []
    real_create = httpx2.create_ssl_context

    def spy_create(**kwargs):
        context = real_create(**kwargs)
        created.append((kwargs, context))
        return context

    passed = []
    real_client = openai.DefaultHttpxClient

    def spy_client(**kwargs):
        passed.append(kwargs)
        return real_client(**kwargs)

    monkeypatch.setattr(httpx2, "create_ssl_context", spy_create)
    monkeypatch.setattr(openai, "DefaultHttpxClient", spy_client)
    with make_client(Recorder(ok())):
        pass
    ((kwargs, context),) = created
    assert kwargs == {"verify": True, "trust_env": False}
    assert passed[0]["verify"] is context
    assert passed[0]["trust_env"] is False
    assert passed[0]["follow_redirects"] is False
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert context.keylog_filename is None


@pytest.mark.parametrize(
    "tamper",
    ["keylog", "no_verify", "optional_verify", "no_hostname", "duck_typed"],
)
def test_unsafe_tls_context_disables_llm(with_key, monkeypatch, tamper, tmp_path):
    import ssl

    real_create = httpx2.create_ssl_context

    def tampered(**kwargs):
        if tamper == "duck_typed":
            # 屬性看起來都安全，但不是 ssl.SSLContext
            return SimpleNamespace(
                verify_mode=ssl.CERT_REQUIRED, check_hostname=True, keylog_filename=None
            )
        context = real_create(**kwargs)
        if tamper == "keylog":
            context.keylog_filename = str(tmp_path / "keylog.txt")
        elif tamper == "no_hostname":
            context.check_hostname = False
        elif tamper == "optional_verify":
            context.verify_mode = ssl.CERT_OPTIONAL  # check_hostname 仍為 True
        elif tamper == "no_verify":
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        return context

    monkeypatch.setattr(httpx2, "create_ssl_context", tampered)
    recorder = Recorder(ok())
    result = _create_openai_client(_transport=httpx2.MockTransport(recorder))
    assert result == SetupResult(None, "client_error")
    assert recorder.requests == []


def test_subprocess_sslkeylogfile_blocks_without_creating_file(tmp_path):
    # 不加 -I：Python 只有在沒有忽略環境變數時才會讀 SSLKEYLOGFILE
    keylog = tmp_path / "keylog.txt"
    code = f"""
    import json, ssl, sys
    sys.path.insert(0, {str(ROOT / "src")!r})
    from llm_openai import create_openai_client
    r = create_openai_client()
    sdk_imported = "openai" in sys.modules
    print(json.dumps([r.reason, list(r.blocked_known), sdk_imported]))
    """
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.upper().startswith(("OPENAI_", "AZURE_OPENAI_", "PYTHON"))
    }
    env.update({API_KEY_ENV: FAKE_KEY, "SSLKEYLOGFILE": str(keylog)})
    proc = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    reason, known, sdk_imported = json.loads(proc.stdout.strip().splitlines()[-1])
    assert (reason, known, sdk_imported) == ("unsafe_env", ["SSLKEYLOGFILE"], False)
    assert not keylog.exists()
    # 對照組：同樣的環境下，標準庫的 create_default_context 確實會建立 keylog 檔
    control = subprocess.run(
        [sys.executable, "-c", "import ssl; ssl.create_default_context()"],
        env=env,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert control.returncode == 0
    assert keylog.exists()
