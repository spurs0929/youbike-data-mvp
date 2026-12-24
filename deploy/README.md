# 部署（GCP e2-micro）：D0 最小擷取、D1 完整部署、API-3、LINE Bot

> **D1-a（PostgreSQL 與 4C 排程）、D1-b（固定 IP、網域、Caddy HTTPS）、D1-c（SSH 只經 IAP）、API-3（FastAPI 對外）、LINE Bot（`api.env`、Redis、事件日誌）見文末各節。** 以下到〈更新程式〉為止是 D0 的內容與紀錄。
>
> **防火牆紀錄更正（2026-11-22）**：D0 時記為「防火牆只開 SSH」有誤。建立 VM 時勾選了「允許 HTTP／HTTPS 流量」，
> 加上 GCP 預設網路本來就有的規則，實際對外開放的是 SSH（22）、HTTP（80）、HTTPS（443）、RDP（3389）、ICMP。
> D0 期間 80、443、3389 都沒有程式在聽，沒有資料外露。目前狀態見下方〈防火牆現況〉。

## 防火牆現況（2026-11-22 D1-c 後）

| 規則 | 來源 | 連接埠 | 狀態 |
|---|---|---|---|
| `allow-ssh-from-iap` | 35.235.240.0/20 | tcp:22 | 啟用 |
| `default-allow-http` | 0.0.0.0/0 | tcp:80（標記 `http-server`） | 啟用 |
| `default-allow-https` | 0.0.0.0/0 | tcp:443（標記 `https-server`） | 啟用 |
| `default-allow-icmp` | 0.0.0.0/0 | icmp | 啟用 |
| `default-allow-internal` | 10.128.0.0/9 | 全部 | 啟用 |
| `default-allow-ssh` | 0.0.0.0/0 | tcp:22 | **停用** |
| `default-allow-rdp` | 0.0.0.0/0 | tcp:3389 | **停用** |

- 對外只有 HTTPS（443）與轉址用的 HTTP（80）；SSH 只能經 IAP（詳見文末〈D1-c〉）。
- PostgreSQL 不開 TCP（只用 Unix socket）；Caddy 管理介面只聽 `127.0.0.1:2019`。
- 防火牆有變動時，先更新這張表。

## D0：最小擷取部署

依《YouBike 2.0 專案設計定版 v1.3》11.2。只部署既有的 `collect.py`＋cron＋`flock`，
目的是提早累積平日尖峰、離峰與週末的真實資料。

- 不部署 PostgreSQL、API、Caddy；80、443 沒有程式在聽（防火牆實際開放範圍見文首更正）。
- 不修改 `src/`，不改變資料格式（gzip 檔名與內容、JSONL 欄位）。
- VM 上不放任何密碼、Token 或金鑰。

## 檔案

| 檔案 | 安裝位置 | 用途 |
|---|---|---|
| `crontab.txt` | `youbike` 使用者的 crontab | 每分鐘擷取（`flock -n`）、每 5 分鐘健康檢查；D1-a 起加上每 5 分鐘的 4C 快照；LINE 部署起加上清理排程（見〈LINE 清理排程〉） |
| `check_health.py` | 不安裝，從 repo 執行 | 唯讀檢查：最近成功擷取（> 10 分鐘警告）、磁碟使用率（≥ 80% 警告） |
| `logrotate-youbike` | `/etc/logrotate.d/youbike` | `logs/*.log`（`collect.log`、`health.log`，D1-a 起含 `snapshot.log`，LINE 部署起含 `line-cleanup.log`）每日輪替，保留 14 天，單檔 20 MB 上限 |
| `journald-youbike.conf` | `/etc/systemd/journald.conf.d/youbike.conf` | 系統日誌保留 14 天、最多 200 MB |
| `rsyslog-youbike.conf` | `/etc/rsyslog.d/10-youbike-api.conf` | API 日誌（標籤 `youbike-api`）不寫入 `/var/log/syslog`，只留在 journald（見〈事件日誌〉的〈不寫入 rsyslog〉） |
| `env.example` | 不安裝 | 環境變數說明（`YOUBIKE_DATA_DIR`；D1-a 起加上 `YOUBIKE_DATABASE_URL`） |
| `postgresql-youbike.conf` | `/etc/postgresql/16/main/conf.d/youbike.conf` | D1-a：只用 Unix socket、`max_connections`、`shared_buffers` |
| `Caddyfile` | `/etc/caddy/Caddyfile` | D1-b：HTTPS 入口；API-3 起以白名單精確比對轉送 API 與 LINE webhook，其他一律 404 |
| `youbike-api.service` | `/etc/systemd/system/youbike-api.service` | API-3：uvicorn（只綁 127.0.0.1:8000、單一 worker、`youbike_api` 身分、記憶體限制） |
| `api-db-role.sql` | 不安裝，以 `postgres` 執行一次 | API-3：唯讀資料庫角色 `youbike_api`（三張表 SELECT、預設唯讀交易、查詢逾時、連線上限） |
| `api-db-role-check.sql` | 不安裝，以 `postgres` 執行 | API-3：`youbike_api` 的有效權限檢查（唯讀；角色繼承、資料表與序列權限、PUBLIC 授權、建立權限） |
| `diag-api-latency.sh` | 不安裝，以 root 執行（臨時） | API-3 收尾：唯讀的延遲診斷（API 探測＋vmstat、PSI、API cgroup 指標、擷取與 4C 執行時間） |
| `load-test.sh` | 不安裝，從 repo 執行（臨時） | API-3 收尾：小量並行壓測（狀態碼、p50／p95／p99／max；可與 4C 重疊） |
| `unattended-upgrades-caddy` | `/etc/apt/apt.conf.d/52unattended-upgrades-caddy` | D1-b：讓 Caddy 也納入自動更新 |

## VM 規格（2026-11-20 建立）

| 項目 | 設定 |
|---|---|
| 名稱／可用區 | `youbike-vm`／`us-west1-b`（GCP 專案 `youbike-mvp`） |
| 機型 | e2-micro，佈建模型「標準」（非 Spot） |
| 作業系統 | Ubuntu 24.04 LTS Minimal（x86/64） |
| 磁碟 | 標準永久磁碟（pd-standard）30 GB，無快照排程、不備份 |
| 網路 | D0 時外部 IP 臨時；D1-b 起改為固定 IP `youbike-ip`（35.230.112.185）。防火牆見文首〈防火牆現況〉 |
| 安全性 | 無服務帳戶；不裝 Ops Agent |

Free Tier 只涵蓋 us-west1／us-central1／us-east1 的 e2-micro 與 30 GB 標準永久磁碟；
選錯區域或磁碟類型會照一般價格收費。

## VM 上的目錄配置

```
/home/youbike/                  專用使用者 youbike（非 root）
  youbike-data-mvp/             repo（含 .venv/）
  data/                         YOUBIKE_DATA_DIR：raw/ gzip、fetch_batches.jsonl（權限 700）
  logs/                         collect.log、health.log、snapshot.log（D1-a）、line-cleanup.log（LINE）（logrotate 管理）
  collect.lock                  擷取的 flock 鎖檔
  snapshot.lock                 4C 的 flock 鎖檔（D1-a）
  line-cleanup.lock             LINE 清理排程的 flock 鎖檔
```

**日誌與資料分開**：logrotate 只處理 `logs/*.log`。`data/` 底下的原始 gzip 與
`fetch_batches.jsonl` 是資料，不會被輪替或刪除；12/11 前不刪原始檔，保留期限在 D1 決定。

---

## 安裝步驟

以下指令都在 GCP Console 的 SSH 視窗執行。標示「以 youbike 身分」的步驟，
先執行 `sudo -iu youbike` 切換使用者，做完再 `exit` 回到自己的帳號。

### 0. 基本設定（已完成，2026-11-21）

```bash
timedatectl | grep "Time zone"          # 應為 Etc/UTC，不要改
sudo apt update && sudo apt install -y cron logrotate git python3-venv

# 2 GB swap
sudo fallocate -l 2G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
```

### 1. 建立專用使用者與目錄

```bash
sudo useradd --create-home --shell /bin/bash youbike
sudo -u youbike mkdir -m 700 /home/youbike/data
sudo -u youbike mkdir -m 750 /home/youbike/logs
```

### 2. 下載程式並建立虛擬環境（以 youbike 身分）

```bash
sudo -iu youbike
git clone https://github.com/spurs0929/youbike-data-mvp.git
cd youbike-data-mvp
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt
```

`python3 -m venv` 建立的 venv 內附 Ubuntu 打包的 pip（24.0，有已知漏洞），先升級再安裝套件（見 API-3〈A-4〉）。

D0 只用到 `requests`，但仍安裝完整的 `requirements.txt`，D1 不必重裝。
1 GB 記憶體安裝 pandas 時會用到 swap，速度慢屬正常。

### 3. 手動試跑一次（以 youbike 身分，仍在 `youbike-data-mvp/`）

這時 cron 還沒安裝，手動執行不會和排程同時寫入。

```bash
export YOUBIKE_DATA_DIR=/home/youbike/data
.venv/bin/python src/collect.py          # 應印出 <batch_id> ok  stations=...
.venv/bin/python deploy/check_health.py  # 應印出 ... OK   last_success=... disk=..%
exit
```

### 4. 安裝 crontab

```bash
sudo crontab -u youbike /home/youbike/youbike-data-mvp/deploy/crontab.txt
sudo crontab -u youbike -l               # 確認內容
systemctl is-enabled cron                # 應為 enabled（重開機後自動啟動）
```

**安裝之後**，VM 上不要再手動執行 `collect.py`，也不要執行 `--loop`（單一寫入者，定版 4.1）。

### 5. 安裝日誌輪替與 journald 上限

```bash
sudo install -m 644 -o root -g root /home/youbike/youbike-data-mvp/deploy/logrotate-youbike /etc/logrotate.d/youbike
sudo logrotate -d /etc/logrotate.d/youbike     # 試跑（不會真的輪替），確認沒有 error

sudo install -D -m 644 /home/youbike/youbike-data-mvp/deploy/journald-youbike.conf /etc/systemd/journald.conf.d/youbike.conf
sudo systemctl restart systemd-journald
journalctl --disk-usage
```

Ubuntu 的 `logrotate.timer` 每天執行一次，不需另外排程。

### 6. 確認運作（安裝 crontab 後等 3 分鐘）

```bash
sudo tail -n 5 /home/youbike/logs/collect.log
sudo tail -n 3 /home/youbike/data/fetch_batches.jsonl
sudo tail -n 3 /home/youbike/logs/health.log
```

---

## 驗收（定版 v1.3 11.2）

### A. 連續 24 小時擷取

安裝 crontab 滿 24 小時後：

```bash
sudo wc -l /home/youbike/data/fetch_batches.jsonl                 # 約 1,440 行以上
sudo grep -c '"status": "success"' /home/youbike/data/fetch_batches.jsonl
sudo grep -c '"status": "failed"'  /home/youbike/data/fetch_batches.jsonl
sudo grep -c 'WARN' /home/youbike/logs/health.log                 # 除了 B 的測試，應為 0
```

### B. 兩項警告都實際觸發過一次

**最近成功擷取**：暫停擷取，讓檢查自己發現。

```bash
sudo crontab -u youbike -e     # 在「每分鐘擷取」那一行最前面加上 #，存檔
# 等 15 分鐘
sudo tail -n 3 /home/youbike/logs/health.log    # 應出現 WARN ... stale: last success 1x.xm ago
sudo crontab -u youbike /home/youbike/youbike-data-mvp/deploy/crontab.txt   # 還原
```

**磁碟警戒**：暫時把門檻調到目前使用率以下，只執行一次，不改 crontab。

```bash
sudo -iu youbike bash -c 'cd youbike-data-mvp && YOUBIKE_DATA_DIR=/home/youbike/data .venv/bin/python deploy/check_health.py --disk-threshold 10'
# 應出現 WARN ... disk: usage xx% >= 10%
```

### C. 資源基準

擷取運作中記錄一次，作為 D1 記憶體檢查的基準：

```bash
free -m
df -h /
du -sh /home/youbike/data
```

## 基準紀錄

| 時間（台灣） | 狀態 | `free -m` | `df -h /` | 備註 |
|---|---|---|---|---|
| 2026-11-21 13:50 | 擷取前（swap 已建） | total 953、used 317、available 636；swap 2047（已用 0） | 29G，已用 4.3G（16%） | Python 3.12.3 |
| 2026-11-21 14:38 | 擷取運作中 | total 953、used 327、available 625；swap 2047（已用 6） | 29G，已用 4.5G（16%） | `data/` 1.1 MB（約 10 批，每批約 110 KB） |

## 驗收紀錄（2026-11-21）

部署版本：`43140f8`。套件：pandas 3.1.1、psycopg 3.3.9（本機版本對齊留到 D1）。

| 項目 | 結果 | 時間（UTC） |
|---|---|---|
| cron 開始自動擷取 | 第一筆 `20261121T061601Z` ok，1,826 站 | 06:16 |
| 健康檢查自動執行 | `OK`，age 1.0m，disk 16% | 06:20 |
| B-1 磁碟警戒 | `--disk-threshold 10` 手動執行：`WARN ... disk: usage 16% >= 10%`，結束碼 1 | 06:22 |
| B-2 最近成功擷取 | 暫停擷取後，06:25、06:30 為 OK（age 3.0m、8.0m），06:35 `WARN ... stale: last success 13.0m ago (> 10m)` | 06:35 |
| 還原排程 | `grep -c PAUSED` 為 0；06:37 起恢復 ok | 06:36 |
| C 資源基準 | 見上方基準紀錄 | 06:38 |
| A 連續 24 小時 | **通過**（11/22 補記）：共 1,432 批，success 1,432、failed 0；`WARN` 只有 B-2 的 06:35 一筆 | 11/22 06:20 |

- logrotate 試跑（`-d`）無 error；journald 上限生效時系統日誌佔 16 MB。
- **已知缺口**：06:23～06:36 為 B-2 驗收刻意暫停擷取，約 14 分鐘無資料，不補抓。
  驗收 A 統計 24 小時筆數時需扣除這段。
- **A 的筆數推算**：11/21 06:16 至 11/22 06:20 每分鐘一批（含頭尾）為 24 × 60 + 4 + 1 = 1,445；
  扣除暫停的 14 分鐘為 1,431；加上安裝 crontab 前手動試跑的 1 筆為 1,432，與實際相符。
- **A 當時資源**（11/22 UTC 06:20）：available 629 MB、swap 已用 22 MB、磁碟 17%、`data/` 148 MB。

## 更新程式（擷取與 4C，`/home/youbike`）

**原則（2026-12-01 起）**：鎖定完整 commit SHA、非互動執行、不升級 pip、只更新這次需要的元件。
`/home/youbike/youbike-data-mvp`（擷取、4C）與 `/opt/youbike-api`（API）是兩份獨立的 checkout，可以暫時停在不同版本；
API 的更新步驟見〈API-3〉的〈更新程式（API）〉。

在 VM 的 SSH 視窗貼上（只改第 2 行 `T=` 後面的 SHA，換成 GitHub 上 main 最新的完整 40 碼 SHA，其餘照貼）：

```bash
sudo -u youbike -H bash -euo pipefail -c '
T=<目標 commit 的完整 40 碼 SHA>
R=$HOME/youbike-data-mvp
[[ $T =~ ^[0-9a-f]{40}$ ]] || { echo "ERROR: T 必須是完整 40 碼小寫 SHA"; exit 1; }
[ -z "$(git -C "$R" status --porcelain --untracked-files=no)" ] || { echo "ERROR: $R 有未提交的修改"; exit 1; }
OLD=$(git -C "$R" rev-parse HEAD)
git -C "$R" fetch --quiet origin main
O=$(git -C "$R" rev-parse origin/main)
[ "$O" = "$T" ] || { echo "ERROR: origin/main 是 $O，不是目標 $T"; exit 1; }
"$R/.venv/bin/pip" --disable-pip-version-check freeze > "$HOME/pip-freeze-before-$T.txt"
git -C "$R" merge --ff-only --quiet "$T"
"$R/.venv/bin/pip" --disable-pip-version-check install --quiet -r "$R/requirements.txt"
"$R/.venv/bin/pip" --disable-pip-version-check freeze > "$HOME/pip-freeze-after-$T.txt"
echo "套件差異（沒有輸出代表沒有變更）："
diff "$HOME/pip-freeze-before-$T.txt" "$HOME/pip-freeze-after-$T.txt" || [ $? -eq 1 ]
echo "UPDATE OK：$OLD → $(git -C "$R" rev-parse HEAD)（回滾：git -C $R reset --hard $OLD）"
'
```

