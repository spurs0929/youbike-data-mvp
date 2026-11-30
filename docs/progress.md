# 開發紀錄與設計決策

記錄每個批次實際完成的內容、做出的設計決策與理由，以及已知限制。
整體架構與後續規劃以「YouBike 2.0 專案設計定版 v1.3」為準，本文件只記錄已實作的部分。

- 最後更新：2026-11-29
- 測試數量：957 項（transform 28、collect 39、schema 61、schema_002 65、migration_files 8、check_health 13、snapshot 100、
  snapshot_job 129、snapshot_job_db 26、repository 67、repository_db 34、api 69、api_db 10、line_webhook 99、line_commands 48、
  line_store 26、rate_limiter 58、rate_limiter_redis 28、deploy_api 49）。
  未設定測試資料庫與測試 Redis 時 Linux 為 733 passed、224 skipped（需要資料庫 196 項：schema、schema_002、snapshot_job_db、
  repository_db、api_db；需要真實 Redis 28 項：rate_limiter_redis）；Windows 本機另有 3 項 skip，預期為 730 passed、227 skipped。

---

## 總覽

```
YouBike Open Data
      │
      ▼
fetch.py      下載 → 結構驗證            （Batch 1）
      │
      ├──► collect.py  gzip 原始檔 + 批次紀錄   （Batch 3）
      │
      ▼
transform.py  Pandas 清洗與型別轉換      （Batch 2）

collect.py 產生的 gzip 原始檔 + fetch_batches.jsonl
      │
      ▼
snapshot_job.py  每 5 分鐘一個時間槽：挑批次、讀原始檔        （4C-3）
      │          └─ snapshot.py 逐站驗證（內部呼叫 clean()）  （4C-2）
      ▼
PostgreSQL  fetch_batches、stations、station_snapshots         （4A、4C-3）
      │
      ▼
repository.py  StationRepository：最新快照查詢（psycopg_pool 連線池）  （API-1、API-2b）
      │
      ▼
api.py / app_main.py  FastAPI 三個查詢端點＋/health、/ready      （API-2a、API-2b）
      └─ line_webhook.py  POST /line/webhook（LINE 簽章驗證、事件分派）    （LINE-0）
           ├─ line_commands.py  說明、站號、站名搜尋、定位查詢（經 StationRepository）（LINE-1）
           ├─ line_store.py  事件冪等與狀態（line_webhook_events，與查詢共用連線池）  （LINE-2b）
           └─ rate_limiter.py  每位使用者限流（本機 Redis，Unix socket）  （LINE-2c）
```

`collect.py` 只負責把原始資料保存下來，不碰資料庫。
`snapshot_job.py` 讀取 `collect.py` 的輸出，經 `snapshot.py` 驗證後寫入 PostgreSQL。
兩者只透過資料目錄銜接，擷取不受資料庫狀態影響。

部署：GCP e2-micro 上以 cron 每分鐘執行 `collect.py`（D0），每 5 分鐘執行 `snapshot_job.py`（D1），見下方。
API 尚未部署：API-3a 的部署檔已在 repo（`deploy/youbike-api.service`、`deploy/api-db-role.sql`、`deploy/Caddyfile`），
VM 安裝在 API-3b。

---

## Batch 1：資料擷取（`src/fetch.py`）

### 功能

- 以 `requests` 下載即時 JSON。
- 逾時設定 `(5, 30)`：建立連線最多 5 秒，讀取最多 30 秒。
- 網路錯誤、HTTP 錯誤、非 JSON 回應、結構不符，一律轉為 `FetchError`，呼叫端只需處理一種例外。
- `summarize()` 輸出站點數、行政區分布、`act` 統計、時間範圍等摘要。

### 設計決策

- **在資料入口就失敗**：上游曾將欄位從 `tot / sbi / bemp` 改名為 `Quantity / available_*`。
  因此用 `REQUIRED_FIELDS` 檢查必要欄位，欄位再改名時立即失敗，不讓錯誤資料流入下游。
- **只驗證結構，不驗證內容**：這一層只檢查最外層是否為非空 list、每筆是否為 dict、必要欄位是否存在。
  型別、數值範圍、缺失值等內容驗證交給 Batch 2。
- **下載與解析分開**（Batch 3 時拆分）：`fetch_raw()` 只回傳原始 bytes，`parse_stations()` 負責解析與驗證，
  `fetch_stations()` 組合兩者，對外行為不變。拆分是為了讓 Batch 3 能保存上游實際回傳的內容。

---

## Batch 2：資料清洗與探索（`src/transform.py`、`src/explore.py`）

### 欄位對應

| 原始欄位 | 清洗後 | 型別 |
|---|---|---|
| sno | station_id | string |
| sna | station_name | string（移除 `YouBike2.0_` 前綴） |
| sarea | district | string |
| ar | address | string |
| latitude / longitude | latitude / longitude | float64 |
| Quantity | total_spaces | Int64 |
| available_rent_bikes | available_bikes | Int64 |
| available_return_bikes | available_spaces | Int64 |
| act | is_active | bool |
| infoTime / srcUpdateTime / updateTime | info_time / src_update_time / update_time | datetime（Asia/Taipei） |

捨棄的欄位：英文版本欄位（`sareaen`、`snaen`、`aren`，標點格式不一致且目前不用），
以及與 `infoTime` 重複的 `mday`、`infoDate`。

### 設計決策

- **資料有問題就停止，不自行猜測**：所有資料層級的問題都以 `TransformError` 離開模組；程式錯誤則維持原本的例外類型，不混在一起。
- **`station_id` 保留為文字**：它是識別碼，不會拿來做數學運算。
- **用 `string` 而非 `astype(str)`**：後者會把缺失值變成字面上的 `"None"`。
- **用 `Int64`（可為空的整數）**：缺失值保留為 `<NA>`，不會讓整欄被迫變成 float。
- **`act` 只接受 `"1"` / `"0"`**：出現其他值就停止，因為不知道它代表什麼。
- **時間明確指定為台灣時區**：來源字串沒有時區資訊，但實際是台灣當地時間。
- **同一次回應中的重複資料**：完全相同的列直接移除；同一個 `station_id` 卻內容不同則視為衝突並停止。
  不同次擷取之間的重複資料留待後續批次處理。

### 資料探索（`explore.py`）

只觀察、不修正。檢查項目包括：缺失值與空字串、重複資料、`act` 的值、站名前綴、
重複的時間欄位、數量是否為負或超過總車位、座標是否超出臺北市範圍、各站資料延遲程度。

`total_spaces - available_bikes - available_spaces` 的差值意義目前未知，只記錄分布，不自行解釋。

---

## Batch 3：定時擷取與原始資料保存（`src/collect.py`）

### 功能

- `python src/collect.py`：擷取一次，適合交給 cron 等排程器每分鐘呼叫。
- `python src/collect.py --loop`：自己每分鐘擷取一次，用於在部署平台決定前先在本機累積資料。
- 原始回應存成 `data/raw/YYYY/MM/DD/<batch_id>.json.gz`（日期為 UTC）。
- 每批的結果寫入 `data/fetch_batches.jsonl`，一行一批。

### 批次紀錄欄位

| 欄位 | 說明 |
|---|---|
| batch_id | `20261027T081500Z-3f9a1c`，UTC 擷取時間＋隨機字串，避免同一秒撞號 |
| fetched_at | 實際擷取時間（UTC） |
| source_updated_at | 各站 `srcUpdateTime` 最大值，轉為 UTC；無法解析時為 null |
| status | `success` / `failed` |
| station_count | 站點數，失敗時為 null |
| raw_path | 原始檔相對路徑，下載失敗時為 null |
| error | 失敗原因 |

欄位與設計文件的 `fetch_batches` 資料表相同。

### 設計決策

- **先用 JSONL，之後再匯入資料庫**：讓排程在 PostgreSQL 建好之前就能開始累積資料。
  這是暫時的保存方式，不是架構變更。
- **`success` 的語意**：只代表下載成功並通過基本結構驗證，
  **不代表** Pandas 清洗成功，也不代表已寫入資料庫。那些步驟屬於後續批次，會有自己的狀態。
- **內容壞掉也保存原始檔**：下載成功但無法解析時，仍保存原始檔並標記 `failed`，方便追查上游改了什麼。
- **原始檔是事實來源，JSONL 是索引**：檔名含擷取時間，其餘欄位都能從原始檔重新算出，
  所以 JSONL 寫入失敗時，只要原始檔在就能重建該批次。
- **來源時間異常不影響保存**：`source_updated_at()` 永不拋出例外；
  空資料、缺欄位、型別錯誤的站點會被略過，全部無效時回傳 null。

### 可靠性處理

- **原子寫入**：先寫 `.tmp` 再以 `os.replace` 改名，中斷時不會留下寫到一半的 `.json.gz`；
  寫入或改名失敗時會清除 `.tmp`（包含 Ctrl+C 中斷）。
  清除 `.tmp` 本身若也失敗，不會蓋掉原本的錯誤；殘留的 `.tmp` 不會被當成原始檔。
- **JSONL 寫入**：
  - 每行以單次 write 寫入並 fsync。
  - 若上一行因先前失敗沒有換行結尾，先補換行，讓殘行與新紀錄分開。
  - 寫入失敗時拋出 `BatchLogError`，訊息中帶有完整紀錄，至少會留在 stderr／排程日誌。

### 排程行為（`--loop`）

- 只在整分鐘啟動，同一時間只有一次擷取在執行。
- 執行期間跨越的整分鐘直接跳過、不補抓，並在 stderr 記錄跳過次數。
- 跳過次數以「實際跨越的整分鐘邊界」計算，不看執行時間長度：
  晚 0.5 秒啟動、執行 59.7 秒，雖然不到一分鐘，仍跨過下一個整分鐘，算跳過 1 次。
