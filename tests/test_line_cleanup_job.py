"""LINE 清理排程（src/line_cleanup_job.py、deploy/crontab.txt）的測試。

- 不需要資料庫：參數、結束碼、失敗欄位（failed_step／commit_state）的語意、輸出不洩漏內容、
  connect_timeout、臺北日期的保留起點、crontab 的結構。
- crontab 的 shell 行為（flock、timeout、結束碼、鎖釋放）：需要 sh、flock、timeout（Linux）；
  Windows 或缺少指令時 skip。以縮短的 timeout 與替代程式執行 crontab 的實際指令。
- PostgreSQL 整合測試：需要 YOUBIKE_TEST_DATABASE_URL（設定方式同 tests/test_schema_002.py）；
  未設定時只 skip 這些測試。隔離方式：隨機命名的 schema 套用 001、002，每個測試開始前清空 LINE 三張表，
  結束時刪除整個 schema。清理工作會自行 COMMIT，所以不使用交易回滾。
  競爭測試以 pg_blocking_pids 確認對方確實在等列鎖之後才放行，不靠 sleep 決定先後順序。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

import line_cleanup_job as job
from line_store import (
    EVENT_RETENTION_DAYS,
    EXPIRE_OPEN,
    FINISH,
    PURGE_EVENTS,
    TO_PROCESSING,
    usage_cutoff,
)

try:
    import psycopg
except ImportError:  # 未設定測試資料庫時允許不安裝
    psycopg = None

DB_URL = os.environ.get("YOUBIKE_TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(
    not DB_URL, reason="未設定 YOUBIKE_TEST_DATABASE_URL，略過資料庫測試"
)
needs_psycopg = pytest.mark.skipif(psycopg is None, reason="未安裝 psycopg")

ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS = [
    ROOT / "migrations" / "001_init.sql",
    ROOT / "migrations" / "002_line_events_quota.sql",
]
CRONTAB = ROOT / "deploy" / "crontab.txt"
LOCK_PATH = "/home/youbike/line-cleanup.lock"

UTC = timezone.utc
HASH_A = "a" * 64
HASH_B = "b" * 64
# 臺北 2026-12-06 00:30（UTC 仍是 12-05）：用 UTC 日期計算會差一天
AFTER_TAIPEI_MIDNIGHT = datetime(2026, 12, 5, 16, 30, tzinfo=UTC)
# 臺北 2026-12-05 23:59
BEFORE_TAIPEI_MIDNIGHT = datetime(2026, 12, 5, 15, 59, tzinfo=UTC)
WAIT_SECONDS = 10


def run_main(capsys, argv, **kwargs) -> tuple[int, dict, str]:
    code = job.main(argv, **kwargs)
    out = capsys.readouterr().out
    lines = out.strip().splitlines()
    assert len(lines) == 1, out  # 每次執行只輸出一行
    return code, json.loads(lines[0]), out


def wait_for(predicate, timeout=WAIT_SECONDS, interval=0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


# ---------------------------------------------------------------------------
# 假連線：控制 configure／execute／COMMIT 在哪一步失敗
# ---------------------------------------------------------------------------


class _Cursor:
    rowcount = 3


class _FakeTx:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:  # 正常離開＝送出 COMMIT
            self.conn.commits += 1
            if self.conn.steps - 1 == self.conn.fail_commit_at:
                raise psycopg.OperationalError(
                    f"server closed the connection; row user_hash={HASH_A}"
                )
        return False


class _FakeConn:
    """fail_*_at 是資料步驟的序號（從 0 算，不含 set_config）。"""

    def __init__(self, fail_execute_at=None, fail_commit_at=None, fail_configure=False):
        self.fail_execute_at = fail_execute_at
        self.fail_commit_at = fail_commit_at
        self.fail_configure = fail_configure
        self.sql: list[str] = []
        self.steps = 0
        self.commits = 0
        self.closed = False

    def transaction(self):
        return _FakeTx(self)

    def execute(self, sql, params=()):
        self.sql.append(sql)
        if "set_config" in sql:
            if self.fail_configure:
                raise psycopg.OperationalError("SSL SYSCALL error")
            return _Cursor()
        if self.steps == self.fail_execute_at:
            raise psycopg.errors.QueryCanceled(f"canceled; event=EVT-SECRET {HASH_A}")
        self.steps += 1
        return _Cursor()

    def close(self):
        self.closed = True


# ---------------------------------------------------------------------------
# 不需要資料庫
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (AFTER_TAIPEI_MIDNIGHT, date(2026, 11, 6)),
        (BEFORE_TAIPEI_MIDNIGHT, date(2026, 11, 5)),
    ],
)
def test_usage_cutoff_uses_taipei_date(now, expected):
    assert usage_cutoff(now) == expected


def test_usage_cutoff_rejects_naive_datetime():
    with pytest.raises(ValueError):
        usage_cutoff(AFTER_TAIPEI_MIDNIGHT.replace(tzinfo=None))  # 刻意拿掉時區


@pytest.mark.parametrize("argv", [[], ["delete"], ["purge", "extra"]])
def test_invalid_arguments_exit_2(argv, capsys):
    with pytest.raises(SystemExit) as info:
        job.main(argv)
    assert info.value.code == 2


def test_missing_database_url_fails_at_connect(monkeypatch, capsys):
    monkeypatch.delenv(job.DATABASE_URL_ENV, raising=False)
    code, report, _ = run_main(capsys, ["expire"])
    assert code == 1
    assert report == {
        "task": "expire",
        "result": "failed",
        "failed_step": "connect",
        "error": "ConfigError",
        "detail": "YOUBIKE_DATABASE_URL is not set",
    }


@needs_psycopg
def test_connect_passes_connect_timeout(monkeypatch, capsys):
    calls = []
    conn = _FakeConn()

    def fake_connect(*args, **kwargs):
        calls.append((args, kwargs))
        return conn

    monkeypatch.setenv(job.DATABASE_URL_ENV, "postgresql:///youbike_fake")
    monkeypatch.setattr(job.psycopg, "connect", fake_connect)
    code, report, _ = run_main(capsys, ["expire"], now=AFTER_TAIPEI_MIDNIGHT)
    assert (code, report) == (0, {"task": "expire", "result": "ok", "expired": 3})
    assert calls == [
        (("postgresql:///youbike_fake",), {"autocommit": True, "connect_timeout": 10})
    ]
    assert job.CONNECT_TIMEOUT_S == 10
    assert conn.closed


@needs_psycopg
def test_connect_failure_hides_message(capsys):
    secret = "postgresql://youbike:SECRET-PW@db/youbike"

    def connect():
        raise psycopg.OperationalError(f"connection to {secret} failed")

    code, report, out = run_main(
        capsys, ["purge"], connect=connect, now=AFTER_TAIPEI_MIDNIGHT
    )
    assert code == 1
    assert report == {
        "task": "purge",
        "result": "failed",
        "usage_cutoff": "2026-11-06",
        "failed_step": "connect",
        "error": "OperationalError",
    }
    assert "SECRET" not in out


@needs_psycopg
def test_configure_failure_records_no_steps(capsys):
    conn = _FakeConn(fail_configure=True)
    code, report, _ = run_main(
        capsys, ["expire"], connect=lambda: conn, now=AFTER_TAIPEI_MIDNIGHT
    )
    assert code == 1
    assert report == {
        "task": "expire",
        "result": "failed",
        "failed_step": "configure",
        "error": "OperationalError",
    }
    assert conn.steps == 0
    assert conn.closed


@needs_psycopg
def test_execute_failure_is_not_committed_and_stops(capsys):
    conn = _FakeConn(fail_execute_at=2)  # expire、刪事件已提交，刪個人用量執行時失敗
    code, report, out = run_main(
        capsys, ["purge"], connect=lambda: conn, now=AFTER_TAIPEI_MIDNIGHT
    )
    assert code == 1
    assert report == {
        "task": "purge",
        "result": "failed",
        "usage_cutoff": "2026-11-06",
        "expired": 3,
        "events_deleted": 3,
        "failed_step": "purge_user_usage",
        "commit_state": "not_committed",
        "error": "QueryCanceled",
        "sqlstate": "57014",
    }
    assert HASH_A not in out and "EVT-SECRET" not in out
    assert conn.commits == 2  # 失敗的步驟沒有送出 COMMIT
    assert len([s for s in conn.sql if "set_config" not in s]) == 3  # 不再執行下一步


@needs_psycopg
def test_commit_failure_is_unknown_and_count_not_recorded(capsys):
    conn = _FakeConn(fail_commit_at=1)  # 刪事件的 SQL 已執行，COMMIT 時連線中斷
    code, report, out = run_main(
        capsys, ["purge"], connect=lambda: conn, now=AFTER_TAIPEI_MIDNIGHT
    )
    assert code == 1
    assert report == {
        "task": "purge",
        "result": "failed",
        "usage_cutoff": "2026-11-06",
        "expired": 3,  # 前一步已確認提交
        "failed_step": "purge_events",
        "commit_state": "unknown",
        "error": "OperationalError",
    }
    assert "events_deleted" not in report  # 未確認提交，不記筆數
    assert HASH_A not in out
    assert conn.steps == 2  # 不再執行下一步


@needs_psycopg
def test_timeouts_are_set_before_any_step(capsys):
    conn = _FakeConn()
    code, report, _ = run_main(
        capsys, ["expire"], connect=lambda: conn, now=AFTER_TAIPEI_MIDNIGHT
    )
    assert code == 0
    assert report == {"task": "expire", "result": "ok", "expired": 3}
    assert "set_config" in conn.sql[0]
    assert len(conn.sql) == 2
    assert conn.closed


def test_run_cleanup_rejects_bad_arguments():
    with pytest.raises(ValueError):
        job.run_cleanup(_FakeConn(), "vacuum", AFTER_TAIPEI_MIDNIGHT)
    with pytest.raises(ValueError):
        job.run_cleanup(
            _FakeConn(), "expire", AFTER_TAIPEI_MIDNIGHT.replace(tzinfo=None)
        )


# ---------------------------------------------------------------------------
# crontab：結構
# ---------------------------------------------------------------------------

_CRON_RE = re.compile(
    r"cd /home/youbike/youbike-data-mvp && "
    r"flock (?P<wait>-n|-w 60) -E 75 (?P<lock>\S+) "
    r"timeout -k 10 180 \.venv/bin/python src/line_cleanup_job\.py (?P<task>expire|purge) "
    r">> /home/youbike/logs/line-cleanup\.log 2>&1; rc=\$\?; "
    r"case \$rc in 0\|1\) ;; "
    r"75\) echo \"[^\"]*skipped: line_cleanup_job (?P=task)\" >> /home/youbike/logs/line-cleanup\.log ;; "
    r"\*\) echo \"[^\"]*abnormal exit=\$rc: line_cleanup_job (?P=task)\" >> /home/youbike/logs/line-cleanup\.log ;; "
    r"esac$"
)


def _cron_entries() -> list[tuple[str, str]]:
    """(排程的前 5 欄, 指令)；不含註解與變數設定。"""
    entries = []
    for line in CRONTAB.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#") or "=" in line.split()[0]:
            continue
        fields = line.split(maxsplit=5)
        entries.append((" ".join(fields[:5]), fields[5]))
    return entries


def _cleanup_entries() -> dict[str, tuple[str, re.Match]]:
    result = {}
    for schedule, command in _cron_entries():
        if "line_cleanup_job.py" in command:
            match = _CRON_RE.fullmatch(command)
            assert match, command
            assert match["task"] not in result
            result[match["task"]] = (schedule, match)
    return result


def _minutes(field: str) -> set[int]:
    """cron 分鐘欄位：只支援本檔用到的 `N`、`a-b/s`。"""
    if field.isdigit():
        return {int(field)}
    m = re.fullmatch(r"(\d+)-(\d+)/(\d+)", field)
    assert m, field
    return set(range(int(m[1]), int(m[2]) + 1, int(m[3])))


def test_crontab_cleanup_entries_structure():
    entries = _cleanup_entries()
    assert set(entries) == {"expire", "purge"}
    expire_schedule, expire = entries["expire"]
    purge_schedule, purge = entries["purge"]
    # 共用同一個鎖檔；expire 不等待，purge 最多等 60 秒
    assert expire["lock"] == purge["lock"] == LOCK_PATH
    assert expire["wait"] == "-n"
    assert purge["wait"] == "-w 60"
    # 排程：expire 每 5 分鐘、purge 每天一次；分鐘與 4C、擷取以外的排程錯開
    assert expire_schedule == "2-59/5 * * * *"
    assert purge_schedule == "33 19 * * *"
    snapshot = [s for s, c in _cron_entries() if "snapshot_job.py" in c]
    assert len(snapshot) == 1
    snapshot_minutes = _minutes(snapshot[0].split()[0])
    expire_minutes = _minutes("2-59/5")
    assert not expire_minutes & snapshot_minutes
    assert not {33} & (expire_minutes | snapshot_minutes)


# ---------------------------------------------------------------------------
# crontab：實際 shell 行為（縮短 timeout、以替代程式取代 python）
# ---------------------------------------------------------------------------

needs_shell = pytest.mark.skipif(
    os.name == "nt" or not all(shutil.which(c) for c in ("sh", "flock", "timeout")),
    reason="需要 sh、flock、timeout（Linux）",
)
_MARKER = "37.25"  # 替代程式 sleep 的秒數，用來在 /proc 找殘留程序

_STUB = f"""
mode=$(cat "$(dirname "$0")/mode")
case "$mode" in
  ok) echo '{{"task":"'"$1"'","result":"ok"}}'; exit 0 ;;
  fail) echo '{{"task":"'"$1"'","result":"failed"}}'; exit 1 ;;
  hang) exec sleep {_MARKER} ;;
  ignore_term) trap '' TERM; sleep {_MARKER}; exit 0 ;;