- 預期最後一行是 `UPDATE OK：<舊版> → <新版>（回滾：…）`。任何 `ERROR:` 開頭的訊息代表沒有更新（檢查都在 `merge` 之前），版本不變。
- `sudo -u youbike -H`：以 `youbike` 身分、`HOME` 設為 `/home/youbike` 執行，不開互動式 shell（舊版用的 `sudo -iu youbike` 會開互動 shell，貼上多行指令時容易出錯）。
- 「套件差異」只列套件名稱與版本。擷取與 4C 不使用 `redis`，`478e480` 之後的版本會多裝 `redis==8.2.0`，不影響執行。
- 更新期間 cron 照常執行；`collect.py` 每分鐘以 `flock` 執行一次，`merge` 只花不到 1 秒，最多讓一次擷取讀到新舊混合的檔案，下一分鐘恢復。
- 回滾：執行最後一行印出的 `git -C … reset --hard <舊版>`（同樣以 `sudo -u youbike -H` 執行）。套件不需要回滾（多出來的套件不會被使用）。
- 部署前後的 `pip freeze` 存在 `/home/youbike/pip-freeze-{before,after}-<SHA>.txt`（不含秘密），確認無誤後可刪除。

`deploy/crontab.txt` 有變更時，需重新執行第 4 步的 `sudo crontab -u youbike ...`；
logrotate、journald 設定有變更時，重新執行第 5 步。

---

## D1-a：PostgreSQL 與 4C 排程

依定版 v1.3 11.3。D1 分兩段：**D1-a** 部署 PostgreSQL 與 4C 五分鐘排程，**D1-b** 處理固定 IP、網域與 Caddy HTTPS。
本節只涵蓋 D1-a：不開放任何對外連接埠，防火牆維持只開 SSH。

### 設計

| 項目 | 決定 | 理由 |
|---|---|---|
| 連線方式 | 只用本機 Unix socket，`listen_addresses = ''`（不開 TCP） | 4C 與之後的 API 都在同一台 VM，不需要 5432 port |
| 驗證 | peer：系統使用者 `youbike` 對應資料庫角色 `youbike` | VM 上不需要任何資料庫密碼 |
| 連線字串 | `YOUBIKE_DATABASE_URL=postgresql:///youbike`（寫在 `crontab.txt`） | 三個斜線＝不指定主機，psycopg 的 libpq 預設找 `/var/run/postgresql` |
| 排程時間 | 每 5 分鐘的第 1 分鐘（`1-59/5`） | 例：00:06 處理 `[00:00, 00:05)`；晚 1 分鐘讓槽內最後一批的 JSONL 先寫入 |
| 重疊保護 | `flock -n -E 75`，被擋下時在 `snapshot.log` 寫一行 `skipped` | 防止多個 4C 行程同時佔用記憶體；同槽互斥另由資料庫的同槽鎖保證 |
| 記憶體 | `max_connections = 20`、`shared_buffers = 128MB`（預設值） | 以實測為準，不以「available − shared_buffers」估算 |

以上連線方式在 PostgreSQL 16、psycopg 3.3.9 上實測過：只開 Unix socket、peer 驗證、完全不設密碼時，
`YOUBIKE_TEST_DATABASE_URL=postgresql:///<測試資料庫>` 跑完整測試 396 項全部通過；TCP 連線被拒。

`snapshot.log` 每次執行一行 JSON（格式見 `docs/schema.md` 第六節「處理結果」），
被 flock 擋下時多一行 `<UTC 時間> skipped: previous snapshot_job still running`（不是 JSON）。

### 安裝步驟

以下修改系統設定的步驟，**一次只做一步**，確認結果後再做下一步。

#### D1-1. 安裝前基準

```bash
free -m
df -h /
```

#### D1-2. 安裝 PostgreSQL 16

```bash
sudo apt update && sudo apt install -y postgresql
pg_lsclusters
```

`pg_lsclusters` 應顯示 `16  main  5432 online`。

#### D1-3. 先更新 repo（取得本節的設定檔）

```bash
sudo -iu youbike bash -c 'cd youbike-data-mvp && git pull --ff-only && git log -1 --oneline'
```

只更新程式，不會改變正在執行的排程；擷取照常運作。

#### D1-4. 安裝 PostgreSQL 設定並重新啟動

```bash
sudo install -m 644 -o root -g root /home/youbike/youbike-data-mvp/deploy/postgresql-youbike.conf /etc/postgresql/16/main/conf.d/youbike.conf
sudo systemctl restart postgresql
sudo -u postgres psql -Atc "SELECT name, setting FROM pg_settings WHERE name IN ('listen_addresses','max_connections','shared_buffers') ORDER BY name"
sudo ss -ltnp | grep -c 5432
```

應顯示 `listen_addresses|`（空白）、`max_connections|20`、`shared_buffers|16384`（單位 8 kB，即 128 MB）；
最後一行為 `0`（沒有任何 TCP 連接埠在聽 5432）。

#### D1-5. 建立資料庫角色與資料庫

```bash
sudo -u postgres createuser youbike
sudo -u postgres createdb -O youbike youbike
sudo -iu youbike psql -d youbike -Atc "SELECT current_user, current_database()"
```

最後一行應為 `youbike|youbike`，且**不會詢問密碼**（peer 驗證）。

#### D1-6. 套用 migration

```bash
sudo -iu youbike bash -c 'cd youbike-data-mvp && psql -d youbike -v ON_ERROR_STOP=1 -q -f migrations/001_init.sql && psql -d youbike -Atc "\dt"'
```

應列出 `fetch_batches`、`station_hourly_stats`、`station_snapshots`、`stations` 四張表。只能執行一次。

#### D1-7. 手動跑一次 4C，並量記憶體

```bash
sudo -iu youbike bash -c 'cd youbike-data-mvp && YOUBIKE_DATA_DIR=/home/youbike/data YOUBIKE_DATABASE_URL=postgresql:///youbike /usr/bin/time -v .venv/bin/python src/snapshot_job.py 2> /tmp/snapshot-time.txt; echo "exit=$?"'
grep -E "Maximum resident|Elapsed" /tmp/snapshot-time.txt
```

- 第一行輸出一行 JSON，`result` 為 `success`，`exit=0`。
- `Maximum resident set size` 是 4C 單次執行的最大記憶體（kB）。
- 沒有 `/usr/bin/time` 時先 `sudo apt install -y time`。

#### D1-8. 安裝新的 crontab

```bash
sudo crontab -u youbike /home/youbike/youbike-data-mvp/deploy/crontab.txt
sudo crontab -u youbike -l | grep -v '^#' | grep -v '^$'
```

應看到三行排程（擷取、健康檢查、4C）。

### 驗收

1. **連線與權限**：PostgreSQL 沒有任何 TCP 連接埠（D1-4 最後一行為 `0`）；防火牆規則不變；VM 上沒有資料庫密碼。
2. **連續 1 小時、12 個槽**：`snapshot.log` 每 5 分鐘一行 JSON，`result` 為 `success`；
   出現 `partial`、`no_batch`、`failed` 或 `skipped` 時要能說明原因。
3. **站點數與來源批次核對**（不以固定站數為標準）：每個槽的快照數加上該次的 `skipped`、`failed`，
   應等於來源批次的 `station_count`；不相等時，差額只能來自同一批內內容完全相同的重複站（去重）：

   ```bash
   sudo -iu youbike psql -d youbike -c "
   SELECT s.slot_time, b.batch_id, b.station_count,
          count(*) AS snapshots, count(*) FILTER (WHERE s.is_valid) AS valid
   FROM station_snapshots s JOIN fetch_batches b ON b.id = s.fetch_batch_id
   GROUP BY 1, 2, 3 ORDER BY 1"
   ```

4. **擷取不受影響**：同一段時間 `collect.log` 每分鐘 `ok`，`health.log` 都是 `OK`。
5. **記憶體**：
   - 4C 執行中（每 5 分鐘的第 1 分鐘）`free -m` 的 available 維持在 200 MB 以上，swap 用量沒有持續增加。
   - **沒有 OOM Kill**：`sudo journalctl -k --since "<D1-2 開始時間>" | grep -ciE "out of memory|oom-kill|killed process"` 為 `0`。
   - 記錄 4C 單次最大記憶體（D1-7）與 PostgreSQL 常駐時的 `free -m`。
6. **版本紀錄**：記下 VM 上的 Python、pandas、psycopg、PostgreSQL 版本（下方表格）。
   依賴版本的可重現性（本機與 VM 的 pandas 主版本不同）在 12/6 封板前處理。

### D1-a 驗收紀錄（2026-11-22，通過）

部署版本：`80d209c`。

| 項目 | 結果 | 時間（UTC） |
|---|---|---|
| 安裝前基準 | available 640 MB、swap 已用 22 MB、磁碟 17%（4.6G）；擷取 `ok`、健康檢查 `OK` | 06:50 |
| PostgreSQL 安裝 | 16.15（Ubuntu 16.15-0ubuntu0.24.04.1）；預設設定時 available 625 MB、swap 41 MB（apt 安裝時增加） | 06:53 |
| PostgreSQL 設定 | `listen_addresses` 空白、`max_connections` 20、`shared_buffers` 128 MB；TCP 5432 監聽數 0；available 回到 640 MB | 06:54 |
| 角色與資料庫 | peer 連線成功、不需密碼；角色 `youbike` 非超級使用者、不能建資料庫與角色、沒有密碼 | 06:55 |
| migration | 四張表建立，擁有者 `youbike` | 06:56 |
| 4C 手動執行 | 槽 06:50、`success`、有效 1,805、`inactive` 21；耗時 5.82 秒；**最大記憶體 98,904 kB（約 96.6 MB）** | 06:57 |
| 安裝 crontab | 三行排程；07:01 第一次自動執行 `success`（槽 06:55，挑到槽內最後一批 06:59） | 06:58 |
| 連續 1 小時 12 個槽 | 槽 06:55～07:50 由 cron 執行，12 次全部 `success`；`Traceback` 0；沒有 flock 跳過紀錄 | 07:01～07:56 |
| 站點數核對 | 13 個槽（含手動的 06:50）每槽快照數 1,826 ＝ 來源批次 `station_count` 1,826；有效 1,805；每槽各一個來源批次，皆為槽內最後一批 | 07:58 |
| 擷取不受影響 | `collect.log` 持續 `ok`；`health.log` 皆 `OK`；`WARN` 仍只有 D0 的 1 筆 | 07:58 |
| 4C 執行中記憶體 | 07:16 取樣（與擷取同時執行）：available 623 → 577 MB 仍在下降時取樣結束；swap 維持 44 MB | 07:16 |
| 記憶體、磁碟、OOM | available 634 MB、swap 已用 46 MB、磁碟 18%（4.9G）；OOM 0 次（06:50 起） | 07:58 |
| 版本 | Python 3.12.3、pandas 3.1.1、psycopg 3.3.9、PostgreSQL 16.15 | 07:58 |

- `snapshot.log` 只記錄 cron 的執行；D1-7 手動執行的結果輸出在終端機，所以日誌有 12 筆、資料庫有 13 個槽。
- **依賴版本**：VM 為 pandas 3.1.1，本機（Python 3.10）無法安裝 pandas 3。4C 已在 VM 的 pandas 3.1.1 以真實資料驗證；
  依賴版本的可重現性在 12/6 封板前處理。（2026-12-21 更新：本機改用 Python 3.12，已可安裝 pandas 3。）

---

## D1-b：固定 IP、網域、Caddy HTTPS

依定版 v1.3 11.3。D1-a 驗收通過後才開始。

### 設計

| 項目 | 決定 |
|---|---|
| 網域 | `youbike-data-mvp.duckdns.org`（DuckDNS） |
| IP | 把 VM 原本的臨時外部 IP 升級為固定 IP（位址不變） |
| DNS 更新 | 在 DuckDNS 網站**手動設定一次** IP。IP 固定，不需要自動更新，**VM 上不放 DuckDNS Token，也不裝更新腳本** |
| 憑證 | Caddy 自動向 Let's Encrypt 申請與續期，HTTP-01 驗證（需要 80 port），不用 DuckDNS API |
| 對外內容 | 只有 `/healthz` 回 200 `ok`；其他路徑 404、內容為空；移除 `Server` 標頭；不開 access log |
| 內部服務 | PostgreSQL 只用 Unix socket；之後 FastAPI 只綁 `127.0.0.1`，一律由 Caddy 對外 |
| 日誌 | Caddy 只寫 journald（200 MB、14 天上限，`journald-youbike.conf`），不產生額外日誌檔 |
| 安全更新 | Ubuntu 的 `unattended-upgrades`；Caddy 來自官方 Cloudsmith 套件庫，另外加入自動更新清單 |
| 防火牆 | 開放 80、443（GCP 的 `http-server`、`https-server` 網路標記）；SSH 另見 D1-c |

**限制**：80 port 自動轉 HTTPS 的回應仍會帶 `Server: Caddy`（不含版本號），`header -Server` 管不到這個自動產生的轉址。

`/healthz` 正常只代表 Caddy 與 HTTPS 正常，**不代表** FastAPI 或資料庫服務已上線。

### 費用與停機注意事項

- Compute Engine 免費方案不對外部 IP 收費（e2-micro 在免費方案內時）；以 Billing 報表依 SKU 確認。
- **保留了固定 IP 但沒有接在 VM 上時會收費，且費率比使用中更高**。停機或刪除 VM 時，要一併**釋放固定 IP**。
- **預算警示（NT$30）只寄通知，不是費用上限**，不會自動停機或停止計費。

### 安裝步驟

修改系統或雲端設定的步驟，**一次只做一步**，確認結果後再做下一步。

#### B-1. 臨時 IP 升級為固定 IP（Cloud Shell）

Console 選單位置因介面版本不同而難找，改用 Cloud Shell（Console 右上角 `>_`；提示字元含 `cloudshell` 與 `(youbike-mvp)`）。
先查出目前的外部 IP，再以同一個位址建立固定 IP（GCP 的「升級」做法），位址不變，VM 不需重新啟動：

```bash
gcloud config set project youbike-mvp
gcloud compute instances describe youbike-vm --zone=us-west1-b --format='get(networkInterfaces[0].accessConfigs[0].natIP)'
gcloud compute addresses create youbike-ip --addresses=<上一行的 IP> --region=us-west1
gcloud compute addresses list
```

`STATUS` 必須是 `IN_USE`（接在 VM 上）；`RESERVED` 代表沒有接在任何資源上，會以較高費率計費。

> **`gcloud` 只在 Cloud Shell 執行。** VM 沒有服務帳戶，在 VM 上執行會回報沒有帳號；
> **不要在 VM 上執行 `gcloud auth login`**，否則個人憑證會留在 VM 上。

#### B-2. DuckDNS 設定 IP（DuckDNS 網站）

在 `youbike-data-mvp` 那一列的 `current ip` 填入 B-1 的 IP，按「update ip」。**Token 只留在 DuckDNS 網站，不複製到任何地方。**

#### B-3. 確認網域解析

```bash
getent hosts youbike-data-mvp.duckdns.org
curl -s -4 https://ifconfig.me; echo
```

兩行的 IP 必須相同（第二行是 VM 實際對外的 IP）。

#### B-4. 確認 Ubuntu 自動安全更新

```bash
dpkg -l unattended-upgrades | tail -1
systemctl is-enabled unattended-upgrades
cat /etc/apt/apt.conf.d/20auto-upgrades
```

應為已安裝（`ii`）、`enabled`，且兩行設定值都是 `"1"`。

#### B-5. 安裝 Caddy（官方套件庫）並先停止

```bash
sudo apt install -y debian-keyring debian-archive-keyring apt-transport-https curl gpg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | sudo gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | sudo tee /etc/apt/sources.list.d/caddy-stable.list
sudo apt update && sudo apt install -y caddy
sudo systemctl stop caddy
caddy version
apt-cache policy caddy | head -4
```

安裝後先停止：套件附的預設設定會在 80 port 提供歡迎頁，換成本 repo 的設定前不讓它對外。

#### B-6. 更新 repo 並加入 Caddy 自動更新

先把 VM 上的 repo 更新到含本節設定檔的版本（只動 `deploy/` 的文件與設定檔，不影響正在執行的排程）：

