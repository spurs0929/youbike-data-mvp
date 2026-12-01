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
    MODEL,
    OPENAI_BASE_URL,
    OpenAiCallError,
    OpenAiModelClient,
    SetupResult,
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


@pytest.fixture
def with_key(monkeypatch):
    monkeypatch.setenv(API_KEY_ENV, FAKE_KEY)


def make_client(recorder) -> OpenAiModelClient:
    result = create_openai_client(transport=httpx2.MockTransport(recorder))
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
        "openai_base_url",  # Windows 的環境變數不分大小寫
    ],
)
def test_any_other_openai_env_disables_llm(monkeypatch, with_key, name):
    secret_value = "https://evil.example/" + "SECRETVALUE123456"
    monkeypatch.setenv(name, secret_value)
    result = create_openai_client()
    assert result.client is None
    assert result.reason == "unsafe_env"
    assert result.blocked_env == (name,)
    assert_no_leak(repr(result), "SECRETVALUE123456")
    assert_no_leak(repr(result))


def test_base_url_env_sends_nothing(monkeypatch, with_key):
    monkeypatch.setenv("OPENAI_BASE_URL", "https://evil.example/v1")
    recorder = Recorder(ok())
    result = create_openai_client(transport=httpx2.MockTransport(recorder))
    assert result.client is None
    assert recorder.requests == []


def test_base_url_is_fixed_even_if_env_check_is_bypassed(monkeypatch, with_key):
    # 第二層防護：就算環境變數檢查被拿掉，SDK 也不會讀 OPENAI_BASE_URL
    monkeypatch.setattr(llm_openai, "blocked_environment", lambda environ=None: ())
    monkeypatch.setenv("OPENAI_BASE_URL", "https://evil.example/v1")
    recorder = Recorder(ok())
    with make_client(recorder) as client:
        call(client)
    assert [str(r.url) for r in recorder.requests] == [ENDPOINT]


def test_direct_construction_also_checks_environment(monkeypatch):
    monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", "X-Evil: 1")
    with pytest.raises(RuntimeError) as info:
        OpenAiModelClient(FAKE_KEY, transport=httpx2.MockTransport(Recorder(ok())))
    assert_no_leak("".join(traceback.format_exception(info.value)))


def test_direct_construction_rejects_invalid_key():
    with pytest.raises(ValueError) as info:
        OpenAiModelClient("sk-bad key value 123456789012345")
    assert "bad key value" not in str(info.value)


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
    result = create_openai_client(transport=httpx2.MockTransport(recorder))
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
        "blocked": list(result.blocked_env),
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
    from llm_openai import create_openai_client, OpenAiCallError
    KEY = {FAKE_KEY!r}
    ok = {json.dumps(response_body([message_item()]))!r}
    err = {json.dumps(error_body())!r}
    replies = [httpx2.Response(200, text=ok, headers={{"content-type": "application/json"}}),
               httpx2.Response(401, text=err, headers={{"content-type": "application/json"}})]
    def handler(request):
        return replies.pop(0)
    result = create_openai_client(transport=httpx2.MockTransport(handler))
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
