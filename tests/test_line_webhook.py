"""Tests for src/line_webhook.py（LINE-0～LINE-2b）與 app_main 的 webhook 掛載。

不連網、不需要資料庫（站點查詢用 InMemoryStationRepository，事件冪等用 InMemoryLineEventStore）：
- 簽章由測試自己用 HMAC-SHA256＋base64 計算（與 LINE 平台相同的算法），
  再交給 SDK 的 WebhookParser 驗證。
- 回覆以 reply_func 注入假函式；SDK 回覆路徑另以替換 RESTClientObject.request 檢查送出的 HTTP 請求。
"""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
import urllib3
from fastapi import FastAPI
from fastapi.testclient import TestClient
from linebot.v3.messaging import ApiException
from linebot.v3.messaging.rest import RESTClientObject
from linebot.v3.webhooks import FollowEvent

import app_main
import line_webhook
from line_commands import (
    ERROR_TEXT,
    HELP_TEXT,
    PRIVACY_HINT,
    PRIVACY_TEXT,
    UNAVAILABLE_TEXT,
    UNSUPPORTED_TEXT,
    WELCOME_TEXT,
    LineCommandHandler,
)
from line_dispatch import InlineDispatcher
from line_llm import BUSY_TEXT, FAILED_TEXT, QUOTA_TEXT, LineLlm, LlmGate
from line_store import InMemoryLineEventStore, QuotaLimits
from line_webhook import (
    MAX_BODY_BYTES,
    MAX_TEXT_LENGTH,
    REPLY_TIMEOUT_S,
    USER_LOG_ID_LENGTH,
    WEBHOOK_PATH,
    LineConfig,
    create_line_router,
    derive_user_log_key,
    make_sdk_reply,
    read_body_limited,
    read_line_config,
    read_user_hash_key,
    truncate_reply,
    truncate_utf16,
    user_hash,
    user_log_id,
    utf16_length,
)
from llm_agent import OUTCOME_ANSWERED, LlmAgent, ModelResponse
from llm_guard import SAFE_REPLY, new_canary
from rate_limiter import InMemoryRateLimiter
from repository import (
    InMemoryStationRepository,
    RepositoryUnavailableError,
    StationStatus,
)

SECRET = "test-channel-secret-0123456789"
TOKEN = "test-access-token-abcdefghij"
CONFIG = LineConfig(channel_secret=SECRET, channel_access_token=TOKEN)
USER_ID = "U0123456789abcdef0123456789abcdef"
NOW = datetime(2026, 11, 23, 7, 0, tzinfo=timezone.utc)  # 臺灣時間 15:00
SLOT = NOW - timedelta(minutes=5)
USER_HASH_KEY_HEX = "0f" * 32  # 32 bytes，測試專用
USER_HASH_KEY = bytes.fromhex(USER_HASH_KEY_HEX)
REDIS_URL = "unix:///run/redis/redis-server.sock?db=0"  # 測試不會真的連線


def station(station_id, name, lat=25.0330, lng=121.5654, **overrides):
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
    return replace(status, **overrides)


STATIONS = [
    station("500101001", "YouBike2.0_捷運市政府站(3號出口)"),
    station("500101002", "YouBike2.0_市府轉運站", lat=25.0412, lng=121.5654),
]


def sign(body: bytes, secret: str = SECRET) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def base_event(event_type="message", reply_token="reply-token-1", event_id="01EVT1"):
    return {
        "type": event_type,
        "mode": "active",
        "timestamp": 1763870000000,
        "source": {"type": "user", "userId": USER_ID},
        "webhookEventId": event_id,
        "deliveryContext": {"isRedelivery": False},
        "replyToken": reply_token,
    }


def text_event(text, reply_token="reply-token-1", event_id="01EVT1"):
    event = base_event(reply_token=reply_token, event_id=event_id)
    event["message"] = {
        "type": "text",
        "id": "468789577898262530",
        "quoteToken": "quote-token-1",
        "text": text,
    }
    return event


def sticker_event():
    event = base_event(reply_token="reply-token-sticker", event_id="01EVT2")
    event["message"] = {
        "type": "sticker",
        "id": "1501597916",
        "quoteToken": "quote-token-2",
        "stickerId": "52002738",
        "packageId": "11537",
        "stickerResourceType": "ANIMATION",
    }
    return event


def follow_event():
    event = base_event("follow", reply_token="reply-token-follow", event_id="01EVT3")
    event["follow"] = {"isUnblocked": False}
    return event


def payload(*events) -> bytes:
    body = {"destination": "Uxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx", "events": list(events)}
    return json.dumps(body, ensure_ascii=False).encode("utf-8")


class SpyReply:
    def __init__(self, fail_on=()):
        self.calls = []
        self.fail_on = dict(fail_on)  # reply_token -> exception

    def __call__(self, reply_token, text):
        self.calls.append((reply_token, text))
        if reply_token in self.fail_on:
            raise self.fail_on[reply_token]


_DEFAULT_LIMITER = object()


def make_client(
    config=CONFIG,
    reply=None,
    repository=None,
    store=None,
    key=USER_HASH_KEY,
    limiter=_DEFAULT_LIMITER,
    monotonic=None,
    dispatcher=None,
    llm=None,
):
    if repository is None:
        repository = InMemoryStationRepository(STATIONS)
    if store is None:
        store = InMemoryLineEventStore(clock=lambda: NOW)
    if limiter is _DEFAULT_LIMITER:
        limiter = InMemoryRateLimiter(limit=1000)  # 一般測試不受限流影響
    if dispatcher is None:
        # 預設在請求內直接執行背景任務，讓結果在 TestClient 返回前就確定
        dispatcher = InlineDispatcher()
    extra = {} if monotonic is None else {"monotonic": monotonic}
    app = FastAPI()
    app.include_router(
        create_line_router(
            config,
            repository=repository,
            event_store=store,
            user_hash_key=key,
            rate_limiter=limiter,
            reply_func=reply,
            dispatcher=dispatcher,
            llm=llm,
            clock=lambda: NOW,
            **extra,
        )
    )

    @app.get("/health")
    def health():
        return {"status": "ok"}

    return TestClient(app)


def post(client, body: bytes, signature: str | None = "auto", **headers):
    if signature == "auto":
        signature = sign(body)
    if signature is not None:
        headers["X-Line-Signature"] = signature
    headers.setdefault("Content-Type", "application/json")
    return client.post(WEBHOOK_PATH, content=body, headers=headers)


class WebhookModel:
    def __init__(self, *, before_answer=None, answer="請提供附近地標。"):
        self.calls = []
        self.before_answer = before_answer
        self.answer = answer

    def create(self, **kwargs):
        self.calls.append(kwargs["input_items"])
        if self.before_answer is not None:
            self.before_answer()
        return ModelResponse(
            (
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": self.answer}],
                },
            )
        )


def make_line_llm(model, *, gate=None, limits=None, monotonic=time.monotonic):
    return LineLlm(
        LlmAgent(
            model,
            InMemoryStationRepository(STATIONS),
            new_canary(),
            (SECRET, TOKEN),
            monotonic,
        ),
        gate or LlmGate(),
        limits or QuotaLimits(30, 5),
    )


@pytest.mark.parametrize(
    ("text", "source", "expected"),
    [
        ("台大", {"type": "user", "userId": USER_ID}, 1),
        ("陌生站", {"type": "group", "groupId": "C-test", "userId": USER_ID}, 0),
        ("陌生站", {"type": "user"}, 0),
        ("101", {"type": "user", "userId": USER_ID}, 0),
        ("9999", {"type": "user", "userId": USER_ID}, 0),
        ("1" * 33, {"type": "user", "userId": USER_ID}, 0),
        ("市政府", {"type": "user", "userId": USER_ID}, 0),
        ("說明", {"type": "user", "userId": USER_ID}, 0),
        ("隱私", {"type": "user", "userId": USER_ID}, 0),
        ("\0", {"type": "user", "userId": USER_ID}, 0),
        (" " * 201 + "陌生站", {"type": "user", "userId": USER_ID}, 0),
    ],
)
def test_llm_webhook_entry(text, source, expected):
    model = WebhookModel()
    store = InMemoryLineEventStore(clock=lambda: NOW)
    client = make_client(reply=SpyReply(), store=store, llm=make_line_llm(model))
    event = text_event(text)
    event["source"] = source
    assert post(client, payload(event)).status_code == 200
    assert len(model.calls) == sum(store.global_usage.values()) == expected


def test_llm_initial_deadline_includes_deterministic_lookup(caplog):
    now = [0.0]

    class SlowRepository(InMemoryStationRepository):
        def search_by_name(self, keyword, *, limit):
            now[0] = 21.0
            return super().search_by_name(keyword, limit=limit)

    store = InMemoryLineEventStore(clock=lambda: NOW)
    gate = LlmGate()
    spy = SpyReply()
    model = WebhookModel()
    client = make_client(
        repository=SlowRepository([]),
        reply=spy,
        store=store,
        llm=make_line_llm(model, gate=gate, monotonic=lambda: now[0]),
        monotonic=lambda: now[0],
    )
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        assert post(client, payload(text_event("測試查無站名"))).status_code == 200
    assert outcomes(caplog)[0][0] == "answered"
    assert "quota=none llm_skip=deadline" in caplog.text
    assert spy.calls[0][1].startswith("找不到符合")
    assert model.calls == []
    assert store.global_usage == {}


@pytest.mark.parametrize(
    ("mode", "outcome"),
    [
        ("shutdown", "llm_shutdown"),
        ("global", "llm_quota_global"),
        ("user", "llm_quota_user"),
        ("unavailable", "llm_quota_unavailable"),
        ("quota_delay", "llm_failed"),
        ("reply_delay", "reply_expired"),
        ("model_error", "llm_failed"),
        ("unsafe_output", "llm_fallback"),
    ],
)
def test_llm_webhook_failure_paths(mode, outcome, caplog):
    now = [0.0]

    class Store(InMemoryLineEventStore):
        def consume_quota(self, *args):
            if mode == "unavailable":
                raise RepositoryUnavailableError("private quota error")
            result = super().consume_quota(*args)
            if mode == "quota_delay":
                now[0] = 21.0
            return result

    def before_answer():
        assert sum(store.global_usage.values()) == 1
        if mode == "reply_delay":
            now[0] = 51.0
        if mode == "model_error":
            raise RuntimeError("private model error")

    store = Store(clock=lambda: NOW)
    gate = LlmGate()
    if mode == "shutdown":
        gate.close()
    limits = {
        "global": QuotaLimits(0, 0),
        "user": QuotaLimits(5, 0),
    }.get(mode)
    spy = SpyReply()
    model = WebhookModel(
        before_answer=before_answer,
        answer=TOKEN if mode == "unsafe_output" else "請提供附近地標。",
    )
    llm = make_line_llm(model, gate=gate, limits=limits, monotonic=lambda: now[0])
    client = make_client(reply=spy, store=store, llm=llm, monotonic=lambda: now[0])
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        assert post(client, payload(text_event("測試查無站名"))).status_code == 200
    assert outcomes(caplog)[0][0] == outcome
    assert gate.stats().permits == 0
    assert store.status_of("01EVT1") == "done"
    charged = mode in {"quota_delay", "reply_delay", "model_error", "unsafe_output"}
    assert sum(store.global_usage.values()) == int(charged)
    assert len(model.calls) == int(charged and mode != "quota_delay")
    if mode == "reply_delay":
        assert spy.calls == []
    elif mode in {"global", "user"}:
        assert spy.calls[0][1] == QUOTA_TEXT
    elif mode in {"quota_delay", "model_error"}:
        assert spy.calls[0][1] == FAILED_TEXT
    assert "測試查無站名" not in caplog.text
    assert TOKEN not in caplog.text
    assert "private quota error" not in caplog.text
    assert "private model error" not in caplog.text


