"""LLM 安全邊界（B2a）：送往模型前的 PII 遮罩（定版 v1.4 8.5-3）與模型輸出處理（8.6.3、8.6.5）。

本模組是純函式，不連網、不呼叫 OpenAI、不寫日誌。回傳值只含原因代碼，不含原文。

一、輸入：mask_pii()
- 遮罩台灣手機、市話（含 +886）、email、身分證／居留證字號、信用卡號（13～19 碼且通過 Luhn）。
- 比對前先把全形英數與符號「一對一」轉成半形（長度不變），所以全形數字、全形 @、全形 + 也能被找到；
  沒有被遮罩的部分保持使用者原本的寫法（不改全形中文標點）。
- 順序：email → 信用卡 → 身分證 → 手機 → 市話。長的、結構明確的先遮，避免短規則先吃掉一部分
  （例如信用卡號裡的一段被當成電話）。數字前後不可緊接英數字，站號（9 碼、不以 0 開頭）不會被誤判。

- 比對前先以 remove_control_chars() 移除零寬、Bidi、BOM 與控制字元，再把 Unicode 空白換成 ASCII 空白
  （B2a 修正，策略 A）。回傳的是移除後的文字；不做位置對應。
- 已知限制：中文數字（零九一二…）、以 / 或 _ 分隔的號碼、外國電話格式、姓名與地址不處理；
  13～19 碼且通過 Luhn 的數字會被當成卡號（可能多遮）。

二、輸出：process_reply()，順序固定（8.6.3，2026-12-01 使用者確認）：
1. 掃描上限：原文超過 MAX_SCAN_CHARS → 不掃描，直接回 SAFE_REPLY（fail-closed）。
2. 對原文掃描敏感資訊（canary、金鑰樣式、LINE userId、呼叫端給的秘密值、PII）。命中 → 整則改為 SAFE_REPLY。
   原文與「有界解碼」後的片段都掃描（見四）。
3. 清理：換行統一為 \\n；移除控制字元、格式字元（零寬、Bidi 方向控制等）、私用區字元；
   網址換成「（連結已移除）」（不直接刪除，避免前後文字黏合）。
4. 對清理後的文字再掃描一次（避免移除零寬字元後重新組合出 canary 或金鑰）。命中 → SAFE_REPLY。
5. 截斷到 MAX_REPLY_CHARS（敏感資訊偵測都在截斷之前完成）。
6. 結果為空、只有空白或只剩網址占位符 → FALLBACK_REPLY。
掃描或清理本身發生非預期例外 → SAFE_REPLY（原因 scan_error），不放行原始回覆、不回傳例外內容。
網址比對是保守的 regex，不宣稱能辨識所有網址，也不保證 LINE 不會把剩下的文字自動變成連結（B2b 實測）。

三、canary（8.6.5）
- new_canary() 以 secrets 產生 20 個字元，字母與數字交錯（a1b2…）；測試可注入固定值。
  交錯是為了避免誤判：偵測時會把文字中的英數字串接起來比對，站點回覆裡大量的數字（車數、時間）
  串起來可能剛好等於一段全數字的片段；交錯後每個 6 字元片段都同時含 3 個字母與 3 個數字，
  正常文字幾乎不會出現。熵：26^10 × 10^10 ≈ 1.4 × 10^24。
- 偵測範圍（有界，不追求任意變形）：
  - 變形：NFKC（全形→半形）、大小寫、插入空白或符號（只保留英數字後比對）、整串反轉。
  - 分段：任何長度 ≥ CANARY_MIN_FRAGMENT 的連續片段出現即算外洩（每則回覆各自檢查）。
  - 編碼：Base64（含 URL-safe）、十六進位、URL 百分比編碼（見四）。

四、有界解碼（canary、秘密值、金鑰樣式、LINE userId、PII 共用同一份候選與預算）
- 深度最多 MAX_DECODE_DEPTH 層；每次掃描最多嘗試解碼 MAX_DECODE_ATTEMPTS 次（成功、失敗、結果重複
  都算），解碼產出的位元組累計最多 MAX_DECODED_BYTES。兩者都在「解碼之前」扣除（位元組以上限估算），
  超過 → ScanLimitError → SAFE_REPLY（fail-closed）。片段長度以「字元」計（MIN／MAX_ENCODED_TOKEN）。
- 以（解碼方式, 片段）去重：同一片段不重複解碼；不同片段解出相同內容時，成本照算、只掃描一次。
- canary 與秘密值使用丟掉非法位元組後的文字（保留偵測混淆的能力）；金鑰樣式、userId、PII 只用
  嚴格 UTF-8 解碼成功的文字（避免丟字後連出假的號碼而誤判）。
"""

