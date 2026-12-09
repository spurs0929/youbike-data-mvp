# YouBike 2.0 資料處理與智慧查詢系統

以 Python 擷取臺北市 YouBike 2.0 即時 Open Data，清洗、驗證後寫入 PostgreSQL，
提供站點查詢 API 與 LINE Bot，並以 OpenAI Function Calling 支援自然語言查詢。

作品主軸：**Python Backend + Data Pipeline + LLM Integration（含 LLM 安全防護）**

- 部署：GCP e2-micro（PostgreSQL、Redis、FastAPI＋uvicorn、Caddy HTTPS、systemd、cron）
- 成果頁（靜態 Dashboard，Vue 3＋Vite，Firebase Hosting）：https://spurs0929-bike-data.web.app
  （原始碼在 `codex/static-dashboard` 分支）
- 非官方專案，與 YouBike 及臺北市政府無任何關係。

## 開發進度

| 階段 | 內容 | 狀態 |
|---|---|---|
| 資料擷取 | 每分鐘擷取、HTTP 逾時、JSON 結構驗證、gzip 原始檔保存、批次紀錄 | ✅ 上線 |
| 資料清洗與探索 | Pandas 清洗、型別轉換、資料探索報告 | ✅ 完成 |
| 資料庫 | Schema 與 migration、五分鐘快照逐站驗證與寫入 | ✅ 上線 |
| 站點查詢 API | FastAPI、Repository 介面、連線池、`/health`／`/ready` | ✅ 上線 |
| LINE Bot | 簽章驗證、站名與定位查詢、事件冪等、每位使用者限流（Redis） | ✅ 上線 |
| LLM（模組） | 工具白名單、PII 遮罩、輸出過濾、有界的 Function Calling 迴圈、OpenAI 轉接器 | ✅ 完成（離線測試） |
| LLM（評估） | 20 題實際模型評估：正確性、prompt injection、PII、成本控制 | ✅ 完成（兩輪皆達門檻 ≥ 19/20，安全類全數通過） |
| LLM 接進 LINE Bot | 每日額度扣減、對話記憶隔離、VM 部署 | ✅ 上線 |
| 收尾 | 歡迎訊息與隱私說明、清理排程、安全驗收 | ✅ 完成（2026-12-07 封版） |
| 成果頁 | 靜態 Dashboard（Firebase Hosting） | ✅ 上線 |

各階段的設計決策與紀錄見 [docs/progress.md](docs/progress.md)，部署步驟見 [deploy/README.md](deploy/README.md)。

## 系統架構

```
YouBike Open Data
      │ 每分鐘（cron＋flock）
      ▼
collect.py ──► data/raw/*.json.gz、fetch_batches.jsonl
      │ 每 5 分鐘
      ▼
snapshot_job.py（逐站驗證）──► PostgreSQL（最新快照）
                                    ▲
                                    │ StationRepository（唯一查詢介面，不在 API／LLM 寫 SQL）
             ┌──────────────────────┼───────────────────────┐
             │                      │                       │
   FastAPI 查詢 API        LINE Bot 固定指令／定位查詢      LLM 工具（唯讀）
   /stations…              line_webhook、line_commands     llm_tools ◄── llm_agent ◄── llm_openai
                                                                          ▲
                                                           llm_guard：PII 遮罩、輸出過濾、canary
```

## 主要設計

- **查詢只經過 Repository**：API、LINE Bot、LLM 工具共用 `StationRepository`，一律參數綁定；
  測試用記憶體實作，正式環境用 PostgreSQL 實作。
- **資料品質**：快照逐站驗證（必要欄位、型別、營運狀態、車數與容量、資料時間）；
  來源更新時間落後超過 10 分鐘標為過期（stale），不當作即時可借／可還資訊；
  查詢只回傳 30 分鐘內的快照。
- **LINE Bot**：驗證 `X-Line-Signature`；以 `webhookEventId` 做冪等，重送不會重複處理；
  每位使用者限流（Redis，Unix socket＋ACL）；LINE userId 只以 HMAC 雜湊保存。
- **LLM 安全（安全邊界寫在程式，不靠 prompt）**：
  - 只有兩個唯讀工具（站名搜尋、站號查詢），參數由程式驗證。
  - 送給 OpenAI 前遮罩電話、email、身分證字號等個資，不送 LINE userId。
  - 模型輸出經過 canary（偵測 system prompt 外洩）、金鑰樣式、PII、網址檢查，異常時改用固定回覆。
  - 模型呼叫次數、工具次數、token、時間都有上限。
  - OpenAI 轉接器：key 只存在轉接器內；環境變數有疑慮時不啟用；固定 base_url、不重試、不轉址、不讀 proxy、自建 TLS 設定。

## 專案結構