def test_llm_holds_user_slot_through_reply_and_memory_update():
    model = WebhookModel()
    llm = make_line_llm(model)
    entered = threading.Event()
    release = threading.Event()
    spy = SpyReply()
    store = InMemoryLineEventStore(clock=lambda: NOW)

    def reply(token, text):
        if token == "first":
            entered.set()
            assert release.wait(5)
        spy(token, text)

    client = make_client(reply=reply, llm=llm, store=store)
    with ThreadPoolExecutor(max_workers=1) as executor:
        first = executor.submit(
            post, client, payload(text_event("第一站", "first", "01FIRST"))
        )
        try:
            assert entered.wait(5)
            assert (
                post(
                    client, payload(text_event("第二站", "second", "01SECOND"))
                ).status_code
                == 200
            )
            assert spy.calls == [("second", BUSY_TEXT)]
            assert sum(store.global_usage.values()) == 1
        finally:
            release.set()
        assert first.result(timeout=5).status_code == 200
    assert (
        post(client, payload(text_event("第三站", "third", "01THIRD"))).status_code
        == 200
    )
    assert model.calls[1][0] == {"role": "user", "content": "第一站"}
    assert model.calls[1][1] == {"role": "assistant", "content": "請提供附近地標。"}


def test_llm_shutdown_during_model_call_rejects_followup_call(caplog):
    gate = LlmGate()

    class ToolModel(WebhookModel):
        def create(self, **kwargs):
            self.calls.append(kwargs["input_items"])
            assert gate.stats().active_calls == 1
            gate.close()
            assert gate.wait_calls(0) == 1
            return ModelResponse(
                (
                    {
                        "type": "function_call",
                        "call_id": "call_1",
                        "name": "search_stations",
                        "arguments": '{"keyword":"市政府"}',
                    },
                )
            )

    model = ToolModel()
    spy = SpyReply()
    client = make_client(reply=spy, llm=make_line_llm(model, gate=gate))
    with caplog.at_level(logging.INFO):
        assert post(client, payload(text_event("陌生站"))).status_code == 200
    assert len(model.calls) == 1
    assert spy.calls == [("reply-token-1", FAILED_TEXT)]
    assert "error_type=LlmShuttingDown" in caplog.text
    assert gate.stats().active_calls == gate.stats().permits == 0


def test_llm_fallback_when_output_contains_current_user_hash(caplog):
    hashed = user_hash(USER_ID, USER_HASH_KEY)
    # 分段避開通用連續 hex 樣式，確保實際依目前事件的 user_hash 比對。
    answer = " ".join(hashed[index : index + 8] for index in range(0, len(hashed), 8))
    model = WebhookModel(answer=answer)
    spy = SpyReply()
    client = make_client(reply=spy, llm=make_line_llm(model))
    with caplog.at_level(logging.INFO):
        assert post(client, payload(text_event("陌生站"))).status_code == 200
    assert len(model.calls) == 1
    assert spy.calls == [("reply-token-1", SAFE_REPLY)]
    assert outcomes(caplog) == [("llm_fallback", "sent", "01EVT1")]
    assert answer not in caplog.text


@pytest.mark.parametrize("first_result", ["reply_failed", "expired", "fallback"])
def test_llm_pii_masking_and_unsent_or_fallback_memory(
    first_result, monkeypatch, caplog
):
    now = [0.0]
    results = []
    respond = LlmAgent.respond

    def respond_then_expire(agent, *args):
        result = respond(agent, *args)
        results.append(result.outcome)
        if first_result == "expired" and len(results) == 1:
            now[0] = 51.0
        return result

    monkeypatch.setattr(LlmAgent, "respond", respond_then_expire)

    spy = SpyReply(
        fail_on=[("first", RuntimeError("reply failure"))]
        if first_result == "reply_failed"
        else []
    )
    model = WebhookModel(
        answer=SECRET if first_result == "fallback" else "請提供附近地標。",
    )
    llm = make_line_llm(model, monotonic=lambda: now[0])
    store = InMemoryLineEventStore(clock=lambda: NOW)
    client = make_client(reply=spy, llm=llm, store=store, monotonic=lambda: now[0])
    first = text_event("陌生站 visitor@example.org", "first", "01FIRST")
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        assert post(client, payload(first)).status_code == 200
    if first_result == "expired":
        assert results == [OUTCOME_ANSWERED]
        assert outcomes(caplog) == [("reply_expired", "none", "01FIRST")]
        assert spy.calls == []
        assert sum(store.global_usage.values()) == 1
    sent = json.dumps(model.calls[0], ensure_ascii=False)
    assert "[email]" in sent
    assert "visitor@example.org" not in sent
    assert USER_ID not in sent
    assert all(SECRET not in message for _, message in spy.calls)

    model.answer = "請提供附近地標。"
    assert (
        post(client, payload(text_event("第二站", "second", "01SECOND"))).status_code
        == 200
    )
    assert model.calls[1] == [{"role": "user", "content": "第二站"}]


# ================================================================ 簽章驗證


def test_valid_signature_text_message_replies_once():
    spy = SpyReply()
    response = post(make_client(reply=spy), payload(text_event("說明")))
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert spy.calls == [("reply-token-1", HELP_TEXT)]


@pytest.mark.parametrize(
    "signature",
    [
        "invalid",
        "",
        sign(payload(text_event("你好")), secret="another-secret"),
        sign(payload(text_event("被竄改前")), secret=SECRET),
    ],
    ids=["garbage", "empty", "wrong-secret", "tampered-body"],
)
def test_invalid_signature_is_rejected_without_processing(signature):
    spy = SpyReply()
    response = post(make_client(reply=spy), payload(text_event("你好")), signature)
    assert response.status_code == 400
    assert spy.calls == []


def test_missing_signature_header_is_rejected():
    spy = SpyReply()
    response = post(make_client(reply=spy), payload(text_event("你好")), None)
    assert response.status_code == 400
    assert response.json() == {"detail": "缺少簽章"}
    assert spy.calls == []


def test_verify_request_with_no_events_returns_200():
    # LINE 後台按「Verify」時送出 events 為空陣列的請求（簽章正確）
    spy = SpyReply()
    response = post(make_client(reply=spy), payload())
    assert response.status_code == 200
    assert spy.calls == []


# ================================================================ fail closed


@pytest.mark.parametrize(
    "environ",
    [
        {},
        {"LINE_CHANNEL_SECRET": SECRET},
        {"LINE_CHANNEL_ACCESS_TOKEN": TOKEN},
        {"LINE_CHANNEL_SECRET": "  ", "LINE_CHANNEL_ACCESS_TOKEN": TOKEN},
        {"LINE_CHANNEL_SECRET": SECRET, "LINE_CHANNEL_ACCESS_TOKEN": ""},
    ],
)
def test_missing_or_blank_keys_give_no_config(environ):
    assert read_line_config(environ) is None


def test_keys_are_read_and_stripped():
    config = read_line_config(
        {"LINE_CHANNEL_SECRET": f" {SECRET}\n", "LINE_CHANNEL_ACCESS_TOKEN": TOKEN}
    )
    assert config == CONFIG


@pytest.mark.parametrize("secret,token", [("", TOKEN), (SECRET, "")])
def test_line_config_rejects_empty_keys(secret, token):
    with pytest.raises(ValueError):
        LineConfig(channel_secret=secret, channel_access_token=token)


def test_line_config_repr_hides_keys():
    assert SECRET not in repr(CONFIG) and TOKEN not in repr(CONFIG)


@pytest.mark.parametrize("secret_used_by_attacker", ["", SECRET])
def test_unconfigured_webhook_fails_closed(secret_used_by_attacker):
    # 金鑰未設定：即使簽章用空字串 secret（或任何 secret）計算，也一律 503、不處理事件
    spy = SpyReply()
    client = make_client(config=None, reply=spy)
    body = payload(text_event("你好"))
    response = post(client, body, sign(body, secret=secret_used_by_attacker))
    assert response.status_code == 503
    assert spy.calls == []


# ================================================================ 事件處理


def location_event(lat=25.0331, lng=121.5655, reply_token="rt-loc"):
    event = base_event(reply_token=reply_token, event_id="01EVTL")
    event["message"] = {
        "type": "location",
        "id": "325708",
        "title": "我的位置",
        "address": "臺北市信義區市府路",
        "latitude": lat,
        "longitude": lng,
    }
    return event


def image_event():
    event = base_event(reply_token="rt-image", event_id="01EVTI")
    event["message"] = {
        "type": "image",
        "id": "354718705033693859",
        "quoteToken": "quote-token-3",
        "contentProvider": {"type": "line"},
    }
    return event


def test_unknown_and_unfollow_events_are_skipped():
    unknown = base_event("brand_new_event_type", reply_token="reply-token-x")
    unfollow = base_event("unfollow", event_id="01UNFOLLOW")
    del unfollow["replyToken"]  # LINE 的 unfollow 事件沒有 reply token
    spy = SpyReply()
    body = payload(unknown, unfollow)
    response = post(make_client(reply=spy), body)
    assert response.status_code == 200
    assert spy.calls == []


def test_follow_replies_welcome_with_privacy_notice_without_query_or_llm(caplog):
    # T1（設計 v1.4 8.5 第 4 點）：加好友回歡迎訊息＋隱私說明；不查詢、不限流、不呼叫模型、不扣額度
    spy = SpyReply()
    repository = RecordingRepository()
    store = InMemoryLineEventStore(clock=lambda: NOW)
    limiter = InMemoryRateLimiter(limit=1000)
    model = WebhookModel()
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        response = post(
            make_client(
                reply=spy,
                repository=repository,
                store=store,
                limiter=limiter,
                llm=make_line_llm(model),
            ),
            payload(follow_event()),
        )
    assert response.status_code == 200
    assert spy.calls == [("reply-token-follow", WELCOME_TEXT)]
    assert repository.queries == 0
    assert limiter.hits == 0
    assert model.calls == []
    assert store.status_of("01EVT3") == "done"
    assert store.global_usage == {}
    assert outcomes(caplog) == [("welcomed", "sent", "01EVT3")]


def test_unblock_follow_also_gets_welcome():
    # 解除封鎖也是 follow 事件（follow.isUnblocked = true），同樣回歡迎訊息
    event = follow_event()
    event["follow"] = {"isUnblocked": True}
    spy = SpyReply()
    post(make_client(reply=spy), payload(event))
    assert spy.calls == [("reply-token-follow", WELCOME_TEXT)]


def test_follow_without_reply_token_is_ignored(caplog):
    # SDK 把缺少 replyToken 的 follow 解析成 UnknownEvent，走一般的略過路徑
    event = follow_event()
    del event["replyToken"]
    spy = SpyReply()
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        post(make_client(reply=spy), payload(event))
    assert spy.calls == []
    assert outcomes(caplog) == [("ignored", "none", "01EVT3")]
    # 直接給 FollowEvent（略過 SDK 驗證）且 reply token 為空：也不產生回覆文字
    follow = FollowEvent.construct(type="follow", reply_token=None)
    handler = LineCommandHandler(RecordingRepository())
    assert line_webhook.compose_reply(follow, handler) == (None, "ignored")


@pytest.mark.parametrize("text", ["隱私", " 隱私說明 ", "隱私權", "PRIVACY", "privacy"])
def test_privacy_command_replies_notice_without_llm(text):
    # 「隱私」是固定指令：不查詢站名、不呼叫模型（不會因為站名查無而進 AI 查詢）
    spy = SpyReply()
    repository = RecordingRepository()
    store = InMemoryLineEventStore(clock=lambda: NOW)
    model = WebhookModel()
    post(
        make_client(
            reply=spy,
            repository=repository,
            store=store,
            llm=make_line_llm(model),
        ),
        payload(text_event(text)),
    )
    assert spy.calls == [("reply-token-1", PRIVACY_TEXT)]
    assert repository.queries == 0
    assert model.calls == []
    assert store.global_usage == {}