esac
exit 99
"""


def _shell_command(command: str, base: Path) -> str:
    """把 crontab 指令換成測試路徑與縮短的時間；每個替換都必須剛好命中一次。"""
    replacements = [
        ("cd /home/youbike/youbike-data-mvp", f"cd {base}"),
        (".venv/bin/python src/line_cleanup_job.py", "sh stub.sh"),
        ("timeout -k 10 180", "timeout -k 1 1"),
    ]
    if "flock -w 60" in command:
        replacements.append(("flock -w 60", "flock -w 1"))
    for old, new in replacements:
        assert command.count(old) == 1, old
        command = command.replace(old, new)
    command = command.replace("/home/youbike/", f"{base}/")
    assert "/home/youbike" not in command
    return command.replace("\\%", "%")  # cron 的 \% 跳脫還原成 %


def _leftover_processes() -> list[str]:
    found = []
    for proc in Path("/proc").iterdir():
        if proc.name.isdigit():
            try:
                cmdline = (proc / "cmdline").read_bytes().replace(b"\0", b" ")
            except OSError:
                continue
            if f"sleep {_MARKER}".encode() in cmdline:
                found.append(proc.name)
    return found


def _lock_is_free(path: Path) -> bool:
    import fcntl

    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(handle, fcntl.LOCK_UN)
        return True


@needs_shell
@pytest.mark.parametrize("task", ["expire", "purge"])
def test_crontab_shell_exit_codes_and_lock_release(tmp_path, task):
    import fcntl

    (tmp_path / "logs").mkdir()
    (tmp_path / "stub.sh").write_text(_STUB, encoding="utf-8")
    command = _shell_command(_cleanup_entries()[task][1].group(0), tmp_path)
    log = tmp_path / "logs" / "line-cleanup.log"
    lock = tmp_path / "line-cleanup.lock"

    def run(mode: str) -> list[str]:
        (tmp_path / "mode").write_text(mode, encoding="utf-8")
        log.write_text("", encoding="utf-8")
        done = subprocess.run(["sh", "-c", command], timeout=30, check=False)
        assert done.returncode == 0  # case 吃掉結束碼，cron 本身不會收到錯誤
        return log.read_text(encoding="utf-8").splitlines()

    assert run("ok") == [
        f'{{"task":"{task}","result":"ok"}}'
    ]  # 結束碼 0：只有程式的 JSON
    assert run("fail") == [f'{{"task":"{task}","result":"failed"}}']  # 結束碼 1

    lines = run("hang")  # 超過 timeout：TERM，結束碼 124
    assert len(lines) == 1 and lines[0].endswith(
        f"abnormal exit=124: line_cleanup_job {task}"
    )
    assert _lock_is_free(lock) and not _leftover_processes()

    lines = run("ignore_term")  # 忽略 TERM：-k 之後 KILL，結束碼 137
    assert len(lines) == 1 and lines[0].endswith(
        f"abnormal exit=137: line_cleanup_job {task}"
    )
    assert _lock_is_free(lock) and not _leftover_processes()

    with lock.open("a") as holder:  # 另一個執行持有鎖：結束碼 75
        fcntl.flock(holder, fcntl.LOCK_EX)
        lines = run("ok")
    assert len(lines) == 1 and lines[0].endswith(f"skipped: line_cleanup_job {task}")

    assert run("ok") == [f'{{"task":"{task}","result":"ok"}}']  # 鎖已釋放，可以再取得


# ---------------------------------------------------------------------------
# PostgreSQL 整合
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def schema():
    if psycopg is None:
        pytest.fail("已設定 YOUBIKE_TEST_DATABASE_URL 但未安裝 psycopg")
    name = f"youbike_test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(DB_URL, autocommit=True) as conn:
        database = conn.execute("SELECT current_database()").fetchone()[0]
        if "test" not in database.lower():
            pytest.fail(f"拒絕在資料庫 {database!r} 執行測試：名稱必須包含 'test'")
        conn.execute(f'CREATE SCHEMA "{name}"')
        try:
            conn.execute(f'SET search_path TO "{name}"')
            for migration in MIGRATIONS:
                conn.execute(migration.read_text(encoding="utf-8"))
            yield name
        finally:
            conn.execute("ROLLBACK")
            conn.execute(f'DROP SCHEMA "{name}" CASCADE')


@pytest.fixture
def connect(schema):
    """開新連線（search_path 指向測試 schema），記錄 backend pid；測試結束時全部關閉。"""
    opened = []

    def _connect(autocommit=True):
        conn = psycopg.connect(
            DB_URL, autocommit=autocommit, options=f"-c search_path={schema}"
        )
        opened.append(conn)
        return conn

    _connect.opened = opened
    yield _connect
    for conn in opened:
        if not conn.closed:
            conn.close()


@pytest.fixture
def db(connect):
    conn = connect()
    conn.execute(
        "TRUNCATE line_webhook_events, line_user_daily_usage, line_global_daily_usage"
    )
    return conn


def add_event(db, event_id, status, received_ago, updated_ago=None):
    """received_ago／updated_ago 是 interval 字串，例如 '7 days 1 minute'。"""
    db.execute(
        "INSERT INTO line_webhook_events"
        " (webhook_event_id, user_hash, event_type, status, received_at, updated_at)"
        " VALUES (%s, %s, 'message', %s, now() - %s::interval, now() - %s::interval)",
        (event_id, HASH_A, status, received_ago, updated_ago or received_ago),
    )


def statuses(db) -> dict[str, str]:
    rows = db.execute(
        "SELECT webhook_event_id, status FROM line_webhook_events"
    ).fetchall()
    return dict(rows)


def add_usage(db, day, user_hash=HASH_A):
    db.execute(
        "INSERT INTO line_global_daily_usage (usage_date, llm_calls) VALUES (%s, 1)"
        " ON CONFLICT DO NOTHING",
        (day,),
    )
    db.execute(
        "INSERT INTO line_user_daily_usage (usage_date, user_hash, llm_calls)"
        " VALUES (%s, %s, 1)",
        (day, user_hash),
    )


def usage_days(db) -> tuple[list[date], list[date]]:
    user = [
        r[0]
        for r in db.execute("SELECT usage_date FROM line_user_daily_usage ORDER BY 1")
    ]
    glob = [
        r[0]
        for r in db.execute("SELECT usage_date FROM line_global_daily_usage ORDER BY 1")
    ]
    return user, glob


def blocked_by(observer, waiter_pid, holder_pid) -> bool:
    row = observer.execute(
        "SELECT %s = ANY(pg_blocking_pids(%s))", (holder_pid, waiter_pid)
    ).fetchone()
    return bool(row[0])


@needs_db
def test_expire_marks_only_stale_open_events(db, connect, capsys):
    add_event(db, "STALE-RECEIVED", "received", "6 minutes")
    add_event(db, "STALE-PROCESSING", "processing", "1 hour", "6 minutes")
    add_event(db, "FRESH-PROCESSING", "processing", "1 hour", "4 minutes")
    add_event(db, "OLD-DONE", "done", "8 days")
    code, report, out = run_main(
        capsys, ["expire"], connect=connect, now=AFTER_TAIPEI_MIDNIGHT
    )
    assert (code, report) == (0, {"task": "expire", "result": "ok", "expired": 2})
    assert statuses(db) == {
        "STALE-RECEIVED": "failed",
        "STALE-PROCESSING": "failed",
        "FRESH-PROCESSING": "processing",
        "OLD-DONE": "done",  # expire 不刪資料、不動終止狀態
    }
    assert "STALE" not in out and "OLD-DONE" not in out  # 不輸出事件 ID


@needs_db
def test_purge_events_seven_day_boundary(db, connect, capsys):
    add_event(db, "DONE-OLD", "done", "7 days 1 minute")
    add_event(db, "FAILED-OLD", "failed", "7 days 1 minute")
    add_event(db, "DONE-KEEP", "done", "6 days 23 hours 59 minutes")
    add_event(
        db, "STUCK-OLD", "processing", "8 days"
    )  # 同一次先 expire 成 failed，再刪除
    add_event(db, "OPEN-NEW", "received", "1 minute")
    # 收到很久、但狀態剛更新的未結束事件：不逾時，也不能因為 received_at 舊就被刪除
    add_event(db, "OPEN-OLD-ACTIVE", "processing", "8 days", "2 minutes")
    code, report, out = run_main(
        capsys, ["purge"], connect=connect, now=AFTER_TAIPEI_MIDNIGHT
    )
    assert code == 0
    assert report["expired"] == 1
    assert report["events_deleted"] == 3
    assert statuses(db) == {
        "DONE-KEEP": "done",
        "OPEN-NEW": "received",
        "OPEN-OLD-ACTIVE": "processing",
    }
    for event_id in ("DONE-OLD", "FAILED-OLD", "STUCK-OLD", "OPEN-OLD-ACTIVE"):
        assert event_id not in out


@needs_db
def test_exact_boundaries_in_same_transaction(connect, db):
    """同一個交易內 now() 相同：剛好 7 天、剛好 5 分鐘都保留，多 1 微秒才處理。"""
    conn = connect(autocommit=False)
    try:
        for event_id, status, ago in [
            ("D-EXACT", "done", "7 days"),
            ("D-OVER", "done", "7 days 1 microsecond"),
            ("P-EXACT", "processing", "5 minutes"),
            ("P-OVER", "processing", "5 minutes 1 microsecond"),
        ]:
            add_event(conn, event_id, status, ago)
        assert conn.execute(PURGE_EVENTS, (EVENT_RETENTION_DAYS,)).rowcount == 1
        assert conn.execute(EXPIRE_OPEN).rowcount == 1
        assert statuses(conn) == {
            "D-EXACT": "done",
            "P-EXACT": "processing",
            "P-OVER": "failed",
        }
    finally:
        conn.rollback()


@needs_db
@pytest.mark.parametrize(
    ("now", "kept_from"),
    [
        (AFTER_TAIPEI_MIDNIGHT, date(2026, 11, 6)),  # 臺北已是 12/6
        (BEFORE_TAIPEI_MIDNIGHT, date(2026, 11, 5)),  # 臺北仍是 12/5
    ],
)
def test_purge_usage_thirty_day_boundary_in_taipei_date(
    db, connect, capsys, now, kept_from
):
    days = [date(2026, 11, 4), date(2026, 11, 5), date(2026, 11, 6), date(2026, 12, 5)]
    for day in days:
        add_usage(db, day)
    add_usage(db, date(2026, 11, 4), HASH_B)
    code, report, out = run_main(capsys, ["purge"], connect=connect, now=now)
    assert code == 0
    kept = [d for d in days if d >= kept_from]
    removed_days = len(days) - len(kept)
    assert report["usage_cutoff"] == kept_from.isoformat()
    assert report["global_usage_deleted"] == removed_days
    assert report["user_usage_deleted"] == removed_days + 1  # 11/4 有兩個使用者
    assert usage_days(db) == (kept, kept)
    assert HASH_A not in out and HASH_B not in out


@needs_db
def test_purge_is_idempotent(db, connect, capsys):
    add_event(db, "DONE-OLD", "done", "10 days")
    add_event(db, "DONE-KEEP", "done", "1 day")
    add_usage(db, date(2026, 10, 1))
    add_usage(db, date(2026, 12, 5))
    assert (
        run_main(capsys, ["purge"], connect=connect, now=AFTER_TAIPEI_MIDNIGHT)[0] == 0
    )
    code, report, _ = run_main(
        capsys, ["purge"], connect=connect, now=AFTER_TAIPEI_MIDNIGHT
    )
    assert code == 0
    assert report == {
        "task": "purge",
        "result": "ok",
        "usage_cutoff": "2026-11-06",
        "expired": 0,
        "events_deleted": 0,
        "user_usage_deleted": 0,
        "global_usage_deleted": 0,
    }
    assert statuses(db) == {"DONE-KEEP": "done"}
    assert usage_days(db) == ([date(2026, 12, 5)], [date(2026, 12, 5)])


@needs_db
def test_partial_commit_keeps_earlier_steps(db, connect, capsys):
    """真實 PostgreSQL：第 4 步失敗（資料表不存在），前 3 步維持提交，失敗的步驟沒有提交。"""
    add_event(db, "STUCK-OLD", "processing", "8 days", "10 minutes")
    add_event(db, "DONE-OLD", "done", "9 days")
    add_usage(db, date(2026, 10, 1))
    db.execute(
        "ALTER TABLE line_global_daily_usage RENAME TO line_global_daily_usage_x"
    )
    try:
        code, report, _ = run_main(
            capsys, ["purge"], connect=connect, now=AFTER_TAIPEI_MIDNIGHT
        )
    finally:
        db.execute(
            "ALTER TABLE line_global_daily_usage_x RENAME TO line_global_daily_usage"
        )
    assert code == 1
    assert report == {
        "task": "purge",
        "result": "failed",
        "usage_cutoff": "2026-11-06",
        "expired": 1,
        "events_deleted": 2,
        "user_usage_deleted": 1,
        "failed_step": "purge_global_usage",
        "commit_state": "not_committed",
        "error": "UndefinedTable",
        "sqlstate": "42P01",
    }
    assert statuses(db) == {}
    assert usage_days(db) == ([], [date(2026, 10, 1)])


def _run_job_in_thread(connect, task):
    """在另一個執行緒執行 main；回傳 (thread, 結果, 清理工作連線的 pid 清單)。"""
    pids: list[int] = []
    result: dict = {}

    def tracked_connect():
        conn = connect()
        pids.append(conn.info.backend_pid)
        return conn

    def target():
        result["code"] = job.main(
            [task], connect=tracked_connect, now=AFTER_TAIPEI_MIDNIGHT
        )

    worker = threading.Thread(target=target, daemon=True)
    worker.start()
    return worker, result, pids


@needs_db
def test_lock_timeout_fails_instead_of_hanging(db, connect, capsys, monkeypatch):
    """另一個交易鎖住逾時事件時，清理工作在 lock_timeout 後失敗結束，不會一直等。"""
    monkeypatch.setattr(job, "LOCK_TIMEOUT_MS", 200)
    add_event(db, "LOCKED", "processing", "1 hour", "10 minutes")
    holder = connect(autocommit=False)
    holder.execute(
        "SELECT 1 FROM line_webhook_events WHERE webhook_event_id = 'LOCKED' FOR UPDATE"
    )
    worker, result, _ = _run_job_in_thread(connect, "expire")
    worker.join(timeout=WAIT_SECONDS)
    holder.rollback()
    assert not worker.is_alive()
    report = json.loads(capsys.readouterr().out.strip())
    assert result["code"] == 1
    assert report == {
        "task": "expire",
        "result": "failed",
        "failed_step": "expire",
        "commit_state": "not_committed",
        "error": "LockNotAvailable",
        "sqlstate": "55P03",
    }
    assert statuses(db) == {"LOCKED": "processing"}  # 失敗的步驟整筆回滾


@needs_db
def test_statement_timeout_fails_instead_of_hanging(db, connect, capsys, monkeypatch):
    """lock_timeout 調大時，statement_timeout 仍會讓等待中的 SQL 失敗結束。"""
    monkeypatch.setattr(job, "LOCK_TIMEOUT_MS", 60_000)
    monkeypatch.setattr(job, "STATEMENT_TIMEOUT_MS", 300)
    add_event(db, "LOCKED", "processing", "1 hour", "10 minutes")
    holder = connect(autocommit=False)
    holder.execute(
        "SELECT 1 FROM line_webhook_events WHERE webhook_event_id = 'LOCKED' FOR UPDATE"
    )
    worker, result, _ = _run_job_in_thread(connect, "expire")
    worker.join(timeout=WAIT_SECONDS)
    holder.rollback()
    assert not worker.is_alive()
    report = json.loads(capsys.readouterr().out.strip())
    assert result["code"] == 1
    assert report == {
        "task": "expire",
        "result": "failed",
        "failed_step": "expire",
        "commit_state": "not_committed",
        "error": "QueryCanceled",
        "sqlstate": "57014",
    }
    assert statuses(db) == {"LOCKED": "processing"}


@needs_db
def test_race_finish_first_then_expire(db, connect, capsys):
    """API 的 finish 先鎖住列（未 COMMIT）→ 清理工作的 expire 等待 → finish 提交後 expire 重新評估、不改終止狀態。"""
    add_event(db, "E1", "processing", "1 hour", "10 minutes")
    holder = connect(autocommit=False)
    assert holder.execute(FINISH, ("done", "E1")).rowcount == 1
    worker, result, pids = _run_job_in_thread(connect, "expire")
    holder_pid = holder.info.backend_pid
    assert wait_for(lambda: bool(pids) and blocked_by(db, pids[0], holder_pid))
    holder.commit()
    worker.join(timeout=WAIT_SECONDS)
    assert not worker.is_alive()
    report = json.loads(capsys.readouterr().out.strip())
    assert result["code"] == 0
    assert report == {"task": "expire", "result": "ok", "expired": 0}
    assert statuses(db) == {"E1": "done"}


@needs_db
def test_race_expire_first_then_finish_and_mark_processing(db, connect):
    """清理工作的 expire 先鎖住列（未 COMMIT）→ API 的 finish 等待 → expire 提交後 finish 影響 0 列；
    之後 mark_processing 也影響 0 列：failed 不會回到 processing。"""
    add_event(db, "E2", "processing", "1 hour", "10 minutes")
    add_event(db, "E3", "received", "10 minutes")
    holder = connect(autocommit=False)
    assert holder.execute(EXPIRE_OPEN).rowcount == 2
    finisher = connect(autocommit=False)
    outcome: dict = {}

    def finish():
        outcome["rowcount"] = finisher.execute(FINISH, ("done", "E2")).rowcount
        finisher.commit()

    worker = threading.Thread(target=finish, daemon=True)
    worker.start()
    assert wait_for(
        lambda: blocked_by(db, finisher.info.backend_pid, holder.info.backend_pid)
    )
    holder.commit()
    worker.join(timeout=WAIT_SECONDS)
    assert not worker.is_alive()
    assert outcome["rowcount"] == 0
    assert db.execute(TO_PROCESSING, ("E3",)).rowcount == 0
    assert statuses(db) == {"E2": "failed", "E3": "failed"}