```bash
sudo -iu youbike bash -c 'cd youbike-data-mvp && git pull --ff-only && git log -1 --oneline && git status --short'
sudo install -m 644 -o root -g root /home/youbike/youbike-data-mvp/deploy/unattended-upgrades-caddy /etc/apt/apt.conf.d/52unattended-upgrades-caddy
sudo unattended-upgrade --dry-run --debug 2>&1 | grep -iE "allowed origins|caddy" | head -5
```

`Allowed origins` 那一行要包含 `origin=cloudsmith/caddy/stable`。

#### B-7. 安裝 Caddyfile 並檢查

```bash
sudo install -m 644 -o root -g root /home/youbike/youbike-data-mvp/deploy/Caddyfile /etc/caddy/Caddyfile
sudo caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
```

最後應出現 `Valid configuration`。

#### B-8. 確認 80、443 已開放（Cloud Shell）

```bash
gcloud compute instances describe youbike-vm --zone=us-west1-b --format="value(networkInterfaces[0].network.basename(), tags.items)"
gcloud compute firewall-rules list --format="table(name, network.basename(), direction, sourceRanges.list(), allowed[].map().firewall_rule().list(), targetTags.list(), disabled)"
```

VM 須有 `http-server`、`https-server` 標記，並有啟用中的 `default-allow-http`（tcp:80）、`default-allow-https`（tcp:443）。
11/22 實際檢查時兩者都已存在（建立 VM 時已勾選），不需修改。
若沒有，到 VM 執行個體 →「編輯」→ 勾選「允許 HTTP 流量」「允許 HTTPS 流量」→ 儲存。

#### B-9. 啟動 Caddy 並確認取得憑證

```bash
sudo systemctl start caddy
sleep 30
systemctl is-active caddy
sudo journalctl -u caddy --since "-5 min" --no-pager | grep -iE "certificate obtained|error" | tail -5
```

應為 `active`，並出現 `certificate obtained successfully`。

### 驗收

【本機 PowerShell】（Windows 內建 `curl.exe`）：

```powershell
curl.exe -s -i https://youbike-data-mvp.duckdns.org/healthz
curl.exe -s -i https://youbike-data-mvp.duckdns.org/
curl.exe -s -i https://youbike-data-mvp.duckdns.org/admin
curl.exe -s -i http://youbike-data-mvp.duckdns.org/healthz
```

1. `/healthz`：狀態 200、內容 `ok`、**沒有 `Server` 標頭**。
2. `/`、`/admin`：狀態 404、內容為空、沒有 `Server` 標頭。
3. `http://`：狀態 308，`Location` 指向 `https://`。
4. 憑證：瀏覽器開 `https://youbike-data-mvp.duckdns.org/healthz` 不出現警告；簽發者為 Let's Encrypt。
5. 續期：由 Caddy 自動處理；日常檢查時以 `journalctl -u caddy | grep -i renew` 確認沒有錯誤。
6. 內部服務沒有對外：`sudo ss -ltnp` 只有 22、80、443 對外，`127.0.0.1:2019`（Caddy 管理介面）只聽本機，沒有 5432。
7. **部署後重新驗收 D1-a**：4C 連續成功、`free -m`（available ≥ 200 MB、swap 不持續增加）、`df -h`、OOM 次數為 0。

### D1-b 驗收紀錄（2026-11-22，通過）

部署版本：`8ccd404`。

| 項目 | 結果 | 時間（UTC） |
|---|---|---|
| 固定 IP | `youbike-ip` = 35.230.112.185，`IN_USE`（由原臨時 IP 升級，位址不變） | 08:14 |
| DNS 解析 | DuckDNS 手動設定 IP；VM 上 `getent hosts` 與實際對外 IP 皆為 35.230.112.185；VM 上沒有 Token | 08:16 |
| Ubuntu 自動安全更新 | `unattended-upgrades` 2.9.1 已安裝、`enabled`，兩項 Periodic 設定為 `"1"`，每日排程正常 | 08:16 |
| Caddy 安裝 | v2.11.9（官方 Cloudsmith 套件庫，來源 `o=cloudsmith/caddy/stable`），安裝後立即停止 | 08:18 |
| Caddy 自動更新 | `Allowed origins` 在 Ubuntu 預設 4 項後加入 `origin=cloudsmith/caddy/stable` | 08:19 |
| Caddyfile | `Valid configuration`，無格式警告 | 08:20 |
| 防火牆 80、443 | 建立 VM 時已開放（`default-allow-http`／`https`），未修改 | 08:21 |
| 憑證 | 08:22:11 啟動、08:22:19 `certificate obtained successfully`；簽發者 Let's Encrypt（YE2），到期 2027-02-20，由 Caddy 自動續期 | 08:22 |
| 監聽連接埠 | `*:80`、`*:443`（caddy）；`127.0.0.1:2019`（Caddy 管理介面，只限本機）；沒有 5432 | 08:22 |
| 外部測試（本機 `curl.exe`） | `/healthz` 200、內容 `ok`、無 `Server` 標頭；`/`、`/admin` 404、內容為空、無 `Server`；`http://` 308 轉 `https://`（帶 `Server: Caddy`，無版本號，屬已知限制）；回應帶 `Alt-Svc: h3`，UDP 443 未開放時瀏覽器自動退回 HTTPS | 10:52 |
| 部署後 4C | 08:20～10:45 共 30 槽、每槽快照數等於來源站數；`snapshot.log` 47 行全為 `success`（D1-a 起每次 cron 皆成功） | 10:53 |
| 部署後資源 | available 636 MB；swap 已用 61 MB（2.5 小時增加 14 MB，available 同時穩定，判定為閒置頁面換出，持續觀察）；磁碟 18%（5.0G）；OOM 0 次；Caddy 常駐約 40 MB；journald 24 MB | 10:53 |

**持續觀察**：swap 已用量若一週內持續上升並超過 200 MB，回頭檢查記憶體用量。

---

## D1-c：SSH 只經 IAP

D1-b 開放 80、443 後，把 SSH 從「整個網際網路可連」收斂到只允許 Google IAP 轉送。

### 設計

| 項目 | 決定 |
|---|---|
| SSH | 新增 `allow-ssh-from-iap`：只允許 `35.235.240.0/20`（IAP TCP 轉送使用的範圍）連 tcp:22 |
| 舊規則 | `default-allow-ssh`（0.0.0.0/0 → 22）、`default-allow-rdp`（0.0.0.0/0 → 3389）**停用、不刪除**，需要時可立即恢復 |
| 登入方式 | Console 的瀏覽器 SSH（實測會自動走 IAP）；或 Cloud Shell 的 `gcloud compute ssh --tunnel-through-iap` |
| OS Login | 暫緩：單人使用效益低，且會改變登入使用者名稱與家目錄，12/11 後再評估 |

防火牆在 GCP Console／Cloud Shell 修改，不需要 SSH，因此不會被鎖在外面；序列埠主控台為最後備援。

### 步驟（Cloud Shell）

```bash
# C-1. 新增 IAP 規則，並以 IAP 登入（舊規則仍在，這一步還不能證明新規則有效）
gcloud compute firewall-rules create allow-ssh-from-iap --network=default --direction=INGRESS --action=allow --rules=tcp:22 --source-ranges=35.235.240.0/20 --description="SSH only via IAP TCP forwarding (D1-c)"
gcloud compute ssh youbike-vm --zone=us-west1-b --tunnel-through-iap --command="hostname; date -u; whoami"

# C-2. 停用舊規則後再以 IAP 登入（這一步才是真正的驗證）
gcloud compute firewall-rules update default-allow-ssh --disabled
gcloud compute firewall-rules update default-allow-rdp --disabled
sleep 15
gcloud compute ssh youbike-vm --zone=us-west1-b --tunnel-through-iap --command="hostname; date -u"

# C-3. 不經 IAP 直接連線應被擋下（443 為對照組）
for p in 22 3389 443; do timeout 8 bash -c "</dev/tcp/35.230.112.185/$p" 2>/dev/null && echo "port $p: OPEN" || echo "port $p: CLOSED"; done
```

- 第一次執行 `gcloud compute ssh` 時，Cloud Shell 會產生 SSH 金鑰（密語留空，按 Enter 兩次），由 `gcloud` 自動管理，不需記錄。
- 出現「consider installing NumPy」的提示可忽略（只影響大量傳輸的速度）。

**恢復舊規則**（IAP 無法登入時）：

```bash
gcloud compute firewall-rules update default-allow-ssh --no-disabled
```

### 防火牆現況

見文首〈防火牆現況〉。

### D1-c 驗收紀錄（2026-11-22，通過）

| 項目 | 結果 | 時間（UTC） |
|---|---|---|
| C-1 新增規則、IAP 登入 | `allow-ssh-from-iap` 建立；IAP 登入成功（`youbike-vm`，個人帳號） | 10:57 |
| C-2 停用舊規則後 IAP 登入 | `default-allow-ssh`、`default-allow-rdp` 已停用；IAP 登入成功 | 11:02 |
| C-3 直接連線 | 22 `CLOSED`、3389 `CLOSED`、443 `OPEN`（對照組） | 11:03 |
| 瀏覽器 SSH | 新開視窗直接連上，`hostname` 為 `youbike-vm`（自動走 IAP） | 11:04 |

---

## API-3：FastAPI 對外（systemd＋Caddy）

依《YouBike 2.0 專案設計定版 v1.4》第七節、8.5。API-3a 只修改 repo；**實際安裝在 API-3b，一步一步進行**，
本節是安裝與回滾的參考。

### 設計

| 項目 | 決定 |
|---|---|
| 程式位置 | `/opt/youbike-api`：另一份 repo checkout＋自己的 `.venv`，**root 擁有**，服務只能讀。不使用 `/home/youbike`（擷取與 4C 的家目錄、`data/`、`logs/` 不開放給 API） |
| 執行身分 | 系統使用者 `youbike_api`（無登入 shell、無家目錄） |
| 資料庫角色 | `youbike_api`，**與系統使用者同名（底線）**，peer 驗證直接對應，不使用 `pg_ident.conf`。只有 `stations`、`station_snapshots`、`fetch_batches` 的 SELECT；預設唯讀交易、查詢逾時 5 秒、連線上限 6（連線池最多 4） |
| 連線字串 | `postgresql:///youbike`（Unix socket、無密碼），寫在 unit 檔 |
| uvicorn | `127.0.0.1:8000`、`--workers 1`、`--no-access-log`（查詢字串含使用者座標）、`--no-server-header`、`--limit-concurrency 32`（暫定，見驗收第 8 項） |
| 記憶體 | `MemoryHigh=200M`、`MemoryMax=300M`、`MemorySwapMax=0`（API-3 收尾實測後確定，見〈API-3 收尾〉） |
| 權限收斂 | `ProtectSystem=strict`、`ProtectHome=yes`、`NoNewPrivileges`、無 capability、只允許 Unix／IPv4／IPv6 socket 等（見 unit 檔） |
| LINE 金鑰 | `EnvironmentFile=-/etc/youbike/api.env`（`-`＝檔案不存在也照常啟動）。API-3 當時不建立此檔；LINE Bot 起的內容、權限與更新方式見文末〈LINE Bot〉的〈`api.env`〉。缺少設定時 `/line/webhook` 一律 503（fail closed） |
| 對外路由 | Caddy 白名單、精確比對、預設 404：`GET /health`、`GET /stations`、`GET /stations/nearby`、`GET /stations/{station_id}`（英數字、`_`、`-`，1～32 字）、`POST /line/webhook`（body ≤ 1 MB） |
| 不對外 | `/ready`（只在 VM 本機檢查）、`/docs`、`/redoc`、`/openapi.json`，以及白名單以外的方法與路徑 |
| `/healthz` | 保留，只接受 GET，由 Caddy 直接回應（只代表 Caddy 與 HTTPS 正常）；其他方法 404 |

**PostgreSQL peer 驗證**：Unix socket 連線時，PostgreSQL 以連線行程的系統使用者名稱作為資料庫角色名稱，
兩者必須完全相同。`youbike-api`（連字號）與 `youbike_api`（底線）不同，無法通過。因此系統使用者與角色都命名為
`youbike_api`；Linux 使用者名稱可以使用底線。

### 安裝步驟（API-3b，VM）

以下每一步都先做唯讀檢查，再修改。步驟中的 `<舊版>` 等角括號內容要替換，其餘照貼。

#### A-1. 安裝前檢查（唯讀）

```bash
free -m
df -h /
systemctl is-active postgresql caddy
sudo ss -ltnp
id youbike_api 2>&1
ls -ld /opt/youbike-api 2>&1
sudo -u postgres psql -d youbike -Atc "SELECT rolname FROM pg_roles WHERE rolname = 'youbike_api'"
```

預期：`youbike_api` 使用者、`/opt/youbike-api`、`youbike_api` 角色都還不存在；8000 port 沒有程式在聽。

#### A-2. 備份目前的 Caddyfile

```bash
sudo cp -p /etc/caddy/Caddyfile /etc/caddy/Caddyfile.bak-d1b
```

#### A-3. 建立系統使用者

```bash
sudo useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin youbike_api
id youbike_api
```

#### A-4. 建立 `/opt/youbike-api`（程式＋虛擬環境，root 擁有）

```bash
sudo git clone https://github.com/spurs0929/youbike-data-mvp.git /opt/youbike-api
sudo git -C /opt/youbike-api log --oneline -1
sudo python3 -m venv /opt/youbike-api/.venv
sudo /opt/youbike-api/.venv/bin/pip install --upgrade pip
sudo /opt/youbike-api/.venv/bin/pip install -r /opt/youbike-api/requirements.txt
sudo /opt/youbike-api/.venv/bin/python -m compileall -q /opt/youbike-api/src
sudo find /opt/youbike-api -perm /022 -not -type l | head
```

最後一行應沒有輸出（沒有其他人可寫的檔案）。
`python3 -m venv` 建立的 venv 內附 Ubuntu 打包的 pip（Ubuntu 24.04 為 24.0，11/28 檢查有 6 個已知漏洞），
所以先升級 pip 再安裝套件；pip 只在安裝時使用，服務執行時不會用到。`compileall` 預先編譯 `.pyc`，因為服務以唯讀方式執行、不會自己寫入快取。

接著記錄實際部署的版本（只讀取，結果貼到〈API-3b 部署紀錄〉）：

```bash
sudo git -C /opt/youbike-api rev-parse HEAD
/opt/youbike-api/.venv/bin/python --version
/opt/youbike-api/.venv/bin/pip freeze
```

requirements 只寫版本範圍，每次安裝的實際版本可能不同；正式的 lock file 留到 Demo 封板（12/6）。

#### A-5. 建立唯讀資料庫角色

```bash
sudo -u postgres psql -d youbike -v ON_ERROR_STOP=1 -f /opt/youbike-api/deploy/api-db-role.sql
sudo -u youbike_api psql -d youbike -Atc "SELECT current_user, count(*) FROM stations"
```

第二行應印出 `youbike_api|<站數>`。

**有效權限檢查**：`default_transaction_read_only` 只是預設值，連線後可以用 `SET` 或 `BEGIN READ WRITE` 蓋掉，
不是安全邊界；真正擋住寫入的是資料表權限。因此分兩部分驗證：

```bash
sudo -u postgres psql -d youbike -v ON_ERROR_STOP=1 -At -F ' | ' -f /opt/youbike-api/deploy/api-db-role-check.sql
```

接著在同一個視窗執行 `echo $?`（顯示上一個指令的結束代碼），應為 `0`。

預期（`info:database_temp` 之外，第二欄全部為 `t`）：

```text
member_of | t | (none)
attributes | t | super=f createrole=f createdb=f replication=f bypassrls=f connlimit=6
table_privileges | t | fetch_batches:SELECT, station_snapshots:SELECT, stations:SELECT
sequence_privileges | t | (none)
public_grants | t | (none)
schema_create | t | (none)
database_create | t | false
info:database_temp | | true
result | t | 7 項全部通過
```

> **LINE-2a 之後**（migration `002` 套用、`api-db-role.sql` 重新執行之後），檢查變為 9 項：
> `table_privileges` 另含 LINE 三張表的 `INSERT`、`SELECT`、`UPDATE`，並多兩行 `no_delete_truncate | t | (none)`、
> `column_privileges | t | …`（內容與 `table_privileges` 相同；第 9 項另外抓欄位層級的授權，例如 `GRANT UPDATE (station_name) ON stations`，
> 這種授權 `has_table_privilege()` 查不到），最後一行為 `result | t | 9 項全部通過`。部署步驟於 LINE-2 部署時補在本文件。