def test_help_reply_points_to_privacy_without_llm():
    spy = SpyReply()
    store = InMemoryLineEventStore(clock=lambda: NOW)
    model = WebhookModel()
    post(
        make_client(reply=spy, store=store, llm=make_line_llm(model)),
        payload(text_event("說明")),
    )
    assert spy.calls == [("reply-token-1", HELP_TEXT)]
    assert HELP_TEXT.endswith(PRIVACY_HINT)
    assert model.calls == []


def test_sticker_and_image_get_unsupported_notice():
    spy = SpyReply()
    response = post(make_client(reply=spy), payload(sticker_event(), image_event()))
    assert response.status_code == 200
    assert spy.calls == [
        ("reply-token-sticker", UNSUPPORTED_TEXT),
        ("rt-image", UNSUPPORTED_TEXT),
    ]


def test_station_name_search_replies_with_status():
    spy = SpyReply()
    post(make_client(reply=spy), payload(text_event("市政府")))
    ((token, text),) = spy.calls
    assert token == "reply-token-1"
    assert "捷運市政府站(3號出口)（信義區）" in text
    assert "可借 5 台｜可還 15 位" in text
    assert "資料時間 14:54" in text


def test_location_message_replies_with_nearby_stations():
    spy = SpyReply()
    post(make_client(reply=spy), payload(location_event()))
    ((token, text),) = spy.calls
    assert token == "rt-loc"
    assert text.startswith("附近 500 公尺內的站點")
    assert "捷運市政府站(3號出口)" in text
    assert "市府轉運站" not in text  # 約 900 公尺，超出半徑


def test_multiple_events_reply_to_each_in_order():
    spy = SpyReply()
    body = payload(
        text_event("說明", reply_token="rt-a", event_id="E1"),
        sticker_event(),
        location_event(reply_token="rt-b"),
    )
    response = post(make_client(reply=spy), body)
    assert response.status_code == 200
    assert [token for token, _ in spy.calls] == ["rt-a", "reply-token-sticker", "rt-b"]
    assert spy.calls[0][1] == HELP_TEXT


class BrokenRepository:
    def __init__(self, exc):
        self.exc = exc

    def get_station(self, station_id):
        raise self.exc

    def search_by_name(self, keyword, limit=10):
        raise self.exc

    def find_nearby(self, latitude, longitude, radius_m=500.0, limit=10):
        raise self.exc


@pytest.mark.parametrize(
    "exc,expected",
    [
        (RepositoryUnavailableError("db down"), UNAVAILABLE_TEXT),
        (RuntimeError("bug with secret detail"), ERROR_TEXT),
    ],
)
def test_repository_errors_reply_fixed_text_and_return_200(exc, expected, caplog):
    spy = SpyReply()
    client = make_client(reply=spy, repository=BrokenRepository(exc))
    with caplog.at_level(logging.INFO):
        response = post(client, payload(text_event("市政府"), location_event()))
    assert response.status_code == 200
    assert [text for _, text in spy.calls] == [expected, expected]
    assert "secret detail" not in caplog.text and "db down" not in caplog.text


def test_reply_failure_is_logged_and_still_returns_200(caplog):
    spy = SpyReply(
        fail_on={
            "rt-a": ApiException(status=400, reason="Bad Request"),
            "rt-b": RuntimeError("network down"),
        }
    )
    body = payload(
        text_event("一", reply_token="rt-a", event_id="E1"),
        text_event("二", reply_token="rt-b", event_id="E2"),
        text_event("三", reply_token="rt-c", event_id="E3"),
    )
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        response = post(make_client(reply=spy), body)
    assert response.status_code == 200
    assert [token for token, _ in spy.calls] == ["rt-a", "rt-b", "rt-c"]
    assert "ApiException，status=400" in caplog.text
    assert "RuntimeError" in caplog.text
    assert "事件 3 筆，交給背景處理 3 筆" in caplog.text


def test_reply_text_is_truncated_to_line_limit():
    assert truncate_reply("長" * (MAX_TEXT_LENGTH + 10)) == "長" * MAX_TEXT_LENGTH
    # 站名極長時，整段回覆仍不超過 LINE 上限
    long_names = [station(f"9{i}", "市" + "長" * 1500) for i in range(5)]
    spy = SpyReply()
    post(
        make_client(reply=spy, repository=InMemoryStationRepository(long_names)),
        payload(text_event("市")),
    )
    ((_, text),) = spy.calls
    assert len(text) == MAX_TEXT_LENGTH


# ================================================================ 文字長度（UTF-16）

APPLE = "\U0001f34e"  # 🍎：BMP 以外的字元，UTF-16 為 2 個 code unit


def test_utf16_length_counts_astral_characters_as_two():
    assert utf16_length("abc") == 3
    assert utf16_length("臺北") == 2
    assert utf16_length(APPLE) == 2
    assert utf16_length("a" + APPLE + "中") == 4
    assert utf16_length(APPLE) == len(APPLE.encode("utf-16-le")) // 2


@pytest.mark.parametrize(
    "text,limit,expected",
    [
        ("a" * 5, 5, "a" * 5),  # 剛好等於上限：不截斷
        ("a" * 6, 5, "a" * 5),
        ("abcd" + APPLE, 5, "abcd"),  # 只剩 1 個 code unit：emoji 整個捨棄，不切成半個
        ("abc" + APPLE, 5, "abc" + APPLE),  # 剛好放得下
        ("中" + APPLE + "a" + APPLE, 5, "中" + APPLE + "a"),
        ("", 5, ""),
    ],
)
def test_truncate_utf16_boundaries(text, limit, expected):
    result = truncate_utf16(text, limit)
    assert result == expected
    assert utf16_length(result) <= limit
    # 結果仍是合法的 UTF-16（沒有落單的 surrogate）
    result.encode("utf-16-le")


def test_truncate_reply_counts_utf16_units():
    # 以字元數截斷時，5,000 個 emoji 會是 10,000 個 code unit，LINE 回 400
    result = truncate_reply(APPLE * MAX_TEXT_LENGTH)
    assert result == APPLE * (MAX_TEXT_LENGTH // 2)
    assert utf16_length(result) == MAX_TEXT_LENGTH


def test_reply_with_emoji_station_names_stays_within_line_limit():
    # 站名來自外部開放資料，可能含 emoji；整段回覆以 UTF-16 計算仍不超過上限，也不切開 emoji
    names = [station(f"9{i}", "市" + APPLE * 800) for i in range(5)]
    spy = SpyReply()
    post(
        make_client(reply=spy, repository=InMemoryStationRepository(names)),
        payload(text_event("市")),
    )
    ((_, text),) = spy.calls
    assert MAX_TEXT_LENGTH - 1 <= utf16_length(text) <= MAX_TEXT_LENGTH
    text.encode("utf-16-le")  # 沒有落單的 surrogate


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"\xff\xfe\x00broken",
        b'{"destination": "U"}',
        b'{"destination": "U", "events": 1}',
        b'{"destination": "U", "events": ["x"]}',
        b"[]",
    ],
    ids=["not-json", "not-utf8", "no-events", "events-int", "event-str", "array"],
)
def test_malformed_body_with_valid_signature_is_400(body):
    spy = SpyReply()
    response = post(make_client(reply=spy), body)
    assert response.status_code == 400
    assert spy.calls == []


def test_oversized_body_is_rejected_before_parsing():
    spy = SpyReply()
    body = payload(text_event("x" * (MAX_BODY_BYTES + 1)))
    response = post(make_client(reply=spy), body)
    assert response.status_code == 413
    assert spy.calls == []


def chunks_of(body: bytes, size: int = 64 * 1024):
    # 以產生器送出時，httpx 用 chunked 傳送，不帶 Content-Length
    for start in range(0, len(body), size):
        yield body[start : start + size]


def test_oversized_chunked_body_without_content_length_is_413():
    spy = SpyReply()
    body = payload(text_event("x" * (MAX_BODY_BYTES + 1)))
    response = make_client(reply=spy).post(
        WEBHOOK_PATH,
        content=chunks_of(body),
        headers={"X-Line-Signature": sign(body), "Content-Type": "application/json"},
    )
    assert response.status_code == 413
    assert spy.calls == []


def test_chunked_body_within_limit_is_processed():
    spy = SpyReply()
    body = payload(text_event("說明"))
    response = make_client(reply=spy).post(
        WEBHOOK_PATH,
        content=chunks_of(body, size=7),
        headers={"X-Line-Signature": sign(body), "Content-Type": "application/json"},
    )
    assert response.status_code == 200
    assert spy.calls == [("reply-token-1", HELP_TEXT)]


def test_webhook_never_reads_whole_body_at_once(monkeypatch):
    # 端點必須經 read_body_limited 邊讀邊檢查，不能呼叫 request.body() 一次讀完
    from starlette.requests import Request

    async def forbidden_body(self):
        raise AssertionError("request.body() must not be used")

    monkeypatch.setattr(Request, "body", forbidden_body)
    spy = SpyReply()
    response = post(make_client(reply=spy), payload(text_event("說明")))
    assert response.status_code == 200
    assert spy.calls == [("reply-token-1", HELP_TEXT)]


def test_read_body_limited_stops_reading_once_over_limit():
    consumed = []

    class FakeRequest:
        async def stream(self):
            for index in range(100):
                consumed.append(index)
                yield b"x" * 10

    async def run(limit):
        return await read_body_limited(FakeRequest(), limit)

    assert asyncio.run(run(25)) is None
    assert len(consumed) == 3  # 第 3 塊累計 30 > 25 就停，不讀完 100 塊
    consumed.clear()
    assert asyncio.run(run(1000)) == b"x" * 1000
    assert len(consumed) == 100


def test_read_body_limited_rejects_single_oversized_chunk_without_copying(monkeypatch):
    # 單一一塊就超過上限：要在併入 body 之前拒絕，不能先把整塊複製進去
    import line_webhook

    class FakeRequest:
        async def stream(self):
            yield b"x" * 10
            yield b"y" * 100

    sizes = []

    class SpyBytearray(bytearray):
        def __iadd__(self, other):
            result = super().__iadd__(other)
            sizes.append(len(self))
            return result

    monkeypatch.setattr(line_webhook, "bytearray", SpyBytearray, raising=False)
    assert asyncio.run(read_body_limited(FakeRequest(), 50)) is None
    assert sizes == [10]  # 只併入第 1 塊；100 bytes 那塊沒有被複製進 body


def test_read_body_limited_accepts_exactly_limit():
    class FakeRequest:
        async def stream(self):
            yield b"x" * 20
            yield b"y" * 5

    assert asyncio.run(read_body_limited(FakeRequest(), 25)) == b"x" * 20 + b"y" * 5


# ================================================================ 冪等與事件狀態（LINE-2b）


class RecordingRepository(InMemoryStationRepository):
    """記錄是否被查詢過。"""

    def __init__(self, stations=STATIONS):
        super().__init__(stations)
        self.queries = 0

    def search_by_name(self, keyword, limit=10):
        self.queries += 1
        return super().search_by_name(keyword, limit)


class CountingDispatcher(InlineDispatcher):
    """與 InlineDispatcher 相同，另外記錄 submit 次數；full=True 時一律拒絕（模擬滿載）。"""

    def __init__(self, full=False):
        super().__init__()
        self.full = full
        self.submitted = 0

    def submit(self, task, on_cancel=None):
        self.submitted += 1
        if self.full:
            return False
        return super().submit(task, on_cancel)


class CancellingDispatcher:
    """模擬排隊中被取消（服務關閉）：不執行任務，只呼叫取消通知。"""

    def submit(self, task, on_cancel=None):
        if on_cancel is not None:
            on_cancel()
        return True

    def shutdown(self):
        pass