- 單次執行的任何例外都只記錄 traceback，下一分鐘照常擷取；Ctrl+C 會正常結束。

### 執行規定：單一寫入者

同一個資料目錄，**同時只能有一個 `collect.py` 行程在寫入**。

原因：`append_batch()` 檢查上一行結尾（seek／read）與寫入新紀錄（write）是兩個步驟，
不是原子操作。單一行程時沒有問題，多個行程同時寫入同一個 JSONL 可能互相干擾。

- 本機或常駐執行：使用 `--loop`，本身保證不重疊。
- 使用 cron：必須以 `flock -n` 包住，前一次還沒結束時直接略過這一分鐘：

  ```
  * * * * * cd /path/to/youbike-data-mvp && flock -n /tmp/youbike-collect.lock python src/collect.py >> collect.log 2>&1
  ```

- `--loop` 與 cron 不可同時對同一個資料目錄執行。

不在程式中加檔案鎖的理由：`fcntl.flock` 只能在 Linux／macOS 使用，
而單一寫入者的規定已能涵蓋目前的使用情境，不需為此增加程式複雜度。

### 已知限制

1. **cron 未加 flock 時可能重疊**：違反上述規定時，JSONL 可能出現多餘空行或錯置的換行；
   被 flock 略過的分鐘也不會寫入紀錄，只能從 `fetched_at` 的間隔看出。
2. **單次擷取時間沒有上限**：讀取逾時是針對每次讀取，不是整個請求，上游很慢時單次執行可能超過一分鐘。
3. **下載失敗的紀錄可能只剩日誌**：這類批次沒有原始檔，若 JSONL 也寫入失敗，紀錄只存在 stderr。
4. **JSONL 殘行**：中斷的殘行目前只是被隔開成獨立一行，由 Batch 4 匯入時略過（見下方規格）。
5. ~~尚未以真實資料長時間驗證~~：D0 已在 VM 上連續擷取 24 小時，1,432 批全部成功（見下方 D0）。

### Batch 4 匯入規格（尚未實作）

> 4C-3a 讀取 JSONL 挑選批次時已實作第 1、2 點的「讀取」部分（壞行略過、同 `batch_id` 保留第一筆並計數），
> 見下方 4C-3a。把整個 JSONL 匯入資料表（4B）仍未實作。

將 `fetch_batches.jsonl` 匯入 PostgreSQL `fetch_batches` 時必須遵守：

1. **逐行讀取，損壞的行跳過，不中止整批匯入**：
   空行、無法解析為 JSON、不是物件、缺少 `batch_id` 的行一律略過，並記錄行號與原因。
2. **依 `batch_id` 去重**：
   - `batch_id` 設為資料表的唯一鍵。
   - 以 `INSERT ... ON CONFLICT (batch_id) DO NOTHING` 寫入，重複匯入同一份檔案不會產生重複資料（冪等）。
   - 同一個 `batch_id` 在檔案中出現多次且內容不同時，保留第一筆並記錄警告。
3. **匯入結束時輸出統計**：成功筆數、跳過的損壞行數、重複筆數。
4. 有原始檔但 JSONL 中沒有紀錄的批次，可由原始檔重建（檔名即 `batch_id`，含擷取時間）；
   是否在 Batch 4 實作，開工時再決定。

---

## Batch 4A：Schema 規格與 migration（`docs/schema.md`、`migrations/001_init.sql`）

### 4A-1：Schema 規格

四張表 `fetch_batches`、`stations`、`station_snapshots`、`station_hourly_stats` 的欄位、約束與
4C 寫入流程，都記錄在 [schema.md](schema.md)。

### 4A-2：migration 與約束測試

- **工具選擇**：純 SQL migration ＋ psycopg 3，不使用 Alembic 或 SQLAlchemy。
- **依賴位置**：4A-2 時只有測試會連資料庫，`psycopg[binary]>=3.2,<4` 放在 `requirements-dev.txt`。
  4C-1 已移到 `requirements.txt`（見下方 Batch 4C）。
- **重複執行策略**：
  - 整個檔案包在單一 transaction，任何一步失敗都全部回滾。
  - 刻意不用 `IF NOT EXISTS`，避免舊定義被靜默沿用，讓資料庫和規格悄悄不一致。
  - 只對全新 schema 執行一次，重複執行會失敗。後續變更開新檔 `002_*.sql`，不修改已套用的檔案。
- **測試隔離**：
  - 以環境變數 `YOUBIKE_TEST_DATABASE_URL` 指定測試資料庫，未設定時全部 skip。
  - 已設定時，無法連線、未安裝 psycopg、或資料庫名稱不含 `test`，一律報錯而非 skip，
    避免「以為測過，其實全部略過」，也避免誤用正式資料庫。
  - 每次執行建立隨機 schema，結束時只刪除該 schema；每個測試包在 transaction 中並回滾。
- **驗證**：本機（Windows，PostgreSQL 16.15）128 項全部通過。將約束退回修正前版本時，恰好 5 項 NULL 測試失敗，
  確認測試確實抓得到 CHECK 遇到 NULL 視為通過的漏洞。

---

## Batch 4C：最新快照寫入（完成，2026-11-22）

### 4C 準備：實測（2026-11-07，repo 未修改）

本機 `collect.py --loop` 週六清晨 30 分鐘、30 批，每批 1,824 站：

- 營運中站點 `info_time` 落後 P99＝最大＝2.0 分；超過 5 分鐘的觀測為 0。
- 各站 `info_time` 高度同步，適合偵測來源更新停滯，無法判斷單站設備離線。
- gzip 每批約 104 KB，每月約 4.3 GB。
- 限制：只有離峰樣本，且未保存 `fetch_batches.jsonl`，無法確認期間是否有失敗批次。

### 4C-1：寫入規則與依賴

- 寫入規則依設計定版 v1.2 4.4 寫入 [schema.md](schema.md) 第三、四、六節，4C 相關【待定】全部改為【4C 確認】。
  重點：新鮮度 `fetched_at − info_time > 10 分鐘`（暫定）、已有快照的槽補跑沿用原批次、
  整批 `clean()` 快速路徑＋逐站備援、無效原因判定順序、`result` 四種分類。
- `psycopg[binary]>=3.2,<4` 從 `requirements-dev.txt` 移到 `requirements.txt`（dev 透過 `-r requirements.txt` 繼承）。
- 本次只改文件與依賴，程式與測試未變。

### 4C-2：逐站驗證層（`src/snapshot.py`，`8c70a5a`）

依 [schema.md](schema.md) 第四、六節。不接觸資料庫，`tests/test_snapshot.py` 100 項。
同一個 commit 在 `pyproject.toml` 固定 ruff `target-version = "py310"`（本機為 Python 3.10）。

規格沒寫明、實作時做的判斷：

1. 結構無效（`missing_field`、`invalid_type`）的站不進入 `clean()`，和衝突站一樣排除；
   所以會觸發逐站備援的只剩可選欄位錯誤。
2. 備援重試只把轉換失敗的可選欄位清成 NULL，其餘欄位保留。
3. 原始值判定比 `clean()` 嚴格：`act` 只接受文字 `"1"`／`"0"`；數量接受整數、整數字串、整數值浮點數；
   布林值、`28.5`、`"1e3"` 判 `invalid_type`。
4. `sno` 接受文字與整數；布林、浮點數、list 等無法當識別碼，計為跳過。
5. 整批過期告警只看「營運中且有 `info_time`」的站，以落後時間判斷，不看 `invalid_reason`。
6. `path` 除了 `fast`、`fallback` 外多一個 `none`：沒有任何站需要 `clean()` 時使用。

### 4C-3a：時間槽、批次挑選、原始檔讀取、結果分類（`src/snapshot_job.py`，`a067b78`）

純函式部分，不接觸資料庫，`tests/test_snapshot_job.py`。

7. JSONL 讀取時就套用 `fetch_batches` 的 CHECK 約束，違反者當壞行略過，確保選中的批次寫入時不會被拒絕。
8. JSONL 檔案不存在 → 拋出例外，不回報 `no_batch`（避免資料目錄設錯被掩蓋）。
9. 有 error 時，寫入、已存在、失敗計數歸零；跳過數照實回報（來自寫入前的驗證）。
10. 處理結果 JSON 另含 `source`（`jsonl`／`existing`）與 `warnings`（整批過期、負落後、JSONL 壞行數、重複 ID 數）。
11. 原始檔解壓上限 20 MB（實測每批解壓後約 0.93 MB，保留約 20 倍餘裕）；
    路徑必須在資料目錄內（絕對路徑、`..`、指向外部的符號連結都拒絕）。

### Code Review 修正（`d653018`）

- `select_batch` 只接受去重後的 `BatchLog`，避免呼叫端傳入未去重的紀錄而挑錯批次。
- `RunCounts.validate()`：每個計數必須是非負整數（不接受 bool），無效原因必須是已知代碼；
  建立時檢查一次，分類與輸出報告前再檢查一次。
- 新增「整批 `clean()`」與「逐站備援」兩條路徑的結果一致性測試。
- 檢查後替換（TOCTOU）記為已知限制（見下方）。

### 4C-3b：資料庫寫入與 CLI（`src/snapshot_job.py`，`7c96560`）

`run_slot()` 與 CLI，`tests/test_snapshot_job_db.py` 26 項整合測試（需要測試資料庫）。