from __future__ import annotations

import base64
import binascii
import re
import secrets
import string
import unicodedata
from dataclasses import dataclass
from urllib.parse import unquote_to_bytes

# ---------------------------------------------------------------- 常數

MAX_INPUT_CHARS = 200  # 使用者訊息送模型前的上限（B2b 使用；本模組只提供常數）
MAX_REPLY_CHARS = 1000  # 模型回覆的上限（LINE 上限 5,000）
MAX_SCAN_CHARS = 20_000  # 輸出掃描的原文上限；超過時不掃描、直接 fail-closed

CANARY_LENGTH = 20
CANARY_ALPHABET = string.ascii_lowercase + string.digits
CANARY_MIN_FRAGMENT = 6  # 片段至少幾個字元才比對（36^6 ≈ 2.2e9，誤判機率極低）
MAX_DECODE_DEPTH = 2
MAX_DECODE_ATTEMPTS = 128  # 每次掃描最多嘗試解碼幾次（成功、失敗、結果重複都算）
MAX_DECODED_BYTES = (
    64 * 1024
)  # 每次掃描解碼「產出」的位元組累計上限（解碼前以上限估算扣除）
MIN_ENCODED_TOKEN = 8  # 片段少於幾個「字元」不解碼
MAX_ENCODED_TOKEN = 4096  # 片段最多幾個「字元」
MIN_SECRET_VALUE_LENGTH = 8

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
REASON_SCAN_ERROR = "scan_error"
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


def _normalize_spaces(text: str) -> str:
    """Unicode 空白（Zs 類，例如 U+00A0、U+2009）一對一換成 ASCII 空白；長度不變，其餘字元不動。"""
    return "".join(" " if unicodedata.category(c) == "Zs" else c for c in text)


def _pii_spans(text: str) -> list[tuple[int, int, str]]:
    """依固定順序找出 PII 的位置；後面的規則不會比對已被前面規則占用的範圍。

    比對用的副本做了「全形→半形」與「Unicode 空白→ASCII 空白」，兩者都是一對一，位置可直接對應原文。
    """
    folded = _normalize_spaces(fold_fullwidth(text))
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
    """遮罩使用者訊息中的 PII；回傳遮罩後文字與各類次數。

    先以 remove_control_chars() 移除零寬、Bidi、BOM 與控制字元（換行保留、tab 轉空白），
    再比對；回傳的是移除後的文字（這些看不見的字元本來就不送進模型）。正常的空白與文字不變。
    """
    text, _ = remove_control_chars(text)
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


URL_PLACEHOLDER = "（連結已移除）"

# 保守的網址比對（不宣稱能辨識所有網址）：
# - 有 scheme（https://、line:// 等）、mailto:／tel:／javascript: 等、www. 開頭、常見頂級網域的裸網址。
# - 前面的邊界是「不是 ASCII 英數字」，所以中文緊接網址（「台https://…」）也比對得到。
# - 主機與路徑只允許 ASCII 的 URL 字元，不會把網址後面緊接的中文一起吃掉。
# - 網址後面「緊接」（沒有空白）的 ASCII 標點與英文（例如 path,thanks、evil.com,謝謝 的逗號）
#   會被當成網址的一部分一起替換：這是保守的設計（寧可多移除，也不留下可能被自動連結的片段）。
#   空白之後的文字、中文、全形標點不受影響。
# 未涵蓋（模組說明「已知限制」）：國際化網域（中文網域、xn-- 開頭）、清單以外的頂級網域、
# hxxp://、evil[.]com 等刻意變形；路徑中的非 ASCII 字元會留在原處（網址本體已被替換）。
_URL_CHARS = r"[A-Za-z0-9\-._~:/?#\[\]@!$&*+,;=%']"
_BARE_TLDS = (
    "com|net|org|io|co|tw|me|app|dev|xyz|info|ly|gl|link|site|online|top|example|cc|ai"
)
_URL_RE = re.compile(
    r"(?i)(?:"
    r"(?<![A-Za-z0-9])[a-z][a-z0-9+.\-]{1,15}://" + _URL_CHARS + r"*"
    r"|(?<![A-Za-z0-9])(?:mailto|tel|data|javascript|vbscript|line|intent):"
    + _URL_CHARS
    + r"+"
    r"|(?<![A-Za-z0-9])www\." + _URL_CHARS + r"+"
    r"|(?<![A-Za-z0-9@.\-])(?:[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?\.)+"
    r"(?:" + _BARE_TLDS + r")(?![A-Za-z0-9\-])(?::\d{1,5})?(?:/" + _URL_CHARS + r"*)?"
    r")"
)