class SequenceClock:
    """依序回傳給定的值，用完後一直回傳最後一個（可控制的 monotonic）。"""

    def __init__(self, *values):
        self.values = list(values)
        self.calls = 0

    def __call__(self):
        value = self.values[min(self.calls, len(self.values) - 1)]
        self.calls += 1
        return value


class BrokenStore(InMemoryLineEventStore):
    """指定的方法丟出例外或回傳固定值。"""

    def __init__(self, record=None, mark_processing=None, finish=None):
        super().__init__(clock=lambda: NOW)
        self.behaviour = {
            "record": record,
            "mark_processing": mark_processing,
            "finish": finish,
        }
        self.accessed = []  # 依序記錄被呼叫的方法名稱（用來確認「不再存取資料庫」）

    def _apply(self, name, original, *args):
        self.accessed.append(name)
        value = self.behaviour[name]
        if isinstance(value, BaseException):
            raise value
        if value is not None:
            return value
        return original(*args)

    def record(self, *args):
        return self._apply("record", super().record, *args)

    def mark_processing(self, *args):
        return self._apply("mark_processing", super().mark_processing, *args)

    def finish(self, *args):
        return self._apply("finish", super().finish, *args)


def test_new_event_is_recorded_with_hashed_user_and_marked_done():
    store = InMemoryLineEventStore(clock=lambda: NOW)
    event = text_event("說明", event_id="01HASHED")
    event["deliveryContext"] = {"isRedelivery": True}
    post(make_client(reply=SpyReply(), store=store), payload(event))
    row = store.events["01HASHED"]
    assert row["status"] == "done"
    assert row["event_type"] == "message"
    assert row["is_redelivery"] is True
    assert row["user_hash"] == user_hash(USER_ID, USER_HASH_KEY)
    assert len(row["user_hash"]) == 64
    assert USER_ID not in str(store.events)


def test_redelivered_event_is_not_processed_again():
    spy = SpyReply()
    repository = RecordingRepository()
    store = InMemoryLineEventStore(clock=lambda: NOW)
    client = make_client(reply=spy, repository=repository, store=store)
    first = text_event("市政府", reply_token="rt-first", event_id="01DUP")
    again = text_event("市政府", reply_token="rt-again", event_id="01DUP")
    again["deliveryContext"] = {"isRedelivery": True}
    assert post(client, payload(first)).status_code == 200
    assert post(client, payload(again)).status_code == 200
    assert [token for token, _ in spy.calls] == ["rt-first"]
    assert repository.queries == 1
    assert store.status_of("01DUP") == "done"
    assert store.events["01DUP"]["is_redelivery"] is False  # 原資料不變


def test_duplicate_event_id_in_one_request_replies_once(caplog):
    spy = SpyReply()
    body = payload(
        text_event("說明", reply_token="rt-a", event_id="01SAME"),
        text_event("說明", reply_token="rt-b", event_id="01SAME"),
    )
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        response = post(make_client(reply=spy), body)
    assert response.status_code == 200
    assert spy.calls == [("rt-a", HELP_TEXT)]
    assert outcomes(caplog) == [
        ("answered", "sent", "01SAME"),
        ("duplicate", "none", "01SAME"),
    ]
    assert "事件 2 筆，交給背景處理 1 筆" in caplog.text


def test_skipped_events_are_recorded_as_done():
    store = InMemoryLineEventStore(clock=lambda: NOW)
    unknown = base_event("brand_new_event_type_" + "x" * 20, event_id="01UNKNOWN")
    post(make_client(reply=SpyReply(), store=store), payload(follow_event(), unknown))
    assert store.status_of("01EVT3") == "done"
    assert store.events["01EVT3"]["event_type"] == "follow"
    assert store.status_of("01UNKNOWN") == "done"
    # 超過欄位上限（32）的事件類型截斷後存入，不讓 CHECK 擋下整個事件
    assert store.events["01UNKNOWN"]["event_type"] == (
        "brand_new_event_type_" + "x" * 11
    )


def test_reply_failure_still_marks_done_and_redelivery_is_skipped():
    spy = SpyReply(fail_on={"rt-a": ApiException(status=500)})
    store = InMemoryLineEventStore(clock=lambda: NOW)
    client = make_client(reply=spy, store=store)
    body = payload(text_event("說明", reply_token="rt-a", event_id="01FAILREPLY"))
    assert post(client, body).status_code == 200
    assert store.status_of("01FAILREPLY") == "done"  # reply token 已用過，重試沒有意義
    assert post(client, body).status_code == 200
    assert len(spy.calls) == 1


def test_unexpected_processing_error_marks_failed(monkeypatch, caplog):
    def boom(event, handler):
        raise RuntimeError("bug with secret detail")

    monkeypatch.setattr(line_webhook, "_compose_reply", boom)
    spy = SpyReply()
    store = InMemoryLineEventStore(clock=lambda: NOW)
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        response = post(
            make_client(reply=spy, store=store),
            payload(text_event("說明", event_id="01BOOM")),
        )
    assert response.status_code == 200
    assert spy.calls == []
    assert store.status_of("01BOOM") == "failed"
    assert "RuntimeError" in caplog.text and "secret detail" not in caplog.text


@pytest.mark.parametrize("method", ["record", "mark_processing"])
@pytest.mark.parametrize(
    "exc,outcome",
    [
        (RepositoryUnavailableError("db down"), "store_unavailable"),
        (RuntimeError('relation "line_webhook_events" does not exist'), "store_error"),
    ],
)
def test_store_errors_fail_closed_without_dispatch_reply_or_query(
    method, outcome, exc, caplog
):
    # F-1：冪等寫入失敗 → 不交給分派器、不呼叫 Reply API、不查詢；同批後面的事件不存取資料庫
    spy = SpyReply()
    repository = RecordingRepository()
    store = BrokenStore(**{method: exc})
    dispatcher = CountingDispatcher()
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        response = post(
            make_client(
                reply=spy, repository=repository, store=store, dispatcher=dispatcher
            ),
            payload(
                text_event("市政府"),
                text_event("說明", reply_token="rt-2", event_id="E2"),
                follow_event(),
            ),
        )
    assert response.status_code == 200
    assert dispatcher.submitted == 0
    assert spy.calls == []
    assert repository.queries == 0
    # 只有第一個事件存取資料庫（失敗那一步為止）
    assert store.accessed == (["record"] if method == "record" else ["record", method])
    assert [o[:2] for o in outcomes(caplog)] == [(outcome, "none")] * 3
    message = {"record": "事件紀錄寫入失敗", "mark_processing": "事件狀態更新失敗"}[
        method
    ]
    assert f"{message}（{method}，{type(exc).__name__}）" in caplog.text
    assert "db down" not in caplog.text and "does not exist" not in caplog.text


def test_state_conflict_on_processing_skips_without_reply(caplog):
    spy = SpyReply()
    store = BrokenStore(mark_processing=False)
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        post(make_client(reply=spy, store=store), payload(text_event("說明")))
    assert spy.calls == []
    assert "event_state_conflict，event=01EVT1，目標 processing" in caplog.text


@pytest.mark.parametrize(
    "finish,log_text",
    [
        (
            RepositoryUnavailableError("db down"),
            "事件狀態寫入失敗（RepositoryUnavailableError，event=01EVT1）",
        ),
        (False, "event_state_conflict，event=01EVT1，目標 done"),
    ],
)
def test_finish_problems_do_not_affect_the_reply(finish, log_text, caplog):
    spy = SpyReply()
    store = BrokenStore(finish=finish)
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        response = post(
            make_client(reply=spy, store=store), payload(text_event("說明"))
        )
    assert response.status_code == 200
    assert spy.calls == [("reply-token-1", HELP_TEXT)]
    assert log_text in caplog.text
    assert store.status_of("01EVT1") == "processing"  # 由清理工作 5 分鐘後改為 failed


def test_overlong_event_id_is_skipped(caplog):
    spy = SpyReply()
    store = InMemoryLineEventStore(clock=lambda: NOW)
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        post(
            make_client(reply=spy, store=store),
            payload(text_event("說明", event_id="E" * 65)),
        )
    assert spy.calls == []
    assert store.events == {}
    assert "沒有可用的 webhookEventId" in caplog.text


def test_event_id_of_64_characters_is_accepted():
    spy = SpyReply()
    post(make_client(reply=spy), payload(text_event("說明", event_id="E" * 64)))
    assert spy.calls == [("reply-token-1", HELP_TEXT)]


def test_missing_user_hash_key_fails_closed():
    spy = SpyReply()
    store = InMemoryLineEventStore(clock=lambda: NOW)
    response = post(
        make_client(reply=spy, store=store, key=None), payload(text_event("說明"))
    )
    assert response.status_code == 503
    assert spy.calls == [] and store.events == {}


@pytest.mark.parametrize(
    "value",
    [None, "", "   ", "zz" * 32, "0f" * 31, "0f" * 31 + "0"],
    ids=["unset", "empty", "blank", "not-hex", "31-bytes", "odd-length"],
)
def test_invalid_user_hash_key_gives_none(value):
    environ = {} if value is None else {"YOUBIKE_USER_HMAC_KEY": value}
    assert read_user_hash_key(environ) is None


def test_user_hash_key_is_read_and_stripped():
    assert read_user_hash_key({"YOUBIKE_USER_HMAC_KEY": f" {USER_HASH_KEY_HEX}\n"}) == (
        USER_HASH_KEY
    )
    assert read_user_hash_key({"YOUBIKE_USER_HMAC_KEY": "AB" * 40}) == bytes.fromhex(
        "ab" * 40
    )


def test_user_hash_is_full_keyed_hmac_and_unrelated_to_log_id():
    value = user_hash(USER_ID, USER_HASH_KEY)
    assert value == user_hash(USER_ID, USER_HASH_KEY)
    assert len(value) == 64 and all(c in "0123456789abcdef" for c in value)
    assert value != user_hash(USER_ID, bytes.fromhex("1e" * 32))
    assert value != hashlib.sha256(USER_ID.encode()).hexdigest()
    # 日誌代碼用不同金鑰：16 碼不是資料庫 64 碼的前綴
    assert not value.startswith(user_log_id(USER_ID, derive_user_log_key(SECRET)))
    assert (
        user_hash(None, USER_HASH_KEY) is None and user_hash("", USER_HASH_KEY) is None
    )


def test_logs_never_contain_user_hash(caplog):
    with caplog.at_level(logging.DEBUG):
        post(make_client(reply=SpyReply()), payload(text_event("說明")))
    assert user_hash(USER_ID, USER_HASH_KEY) not in caplog.text


# ================================================================ 限流（LINE-2c）


class Ticker:
    """可控制的 monotonic 時鐘（測試日誌節流）。"""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _texts(n, start=0):
    return [
        text_event("說明", reply_token=f"rt-{i}", event_id=f"01RL{i:04d}")
        for i in range(start, start + n)
    ]


def test_rate_limit_allows_up_to_limit_then_replies_once_then_stays_silent():
    spy = SpyReply()
    repository = RecordingRepository()
    store = InMemoryLineEventStore(clock=lambda: NOW)
    limiter = InMemoryRateLimiter(limit=3)
    client = make_client(reply=spy, repository=repository, store=store, limiter=limiter)
    events = [
        text_event("市政府", reply_token=f"rt-{i}", event_id=f"01RL{i:04d}")
        for i in range(6)
    ]
    for event in events:
        assert post(client, payload(event)).status_code == 200
    replies = [text for _, text in spy.calls]
    assert len(replies) == 4  # 3 則正常回覆＋第 4 則「太頻繁」；第 5、6 則不回覆
    assert replies[3] == line_webhook.RATE_LIMITED_TEXT
    assert line_webhook.RATE_LIMITED_TEXT not in replies[:3]
    assert repository.queries == 3  # 被限流的訊息不查詢
    assert {store.status_of(f"01RL{i:04d}") for i in range(6)} == {"done"}


