"""migration 檔的靜態檢查（不需要資料庫）。

資料庫上的實際行為（約束、回滾、併發）在 tests/test_schema.py、tests/test_schema_002.py，
未設定 YOUBIKE_TEST_DATABASE_URL 時那兩個檔會 skip；本檔在任何環境都會執行，
確保沒有資料庫的開發機上也能擋下「拿掉 transaction」「改用 IF NOT EXISTS」這類修改。
"""

import re
from pathlib import Path

import pytest

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"


def _sql(name: str) -> str:
    """去掉 -- 註解後的 SQL（大寫），只用於比對關鍵字。"""
    text = (MIGRATIONS / name).read_text(encoding="utf-8")
    lines = [line.split("--", 1)[0] for line in text.splitlines()]
    return "\n".join(lines).upper()


def test_migration_files_are_numbered_in_order():
    names = sorted(p.name for p in MIGRATIONS.glob("*.sql"))
    assert names == ["001_init.sql", "002_line_events_quota.sql"]


@pytest.mark.parametrize("name", ["001_init.sql", "002_line_events_quota.sql"])
def test_migration_is_one_transaction(name):
    statements = [s.strip() for s in _sql(name).split(";") if s.strip()]
    assert statements[0] == "BEGIN"
    assert statements[-1] == "COMMIT"
    assert sum(s in {"BEGIN", "COMMIT", "ROLLBACK"} for s in statements) == 2


@pytest.mark.parametrize("name", ["001_init.sql", "002_line_events_quota.sql"])
def test_migration_does_not_use_if_not_exists(name):
    assert "IF NOT EXISTS" not in _sql(name)


def test_migration_002_only_creates_line_objects():
    sql = _sql("002_line_events_quota.sql")
    tables = re.findall(r"CREATE TABLE (\w+)", sql)
    assert tables == [
        "LINE_WEBHOOK_EVENTS",
        "LINE_USER_DAILY_USAGE",
        "LINE_GLOBAL_DAILY_USAGE",
    ]
    for forbidden in (
        "GRANT",
        "REVOKE",
        "DROP",
        "DELETE",
        "TRUNCATE",
        "ALTER",
        "INSERT",
    ):
        assert not re.search(rf"\b{forbidden}\b", sql), forbidden


def test_migration_002_tokens_used_in_both_usage_tables():
    sql = _sql("002_line_events_quota.sql")
    blocks = dict(re.findall(r"CREATE TABLE (\w+) \((.*?)\n\);", sql, flags=re.DOTALL))
    for table in ("LINE_USER_DAILY_USAGE", "LINE_GLOBAL_DAILY_USAGE"):
        body = " ".join(blocks[table].split())
        assert "TOKENS_USED BIGINT NOT NULL DEFAULT 0" in body
        assert "CHECK (TOKENS_USED >= 0)" in body
        assert "CHECK (LLM_CALLS >= 0)" in body


def test_migration_002_stores_only_hashed_user_ids():
    sql = _sql("002_line_events_quota.sql")
    # 不得有存放原始 LINE userId 的欄位；user_hash 一律限制為 64 碼小寫十六進位
    assert not re.search(r"\bUSER_ID\b", sql)
    assert sql.count("USER_HASH ~ '^[0-9A-F]{64}$'") == 2