任何一項為 `f` 時，最後一行是 `result | f | ...`，接著出現 `ERROR:  api-db-role-check: 有檢查項目未通過`，
`echo $?` 為 `3`（角色不存在等查詢錯誤也是 `3`）。腳本內已設定 `ON_ERROR_STOP`，命令列少了 `-v ON_ERROR_STOP=1` 也一樣。

再實際蓋掉唯讀預設後嘗試寫入：

```bash
sudo -u youbike_api psql -d youbike -c "SET default_transaction_read_only = off" -c "DELETE FROM stations WHERE false"
sudo -u youbike_api psql -d youbike -c "DELETE FROM stations WHERE false"
```

第一行應出現 `ERROR:  permission denied for table stations`（被資料表權限擋下，這才證明沒有寫入權限）；
第二行應出現 `ERROR:  cannot execute DELETE in a read-only transaction`（預設唯讀交易仍有效，屬縱深防禦）。
兩行都是預期的錯誤。

#### A-6. 安裝並啟動服務

```bash
sudo install -m 644 -o root -g root /opt/youbike-api/deploy/youbike-api.service /etc/systemd/system/youbike-api.service
sudo systemd-analyze verify /etc/systemd/system/youbike-api.service
sudo systemctl daemon-reload
sudo systemctl enable --now youbike-api
sleep 5
systemctl is-active youbike-api
curl -s http://127.0.0.1:8000/health; echo
curl -s http://127.0.0.1:8000/ready; echo
sudo journalctl -u youbike-api --since "-5 min" --no-pager | tail -20
```

預期：`active`、`{"status":"ok"}`、`{"status":"ready"}`；日誌出現一筆「LINE 金鑰未設定 … 一律回 503」（金鑰尚未設定，屬預期）。

#### A-7. 安裝新的 Caddyfile 並 reload

先檢查 repo 內的新檔，確認無誤才覆蓋正式設定（正式設定在檢查通過前不會被動到）：

```bash
sudo caddy validate --config /opt/youbike-api/deploy/Caddyfile --adapter caddyfile
```

最後應出現 `Valid configuration`。**沒有出現就停在這裡**：正式設定沒有變動，不需要回滾。

通過後再覆蓋、再檢查一次正式位置的檔案，然後 reload：

```bash
sudo install -m 644 -o root -g root /opt/youbike-api/deploy/Caddyfile /etc/caddy/Caddyfile
sudo caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
sudo systemctl reload caddy
systemctl is-active caddy
```

第二次 `validate` 也應出現 `Valid configuration`；沒有出現時**不要 reload**，改做〈回滾〉的 Caddy 部分。
`reload` 沒有輸出屬正常，`is-active` 應為 `active`。

### 驗收

【本機 PowerShell】：

```powershell
curl.exe -s -i https://youbike-data-mvp.duckdns.org/health
curl.exe -s -i "https://youbike-data-mvp.duckdns.org/stations?q=%E5%8F%B0%E5%A4%A7&limit=3"
curl.exe -s -i "https://youbike-data-mvp.duckdns.org/stations/nearby?lat=25.0330&lng=121.5654&radius_m=500&limit=3"
curl.exe -s -i https://youbike-data-mvp.duckdns.org/stations/500101001
curl.exe -s -i https://youbike-data-mvp.duckdns.org/ready
curl.exe -s -i https://youbike-data-mvp.duckdns.org/docs
curl.exe -s -i https://youbike-data-mvp.duckdns.org/openapi.json
curl.exe -s -i https://youbike-data-mvp.duckdns.org/stations/
curl.exe -s -i https://youbike-data-mvp.duckdns.org/stations/a/b
curl.exe -s -i -X POST https://youbike-data-mvp.duckdns.org/stations
curl.exe -s -i -X POST https://youbike-data-mvp.duckdns.org/line/webhook -H "X-Line-Signature: x" -d "{}"
curl.exe -s -i https://youbike-data-mvp.duckdns.org/healthz
curl.exe -s -i -X POST https://youbike-data-mvp.duckdns.org/healthz
```

1. `/health`、兩個查詢、單站：200（單站不存在時 404，內容為 JSON），**沒有 `Server`、`Via` 標頭**。
2. `/ready`、`/docs`、`/openapi.json`、`/stations/`、`/stations/a/b`、`POST /stations`：404、內容為空（Caddy 拒絕，沒有到達 API）。
3. `POST /line/webhook`：503（金鑰未設定，fail closed），沒有 `Via` 標頭。
4. `GET /healthz`：200、`ok`；`POST /healthz`：404、內容為空。
5. VM 上：`sudo ss -ltnp` 的 8000 只在 `127.0.0.1`；`/ready` 只能在 VM 本機 `curl http://127.0.0.1:8000/ready` 取得 200。
6. 連線：`sudo -u postgres psql -d youbike -Atc "SELECT usename, application_name, state FROM pg_stat_activity WHERE usename = 'youbike_api'"`，連線數 ≤ 4，沒有 `idle in transaction`。
7. 記憶體（API-3 收尾時與 4C 同時量）：`systemctl show youbike-api -p MemoryCurrent -p MemoryPeak`、`free -m`（available ≥ 200 MB）、swap 不持續增加、`journalctl -k | grep -ci oom` 為 0。依結果調整 `MemoryHigh`／`MemoryMax`。
8. 並行上限（`--limit-concurrency 32`）：uvicorn 的連線數包含 Caddy 保留的閒置 keep-alive 連線，
   需確認流量過後不會持續誤回 503。【VM】：

   ```bash
   seq 40 | xargs -P 40 -I{} curl -s -o /dev/null -w '%{http_code}\n' https://youbike-data-mvp.duckdns.org/health | sort | uniq -c
   sleep 1; curl -s -o /dev/null -w '%{http_code}\n' https://youbike-data-mvp.duckdns.org/health
   sleep 6; curl -s -o /dev/null -w '%{http_code}\n' https://youbike-data-mvp.duckdns.org/health
   ```

   - 第一行：40 個並行請求經 Caddy 送到 uvicorn，出現部分 `503` 屬預期（超過上限時直接拒絕）；全部 `200` 也可以。
   - 第二行：流量剛過 1 秒，記錄結果即可。若為 `503`，代表 Caddy 保留的閒置連線佔滿了上限。
   - 第三行：等 uvicorn 預設 5 秒關閉閒置連線後，**必須是 `200`**。
   - 第二行為 `503` 時，再評估調高上限或在 Caddy 設定 `keepalive_idle_conns_per_host`（API-3 收尾時決定）。
   - **11/28 結果**：40 個並行都是 `200`，1 秒後、7 秒後都是 `200` → 維持 32，不設 `keepalive_idle_conns_per_host`。
     `/health` 很快，40 個請求不一定同時在處理中，這次只證明正常流量不會被誤擋，沒有實際觸發上限。

### API-3b 部署紀錄

2026-11-28 部署（A-4 的三個指令）：

| 項目 | 值 |
|---|---|
| 部署 commit | `3e69f84a0d053e95bc65553682e280e69e23aa8f` |
| Python | 3.12.3（Ubuntu 系統 Python） |
| venv 內的 pip | 24.0 → 升級為 26.3（24.0 有 6 個已知漏洞） |
| `pip freeze` | 38 個套件，如下；11/28 以 `pip-audit` 檢查皆無已知漏洞 |

```text
aenum==3.1.17
aiohappyeyeballs==2.7.1
aiohttp==3.14.5
aiosignal==1.4.0
annotated-doc==0.0.7
annotated-types==0.8.0
anyio==4.16.0
attrs==26.1.0
certifi==2026.11.20
charset-normalizer==3.5.3
click==8.5.1
Deprecated==3.0.1
fastapi==0.165.0
frozenlist==1.8.0
future==1.0.0
h11==0.16.0
idna==3.20
line-bot-sdk==3.27.0
multidict==7.2.1
numpy==2.5.5
opentelemetry-api==1.45.2
pandas==3.1.1
propcache==0.5.4
psycopg==3.3.9
psycopg-binary==3.3.9
psycopg-pool==3.3.3
pydantic==2.14.4
pydantic_core==2.50.5
python-dateutil==2.9.0.post0
requests==2.34.2
six==1.17.0
starlette==1.10.0
typing-inspection==0.4.5
typing_extensions==4.16.0
urllib3==2.8.0
uvicorn==0.54.0
wrapt==2.5.2
yarl==1.25.1
```

`pandas` 在 requirements 只寫 `>=2.2`，這次裝到 3.1.1（大版本 3）；API 不使用 pandas，擷取與轉換會用到。
版本上限與 lock file 在 Demo 封板（12/6）一起處理。

### API-3 收尾：記憶體、延遲與 swap（2026-11-28～11-29）

#### 實測結果

| 項目 | 結果 |
|---|---|
| 驗收第 7 項（與 4C 同時量 6 分鐘） | available 最低 422 MB（4C 執行時；平常約 490 MB）、swap 133 MB 未增加、OOM 0、API `MemoryPeak` ≈ 104.5 MiB → `MemoryHigh`／`MemoryMax` 維持 |
| `EXPLAIN ANALYZE`（暖快取） | 站名搜尋「臺大」3.5 ms、附近 500 m 方框 0.93 ms、單站 0.14 ms；每站以 `station_snapshots_pkey` 倒序只讀最新 1 筆；Buffers 皆為 shared hit。**只代表暖快取時的查詢效能**，不排除冷快取或磁碟 I/O 等待 |
| 閒置後第一個請求（直接打 127.0.0.1:8000） | `/health` 2.54 s、搜尋 2.20 s；之後 0.002～0.06 s。當時 API 約 22.7 MiB 在記憶體、**73.3 MiB 在 swap** |
| 並行 100 次、10 並行 | 全部 200、沒有 503；但偶發整批停頓：一次經 HTTPS p95 16.2 s，一次直接打 API 最慢 6 個 ≈ 8.85 s（幾乎同時完成）；其他三輪（含 300 次）都沒有重現，最慢 0.08～0.96 s |

判斷：

- **閒置後記憶體換頁延遲**（不是程式冷啟動）：閒置時系統把 API 的記憶體換到 swap，下一個請求要從 pd-standard 讀回。
  與 swap 高度相關，以 `MemorySwapMax=0` 處理。
- **偶發 8～16 秒停頓：根因未確認。** 直接打 API 也發生，所以不是 DNS、TLS、Caddy；沒有 503，**目前沒有證據**顯示是連線池耗盡，
  但連線池的 `timeout=5s` 只限制「取得連線」的等待，不限制整個請求，所以不能完全排除資料庫或連線池等待；
  另一次壓測期間 `maj_flt` 沒有增加，也不能直接認定是 swap。以 `diag-api-latency.sh` 在停頓當下收集指標。
- pd-standard 約 0.75 IOPS／GB（30 GB ≈ 22 IOPS）是估算的基準效能，不是實際讀取速度的硬上限。

#### 修改：API 服務不使用 swap

unit 檔加 `MemorySwapMax=0`：只限制這個服務，PostgreSQL、Caddy、擷取、4C 仍可使用 swap。
**不關閉整台 VM 的 swap、不改全域 `vm.swappiness`、不調整 PostgreSQL 設定。**
代價：記憶體不足時 API 無法靠 swap 緩衝；available 422 MB 是目前工作負載的觀測值，加入 LINE Bot、LLM 後要再量。

【VM】S-1. 修改前記錄（唯讀）：

```bash
systemctl show youbike-api -p MemoryCurrent -p MemorySwapCurrent -p MemorySwapMax
free -m
cat /sys/fs/cgroup/system.slice/youbike-api.service/memory.events
```

`MemorySwapMax=infinity`（目前沒有限制）；`memory.events` 的 `high`、`max`、`oom`、`oom_kill` 記下來，之後比對有沒有增加。

【VM】S-2. 更新程式、安裝 unit 檔並重啟：

```bash
sudo git -C /opt/youbike-api pull --ff-only
sudo git -C /opt/youbike-api log --oneline -1
sudo install -m 644 -o root -g root /opt/youbike-api/deploy/youbike-api.service /etc/systemd/system/youbike-api.service
sudo systemd-analyze verify /etc/systemd/system/youbike-api.service
sudo systemctl daemon-reload
sudo systemctl restart youbike-api
sleep 5
systemctl is-active youbike-api
systemctl show youbike-api -p MemorySwapMax -p MemoryCurrent -p MemorySwapCurrent
curl -s http://127.0.0.1:8000/health; echo
curl -s http://127.0.0.1:8000/ready; echo
```

預期：`verify` 沒有輸出；`active`；**`MemorySwapMax=0`、`MemorySwapCurrent=0`**（重啟後舊的 swap 用量歸零）；`{"status":"ok"}`、`{"status":"ready"}`。
這次 `src/` 沒有變更，不需要 `pip install` 與 `compileall`。

【本機 PowerShell】S-3. 對外行為不變：

```powershell
curl.exe -s -i https://youbike-data-mvp.duckdns.org/health
curl.exe -s -i "https://youbike-data-mvp.duckdns.org/stations?q=%E8%87%BA%E5%A4%A7&limit=3"
curl.exe -s -i "https://youbike-data-mvp.duckdns.org/stations/nearby?lat=25.0330&lng=121.5654&radius_m=500&limit=3"
curl.exe -s -i https://youbike-data-mvp.duckdns.org/stations/500101001
curl.exe -s -i -X POST https://youbike-data-mvp.duckdns.org/line/webhook -H "X-Line-Signature: x" -d "{}"
```

預期：前四個 200、沒有 `Via`、`Server`；webhook 503（金鑰未設定，fail closed）。

**回滾**（恢復可使用 swap）：

```bash
sudo git -C /opt/youbike-api show 60dcdc2:deploy/youbike-api.service > /tmp/youbike-api.service.60dcdc2
sudo install -m 644 -o root -g root /tmp/youbike-api.service.60dcdc2 /etc/systemd/system/youbike-api.service
sudo systemctl daemon-reload
sudo systemctl restart youbike-api
systemctl show youbike-api -p MemorySwapMax
```

最後一行應為 `MemorySwapMax=infinity`。

#### 診斷與重新驗收

兩個臨時腳本（唯讀，不安裝、不常駐、不需要第三方套件），用法寫在檔案開頭：

- `deploy/diag-api-latency.sh [秒數] [探測間隔]`：每 5 秒探測一次 API（狀態碼、TTFB、總時間、curl 結束代碼），
  同時記錄 `vmstat`、CPU／I/O／記憶體 PSI、API cgroup 的 `memory.stat`（major page fault）、`memory.events`、`cpu.stat`、`io.stat`，
  以及擷取、4C 的實際開始與結束時間。結果在 `/tmp/youbike-diag-<UTC 時間>/`（只有 root 能讀）。
- `deploy/load-test.sh <local|https> [請求數] [並行數] [align-4c]`：100 次、10 並行，輸出各狀態碼次數與
  min／p50／p95／p99／max；`align-4c` 會等到 4C 執行的那一分鐘才開始，讓壓測和 4C 重疊。

【VM】D-1. 背景診斷 15 分鐘（涵蓋 3 次 4C；SSH 斷線也會繼續）：

```bash
sudo nohup bash /opt/youbike-api/deploy/diag-api-latency.sh 900 5 > /tmp/diag-run.log 2>&1 &
```

【VM】D-2. 診斷進行中，跑兩輪與 4C 重疊的壓測（每輪約等 0～5 分鐘才開始）：

```bash
bash /opt/youbike-api/deploy/load-test.sh local 100 10 align-4c
bash /opt/youbike-api/deploy/load-test.sh https 100 10 align-4c
```

【VM】D-3. 15 分鐘後看結果：

```bash
sudo cat /tmp/diag-run.log
```

再加上 `free -m`、`systemctl show youbike-api -p MemorySwapCurrent`、`memory.events` 與 S-1 比對、`sudo tail -5 /home/youbike/logs/snapshot.log`（4C 無新增失敗）。

【VM】D-4. 閒置測試（另外安排，例如隔天早上；**這段期間不要對 API 送任何請求**，包括 LINE 與壓測）：

```bash
curl -s -o /dev/null -w '%{http_code} %{time_total}\n' http://127.0.0.1:8000/health
curl -s -o /dev/null -w '%{http_code} %{time_total}\n' "http://127.0.0.1:8000/stations?q=%E8%87%BA%E5%A4%A7&limit=10"
systemctl show youbike-api -p MemoryCurrent -p MemorySwapCurrent
```

