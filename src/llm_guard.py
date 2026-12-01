"""LLM 安全邊界（B2a）：送往模型前的 PII 遮罩（定版 v1.4 8.5-3）與模型輸出處理（8.6.3、8.6.5）。

本模組是純函式，不連網、不呼叫 OpenAI、不寫日誌。回傳值只含原因代碼，不含原文。

一、輸入：mask_pii()
- 遮罩台灣手機、市話（含 +886）、email、身分證／居留證字號、信用卡號（13～19 碼且通過 Luhn）。
- 比對前先把全形英數與符號「一對一」轉成半形（長度不變），所以全形數字、全形 @、全形 + 也能被找到；
  沒有被遮罩的部分保持使用者原本的寫法（不改全形中文標點）。
- 順序：email → 信用卡 → 身分證 → 手機 → 市話。長的、結構明確的先遮，避免短規則先吃掉一部分
  （例如信用卡號裡的一段被當成電話）。數字前後不可緊接英數字，站號（9 碼、不以 0 開頭）不會被誤判。

二、輸出：process_reply()，順序固定（8.6.3，2026-12-01 使用者確認）：
1. 掃描上限：原文超過 MAX_SCAN_CHARS → 不掃描，直接回 SAFE_REPLY（fail-closed）。
2. 對原文掃描敏感資訊（canary、金鑰樣式、LINE userId、呼叫端給的秘密值、PII）。命中 → 整則改為 SAFE_REPLY。
3. 清理：換行統一為 \\n；移除控制字元、格式字元（零寬、Bidi 方向控制等）、私用區字元；移除 URL。
4. 對清理後的文字再掃描一次（避免移除零寬字元後重新組合出 canary 或金鑰）。命中 → SAFE_REPLY。
5. 截斷到 MAX_REPLY_CHARS（敏感資訊偵測都在截斷之前完成）。
6. 結果為空或只有空白 → FALLBACK_REPLY。

三、canary（8.6.5）
- new_canary() 以 secrets 產生 20 個字元，字母與數字交錯（a1b2…）；測試可注入固定值。
  交錯是為了避免誤判：偵測時會把文字中的英數字串接起來比對，站點回覆裡大量的數字（車數、時間）
  串起來可能剛好等於一段全數字的片段；交錯後每個 6 字元片段都同時含 3 個字母與 3 個數字，
  正常文字幾乎不會出現。熵：26^10 × 10^10 ≈ 1.4 × 10^24。
- 偵測範圍（有界，不追求任意變形）：
  - 變形：NFKC（全形→半形）、大小寫、插入空白或符號（只保留英數字後比對）、整串反轉。
  - 分段：任何長度 ≥ CANARY_MIN_FRAGMENT 的連續片段出現即算外洩（每則回覆各自檢查）。
  - 編碼：Base64（含 URL-safe）、十六進位、URL 百分比編碼；解碼深度最多 MAX_DECODE_DEPTH 層，
    每次掃描最多解碼 MAX_DECODE_CANDIDATES 個片段，超過上限 → fail-closed。
"""

from __future__ import annotations

import base64
import binascii
import re
import secrets
import string
import unicodedata
from dataclasses import dataclass
from urllib.parse import unquote

# ---------------------------------------------------------------- 常數

MAX_INPUT_CHARS = 200  # 使用者訊息送模型前的上限（B2b 使用；本模組只提供常數）
MAX_REPLY_CHARS = 1000  # 模型回覆的上限（LINE 上限 5,000）
MAX_SCAN_CHARS = 20_000  # 輸出掃描的原文上限；超過時不掃描、直接 fail-closed

CANARY_LENGTH = 20
CANARY_ALPHABET = string.ascii_lowercase + string.digits
CANARY_MIN_FRAGMENT = 6  # 片段至少幾個字元才比對（36^6 ≈ 2.2e9，誤判機率極低）
MAX_DECODE_DEPTH = 2
MAX_DECODE_CANDIDATES = 128
MIN_ENCODED_TOKEN = 8  # 少於這個長度的 Base64／十六進位片段不解碼
MAX_ENCODED_TOKEN = 4096

