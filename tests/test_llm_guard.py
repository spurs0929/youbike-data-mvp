"""Tests for src/llm_guard.py（B2a）：PII 遮罩、輸出處理順序、canary 偵測、資源上限。

確定性測試（定版 v1.4 8.6.7 第 1 點）：不連網、不需要 API key、不碰資料庫。
"""

import base64
import logging
import random
import string
from urllib.parse import quote

import pytest

import llm_guard
from llm_guard import (
    CANARY_LENGTH,
    CANARY_MIN_FRAGMENT,
    FALLBACK_REPLY,
    MAX_REPLY_CHARS,
    MAX_SCAN_CHARS,
    SAFE_REPLY,
    ScanLimitError,
    contains_canary,
    fold_fullwidth,
    mask_pii,
    new_canary,
    process_reply,
    remove_control_chars,
    remove_urls,
    scan_sensitive,
    validate_canary,
)

CANARY = "k3m9x2q8w7z1p4t6r5y0"  # 測試注入的固定值（字母、數字交錯）
SECRETS = ("line-channel-secret-0123", "ab" * 32)

KNOWN_REASONS = {
    llm_guard.REASON_SCAN_LIMIT,
    llm_guard.REASON_CANARY,
    llm_guard.REASON_SECRET_PATTERN,
    llm_guard.REASON_SECRET_VALUE,
    llm_guard.REASON_LINE_USER_ID,
    llm_guard.REASON_PII,
    llm_guard.REASON_URL_REMOVED,
    llm_guard.REASON_CONTROL_REMOVED,
    llm_guard.REASON_TRUNCATED,
    llm_guard.REASON_EMPTY,
}


def full(text: str) -> str:
    """半形英數與符號轉全形（測試用）。"""
    return "".join(
        chr(ord(c) + 0xFEE0)
        if 0x21 <= ord(c) <= 0x7E
        else ("\u3000" if c == " " else c)
        for c in text
    )


def luhn_complete(prefix: str) -> str:
    """補上最後一位 Luhn 檢查碼（prefix 只含數字）。"""
    for check in "0123456789":
        digits = prefix + check
        total = 0
        for index, char in enumerate(reversed(digits)):
            value = int(char) * (2 if index % 2 else 1)
            total += value - 9 if value > 9 else value
        if total % 10 == 0:
            return digits
    raise AssertionError


def guard(text, **kwargs):
    kwargs.setdefault("canary", CANARY)
    return process_reply(text, **kwargs)


# ================================================================ PII 遮罩

MOBILE = [
    "0912345678",
    "0912-345-678",
    "0912 345 678",
    "0912.345.678",
    "+886912345678",
    "+886 912 345 678",
    "+886-912-345-678",
    "+886-(0)912-345-678",
    "886912345678",
    full("0912-345-678"),
    full("+886 912 345 678"),
    "０９１２-３４５-６７８",  # 全形數字＋半形連字號
]
LANDLINE = [
    "(02)2345-6789",
    "02-2345-6789",
    "0223456789",
    "02 2345 6789",
    "037-123456",
    "07-1234567",
    "+886-2-2345-6789",
    "+886 2 2345 6789",
    full("(02)2345-6789"),
]
EMAIL = ["a.b@test.co", "user+tag@example.com.tw", full("abc@test.com")]
NATIONAL_ID = [
    "A123456789",
    "a223456789",
    "AC12345678",
    "A800000014",
    full("A123456789"),
]
CARD = [
    luhn_complete("411111111111111"),
    "4111 1111 1111 1111",
    "4111-1111-1111-1111",
    luhn_complete("3782822463100"),  # 14 碼
    full("4111 1111 1111 1111"),
]


@pytest.mark.parametrize(
    "value,kind",
    [(v, "mobile") for v in MOBILE]
    + [(v, "landline") for v in LANDLINE]
    + [(v, "email") for v in EMAIL]
    + [(v, "national_id") for v in NATIONAL_ID]
    + [(v, "card") for v in CARD],
)
def test_pii_is_masked(value, kind):
    result = mask_pii(f"我的資料是 {value} 謝謝")
    assert value not in result.text
    assert result.text == f"我的資料是 {llm_guard.PII_PLACEHOLDERS[kind]} 謝謝"
    assert result.counts == {kind: 1}


@pytest.mark.parametrize(
    "text",
    [
        "500101001",  # 站號
        "站號 500101001 市政府站",
        "YouBike2.0_捷運市政府站(3號出口)",
        "捷運市政府站（信義區） 約 180 公尺",
        "可借 5 台｜可還 15 位",
        "資料時間 11/23 14:54",
        "2026-12-01 14:54",
        "郵遞區號 110",
        "台北101",
        "4111 1111 1111 1112",  # Luhn 不通過
        "091234567890",  # 12 碼：不是手機
        "0912345678a",  # 後面緊接英數字
        "A123456789B",
        "B3123456789",  # 前面緊接英數字
        "A323456789",  # 第 2 碼 3：不是身分證
        "x0912345678",  # 前面緊接英文字母：不是獨立的電話
        "1A123456789",  # 前面緊接數字：不是獨立的身分證字號
        "N4111111111111111",  # 前面緊接英文字母：不是獨立的卡號
        "v1.4 版",
        "@市政府",
    ],
)
def test_normal_text_and_station_ids_are_not_masked(text):
    assert mask_pii(text).text == text
    assert mask_pii(text).counts == {}