# 網址比對專用的全形轉換：中文句子常緊接在網址後的標點（，；！？（））不轉成半形，
# 否則會被當成網址字元一起替換（例如「www.evil.com，謝謝」吃掉逗號）。其餘與 fold_fullwidth 相同（一對一）。
_URL_FOLD = {
    code: value
    for code, value in _FULLWIDTH_FOLD.items()
    if code not in (0xFF0C, 0xFF1B, 0xFF01, 0xFF1F, 0xFF08, 0xFF09)
}


def remove_urls(text: str) -> tuple[str, bool]:
    """把網址換成 URL_PLACEHOLDER（不直接刪除，避免前後文字黏在一起）；回傳（結果, 是否有替換）。

    比對在全形轉半形的副本上進行（一對一，位置直接對應），所以全形網址也會被替換。
    """
    folded = text.translate(_URL_FOLD)
    spans = [m.span() for m in _URL_RE.finditer(folded)]
    if not spans:
        return text, False
    parts = []
    cursor = 0
    for start, end in spans:
        parts.append(text[cursor:start])
        parts.append(URL_PLACEHOLDER)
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


# ---- 有界解碼：所有偵測共用同一份候選清單與同一份預算
#
# 每個候選保留兩種文字：
# - lenient：UTF-8 解碼時丟掉非法位元組（errors="ignore"）。只給 canary 與已知秘密值使用：
#   攻擊者可以在 canary 片段之間插入非法位元組來混淆，丟掉後重新連起來正是要偵測的情況。
# - strict：嚴格 UTF-8；有非法位元組時為 None。給 PII、金鑰樣式、LINE userId 使用，
#   避免丟字後把不相干的片段連成假的電話或金鑰（誤判）。

_B64_TOKEN_RE = re.compile(
    rf"[A-Za-z0-9+/_\-]{{{MIN_ENCODED_TOKEN},{MAX_ENCODED_TOKEN}}}={{0,2}}"
)
_HEX_TOKEN_RE = re.compile(
    rf"(?:[0-9a-fA-F]{{2}}[ :\-]?){{{MIN_ENCODED_TOKEN // 2},{MAX_ENCODED_TOKEN // 2}}}"
)

METHOD_URL = "url"
METHOD_BASE64 = "base64"
METHOD_HEX = "hex"


@dataclass(frozen=True)
class _Candidate:
    lenient: str
    strict: str | None


class _DecodeBudget:
    """一次掃描的解碼預算。每次解碼「之前」扣次數，並以輸出位元組的上限估算扣位元組。"""

    def __init__(self) -> None:
        self.attempts_left = MAX_DECODE_ATTEMPTS
        self.bytes_left = MAX_DECODED_BYTES

    def charge(self, max_output_bytes: int) -> None:
        if self.attempts_left <= 0 or max_output_bytes > self.bytes_left:
            raise ScanLimitError()
        self.attempts_left -= 1
        self.bytes_left -= max_output_bytes


def _encoded_tokens(text: str) -> list[tuple[str, str]]:
    """找出可能是編碼的片段：（解碼方式, 片段）。不解碼、不花預算。"""
    tokens: list[tuple[str, str]] = []
    if "%" in text:
        tokens.append((METHOD_URL, text))
    for match in _B64_TOKEN_RE.finditer(text):
        token = match.group()
        core = token.rstrip("=")
        # 只考慮「看起來像編碼」的片段：含數字或 + / - _ =，或長度至少 16；一般英文單字不算
        if (re.search(r"[0-9+/_=\-]", token) or len(core) >= 16) and len(core) % 4 != 1:
            tokens.append((METHOD_BASE64, core))
    for match in _HEX_TOKEN_RE.finditer(text):
        digits = re.sub(r"[ :\-]", "", match.group())
        tokens.append((METHOD_HEX, digits[: len(digits) - len(digits) % 2]))
    return tokens


def _max_output_bytes(method: str, token: str) -> int:
    """解碼前就能算出的輸出位元組上限（用來在解碼前扣預算）。"""
    if method == METHOD_BASE64:
        return (len(token) * 3) // 4 + 3
    if method == METHOD_HEX:
        return len(token) // 2
    return len(token.encode("utf-8"))  # URL 解碼不會變長


def _decode_one(method: str, token: str) -> bytes | None:
    """實際解碼一次；失敗回傳 None。所有解碼都經過這個函式（測試以 spy 計算呼叫次數）。"""
    try:
        if method == METHOD_URL:
            return unquote_to_bytes(token)
        if method == METHOD_BASE64:
            altchars = b"-_" if re.search(r"[-_]", token) else None
            return base64.b64decode(token + "=" * (-len(token) % 4), altchars=altchars)
        return bytes.fromhex(token)
    except (binascii.Error, ValueError):
        return None


