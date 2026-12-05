"""正式環境進入點：讀環境變數 → 建立連線池與 Repository → create_app（API-2b）。

啟動方式（uvicorn 自 LINE-0 起列入 requirements.txt；systemd 在 API-3）：

    uvicorn app_main:create_production_app --factory

環境變數：
- YOUBIKE_DATABASE_URL（必要）：與 4C 相同，VM 上為 postgresql:///youbike（Unix socket＋peer 驗證）。
  未設定或空白時，create_production_app() 直接丟 MissingConfigError，app 不會啟動。
- LINE_CHANNEL_SECRET、LINE_CHANNEL_ACCESS_TOKEN（LINE-0）：兩個都有設定時 /line/webhook 才會處理請求
  （LINE-1 起以同一個 repository 回答站名、站號與位置查詢）；
  任一個未設定或空白時 webhook 一律回 503（fail closed），查詢 API 照常運作，啟動時寫一筆 WARNING。
- YOUBIKE_USER_HMAC_KEY（LINE-2b）：資料庫用的 userId HMAC 金鑰（十六進位、至少 32 bytes）。
  未設定、空白或格式錯誤時 webhook 一律回 503，查詢 API 照常運作，啟動時寫一筆 WARNING（不印出金鑰）。
  Webhook 事件的冪等與狀態（line_store.PooledLineEventStore）與查詢共用同一個連線池；
  需要先套用 migration 002 並重新執行 deploy/api-db-role.sql。
- YOUBIKE_REDIS_URL（LINE-2c）：LINE Bot 每位使用者限流用的 Redis（例如 unix:///run/redis/redis-server.sock?db=0）。
  未設定時 webhook 一律回 503，查詢 API 照常運作，啟動時寫一筆 WARNING（不印出連線字串）。
  啟動時不連線：Redis 不在時 API 照常啟動，LINE 的訊息事件 fail-closed（回固定訊息）。

連線池（psycopg_pool）：
- min_size=1、max_size=4：一個 app instance 最多 4 條連線。VM 的 max_connections=20，
  扣除保留連線、4C 與手動 psql 後仍有餘裕；FastAPI 執行緒池（預設 40）再多請求也只會排隊借連線。
- timeout=5 秒：借不到連線時丟 PoolTimeout → RepositoryUnavailableError → HTTP 503。
- check=ConnectionPool.check_connection：借出前確認連線仍可用（資料庫重啟後，
  舊連線會被換掉，不會讓第一個請求失敗）。代價是每次借用多一次本機往返。
- open(wait=False)：在 lifespan 開啟，不等待第一條連線建立。資料庫離線時 app 照樣啟動，
  /health 回 200、/ready 回 503；資料庫恢復後連線池在背景重連，/ready 轉回 200。
- lifespan 結束時 close()，連線全部關閉。

LINE 事件分派器（C2b-2a）：
- create_app_with_pool() 建立一個全服務共用的 line_dispatch.BoundedDispatcher（執行緒 4、名額 16），
  存在 app.state.line_dispatcher，交給 webhook 處理不必在回 200 前完成的事件（回 200 不等它完成，
  但任務可能在回 200 之前就開始）。
- lifespan 結束時先 shutdown 分派器（停止接受新任務、取消排隊中的任務、等執行中的任務最多 5 秒），
  再關閉連線池；分派器 shutdown 失敗時仍會關閉連線池。shutdown 會阻塞，放到執行緒池執行。
- 「shutdown 在 5 秒內返回」不等於「程序在 5 秒內結束」：執行中的任務不會被強制終止。
  SIGTERM 實測與 systemd TimeoutStopSec 驗證是部署前的阻擋條件。

日誌（B1a）：create_production_app() 呼叫 configure_logging()。
- 只把本專案的 logger（PROJECT_LOGGERS）設成 INFO；root logger 的等級不變（WARNING）。
- 在 root 加一個輸出到 stderr（systemd 收進 journal）的 handler，過濾規則：
  專案 logger 的 INFO 以上，或任何 logger 的 WARNING 以上。
  第三方套件（httpx、urllib3、psycopg、redis 等）的 INFO／DEBUG 不會輸出；
  它們的 WARNING 以上照常輸出（與原本 Python 預設的 lastResort 行為相同，只是多了格式）。
- uvicorn 自己的 logger（uvicorn、uvicorn.error）有自己的 handler 且不往上傳，不受影響、不會重複；
  access log 在 systemd unit 以 --no-access-log 關閉。
- 重複呼叫不會重複加 handler（以 handler 名稱判斷）。

api.py 不匯入本模組；測試可以只用 InMemoryStationRepository。
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import FastAPI
from psycopg_pool import ConnectionPool
from starlette.concurrency import run_in_threadpool

from api import create_app
from line_dispatch import BoundedDispatcher, Dispatcher
from line_store import PooledLineEventStore
from line_webhook import (
    USER_HASH_KEY_ENV,
    LineConfig,
    create_line_router,
    read_line_config,
    read_user_hash_key,
)
from rate_limiter import (
    REDIS_URL_ENV,
    RateLimiter,
    RedisRateLimiter,
    build_redis_client,
    read_redis_url,
)
from repository import PooledStationRepository

logger = logging.getLogger(__name__)

DATABASE_URL_ENV = "YOUBIKE_DATABASE_URL"
POOL_MIN_SIZE = 1
POOL_MAX_SIZE = 4
POOL_TIMEOUT_S = 5.0
APPLICATION_NAME = "youbike-api"  # 顯示在 pg_stat_activity.application_name

# 本專案 API 程序會用到的 logger（各模組以 logging.getLogger(__name__) 建立）
PROJECT_LOGGERS = (
    "api",
    "app_main",
    "line_commands",
    "line_dispatch",
    "line_store",
    "line_webhook",
    "rate_limiter",
    "repository",
)
LOG_HANDLER_NAME = "youbike-api-stderr"
LOG_FORMAT = "%(levelname)s %(name)s: %(message)s"  # 時間由 journald 加上


class _ProjectOrWarningFilter(logging.Filter):
    """專案 logger 的紀錄全部通過（等級由 logger 本身控制）；其他 logger 只通過 WARNING 以上。"""

    def filter(self, record: logging.LogRecord) -> bool:
        return record.name in PROJECT_LOGGERS or record.levelno >= logging.WARNING


def configure_logging(root: logging.Logger | None = None) -> logging.Handler:
    """正式環境的日誌設定（見模組說明）。可重複呼叫；回傳 root 上的那個 handler。"""
    root = logging.getLogger() if root is None else root
    for name in PROJECT_LOGGERS:
        logging.getLogger(name).setLevel(logging.INFO)
    for existing in root.handlers:
        if existing.get_name() == LOG_HANDLER_NAME:
            return existing
    handler = logging.StreamHandler(sys.stderr)
    handler.set_name(LOG_HANDLER_NAME)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    handler.addFilter(_ProjectOrWarningFilter())
    root.addHandler(handler)
    return handler


class MissingConfigError(RuntimeError):
    """缺少必要的環境變數。"""


def read_database_url(environ: Mapping[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    url = env.get(DATABASE_URL_ENV, "").strip()
    if not url:
        raise MissingConfigError(
            f"缺少環境變數 {DATABASE_URL_ENV}（PostgreSQL 連線字串，"
            "例如 VM 上為 postgresql:///youbike）"
        )
    return url


def build_pool(conninfo: str, **overrides) -> ConnectionPool:
    """建立尚未開啟的連線池。overrides 只供測試調整（例如縮短 timeout）。"""
    settings = {
        "min_size": POOL_MIN_SIZE,
        "max_size": POOL_MAX_SIZE,
        "timeout": POOL_TIMEOUT_S,
        "check": ConnectionPool.check_connection,
        "kwargs": {"application_name": APPLICATION_NAME},
        "name": APPLICATION_NAME,
    }
    settings.update(overrides)
    # open=False：建立時不連線，由 lifespan 以 open(wait=False) 開啟。
    return ConnectionPool(conninfo, open=False, **settings)


def create_app_with_pool(
    pool: ConnectionPool,
    *,
    clock: Callable[[], datetime] | None = None,
    line_config: LineConfig | None = None,
    user_hash_key: bytes | None = None,
    rate_limiter: RateLimiter | None = None,
    dispatcher: Dispatcher | None = None,
) -> FastAPI:
    """以指定的連線池建立 app；lifespan 負責開啟與關閉連線池、關閉分派器。

    line_config、user_hash_key 或 rate_limiter 為 None 時 /line/webhook 一律 503（fail closed）。
    clock、dispatcher 只供測試注入；dispatcher 為 None 時建立 BoundedDispatcher（預設數值）。
    """
    repo_kwargs = {} if clock is None else {"clock": clock}
    repository = PooledStationRepository(pool, **repo_kwargs)
    if dispatcher is None:
        dispatcher = BoundedDispatcher()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        pool.open(wait=False)
        try:
            yield
        finally:
            # 順序：先停分派器（背景任務還會用連線池），再關閉連線池；兩者都會阻塞，放到執行緒執行。
            try:
                await run_in_threadpool(dispatcher.shutdown)
            finally:
                await run_in_threadpool(pool.close)

    app = create_app(repository, readiness_check=repository.ping, lifespan=lifespan)
    app.include_router(
        create_line_router(
            line_config,
            repository=repository,
            event_store=PooledLineEventStore(pool),
            user_hash_key=user_hash_key,
            rate_limiter=rate_limiter,
            dispatcher=dispatcher,
        )
    )
    app.state.pool = pool
    app.state.line_dispatcher = dispatcher
    return app


def create_production_app(environ: Mapping[str, str] | None = None) -> FastAPI:
    """正式環境的 app 工廠。缺少 YOUBIKE_DATABASE_URL 時丟 MissingConfigError。"""
    configure_logging()
    database_url = read_database_url(environ)
    line_config = read_line_config(environ)
    if line_config is None:
        logger.warning(
            "LINE 金鑰未設定（LINE_CHANNEL_SECRET、LINE_CHANNEL_ACCESS_TOKEN），"
            "/line/webhook 將一律回 503"
        )
    user_hash_key = read_user_hash_key(environ)
    if user_hash_key is None:
        logger.warning(
            "%s 未設定或格式錯誤（需要十六進位、至少 32 bytes），/line/webhook 將一律回 503",
            USER_HASH_KEY_ENV,
        )
    redis_url = read_redis_url(environ)
    rate_limiter = None
    if redis_url is None:
        logger.warning("%s 未設定，/line/webhook 將一律回 503", REDIS_URL_ENV)
    else:
        try:
            rate_limiter = RedisRateLimiter(build_redis_client(redis_url))
        except ValueError:
            # 格式錯誤（例如不支援的 scheme）：不讓整個 API 起不來，只關閉 LINE webhook；不印出連線字串
            logger.warning("%s 格式錯誤，/line/webhook 將一律回 503", REDIS_URL_ENV)
    return create_app_with_pool(
        build_pool(database_url),
        line_config=line_config,
        user_hash_key=user_hash_key,
        rate_limiter=rate_limiter,
    )