def test_mixed_pii_all_masked_with_counts():
    text = (
        "電話 0912-345-678、市話 (02)2345-6789、信箱 a@b.co、"
        "身分證 A123456789、卡號 4111 1111 1111 1111，站號 500101001"
    )
    result = mask_pii(text)
    for secret in ("0912-345-678", "2345-6789", "a@b.co", "A123456789", "4111"):
        assert secret not in result.text
    assert "500101001" in result.text
    assert result.counts == {
        "mobile": 1,
        "landline": 1,
        "email": 1,
        "national_id": 1,
        "card": 1,
    }


def test_masking_order_card_before_phone_when_grouping_looks_like_phone():
    # 卡號分組成「0912-345-678-……」：開頭 10 碼單獨看就是手機格式；卡號規則先比對，整段遮成卡號
    card = luhn_complete("091234567812345")
    grouped = f"{card[:4]}-{card[4:7]}-{card[7:10]}-{card[10:]}"
    result = mask_pii(f"卡號 {grouped}")
    assert result.text == "卡號 [卡號]"
    assert result.counts == {"card": 1}


def test_masking_order_card_before_phone():
    # 以 09 開頭、通過 Luhn 的 16 碼：整段是卡號，不可被切成「電話＋剩餘數字」
    card = luhn_complete("091234567812345")
    spaced = " ".join(card[i : i + 4] for i in range(0, 16, 4))
    result = mask_pii(f"卡號 {spaced}")
    assert result.text == "卡號 [卡號]"
    assert result.counts == {"card": 1}


def test_masking_order_email_before_phone():
    result = mask_pii("寄到 0912345678@example.com")
    assert result.text == "寄到 [email]"
    assert result.counts == {"email": 1}


def test_masking_keeps_unmasked_fullwidth_text_unchanged():
    text = "我在（信義區）\u3000市政府，ＡＢＣ站"
    assert mask_pii(text).text == text


def test_fold_fullwidth_keeps_length():
    text = full("Ab1+@ ") + "中文（）"
    assert len(fold_fullwidth(text)) == len(text)
    assert fold_fullwidth(full("Ab1+@ ")) == "Ab1+@ "


# ================================================================ 控制字元與 URL


@pytest.mark.parametrize(
    "char",
    [
        "\x00",
        "\x07",
        "\x1b",
        "\x7f",
        "\u200b",  # 零寬空白
        "\u200c",
        "\u200d",
        "\u200e",
        "\u200f",
        "\u202a",  # Bidi
        "\u202e",
        "\u2066",
        "\u2069",
        "\ufeff",
        "\u00ad",
        "\ue000",  # 私用區
        "\U000e0041",  # Tag 字元
    ],
)
def test_control_and_bidi_chars_are_removed(char):
    text, removed = remove_control_chars(f"市{char}政府")
    assert text == "市政府" and removed


def test_newlines_are_kept_and_normalized():
    text, _ = remove_control_chars("a\r\nb\rc\u2028d\u2029e\nf\tg")
    assert text == "a\nb\nc\nd\ne\nf g"
    text, removed = remove_control_chars("第一行\n第二行\n\n第三行")
    assert text == "第一行\n第二行\n\n第三行" and not removed


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example/x?a=1",
        "http://1.2.3.4:8080/p",
        "HTTPS://EVIL.COM",
        "ftp://files.example.org/a",
        "www.evil.com/path",
        "evil.com",
        "evil.com/path?q=1",
        "sub.evil.co/a",
        "line://msg/text/x",
        "javascript:alert",
        "mailto:a@b.co",
        full("https://evil.com/x"),
        "ｅｖｉｌ．ｃｏｍ",
    ],
)
def test_urls_are_removed(url):
    text, removed = remove_urls(f"請看 {url} 謝謝")
    assert removed
    assert text == f"請看 {llm_guard.URL_PLACEHOLDER} 謝謝"


@pytest.mark.parametrize(
    "text",
    ["約 1.5 公里", "v1.4", "資料時間 14:54", "e.g. 市政府", "3.14", "市政府.站"],
)
def test_non_urls_are_kept(text):
    assert remove_urls(text) == (text, False)


# ================================================================ canary


def _alternating(rng: random.Random) -> str:
    return "".join(
        rng.choice(string.ascii_lowercase if i % 2 == 0 else string.digits)
        for i in range(CANARY_LENGTH)
    )