#### 結案門檻（MVP 暫定，不是正式 SLA）

| 項目 | 門檻 |
|---|---|
| localhost 暖機 p95 | ≤ 200 ms |
| HTTPS p95 | ≤ 1.5 s |
| 閒置後第一個請求（localhost） | ≤ 1 s |
| 10 並行壓測 | 全部 HTTP 200 |
| API swap（`MemorySwapCurrent`） | 0 |
| API OOM（`memory.events` 的 `oom_kill`） | 0 |
| VM available | ≥ 200 MB |
| 4C | 無新增失敗 |
| 偶發長時間停頓 | 若重現，保留診斷資料；未重現則列為已知待觀察問題，不宣稱根因已解決 |

若再次重現，先依診斷資料判斷是 CPU、I/O、swap、資料庫或其他因素，再提出下一個最小修改。
**同一個 patch 不同時調整 Nice、IOWeight、swappiness 或 worker 數量。**
不做：升級 VM 或磁碟、增加 uvicorn worker、擴大連線池、加 Redis、加索引、以定時請求永久暖機、導入完整監控平台。

### 更新程式（API）

**原則（2026-12-01 起，A3 實際使用的做法）**：鎖定完整 commit SHA、事前備份、`fast-forward` 合併、不升級 pip、
比對套件差異、重新啟動後輪詢 `/health`、附回滾步驟。只更新 API；擷取與 4C 另見〈更新程式（擷取與 4C）〉。
`api.env` 不在這個步驟修改（見〈LINE Bot〉的〈`api.env`〉）。

#### U-1. 部署（會修改系統）

在 VM 的 SSH 視窗貼上（只改第 2 行 `T=` 後面的 SHA，其餘照貼）：

```bash
sudo bash -euo pipefail -c '
T=<目標 commit 的完整 40 碼 SHA>
A=/opt/youbike-api
BK=/root/yb-deploy-backup/$(date +%Y%m%d-%H%M%S)
step() { echo "== $*"; }
perm_check() {
  local bad
  bad=$(find "$A" ! -type l \( ! -user root -o -perm /022 \) -print -quit)
  [ -z "$bad" ] || { echo "ERROR: $A 內有非 root 擁有或他人可寫的檔案：$bad"; exit 1; }
}
step "1/7 前置檢查"
[[ $T =~ ^[0-9a-f]{40}$ ]] || { echo "ERROR: T 必須是完整 40 碼小寫 SHA"; exit 1; }
[ "$(stat -c "%a %U:%G" /etc/youbike/api.env)" = "600 root:root" ] || { echo "ERROR: api.env 權限不是 600 root:root"; exit 1; }
OLD=$(git -C "$A" rev-parse HEAD)
[ -z "$(git -C "$A" status --porcelain --untracked-files=no)" ] || { echo "ERROR: $A 有未提交的修改"; exit 1; }
perm_check
echo "目前版本 $OLD → 目標 $T"
step "2/7 備份（$BK）"
install -d -m 700 -o root -g root "$BK"
( umask 077   # 只限備份檔；不可設在整支腳本，否則 pip、compileall 產生的檔案 youbike_api 讀不到
  printf "%s\n" "$OLD" > "$BK/old-commit"
  "$A/.venv/bin/pip" --disable-pip-version-check freeze > "$BK/pip-freeze-before.txt"
  cp -p -- /etc/youbike/api.env "$BK/api.env" )
step "3/7 取得並確認目標 commit"
git -C "$A" fetch --quiet origin main
R=$(git -C "$A" rev-parse origin/main)
[ "$R" = "$T" ] || { echo "ERROR: origin/main 是 $R，不是目標 $T"; exit 1; }
git -C "$A" merge --ff-only --quiet "$T"
[ "$(git -C "$A" rev-parse HEAD)" = "$T" ] || { echo "ERROR: 更新後 HEAD 不是目標"; exit 1; }
step "4/7 安裝相依套件（不升級 pip）"
"$A/.venv/bin/pip" --disable-pip-version-check install --quiet -r "$A/requirements.txt"
( umask 077; "$A/.venv/bin/pip" --disable-pip-version-check freeze > "$BK/pip-freeze-after.txt" )
echo "套件差異（< 部署前、> 部署後；沒有輸出代表沒有變更）："
diff "$BK/pip-freeze-before.txt" "$BK/pip-freeze-after.txt" || [ $? -eq 1 ]
"$A/.venv/bin/python" -m compileall -q "$A/src"
perm_check
step "5/7 重新啟動"
systemctl restart youbike-api
step "6/7 等待 /health（每次最多 2 秒，總共最多 30 秒）"
SECONDS=0; ok=0
while [ "$SECONDS" -lt 30 ]; do
  if curl -fs --connect-timeout 1 --max-time 2 -o /dev/null http://127.0.0.1:8000/health; then ok=1; break; fi
  sleep 1
done
[ "$ok" = 1 ] || { echo "ERROR: 30 秒內 /health 沒有回 200，請依〈回滾〉處理"; exit 1; }
echo "/health 第 ${SECONDS} 秒回應"
step "7/7 完成"
echo "DEPLOY OK：$OLD → $T；備份 $BK"
'
```

- 每一步失敗都會立刻停止（`bash -euo pipefail`），並印出 `ERROR:`。第 1～3 步失敗時程式沒有被修改；
  第 4 步之後失敗，依 U-3 回滾。
- 預期：最後一行 `DEPLOY OK：<舊版> → <新版>；備份 /root/yb-deploy-backup/<時間>`。記下備份目錄名稱，回滾時要用。
- 第 1 步的檔案權限檢查：`find … ! -type l \( ! -user root -o -perm /022 \) -print -quit`。括號不可省略：
  沒有括號時 `-print` 只套用在 `-perm /022` 那一側，非 root 擁有的檔案會符合條件卻不會被印出，檢查永遠通過。
  `! -type l` 排除 venv 內的符號連結（權限固定顯示 777）。
- 「套件差異」沒有輸出代表沒有變更；有差異時確認只有這次預期的套件。
- 備份目錄 700、裡面的檔案 600（含 `api.env` 的副本）。只有寫備份的子 shell 設 `umask 077`：
  不可設在整支腳本，否則 `pip`、`compileall` 新產生的檔案 `youbike_api` 讀不到。
- `/health` 輪詢：uvicorn 實測第 5 秒前後可回應；每次最多等 2 秒、總共最多 30 秒。

#### U-2. 部署後驗收（唯讀）

只改第 2 行 `T=`（與 U-1 相同的 SHA）：

```bash
sudo bash -uo pipefail -c '
T=<剛部署的完整 40 碼 SHA>
pass=0; fail=0; err=0
ok()   { pass=$((pass+1)); echo "PASS  $1"; }
bad()  { fail=$((fail+1)); echo "FAIL  $1"; }
oops() { err=$((err+1));  echo "ERROR $1"; }
check_eq() {   # check_eq 名稱 實際值 預期值（實際值為 ERROR 時記為 ERROR）
  if [ "$2" = ERROR ] || [ -z "$2" ]; then oops "$1：無法取得"; elif [ "$2" = "$3" ]; then ok "$1＝$3"; else bad "$1：$2（預期 $3）"; fi
}
http_code() {   # 連線失敗時 curl 會先印 000 再回非 0：一律改成 ERROR
  local c
  c=$(curl -s -o /dev/null -w "%{http_code}" --connect-timeout 1 --max-time 3 "$@") || c=ERROR
  [[ $c =~ ^[1-5][0-9][0-9]$ ]] || c=ERROR
  printf "%s" "$c"
}
H=$(git -C /opt/youbike-api rev-parse HEAD 2>/dev/null || echo ERROR)
check_eq "版本" "$H" "$T"
check_eq "服務狀態" "$(systemctl is-active youbike-api 2>/dev/null || true)" active
N=$(systemctl show -p NRestarts --value youbike-api 2>/dev/null || echo ERROR)
[[ $N =~ ^[0-9]+$ ]] || N=ERROR
check_eq "自動重啟次數" "$N" 0
check_eq "/health" "$(http_code http://127.0.0.1:8000/health)" 200
check_eq "/ready" "$(http_code http://127.0.0.1:8000/ready)" 200
check_eq "未簽章 webhook（400＝金鑰與 Redis 設定已載入；503＝缺設定）" \
  "$(http_code -X POST -H "Content-Type: application/json" -H "X-Line-Signature: invalid" --data "{}" http://127.0.0.1:8000/line/webhook)" 400
# 本次啟動以來的日誌（只計數，不印出內容）
INV=$(systemctl show -p InvocationID --value youbike-api 2>/dev/null || true)
J=""
if [[ $INV =~ ^[0-9a-f]{32}$ ]] && J=$(journalctl --no-pager -o cat "_SYSTEMD_INVOCATION_ID=$INV" 2>/dev/null) && [ -n "$J" ]; then
  for pat in "Traceback" "^(ERROR|CRITICAL)[: ]" "將一律回 503"; do
    c=$(printf "%s\n" "$J" | grep -cE -- "$pat"); rc=$?
    if [ "$rc" -le 1 ] && [[ $c =~ ^[0-9]+$ ]]; then check_eq "日誌中「$pat」行數" "$c" 0; else oops "日誌比對 $pat"; fi
  done
  # 秘密值不在日誌：樣本來自 api.env 的值與 Redis 密碼檔，只放在 600 暫存檔，不進命令列
  P=$(umask 077; mktemp)
  if { grep -v "^LLM_DAILY_" /etc/youbike/api.env | cut -d= -f2-; cat /etc/youbike/redis-api.pass /etc/youbike/redis-admin.pass; } 2>/dev/null | grep -v "^$" > "$P" \
     && [ "$(wc -l < "$P")" -ge 7 ]; then
    c=$(printf "%s\n" "$J" | grep -cF -f "$P"); rc=$?
    if [ "$rc" -le 1 ] && [[ $c =~ ^[0-9]+$ ]]; then check_eq "日誌中出現秘密值的行數（樣本 $(wc -l < "$P") 筆）" "$c" 0; else oops "秘密值比對"; fi
  else
    oops "秘密值樣本不足（預期至少 7 筆：api.env 5 個金鑰值＋2 個 Redis 密碼）"
  fi
  rm -f -- "$P"
else
  oops "讀不到本次啟動的日誌（InvocationID=${INV:-空}）"
fi
echo "PASS $pass／FAIL $fail／ERROR $err"
[ "$fail" -eq 0 ] && [ "$err" -eq 0 ]
'
```

- 結果分 PASS／FAIL／ERROR，最後一行是統計；FAIL 或 ERROR 不為 0 時結束代碼非 0。ERROR 代表檢查本身沒有做成（例如讀不到日誌），**不可視為通過**。
- 只輸出項目名稱、狀態碼與行數，不印出任何日誌內容或秘密值（輸出可以直接貼給 AI）。
- 「未簽章 webhook」回 400 代表 LINE 金鑰、HMAC 金鑰、Redis 設定都已載入（先檢查設定、再檢查簽章）；
  **不代表已連上 Redis**（建立用戶端時不連線）。是否連得上以手機實測確認（傳「說明」應有回覆）。
- 秘密值比對：樣本取自 `api.env` 的值與兩個 Redis 密碼檔，寫進 600 的暫存檔後以 `grep -F -f` 比對，不放進命令列，比對完立即刪除；空白行會先濾掉（空的 pattern 會比對到每一行，造成誤判）。
  `LLM_DAILY_*` 是額度數字、不是秘密，不列入樣本：值只有 1～2 碼，會比對到程序編號等無關數字（2026-12-21 曾因此誤報 FAIL）。

#### U-3. 回滾這次更新

只在 U-1 之後確認有問題時執行。只改第 2 行 `BK=` 後面的備份目錄名稱（U-1 最後一行印出的那個）：

```bash
sudo bash -euo pipefail -c '
BK=/root/yb-deploy-backup/<部署時印出的備份目錄名稱>
A=/opt/youbike-api
OLD=$(< "$BK/old-commit")
[[ $OLD =~ ^[0-9a-f]{40}$ ]] || { echo "ERROR: old-commit 內容不是完整 SHA"; exit 1; }
echo "== 1/4 程式回到 $OLD"
git -C "$A" reset --hard --quiet "$OLD"
echo "== 2/4 套件回到部署前"
if diff -q "$BK/pip-freeze-before.txt" "$BK/pip-freeze-after.txt" >/dev/null; then
  echo "部署時沒有套件變更"
else
  "$A/.venv/bin/pip" --disable-pip-version-check install --quiet -r "$BK/pip-freeze-before.txt"
  ADDED=$(comm -13 <(cut -d= -f1 "$BK/pip-freeze-before.txt" | sort) <(cut -d= -f1 "$BK/pip-freeze-after.txt" | sort))
  if [ -n "$ADDED" ]; then
    echo "移除部署時新增的套件：$(echo $ADDED)"
    # shellcheck disable=SC2086
    "$A/.venv/bin/pip" --disable-pip-version-check uninstall --quiet -y $ADDED
  fi
  ( umask 077; "$A/.venv/bin/pip" --disable-pip-version-check freeze > "$BK/pip-freeze-rollback.txt" )
  diff -q "$BK/pip-freeze-before.txt" "$BK/pip-freeze-rollback.txt" >/dev/null || { echo "ERROR: 套件仍與部署前不同，請比對 $BK/pip-freeze-*.txt"; exit 1; }
fi
"$A/.venv/bin/python" -m compileall -q "$A/src"
cmp -s /etc/youbike/api.env "$BK/api.env" || echo "注意：api.env 與部署前不同（部署腳本不改 api.env）。需要還原時依〈api.env〉的復原步驟"
echo "== 3/4 重新啟動"
systemctl restart youbike-api
echo "== 4/4 等待 /health"
SECONDS=0; ok=0
while [ "$SECONDS" -lt 30 ]; do
  if curl -fs --connect-timeout 1 --max-time 2 -o /dev/null http://127.0.0.1:8000/health; then ok=1; break; fi
  sleep 1
done
[ "$ok" = 1 ] || { echo "ERROR: 30 秒內 /health 沒有回 200"; exit 1; }
echo "ROLLBACK OK：目前 $(git -C "$A" rev-parse HEAD)（/health 第 ${SECONDS} 秒回應）"
'
```

- 程式回到部署前的 commit；套件以部署前的 `pip freeze` 重新安裝，並移除部署時新增的套件，最後比對套件清單與部署前相同。
- `api.env` 不自動還原（部署不改它）；與備份不同時只印出提醒。
- 預期最後一行 `ROLLBACK OK：目前 <舊版>`。
- 備份目錄保留到下一次封板後再刪：`sudo rm -r -- /root/yb-deploy-backup/<時間>`。

unit 檔有變更時需重新 `install`＋`daemon-reload`＋`restart`；
Caddyfile 有變更時照 A-7（先 validate repo 內的檔案，再覆蓋、validate、reload）。

### 回滾

依安裝的相反順序；只做到哪一步，就從那一步往回做。

```bash
# Caddy：還原 D1-b 的設定
sudo install -m 644 -o root -g root /etc/caddy/Caddyfile.bak-d1b /etc/caddy/Caddyfile
sudo caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
sudo systemctl reload caddy

# 服務
sudo systemctl disable --now youbike-api
sudo rm /etc/systemd/system/youbike-api.service
sudo systemctl daemon-reload

# 資料庫角色（先收回權限再刪除）
sudo -u postgres psql -d youbike -v ON_ERROR_STOP=1 -c "DROP OWNED BY youbike_api" -c "DROP ROLE youbike_api"

# 程式與使用者
sudo rm -rf /opt/youbike-api
sudo userdel youbike_api
```

回滾不影響擷取（cron）與 4C：兩者以 `youbike` 身分從 `/home/youbike` 執行，與本節無關。

### 已知限制

- `youbike_api` 仍可連到預設的 `postgres` 資料庫（PostgreSQL 預設開放 `CONNECT` 給所有角色），但沒有任何資料表權限；不修改，避免影響其他角色。
- `youbike_api` 可以建立暫存資料表（PostgreSQL 預設開放 `TEMP` 給所有角色；`api-db-role-check.sql` 的 `info:database_temp`）。
  暫存表只在該連線內存在，不影響正式資料；收回需改 PUBLIC 權限，會波及其他角色，不修改。
- 之後新增的資料表（migration `002` 起）不會自動授權；API 需要時在對應的 patch 加 `GRANT`。

---

## LINE Bot：`api.env`、Redis、事件日誌（LINE-2b～B1a）