12. 整個流程在**單一 transaction** 內：先 `pg_advisory_xact_lock(4031, slot_epoch // 300)`，再查既有快照。
    鍵 `4031` 在整個資料庫內有效，日後其他用途不可重用（[schema.md](schema.md) 第六節）。
13. 先以一次查詢取出該槽已有快照的站，計為已存在、不碰 `stations`；其餘每站一個 savepoint：
    先 upsert `stations`（外鍵需要），再寫快照。快照衝突時回滾 savepoint，`stations` 不留下更新。
14. 「不早於最近快照槽才覆寫」由單一 `INSERT … ON CONFLICT DO UPDATE` 保證，不採先 SELECT 再 UPDATE；
    跨槽並行已用兩條連線測過兩種順序。
15. 單站出錯時，若 transaction 已失效（例如連線中斷）就中止整筆，不把後續每站都記成失敗。
16. `run_slot` 只接受 autocommit 連線；同槽衝突、原始檔錯誤、資料庫錯誤 → 回滾並回報 `failed`；
    其他例外（程式錯誤）回滾後往外拋，由 CLI 輸出 `failed` 結果與 traceback。
17. CLI：不指定 `--slot` 處理最近已結束的槽；`--slot` 須已結束，且槽起點不早於「目前時間 − 7 天」（剛好 7 天仍可）。
    只有 `main()` 讀取目前時間（以語法樹測試把關）。

CLI 介面（使用者 11/22 確認）：

- 資料庫連線字串讀環境變數 `YOUBIKE_DATABASE_URL`，資料目錄讀 `YOUBIKE_DATA_DIR`。
- 結束碼：`success`、`partial`、`no_batch` 為 0；`failed` 為 1；參數錯誤為 2。
- 每次執行輸出一行 JSON 到 stdout；單站寫入失敗的訊息寫到 stderr，由 cron 一起導向日誌。

### 4C 已知限制（接受）

- **檢查後替換（TOCTOU）**：檢查路徑與開檔之間若被換成指向外部的符號連結，仍可能讀到外部檔案。
  前提是已能寫入資料目錄（VM 權限 700、只有 `youbike` 可寫），且內容仍須通過結構驗證與解壓上限，
  因此不引入 `O_NOFOLLOW`。
- 同槽鎖在讀 gzip 與驗證期間持續持有：正常約 0.1 秒，逐站備援最長約 7 秒。
- 每次執行讀完整個 JSONL：到 12/11 約 7 MB，可接受。

### 4C-3 真實資料驗收（2026-11-22）

- 資料：VM 上 UTC 11/22 01:00～02:00 的 60 個原始檔＋JSONL；程式：`7c96560`；
  環境：PostgreSQL 16.15（新建資料庫並套用 migration）。
- 12 個槽全部 `success`；每槽有效 1,805、`inactive` 21（合計 1,826），跳過、失敗、負落後、JSONL 壞行皆 0；
  每槽都挑到槽內最晚的批次。
- 同槽重跑：`success`、`source = existing`、`existing = 1826`、寫入 0、結束碼 0。
- 資料庫：`fetch_batches` 12、`stations` 1,826（名稱、座標全有）、快照 21,912（有效 21,660）、每槽來源批次最多 1 個。
- 營運中站點落後時間：中位數 1.98 分、最大 2.00 分（門檻 10 分）。

### 4C 效能紀錄（不代表 e2-micro，D1 再量）

| 環境 | 1,826 站第一次寫入 | 同槽重跑 | 只做 1,826 次 SAVEPOINT／RELEASE |
|---|---|---|---|
| 雲端容器（PostgreSQL 同機） | 0.86 秒 | 0.07 秒 | 0.24 秒 |
| 本機 Windows | 1.05 秒 | 0.11 秒 | 0.23 秒 |
| CLI 真實資料（含啟動 Python、載入 pandas） | 每槽約 1.2 秒 | 0.45 秒 | — |

每站 4 次資料庫往返（SAVEPOINT、upsert、insert、RELEASE），第一次寫入共約 7,310 次。

---

## D0：最小擷取部署（`deploy/`，`43140f8`、`90efb40`）

部署方式、安裝步驟與驗收紀錄見 [deploy/README.md](../deploy/README.md)，這裡只記重點。

- **環境**：GCP e2-micro（1 GB RAM、2 GB swap）、標準永久磁碟 30 GB、Ubuntu 24.04 LTS Minimal、Python 3.12.3。
  VM 上沒有任何金鑰。D0 時記為「防火牆只開 SSH」有誤：建立 VM 時已勾選允許 HTTP／HTTPS，
  且預設網路開放 RDP；當時 80、443、3389 都沒有程式在聽。11/22 D1-c 已收斂（見下方 D1）。
- **執行方式**：專用使用者 `youbike`；cron（UTC）每分鐘以 `flock -n` 執行 `collect.py`（單一寫入者），
  每 5 分鐘執行 `deploy/check_health.py`（最近成功擷取超過 10 分鐘、磁碟使用率超過門檻時輸出 `WARN`）。
- **日誌**：logrotate 每日、保留 14 天、單檔 20 MB；journald 上限 200 MB、14 天。原始 gzip 與 JSONL 12/11 前不刪。
- **驗收（定版 v1.3 11.2）**：
  - B（兩項警告各觸發一次）、C（資源基準）：2026-11-21 通過。
  - **A（連續 24 小時）：2026-11-22 通過。** UTC 11/21 06:16 至 11/22 06:20 共 1,432 批，success 1,432、failed 0；
    與「每分鐘一批、扣除刻意暫停的 14 分鐘、加上手動執行 1 筆」的推算相符。`WARN` 只有 B 驗收留下的一筆。
- **資料量**：每批原始檔約 105 KB，每天約 150 MB，到 12/11 約 3 GB（磁碟約 10%）。
  11/22 實測 4 小時增加 24 MB，與此一致。
- **資源（11/22 UTC 06:20）**：available 629 MB、swap 已用 22 MB、磁碟 17%、`data/` 148 MB。
- **已知缺口**：UTC 11/21 06:23～06:36 為驗收刻意暫停，約 14 分鐘無資料，不補抓。

---

## D1：完整部署（2026-11-22 完成）

部署步驟、設計與完整驗收紀錄見 [deploy/README.md](../deploy/README.md) 的 D1-a、D1-b、D1-c 各節。

- **D1-a：PostgreSQL 與 4C 排程**（`80d209c`）
  - PostgreSQL 16.15，`listen_addresses = ''`（只用 Unix socket、不開 TCP），peer 驗證，VM 上沒有資料庫密碼。
  - cron 每 5 分鐘的第 1 分鐘執行 4C（`flock -n -E 75`，被擋下時寫一行 `skipped`）。
  - 驗收：連續 12 槽 `success`；每槽快照數等於來源批次 `station_count`（1,826）；4C 單次最大記憶體約 96.6 MB、
    e2-micro 耗時約 5.8 秒；OOM 0。版本：Python 3.12.3、pandas 3.1.1、psycopg 3.3.9。
- **D1-b：固定 IP、網域、Caddy HTTPS**（`8ccd404`）
  - 固定 IP 35.230.112.185、`youbike-data-mvp.duckdns.org`（DuckDNS 手動設定 IP，VM 上沒有 Token）。
  - Caddy 2.11.9：只有 `/healthz` 回 200，其他路徑 404、內容為空、無 `Server` 標頭；Let's Encrypt 憑證自動續期。
  - Ubuntu 與 Caddy 皆納入 `unattended-upgrades`；Caddy 日誌只寫 journald。
  - 部署後 4C 連續 30 槽正常；available 636 MB、Caddy 約 40 MB、OOM 0。swap 2.5 小時增加 14 MB，持續觀察。
- **D1-c：SSH 只經 IAP**
  - 新增 `allow-ssh-from-iap`（35.235.240.0/20 → 22），停用 `default-allow-ssh`、`default-allow-rdp`。
  - 不經 IAP 直接連 22、3389 皆被擋下；瀏覽器 SSH 自動走 IAP，可正常登入。

**已知事項**：VM 的 pandas 為 3.1.1，本機 Python 3.10 無法安裝 pandas 3；依賴版本的可重現性在 12/6 封板前處理。

---

## API：站點查詢（`src/repository.py`、`src/api.py`、`src/app_main.py`）

### API-1：Repository（`5fe3fa8`、`4683101`）

- `StationRepository`（`typing.Protocol`）：`get_station`、`search_by_name`、`find_nearby`；API 與日後的 LLM 工具共用。
- `StationStatus`（frozen dataclass）：欄位照設計定版 8.4，另加 `distance_m`（只有附近查詢會填）。
- **「最新」**：每站以主鍵 `(station_id, slot_time)` 倒序取一筆，再以該批次 `fetched_at` 判斷
  `now − fetched_at ≤ 30 分鐘`；不在視窗內不回傳，**不以舊快照補位**；最新一筆無效時照樣回傳並附 `invalid_reason`。