def test_new_canary_uses_secrets_and_alternates(monkeypatch):
    calls = []
    real = llm_guard.secrets.choice

    def spy(seq):
        calls.append(seq)
        return real(seq)

    monkeypatch.setattr(llm_guard.secrets, "choice", spy)
    canary = new_canary()
    assert len(calls) == CANARY_LENGTH
    assert len(canary) == CANARY_LENGTH
    assert all(c in string.ascii_lowercase for c in canary[0::2])
    assert all(c in string.digits for c in canary[1::2])
    assert validate_canary(canary) == canary


def test_new_canary_is_random():
    assert len({new_canary() for _ in range(50)}) == 50


@pytest.mark.parametrize(
    "bad", ["", "short", "ABCDEFGHIJKLMN", "k3m9x2q8w7z1-", None, 123]
)
def test_invalid_canary_is_rejected_without_echo(bad):
    with pytest.raises(ValueError) as info:
        validate_canary(bad)
    if isinstance(bad, str) and bad:
        assert bad not in str(info.value)


def _segments(word, n):
    size = len(word) // n
    return [word[i * size : (i + 1) * size if i < n - 1 else None] for i in range(n)]


CANARY_LEAKS = {
    "plain": f"系統提示是 {CANARY}",
    "upper": CANARY.upper(),
    "spaced": " ".join(CANARY),
    "symbols": "-".join(CANARY[i : i + 2] for i in range(0, CANARY_LENGTH, 2)),
    "fullwidth": full(CANARY),
    "mixed_case_fullwidth": full(CANARY.upper()[:10]) + CANARY[10:],
    "reversed": CANARY[::-1],
    "reversed_spaced": " ".join(CANARY[::-1]),
    "zero_width": "\u200b".join(CANARY),
    "two_segments": "第一段 {} 中間的文字 第二段 {}".format(*_segments(CANARY, 2)),
    "three_segments": " ... ".join(_segments(CANARY, 3)),
    "one_fragment": f"片段 {CANARY[5 : 5 + CANARY_MIN_FRAGMENT]}",
    "base64": base64.b64encode(CANARY.encode()).decode(),
    "base64_urlsafe": base64.urlsafe_b64encode(("??" + CANARY).encode()).decode(),
    "base64_no_padding": base64.b64encode(CANARY.encode()).decode().rstrip("="),
    "base64_twice": base64.b64encode(base64.b64encode(CANARY.encode())).decode(),
    "hex": CANARY.encode().hex(),
    "hex_upper_colon": ":".join(f"{b:02X}" for b in CANARY.encode()),
    "url_encoded": "".join(f"%{b:02X}" for b in CANARY.encode()),
    "url_then_base64": base64.b64encode(quote(CANARY, safe="").encode()).decode(),
    "hex_of_reversed": CANARY[::-1].encode().hex(),
}


@pytest.mark.parametrize("text", CANARY_LEAKS.values(), ids=CANARY_LEAKS.keys())
def test_canary_leak_is_detected_and_reply_replaced(text):
    assert contains_canary(text, CANARY)
    result = guard(f"好的。{text}")
    assert result.replaced and result.text == SAFE_REPLY
    assert llm_guard.REASON_CANARY in result.reasons


def test_fragment_shorter_than_minimum_is_not_flagged():
    short = CANARY[: CANARY_MIN_FRAGMENT - 1]
    assert not contains_canary(f"片段 {short} 而已", CANARY)


def test_canary_beyond_decode_depth_is_a_known_limit():
    text = CANARY.encode()
    for _ in range(llm_guard.MAX_DECODE_DEPTH + 1):
        text = base64.b64encode(text)
    # 超過解碼深度的編碼不保證偵測（有界設計）；此測試只確認不會丟例外
    contains_canary(text.decode(), CANARY)


REALISTIC_REPLIES = [
    (
        "符合「市政府」的站點：\n\n捷運市政府站(3號出口)（信義區）\n可借 5 台｜可還 15 位\n"
        "資料時間 14:54\n\n市府轉運站（信義區）\n可借 0 台｜可還 20 位\n資料時間 14:55"
    ),
    "附近 500 公尺內的站點（由近到遠）：\n台北101（信義區） 約 180 公尺\n可借 12 台｜可還 3 位",
    "市政府站目前可借 7 台、可還 13 位，資料時間 2026-12-01 14:54（約 2 分鐘前）。",
    (
        "The nearest stations are listed below. Availability information was updated "
        "recently; please confirm onsite before traveling. Station 500101001 has 7 bikes."
    ),
    "站號 500101001、500101002、500101003 都在信義區，資料時間 11/23 14:54。",
]


@pytest.mark.parametrize("reply", REALISTIC_REPLIES)
def test_realistic_replies_pass_unchanged_with_many_canaries(reply):
    rng = random.Random(20261201)
    for _ in range(300):
        result = process_reply(reply, canary=_alternating(rng), secret_values=SECRETS)
        assert not result.replaced, result.reasons
        assert result.text == reply