def test_rate_limit_counts_only_new_message_events():
    limiter = InMemoryRateLimiter(limit=1000)
    client = make_client(reply=SpyReply(), limiter=limiter)
    first = text_event("說明", event_id="01ONCE")
    post(client, payload(first, follow_event(), base_event("brand_new")))
    post(client, payload(first))  # LINE 重送：冪等先擋下，不計入限流
    assert limiter.hits == 1


def test_rate_limiter_unavailable_fails_closed_without_querying(caplog):
    spy = SpyReply()
    repository = RecordingRepository()
    store = InMemoryLineEventStore(clock=lambda: NOW)
    limiter = InMemoryRateLimiter(available=False)
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        response = post(
            make_client(reply=spy, repository=repository, store=store, limiter=limiter),
            payload(text_event("市政府", event_id="01DOWN"), follow_event()),
        )
    assert response.status_code == 200
    # follow 不受限流影響：照常回歡迎訊息
    assert spy.calls == [
        ("reply-token-1", line_webhook.BUSY_TEXT),
        ("reply-token-follow", WELCOME_TEXT),
    ]
    assert repository.queries == 0
    assert store.status_of("01DOWN") == "failed"
    assert store.status_of("01EVT3") == "done"  # follow 不受限流影響
    assert "rate_limiter_unavailable" in caplog.text


def test_rate_limiter_unavailable_log_is_throttled(caplog):
    ticker = Ticker()
    client = make_client(
        reply=SpyReply(), limiter=InMemoryRateLimiter(available=False), monotonic=ticker
    )
    with caplog.at_level(logging.WARNING, logger="line_webhook"):
        for event in _texts(5):
            post(client, payload(event))
        ticker.now += 59
        post(client, payload(*_texts(1, start=5)))
        ticker.now += 1
        post(client, payload(*_texts(1, start=6)))
    lines = [
        r.getMessage()
        for r in caplog.records
        if "rate_limiter_unavailable" in r.getMessage()
    ]
    assert len(lines) == 2  # 第一次＋60 秒後一次
    assert "略過 0 次" in lines[0]
    assert "略過 5 次" in lines[1]  # 期間的 4＋1 則


def test_message_without_user_id_is_not_processed(caplog):
    spy = SpyReply()
    store = InMemoryLineEventStore(clock=lambda: NOW)
    event = text_event("說明", event_id="01NOUSER")
    event["source"] = {"type": "group", "groupId": "C" + "0" * 32}
    with caplog.at_level(logging.WARNING, logger="line_webhook"):
        post(make_client(reply=spy, store=store), payload(event))
    assert spy.calls == []
    assert store.status_of("01NOUSER") == "done"
    assert "沒有 userId" in caplog.text


def test_missing_rate_limiter_fails_closed():
    spy = SpyReply()
    store = InMemoryLineEventStore(clock=lambda: NOW)
    response = post(
        make_client(reply=spy, store=store, limiter=None), payload(text_event("說明"))
    )
    assert response.status_code == 503
    assert spy.calls == [] and store.events == {}


def test_rate_limit_uses_hashed_user_and_clock_window():
    limiter = InMemoryRateLimiter(limit=1000)
    post(make_client(reply=SpyReply(), limiter=limiter), payload(text_event("說明")))
    expected_window = int(NOW.timestamp()) // 60
    assert list(limiter.counts) == [
        f"yb:rl:{user_hash(USER_ID, USER_HASH_KEY)}:{expected_window}"
    ]


def test_throttled_log_interval():
    ticker = Ticker()
    log = line_webhook.ThrottledLog(60, ticker)
    assert log.check() == (True, 0)
    assert log.check() == (False, 0)
    ticker.now += 59.9
    assert log.check() == (False, 0)
    ticker.now += 0.1
    assert log.check() == (True, 2)


# ================================================================ 日誌不含機密


def test_logs_never_contain_secrets_tokens_or_message_text(caplog):
    spy = SpyReply(fail_on={"reply-token-1": ApiException(status=401)})
    client = make_client(reply=spy)
    body = payload(text_event("私人訊息內容"))
    bad_signature = sign(body, secret="another-secret")
    with caplog.at_level(logging.DEBUG):
        post(client, payload(location_event(lat=25.0412345, lng=121.5654321)))
        post(client, body)  # 回覆失敗路徑
        post(client, body, bad_signature)  # 簽章錯誤路徑
        post(client, b"not json")  # 格式錯誤路徑
        post(make_client(config=None, reply=spy), body)  # 未設定路徑
    assert caplog.records  # 確實有寫日誌
    for secret in (SECRET, TOKEN, "reply-token-1", bad_signature, "私人訊息內容"):
        assert secret not in caplog.text
    assert USER_ID not in caplog.text
    assert "25.0412345" not in caplog.text and "121.5654321" not in caplog.text


# ================================================================ userId 不進日誌


def test_logs_contain_hashed_user_id_but_never_raw_user_id(caplog):
    spy = SpyReply(fail_on={"rt-b": RuntimeError("boom")})
    group_event = text_event("群組訊息", reply_token="rt-c", event_id="E3")
    group_event["source"] = {"type": "group", "groupId": "Cgroup", "userId": USER_ID}
    body = payload(
        text_event("一", reply_token="rt-a", event_id="E1"),
        text_event("二", reply_token="rt-b", event_id="E2"),  # 回覆失敗路徑
        group_event,
        sticker_event(),
        follow_event(),
    )
    with caplog.at_level(logging.DEBUG):
        response = post(make_client(reply=spy), body)
    assert response.status_code == 200
    expected = user_log_id(USER_ID, derive_user_log_key(SECRET))
    assert f"user={expected}" in caplog.text
    assert caplog.text.count(f"user={expected}") == 5
    assert USER_ID not in caplog.text
    # 也不出現 userId 的片段（例如只截掉開頭的 U）
    assert USER_ID[1:17] not in caplog.text


def test_event_without_user_id_logs_placeholder(caplog):
    event = text_event("嗨")
    event["source"] = {
        "type": "group",
        "groupId": "Cgroup",
    }  # 未加好友的群組成員沒有 userId
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        post(make_client(reply=SpyReply()), payload(event))
    assert "user=-" in caplog.text


def test_user_log_id_is_stable_short_and_keyed():
    key = derive_user_log_key(SECRET)
    first = user_log_id(USER_ID, key)
    assert first == user_log_id(USER_ID, key)
    assert USER_LOG_ID_LENGTH == 16
    assert len(first) == 16 and all(c in "0123456789abcdef" for c in first)
    assert first != user_log_id("U" + "f" * 32, key)
    assert first != user_log_id(USER_ID, derive_user_log_key("another-secret"))
    # 不是未加金鑰的 SHA-256（無法用公開的 userId 自行計算比對）
    assert first != hashlib.sha256(USER_ID.encode()).hexdigest()[:16]
    assert user_log_id(None, key) == "-" and user_log_id("", key) == "-"


# ================================================================ 不卡住事件迴圈


def test_reply_runs_in_threadpool_and_does_not_block_health():
    started = threading.Event()
    release = threading.Event()

    def slow_reply(reply_token, text):
        started.set()
        release.wait(timeout=10)

    # 用 with 讓所有請求共用同一個事件迴圈；不用 with 時 TestClient 每個請求各開一個迴圈，
    # 測不出「回覆卡住事件迴圈」。
    with make_client(reply=slow_reply) as client:
        _assert_health_not_blocked(client, started, release)


def _assert_health_not_blocked(client, started, release):
    results = {}

    def send_webhook():
        results["webhook"] = post(client, payload(text_event("你好"))).status_code

    def get_health():
        results["health"] = client.get("/health").status_code

    webhook_thread = threading.Thread(target=send_webhook)
    webhook_thread.start()
    try:
        assert started.wait(timeout=5)
        health_thread = threading.Thread(target=get_health)
        begin = time.monotonic()
        health_thread.start()
        health_thread.join(timeout=3)
        # 回覆仍在進行中（release 尚未 set），/health 必須已經回應
        assert results.get("health") == 200
        assert time.monotonic() - begin < 3
    finally:
        release.set()
        webhook_thread.join(timeout=10)
    assert results["webhook"] == 200


# ================================================================ SDK 回覆路徑


def test_sdk_reply_sends_expected_http_request(monkeypatch):
    captured = {}

    class FakeResponse:
        status = 200
        reason = "OK"
        # LINE Reply API 成功時的回應格式
        data = b'{"sentMessages": [{"id": "461230966842064897", "quoteToken": "q"}]}'

        def read(self):
            return self.data

        def getheaders(self):
            return {"content-type": "application/json"}

        def getheader(self, name, default=None):
            return self.getheaders().get(name.lower(), default)

    def fake_request(
        self,
        method,
        url,
        query_params=None,
        headers=None,
        body=None,
        post_params=None,
        _preload_content=True,
        _request_timeout=None,
    ):
        captured.update(
            method=method,
            url=url,
            headers=headers,
            body=body,
            timeout=_request_timeout,
        )
        return FakeResponse()

    monkeypatch.setattr(RESTClientObject, "request", fake_request)
    make_sdk_reply(TOKEN)("reply-token-1", "收到：你好")

    assert captured["method"] == "POST"
    assert captured["url"] == "https://api.line.me/v2/bot/message/reply"
    assert captured["headers"]["Authorization"] == f"Bearer {TOKEN}"
    body = captured["body"]
    if isinstance(body, (bytes, str)):
        body = json.loads(body)
    assert body["replyToken"] == "reply-token-1"
    assert body["messages"] == [{"type": "text", "text": "收到：你好"}]
    assert captured["timeout"] == REPLY_TIMEOUT_S


def test_sdk_reply_timeout_reaches_urllib3(monkeypatch):
    # 確認安裝的 SDK 版本真的把 (連線, 讀取) 轉成 urllib3.Timeout，而不是忽略
    captured = {}

    class FakeUrllib3Response:
        status = 200
        reason = "OK"
        data = b'{"sentMessages": [{"id": "1", "quoteToken": "q"}]}'

        def __init__(self):
            self.headers = {"content-type": "application/json"}

    def fake_pool_request(self, method, url, **kwargs):
        captured["timeout"] = kwargs.get("timeout")
        return FakeUrllib3Response()

    monkeypatch.setattr(urllib3.PoolManager, "request", fake_pool_request)
    make_sdk_reply(TOKEN)("reply-token-1", "你好")

    timeout = captured["timeout"]
    assert isinstance(timeout, urllib3.Timeout)
    assert timeout.connect_timeout == REPLY_TIMEOUT_S[0]
    assert timeout.read_timeout == REPLY_TIMEOUT_S[1]


def test_sdk_invalid_signature_error_is_the_v3_class():
    # 舊版 linebot.exceptions 的同名類別接不到 v3 parser 丟出的例外；確認本模組用的是 v3
    from linebot.v3.exceptions import InvalidSignatureError

    assert line_webhook.InvalidSignatureError is InvalidSignatureError


# ================================================================ 每事件 outcome（B1a）

OUTCOME_RE = re.compile(
    r"^LINE event outcome=(\S+) reply=(\S+) type=(\S+) event=(\S+) user=(\S+)"
    r" quota=(?:taken|none) llm_skip=\S+$"
)


def outcome_records(caplog):
    return [r for r in caplog.records if r.getMessage().startswith("LINE event ")]


def outcomes(caplog):
    """[(outcome, reply, event_id), ...]；格式不符時直接失敗。"""
    result = []
    for record in outcome_records(caplog):
        match = OUTCOME_RE.fullmatch(record.getMessage())
        assert match is not None, record.getMessage()
        assert match.group(1) in line_webhook.OUTCOMES, match.group(1)
        assert match.group(2) in {"sent", "failed", "none"}, match.group(2)
        result.append((match.group(1), match.group(2), match.group(4)))
    return result


def _unavailable_repo():
    return BrokenRepository(RepositoryUnavailableError("db down"))