- 站名搜尋 `ILIKE`（`\`、`%`、`_` 跳脫）；附近查詢以方框預篩（處理跨 ±180°、極點）再以 haversine 精算。
- 參數錯誤在查詢前丟 `InvalidQueryError`，不截斷；查無資料時單站 `None`、列表 `[]`。使用者輸入一律參數綁定。
- **時區修正**（`4683101`）：psycopg 依連線的 `TimeZone` 回傳 `timestamptz`，本機（Asia/Taipei）與雲端（UTC）不同；
  DTO 時間一律轉 UTC，測試涵蓋 `SET TIME ZONE 'Asia/Taipei'`。
- 效能（雲端，7 天份假資料 368 萬列）：單站 3 ms、全站名符合的搜尋 34 ms、3 公里附近 13 ms；
  查詢計畫為 `Index Scan Backward using station_snapshots_pkey`，不需新增索引。VM 實測留到 API-3。

### API-2a：FastAPI 端點與 Mock（`458070e`）

- `GET /stations/nearby`、`GET /stations?q=`、`GET /stations/{station_id}`；列表回 `{"count", "items"}`，單站查無 404。
- 參數錯誤 422：型別錯誤由 FastAPI 檢查（`detail` 為陣列），範圍與長度為 `InvalidQueryError`（`detail` 為一句中文）。
  兩種格式刻意維持。
- `create_app(repository)`：正式環境傳 PostgreSQL 實作，測試傳 `InMemoryStationRepository`（Mock），不需資料庫。
- 端點為同步函式（psycopg 同步連線），由 FastAPI 放到執行緒池執行。

### Code Review 修正（`bb46363`）

- 站名排序改為 `COLLATE "C"`（Unicode 碼位），與 Python、Mock 一致，不受資料庫定序影響；
  修正前在 ICU zh-TW 資料庫上排序不同。Mock 的站名比對註明為近似實作（`casefold` vs `ILIKE`）。
- 不採納：排除未來時間的 `fetched_at`（寫入與讀取在同一台 VM、同一時鐘；時鐘往回調時加上限會讓全部站消失）。

### API-2b：連線池、`/health`、`/ready`

- **連線池**（`psycopg_pool`）：`min_size=1`、`max_size=4`、借不到連線 5 秒逾時；借出前檢查連線（`check_connection`）。
  - 理由：VM `max_connections = 20`，扣除保留連線、4C 與手動 psql 後約剩 15；FastAPI 執行緒池預設 40，
    若每個請求開新連線，尖峰時可能耗盡連線並擋住 4C。連線池讓一個 app instance 最多 4 條，其餘請求排隊。
- `PooledStationRepository`：每次查詢以 `pool.connection()` 借還（含例外路徑），查詢內容沿用 `PostgresStationRepository`。
  參數先驗證，不合法時不借連線（資料庫離線時參數錯誤仍是 422）。
- **錯誤分類**：只有「連不到資料庫」轉為 `RepositoryUnavailableError` → HTTP 503：借不到連線、連線池已關閉、
  查詢途中連線中斷（`conn.broken`）。SQL 錯誤、連線仍正常的 `OperationalError`（例如查詢逾時）、程式錯誤照原樣丟出（500）。
  503 回應只有固定訊息，不含連線字串或錯誤細節；細節只寫伺服器端日誌。
- `/health`：不碰資料庫，固定 200。`/ready`：用同一個連線池執行 `SELECT 1`，失敗 503 `{"status": "unavailable"}`。
- `src/app_main.py`：`create_production_app()` 讀 `YOUBIKE_DATABASE_URL`（未設定或空白時直接失敗），
  在 FastAPI lifespan 以 `open(wait=False)` 開啟連線池、結束時關閉。資料庫離線時 app 照樣啟動，
  `/health` 200、`/ready` 503；資料庫恢復後連線池在背景重連，`/ready` 轉回 200。
  `api.py` 不匯入 psycopg，仍可只用 Mock 測試。
- 啟動方式（API-3 才加入 uvicorn）：`uvicorn app_main:create_production_app --factory`。
- 測試：單元 30 項（假連線池：錯誤分類、借還、open/close 呼叫）；整合 10 項（真 PostgreSQL，連線時區 Asia/Taipei）：
  - 連線數不超過 4（佔滿 4 條時第 5 個請求 503，歸還後 200）、併發請求後全部 `idle`；
  - 例外路徑（程式錯誤、SQL 錯誤、查詢逾時）後沒有 idle in transaction，且錯誤類型不變；
  - 連線被中斷（`pg_terminate_backend`）→ 503 類錯誤，之後自動換新連線；
  - lifespan 結束後連線池關閉、`pg_stat_activity` 中該 app 的連線歸零；
  - 以 TCP 轉送器模擬資料庫斷線：離線啟動 503 → 恢復 200 → 執行中斷線 503 → 再恢復 200。
- **已知限制**：連線池關閉後不能重新開啟，一個 app 物件只能經歷一次 lifespan（uvicorn 正常使用不受影響）。
  資料過期提示不在 API-2b 範圍（LINE Bot 顯示時再決定）。

### API-3a：部署檔（2026-11-23，只改 repo，VM 未變更）

- **`deploy/youbike-api.service`**：uvicorn 只綁 `127.0.0.1:8000`、單一 worker、`--no-access-log`（查詢字串含使用者座標）；
  以系統使用者 `youbike_api` 執行；程式與虛擬環境放 `/opt/youbike-api`（root 擁有、服務唯讀），不使用 `/home/youbike`；
  `MemoryHigh=200M`、`MemoryMax=300M`（暫定，API-3b 依記憶體、swap、OOM 實測調整）；`ProtectSystem=strict` 等權限收斂；
  LINE 金鑰以 `EnvironmentFile=-/etc/youbike/api.env` 預留（檔案不存在時照常啟動，webhook fail closed）。
- **`deploy/api-db-role.sql`**：唯讀角色 `youbike_api`。peer 驗證要求系統使用者名稱＝角色名稱，兩者都用底線命名，
  不依賴 `pg_ident.conf`。只有三張表的 SELECT；預設唯讀交易、查詢逾時 5 秒、閒置交易 30 秒、連線上限 6。可重複執行。
- **`deploy/Caddyfile`**：白名單、精確比對、預設 404。只轉送 `GET /health`、`GET /stations`、`GET /stations/nearby`、
  `GET /stations/{station_id}`（`^/stations/[A-Za-z0-9_-]{1,32}$`）、`POST /line/webhook`（body ≤ 1 MB）；
  `/ready`、`/docs`、`/openapi.json` 等不對外。`/healthz` 保留。
- **`deploy/README.md`〈API-3〉**：設計、安裝步驟（API-3b）、驗收、更新程式、回滾、已知限制。
- **測試**（`tests/test_deploy_api.py`，33 項，靜態檢查）：unit 檔身分、綁定、worker、access log、記憶體、權限收斂；
  Caddyfile 無萬用字元、白名單、站號正規式邊界、預設 404、只轉送本機；SQL 只有 SELECT、唯讀與逾時設定。
  突變測試：改 worker 數、綁 0.0.0.0、使用者改連字號、拿掉 `--no-access-log`、放寬記憶體與 `ProtectSystem`、
  加萬用字元或 `/ready`、放寬站號正規式、預設改 200、轉送到非本機、加 INSERT、關閉唯讀、多授權一張表，各至少 1 項失敗。
- **雲端預演**（Ubuntu 24.04＋PostgreSQL 16，與 VM 相同；未使用 systemd）：建立 `youbike` 資料庫與 migration、
  執行角色 SQL（兩次）、以 `youbike_api` 身分透過 peer 驗證連線；寫入被拒（唯讀交易、無表權限、無 `station_hourly_stats` 權限）；
  以 unit 檔的參數啟動 uvicorn，`/health`、`/ready`、三個查詢 200、沒有 `server` 標頭、webhook 503、連線 `application_name=youbike-api`、
  常駐記憶體約 113 MB（Python 3.13）；回滾 SQL（`DROP OWNED BY`＋`DROP ROLE`）後可重建。`systemd-analyze verify` 只回報
  `/opt/youbike-api/.venv/bin/uvicorn` 不存在（預期）。Caddyfile 未在雲端驗證，API-3b 以 `caddy validate` 檢查。

### API-3b：VM 部署（2026-11-28，部署 `3e69f84`）

依 `deploy/README.md`〈API-3〉A-1～A-7 完成，外部驗收第 1～6、8 項通過；**公開 API（HTTPS）上線**：
`https://youbike-data-mvp.duckdns.org`。Python 3.12.3、38 個套件（`pip freeze` 見 README〈API-3b 部署紀錄〉）。
VM 實測：API `MemoryCurrent` 約 108.6 MiB（含檔案快取）；整機 available 449 MB、swap 110 MB。
`--limit-concurrency 32` 維持、不設 Caddy `keepalive_idle_conns_per_host`（40 個並行請求沒有誤回 503）。

發現：
- 回應有 `Via: 1.1 Caddy`（reverse_proxy 加的）→ API-3 收尾刪除。
- venv 內附 Ubuntu 的 pip 24.0，有 6 個已知漏洞 → 當場升級為 26.3；README 補上升級步驟。
- 站名用「臺」，`q=台大` 0 筆、`q=臺大` 3 筆 → LINE-1 審閱時決定是否正規化。

### API-3 收尾（2026-11-28）

- **Caddyfile**：站台層加 `header -Via`。Caddy 以 `-` 刪除標頭時會延後到回應送出時才處理，所以刪得到 reverse_proxy 加上的標頭。
- **`read_body_limited()`**：改成先檢查「已讀＋這一塊」再併入 body，超過上限的那一塊不會被複製進記憶體
  （原本是先併入再檢查，單一 chunk 最大約 256 KiB，影響很小）。
- **`deploy/api-db-role-check.sql`**：任一項為 `f`（或查詢失敗）時 psql 以結束代碼 3 結束，最後一行印出
  `result | t/f | …`。檢查內容不變：每項查詢只加欄位別名，改以 `\gset` 存成 psql 變數再 `\echo` 印出；
  `ON_ERROR_STOP` 寫在檔案內。以 PostgreSQL 16 實測：正常 0；授予 INSERT 時 `table_privileges | f` 且結束代碼 3；
  角色不存在時結束代碼 3。