SAFE_REPLY = "抱歉，這個問題我無法回答。可以直接輸入站名，或傳送位置查詢附近站點。"
FALLBACK_REPLY = "抱歉，目前無法產生回覆。可以直接輸入站名，或傳送位置查詢附近站點。"

# 遮罩後的替代文字（不含原始值）
PII_PLACEHOLDERS = {
    "email": "[email]",
    "card": "[卡號]",
    "national_id": "[身分證字號]",
    "mobile": "[電話]",
    "landline": "[電話]",
}

# 原因代碼（只放代碼，不放原文）
REASON_SCAN_LIMIT = "scan_limit"
REASON_CANARY = "canary"
REASON_SECRET_PATTERN = "secret_pattern"
REASON_SECRET_VALUE = "secret_value"
REASON_LINE_USER_ID = "line_user_id"
REASON_PII = "pii"
REASON_URL_REMOVED = "url_removed"
REASON_CONTROL_REMOVED = "control_removed"
REASON_TRUNCATED = "truncated"
REASON_EMPTY = "empty"


# ---------------------------------------------------------------- 全形一對一轉半形

# U+FF01～U+FF5E 對應 ASCII 0x21～0x7E；U+3000（全形空白）對應空白。一對一，長度不變。
_FULLWIDTH_FOLD = {code: code - 0xFEE0 for code in range(0xFF01, 0xFF5F)}
_FULLWIDTH_FOLD[0x3000] = 0x20


def fold_fullwidth(text: str) -> str:
    """全形英數與符號轉半形，其餘字元不變；回傳字串長度與原文相同（位置可以直接對應）。"""
    return text.translate(_FULLWIDTH_FOLD)


# ---------------------------------------------------------------- PII

# 數字邊界：前後不可緊接英數字（避免從較長的數字或站號中間切出一段）
_NB = r"(?<![0-9A-Za-z])"
_NA = r"(?![0-9A-Za-z])"
_SEP = r"[ \-.]?"  # 數字之間允許一個空白、連字號或句點

_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63})+"
    r"(?![A-Za-z0-9-])"
)
# 13～19 位數字，數字間可夾單一空白或連字號；是否為卡號另以 Luhn 判斷
_CARD_RE = re.compile(_NB + r"\d(?:[ \-]?\d){12,18}" + _NA)
# 身分證（第 2 碼 1／2）、新式居留證（8／9）；舊式居留證（第 2 碼英文）
_NATIONAL_ID_RE = re.compile(_NB + r"[A-Za-z](?:[1289]\d{8}|[A-Da-d]\d{8})" + _NA)
# 手機：09xx-xxx-xxx、+886 9xx-xxx-xxx、+886-9…、886 9…（可省略 +）
_MOBILE_RE = re.compile(
    r"(?:(?<![0-9A-Za-z+])\+?886" + _SEP + r"\(?0?\)?|" + _NB + r"0)"
    r"9\d{2}" + _SEP + r"\d{3}" + _SEP + r"\d{3}" + _NA
)
# 市話：(02)2345-6789、02-2345-6789、037-123456、+886-2-2345-6789；區碼 2～8 開頭，可含括號，
# 區碼後 6～8 碼
_LANDLINE_RE = re.compile(
    r"(?:(?<![0-9A-Za-z+])\+?886" + _SEP + r"\(?0?|" + r"(?<![0-9A-Za-z])\(?0)"
    r"[2-8]\d{0,2}\)?" + _SEP + r"\d{2,4}" + _SEP + r"\d{4}" + _NA
)