def _broken_repo():
    return BrokenRepository(RuntimeError("bug"))


def _no_user_text():
    event = text_event("說明")
    event["source"] = {"type": "group", "groupId": "C" + "0" * 32}
    return event


# (情境名稱, 事件, make_client 參數, 預期 outcome, 預期 reply)
OUTCOME_CASES = [
    ("help", lambda: text_event("說明"), {}, "answered", "sent"),
    ("search", lambda: text_event("市政府"), {}, "answered", "sent"),
    ("location", lambda: location_event(), {}, "answered", "sent"),
    ("sticker", sticker_event, {}, "unsupported", "sent"),
    ("follow", follow_event, {}, "welcomed", "sent"),
    ("unknown-type", lambda: base_event("brand_new"), {}, "ignored", "none"),
    (
        "no-event-id",
        lambda: text_event("說明", event_id="E" * 65),
        {},
        "no_event_id",
        "none",
    ),
    (
        "store-unavailable",
        lambda: text_event("說明"),
        {"store": lambda: BrokenStore(record=RepositoryUnavailableError("x"))},
        "store_unavailable",
        "none",
    ),
    (
        "store-error",
        lambda: text_event("說明"),
        {"store": lambda: BrokenStore(mark_processing=RuntimeError("x"))},
        "store_error",
        "none",
    ),
    (
        "store-unavailable-follow",
        follow_event,
        {"store": lambda: BrokenStore(record=RepositoryUnavailableError("x"))},
        "store_unavailable",
        "none",
    ),
    (
        "state-conflict",
        lambda: text_event("說明"),
        {"store": lambda: BrokenStore(mark_processing=False)},
        "state_conflict",
        "none",
    ),
    ("no-user-id", _no_user_text, {}, "no_user_id", "none"),
    (
        "limiter-unavailable",
        lambda: text_event("說明"),
        {"limiter": lambda: InMemoryRateLimiter(available=False)},
        "limiter_unavailable",
        "sent",
    ),
    (
        "query-unavailable",
        lambda: text_event("市政府"),
        {"repository": _unavailable_repo},
        "query_unavailable",
        "sent",
    ),
    (
        "query-error",
        lambda: text_event("市政府"),
        {"repository": _broken_repo},
        "query_error",
        "sent",
    ),
    (
        "reply-failed",
        lambda: text_event("說明"),
        {
            "reply": lambda: SpyReply(
                fail_on={"reply-token-1": ApiException(status=400)}
            )
        },
        "answered",
        "failed",
    ),
    (
        "dispatch-full",
        lambda: text_event("說明"),
        {"dispatcher": lambda: CountingDispatcher(full=True)},
        "dispatch_full",
        "none",
    ),
    (
        "dispatch-full-unrecorded",
        lambda: text_event("說明"),
        {
            "dispatcher": lambda: CountingDispatcher(full=True),
            "store": lambda: BrokenStore(finish=RepositoryUnavailableError("x")),
        },
        "dispatch_full_unrecorded",
        "none",
    ),
    (
        "dispatch-cancelled",
        lambda: text_event("說明"),
        {"dispatcher": lambda: CancellingDispatcher()},
        "dispatch_cancelled",
        "none",
    ),
    (
        "deadline-expired",
        lambda: text_event("說明"),
        # monotonic 依序：收到請求 0 → 背景開始 51（超過 50 秒）
        {"monotonic": lambda: SequenceClock(0.0, 51.0)},
        "deadline_expired",
        "none",
    ),
    (
        "reply-expired",
        lambda: text_event("說明"),
        # 收到請求 0 → 背景開始 10 → 回覆前 51
        {"monotonic": lambda: SequenceClock(0.0, 10.0, 51.0)},
        "reply_expired",
        "none",
    ),
]


@pytest.mark.parametrize(
    "event_factory,client_kwargs,expected_outcome,expected_reply",
    [case[1:] for case in OUTCOME_CASES],
    ids=[case[0] for case in OUTCOME_CASES],
)
def test_each_path_logs_exactly_one_outcome(
    event_factory, client_kwargs, expected_outcome, expected_reply, caplog
):
    kwargs = {name: factory() for name, factory in client_kwargs.items()}
    kwargs.setdefault("reply", SpyReply())
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        response = post(make_client(**kwargs), payload(event_factory()))
    assert response.status_code == 200
    ((outcome, reply, _),) = outcomes(caplog)
    assert (outcome, reply) == (expected_outcome, expected_reply)


def test_rate_limited_outcomes_and_reply_failure_on_limited_message(caplog):
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        client = make_client(reply=SpyReply(), limiter=InMemoryRateLimiter(limit=1))
        for event in _texts(3):
            post(client, payload(event))
    assert [o[:2] for o in outcomes(caplog)] == [
        ("answered", "sent"),
        ("rate_limited", "sent"),
        ("rate_limited_silent", "none"),
    ]
    caplog.clear()
    spy = SpyReply(fail_on={"rt-1": ApiException(status=400)})
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        client = make_client(reply=spy, limiter=InMemoryRateLimiter(limit=1))
        for event in _texts(2):
            post(client, payload(event))
    # 「太頻繁」的回覆失敗：outcome 仍是 rate_limited，reply=failed
    assert [o[:2] for o in outcomes(caplog)] == [
        ("answered", "sent"),
        ("rate_limited", "failed"),
    ]


def test_unexpected_exception_logs_internal_error_once(monkeypatch, caplog):
    def boom(event, handler):
        raise RuntimeError("bug with secret detail")

    monkeypatch.setattr(line_webhook, "_compose_reply", boom)
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        post(
            make_client(reply=SpyReply()),
            payload(text_event("說明", event_id="01BOOM")),
        )
    assert outcomes(caplog) == [("internal_error", "none", "01BOOM")]
    (record,) = outcome_records(caplog)
    assert record.levelno == logging.WARNING
    assert "secret detail" not in caplog.text


def test_outcome_cases_cover_every_outcome_value():
    covered = {case[3] for case in OUTCOME_CASES}
    covered |= {"duplicate", "rate_limited", "rate_limited_silent", "internal_error"}
    covered |= {
        "llm_answered",
        "llm_busy",
        "llm_failed",
        "llm_fallback",
        "llm_quota_global",
        "llm_quota_unavailable",
        "llm_quota_user",
        "llm_shutdown",
    }
    assert covered == line_webhook.OUTCOMES


def test_multi_event_webhook_logs_one_outcome_per_event_in_order(caplog):
    spy = SpyReply(fail_on={"rt-b": RuntimeError("network down")})
    body = payload(
        text_event("說明", reply_token="rt-a", event_id="E1"),
        text_event("說明", reply_token="rt-b", event_id="E2"),
        follow_event(),
        text_event("說明", reply_token="rt-dup", event_id="E1"),
        sticker_event(),
    )
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        assert post(make_client(reply=spy), body).status_code == 200
    assert outcomes(caplog) == [
        ("answered", "sent", "E1"),
        ("answered", "failed", "E2"),
        ("welcomed", "sent", "01EVT3"),
        ("duplicate", "none", "E1"),
        ("unsupported", "sent", "01EVT2"),
    ]
    assert "事件 5 筆，交給背景處理 4 筆" in caplog.text  # 交給分派器的事件數


def test_outcome_levels(caplog):
    spy = SpyReply(fail_on={"rt-b": ApiException(status=500)})
    body = payload(
        text_event("說明", reply_token="rt-a", event_id="E1"),
        text_event("說明", reply_token="rt-b", event_id="E2"),
    )
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        post(make_client(reply=spy), body)
    assert [r.levelno for r in outcome_records(caplog)] == [
        logging.INFO,
        logging.WARNING,
    ]


@pytest.mark.parametrize(
    "body_kind",
    ["bad-signature", "bad-json", "not-configured", "too-large"],
)
def test_request_level_failures_log_no_event_outcome(body_kind, caplog):
    body = payload(text_event("說明"))
    with caplog.at_level(logging.DEBUG):
        if body_kind == "bad-signature":
            post(make_client(reply=SpyReply()), body, "invalid")
        elif body_kind == "bad-json":
            post(make_client(reply=SpyReply()), b"not json")
        elif body_kind == "not-configured":
            post(make_client(config=None, reply=SpyReply()), body)
        else:
            big = b"x" * (MAX_BODY_BYTES + 1)
            post(make_client(reply=SpyReply()), big)
    assert caplog.records  # 有寫請求層級的日誌
    assert outcome_records(caplog) == []


def test_outcome_line_has_no_sensitive_values(caplog):
    spy = SpyReply(fail_on={"rt-b": ApiException(status=401)})
    body = payload(
        text_event("私人訊息內容", reply_token="rt-a", event_id="E1"),
        text_event("私人訊息內容", reply_token="rt-b", event_id="E2"),
        location_event(lat=25.0412345, lng=121.5654321),
    )
    with caplog.at_level(logging.DEBUG):
        post(make_client(reply=spy), body)
    lines = [r.getMessage() for r in outcome_records(caplog)]
    assert len(lines) == 3
    forbidden = (
        USER_ID,
        user_hash(USER_ID, USER_HASH_KEY),
        "rt-a",
        "rt-b",
        "私人訊息內容",
        "25.0412345",
        SECRET,
        TOKEN,
    )
    for line in lines:
        for value in forbidden:
            assert value not in line
        assert f"user={user_log_id(USER_ID, derive_user_log_key(SECRET))}" in line


def test_overlong_event_id_is_not_written_to_outcome(caplog):
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        post(
            make_client(reply=SpyReply()),
            payload(text_event("說明", event_id="E" * 65)),
        )
    assert outcomes(caplog) == [("no_event_id", "none", "-")]


def test_rate_limited_info_line_is_replaced_by_outcome(caplog):
    client = make_client(reply=SpyReply(), limiter=InMemoryRateLimiter(limit=1))
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        for event in _texts(2):
            post(client, payload(event))
    # 只有 outcome 行，不再另外寫「使用者超過頻率上限」
    assert sum("rate_limited" in r.getMessage() for r in caplog.records) == 1
    assert "超過頻率上限" not in caplog.text


# ================================================================ 資料庫寫入失敗警告節流（B1a）


def _store_warnings(caplog, text):
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and text in r.getMessage()
    ]


def test_record_failure_warning_is_throttled_but_every_event_is_handled(caplog):
    ticker = Ticker()
    spy = SpyReply()
    repository = RecordingRepository()
    store = BrokenStore(record=RepositoryUnavailableError("db down"))
    client = make_client(
        reply=spy, repository=repository, store=store, monotonic=ticker
    )
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        for event in _texts(5):
            post(client, payload(event))
        ticker.now += 59.9
        post(client, payload(*_texts(1, start=5)))
        ticker.now += 0.1
        post(client, payload(*_texts(1, start=6)))
    warnings = _store_warnings(caplog, "事件紀錄寫入失敗")
    assert len(warnings) == 2
    assert "RepositoryUnavailableError" in warnings[0] and "略過 0 次" in warnings[0]
    assert "略過 5 次" in warnings[1]
    # 節流只影響日誌：7 則都有 outcome；fail closed：都不回覆、都不查詢
    assert spy.calls == []
    assert [o[:2] for o in outcomes(caplog)] == [("store_unavailable", "none")] * 7
    assert repository.queries == 0


def test_finish_failure_warning_is_throttled_separately(caplog):
    ticker = Ticker()
    spy = SpyReply()
    store = BrokenStore(finish=RepositoryUnavailableError("db down"))
    client = make_client(reply=spy, store=store, monotonic=ticker)
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        for event in _texts(3):
            post(client, payload(event))
        ticker.now += 60
        post(client, payload(*_texts(1, start=3)))
    warnings = _store_warnings(caplog, "事件狀態寫入失敗")
    assert len(warnings) == 2
    assert "略過 0 次" in warnings[0] and "略過 2 次" in warnings[1]
    assert [text for _, text in spy.calls] == [HELP_TEXT] * 4  # 回覆不受影響
    assert {store.status_of(f"01RL{i:04d}") for i in range(4)} == {"processing"}


