"""Tests for app_main.configure_logging()（B1a）：專案 logger 的 INFO 輸出到 stderr，其他不變。

conftest.py 的 autouse fixture 會在每個測試後還原 root handler 與 logger 等級。
"""

import io
import logging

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