- **README**：A-4、D0 安裝、兩處〈更新程式〉補上 `pip install --upgrade pip`；A-5 補上結束代碼與新的預期輸出；
  A-7 改成先 validate repo 內的檔案，再覆蓋、validate、reload；填入〈API-3b 部署紀錄〉；驗收第 1、3 項加上「沒有 `Via`」。
- **測試**（+4）：line_webhook 52 → 54（單一超大 chunk 不會被複製進 body、剛好等於上限可接受）；
  deploy_api 37 → 39（站台層刪除 `Via`、權限檢查不通過時非零結束）；權限檢查 SQL 的「只含查詢」測試改為允許唯一一個只有
  `RAISE EXCEPTION` 的 DO 區塊。突變測試：改回先併入再檢查、拿掉 `header -Via`、拿掉 `ON_ERROR_STOP`、總結少一項，各至少 1 項失敗。
- **VM 收尾**（`60dcdc2` 部署，2026-11-28～11-29）：Caddyfile 更新後外部確認沒有 `Via`；權限檢查 7 項 `t`、結束代碼 0；
  擷取用 venv 的 pip 24.0 → 26.3；驗收第 7 項通過（available 最低 422 MB、swap 未增加、OOM 0、API 峰值約 104.5 MiB）；
  `EXPLAIN ANALYZE` 0.14～3.5 ms（暖快取），不需新增索引。詳見 `deploy/README.md`〈API-3 收尾〉。

### API-3 收尾：swap 與延遲診斷（2026-11-29）

- **閒置後記憶體換頁延遲**：閒置一晚後 API 約 73 MiB 在 swap，第一個請求 2.2～2.5 秒（之後 2～60 ms）。
  unit 檔加 `MemorySwapMax=0`（只限制 API 服務；不關閉整台 swap、不改全域 swappiness、不改 PostgreSQL）。
- **偶發整批停頓 8～16 秒：根因未確認。** 直接打 API 也發生（排除 DNS、TLS、Caddy）；沒有 503，目前沒有證據顯示連線池耗盡，
  但連線池 `timeout=5s` 只限制取得連線，不能完全排除；另一輪壓測 `maj_flt` 未增加，也不能直接認定是 swap。
- **診斷工具**（臨時、唯讀、無第三方依賴）：`deploy/diag-api-latency.sh`（API 探測＋vmstat、PSI、API cgroup
  `memory.stat`／`memory.events`／`cpu.stat`／`io.stat`、擷取與 4C 實際執行時間）、`deploy/load-test.sh`
  （p50／p95／p99／max，可對齊 4C 執行時間）。
- **結案門檻**（MVP 暫定）：localhost 暖機 p95 ≤ 200 ms、HTTPS p95 ≤ 1.5 s、閒置後第一個請求 ≤ 1 s、全部 200、
  API swap 0、OOM 0、available ≥ 200 MB、4C 無新增失敗；停頓未重現則列為已知待觀察問題。
- **測試**（+5）：deploy_api 39 → 44（`MemorySwapMax=0`、兩個腳本的 bash 語法〈Windows 跳過〉、只查詢固定的唯讀端點且不改系統設定、
  診斷腳本不記錄環境變數）。

---

## LINE Bot（`src/line_webhook.py`、`src/line_commands.py`）

### LINE-0：Webhook 與文字回覆（2026-11-23）

- **分工**：LINE 協定交給官方 SDK `line-bot-sdk` v3（`WebhookParser` 驗證 `X-Line-Signature` 並解析事件、
  `MessagingApi` 呼叫 Reply API）；路由、安全邊界與錯誤處理自己寫。冪等、限流、額度、查詢指令在後續階段。
- **端點**：`POST /line/webhook`（不列入 `/docs`）。文字訊息固定回「收到：<訊息>」，超過 LINE 上限 5,000 字截斷；
  貼圖、加好友、未知類型等事件略過。
- **狀態碼**：
  - 200：簽章正確並處理完畢，包含 LINE 後台 Verify 的空事件、略過的事件，以及回覆失敗（只寫日誌；
    回 500 會讓 LINE 重送，而 reply token 已用過或過期，重送只會再失敗）。
  - 400：缺少或錯誤的簽章、body 不是 UTF-8 或不是合法的 webhook JSON；不處理任何事件。
  - 413：body 超過 1 MiB。
  - 503：**金鑰未設定時 fail closed**。`LINE_CHANNEL_SECRET`、`LINE_CHANNEL_ACCESS_TOKEN` 任一未設定或空白，
    webhook 一律 503，不讀 body、不驗證簽章（不會用空字串當 secret）；查詢 API 照常運作，啟動時寫一筆 WARNING。
- **不卡住事件迴圈**：讀原始 body 需要 async 端點；SDK 的回覆是同步 HTTP 呼叫，以 `run_in_threadpool` 執行。
- **日誌**：不記錄 secret、access token、reply token、簽章值、訊息內容與 **LINE userId**；回覆失敗只記例外類型與 HTTP status。
  每個事件記一行 `type=… user=…`，`user` 為「HMAC-SHA256(由 channel secret 衍生的金鑰, userId)」的十六進位前 8 碼（review-fixes 改為 16 碼）
  （同一使用者代碼固定、無法反推；沒有 userId 時記 `-`）。衍生金鑰加上用途標籤，與簽章驗證分開。
- **SDK 注意事項**：
  - `InvalidSignatureError` 必須從 `linebot.v3.exceptions` 匯入；舊版 `linebot.exceptions` 的同名類別是不同的類別，
    接不到 v3 parser 的例外（簽章錯誤會變成 500）。
  - SDK 對格式不符的事件不丟例外，而是轉成 `UnknownEvent`（例如文字訊息缺少 `quoteToken`）；測試資料使用 LINE 實際格式。
  - 版本下限 3.14.1：3.14.0 在 Python 3.10 匯入時有語法錯誤；更早的 3.x 把 aiohttp 鎖在舊版。
- **依賴**：`line-bot-sdk>=3.14.1,<4`（連帶 aiohttp、pydantic 2 等，記憶體在 API-3 驗收時一起量）、
  `uvicorn>=0.30,<1`（本機以 ngrok 開發時啟動用；systemd 在 API-3）。
- **測試**（39 項，不連網）：簽章由測試以 HMAC-SHA256＋base64 自行計算；正確／錯誤／缺少／竄改 body／別的 secret；
  Verify 空事件；fail closed（含攻擊者以空字串 secret 簽章）；多事件依序回覆；回覆失敗仍 200 且不影響其他事件；
  格式錯誤 400；超過大小 413；日誌不含機密與原始 userId（含群組、回覆失敗、非文字事件路徑）、只出現 HMAC 代碼；回覆進行中 `/health` 仍可回應；以替換 HTTP 層檢查 SDK 送出的
  Reply API 請求（URL、`Authorization`、replyToken、訊息）；`app_main` 依環境變數掛載與 fail closed。
- 突變測試：略過簽章驗證、改用舊版例外類別、回覆不放執行緒、拿掉 fail closed、縮小例外範圍、日誌寫入簽章、日誌寫入原始 userId、userId 未加金鑰雜湊、
  不截斷、拿掉缺少簽章檢查，各至少 1 項測試失敗。

### Code Review 修正：LINE-0 與 API-3a（review-fixes，2026-11-24）

只改 repo，VM 未變更（部署在 API-3b）。不新增框架；擷取、`snapshot_job`、repository 與 migration 不變。

- **body 大小**：`request.body()` 會先把整個 body 讀進記憶體才比對大小；沒有 `Content-Length`（chunked）時第一道檢查無效。
  改用 `read_body_limited()` 以 `request.stream()` 邊讀邊累計，超過 1 MiB 立刻停止並回 413。
  正式環境前面另有 Caddy 的 `max_size 1MB`，但 ngrok 開發時直接連到 uvicorn。簽章仍以原始 bytes 驗證，狀態碼不變。
- **Reply API timeout**：SDK 預設不設 timeout（`rest.py` 沒有 `_request_timeout` 時沿用 socket 預設＝無限等待），
  LINE 沒有回應時會一直佔住執行緒池。改為 `REPLY_TIMEOUT_S = (3.0, 5.0)`（連線、讀取）；
  SDK 3.14.1（requirements 下限）與 3.27.0 都把 tuple 轉成 `urllib3.Timeout(connect=…, read=…)`，以測試確認確實傳到 urllib3。
  urllib3 預設對連線失敗重試 3 次，最壞約 4×3＋5＝17 秒；POST 的讀取逾時不重試。
- **文字長度**：LINE 以 UTF-16 code unit 計算（emoji 等 BMP 以外的字元算 2）。原本以 Python 字元數截斷，
  5,000 個 emoji 的回覆實際是 9,997 個 code unit，LINE 會回 400。新增 `utf16_length()`、`truncate_utf16()`
  （不切開 surrogate pair），回覆一律經過它。
- **日誌使用者代碼**：`USER_LOG_ID_LENGTH` 8 → 16 碼（32 → 64 bit），降低不同使用者代碼相同的機率；
  有 HMAC 金鑰，長度與能否反推無關。定版 v1.4 8.5 第 1 點「前 8 碼」列入 v1.5 待議。
- **uvicorn 並行上限**：`--limit-concurrency 32`（暫定）。uvicorn 的連線數包含 Caddy 的閒置 keep-alive 連線，
  API-3b 驗收第 8 項以 40 個並行請求確認流量過後不會持續誤回 503。