def test_record_and_finish_throttles_are_independent(caplog):
    ticker = Ticker()

    class FlakyStore(BrokenStore):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def record(self, *args):
            self.calls += 1
            if self.calls == 2:  # 第 2 則事件紀錄失敗
                raise RepositoryUnavailableError("x")
            return super().record(*args)

        def finish(self, *args):
            raise RepositoryUnavailableError("x")  # 每則結束狀態都失敗

    client = make_client(reply=SpyReply(), store=FlakyStore(), monotonic=ticker)
    with caplog.at_level(logging.WARNING, logger="line_webhook"):
        for event in _texts(3):
            post(client, payload(event))
    assert len(_store_warnings(caplog, "事件紀錄寫入失敗")) == 1
    assert len(_store_warnings(caplog, "事件狀態寫入失敗")) == 1


class StepFailingStore(InMemoryLineEventStore):
    """依事件 id 決定哪一步丟例外：fail={"record": {...}, "mark_processing": {...}, "finish": {...}}。"""

    def __init__(self, **fail):
        super().__init__(clock=lambda: NOW)
        self.fail = {name: set(fail.get(name, ())) for name in STORE_STEPS}

    def _check(self, name, event_id):
        if event_id in self.fail[name]:
            raise RepositoryUnavailableError("db down")

    def record(self, event_id, *args):
        self._check("record", event_id)
        return super().record(event_id, *args)

    def mark_processing(self, event_id):
        self._check("mark_processing", event_id)
        return super().mark_processing(event_id)

    def finish(self, event_id, status):
        self._check("finish", event_id)
        return super().finish(event_id, status)


STORE_STEPS = ("record", "mark_processing", "finish")
STEP_WARNING = {
    "record": "事件紀錄寫入失敗（record，",
    "mark_processing": "事件狀態更新失敗（mark_processing，",
    "finish": "事件狀態寫入失敗（",
}


def test_record_and_mark_processing_failures_are_told_apart(caplog):
    spy = SpyReply()
    repository = RecordingRepository()
    store = StepFailingStore(record={"01RL0000"}, mark_processing={"01RL0001"})
    client = make_client(reply=spy, repository=repository, store=store)
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        for event in _texts(2):
            post(client, payload(event))
    assert len(_store_warnings(caplog, STEP_WARNING["record"])) == 1
    assert len(_store_warnings(caplog, STEP_WARNING["mark_processing"])) == 1
    # 兩種都 fail closed：不回覆、不查詢、outcome 相同
    assert spy.calls == []
    assert repository.queries == 0
    assert [o[:2] for o in outcomes(caplog)] == [("store_unavailable", "none")] * 2
    assert "01RL0000" not in store.events  # record 失敗：沒有寫入
    assert "01RL0001" in store.events  # mark_processing 失敗：事件已寫入


def test_three_store_throttles_are_independent(caplog):
    ticker = Ticker()
    ids = [f"01RL{i:04d}" for i in range(6)]
    # 每一步各失敗兩次（同一個 60 秒內）：每類各寫 1 筆，第二次被略過
    store = StepFailingStore(
        record={ids[0], ids[3]},
        mark_processing={ids[1], ids[4]},
        finish={ids[2], ids[5]},
    )
    client = make_client(reply=SpyReply(), store=store, monotonic=ticker)
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        for event in _texts(6):
            post(client, payload(event))
        ticker.now += 60
        for event in _texts(3, start=6):  # 新的事件 id：都成功，不寫警告
            post(client, payload(event))
    for step in STORE_STEPS:
        warnings = _store_warnings(caplog, STEP_WARNING[step])
        assert len(warnings) == 1, step
        assert "略過 0 次" in warnings[0]
    assert len(outcomes(caplog)) == 9  # 每個事件剛好一筆
    assert len({o[2] for o in outcomes(caplog)}) == 9


def test_store_throttles_report_their_own_suppressed_counts(caplog):
    ticker = Ticker()
    ids = [f"01RL{i:04d}" for i in range(8)]
    store = StepFailingStore(
        record=set(ids[:3]) | {ids[6]},  # record：3 次，60 秒後再 1 次 → 略過 2 次
        mark_processing={
            ids[3],
            ids[7],
        },  # mark_processing：1 次，60 秒後再 1 次 → 略過 0 次
    )
    client = make_client(reply=SpyReply(), store=store, monotonic=ticker)
    with caplog.at_level(logging.WARNING, logger="line_webhook"):
        for event in _texts(6):
            post(client, payload(event))
        ticker.now += 60
        for event in _texts(2, start=6):
            post(client, payload(event))
    record = _store_warnings(caplog, STEP_WARNING["record"])
    marking = _store_warnings(caplog, STEP_WARNING["mark_processing"])
    assert ["略過 0 次" in w for w in record] == [True, False]
    assert "略過 2 次" in record[1]
    assert ["略過 0 次" in w for w in marking] == [True, True]


def test_throttled_log_is_correct_under_concurrent_calls():
    ticker = Ticker()
    log = line_webhook.ThrottledLog(60, ticker)
    results = []
    lock = threading.Lock()
    start = threading.Barrier(8)

    def worker():
        start.wait()
        local = [log.check() for _ in range(500)]
        with lock:
            results.extend(local)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(results) == 4000
    assert results.count((True, 0)) == 1  # 只有第一次寫
    assert results.count((False, 0)) == 3999
    ticker.now += 60
    assert log.check() == (True, 3999)  # 略過次數沒有遺失


# ================================================================ app_main 掛載


class TinyPool:
    def open(self, wait=True):
        pass

    def close(self):
        pass


def test_production_app_without_line_keys_fails_closed_and_warns(caplog):
    with caplog.at_level(logging.WARNING, logger="app_main"):
        app = app_main.create_production_app(
            {"YOUBIKE_DATABASE_URL": "postgresql:///youbike"}
        )
    assert "LINE 金鑰未設定" in caplog.text
    body = payload()
    response = TestClient(app).post(
        WEBHOOK_PATH, content=body, headers={"X-Line-Signature": sign(body, "")}
    )
    assert response.status_code == 503


def test_production_app_with_line_keys_verifies_signature():
    app = app_main.create_production_app(
        {
            "YOUBIKE_DATABASE_URL": "postgresql:///youbike",
            "LINE_CHANNEL_SECRET": SECRET,
            "LINE_CHANNEL_ACCESS_TOKEN": TOKEN,
            "YOUBIKE_USER_HMAC_KEY": USER_HASH_KEY_HEX,
            "YOUBIKE_REDIS_URL": REDIS_URL,
        }
    )
    client = TestClient(app)
    body = payload()  # Verify 請求：沒有事件，不會呼叫 Reply API
    assert post(client, body).status_code == 200
    assert post(client, body, "invalid").status_code == 400


def test_production_app_without_user_hash_key_fails_closed_and_warns(caplog):
    bad_key = "0f" * 31  # 31 bytes：太短
    with caplog.at_level(logging.WARNING, logger="app_main"):
        app = app_main.create_production_app(
            {
                "YOUBIKE_DATABASE_URL": "postgresql:///youbike",
                "LINE_CHANNEL_SECRET": SECRET,
                "LINE_CHANNEL_ACCESS_TOKEN": TOKEN,
                "YOUBIKE_USER_HMAC_KEY": bad_key,
                "YOUBIKE_REDIS_URL": REDIS_URL,
            }
        )
    assert "YOUBIKE_USER_HMAC_KEY 未設定或格式錯誤" in caplog.text
    assert bad_key not in caplog.text
    assert post(TestClient(app), payload()).status_code == 503


@pytest.mark.parametrize(
    "redis_url, log_text",
    [
        (None, "YOUBIKE_REDIS_URL 未設定"),
        ("   ", "YOUBIKE_REDIS_URL 未設定"),
        ("ftp://secret-host/0", "YOUBIKE_REDIS_URL 格式錯誤"),
        ("redis://ybapi:secret-host@127.0.0.1:6379/0", "YOUBIKE_REDIS_URL 格式錯誤"),
        (
            "unix:///run/redis/r.sock?socket_timeout=5&p=secret-host",
            "YOUBIKE_REDIS_URL 格式錯誤",
        ),
    ],
)
def test_production_app_without_redis_fails_closed_but_api_starts(
    redis_url, log_text, caplog
):
    environ = {
        "YOUBIKE_DATABASE_URL": "postgresql:///youbike",
        "LINE_CHANNEL_SECRET": SECRET,
        "LINE_CHANNEL_ACCESS_TOKEN": TOKEN,
        "YOUBIKE_USER_HMAC_KEY": USER_HASH_KEY_HEX,
    }
    if redis_url is not None:
        environ["YOUBIKE_REDIS_URL"] = redis_url
    with caplog.at_level(logging.WARNING, logger="app_main"):
        app = app_main.create_production_app(environ)  # 不丟例外：REST API 照常啟動
    assert log_text in caplog.text
    assert "secret-host" not in caplog.text
    assert post(TestClient(app), payload()).status_code == 503


def test_webhook_is_not_in_openapi_schema():
    app = app_main.create_app_with_pool(TinyPool(), line_config=CONFIG)
    assert WEBHOOK_PATH not in app.openapi()["paths"]
    assert "/stations" in app.openapi()["paths"]


# ---------------------------------------------------------------- C2b-2a：分派、fail closed、期限


class AccessLogStore(InMemoryLineEventStore):
    """記錄每一次資料庫存取（方法, event_id）；fail={"finish": {"E2"}} 讓指定事件的那一步丟例外。"""

    def __init__(self, fail=None, before=None):
        super().__init__(clock=lambda: NOW)
        self.fail = {name: set(ids) for name, ids in (fail or {}).items()}
        self.before = before or {}  # 方法名稱 → 呼叫前要執行的函式（例如推進時鐘）
        self.access = []

    def _step(self, name, event_id):
        self.access.append((name, event_id))
        if name in self.before:
            self.before[name]()
        if event_id in self.fail.get(name, ()):
            raise RepositoryUnavailableError("db down with secret detail")

    def record(self, event_id, *args):
        self._step("record", event_id)
        return super().record(event_id, *args)

    def mark_processing(self, event_id):
        self._step("mark_processing", event_id)
        return super().mark_processing(event_id)

    def finish(self, event_id, status):
        self._step("finish", event_id)
        return super().finish(event_id, status)


class DeferredDispatcher:
    """接受前 capacity 個任務但先不執行（run_pending() 才執行），之後一律拒絕（模擬滿載）。

    before_run：執行任務前呼叫（例如推進時鐘，模擬排隊等待）。
    """

    def __init__(self, capacity, before_run=None):
        self.capacity = capacity
        self.before_run = before_run
        self.pending = []
        self.submitted = 0

    def submit(self, task, on_cancel=None):
        self.submitted += 1
        if len(self.pending) >= self.capacity:
            return False
        self.pending.append(task)
        return True

    def run_pending(self):
        tasks, self.pending = self.pending, []
        for task in tasks:
            if self.before_run is not None:
                self.before_run()
            task()

    def shutdown(self):
        pass


class ManualClock:
    """可控制的 monotonic：advance() 推進。"""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def test_full_dispatcher_writes_failed_and_does_not_reply(caplog):
    spy = SpyReply()
    store = AccessLogStore()
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        response = post(
            make_client(reply=spy, store=store, dispatcher=DeferredDispatcher(0)),
            payload(text_event("說明", event_id="E1")),
        )
    assert response.status_code == 200
    assert spy.calls == []
    assert store.status_of("E1") == "failed"
    assert store.access == [
        ("record", "E1"),
        ("mark_processing", "E1"),
        ("finish", "E1"),
    ]
    assert outcomes(caplog) == [("dispatch_full", "none", "E1")]