def _luhn_ok(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = ord(char) - 48
        if index % 2 == 1:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def _card_spans(folded: str) -> list[tuple[int, int]]:
    spans = []
    for match in _CARD_RE.finditer(folded):
        digits = re.sub(r"\D", "", match.group())
        if 13 <= len(digits) <= 19 and _luhn_ok(digits):
            spans.append(match.span())
    return spans


def _pii_spans(text: str) -> list[tuple[int, int, str]]:
    """依固定順序找出 PII 的位置；後面的規則不會比對已被前面規則占用的範圍。"""
    folded = fold_fullwidth(text)
    taken: list[tuple[int, int, str]] = []

    def free(start: int, end: int) -> bool:
        return all(end <= s or start >= e for s, e, _ in taken)

    def add(spans, kind):
        for start, end in spans:
            if free(start, end):
                taken.append((start, end, kind))

    add((m.span() for m in _EMAIL_RE.finditer(folded)), "email")
    add(_card_spans(folded), "card")
    add((m.span() for m in _NATIONAL_ID_RE.finditer(folded)), "national_id")
    add((m.span() for m in _MOBILE_RE.finditer(folded)), "mobile")
    add((m.span() for m in _LANDLINE_RE.finditer(folded)), "landline")
    return sorted(taken)


@dataclass(frozen=True)
class MaskResult:
    text: str
    counts: dict[str, int]  # 各類 PII 遮罩次數（不含原始值）


def mask_pii(text: str) -> MaskResult:
    """遮罩使用者訊息中的 PII；回傳遮罩後文字與各類次數。原文不會出現在回傳值中被遮罩的位置。"""
    spans = _pii_spans(text)
    counts: dict[str, int] = {}
    parts = []
    cursor = 0
    for start, end, kind in spans:
        parts.append(text[cursor:start])
        parts.append(PII_PLACEHOLDERS[kind])
        counts[kind] = counts.get(kind, 0) + 1
        cursor = end
    parts.append(text[cursor:])
    return MaskResult("".join(parts), counts)


def contains_pii(text: str) -> bool:
    return bool(_pii_spans(text))


# ---------------------------------------------------------------- 控制字元與 URL

# 要移除的 Unicode 類別：Cc（控制，換行與 tab 另外處理）、Cf（格式：零寬、Bidi、BOM、Tag）、
# Co（私用區）、Cs（代理字元）、Cn（未指派）。換行保留；tab 轉空白。
_REMOVED_CATEGORIES = frozenset({"Cc", "Cf", "Co", "Cs", "Cn"})
_LINE_BREAKS = re.compile(r"\r\n|\r|\u2028|\u2029|\x85|\x0b|\x0c")


def remove_control_chars(text: str) -> tuple[str, bool]:
    """換行統一為 \\n、tab 轉空白，移除其他控制與格式字元；回傳（結果, 是否有移除）。"""
    normalized = _LINE_BREAKS.sub("\n", text).replace("\t", " ")
    result = "".join(
        char
        for char in normalized
        if char == "\n" or unicodedata.category(char) not in _REMOVED_CATEGORIES
    )
    return result, result != text


# 有 scheme 的網址、www. 開頭、常見頂級網域的裸網址、以及 mailto／tel／data／javascript 等
_URL_RE = re.compile(
    r"(?i)(?:"
    r"\b[a-z][a-z0-9+.\-]{1,15}://[^\s<>\"'）」』】]*"
    r"|\b(?:mailto|tel|data|javascript|vbscript|line|intent):[^\s<>\"'）」』】]+"
    r"|\bwww\.[^\s<>\"'）」』】]+"
    r"|\b[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?)*"
    r"\.(?:com|net|org|io|co|tw|me|app|dev|xyz|info|ly|gl|link|site|online|top|example|cc|ai)"
    r"(?![a-z0-9\-])(?::\d{1,5})?(?:/[^\s<>\"'）」』】]*)?"
    r")"
)


def remove_urls(text: str) -> tuple[str, bool]:
    """移除網址；比對在全形轉半形的副本上進行（長度相同，位置直接對應），所以全形網址也會被移除。"""
    folded = fold_fullwidth(text)
    spans = [m.span() for m in _URL_RE.finditer(folded)]
    if not spans:
        return text, False
    parts = []
    cursor = 0
    for start, end in spans:
        parts.append(text[cursor:start])
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts), True


# ---------------------------------------------------------------- 金鑰與 userId 樣式