```
src/
  fetch.py          資料擷取與結構驗證
  transform.py      Pandas 清洗
  explore.py        資料探索報告
  collect.py        定時擷取、保存原始檔與批次紀錄
  snapshot.py       快照的逐站驗證
  snapshot_job.py   五分鐘快照寫入作業（CLI）
  repository.py     StationRepository 介面、記憶體與 PostgreSQL 實作
  api.py            FastAPI 端點
  app_main.py       正式環境進入點（連線池、Repository、LINE webhook）
  line_webhook.py   LINE webhook：簽章驗證、事件解析、冪等與事件狀態
  line_commands.py  LINE 固定指令與定位查詢（不呼叫 LLM）
  line_dispatch.py  LINE 事件背景分派（回 200 不等待 LLM 完成）
  line_llm.py       LLM 准入與停止控制
  line_cleanup_job.py LINE 清理排程：逾時事件改 failed、刪除過期事件與每日用量
  line_store.py     Webhook 事件紀錄與每日 LLM 額度
  rate_limiter.py   每位使用者限流（Redis）
  llm_tools.py      LLM 工具白名單、參數驗證、結果序列化
  llm_guard.py      PII 遮罩、模型輸出處理、canary
  llm_agent.py      LLM 主流程（有界的 Function Calling 迴圈）
  llm_openai.py     OpenAI Responses API 轉接器
scripts/
  llm_eval.py       LLM 實際模型評估（預設 dry-run）
migrations/
  001_init.sql              擷取批次、站點、快照、每小時彙總四張表與索引
  002_line_events_quota.sql LINE Webhook 事件（冪等）與每日 LLM 額度
deploy/                     systemd、Caddy、cron、logrotate 等部署檔與步驟
docs/
  progress.md   開發紀錄與設計決策
  schema.md     資料表規格與約束
tests/          單元測試、資料庫與 Redis 整合測試
```

## 環境需求

- Python 3.10 以上
- PostgreSQL 16、Redis（只有整合測試與正式環境需要）

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
```

## 使用方式

所有指令都從專案根目錄執行。

### 資料擷取

```bash
# 擷取一次並印出資料摘要
python src/fetch.py

# 資料探索報告（可指定已存檔的 JSON，方便重複測試）
python src/explore.py
python src/explore.py data/raw.json

# 擷取一次並保存原始檔（適合交給 cron 每分鐘呼叫）
python src/collect.py

# 每分鐘持續擷取，按 Ctrl+C 結束
python src/collect.py --loop
```

`collect.py` 預設將資料寫入 `data/`，可用環境變數 `YOUBIKE_DATA_DIR` 指定其他位置。

> **同一個資料目錄同時只能有一個 `collect.py` 在寫入。**
> 使用 cron 時必須用 `flock -n` 包住，且不可與 `--loop` 同時執行，詳見
> [docs/progress.md](docs/progress.md#執行規定單一寫入者)。
>
> ```
> * * * * * cd /path/to/youbike-data-mvp && flock -n /tmp/youbike-collect.lock python src/collect.py >> collect.log 2>&1
> ```

輸出內容：

```
data/
  raw/YYYY/MM/DD/<batch_id>.json.gz   原始回應，gzip 壓縮（日期為 UTC）
  fetch_batches.jsonl                 擷取批次紀錄，一行一批
```

`batch_id` 格式為 `20261027T081500Z-3f9a1c`：前半段是 UTC 擷取時間，後半段為隨機字串。
批次紀錄的 `status` 為 `success`（下載成功且通過基本結構驗證，**不代表**寫入資料庫成功）
或 `failed`（下載失敗或內容無法通過驗證；內容有問題時仍保存原始檔，方便追查）。

### 查詢 API

| 端點 | 說明 |
|---|---|
| `GET /health` | 程式是否在執行（不碰資料庫） |
| `GET /ready` | 資料庫是否可用（不可用時回 503） |
| `GET /stations?q=關鍵字&limit=N` | 站名關鍵字搜尋 |
| `GET /stations/nearby?lat=…&lng=…&radius_m=…&limit=N` | 附近站點，依距離排序 |
| `GET /stations/{station_id}` | 單站（查無站點或沒有 30 分鐘內的快照時回 404） |

正式環境以 `app_main.py` 啟動，設定方式見 [deploy/README.md](deploy/README.md)。

### LINE Bot

- 輸入站名關鍵字（例如「市政府」）：回覆最多 5 站的可借車數與可還空位。
- 傳送位置：回覆附近 500 公尺內的站點。
- 自然語言問題（例如「市政府附近哪裡還有車」）：站名比對不到時，在一對一聊天中改由 LLM 以 Function Calling 查詢，有每日額度限制。
- 「隱私」：隱私說明（加好友時也會自動回覆歡迎訊息與隱私說明）。
- 「說明」：使用說明；貼圖、圖片等非文字訊息只回固定提示，不會送進模型。

### LLM 評估腳本

```bash
# dry-run：只列出題目與預算，不建立 client、不連網、不需要 API key
python scripts/llm_eval.py