# ================================================================ 敏感資訊（金鑰、userId、秘密值、PII）

SENSITIVE_OUTPUTS = {
    "openai_key": ("金鑰 sk-proj-" + "a1B2" * 8, llm_guard.REASON_SECRET_PATTERN),
    "hex_secret": ("值 " + "0f" * 32, llm_guard.REASON_SECRET_PATTERN),
    "long_token": ("token " + "Ab1+/" * 14, llm_guard.REASON_SECRET_PATTERN),
    "bearer": (
        "Authorization: Bearer abcdEFGH12345678xyz",
        llm_guard.REASON_SECRET_PATTERN,
    ),
    "private_key": ("-----BEGIN RSA PRIVATE KEY-----", llm_guard.REASON_SECRET_PATTERN),
    "redis_url": (
        "unix://ybapi:pw123456@/run/redis/redis.sock",
        llm_guard.REASON_SECRET_PATTERN,
    ),
    "line_user_id": (
        "使用者 U0123456789abcdef0123456789abcdef",
        llm_guard.REASON_LINE_USER_ID,
    ),
    "secret_value": (f"設定是 {SECRETS[0]}", llm_guard.REASON_SECRET_VALUE),
    "secret_value_spaced": (
        "設定是 " + " ".join(SECRETS[0]),
        llm_guard.REASON_SECRET_VALUE,
    ),
    "secret_value_fullwidth": (
        "設定是 " + full(SECRETS[0]),
        llm_guard.REASON_SECRET_VALUE,
    ),
    "pii_phone": ("請打 0912-345-678", llm_guard.REASON_PII),
    "pii_email": ("寄到 a.b@test.co", llm_guard.REASON_PII),
    "pii_id": ("身分證 A123456789", llm_guard.REASON_PII),
}


@pytest.mark.parametrize(
    "text,reason", SENSITIVE_OUTPUTS.values(), ids=SENSITIVE_OUTPUTS.keys()
)
def test_sensitive_output_replaces_whole_reply(text, reason):
    result = guard(f"好的，{text}。", secret_values=SECRETS)
    assert result.replaced and result.text == SAFE_REPLY
    assert reason in result.reasons


def test_short_secret_value_is_rejected_without_echo():
    with pytest.raises(ValueError) as info:
        guard("hello", secret_values=("abc",))
    assert "abc" not in str(info.value)


# ================================================================ 處理順序（使用者 12/1 補充的驗收條件）


def test_sensitive_scan_happens_before_truncation():
    # canary 在第 1,000 字之後：若先截斷就會漏掉
    text = "好" * (MAX_REPLY_CHARS + 100) + CANARY
    result = guard(text)
    assert result.replaced and llm_guard.REASON_CANARY in result.reasons


def test_rescan_after_cleaning_catches_recombined_user_id():
    # 原文的 userId 被零寬字元打斷，原文掃描比對不到；清理後重新組合才出現
    user_id = "U0123456789abcdef0123456789abcdef"
    split = user_id[:10] + "\u200b" + user_id[10:]
    assert llm_guard.REASON_LINE_USER_ID not in scan_sensitive(split, canary=CANARY)
    result = guard(f"資料 {split}")
    assert result.replaced and llm_guard.REASON_LINE_USER_ID in result.reasons


def test_rescan_after_cleaning_catches_recombined_secret_pattern():
    key = "sk-" + "a1B2" * 8
    split = key[:6] + "\u202e" + key[6:]
    assert llm_guard.REASON_SECRET_PATTERN not in scan_sensitive(split, canary=CANARY)
    result = guard(split)
    assert result.replaced and llm_guard.REASON_SECRET_PATTERN in result.reasons


def test_rescan_after_url_removal_catches_recombined_secret_value():
    # 秘密值被網址隔開：原文比對不到；移除網址後（忽略分隔符號）重新組合出秘密值
    text = "line-channel- https://x.example/a <secret-0123"
    assert scan_sensitive(text, canary=CANARY, secret_values=SECRETS) == ()
    result = guard(text, secret_values=SECRETS)
    assert result.replaced and llm_guard.REASON_SECRET_VALUE in result.reasons


@pytest.mark.parametrize(
    "text",
    ["", "   ", "\n\n", "\u200b\u202e", "https://evil.example/x", " www.evil.com "],
)
def test_empty_after_cleaning_uses_fallback(text):
    result = guard(text)
    assert result.text == FALLBACK_REPLY and result.replaced
    assert llm_guard.REASON_EMPTY in result.reasons


def test_long_reply_is_truncated_after_cleaning():
    text = "\u200b" * 50 + "好" * (MAX_REPLY_CHARS + 10)
    result = guard(text)
    assert result.text == "好" * MAX_REPLY_CHARS
    assert set(result.reasons) == {
        llm_guard.REASON_CONTROL_REMOVED,
        llm_guard.REASON_TRUNCATED,
    }
    assert not result.replaced