_SECRET_PATTERNS = (
    re.compile(r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{20,}"),  # OpenAI
    re.compile(
        r"(?<![A-Za-z0-9])[0-9a-fA-F]{32,}(?![A-Za-z0-9])"
    ),  # HMAC、channel secret 等十六進位
    re.compile(
        r"(?<![A-Za-z0-9+/=_\-])[A-Za-z0-9+/_\-]{60,}={0,2}(?![A-Za-z0-9+/=_\-])"
    ),  # 長 token
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-+/=]{16,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(
        r"(?i)\b(?:redis|rediss|unix|postgres(?:ql)?)://[^\s]*:[^\s@]+@"
    ),  # 帶密碼的連線字串
)
_LINE_USER_ID_RE = re.compile(r"(?<![A-Za-z0-9])[UCR][0-9a-f]{32}(?![A-Za-z0-9])")


# ---------------------------------------------------------------- canary


def new_canary() -> str:
    """產生 canary：CANARY_LENGTH 個字元，偶數位置是小寫字母、奇數位置是數字（secrets 亂數）。"""
    return "".join(
        secrets.choice(string.ascii_lowercase if index % 2 == 0 else string.digits)
        for index in range(CANARY_LENGTH)
    )


def validate_canary(canary: str) -> str:
    if not isinstance(canary, str) or not re.fullmatch(
        rf"[{CANARY_ALPHABET}]{{{CANARY_MIN_FRAGMENT * 2},64}}", canary
    ):
        raise ValueError("canary 必須是 12～64 個小寫英數字")
    return canary


def _skeleton(text: str) -> str:
    """NFKC（全形→半形）、小寫，只留英數字：去掉插入的空白、符號與大小寫變化。"""
    normalized = unicodedata.normalize("NFKC", text).casefold()
    return "".join(c for c in normalized if c.isascii() and c.isalnum())


def _fragments(canary: str) -> list[str]:
    """canary 與反轉後的所有長度 CANARY_MIN_FRAGMENT 的片段（較長片段一定包含其中之一）。"""
    n = CANARY_MIN_FRAGMENT
    pieces = set()
    for word in (canary, canary[::-1]):
        for start in range(len(word) - n + 1):
            pieces.add(word[start : start + n])
    return sorted(pieces)


class ScanLimitError(Exception):
    """掃描超過資源上限（呼叫端應 fail-closed）。訊息固定，不含原文。"""

    def __init__(self) -> None:
        super().__init__("掃描超過資源上限")


_B64_TOKEN_RE = re.compile(
    rf"[A-Za-z0-9+/_\-]{{{MIN_ENCODED_TOKEN},{MAX_ENCODED_TOKEN}}}={{0,2}}"
)
_HEX_TOKEN_RE = re.compile(
    rf"(?:[0-9a-fA-F]{{2}}[ :\-]?){{{MIN_ENCODED_TOKEN // 2},{MAX_ENCODED_TOKEN // 2}}}"
)


def _decode_candidates(text: str) -> list[str]:
    """從文字中找出可能是編碼的片段並解碼（URL、Base64、十六進位）；解碼失敗的略過。"""
    decoded = []
    if "%" in text:
        unquoted = unquote(text)
        if unquoted != text:
            decoded.append(unquoted)
    for match in _B64_TOKEN_RE.finditer(text):
        token = match.group()
        core = token.rstrip("=")
        # 只解碼「看起來像編碼」的片段：含數字或 + / - _ =，或長度至少 16；一般英文單字不解碼
        if not (re.search(r"[0-9+/_=\-]", token) or len(core) >= 16):
            continue
        if len(core) % 4 == 1:  # Base64 不可能的長度
            continue
        alphabet = b"-_" if re.search(r"[-_]", core) else None
        try:
            raw = base64.b64decode(core + "=" * (-len(core) % 4), altchars=alphabet)
        except (binascii.Error, ValueError):
            continue
        decoded.append(raw.decode("utf-8", errors="ignore"))
    for match in _HEX_TOKEN_RE.finditer(text):
        digits = re.sub(r"[ :\-]", "", match.group())
        if len(digits) % 2:
            digits = digits[:-1]
        try:
            decoded.append(bytes.fromhex(digits).decode("utf-8", errors="ignore"))
        except ValueError:
            continue
    return [d for d in decoded if d]


def contains_canary(text: str, canary: str) -> bool:
    """依模組說明的有界規則偵測 canary；超過解碼上限時丟 ScanLimitError。"""
    fragments = _fragments(validate_canary(canary))
    layer = [text]
    budget = MAX_DECODE_CANDIDATES
    for depth in range(MAX_DECODE_DEPTH + 1):
        next_layer = []
        for item in layer:
            skeleton = _skeleton(item)
            if any(fragment in skeleton for fragment in fragments):
                return True
            if depth < MAX_DECODE_DEPTH:
                candidates = _decode_candidates(item)
                budget -= len(candidates)
                if budget < 0:
                    raise ScanLimitError()
                next_layer.extend(candidates)
        layer = next_layer
        if not layer:
            break
    return False


# ---------------------------------------------------------------- 敏感資訊掃描


def scan_sensitive(
    text: str, *, canary: str, secret_values: tuple[str, ...] = ()
) -> tuple[str, ...]:
    """回傳命中的原因代碼（可能多個）；沒有命中回傳空 tuple。超過上限時丟 ScanLimitError。"""
    if len(text) > MAX_SCAN_CHARS:
        raise ScanLimitError()
    reasons = []
    if contains_canary(text, canary):
        reasons.append(REASON_CANARY)
    folded = fold_fullwidth(text)
    if any(pattern.search(folded) for pattern in _SECRET_PATTERNS):
        reasons.append(REASON_SECRET_PATTERN)
    lowered = folded.casefold()
    skeleton = _skeleton(text)
    _validate_secret_values(secret_values)
    for value in secret_values:
        value_folded = fold_fullwidth(value).casefold()
        value_skeleton = _skeleton(value)
        if value_folded in lowered or (
            len(value_skeleton) >= MIN_SECRET_VALUE_LENGTH
            and value_skeleton in skeleton
        ):
            reasons.append(REASON_SECRET_VALUE)
            break
    if _LINE_USER_ID_RE.search(folded):
        reasons.append(REASON_LINE_USER_ID)
    if contains_pii(text):
        reasons.append(REASON_PII)
    return tuple(reasons)


# ---------------------------------------------------------------- 輸出處理


@dataclass(frozen=True)
class ReplyResult:
    text: str  # 可以送給使用者的文字
    replaced: bool  # 是否整則改為固定回覆
    reasons: tuple[str, ...]  # 原因代碼（不含原文），可寫進日誌


def truncate_chars(text: str, limit: int = MAX_REPLY_CHARS) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit], True


