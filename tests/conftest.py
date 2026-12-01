"""測試共用設定。

app_main.create_production_app() 會呼叫 configure_logging()（B1a），在 root logger 加 handler、
把專案 logger 設成 INFO。這是程序層級的全域狀態：每個測試結束後還原，避免影響其他測試。
llm_openai 建立 client 時會把第三方 logger 設成 WARNING（B2c），一併還原。

B2c：一般測試不得使用真的 OpenAI key、不得連到 OpenAI。
- 每個測試開始前移除所有 OPENAI_*、AZURE_OPENAI_* 環境變數（含開發者自己設的 key）。
- 解析 *.openai.com 主機名稱一律失敗：就算有程式漏掉假 transport，也不會真的送出請求。
"""

import logging
import os
import socket

import pytest

import app_main

_OPENAI_ENV_PREFIXES = ("OPENAI_", "AZURE_OPENAI_")
_THIRD_PARTY_LOGGERS = ("openai", "httpx2", "httpcore2")


@pytest.fixture(autouse=True)
def _no_openai_environment(monkeypatch):
    for name in list(os.environ):
        if name.upper().startswith(_OPENAI_ENV_PREFIXES):
            monkeypatch.delenv(name)


def _is_openai_host(host) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if not isinstance(host, str):
        return False
    host = host.lower().rstrip(".")
    return host == "openai.com" or host.endswith(".openai.com")


@pytest.fixture(autouse=True)
def _block_openai_network(monkeypatch):
    real_getaddrinfo = socket.getaddrinfo

    def guarded(host, *args, **kwargs):
        if _is_openai_host(host):
            raise OSError("tests must not connect to OpenAI")
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", guarded)


@pytest.fixture(autouse=True)
def _restore_logging_state():
    root = logging.getLogger()
    handlers = list(root.handlers)
    root_level = root.level
    names = (*app_main.PROJECT_LOGGERS, *_THIRD_PARTY_LOGGERS)
    levels = {name: logging.getLogger(name).level for name in names}
    yield
    root.handlers[:] = handlers
    root.setLevel(root_level)
    for name, level in levels.items():
        logging.getLogger(name).setLevel(level)