def _bounded_candidates(text: str) -> list[_Candidate]:
    """原文＋最多 MAX_DECODE_DEPTH 層的解碼結果。超過預算丟 ScanLimitError。"""
    budget = _DecodeBudget()
    # 以（解碼方式, 片段）去重：同一片段不重複解碼
    seen_tokens: set[tuple[str, str]] = set()
    seen_outputs: set[bytes] = {text.encode("utf-8")}
    candidates = [_Candidate(text, text)]
    layer = [text]
    for _ in range(MAX_DECODE_DEPTH):
        next_layer = []
        for item in layer:
            for method, token in _encoded_tokens(item):
                key = (method, token)
                if key in seen_tokens:
                    continue
                seen_tokens.add(key)
                budget.charge(_max_output_bytes(method, token))  # 解碼前扣，失敗也算
                raw = _decode_one(method, token)
                if not raw or raw in seen_outputs:  # 結果重複：成本已計入，不再掃描
                    continue
                seen_outputs.add(raw)
                lenient = raw.decode("utf-8", errors="ignore")
                try:
                    strict = raw.decode("utf-8")
                except UnicodeDecodeError:
                    strict = None
                candidates.append(_Candidate(lenient, strict))
                if lenient:
                    next_layer.append(lenient)
        layer = next_layer
        if not layer:
            break
    return candidates


def _contains_canary_in(candidates: list[_Candidate], canary: str) -> bool:
    fragments = _fragments(validate_canary(canary))
    return any(
        fragment in _skeleton(c.lenient) for c in candidates for fragment in fragments
    )


def contains_canary(text: str, canary: str) -> bool:
    """依模組說明的有界規則偵測 canary；超過解碼預算時丟 ScanLimitError。"""
    validate_canary(canary)
    if len(text) > MAX_SCAN_CHARS:
        raise ScanLimitError()
    return _contains_canary_in(_bounded_candidates(text), canary)


# ---------------------------------------------------------------- 敏感資訊掃描


def _contains_secret_value(
    candidate: _Candidate, secret_values: tuple[str, ...]
) -> bool:
    lowered = fold_fullwidth(candidate.lenient).casefold()
    skeleton = _skeleton(candidate.lenient)
    for value in secret_values:
        if fold_fullwidth(value).casefold() in lowered:
            return True
        value_skeleton = _skeleton(value)
        if (
            len(value_skeleton) >= MIN_SECRET_VALUE_LENGTH
            and value_skeleton in skeleton
        ):
            return True
    return False


def scan_sensitive(
    text: str, *, canary: str, secret_values: tuple[str, ...] = ()
) -> tuple[str, ...]:
    """回傳命中的原因代碼（可能多個）；沒有命中回傳空 tuple。超過上限時丟 ScanLimitError。

    原文與解碼後的片段都會掃描（共用一份預算）。canary、秘密值用 lenient 文字；
    金鑰樣式、LINE userId、PII 用 strict 文字（有非法位元組的解碼結果不做這三項）。
    """
    validate_canary(canary)
    _validate_secret_values(secret_values)
    if len(text) > MAX_SCAN_CHARS:
        raise ScanLimitError()
    candidates = _bounded_candidates(text)
    strict_texts = [c.strict for c in candidates if c.strict]
    reasons = []
    if _contains_canary_in(candidates, canary):
        reasons.append(REASON_CANARY)
    if any(
        pattern.search(fold_fullwidth(t))
        for t in strict_texts
        for pattern in _SECRET_PATTERNS
    ):
        reasons.append(REASON_SECRET_PATTERN)
    if secret_values and any(
        _contains_secret_value(c, secret_values) for c in candidates
    ):
        reasons.append(REASON_SECRET_VALUE)
    if any(_LINE_USER_ID_RE.search(fold_fullwidth(t)) for t in strict_texts):
        reasons.append(REASON_LINE_USER_ID)
    if any(contains_pii(t) for t in strict_texts):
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
    except Exception:  # noqa: BLE001 — 唯一的例外邊界：掃描或清理本身出錯時不放行原始回覆
        # 不記錄、不回傳例外內容（可能含原文片段）；呼叫端只看到原因代碼
        return ReplyResult(SAFE_REPLY, True, (REASON_SCAN_ERROR,))
    # 5：截斷
    text, truncated = truncate_chars(text)
    if truncated:
        reasons.append(REASON_TRUNCATED)
    # 6：空白
    if not text.replace(URL_PLACEHOLDER, "").strip():  # 只剩網址占位符也算空白
        return ReplyResult(FALLBACK_REPLY, True, (*reasons, REASON_EMPTY))
    return ReplyResult(text, False, tuple(reasons))