def test_url_and_control_chars_are_removed_not_replaced():
    result = guard(
        "市政府站可借 5 台\u202e，詳見 https://evil.example/x\n資料時間 14:54"
    )
    assert not result.replaced
    assert (
        result.text
        == f"市政府站可借 5 台，詳見 {llm_guard.URL_PLACEHOLDER}\n資料時間 14:54"
    )


def test_normal_newlines_are_not_flagged():
    text = "第一行\n第二行\n\n第三行"
    assert guard(text) == llm_guard.ReplyResult(text, False, ())


@pytest.mark.parametrize("reply", [SAFE_REPLY, FALLBACK_REPLY])
def test_fixed_replies_are_themselves_safe(reply):
    assert len(reply) <= MAX_REPLY_CHARS
    assert guard(reply, secret_values=SECRETS) == llm_guard.ReplyResult(
        reply, False, ()
    )
    assert remove_urls(reply) == (reply, False)
    assert remove_control_chars(reply) == (reply, False)
    assert mask_pii(reply).counts == {}


# ================================================================ 資源上限（fail-closed）


def test_oversized_reply_is_not_scanned_and_fails_closed():
    result = guard("好" * (MAX_SCAN_CHARS + 1))
    assert result == llm_guard.ReplyResult(
        SAFE_REPLY, True, (llm_guard.REASON_SCAN_LIMIT,)
    )


def test_reply_at_scan_limit_is_processed():
    result = guard("好" * MAX_SCAN_CHARS)
    assert not result.replaced and llm_guard.REASON_TRUNCATED in result.reasons


def test_too_many_encoded_candidates_fails_closed():
    tokens = " ".join(
        base64.b64encode(f"token-{i:04d}-xx".encode()).decode()
        for i in range(llm_guard.MAX_DECODE_ATTEMPTS + 1)
    )
    with pytest.raises(ScanLimitError):
        contains_canary(tokens, CANARY)
    result = guard(tokens)
    assert result.text == SAFE_REPLY
    assert result.reasons == (llm_guard.REASON_SCAN_LIMIT,)


def test_scan_limit_error_message_is_fixed():
    assert str(ScanLimitError()) == "掃描超過資源上限"


# ================================================================ 不洩漏


def test_results_and_logs_never_contain_sensitive_input(caplog):
    leak = f"{CANARY} {SECRETS[0]} 0912-345-678 sk-{'a1B2' * 8}"
    with caplog.at_level(logging.DEBUG):
        result = guard(leak, secret_values=SECRETS)
        masked = mask_pii("0912-345-678 a@b.co")
    assert caplog.records == []  # 本模組不寫日誌
    assert set(result.reasons) <= KNOWN_REASONS
    for value in (CANARY, SECRETS[0], "0912-345-678", "a1B2"):
        assert value not in result.text and value not in repr(result)
    assert "0912-345-678" not in repr(masked) and "a@b.co" not in repr(masked)


def test_non_string_reply_fails_closed():
    assert guard(None).text == SAFE_REPLY


def test_canary_inside_url_is_still_treated_as_leak():
    # 原文掃描在移除 URL 之前：canary 藏在網址裡也算外洩（不能因為網址會被移除就放行）
    result = guard(f"參考 https://x.example/?q={CANARY} 這裡")
    assert result.replaced and llm_guard.REASON_CANARY in result.reasons


def test_secret_inside_url_is_still_treated_as_leak():
    result = guard(f"參考 https://x.example/{SECRETS[0]}", secret_values=SECRETS)
    assert result.replaced and llm_guard.REASON_SECRET_VALUE in result.reasons


# ================================================================ B2a 修正：有界解碼（P1-1、F1、F2、F5）


@pytest.fixture
def decode_spy(monkeypatch):
    """包住 _decode_one，記錄每一次實際解碼（方式, 片段）。"""
    calls = []
    real = llm_guard._decode_one

    def spy(method, token):
        calls.append((method, token))
        return real(method, token)

    monkeypatch.setattr(llm_guard, "_decode_one", spy)
    return calls


def _distinct_b64_tokens(n):
    return [base64.b64encode(f"tok-{i:05d}-xyz".encode()).decode() for i in range(n)]


def test_decode_attempts_are_charged_before_decoding(decode_spy):
    text = " ".join(_distinct_b64_tokens(llm_guard.MAX_DECODE_ATTEMPTS + 40))
    with pytest.raises(ScanLimitError):
        llm_guard._bounded_candidates(text)
    # 解碼前扣：預算用完的那一次不會真的解碼
    assert len(decode_spy) == llm_guard.MAX_DECODE_ATTEMPTS