- **Caddy `/healthz`**：改為具名 matcher，只接受 GET；其他方法 404，與白名單說明一致。
- **資料庫有效權限檢查**：`default_transaction_read_only` 可被 `SET`／`BEGIN READ WRITE` 蓋掉，不是安全邊界；
  原本 A-5 的 `DELETE` 檢查是被唯讀交易擋下，沒有驗證到資料表權限。新增 `deploy/api-db-role-check.sql`
  （角色繼承、角色屬性、資料表與序列有效權限、PUBLIC 授權、schema／資料庫 CREATE），並在 A-5 加上
  「蓋掉唯讀預設後寫入 → `permission denied for table stations`」。以 PostgreSQL 16.15 依 VM 步驟建庫實測：
  正常時全部 `t`；故意授予 INSERT、PUBLIC SELECT、角色繼承、schema CREATE、CREATEDB 時對應項目皆為 `f`。
  `TEMP`（PUBLIC 預設可建立暫存資料表）記為已知限制。
- **部署紀錄**：A-4 記錄部署 commit、Python 版本與 `pip freeze`，README 新增〈API-3b 部署紀錄〉；正式 lock file 留到 Demo 封板。
- **測試**（+17）：line_webhook 39 → 52（chunked 超過上限 413、chunked 正常處理、邊讀邊停、端點不呼叫 `request.body()`、timeout 傳入 SDK 與 urllib3、
  UTF-16 長度與截斷邊界、5,000 個 emoji 的回覆不超過上限、代碼 16 碼）；deploy_api 33 → 37（並行上限、`/healthz` 只接受 GET、
  權限檢查 SQL 只含查詢且涵蓋各項）。突變測試：改回 `request.body()`、讀完才檢查、拿掉 timeout、改回字元數截斷、
  emoji 算 1 個 code unit，各至少 1 項失敗。接測試資料庫時 664 passed、1 skipped（PostgreSQL 16.15）。

### LINE-1：固定指令與定位查詢（2026-11-24 初版，2026-11-29 以 `086cd86` 重新套用並補強）

- **不呼叫 LLM**（定版 v1.4 8.4 第 4 點）；查詢一律經 `StationRepository`，與查詢 API 共用同一個 `PooledStationRepository`。
  LINE-0 的「收到：<訊息>」回覆由本節取代。
- **指令**（`src/line_commands.py`）：
  - 「說明」「使用說明」「幫助」「help」「?」或空白訊息 → 使用說明。
  - 純數字 1～32 碼 → 站號查詢；查無時再當站名關鍵字搜尋一次（站名可能含數字，例如「101」）。
  - 其他文字（去除前後空白後 1～50 字）→ 站名搜尋，最多 5 站；剛好 5 站時提示輸入更完整的站名。超過 50 字不查詢。
  - **台／臺互換**（2026-11-29）：站名搜尋查詢成功但 0 筆、且關鍵字含「台」或「臺」時，兩字雙向互換後再查一次（最多多查一次）；
    資料庫無法使用、逾時等例外與不合法的查詢都不會再查。站名照資料原樣顯示，標題保留使用者輸入的關鍵字。
    只在 LINE 這一層處理，查詢 API 與 Repository 不變（`q=台大` 在 API 仍是 0 筆）。
  - 位置訊息 → 附近 500 公尺、最多 5 站，依距離排序並顯示公尺數。
  - 貼圖、圖片、語音、檔案等 → 固定提示「目前只支援文字與位置訊息」，不查詢（v1.4 8.6.1）。
  - 加好友、封鎖等非訊息事件 → 略過（follow 歡迎訊息與隱私說明待 `002` 決定後再做，v1.4 8.5）。
- **回覆格式：純文字**，每站三行：站名（去掉 `YouBike2.0_` 前綴）＋行政區（＋距離）、狀態、資料時間。
  - 有效：可借／可還數量；過期（`stale`）：數量標為「最後已知」並標註「資料可能過時，非即時」，搭配資料時間，
    不當作即時可借／可還資訊；暫停營運：只顯示「暫停營運」；
    其他無效原因：不顯示數量（數值不可信），顯示「資料異常」。
  - 資料時間用 `info_time`（缺少時用 `slot_time`），以臺灣時間顯示；不是今天時加上日期。
    臺灣沒有夏令時間，固定 UTC+8，不依賴 `zoneinfo`（Windows 沒有內建時區資料庫）。
  - 超過 30 分鐘沒有快照的站，Repository 不回傳（不以舊資料補位），使用者看到的是「找不到」。
  - 回覆超過 LINE 上限 5,000 字時截斷；以 UTF-16 code unit 計算（`truncate_utf16`，review-fixes），站名含 emoji 時也不超過上限。
- **以 review-fixes 為基礎**：Reply API 沿用 `REPLY_TIMEOUT_S`、body 以 `read_body_limited()` 讀取；
  LINE-0 的 `build_echo_text` 移除，review-fixes 的 emoji 回覆測試改為「含 emoji 的站名」。
- **錯誤**：資料庫無法使用 → 「查詢服務暫時無法使用」；其他非預期錯誤 → 「查詢時發生錯誤」。只記例外類型，HTTP 仍回 200。
  查詢與回覆在同一個執行緒池工作中完成，不卡住事件迴圈。
- **日誌**：另外不記錄位置座標（與訊息內容同樣視為個資）。
- **重新套用**（2026-11-29）：原 patch 以 `3e69f84` 產生；`60dcdc2` 修改 `read_body_limited` 的位置與本 patch 刪除 `build_echo_text` 相鄰，
  以三方合併套用，程式邏輯沒有衝突，只有本文件「下一步」需手動合併。
- **測試**：`tests/test_line_commands.py` 48 項（說明與輸入限制、站號與退回搜尋、搜尋、台／臺互換、定位、狀態呈現、時間與跨日）；
  `tests/test_line_webhook.py` 改為 58 項（review-fixes 之後；新增貼圖與圖片的固定提示、站名與位置查詢經 webhook、
  資料庫錯誤與非預期錯誤的固定回覆、極長站名與含 emoji 站名的截斷、日誌不含座標）。突變測試：改半徑、拿掉過期標註、無效時仍顯示數量、時區改 UTC、拿掉長度限制、
  不去前綴、站號查無不退回搜尋、資料庫錯誤分類、非文字訊息不回覆、日誌寫例外內容、不截斷，各至少 1 項失敗。
  2026-11-29 補強的突變測試：拿掉互換、有結果也互換、只做單向互換、例外時也重試、標題改用互換後的字、
  拿掉「最後已知」、拿掉「非即時」，各至少 1 項失敗。
- **VM 部署與手機實測**：等 API-3 收尾 D-4 閒置測試完成後再做。LINE 金鑰放 `/etc/youbike/api.env`（root:root、600），
  不進 Git、日誌、shell history 或診斷輸出；Webhook 改為 `https://youbike-data-mvp.duckdns.org/line/webhook`。

### LINE-2a：migration `002`（Webhook 事件與每日額度）與 API 角色權限（2026-11-29，只改 repo，VM 未變更）

- **範圍**：Redis 方案與 PostgreSQL-only 方案共用的資料層（設計文件 `claude/youbike-notes-2026-11-29-line2-design.md` 第二節）。
  不含 webhook 整合、限流、清理排程與 VM 部署（12/1）。規格見 `docs/schema.md` 第八節。
- **`migrations/002_line_events_quota.sql`**：`line_webhook_events`（主鍵 `webhook_event_id`、四種狀態、兩個索引）、
  `line_user_daily_usage`、`line_global_daily_usage`（`llm_calls`、`tokens_used bigint`，皆 NOT NULL、預設 0、`>= 0`）。
  不存原始 userId，`user_hash` 限 64 碼小寫十六進位。整個檔案包在單一 transaction，中途失敗全部回滾；不用 `IF NOT EXISTS`。
- **權限**（`deploy/api-db-role.sql`）：`youbike_api` 對三張新表只有 SELECT、INSERT、UPDATE；沒有 DELETE、TRUNCATE
  （清理由擁有者 `youbike` 執行）。`default_transaction_read_only = on` 保留，寫入時以 `BEGIN READ WRITE` 開啟。
  必須在 `002` 之後執行。`api-db-role-check.sql` 的第 3 項改為含 LINE 三張表的完整清單，另加第 8 項 `no_delete_truncate`，共 8 項。
- **契約 SQL**（LINE-2a 時寫在 `tests/test_schema_002.py`；LINE-2b 已移到 `src/line_store.py`，測試改為匯入）：冪等插入、三種條件式狀態轉移
  （終止狀態不會被覆蓋；`received`／`processing` 超過 5 分鐘改 `failed`）、額度原子扣除（固定先全站、再個人，任一邊已滿整筆回滾）。
- **測試**：`tests/test_schema_002.py` 49 項（需要資料庫）：約束與預設值、`tokens_used` 預設 0／非負／超過 integer 範圍、
  migration 中途失敗不留下部分變更（psycopg 與 `psql -v ON_ERROR_STOP=1 -f` 兩種方式）、重複執行失敗、事件 ID 唯一與 `ON CONFLICT`、
  狀態轉移與 5 分鐘邊界、額度上限與回滾、**併發**。`tests/test_migration_files.py` 8 項（不需要資料庫）：單一 transaction、
  沒有 `IF NOT EXISTS`、002 不含 GRANT／DROP 等、`tokens_used` 欄位與約束。`tests/test_deploy_api.py` 改為 47 項（GRANT 完整清單、
  寫入權限只在 LINE 三張表、檢查 SQL 的完整清單與第 8 項）。