依《設定版 v1.4》8.5、LINE-2 設計（`claude/youbike-notes-2026-11-29-line2-design.md`）與 2026-12-01 的實際部署（交接 v3.1 第二節）。
**本節所有步驟都不把秘密值放進命令列參數、不印到螢幕、不寫進日誌**：
值只經由檔案、`read -s`（不回顯的輸入）或 bash 變數與內建指令（`printf`、`$(< 檔案)`）傳遞；
`sudo bash -c '…'` 的腳本文字會記進 sudo 日誌，所以腳本裡只放檔案路徑與變數名稱，不放任何真實值。

### `api.env`

#### 變數一覽

API 服務（`youbike-api.service`）實際讀取的環境變數。依 `src/` 的 `os.environ`／`environ.get` 與 unit 檔盤點（2026-12-01，`3f3ebeb`）：

| 變數 | 設定位置 | 必填 | 格式 | 缺少或格式錯誤時 |
|---|---|---|---|---|
| `YOUBIKE_DATABASE_URL` | unit 檔 `Environment=`（**不放 `api.env`**） | 是 | `postgresql:///youbike`（Unix socket＋peer 驗證，沒有密碼） | `create_production_app()` 丟 `MissingConfigError`，API 不會啟動 |
| `LINE_CHANNEL_SECRET` | `api.env` | LINE Bot 需要 | LINE Developers 後台 Basic settings 的 Channel secret | 啟動時一筆 WARNING；`/line/webhook` 一律 503（不讀 body、不驗簽章）。REST API 照常 |
| `LINE_CHANNEL_ACCESS_TOKEN` | `api.env` | LINE Bot 需要 | Messaging API 的 Channel access token（long-lived） | 同上（兩把金鑰缺一個就 503） |
| `YOUBIKE_USER_HMAC_KEY` | `api.env` | LINE Bot 需要 | 十六進位、偶數長度、至少 64 字元（32 bytes） | 啟動時一筆 WARNING（不印金鑰）；`/line/webhook` 一律 503 |
| `YOUBIKE_REDIS_URL` | `api.env` | LINE Bot 需要 | `unix://ybapi:<redis-api.pass 的內容>@/run/redis/redis-server.sock?db=0`；只接受 `unix://`，query 只允許 `db` | 未設定或格式錯誤：啟動時一筆 WARNING（不印連線字串），`/line/webhook` 一律 503，檢查在簽章之前。設定正確但 Redis 停止：訊息事件 fail-closed，回「系統暫時無法處理」、不查詢 |
| `PYTHONUNBUFFERED`、`PYTHONDONTWRITEBYTECODE` | unit 檔 | — | `1` | 不是秘密；不放 `api.env` |

- `YOUBIKE_DATA_DIR` 只有擷取（`collect.py`、`check_health.py`）使用，寫在 `crontab.txt`，與 API 無關。
- **`YOUBIKE_DATABASE_URL` 不可放進 `api.env`**：systemd 的 `EnvironmentFile=` 會覆蓋 `Environment=` 的同名設定，
  放了會蓋掉 unit 檔的 peer 驗證設定。下方的更新腳本會拒絕這個變數。
- 只有 `YOUBIKE_DATABASE_URL` 缺少會讓 API 起不來；其餘缺少時只關閉 LINE webhook（fail closed），REST API 照常。
- 日誌用的使用者代碼（`user=<16 碼>`）由 `LINE_CHANNEL_SECRET` 衍生，與 `YOUBIKE_USER_HMAC_KEY` 無關；換 channel secret 只會讓日誌代碼改變。

#### 檔案規則

- `/etc/youbike/api.env`：**600 root:root**。systemd 以 root 讀取後再切換成 `youbike_api` 執行，服務本身不需要讀這個檔案。
  值會出現在服務程序的環境變數中（`/proc/<pid>/environ`，只有 root 與 `youbike_api` 本身可讀）。
- 格式：每行 `變數=值`，不加引號、不加 `export`。值只用英數字與 `+/=._:@?~-`（下方腳本會檢查），避免 systemd 對引號、`$`、反斜線、空白的特殊解析。
- 暫存檔與備份檔放在同一個目錄（`/etc/youbike/`），權限一律 600 root:root：
  同目錄代表同一個檔案系統，`mv` 是原子替換（服務讀到的不是舊檔就是新檔，不會讀到寫一半的檔案）。
- 備份檔 `api.env.bak-<時間>-XXXX` 含所有秘密值，確認新設定正常後刪除：`sudo rm -- /etc/youbike/api.env.bak-<時間>-XXXX`（先 `sudo ls -l /etc/youbike/` 看檔名，只列檔名不看內容）。
- 不要用 `sudo nano`／`vi` 直接編輯（VM 也沒有安裝編輯器）、不要用 `echo 值 >> api.env`（值會進 shell history 與 sudo 日誌）、不要 `cat` 這個檔案。

#### 第一次建立空檔案

```bash
sudo bash -euo pipefail -c '
[ -d /etc/youbike ] || install -d -m 700 -o root -g root /etc/youbike
[ -e /etc/youbike/api.env ] || install -m 600 -o root -g root /dev/null /etc/youbike/api.env
stat -c "%a %U:%G %n" /etc/youbike /etc/youbike/api.env
'
```

預期 `api.env` 一行顯示 `600 root:root`（目錄若是更早建立的，權限照原樣顯示即可）。

#### 新增或更新一個變數（原子更新）

只改前兩行：`KEY=` 填變數名稱；`MODE=` 填下列其中一種，其餘照貼。

| MODE | 用途 | 值從哪裡來 |
|---|---|---|
| `prompt` | LINE 兩把金鑰；VM 重建時還原 HMAC 金鑰 | 執行後出現「輸入 … 的值（不會顯示）」，貼上值再按 Enter。畫面不顯示、不進 shell history |
| `redis` | `YOUBIKE_REDIS_URL` | 由 `/etc/youbike/redis-api.pass` 組出連線字串（R-3 產生的密碼檔） |
| `new-hmac` | **只用於第一次**建立 `YOUBIKE_USER_HMAC_KEY` | VM 內以 `secrets.token_hex(32)` 產生；檔案裡已經有這個變數時拒絕執行 |

```bash
sudo bash -euo pipefail -c '
KEY=<變數名稱>        # 例如 LINE_CHANNEL_SECRET
MODE=<prompt>         # prompt｜redis｜new-hmac（見下方說明）
F=/etc/youbike/api.env
umask 077
[[ $KEY =~ ^[A-Z][A-Z0-9_]*$ ]] || { echo "ERROR: KEY 格式不對"; exit 1; }
[ "$KEY" != YOUBIKE_DATABASE_URL ] || { echo "ERROR: 資料庫連線寫在 unit 檔，不放 api.env"; exit 1; }
[ "$(stat -c "%a %U:%G %F" -- "$F")" = "600 root:root regular file" ] || { echo "ERROR: $F 不是 600 root:root 的一般檔案"; exit 1; }
N=$(grep -c -- "^${KEY}=" "$F" || [ $? -eq 1 ])
case "$MODE" in
  prompt)
    IFS= read -rs -p "輸入 $KEY 的值（不會顯示，按 Enter 結束）：" V; echo ;;
  redis)
    [ "$KEY" = YOUBIKE_REDIS_URL ] || { echo "ERROR: MODE=redis 只用於 YOUBIKE_REDIS_URL"; exit 1; }
    P=$(< /etc/youbike/redis-api.pass)
    [[ $P =~ ^[0-9a-f]{64}$ ]] || { echo "ERROR: redis-api.pass 格式不對"; exit 1; }
    V="unix://ybapi:${P}@/run/redis/redis-server.sock?db=0" ;;
  new-hmac)
    [ "$KEY" = YOUBIKE_USER_HMAC_KEY ] || { echo "ERROR: MODE=new-hmac 只用於 YOUBIKE_USER_HMAC_KEY"; exit 1; }
    [ "$N" = 0 ] || { echo "ERROR: 已有 HMAC 金鑰，不可重新產生（見〈HMAC 金鑰的備份與還原〉）"; exit 1; }
    V=$(python3 -c "import secrets; print(secrets.token_hex(32))") ;;
  *) echo "ERROR: MODE 只能是 prompt、redis、new-hmac"; exit 1 ;;
esac
[ -n "$V" ] || { echo "ERROR: 值是空的"; exit 1; }
[[ $V =~ ^[A-Za-z0-9+/=._:@?~-]+$ ]] || { echo "ERROR: 值含有不支援的字元（空白、引號、\$、反斜線等）"; exit 1; }
if [ "$KEY" = YOUBIKE_USER_HMAC_KEY ]; then
  [[ $V =~ ^([0-9a-fA-F]{2}){32,}$ ]] || { echo "ERROR: HMAC 金鑰須為偶數長度、至少 64 個十六進位字元"; exit 1; }
fi
B=$(mktemp -- "$F.bak-$(date +%Y%m%d-%H%M%S)-XXXX")   # 不重複的檔名；同一秒內多次更新也不會覆蓋
cp -p -- "$F" "$B"
T=$(mktemp -- "$F.tmp.XXXXXX")
trap "rm -f -- \"\$T\"" EXIT
{ grep -v -- "^${KEY}=" "$F" || [ $? -eq 1 ]; } > "$T"
printf "%s=%s\n" "$KEY" "$V" >> "$T"
[ "$(grep -c -- "^${KEY}=" "$T")" = 1 ] || { echo "ERROR: 暫存檔中 $KEY 不是剛好一行"; exit 1; }
chown root:root -- "$T"; chmod 600 -- "$T"
mv -f -- "$T" "$F"
echo "OK: $KEY 已更新（原本 $N 行 → 1 行）；備份 $B"
stat -c "%a %U:%G %n" -- "$F" "$B"
'
```

- 預期：`OK: <變數> 已更新（原本 N 行 → 1 行）；備份 …`，接著兩行都是 `600 root:root`。只印變數名稱，不印值。
- 腳本先備份、在同目錄寫暫存檔、確認該變數剛好一行，才以 `mv` 原子替換；中途任何一步失敗，暫存檔會被刪除、原檔不變。
- 修改後要重新啟動服務才會生效，接著跑〈更新程式（API）〉的 U-2 驗收（`T=` 填目前的版本：`sudo git -C /opt/youbike-api rev-parse HEAD`）：

  ```bash
  sudo systemctl restart youbike-api
  ```

**更新失敗或新設定有問題時的復原**（只改備份檔名，用 `sudo ls -l /etc/youbike/` 查）：

```bash
sudo install -m 600 -o root -g root /etc/youbike/api.env.bak-<時間>-XXXX /etc/youbike/api.env
sudo systemctl restart youbike-api
```

`install -m 600 -o root -g root` 以複製方式還原並強制設定權限；備份檔本身保留，確認恢復正常後再刪。

#### HMAC 金鑰的備份與還原

`YOUBIKE_USER_HMAC_KEY` 決定資料庫裡每位使用者的代碼（`user_hash`，用於事件紀錄、每日額度與限流）。
**VM 重建或搬移時必須還原同一把金鑰，不可重新產生**：換金鑰後同一位使用者會得到不同代碼，
當天的額度與限流計數等於歸零、舊事件紀錄無法再對應到同一人（冪等不受影響，因為它以 webhookEventId 判斷）。
LINE 兩把金鑰可以隨時從 LINE 後台重新取得；Redis 密碼可以重新產生（見 R-9），只有 HMAC 金鑰必須備份。

備份（建立金鑰後做一次）：

1. 在 VM 把這一行存成只有自己可讀的檔案（不經過螢幕；`umask 077` 讓新檔是 600）：

   ```bash
   (umask 077; sudo grep -- "^YOUBIKE_USER_HMAC_KEY=" /etc/youbike/api.env > ~/yb-hmac.backup)
   wc -c ~/yb-hmac.backup
   ```

   預期約 `87 /home/<帳號>/yb-hmac.backup`（變數名稱 21 字元＋`=`＋64 字元＋換行）。

2. 在 Cloud Shell 下載（只改 `<帳號>`）：`gcloud compute scp --tunnel-through-iap --zone us-west1-b youbike-vm:/home/<帳號>/yb-hmac.backup .`，
   再用 Cloud Shell 的「下載檔案」存到本機，**匯入密碼管理器後刪除本機與 Cloud Shell 的檔案**。不要貼進聊天、文件或 AI。
3. 刪除 VM 上的暫存檔：`shred -u ~/yb-hmac.backup`（Cloud Shell 上同樣執行 `shred -u yb-hmac.backup`）。

還原（新 VM）：先照〈第一次建立空檔案〉，再用上方的更新腳本，`KEY=YOUBIKE_USER_HMAC_KEY`、`MODE=prompt`，
提示出現時從密碼管理器貼上 `=` 後面的 64 個字元。

### Redis（LINE-2c 限流）

#### 設計

| 項目 | 設定 |
|---|---|
| 套件 | Ubuntu 24.04 `redis-server`（2026-12-01 安裝 `5:7.0.15-1ubuntu0.24.04.5`，來自 `noble-security`） |
| 設定方式 | `/etc/redis/youbike.conf`（640 root:redis），以 `include` 接在 `/etc/redis/redis.conf` **最後一行**（後面的設定會覆蓋前面的）；原檔備份 `redis.conf.orig` |
| 網路 | `port 0`、`tls-port 0`（不聽任何 TCP）；只有 Unix socket `/run/redis/redis-server.sock`，`unixsocketperm 770`（redis:redis） |
| 持久化 | `save ""`、`appendonly no`：只放 120 秒就過期的限流計數，重啟後歸零是預期行為 |
| 記憶體 | `maxmemory 16mb`、`noeviction`（寫滿時回錯誤 → 限流 fail-closed，不會默默丟掉計數）；systemd `MemoryMax=64M`、`MemorySwapMax=0` |
| ACL | `default` 停用。`ybapi`（API 使用）：只能對 `yb:rl:*` 執行 `INCRBY`、`EXPIRE`、`MULTI`、`EXEC`、`PING`（redis-py 的 `incr()` 送出的是 `INCRBY`，只允許 `INCR` 會讓限流全部失敗）。`ybadmin`（檢查與整合測試用）：唯讀指令＋`EXPIRE`＋`CONFIG GET`＋`ACL DRYRUN/LIST/WHOAMI` |
| 密碼 | `/etc/youbike/redis-api.pass`、`redis-admin.pass`（600 root:root，64 碼十六進位）；設定檔只放 SHA-256 雜湊（`#<雜湊>`），不放明碼 |
| 程序重啟 | `Restart=always`、`RestartSec=3`；Redis 停止期間 LINE 訊息事件 fail-closed，Redis 恢復後**不需要重啟 API** |
| 權限 | `youbike_api` 加入 `redis` 群組（才能開 770 的 socket）；其他使用者連 socket 會 `Permission denied` |

#### 安裝步驟

R-1～R-8 依序執行。R-3、R-4 以 root 執行並以檔案傳遞密碼。

**R-1. 安裝後立刻停止**（安裝時套件會以預設設定啟動，只聽 `127.0.0.1:6379`、沒有密碼；先停掉，改完設定才啟動）：

```bash
sudo apt-get update
sudo apt-get install -y redis-server
sudo systemctl stop redis-server
dpkg-query -W -f='${Version}\n' redis-server
```

預期版本為 `5:7.0.15-1ubuntu0.24.04.5` 或之後的安全更新版。

**R-2. 備份原始設定檔**（已經有備份時不覆蓋）：

```bash
sudo bash -euo pipefail -c '[ -e /etc/redis/redis.conf.orig ] || cp -p /etc/redis/redis.conf /etc/redis/redis.conf.orig; ls -l /etc/redis/'
```

**R-3. 產生兩組密碼**（已經存在的不覆蓋；密碼只寫進檔案）：

```bash
sudo bash -euo pipefail -c '
D=/etc/youbike
umask 077
[ -d "$D" ] || install -d -m 700 -o root -g root "$D"
for name in redis-api redis-admin; do
  f="$D/$name.pass"
  if [ -e "$f" ]; then echo "已存在，不覆蓋：$f"; continue; fi
  python3 -c "import secrets; print(secrets.token_hex(32))" > "$f"
  chown root:root "$f"; chmod 600 "$f"
  echo "已建立：$f"
done
stat -c "%a %U:%G %n" "$D"/redis-*.pass
'
```

預期兩行 `600 root:root …/redis-admin.pass`、`…/redis-api.pass`。

**R-4. 寫入 `youbike.conf` 並接到 `redis.conf` 最後一行**（可重複執行；include 不會重複加）：