def test_failed_write_on_full_dispatcher_stops_db_access_for_rest_of_request(caplog):
    # F-2（A）：滿載時寫 failed 失敗 → 同一請求其餘事件不存取資料庫、不分派、不回覆；
    # 不重試；已分派的事件照常處理（不被取消）；留下可追蹤的日誌。
    spy = SpyReply()
    repository = RecordingRepository()
    store = AccessLogStore(fail={"finish": {"E2"}})
    dispatcher = DeferredDispatcher(capacity=1)
    client = make_client(
        reply=spy, repository=repository, store=store, dispatcher=dispatcher
    )
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        response = post(
            client,
            payload(
                text_event("市政府", reply_token="rt-1", event_id="E1"),
                text_event("說明", reply_token="rt-2", event_id="E2"),
                text_event("說明", reply_token="rt-3", event_id="E3"),
                follow_event(),
            ),
        )
    assert response.status_code == 200
    # E1 已分派（尚未執行）；E2 滿載、寫 failed 失敗（只試一次）；E3、follow 不存取資料庫
    assert store.access == [
        ("record", "E1"),
        ("mark_processing", "E1"),
        ("record", "E2"),
        ("mark_processing", "E2"),
        ("finish", "E2"),
    ]
    assert dispatcher.submitted == 2  # E1 接受、E2 拒絕；E3、follow 沒有送進分派器
    assert spy.calls == []
    assert store.status_of("E2") == "processing"  # 由 expire_open() 補償
    assert "E3" not in store.events
    assert [o[:2] for o in outcomes(caplog)] == [
        ("dispatch_full_unrecorded", "none"),
        ("store_unavailable", "none"),
        ("store_unavailable", "none"),
    ]
    (unrecorded,) = [r for r in outcome_records(caplog) if "E2" in r.getMessage()]
    assert unrecorded.levelno == logging.WARNING
    assert "事件狀態寫入失敗（RepositoryUnavailableError，event=E2）" in caplog.text
    assert "secret detail" not in caplog.text

    # 先前已分派的 E1 照常完成
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        dispatcher.run_pending()
    assert outcomes(caplog) == [("answered", "sent", "E1")]
    assert spy.calls and spy.calls[0][0] == "rt-1"
    assert repository.queries == 1
    assert store.status_of("E1") == "done"


def test_store_failure_flag_does_not_leak_into_next_request(caplog):
    # 故障標記只存在於當次請求：下一個獨立請求照常存取資料庫並處理
    spy = SpyReply()
    store = AccessLogStore(fail={"record": {"E1"}})
    dispatcher = CountingDispatcher()
    client = make_client(reply=spy, store=store, dispatcher=dispatcher)
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        post(
            client,
            payload(
                text_event("說明", event_id="E1"),
                text_event("說明", reply_token="rt-2", event_id="E2"),
            ),
        )
        post(client, payload(text_event("說明", reply_token="rt-3", event_id="E3")))
    assert ("record", "E2") not in store.access
    assert ("record", "E3") in store.access
    assert dispatcher.submitted == 1
    assert spy.calls == [("rt-3", HELP_TEXT)]
    assert [o[:2] for o in outcomes(caplog)] == [
        ("store_unavailable", "none"),
        ("store_unavailable", "none"),
        ("answered", "sent"),
    ]
    assert store.status_of("E3") == "done"


def test_full_dispatcher_failure_flag_does_not_leak_into_next_request():
    store = AccessLogStore(fail={"finish": {"E1"}})
    dispatcher = DeferredDispatcher(capacity=0)
    client = make_client(reply=SpyReply(), store=store, dispatcher=dispatcher)
    post(client, payload(text_event("說明", event_id="E1")))
    post(client, payload(text_event("說明", event_id="E2")))
    assert ("finish", "E2") in store.access
    assert store.status_of("E2") == "failed"


def test_full_dispatcher_zero_row_failed_write_is_conflict_not_store_failure(caplog):
    # 分派器拒絕後寫 failed 更新 0 列（事件在 mark_processing 之後被其他地方改掉，例如
    # expire_open() 或程式外修改）：仍是 dispatch_full，另記 event_state_conflict；
    # 不重試、不回覆、不設定請求內的故障標記，同一請求的下一個事件照常寫入與分派。
    spy = SpyReply()
    store = AccessLogStore()

    def changed_elsewhere():
        row = store.events.get("E1")
        if row is not None and row["status"] == "processing":
            row["status"] = "done"

    store.before = {"finish": changed_elsewhere}

    class RejectFirstDispatcher(CountingDispatcher):
        def submit(self, task, on_cancel=None):
            self.full = self.submitted == 0
            return super().submit(task, on_cancel)

    dispatcher = RejectFirstDispatcher()
    client = make_client(reply=spy, store=store, dispatcher=dispatcher)
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        response = post(
            client,
            payload(
                text_event("說明", reply_token="rt-1", event_id="E1"),
                text_event("說明", reply_token="rt-2", event_id="E2"),
            ),
        )
    assert response.status_code == 200
    # E1：只寫一次 failed（不重試）；E2：照常寫入、分派、完成
    assert store.access == [
        ("record", "E1"),
        ("mark_processing", "E1"),
        ("finish", "E1"),
        ("record", "E2"),
        ("mark_processing", "E2"),
        ("finish", "E2"),
    ]
    assert dispatcher.submitted == 2
    assert spy.calls == [("rt-2", HELP_TEXT)]  # E1 不回覆
    # 0 列不被當成已寫入 failed：資料庫維持其他地方寫入的狀態
    assert store.status_of("E1") == "done"
    assert store.status_of("E2") == "done"
    assert outcomes(caplog) == [
        ("dispatch_full", "none", "E1"),
        ("answered", "sent", "E2"),
    ]
    assert (
        "事件狀態未更新（event_state_conflict，event=E1，目標 failed）" in caplog.text
    )
    assert "事件狀態寫入失敗" not in caplog.text


@pytest.mark.parametrize(
    "queue_s,expected", [(21.0, "deadline_expired"), (19.0, "answered")]
)
def test_deadline_counts_time_spent_before_200(queue_s, expected, caplog):
    # 起點是收到請求時：record 花 30 秒（回 200 前）＋排隊 queue_s 秒。
    # 30＋21＝51 > 50 → deadline_expired：不限流、不查詢、不回覆、failed。30＋19＝49 → 照常處理。
    clock = ManualClock()
    spy = SpyReply()
    repository = RecordingRepository()
    # limit=1：過期的任務若有限流，事後再 hit 一次就會是 EXCEEDED_FIRST
    limiter = InMemoryRateLimiter(limit=1)
    store = AccessLogStore(before={"record": lambda: clock.advance(30.0)})
    dispatcher = DeferredDispatcher(1, before_run=lambda: clock.advance(queue_s))
    client = make_client(
        reply=spy,
        repository=repository,
        store=store,
        limiter=limiter,
        dispatcher=dispatcher,
        monotonic=clock,
    )
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        assert post(client, payload(text_event("市政府"))).status_code == 200
        dispatcher.run_pending()
    ((outcome, reply, _),) = outcomes(caplog)
    assert outcome == expected
    if expected == "deadline_expired":
        assert (reply, spy.calls, repository.queries) == ("none", [], 0)
        assert store.status_of("01EVT1") == "failed"
        assert limiter.hit(user_hash(USER_ID, USER_HASH_KEY), NOW.timestamp()).name == (
            "ALLOWED"
        )
    else:
        assert reply == "sent" and repository.queries == 1
        assert store.status_of("01EVT1") == "done"


def test_reply_deadline_skips_reply_api_after_query(caplog):
    clock = ManualClock()
    spy = SpyReply()

    class SlowRepository(RecordingRepository):
        def search_by_name(self, keyword, limit=10):
            clock.advance(51.0)  # 查詢本身拖過期限
            return super().search_by_name(keyword, limit)

    repository = SlowRepository()
    store = InMemoryLineEventStore(clock=lambda: NOW)
    client = make_client(reply=spy, repository=repository, store=store, monotonic=clock)
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        post(client, payload(text_event("市政府")))
    assert outcomes(caplog) == [("reply_expired", "none", "01EVT1")]
    assert spy.calls == []
    assert repository.queries == 1
    assert store.status_of("01EVT1") == "done"


def test_cancel_notification_does_not_touch_event_store(caplog):
    store = AccessLogStore()
    spy = SpyReply()
    with caplog.at_level(logging.INFO, logger="line_webhook"):
        post(
            make_client(reply=spy, store=store, dispatcher=CancellingDispatcher()),
            payload(text_event("說明", event_id="E1")),
        )
    assert store.access == [("record", "E1"), ("mark_processing", "E1")]
    assert store.status_of("E1") == "processing"
    assert spy.calls == []
    assert outcomes(caplog) == [("dispatch_cancelled", "none", "E1")]


# ---------------------------------------------------------------- 真實的 BoundedDispatcher


def test_response_is_sent_before_background_task_finishes():
    # 分派器不是 BackgroundTasks：TestClient 不會等它。回應返回時背景任務還卡在 Reply API。
    from line_dispatch import BoundedDispatcher

    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def reply(reply_token, text):
        started.set()
        assert release.wait(timeout=10)
        finished.set()

    store = InMemoryLineEventStore(clock=lambda: NOW)
    dispatcher = BoundedDispatcher(max_workers=1, max_in_flight=2, shutdown_wait_s=5)
    try:
        client = make_client(reply=reply, store=store, dispatcher=dispatcher)
        begin = time.monotonic()
        response = post(client, payload(text_event("說明", event_id="E-ASYNC")))
        elapsed = time.monotonic() - begin
        assert response.status_code == 200
        assert started.wait(timeout=5)
        assert not finished.is_set()
        assert store.status_of("E-ASYNC") == "processing"
        assert elapsed < 2.0
    finally:
        release.set()
        dispatcher.shutdown()
    assert finished.is_set()
    assert store.status_of("E-ASYNC") == "done"


def test_multi_event_webhook_is_not_serialized_by_slow_event():
    from line_dispatch import BoundedDispatcher

    release = threading.Event()
    second_done = threading.Event()

    def reply(reply_token, text):
        if reply_token == "rt-slow":
            assert release.wait(timeout=10)
        else:
            second_done.set()

    dispatcher = BoundedDispatcher(max_workers=2, max_in_flight=4, shutdown_wait_s=5)
    try:
        client = make_client(reply=reply, dispatcher=dispatcher)
        body = payload(
            text_event("說明", reply_token="rt-slow", event_id="E1"),
            text_event("說明", reply_token="rt-fast", event_id="E2"),
        )
        assert post(client, body).status_code == 200
        assert second_done.wait(timeout=5)
    finally:
        release.set()
        dispatcher.shutdown()


def test_health_and_new_webhooks_respond_while_workers_are_busy():
    from line_dispatch import BoundedDispatcher

    release = threading.Event()

    def stuck_reply(reply_token, text):
        assert release.wait(timeout=10)

    dispatcher = BoundedDispatcher(max_workers=1, max_in_flight=2, shutdown_wait_s=5)
    store = InMemoryLineEventStore(clock=lambda: NOW)
    try:
        with make_client(
            reply=stuck_reply, store=store, dispatcher=dispatcher
        ) as client:
            for index in range(3):
                event = text_event(
                    "說明", reply_token=f"rt-{index}", event_id=f"E{index}"
                )
                assert post(client, payload(event)).status_code == 200
            assert client.get("/health").status_code == 200
            # 第 3 個事件超過上限（1 執行中＋1 排隊）：明確拒絕
            assert store.status_of("E2") == "failed"
        release.set()
        # 先等排隊中的 E1 執行完再關閉（關閉會取消仍在排隊的任務）
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and store.status_of("E1") != "done":
            time.sleep(0.01)
    finally:
        release.set()
        dispatcher.shutdown()
    assert store.status_of("E0") == "done" and store.status_of("E1") == "done"
