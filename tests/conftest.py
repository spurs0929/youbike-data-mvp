"""測試共用設定。

app_main.create_production_app() 會呼叫 configure_logging()（B1a），在 root logger 加 handler、
把專案 logger 設成 INFO。這是程序層級的全域狀態：每個測試結束後還原，避免影響其他測試。
"""

import logging

import pytest

import app_main


@pytest.fixture(autouse=True)
def _restore_logging_state():
    root = logging.getLogger()
    handlers = list(root.handlers)
    root_level = root.level
    levels = {name: logging.getLogger(name).level for name in app_main.PROJECT_LOGGERS}
    yield
    root.handlers[:] = handlers
    root.setLevel(root_level)
    for name, level in levels.items():
        logging.getLogger(name).setLevel(level)