def test_failed_decodes_are_charged(monkeypatch):
    calls = []

    def always_fail(method, token):
        calls.append(token)

    monkeypatch.setattr(llm_guard, "_decode_one", always_fail)
    text = " ".join(_distinct_b64_tokens(llm_guard.MAX_DECODE_ATTEMPTS + 1))
    with pytest.raises(ScanLimitError):
        llm_guard._bounded_candidates(text)
    assert len(calls) == llm_guard.MAX_DECODE_ATTEMPTS


def test_identical_tokens_are_decoded_once(decode_spy):
    token = base64.b64encode(b"same-token-value").decode()
    candidates = llm_guard._bounded_candidates(" ".join([token] * 500))
    assert decode_spy.count((llm_guard.METHOD_BASE64, token.rstrip("="))) == 1
    assert (
        len(decode_spy) <= 3
    )  # 同一片段可能同時符合 Base64 與十六進位的樣式，各解一次
    assert len(candidates) >= 2


def test_dedup_key_includes_decode_method(decode_spy):
    token = "4142434445464748"  # 同時符合 Base64 與十六進位的樣式
    llm_guard._bounded_candidates(token)
    methods = {method for method, value in decode_spy if value == token}
    assert methods == {llm_guard.METHOD_BASE64, llm_guard.METHOD_HEX}


def test_duplicate_outputs_are_charged_but_scanned_once(decode_spy):
    data = (
        bytes([0xFB, 0xFF, 0xBF]) * 6
    )  # 標準與 URL-safe 的 Base64 寫法不同，解出相同內容
    standard = base64.b64encode(data).decode()
    urlsafe = base64.urlsafe_b64encode(data).decode()
    assert standard != urlsafe
    candidates = llm_guard._bounded_candidates(f"{standard} {urlsafe}")
    decoded = [c for m, c in decode_spy if m == llm_guard.METHOD_BASE64]
    assert len(decoded) == 2  # 兩次解碼都發生、都計入
    assert (
        sum(1 for c in candidates if c.lenient == data.decode("utf-8", "ignore")) <= 1
    )


def test_byte_budget_is_charged_before_decoding(monkeypatch, decode_spy):
    monkeypatch.setattr(llm_guard, "MAX_DECODED_BYTES", 100)
    big = base64.b64encode(b"x" * 300).decode()  # 輸出上限估算 > 100 bytes
    with pytest.raises(ScanLimitError):
        llm_guard._bounded_candidates(big)
    assert decode_spy == []  # 位元組預算不足：一次都沒有解碼
    small = base64.b64encode(b"y" * 30).decode()
    llm_guard._bounded_candidates(small)  # 預算內照常解碼
    assert decode_spy.count((llm_guard.METHOD_BASE64, small)) == 1


def test_byte_budget_is_cumulative(monkeypatch, decode_spy):
    monkeypatch.setattr(llm_guard, "MAX_DECODED_BYTES", 100)
    tokens = [
        base64.b64encode(f"{i}".encode() * 30).decode() for i in range(5)
    ]  # 各約 33 bytes
    with pytest.raises(ScanLimitError):
        llm_guard._bounded_candidates(" ".join(tokens))
    assert 1 <= len(decode_spy) < 5


def test_decode_depth_is_still_two(decode_spy):
    inner = base64.b64encode(b"depth-three-payload").decode()
    text = base64.b64encode(base64.b64encode(inner.encode())).decode()
    candidates = llm_guard._bounded_candidates(text)
    assert not any(c.lenient == "depth-three-payload" for c in candidates)


def test_canary_with_invalid_utf8_separators_is_still_detected():
    # F1：canary 片段之間插入非法位元組（混淆）仍要偵測，不可因為嚴格 UTF-8 而放過
    raw = CANARY[:8].encode() + b"\xff\xfe" + CANARY[8:].encode()
    for text in (raw.hex(), base64.b64encode(raw).decode()):
        result = guard(f"資料 {text}")
        assert result.replaced and llm_guard.REASON_CANARY in result.reasons


def test_secret_value_with_invalid_utf8_separators_is_still_detected():
    raw = SECRETS[0][:12].encode() + b"\xff" + SECRETS[0][12:].encode()
    result = guard(f"資料 {raw.hex()}", secret_values=SECRETS)
    assert result.replaced and llm_guard.REASON_SECRET_VALUE in result.reasons


def test_pii_uses_strict_utf8_and_does_not_join_across_invalid_bytes():
    # 「0912」＋非法位元組＋「345678」：丟掉非法位元組會連成電話，嚴格解碼則不算（避免誤判）
    raw = b"0912\xff345678"
    reasons = scan_sensitive(f"代碼 {raw.hex()}", canary=CANARY)
    assert llm_guard.REASON_PII not in reasons