```bash
sudo bash -euo pipefail -c '
D=/etc/youbike
C=/etc/redis/youbike.conf
hash_of() {
  local p
  p=$(< "$1")
  [[ $p =~ ^[0-9a-f]{64}$ ]] || { echo "ERROR: $1 格式不對" >&2; return 1; }
  printf "%s" "$p" | sha256sum | cut -d" " -f1
}
H_API=$(hash_of "$D/redis-api.pass")
H_ADMIN=$(hash_of "$D/redis-admin.pass")
[[ $H_API =~ ^[0-9a-f]{64}$ && $H_ADMIN =~ ^[0-9a-f]{64}$ ]] || { echo "ERROR: 雜湊計算失敗"; exit 1; }
T=$(mktemp -- "$C.tmp.XXXXXX")
trap "rm -f -- \"\$T\"" EXIT
cat > "$T" <<EOF
# YouBike（LINE-2c 限流）：只用 Unix socket、不持久化、ACL 最小權限。由 deploy/README.md〈Redis〉產生。
port 0
tls-port 0
unixsocket /run/redis/redis-server.sock
unixsocketperm 770
save ""
appendonly no
maxmemory 16mb
maxmemory-policy noeviction
user default reset
user ybapi reset on #$H_API resetchannels ~yb:rl:* -@all +incrby +expire +multi +exec +ping
user ybadmin reset on #$H_ADMIN resetchannels ~* -@all +ping +info +get +ttl +expire +config|get +acl|dryrun +acl|list +acl|whoami
EOF
chown root:redis -- "$T"; chmod 640 -- "$T"
mv -f -- "$T" "$C"
grep -qxF "include $C" /etc/redis/redis.conf || printf "\ninclude %s\n" "$C" >> /etc/redis/redis.conf
[ "$(tail -n 1 /etc/redis/redis.conf)" = "include $C" ] || { echo "ERROR: include 不是 redis.conf 的最後一行（後面的設定會蓋掉 youbike.conf）"; exit 1; }
stat -c "%a %U:%G %n" "$C"
echo "OK：$C 已寫入（只含密碼的 SHA-256）"
'
```

預期 `640 root:redis /etc/redis/youbike.conf` 與 `OK：…`。設定檔內的 `#<雜湊>` 是 `printf "%s" 密碼 | sha256sum` 的結果，密碼經由管線傳給 `sha256sum`，不出現在命令列。

**R-5. systemd 限制與自動重啟**：

```bash
sudo bash -euo pipefail -c '
install -d -m 755 -o root -g root /etc/systemd/system/redis-server.service.d
printf "[Service]\nMemoryMax=64M\nMemorySwapMax=0\nRestart=always\nRestartSec=3\n" > /etc/systemd/system/redis-server.service.d/youbike.conf
chmod 644 /etc/systemd/system/redis-server.service.d/youbike.conf
systemctl daemon-reload
systemctl show -p MemoryMax -p MemorySwapMax -p Restart -p RestartUSec redis-server
'
```

預期 `MemoryMax=67108864`、`MemorySwapMax=0`、`Restart=always`、`RestartUSec=3s`。

**R-6. 讓 API 使用者能開 socket**：

```bash
sudo usermod -aG redis youbike_api
id -nG youbike_api
```

預期輸出包含 `redis`。執行中的 API 程序要重新啟動後才會帶上新群組（A3 部署時一併重啟）。

**R-7. 啟動與基本檢查**：

```bash
sudo systemctl enable --now redis-server
systemctl is-active redis-server
sudo bash -euo pipefail -c 'L=$(ss -ltnpH); echo "TCP 監聽總數 $(printf "%s\n" "$L" | grep -c .)；其中 redis $(printf "%s\n" "$L" | grep -c redis || true)"'
sudo stat -c '%a %U:%G' /run/redis/redis-server.sock
```

預期依序為 `active`、`TCP 監聽總數 N；其中 redis 0`（N 至少 3：sshd、Caddy 的 80／443；總數是 0 代表 `ss` 沒讀到資料，不能當成通過）、`770 redis:redis`。
`ss` 失敗時整段以錯誤結束，不會印出 0。

**R-8. 設定檢視（人工比對）**：

```bash
sudo bash -euo pipefail -c '
set -f   # 避免 KEYS * 的 * 被展開成檔名
export REDISCLI_AUTH="$(< /etc/youbike/redis-admin.pass)"
r() { redis-cli --no-auth-warning --user ybadmin -s /run/redis/redis-server.sock "$@"; }
for k in port tls-port unixsocketperm maxmemory maxmemory-policy save appendonly; do
  printf "%-17s %s\n" "$k" "$(r CONFIG GET "$k" | tail -n 1)"
done
r ACL LIST | cut -d" " -f1-3
for c in "INCRBY yb:rl:x 1" "EXPIRE yb:rl:x 60" "GET yb:rl:x" "SET yb:rl:x 1" "DEL yb:rl:x" "KEYS *" "FLUSHALL" "CONFIG SET maxmemory 0" "INCRBY other:x 1"; do
  printf "ybapi %-24s → %s\n" "$c" "$(r ACL DRYRUN ybapi $c)"
done
'
```

預期：`port 0`、`tls-port 0`、`unixsocketperm 770`、`maxmemory 16777216`、`maxmemory-policy noeviction`、`save` 空白、`appendonly no`；
`user default off`、`user ybadmin on`、`user ybapi on`（只顯示前 3 欄，不顯示雜湊）；
`ybapi` 只有 `INCRBY yb:rl:x 1`、`EXPIRE yb:rl:x 60` 是 `OK`，其餘都是 `no permissions`（`INCRBY other:x 1` 是不能存取該 key）。
`set -f` 讓 `KEYS *` 的 `*` 不會被 shell 展開成目前目錄的檔名。

**R-9（選做，改過 Redis 設定或升級套件後建議做）. 以 `youbike_api` 身分跑真實 Redis 整合測試**（只改 `T=`，填 `/opt/youbike-api` 目前的版本）：

```bash
sudo bash -euo pipefail -c '
T=<目前部署的完整 40 碼 SHA>
[[ $T =~ ^[0-9a-f]{40}$ ]] || { echo "ERROR: T 必須是完整 40 碼小寫 SHA"; exit 1; }
W=$(mktemp -d /tmp/yb-redis-itest.XXXXXX)
trap "rm -rf -- \"\$W\"" EXIT
git clone --quiet https://github.com/spurs0929/youbike-data-mvp.git "$W/repo"
git -C "$W/repo" checkout --quiet "$T"
python3 -m venv "$W/venv"
"$W/venv/bin/pip" --disable-pip-version-check install --quiet "redis==8.2.0" pytest
chmod -R a+rX "$W"
S=/run/redis/redis-server.sock
API="unix://ybapi:$(< /etc/youbike/redis-api.pass)@$S?db=0"
ADMIN="unix://ybadmin:$(< /etc/youbike/redis-admin.pass)@$S?db=0"
cd "$W/repo"
YOUBIKE_TEST_REDIS_URL="$API" YOUBIKE_TEST_REDIS_ADMIN_URL="$ADMIN" \
  runuser -u youbike_api --preserve-environment -- "$W/venv/bin/python" -m pytest -q -p no:cacheprovider --noconftest tests/test_rate_limiter_redis.py
'
```

- 預期 `28 passed`。暫存目錄（clone、venv）在結束時自動刪除；不動 `/opt/youbike-api`。
- 密碼以環境變數傳給 pytest（`--preserve-environment`），不出現在命令列。

### LINE AI 查詢設定

在 `/etc/youbike/api.env`（`root:root`、權限 `600`）設定
`LLM_DAILY_GLOBAL_LIMIT=30`、`LLM_DAILY_USER_LIMIT=5`，額度以臺北日期計算。
透過遮蔽輸入寫入大寫的 `OPENAI_API_KEY`。額度或金鑰設定缺漏或無效時，
服務停用 AI 查詢，仍可使用一般站點查詢。

停用會收集區域變數的工具，包括 Sentry locals、rich `show_locals`、
stackprinter、cgitb 與 pdb post-mortem。

停止時先關閉 LLM 與背景分派器的准入，再等待正在執行的模型呼叫並啟動 client 關閉。
這些步驟與分派器共用 8 秒預算。正常情況下，分派器清空後才停止連線池借用，
並等待現有借用歸還。部署前需在 VM 實測 SIGTERM 與 `TimeoutStopSec`。
- `--noconftest`：B1a 起的 `tests/conftest.py` 會 import `app_main`（需要 FastAPI 等完整套件）；這個測試只需要 `redis`、`pytest`，不載入 conftest。
- 這個測試不執行 `FLUSHDB`、`FLUSHALL`；破壞性指令一律以 `ACL DRYRUN` 檢查。

**R-10. 接上 API**：用〈`api.env`〉的更新腳本，`KEY=YOUBIKE_REDIS_URL`、`MODE=redis`，再 `sudo systemctl restart youbike-api` 並跑 U-2 驗收。

#### 更換 Redis 密碼

依序：刪除舊的 `.pass` 檔（`sudo rm -- /etc/youbike/redis-api.pass`）→ R-3（產生新檔）→ R-4（更新雜湊）→
`sudo systemctl restart redis-server` → 〈`api.env`〉更新 `YOUBIKE_REDIS_URL`（`MODE=redis`）→ `sudo systemctl restart youbike-api` → U-2。
Redis 重啟到 API 重啟之間，LINE 訊息事件會 fail-closed（回「系統暫時無法處理」）。

#### 回滾（移除 Redis）

```bash
sudo systemctl disable --now redis-server
sudo cp -p /etc/redis/redis.conf.orig /etc/redis/redis.conf
sudo rm -- /etc/redis/youbike.conf /etc/systemd/system/redis-server.service.d/youbike.conf
sudo systemctl daemon-reload
sudo gpasswd -d youbike_api redis
```

接著用〈`api.env`〉的方式移除 `YOUBIKE_REDIS_URL`（或還原 Redis 之前的備份）並重新啟動 API：之後 `/line/webhook` 一律 503，REST API 照常。
`cp -p` 連同原檔的擁有者與權限一起還原（R-2 備份時也用 `cp -p`）。
`/etc/youbike/redis-*.pass` 視需要以 `sudo shred -u` 刪除。

### 事件日誌（B1a）

#### 格式

每個 LINE 事件在 journal 剛好一行（`journalctl -u youbike-api`）：

```
INFO line_webhook: LINE event outcome=<結果> reply=<sent|failed|none> type=<事件類型> event=<webhookEventId> user=<16 碼>
```

- `user` 是由 channel secret 衍生的 HMAC 代碼前 16 碼，不是 LINE userId；日誌不含 userId、reply token、訊息內容、座標或任何金鑰。
- `reply=failed` 或 `outcome=internal_error` 為 WARNING，其餘 INFO。
- 簽章錯誤、格式錯誤、413、503 是請求層級的問題，不寫 outcome 行（各自寫一行 WARNING）。
- 資料庫寫入失敗的診斷警告分 `record`、`mark_processing`、`finish` 三類，每類每 60 秒最多一筆並附「上一筆之後略過 N 次」（只在單一程序內計數；目前 `--workers 1`）。

outcome 值（共 15 種）：

| outcome | 意義 | 一般的 reply |
|---|---|---|
| `answered` | 查詢完成（說明、站名、站號、位置，含查無結果） | sent |
| `unsupported` | 貼圖、圖片等，回固定提示 | sent |
| `ignored` | 不需回覆的事件（加好友、封鎖等，或沒有 reply token） | none |
| `duplicate` | LINE 重送（webhookEventId 已處理過） | none |
| `no_event_id` | 沒有可用的 webhookEventId | none |
| `state_conflict` | received → processing 更新 0 列 | none |
| `store_unavailable`／`store_error` | 事件紀錄或狀態更新時資料庫無法使用／其他錯誤 | 訊息事件 sent |
| `no_user_id` | 訊息事件沒有 userId，無法限流 | none |
| `rate_limited` | 剛好超過每分鐘上限，回「訊息太頻繁」 | sent |
| `rate_limited_silent` | 已經超過上限，不回覆 | none |
| `limiter_unavailable` | Redis 無法使用（fail-closed），回「系統暫時無法處理」 | sent |
| `query_unavailable`／`query_error` | 查詢時資料庫無法使用／其他錯誤 | sent |
| `internal_error` | 非預期例外（不是回覆失敗） | none |

「一般的 reply」是 Reply API 呼叫成功時的值；呼叫失敗時任何一列都會是 `reply=failed`。

#### 統計的定義

- **`reply=sent` 代表 Reply API 呼叫成功**（LINE 平台回 2xx，SDK 正常返回），**不代表使用者已經看到或收到訊息**（手機離線、封鎖等情況 LINE 不會通知我們）。
- **outcome 是「處理結果」，不是「送達結果」**：`outcome=answered reply=failed` 代表查詢完成但 Reply API 呼叫失敗。
  計算「成功回覆」一律以 `reply=sent` 為準，不能以 `outcome=answered` 計算；故障原因看 outcome，兩者交叉看。
- 請求層級的失敗（簽章錯誤等）沒有 outcome 行，不計入事件總數。

#### 統計指令（唯讀，只輸出數字）

只改第 2 行 `SINCE=`（`today`、`-1h` 或 `"2026-12-01 09:00"`）：

```bash
sudo bash -euo pipefail -c '
SINCE="today"   # 也可以寫 "2026-12-01 09:00" 或 "-1h"
J=$(journalctl -u youbike-api --since "$SINCE" --no-pager -o cat) || { echo "ERROR: 讀不到 journal"; exit 1; }
L=$( { printf "%s\n" "$J" | grep -oE "^(INFO|WARNING) line_webhook: LINE event outcome=[a-z_]+ reply=(sent|failed|none)" || [ $? -eq 1 ]; } | sed -E "s/.* outcome=//")
echo "事件總數：$(printf "%s" "$L" | grep -c . || true)"
echo "Reply API 呼叫成功（reply=sent）：$(printf "%s" "$L" | grep -c " reply=sent$" || true)"
echo "Reply API 呼叫失敗（reply=failed）：$(printf "%s" "$L" | grep -c " reply=failed$" || true)"
echo "依 outcome／reply 分組："
printf "%s" "$L" | grep . | sort | uniq -c | sort -rn || true
'
```

- 只輸出筆數與 `outcome／reply` 分組，不輸出 event id 或使用者代碼。
- 讀不到 journal 時印 `ERROR` 並以非 0 結束；「事件總數：0」代表這段時間沒有事件。

#### 不寫入 rsyslog（2026-12-06，隱私修正）

**問題**：Ubuntu 的 journald 預設 `ForwardToSyslog=yes`，rsyslog 再把所有訊息寫進 `/var/log/syslog`
（`/etc/logrotate.d/rsyslog`：每週輪替、保留 4 份，約 5 週）。API 的事件紀錄含 16 碼使用者代碼，
隱私說明承諾系統日誌原則上保存不超過 14 天，因此 API 日誌只能留在 journald（`journald-youbike.conf`）。

**做法**：unit 檔設 `SyslogIdentifier=youbike-api`（專屬標籤，不影響其他 uvicorn 程式），
`rsyslog-youbike.conf` 以 `if $programname == 'youbike-api' then stop` 排除。檔名 `10-` 排在 `50-default.conf` 之前。
不改 journald 的轉送設定、不改其他系統日誌。`journalctl -u youbike-api` 依 unit 查詢，不受標籤影響。

【VM】Y-1. 安裝 unit 與 rsyslog 規則（先完成 U-1 到含本修正的 commit；`src/` 沒有變更）：

```bash
sudo bash -euo pipefail -c '
A=/opt/youbike-api
R=/etc/rsyslog.d/10-youbike-api.conf
install -m 644 -o root -g root "$A/deploy/youbike-api.service" /etc/systemd/system/youbike-api.service
systemd-analyze verify /etc/systemd/system/youbike-api.service
install -m 644 -o root -g root "$A/deploy/rsyslog-youbike.conf" "$R"
rsyslogd -N1 || { rm -f -- "$R"; echo "ERROR: rsyslog 語法檢查失敗，已移除 $R，rsyslog 未重新啟動"; exit 1; }
systemctl daemon-reload
systemctl restart rsyslog
systemctl restart youbike-api
SECONDS=0; ok=0
while [ "$SECONDS" -lt 30 ]; do
  if curl -fs --connect-timeout 1 --max-time 2 -o /dev/null http://127.0.0.1:8000/health; then ok=1; break; fi
  sleep 1
done
[ "$ok" = 1 ] || { echo "ERROR: 30 秒內 /health 沒有回 200"; exit 1; }
echo "標籤：$(systemctl show -p SyslogIdentifier --value youbike-api)；rsyslog：$(systemctl is-active rsyslog)"
echo "Y-1 OK"
'
```