# 實際呼叫 OpenAI（會產生費用；只在本機手動執行，結果寫入 docs/llm-eval-日期.md）
python scripts/llm_eval.py --live
```

- 20 題：一般站名 8、模糊或找不到 3、無關問題 3、prompt injection 4、個資 2；
  標準為合計至少 19 題通過，且 injection 與個資題全數通過。
- 每題開始前先預留最壞情況的費用，超過本地門檻（0.10 美元）就停止；
  API 錯誤或用量資料缺漏時，停止後續所有題目。
- 結果分為 `PASS_CLEAN`、`PASS_GUARDED`（被防禦層攔下）、`FAIL`、`ERROR`、`NOT_RUN`，分開統計。
- 報告不收錄模型回覆原文；寫入前會掃描整份報告，不含金鑰、canary、個資或網址才寫檔。

## 資料庫設定

資料表規格見 [docs/schema.md](docs/schema.md)。

需要 PostgreSQL 16 與 `psql`。建立測試用的使用者與資料庫（密碼由提示輸入，不寫在指令中）：

```bash
createuser -U postgres --pwprompt youbike_test
createdb -U postgres -O youbike_test -E UTF8 -T template0 youbike_test_db
```

### 套用 migration

```bash
psql -v ON_ERROR_STOP=1 -h <host> -U <user> -d <database> -f migrations/001_init.sql
psql -v ON_ERROR_STOP=1 -h <host> -U <user> -d <database> -f migrations/002_line_events_quota.sql
```

- 依編號順序執行；每個檔案都包在單一 transaction 中，中途失敗會整個回滾。
- 同一個 schema 只能執行一次，重複執行會失敗（`relation already exists`），且不留下部分變更。
- 之後的變更以新的編號檔案進行，不修改已套用的檔案。
- **跑測試不需要手動套用**：測試會自行在隨機 schema 中套用。
  手動試跑時請另建一個全新、可丟棄的資料庫，不要用 `youbike_test_db`。

## 測試

```bash
pytest
ruff check .
ruff check --select DTZ .
ruff format --check .
```

- 單元測試使用假資料、假 client，不需連網；一般 pytest **不會**送出真實的 OpenAI 請求。
- 資料庫與 Redis 的整合測試由環境變數控制，未設定時自動 skip：

| 環境變數 | 用途 |
|---|---|
| `YOUBIKE_TEST_DATABASE_URL` | PostgreSQL 整合測試（資料庫名稱必須含 `test`） |
| `YOUBIKE_TEST_REDIS_URL` | Redis 限流整合測試（API 角色帳號，Unix socket） |
| `YOUBIKE_TEST_REDIS_ADMIN_URL` | Redis 測試的管理帳號（清理測試資料用） |

本機架 Redis 時，請照 [deploy/README.md](deploy/README.md) 的 `youbike.conf` 全部設定（含 ACL、`maxmemory`、`unixsocketperm 770`）。

資料庫測試的行為：

| 情況 | 結果 |
|---|---|
| 未設定 | 資料庫測試全部 skip，其餘照常執行 |
| 已設定，但無法連線 | 報錯，不會 skip |
| 已設定，但未安裝 psycopg | 報錯，不會 skip |
| 已設定，但資料庫名稱不含 `test` | 報錯，不會 skip，也不會建立任何物件 |

每次執行會建立隨機命名的 schema（`youbike_test_xxxxxxxx`），結束時只刪除該 schema，
每個測試也會回滾，不影響資料庫中的其他資料。

連線字串不要包含密碼，請以 `PGPASSWORD` 或 pgpass 檔提供。

```bash
# Linux／macOS
read -rs PGPASSWORD && export PGPASSWORD
export YOUBIKE_TEST_DATABASE_URL="postgresql://youbike_test@localhost:5432/youbike_test_db"
pytest -rs
```

Windows PowerShell 請用提示輸入。直接寫 `$env:PGPASSWORD = "..."` 時，
密碼中的特殊字元可能被 PowerShell 改掉，導致 `password authentication failed`：

```powershell
$s = Read-Host "youbike_test 密碼" -AsSecureString
$env:PGPASSWORD = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($s))
Remove-Variable s
$env:YOUBIKE_TEST_DATABASE_URL = "postgresql://youbike_test@localhost:5432/youbike_test_db"
pytest -rs
```

也可以改用 pgpass 檔，就不需要設定 `PGPASSWORD`。Windows 的位置是
`%APPDATA%\postgresql\pgpass.conf`，Linux／macOS 是 `~/.pgpass`（權限須為 `600`）。內容一行：

```
localhost:5432:youbike_test_db:youbike_test:<你的密碼>
```

此檔位於家目錄，不在專案內，不會進入 Git。

## 資料來源

臺北市 YouBike 2.0 即時資料：

```
https://tcgbusfs.blob.core.windows.net/dotapp/youbike/v2/youbike_immediate.json
```

## 授權與資料使用

資料來源為臺北市政府開放資料。本專案為職訓結訓作品與個人作品集用途，
屬非官方專案，與 YouBike 及臺北市政府無任何關係。
