"""Tests for app_main.configure_logging()（B1a）：專案 logger 的 INFO 輸出到 stderr，其他不變。

conftest.py 的 autouse fixture 會在每個測試後還原 root handler 與 logger 等級。
uvicorn 的整合測試在獨立的子程序執行（B1a-2），不改動 pytest 程序的 logging 狀態。
"""

import io
import logging
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

import app_main


@pytest.fixture
def stream():
    """把 configure_logging 的 handler 改寫到記憶體，回傳該 stream。"""
    root = logging.getLogger()
    for handler in list(root.handlers):  # pytest 的 handler 不影響本測試的判斷
        if handler.get_name() == app_main.LOG_HANDLER_NAME:
            root.removeHandler(handler)
    handler = app_main.configure_logging()
    buffer = io.StringIO()
    handler.setStream(buffer)
    return buffer


def lines(buffer):
    return [line for line in buffer.getvalue().splitlines() if line]


def test_project_info_is_written(stream):
    logging.getLogger("line_webhook").info("LINE event outcome=answered")
    assert lines(stream) == ["INFO line_webhook: LINE event outcome=answered"]


@pytest.mark.parametrize("name", app_main.PROJECT_LOGGERS)
def test_every_project_logger_is_info(stream, name):
    assert logging.getLogger(name).getEffectiveLevel() == logging.INFO
    logging.getLogger(name).debug("debug 不輸出")
    logging.getLogger(name).info("info 輸出")
    assert lines(stream) == [f"INFO {name}: info 輸出"]


@pytest.mark.parametrize(
    "name", ["httpx", "httpcore", "urllib3", "psycopg.pool", "redis", "linebot"]
)
def test_third_party_info_is_not_written_but_warning_is(stream, name):
    other = logging.getLogger(name)
    other.setLevel(
        logging.DEBUG
    )  # 就算第三方自己開到 DEBUG，handler 也只收 WARNING 以上
    other.debug("Authorization: Bearer secret-token")
    other.info("POST https://api.line.me/v2/bot/message/reply")
    other.warning("pool warning")
    assert lines(stream) == [f"WARNING {name}: pool warning"]
    other.setLevel(logging.NOTSET)


def test_root_level_is_not_lowered(stream):
    assert logging.getLogger().level == logging.WARNING


def test_configure_twice_adds_one_handler_and_no_duplicate_lines(stream):
    first = [
        h
        for h in logging.getLogger().handlers
        if h.get_name() == app_main.LOG_HANDLER_NAME
    ]
    again = app_main.configure_logging()
    second = [
        h
        for h in logging.getLogger().handlers
        if h.get_name() == app_main.LOG_HANDLER_NAME
    ]
    assert len(first) == len(second) == 1 and again is first[0]
    logging.getLogger("app_main").warning("只出現一次")
    assert lines(stream) == ["WARNING app_main: 只出現一次"]


def test_uvicorn_loggers_are_untouched(stream):
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        assert name not in app_main.PROJECT_LOGGERS
    logging.getLogger("uvicorn.access").info('127.0.0.1 "GET /stations/nearby?lat=25"')
    assert lines(stream) == []


def test_production_app_configures_logging():
    root = logging.getLogger()
    root.handlers[:] = [
        h for h in root.handlers if h.get_name() != app_main.LOG_HANDLER_NAME
    ]
    logging.getLogger("line_webhook").setLevel(logging.NOTSET)
    app_main.create_production_app({"YOUBIKE_DATABASE_URL": "postgresql:///youbike"})
    names = [h.get_name() for h in root.handlers]
    assert names.count(app_main.LOG_HANDLER_NAME) == 1
    assert logging.getLogger("line_webhook").level == logging.INFO


# ================================================================ uvicorn 整合（B1a-2，子程序）

ROOT = Path(__file__).resolve().parent.parent
UNIT = ROOT / "deploy" / "youbike-api.service"

# 子程序：用 systemd unit 的 ExecStart 參數走 uvicorn 真正的 CLI 解析與 logging 設定，
# 只把 Server.run 換掉（不開 port）：載入 app（會呼叫 create_production_app）後送出測試日誌就結束。
_CHILD = """
import importlib, logging, sys
import uvicorn.server

def fake_run(self, sockets=None):
    self.config.load()  # 與 Server.serve 相同：import app_main 並呼叫 factory
    logging.getLogger("line_webhook").info("probe-info")
    logging.getLogger("line_webhook").debug("probe-debug")
    logging.getLogger("app_main").warning("probe-warning")
    logging.getLogger("httpx").warning("probe-third-party-warning")
    logging.getLogger("urllib3").info("probe-third-party-info")
    names = [h.get_name() or type(h).__name__ for h in logging.getLogger().handlers]
    print("ROOT_HANDLERS=" + ",".join(names))
    print("ROOT_LEVEL=" + logging.getLevelName(logging.getLogger().level))
    self.started = True  # uvicorn 啟動後會檢查；沒設定時以結束代碼 3 結束

uvicorn.server.Server.run = fake_run
cli = importlib.import_module("uvicorn.main").main
cli.main(sys.argv[1:], prog_name="uvicorn", standalone_mode=False)
"""


def _exec_start_args() -> list[str]:
    text = re.sub(r"\\\n\s*", " ", UNIT.read_text(encoding="utf-8"))
    (line,) = [ln for ln in text.splitlines() if ln.strip().startswith("ExecStart=")]
    args = line.split("=", 1)[1].split()
    assert args[0].endswith("/uvicorn")
    return args[1:]


def test_unit_does_not_override_uvicorn_logging():
    # 改用 --log-config 等設定時，root 可能多出 handler 而重複輸出：需重新評估本檔的測試
    args = _exec_start_args()
    assert not any(
        a.startswith(("--log-config", "--log-level", "--use-colors")) for a in args
    )


@pytest.fixture(scope="module")
def uvicorn_run():
    # 沿用目前環境（Windows 需要 SYSTEMROOT 等），但拿掉本專案的設定，避免讀到真實金鑰或 Redis
    env = {
        k: v for k, v in os.environ.items() if not k.startswith(("YOUBIKE_", "LINE_"))
    }
    env["YOUBIKE_DATABASE_URL"] = "postgresql:///youbike"  # 不會連線（lifespan 未啟動）
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, "-c", _CHILD, *_exec_start_args()],
        check=False,  # 結束代碼由測試自己檢查並印出 stderr
        cwd=ROOT / "src",
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )


def test_uvicorn_startup_writes_each_project_log_once(uvicorn_run):
    assert uvicorn_run.returncode == 0, uvicorn_run.stderr[-2000:]
    err = uvicorn_run.stderr.splitlines()
    assert err.count("INFO line_webhook: probe-info") == 1
    assert err.count("WARNING app_main: probe-warning") == 1
    assert err.count("WARNING httpx: probe-third-party-warning") == 1
    assert sum("probe-info" in line for line in err) == 1  # 沒有其他 handler 再印一次
    assert not any("probe-debug" in line for line in err)
    assert not any("probe-third-party-info" in line for line in err)


def test_uvicorn_startup_root_has_only_our_handler(uvicorn_run):
    out = uvicorn_run.stdout.splitlines()
    assert f"ROOT_HANDLERS={app_main.LOG_HANDLER_NAME}" in out
    assert "ROOT_LEVEL=WARNING" in out