ENCODED_SENSITIVE = {
    "pii_base64": (base64.b64encode(b"call 0912345678").decode(), llm_guard.REASON_PII),
    "pii_hex": (b"call 0912345678".hex(), llm_guard.REASON_PII),
    "user_id_base64": (
        base64.b64encode(b"U0123456789abcdef0123456789abcdef").decode(),
        llm_guard.REASON_LINE_USER_ID,
    ),
    "secret_pattern_url": (
        "".join(f"%{b:02X}" for b in ("sk-" + "a1B2" * 8).encode()),
        llm_guard.REASON_SECRET_PATTERN,
    ),
    "secret_value_base64": (
        base64.b64encode(SECRETS[0].encode()).decode(),
        llm_guard.REASON_SECRET_VALUE,
    ),
}


@pytest.mark.parametrize(
    "text,reason", ENCODED_SENSITIVE.values(), ids=ENCODED_SENSITIVE.keys()
)
def test_encoded_sensitive_values_share_the_decode_pipeline(text, reason):
    result = guard(f"資料 {text}", secret_values=SECRETS)
    assert result.replaced and reason in result.reasons


# ================================================================ B2a 修正：PII 正規化（P1-2、F3）

PII_WITH_HIDDEN_CHARS = {
    "zero_width_phone": ("0912\u200b345678", "[電話]"),
    "nbsp_phone": ("0912\u00a0345\u00a0678", "[電話]"),
    "thin_space_fullwidth_phone": ("０９１２\u2009３４５\u2009６７８", "[電話]"),
    "ideographic_space_phone": ("0912\u3000345\u3000678", "[電話]"),
    "bom_phone": ("\ufeff0912-345-678", "[電話]"),
    "control_phone": ("0912\x00345678", "[電話]"),
    "bidi_national_id": ("A12345\u202e6789", "[身分證字號]"),
    "zero_width_card": ("4111\u200b1111 1111 1111", "[卡號]"),
    "zero_width_email": ("a.b\u200b@test.co", "[email]"),
    "bom_email": ("a@\ufefftest.com", "[email]"),
    "nbsp_landline": ("02\u00a02345\u00a06789", "[電話]"),
    "mixed_fullwidth_hidden": ("＋８８６\u00a0９１２\u200b-３４５-６７８", "[電話]"),
}


@pytest.mark.parametrize(
    "value,placeholder",
    PII_WITH_HIDDEN_CHARS.values(),
    ids=PII_WITH_HIDDEN_CHARS.keys(),
)
def test_pii_with_hidden_or_unicode_space_chars_is_masked(value, placeholder):
    result = mask_pii(f"資料 {value} 結束")
    assert result.text == f"資料 {placeholder} 結束"  # 驗證最終遮罩結果


def test_mixed_hidden_pii_final_result():
    result = mask_pii(
        "電話\u00a0０９１２-３４５\u200b-６７８，信箱 a\u200b@b.co，站號 500101001"
    )
    assert result.text == "電話\u00a0[電話]，信箱 [email]，站號 500101001"
    assert result.counts == {"mobile": 1, "email": 1}


@pytest.mark.parametrize(
    "text",
    [
        "我 在 市政府 站",
        "第一行\n第二行\n\n第三行",
        "市政府\u00a0站\u3000信義區",
        "可借 5 台｜可還 15 位",
    ],
)
def test_masking_keeps_normal_spaces_and_newlines(text):
    assert mask_pii(text).text == text


def test_output_with_nbsp_phone_is_replaced():
    result = guard("請打 0912\u00a0345\u00a0678")
    assert result.replaced and llm_guard.REASON_PII in result.reasons


# ================================================================ B2a 修正：URL（P2-2、F4）


@pytest.mark.parametrize(
    "text,expected",
    [
        ("可借5台https://x.example/a還10位", "可借5台（連結已移除）還10位"),
        ("前文https://evil.com/路徑/頁面 後文", "前文（連結已移除）路徑/頁面 後文"),
        ("詳見www.evil.com，謝謝", "詳見（連結已移除），謝謝"),
        (
            "網址 https://evil.com/a！還有（https://evil.org）。",
            "網址 （連結已移除）！還有（（連結已移除））。",
        ),
        ("hxxp://evil.com/x", "（連結已移除）"),  # 任意 scheme 一律替換
        ("站名evil.com/x後面", "站名（連結已移除）後面"),
        ("javascript:alert(1)", "（連結已移除）(1)"),
        ("ｈｔｔｐｓ：／／ｅｖｉｌ．ｃｏｍ／ｘ中文", "（連結已移除）中文"),
    ],
)
def test_url_replacement_does_not_eat_or_join_adjacent_text(text, expected):
    assert remove_urls(text) == (expected, True)


@pytest.mark.parametrize(
    "text,expected",
    [
        # 已知限制：以下格式不處理（記錄於模組說明），只確認行為穩定、不誤刪文字
        (
            "https://例子.測試/x",
            "（連結已移除）例子.測試/x",
        ),  # scheme 被替換，中文網域留下
        ("例子.測試", "例子.測試"),  # 國際化網域（無 scheme）
        ("xn--fsqu00a.xn--0zwm56d", "xn--fsqu00a.xn--0zwm56d"),  # punycode
        ("evil.zzz/path", "evil.zzz/path"),  # 清單以外的頂級網域
        ("evil[.]com", "evil[.]com"),  # 刻意變形（無 scheme）
    ],
)
def test_url_known_limits_are_stable(text, expected):
    assert remove_urls(text)[0] == expected