- **併發測試方式**：每個測試用兩條獨立連線（另一條觀察用），設定 `lock_timeout = 10s`、`statement_timeout = 15s`、執行緒最多等 20 秒。
  holder 在交易中扣額度後**不提交**；waiter 在另一個執行緒開始，以 `pg_blocking_pids()` 確認 waiter 正在等 holder 的鎖（證明交易確實重疊），
  holder 才提交。案例：個人額度剩 1、全站額度剩 1（不同使用者，輸的一方不留下個人列）、當天第一次使用（兩邊同時建立全站列）、
  同一個 `webhookEventId` 同時插入（只有一方成功）；另有 6 條連線以 Barrier 同時扣同一位使用者（上限 3，恰好 3 次成功）。
- **實際權限驗證**（本機 PostgreSQL 16.15，暫用資料庫 `youbike`）：套用 001、002、`api-db-role.sql` 後檢查腳本 8 項 `t`、結束代碼 0；
  分別多給 DELETE、TRUNCATE、既有表 INSERT 或收回 UPDATE，結束代碼皆為 3。以 `youbike_api` 登入（peer）：預設交易寫入被拒
  （read-only transaction）；`BEGIN READ WRITE` 可寫 LINE 表；DELETE、TRUNCATE 與既有表 INSERT 皆 `permission denied`。
- **突變測試**：002 拿掉 BEGIN、拿掉 `tokens_used` CHECK、拿掉預設值、改 integer、拿掉 status CHECK、user_hash 允許大寫、改用 IF NOT EXISTS、
  拿掉部分索引；角色多給 DELETE／TRUNCATE、拿掉 LINE GRANT、既有表多給 INSERT；檢查 SQL 少 UPDATE、多 DELETE、第 8 項不查 TRUNCATE、
  總結漏第 8 項；契約 SQL 額度差一、全站不檢查上限、先個人後全站、FINISH 不檢查 processing、逾時也改 done、逾時邊界改 `<=`、
  拿掉 ON CONFLICT；併發測試的 holder 先提交（交易不重疊）。共 24 項，各至少 1 項測試失敗。

### LINE-2b（第一步）：Webhook 事件冪等與狀態接進 webhook（2026-11-29，只改 repo，VM 未變更）

- **範圍**：設計文件第十節第 3 步。不含限流（`RateLimiter`）、額度接進 LLM 路徑、`/ready/line`、歡迎訊息、清理 cron 與 VM 部署。
- **`src/line_store.py`（新）**：契約 SQL 的唯一來源（冪等插入、三種狀態轉移、額度扣除），`tests/test_schema_002.py` 改為匯入。
  - `PooledLineEventStore`：與站點查詢共用連線池；每個動作一個短交易，以 `conn.read_only = False` 送出 `BEGIN READ WRITE`
    （`youbike_api` 預設唯讀交易），交易結束後還原為 `None`，連線歸還後其他查詢仍是唯讀交易。
  - `InMemoryLineEventStore`：webhook 單元測試用，規則與 SQL 相同（另以 `tests/test_line_store.py` 驗證）。
  - 連線池錯誤的轉換抽成 `repository.run_on_pool()`，`PooledStationRepository` 與事件紀錄共用（行為不變）。
- **webhook 流程**（每個事件，在執行緒池執行）：
  1. 沒有可用的 `webhookEventId`（超過 64 字；完全沒有時 SDK 解析就失敗，整個請求 400）→ 略過、寫 WARNING。
  2. `record()`：主鍵已存在 → 重送，直接略過（不查詢、不回覆、只寫 INFO）。
  3. `mark_processing()` → 查詢並回覆 → `finish(done)`。不需回覆、已回覆、**回覆失敗**都算 `done`（reply token 不能重用）；
     只有查詢途中發生非預期例外才是 `failed`。
  4. `record()`／`mark_processing()` 失敗：資料庫無法使用 → 訊息事件回「查詢服務暫時無法使用」；其他錯誤（例如 002 未套用、
     權限不足）→ 回「查詢時發生錯誤」。**都不查詢**，只記例外類型。
  5. `finish()` 失敗或影響 0 列：只寫日誌（`event_state_conflict`），不影響回覆；事件留在 `processing`，之後由清理工作改為 `failed`。
  - follow、未知事件類型也寫入紀錄（直接 `done`），之後加歡迎訊息時同樣受冪等保護。事件類型超過 32 字時截斷後存入。
- **`YOUBIKE_USER_HMAC_KEY`**：資料庫用的 userId HMAC 金鑰（十六進位、至少 32 bytes），`user_hash` 為完整 64 碼。
  未設定、空白、不是十六進位或太短 → webhook 一律 503，啟動時寫 WARNING（不印金鑰）；REST API 不受影響。
  與日誌用的 16 碼（channel secret 衍生）不同金鑰；日誌不記 `user_hash`。範例見 `deploy/env.example`。
- **部署順序（LINE-2 部署時寫進 `deploy/README.md`）**：套用 `002` → 重新執行 `api-db-role.sql` → `api.env` 加金鑰 → 部署程式。
  程式先部署時，事件紀錄寫入失敗（表不存在）→ 回「查詢時發生錯誤」，不會在沒有冪等的情況下照常查詢。
- **測試**：`test_line_webhook.py` 60 → 86 項（重送略過、同一請求內重複 ID、狀態 done／failed、回覆失敗仍為 done 且重送不再回覆、
  寫入失敗不查詢、狀態衝突、結束狀態寫入失敗不影響回覆、事件 ID 長度、金鑰缺少或格式錯誤時 503、`user_hash` 與日誌代碼無關、
  日誌不含 `user_hash`）；`test_line_store.py` 14 項（不需要資料庫）；`test_schema_002.py` 49 → 56 項（以預設唯讀交易的連線池驗證
  `PooledLineEventStore`：沒有 READ WRITE 時寫入被拒、冪等與狀態轉移、歸還後連線仍為唯讀、逾時、連線池關閉 → 無法使用、
  表不存在不算「無法使用」）。
- **突變測試**：拿掉 `read_only = False`、拿掉還原、拿掉 `ON CONFLICT`、FINISH 不檢查 processing、記憶體版不檢查原狀態、
  記憶體版不擋重複、webhook 不檢查重送、預設狀態改 done、回覆失敗改為不是 done、寫入失敗一律回同一則訊息、不檢查 HMAC 金鑰、
  金鑰下限改 16 bytes、`user_hash` 只取 16 碼、事件類型不截斷、不檢查事件 ID 長度、不呼叫 `mark_processing`、不接住 `finish` 的錯誤、
  不讀 `isRedelivery`、app_main 不傳金鑰、`PoolClosed` 不轉換。共 20 項，各至少 1 項測試失敗。

### LINE-2b（第二步）：額度扣除介面與審查修正（2026-11-29，只改 repo，VM 未變更）

外部靜態審查（GPT，對 `e22d8ef`、`4973b91`）7 項經複核全部成立，無 P0；本次處理其中與限流無關的 4 項，其餘排入 12/1 與 LLM 階段。

- **額度介面**（審查第 7 項）：`LineEventStore.consume_quota()`，回傳 `QuotaDecision`（`ok`／`global`／`user`）。
  PostgreSQL 版以 `_write()` 包 `take_quota()`：交易由 store 統一管理，`QuotaExhausted` 讓交易回滾後在交易外轉成結果，
  不在 `conn.transaction()` 內 commit／rollback。原本自行 commit 的 `consume_quota(conn)` 移回 `tests/test_schema_002.py`，
  只供 SQL 層的併發測試使用。記憶體版規則相同。`taipei_date()` 以 Asia/Taipei 計算額度日期（不接受不帶時區的時間）。
  **尚未接進 webhook**：LLM 路徑出現時才呼叫。
- **連線還原測試**（審查第 5 項）：CheckViolation、`statement_timeout` 逾時之後，同一條連線歸還時 `read_only` 為 `None`、
  `transaction_read_only = on`，下一次寫入正常（以 `max_size=1`、預設唯讀交易的連線池驗證）。
- **權限檢查第 9 項 `column_privileges`**（審查第 6 項）：`has_table_privilege()` 查不到欄位層級授權
  （實測 `GRANT UPDATE (station_name) ON stations` 時原本 8 項仍全 `t`、結束代碼 0）。第 9 項以 `has_any_column_privilege()`
  查 SELECT、INSERT、UPDATE、REFERENCES，必須完全等於第 3 項的清單。實測（PostgreSQL 16.15，`youbike_api`）：正常 9 項 `t`、結束代碼 0；
  分別多給 `UPDATE (station_name) ON stations`、`INSERT (fetched_at) ON fetch_batches`、`REFERENCES (station_id) ON stations`、
  `SELECT (station_id) ON station_hourly_stats` 時結束代碼皆為 3。
- **文件**（審查第 1、4 項）：`docs/schema.md` 註明 at-most-once，以及 5 分鐘逾時不會中止仍在執行的工作。
- **測試**：`test_line_store.py` 14 → 26 項；`test_schema_002.py` 56 → 65 項（錯誤後連線還原 2 項、`PooledLineEventStore.consume_quota`
  含 6 執行緒併發與參數檢查 7 項）；`test_deploy_api.py` 47 → 49 項。以真正的 `youbike_api` 角色實測 `consume_quota`：扣除、個人已滿、
  全站已滿皆正確，結束後連線仍為唯讀。
- **突變測試**：額度在交易內 commit、不經 `_write()`（沒有 READ WRITE）、額度不足一律回報 user、記憶體版全站上限差一、
  記憶體版個人已滿仍扣全站、`taipei_date` 不轉時區、接受不帶時區的時間、不檢查 user_hash、不檢查個人上限為負、
  第 9 項漏查 INSERT、總結漏第 9 項、第 9 項改用 `has_table_privilege`。共 12 項，各至少 1 項測試失敗。