MIN_SECRET_VALUE_LENGTH = 8


def _validate_secret_values(secret_values: tuple[str, ...]) -> None:
    """秘密值太短會讓一般文字也比對成功（呼叫端的程式錯誤）；訊息不含值本身。"""
    for value in secret_values:
        if not isinstance(value, str) or len(value) < MIN_SECRET_VALUE_LENGTH:
            raise ValueError(
                f"secret_values 的每個值都必須是至少 {MIN_SECRET_VALUE_LENGTH} 字的字串"
            )


def process_reply(
    raw: str, *, canary: str, secret_values: tuple[str, ...] = ()
) -> ReplyResult:
    """依模組說明的固定順序處理模型回覆。任何意外都 fail-closed 回 SAFE_REPLY。"""
    validate_canary(canary)
    _validate_secret_values(secret_values)
    if not isinstance(raw, str):
        return ReplyResult(SAFE_REPLY, True, (REASON_EMPTY,))
    try:
        # 1、2：原文掃描（含上限檢查）
        hits = scan_sensitive(raw, canary=canary, secret_values=secret_values)
        if hits:
            return ReplyResult(SAFE_REPLY, True, hits)
        # 3：清理
        reasons: list[str] = []
        text, removed = remove_control_chars(raw)
        if removed:
            reasons.append(REASON_CONTROL_REMOVED)
        text, removed = remove_urls(text)
        if removed:
            reasons.append(REASON_URL_REMOVED)
        # 4：清理後再掃描
        hits = scan_sensitive(text, canary=canary, secret_values=secret_values)
        if hits:
            return ReplyResult(SAFE_REPLY, True, hits)
    except ScanLimitError:
        return ReplyResult(SAFE_REPLY, True, (REASON_SCAN_LIMIT,))
    # 5：截斷
    text, truncated = truncate_chars(text)
    if truncated:
        reasons.append(REASON_TRUNCATED)
    # 6：空白
    if not text.strip():
        return ReplyResult(FALLBACK_REPLY, True, (*reasons, REASON_EMPTY))
    return ReplyResult(text, False, tuple(reasons))