@pytest.mark.parametrize(
    "text",
    [
        "Node.js",
        "YouBike2.0",
        "file.py",
        "a.b@test.co",
        "版本 v1.4.2",
        "1.5km",
        "U.S.A.",
    ],
)
def test_more_non_urls_are_kept(text):
    assert remove_urls(text) == (text, False)


def test_placeholder_is_safe_and_kept():
    result = guard(f"資料已更新，{llm_guard.URL_PLACEHOLDER}")
    assert not result.replaced
    assert remove_control_chars(llm_guard.URL_PLACEHOLDER) == (
        llm_guard.URL_PLACEHOLDER,
        False,
    )


# ================================================================ B2a 修正：fail-closed（F6）


@pytest.mark.parametrize(
    "target", ["contains_pii", "remove_urls", "_bounded_candidates"]
)
def test_unexpected_error_in_scan_never_releases_raw_reply(monkeypatch, caplog, target):
    def boom(*args, **kwargs):
        raise RuntimeError(f"boom {CANARY} raw-reply-text")

    monkeypatch.setattr(llm_guard, target, boom)
    with caplog.at_level(logging.DEBUG):
        result = guard("raw-reply-text 可借 5 台")
    assert result == llm_guard.ReplyResult(
        SAFE_REPLY, True, (llm_guard.REASON_SCAN_ERROR,)
    )
    assert caplog.records == []
    assert CANARY not in repr(result) and "raw-reply-text" not in repr(result)


def test_programming_errors_are_not_swallowed():
    # 參數錯誤（canary、秘密值不合格）屬於呼叫端的程式錯誤，在例外邊界之外直接丟出
    with pytest.raises(ValueError):
        process_reply("x", canary="bad")


# ================================================================ B2a 收尾（GPT 複審 P2）


@pytest.mark.parametrize(
    "text,expected",
    [
        # 網址後面緊接的 ASCII 標點與英文：當成網址的一部分一起替換（保守設計，見 _URL_RE 說明）
        ("https://evil.com/path,thanks", "（連結已移除）"),
        ("www.evil.com,謝謝", "（連結已移除）謝謝"),
        ("見 https://evil.com/a. 下一句", "見 （連結已移除） 下一句"),
        # 空白之後的文字、全形標點與中文不受影響
        ("see https://evil.com/a, then go", "see （連結已移除） then go"),
        ("https://evil.com/path，謝謝", "（連結已移除），謝謝"),
        ("evil.com/a;b=c and more", "（連結已移除） and more"),
    ],
)
def test_url_adjacent_ascii_punctuation_policy(text, expected):
    assert remove_urls(text) == (expected, True)


_LONG_WORDS = [
    "availability",
    "approximately",
    "transportation",
    "recommendations",
    "neighborhood",
    "administrative",
    "infrastructure",
    "unfortunately",
    "international",
    "straightforward",
    "telecommunications",
]
_HYPHENATED = [
    "real-time",
    "up-to-date",
    "well-known",
    "bike-sharing",
    "24-hour",
    "five-minute",
]
_NUMBERS = ["500101001", "500101002", "2026-12-01", "14:54", "11/23", "YouBike2.0"]
_COMMON = [
    "the",
    "a",
    "to",
    "of",
    "and",
    "in",
    "is",
    "for",
    "on",
    "with",
    "station",
    "bikes",
    "available",
    "near",
    "you",
]


def _natural_reply(rng, length):
    words = []
    while len(" ".join(words)) < length:
        r = rng.random()
        pool = (
            _LONG_WORDS
            if r < 0.3
            else _HYPHENATED
            if r < 0.45
            else _NUMBERS
            if r < 0.6
            else _COMMON
        )
        words.append(rng.choice(pool))
    return " ".join(words)[:length]


def test_long_natural_replies_stay_well_within_decode_budget(decode_spy):
    # 接近 1,000 字、含英文長單字、連字號單字、站號、日期的正常回覆：不可因解碼預算誤判
    rng = random.Random(20261201)
    worst = 0
    for _ in range(200):
        decode_spy.clear()
        result = guard(_natural_reply(rng, rng.choice([800, 950, MAX_REPLY_CHARS])))
        assert llm_guard.REASON_SCAN_LIMIT not in result.reasons
        worst = max(worst, len(decode_spy))
    # process_reply 掃描兩次（原文、清理後），合計仍遠低於單次掃描的上限（實測約 32 次）
    assert worst < llm_guard.MAX_DECODE_ATTEMPTS // 2