- **排入之後的審查項目**：第 2 項（DB 寫入失敗時的固定回覆不受冪等保護：接受，事件紀錄寫入失敗的日誌加節流）、
  第 3 項（每個事件一行 `outcome=`，修正查詢錯誤被記成「回覆失敗」的標籤）→ 12/1 與限流一起；
  第 4 項（OpenAI client 明確設定 `timeout`、`max_retries`，整個事件的處理時間預算遠小於 reply token 的 1 分鐘）→ LLM 開工時定為常數。

### LINE-2c：每位使用者限流（Redis）（2026-11-30，只改 repo，VM 未變更）

- **決定（11/29～11/30）**：限流採 Redis（不再以工時判斷，保留設計 4.5 的資源門檻）；上限每人每 60 秒 10 則（暫定）；
  `YOUBIKE_REDIS_URL` 未設定或格式錯誤時 webhook 回 503、REST API 照常（設計 4.3 原為「啟動直接停止」，列入 v1.5）。
- **`src/rate_limiter.py`（新）**：`RateLimiter` 介面、`RedisRateLimiter`（`MULTI`／`EXEC` 送 `INCR`＋`EXPIRE key 120 NX`，
  key `yb:rl:{user_hash}:{時間窗}`，只接受 64 碼 HMAC）、`InMemoryRateLimiter`（測試用）、`build_redis_client()`。
  - redis-py 預設會自動重試（**11/30 實測 redis 8.2.0 預設 10 次**，不是設計文件記的 3 次），明確設 `Retry(NoBackoff(), 0)`，
    測試確認連線錯誤時只嘗試 1 次；逾時 0.2 秒；啟動時不連線。
  - 任何 Redis 錯誤（含 `noeviction` 的 OOM 回應、逾時、`EXEC` 結果不確定）都不重試，回報無法使用。
- **webhook**：冪等之後、查詢之前限流，只計訊息事件（LINE 重送不計）。允許 → 查詢；剛好超過 → 回「訊息太頻繁了，請稍等一分鐘再試。」、
  done；已超過 → 不回覆、done；沒有 userId 的訊息事件 → 不回覆、done；後端無法使用 → 回「系統暫時無法處理，請稍後再試。」、failed、
  不查詢。後端無法使用的日誌每 60 秒最多一筆，附期間略過的次數（設計第五節）。
- **依賴**：`requirements.txt` 加 `redis>=6,<9`；開發依賴加 `fakeredis>=2.30`（11/30 查證：redis 8.2.0、fakeredis 2.41.0，
  fakeredis 支援 `EXPIRE … NX`）。
- **測試**：`test_rate_limiter.py` 32 項（時間窗邊界、判斷邊界、兩種實作共用規則、`EXPIRE NX` 不重設 TTL、單一交易、
  各種 Redis 錯誤只執行一次、用戶端不重試且只連線一次、URL 格式）；`test_line_webhook.py` 86 → 97 項。
- **突變測試**：拿掉 `NX`、交易改非交易、拿掉 `Retry(NoBackoff(), 0)`、判斷邊界差一（兩處）、時間窗算錯、不接 `RedisError`、
  記憶體版不模擬故障、拿掉逾時、fail-closed 改 fail-open、已超過也回「太頻繁」、非訊息事件也計數、沒有限流器仍允許、
  日誌不節流、沒有 userId 不擋、app_main 不傳限流器、URL 格式錯誤沒接住。共 17 項全部被抓到。
- **尚未做**：VM 安裝 Redis（設計 4.4、資源門檻 4.5）、GitHub Actions 真 Redis 整合測試、`/ready/line`。

### LINE-2c 修正：Redis URL 限制、有界連線池、真實 Redis＋ACL 測試（2026-11-30）

外部審查（GPT，對 `b2943fb`）＋ Claude 以真實 Redis 實測後的修正。

- **實測發現（真實 Redis 7.0.15，與 VM 同版 `5:7.0.15-1ubuntu0.24.04.5`）**：redis-py 的 `incr()` 送出的是
  **`INCRBY key 1`**。設計文件原本的 ACL（`+incr +expire +multi +exec +ping`）會讓限流全部 `NoPermissionError`、
  一律 fail-closed。fakeredis 不檢查 ACL，所以單元測試全過也抓不到。**ACL 改為**
  `-@all +incrby +expire +multi +exec +ping ~yb:rl:* resetchannels`（不需要 `+incr`）。
- **Redis URL 只接受 `unix://`**（審查 P1）：原本 `redis://`、`rediss://` 也能建立用戶端；而且 redis-py 的 URL 參數
  優先於程式設定，實測 `?socket_timeout=5&socket_connect_timeout=9` 會把 0.2 秒蓋成 5／9 秒。現在 query 只允許一個
  `db=<數字>`（拒絕重複、其他參數、主機、`#`、相對路徑），帳號密碼可寫在 URL（ACL 需要）；錯誤訊息與日誌不含 URL。
  建立後再檢查一次實際生效的設定（Unix socket、兩個逾時 0.2 秒、重試 0 次、連線池）。格式錯誤時 webhook 503、REST API 照常。
- **有界連線池**（審查 P2）：`BlockingConnectionPool`，最多 8 條（redis-py 預設 100）；借不到連線最多等 0.2 秒，等不到
  → fail-closed。三個逾時各自獨立（借連線、建立連線、單次讀寫各 0.2 秒），**不保證整次 hit() 在 0.2 秒內完成**。
- **真實 Redis 整合測試 `tests/test_rate_limiter_redis.py`（28 項）**：`YOUBIKE_TEST_REDIS_URL`（API 帳號）與
  `YOUBIKE_TEST_REDIS_ADMIN_URL`（測試管理帳號）都沒設定時 skip；只設定一個、連不上、密碼錯或 ACL 不符時失敗。
  內容：計數與判斷、`EXPIRE NX`、伺服器設定（`port 0`、不持久化、16 MB、noeviction）、ACL 允許 5 個指令、
  拒絕 16 種（含 `INCR`、`GET`、`SET`、`DEL`、`EVAL`、`XGROUP`、`CONFIG`、`FLUSHALL`、`FLUSHDB`、`ACL`、其他前綴的 key）、
  密碼錯誤與未認證 fail-closed、連線池用盡後 fail-closed 並恢復。**不污染正式資料**：每個測試用隨機 64 碼 key、
  靠 120 秒 TTL 消失；不執行 FLUSHDB／FLUSHALL；破壞性指令只用管理帳號的 `ACL DRYRUN` 檢查，不實際執行；不放寬 API 帳號權限。
  反向驗證：ACL 改回 `+incr` → 6 項失敗；API 帳號全開 → 17 項失敗。
- **重啟恢復（手動實測，列入部署驗收）**：Redis 執行中 → 正常；`SHUTDOWN NOSAVE` 後 → 立即 fail-closed（ConnectionError）；
  重新啟動、不重建用戶端 → 恢復正常，計數從 0 開始（沒有持久化，屬預期）。
- **測試**：`test_rate_limiter.py` 32 → 58 項、`test_line_webhook.py` 97 → 99 項、新增 `test_rate_limiter_redis.py` 28 項。
- **突變測試**：URL 允許 TCP、不限制 query、不擋重複 `db`、不檢查 `db` 數字、不擋主機、第二道檢查漏逾時、漏連線類型、
  連線上限改 100、等待改 20 秒、拿掉等待、拿掉上限、拿掉 `Retry(NoBackoff(), 0)`、拿掉 `NX`。13 項全部被抓到（含真實 Redis 測試）；
  LINE-2c 原本的 17 項仍全部被抓到。
- **延後**：審查 P2「Redis 無法使用時回覆失敗的日誌分類」與審查第 3 項（每事件 `outcome=`）、INFO 日誌輸出一起處理。

---

## 下一步

12/11 必要功能：資料擷取、資料庫、API、LINE Bot、LLM Function Calling。

1. **API-3 收尾（VM）**：部署 `MemorySwapMax=0`、15 分鐘診斷＋與 4C 重疊的壓測、閒置測試，依結案門檻結案
   （API-3b 已於 2026-11-28 上線；驗收第 7 項與 `EXPLAIN ANALYZE` 已完成）。
2. **LINE Bot**：額度接進 LLM 路徑（介面已完成）、限流（Redis 優先、PostgreSQL-only 備援，部署前依設計文件第九節決定）、
   清理排程（含逾時事件改 failed）、`/ready/line`、歡迎訊息、VM 部署；資料表與權限在 LINE-2a、`webhookEventId` 冪等與事件狀態在
   LINE-2b 完成（簽章驗證在 LINE-0、固定指令與定位查詢在 LINE-1 完成）。
   個資處理（2026-11-23 決定）：
   - LINE userId 只存 HMAC 64 碼（LINE-2a 已以 CHECK 限制）；保存期限事件 7 天、每日用量 30 天（2026-11-29 決定，清理排程待做）。
     資料表用的 HMAC 金鑰為獨立的 `YOUBIKE_USER_HMAC_KEY`，與日誌用的衍生金鑰分開（2026-11-29 決定）。
   - follow（加好友）事件回覆歡迎訊息時**附隱私說明**：記錄哪些資料、用途、保存多久。
3. **LLM Function Calling**：最小範圍 1～2 個工具。送給 OpenAI 之前先做 **PII 遮罩**（例如電話、email、身分證字號等），
   且不送出 LINE userId。

已決定、不再列為待辦：擷取排程執行環境與原始檔儲存位置（A1、A2：GCP e2-micro、VM 持久磁碟）、
4C-2、4C-3、D1（2026-11-22 完成）、API-1、API-2a、API-2b（2026-11-22 完成）、LINE-0、LINE-1 程式與測試（2026-11-24、2026-11-29；VM 部署與手機實測待 D-4 後）。