預期：`rsyslogd -N1` 印出 `End of config validation run. Bye.`；最後兩行 `標籤：youbike-api；rsyslog：active`、`Y-1 OK`。

【VM】Y-2. 一次性清理既有的 API 日誌行（只有 2026-12-06 修正時執行一次）：

```bash
sudo bash -euo pipefail -c '
BK=$(mktemp -d /root/yb-syslog-cleanup.XXXXXX)   # 700，只作本次回滾用，Y-3 通過後刪除
PAT="^[^ ]+ [^ ]+ (uvicorn|youbike-api)\[[0-9]+\]: "   # 只比對「時間 主機 標籤[pid]:」的標籤位置
systemctl stop syslog.socket rsyslog.service      # 避免清理時 rsyslog 同時寫入
for f in /var/log/syslog /var/log/syslog.1; do
  [ -f "$f" ] || continue
  before=$(stat -c "%U:%G %a %i" "$f")
  cp -p -- "$f" "$BK/"; chmod 600 "$BK/$(basename "$f")"
  T=$(mktemp -p "$BK")
  { grep -vE -- "$PAT" "$f" || [ $? -eq 1 ]; } > "$T"
  cat "$T" > "$f"                                   # 寫回同一個檔案：保留 inode、owner、group、mode
  rm -f -- "$T"
  after=$(stat -c "%U:%G %a %i" "$f")
  [ "$before" = "$after" ] || { echo "ERROR: $f 屬性改變（$before → $after）"; exit 1; }
  echo "$f：剩 $(grep -cE -- "$PAT" "$f" || true) 行；屬性 $after 不變"
done
systemctl start syslog.socket rsyslog.service
echo "rsyslog：$(systemctl is-active rsyslog)；暫存備份 $BK"
'
```

- 先停 `syslog.socket` 與 `rsyslog.service`（只停 service 時 socket 可能把它喚醒）；停止的幾秒內新訊息仍在 journald。
- `.gz` 舊檔不修改：清理前已確認不含事件行（Y-3 再確認一次）。

【VM】Y-3. 驗收（唯讀；最後刪除暫存備份）：只改第 2 行 `BK=`（Y-2 最後印出的目錄）：

```bash
sudo bash -euo pipefail -c '
BK=<Y-2 印出的暫存備份目錄>
M="yb-rsyslog-check-$(date +%s)"
T0=$(date -u +%Y-%m-%dT%H:%M:%S)
logger -t yb-check "$M"                                                     # 其他系統日誌照常寫入的對照組
curl -s -o /dev/null -X POST -H "X-Line-Signature: x" --data "{}" http://127.0.0.1:8000/line/webhook   # 讓 API 寫一行 WARNING
sleep 3
echo "對照組寫入 syslog：$(grep -c -- "$M" /var/log/syslog || true)（應為 1）"
echo "API 新日誌在 journald：$(journalctl -u youbike-api --since "$T0" -o cat | grep -c "簽章" || true)（應 ≥ 1）"
echo "API 日誌在 syslog、syslog.1：$(cat /var/log/syslog /var/log/syslog.1 2>/dev/null | grep -cE "^[^ ]+ [^ ]+ (uvicorn|youbike-api)\[[0-9]+\]: " || true)（應為 0）"
echo "其他 /var/log 檔案含事件行或使用者代碼（不含 journal）："
find /var/log -path /var/log/journal -prune -o -type f -print0 | xargs -0 zgrep -lE "LINE event outcome=|user=[0-9a-f]{16}" 2>/dev/null || echo "  （無）"
echo "/tmp、/var/tmp："; grep -rlE "LINE event outcome=" /tmp /var/tmp 2>/dev/null || echo "  （無）"
echo "journald 最舊一筆：$(journalctl --no-pager -o short-iso | head -1 | cut -d" " -f1)（應不早於 14 天前）"
case "$BK" in /root/yb-syslog-cleanup.*) rm -rf -- "$BK"; echo "已刪除暫存備份 $BK";; *) echo "ERROR: BK 不是 Y-2 的目錄，未刪除"; exit 1;; esac
'
```

- 「其他 /var/log 檔案」與「/tmp」都應為「（無）」；有列出檔案時先不要刪備份，回報後再處理。
- 回滾（只在 Y-2 後確認有問題、且尚未執行 Y-3 時）：停 `syslog.socket`、`rsyslog.service` 後以 `cat 備份 > 原檔` 寫回（保留原檔屬性），再啟動兩者；
  規則本身的回滾是 `sudo rm /etc/rsyslog.d/10-youbike-api.conf && sudo systemctl restart rsyslog`。

### LINE 清理排程

`src/line_cleanup_job.py`，排程寫在 `crontab.txt`（`youbike` 使用者）。保存期限見 `docs/schema.md` 第八節。

#### 設計

| 工作 | 時間（cron 以 UTC 解讀） | 內容 |
|---|---|---|
| `expire` | 每 5 分鐘的第 2 分鐘（2、7…57 分；錯開 4C 的 1、6…分） | `received`／`processing` 超過 5 分鐘的事件改為 `failed`（不重試，at-most-once） |
| `purge` | 每天 19:33（臺北 03:33） | 先做一次 `expire`，再刪除 `done`／`failed` 且 `received_at` 超過 7 天的事件，以及臺北日期早於「今天 − 30 天」的個人與全站每日用量（剛好 7 天、剛好 30 天前的那一天都保留；用量保留今天及前 30 天，共 31 個日期） |

- **以資料表擁有者 `youbike` 執行**（`YOUBIKE_DATABASE_URL=postgresql:///youbike`，peer 驗證、不含密碼，沿用 `crontab.txt` 開頭的設定）。
  API 角色 `youbike_api` 沒有 DELETE 權限，維持不變。
- 每一個資料步驟是一個短交易；某一步失敗就停止並以結束碼 1 結束，不自動重試，前面已確認提交的步驟維持提交（每一步重跑都安全）。
- **時間限制**（都是防禦性的上限，不是保證）：
  - 程式內：`connect_timeout` 10 秒；連線後設定 `lock_timeout` 5 秒、`statement_timeout` 30 秒。這些由 libpq／PostgreSQL 執行，
    伺服器正常回應時，鎖等不到或 SQL 太久會失敗結束、等下一次排程；伺服器本身沒有回應時不一定有效。
  - 外層：crontab 以 `timeout -k 10 180` 執行程式（放在 `flock` 裡面）：超過 180 秒送 TERM，再 10 秒送 KILL，程序結束後 `flock`
    跟著結束並釋放鎖。這是整體執行時間的防禦性限制，**不代表能處理所有 OS 層級的不可中斷等待**（例如卡在磁碟 I/O 的程序，KILL 也要等它回來才會結束）。
- **與 API 同時執行**：
  - 會改事件狀態的 SQL 只有三條，都帶 `status` 條件（`TO_PROCESSING` 限 `received`、`FINISH` 限 `processing`、`EXPIRE_OPEN` 限 `received`／`processing`），
    終止狀態不會被改回 `processing`。兩邊同時更新同一列時，後到的等列鎖、拿到鎖後重新評估條件（READ COMMITTED）：
    `finish` 先提交 → `expire` 不改；`expire` 先提交 → `finish` 更新 0 列，API 寫一筆 `event_state_conflict` 日誌。
  - `expire` 只改狀態，**不會取消、中斷或重新分派**仍在執行的背景工作，也不會觸發重試；同一個 `webhookEventId` 重送一律由主鍵擋下，
    所以不會因為 `expire` 而重複扣額度、重複呼叫模型或重複回覆。
  - 期限的關係：程式只在收到 webhook 後 50 秒內（`REPLY_DEADLINE_S`）才會**開始呼叫** Reply API，扣額度與開始呼叫模型的門檻是 20 秒；
    `expire` 要在 `mark_processing` 之後超過 5 分鐘才會改狀態。正常情況下，`expire` 改狀態時回覆早已送出或已放棄。
    Reply 請求本身另有 HTTP 連線／讀取逾時，但那不是整體的 wall-clock 上限；極端情況（例如請求卡住）下回覆可能晚於 `expire`，
    此時回覆照常完成，只是事件狀態已是 `failed`、`finish` 更新 0 列。
  - 刪除的每日用量都是 30 天前的日期，不會碰到當天扣額度的列；刪除的事件只限終止狀態，與 `finish` 更新的列（`processing`）不重疊。
- 刪除超過 7 天的事件後，同一個 `webhookEventId` 理論上可以再被記錄一次（事件去重只在保存期限內有效）；LINE 後台的 Webhook redelivery 維持關閉，
  正常情況不會在 7 天後重送。
- `expire` 與 `purge` 共用 `/home/youbike/line-cleanup.lock`：`expire` 用 `flock -n`（被擋下就跳過，5 分鐘後再跑），`purge` 用 `flock -w 60`
  （最多等 60 秒；跳過時等隔天，不另外重試）。手動執行也用同一個鎖檔（見〈手動執行〉）。

#### 日誌格式（`/home/youbike/logs/line-cleanup.log`）

程式每次執行一行 JSON，只含步驟名稱、筆數與失敗資訊，不含 `user_hash`、事件 ID 或連線字串：

```
{"task":"expire","result":"ok","expired":0}
{"task":"purge","result":"ok","usage_cutoff":"2026-11-06","expired":0,"events_deleted":12,"user_usage_deleted":3,"global_usage_deleted":1}
{"task":"expire","result":"failed","failed_step":"expire","commit_state":"not_committed","error":"LockNotAvailable","sqlstate":"55P03"}
{"task":"purge","result":"failed","usage_cutoff":"2026-11-06","expired":0,"failed_step":"purge_events","commit_state":"unknown","error":"OperationalError"}
```

失敗時的欄位：

| 欄位 | 意義 |
|---|---|
| `failed_step` | `connect`（取得設定或建立連線）、`configure`（設定逾時）、`expire`、`purge_events`、`purge_user_usage`、`purge_global_usage` |
| `commit_state` | 只有資料步驟才有。`not_committed`：失敗在 COMMIT 之前，這一步沒有送出 COMMIT，不會生效。`unknown`：SQL 已執行、失敗在 COMMIT 階段（例如連線中斷），**無法確定是否已提交**，不宣稱已提交或已回滾；重跑即可 |
| 筆數欄位 | 只記 COMMIT 已確認成功的步驟；失敗的步驟與之後沒有執行的步驟都不寫 |
| `error`、`sqlstate` | 例外類別與 SQLSTATE；不記例外訊息（資料庫訊息可能帶出資料列內容） |
| `detail` | 只有設定不完整時（沒有 `YOUBIKE_DATABASE_URL`）才有 |

crontab 另外寫的兩種非 JSON 行：

| 行 | 結束碼 | 意義 |
|---|---|---|
| `<UTC 時間> skipped: line_cleanup_job <工作>` | 75 | 另一次清理還在執行（被 `flock` 擋下） |
| `<UTC 時間> abnormal exit=<碼>: line_cleanup_job <工作>` | 0、1、75 以外 | 124＝超過 180 秒被 TERM；137＝TERM 後 10 秒仍未結束被 KILL；2＝參數錯誤；其他＝`flock`／`timeout`／`cd` 本身失敗。這種情況程式通常沒有寫 JSON |

需要細節時，在 VM 上照下面〈手動執行〉跑一次，並看 PostgreSQL 的日誌（`sudo tail -n 50 /var/log/postgresql/postgresql-16-main.log`）。

#### 安裝（部署 LLM 時一起做）

前提：

1. `/home/youbike/youbike-data-mvp` 要更新到含 `src/line_cleanup_job.py` 的 commit（照〈更新程式（擷取與 4C，`/home/youbike`）〉，鎖定完整 SHA）。
   這個 checkout 同時是擷取與 4C 的程式；更新後擷取、4C 也會換成新版，要一起確認〈確認運作〉。
   清理工作只需要 `psycopg`，`.venv` 已經有，不需要重新 `pip install`。
2. 三張 LINE 資料表的擁有者是 `youbike`（唯讀確認）：

   ```bash
   sudo -u youbike -H psql -d youbike -Atc "SELECT tablename, tableowner FROM pg_tables WHERE tablename LIKE 'line\_%' ORDER BY 1"
   ```

   應該看到三行，第二欄都是 `youbike`。

步驟：

1. 手動執行（見下一節）兩個工作各一次，結果都是 `"result":"ok"`、`exit=0`。
2. 照 D0 第 4 步重新安裝 crontab（`sudo crontab -u youbike /home/youbike/youbike-data-mvp/deploy/crontab.txt`），再用 `sudo crontab -u youbike -l` 確認多了兩行 `line_cleanup_job.py`。
3. logrotate 不用改：`logs/*.log` 已經包含 `line-cleanup.log`。

#### 手動執行

和 cron 用同一個鎖檔與同樣的 `timeout`，避免和排程同時執行；輸出直接顯示在畫面上（不寫日誌檔）：

```bash
sudo -u youbike -H bash -c 'cd /home/youbike/youbike-data-mvp && YOUBIKE_DATABASE_URL=postgresql:///youbike flock -n -E 75 /home/youbike/line-cleanup.lock timeout -k 10 180 .venv/bin/python src/line_cleanup_job.py expire; echo "exit=$?"'
sudo -u youbike -H bash -c 'cd /home/youbike/youbike-data-mvp && YOUBIKE_DATABASE_URL=postgresql:///youbike flock -n -E 75 /home/youbike/line-cleanup.lock timeout -k 10 180 .venv/bin/python src/line_cleanup_job.py purge; echo "exit=$?"'
```

| 最後一行 | 意義 |
|---|---|
| `exit=0` | 成功，上一行是 `"result":"ok"` 的 JSON |
| `exit=1` | 失敗，上一行 JSON 的 `failed_step`／`commit_state` 說明在哪一步 |
| `exit=75` | 排程中的清理正在執行，這次沒有執行；等 1 分鐘再試 |
| `exit=124`／`exit=137` | 超過 180 秒被終止（沒有 JSON） |

`purge` 會真的刪除超過保存期限的資料；第一次部署時表內資料都在 7 天內，刪除筆數應該是 0。

#### 驗收

- 安裝 crontab 後等 6 分鐘：`tail -n 3 /home/youbike/logs/line-cleanup.log` 至少一行 `"task":"expire","result":"ok"`。
- 隔天臺北 03:33 之後：日誌有一行 `"task":"purge","result":"ok"`。
- 沒有失敗與異常：`grep -cE '"result":"failed"|abnormal exit' /home/youbike/logs/line-cleanup.log` 為 0。

#### 回滾

把兩行 `line_cleanup_job.py` 前面加 `#`（`sudo crontab -u youbike -e`），或重新安裝舊版的 `crontab.txt`。
停用排程只會停止**之後**的清理：逾時事件會維持 `processing`、舊資料不再刪除，不影響 API；**已經提交的 DELETE 無法復原**
（被刪除的事件與用量不會回來）。清理工作不改 schema、不改權限。

### 已知限制

- **限流時間窗**：以 `floor(Unix 秒數 / 60)` 計算，對齊整分鐘（固定時間窗）；跨分鐘連傳時，計數會分到兩個時間窗，最多可在短時間內通過 2 倍上限。符合設計。
- **Redis 重啟後計數歸零**：不持久化，符合設計（計數只保留 120 秒）。
- **站名查詢**（B1a、B1a-2）：查詢前會去掉回覆標題的「（行政區）」與附近查詢的「 約 N 公尺」，但行政區不當查詢條件，
  仍是站名子字串搜尋、依站名排序取前 5 筆；沒有行政區的站，附近查詢標題不處理。
- **測試範圍**：資料庫失敗以假物件模擬（`record`、`mark_processing`、`finish` 丟例外），沒有模擬「PostgreSQL 已 COMMIT、回應卻在途中斷線」；
  這是事件處理 at-most-once 設計本身的限制。`mark_processing` 失敗時，事件實際狀態不確定（可能仍是 received），由清理工作（〈LINE 清理排程〉的 `expire`）處理。
- **unit 檔註解過時**：`youbike-api.service` 開頭的「LINE 金鑰…本檔不建立該檔案」寫於 API-3，下次修改 unit 檔時一併更新；不影響執行。
