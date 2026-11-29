#!/usr/bin/env bash
# YouBike API-3 收尾：API 延遲的臨時診斷（唯讀，不安裝、不常駐、不需要第三方套件）
#
# 用法（VM，以 root 執行；結束後自動停止）：
#   sudo bash /opt/youbike-api/deploy/diag-api-latency.sh [秒數，預設 900] [探測間隔秒數，預設 5；0＝不探測]
#
# 同時記錄下列資料到 /tmp/youbike-diag-<UTC 時間>/（權限 700，只有 root 能讀）：
#   probe.txt    每 N 秒對 API 送一次查詢：UTC 時間、HTTP 狀態、TTFB、總時間、curl 結束代碼
#                （每次探測在背景執行，某次卡住不會延誤下一次；單次最多等 30 秒）
#   jobs.txt     擷取（collect.py）、4C（snapshot_job.py）的開始與結束時間（每秒檢查一次程序是否存在）
#   vmstat.txt   每秒的 CPU（us/sy/id/wa/st）、swap in/out（si/so）、I/O（bi/bo），含時間戳記
#   metrics.txt  每 5 秒：CPU／I/O／記憶體 PSI（壓力指標）、API cgroup 的記憶體、swap、major page fault、
#                memory.events（high/max/oom）、cpu.stat（使用時間、限流）、io.stat（讀取量）
#   summary.txt  結束時的摘要：探測次數、超過 1 秒的探測、各狀態碼次數
#
# - 只讀取 /proc、/sys/fs/cgroup 與程序清單，不修改任何設定；不記錄環境變數、金鑰或查詢內容以外的資料。
# - 探測使用固定的公開座標（台北 101），不含使用者資料。
# - 探測本身會讓 API 保持活躍，所以「閒置後第一個請求」要另外測（見 deploy/README.md〈API-3 收尾〉）。
# - 中途要停止：Ctrl+C（背景的 vmstat 與探測會一起結束）。

set -u

DURATION="${1:-900}"
PROBE_INTERVAL="${2:-5}"
URL="http://127.0.0.1:8000/stations/nearby?lat=25.0330&lng=121.5654&radius_m=500&limit=10"
CGROUP="/sys/fs/cgroup/system.slice/youbike-api.service"
OUT="/tmp/youbike-diag-$(date -u +%Y%m%dT%H%M%SZ)"

case "$DURATION" in '' | *[!0-9]*) echo "秒數必須是正整數" >&2; exit 2 ;; esac
case "$PROBE_INTERVAL" in '' | *[!0-9]*) echo "探測間隔必須是整數" >&2; exit 2 ;; esac

umask 077
mkdir -p "$OUT"

utc() { date -u +%Y-%m-%dT%H:%M:%SZ; }

# 讀檔失敗（例如核心沒有 PSI、cgroup 沒有 io 控制器）時印 n/a，不中斷
read_or_na() {
    if [ -r "$1" ]; then tr '\n' ' ' < "$1"; else printf 'n/a'; fi
}

stat_value() {
    # stat_value <檔案> <鍵>：取出「鍵 值」格式檔案中的值
    if [ -r "$1" ]; then
        awk -v k="$2" '$1 == k { print $2; found = 1 } END { if (!found) print "n/a" }' "$1"
    else
        echo n/a
    fi
}

io_read_bytes() {
    # io.stat 每個裝置一行：「主:次 rbytes=… wbytes=… rios=…」；加總所有裝置
    if [ -r "$CGROUP/io.stat" ]; then
        awk '{ for (i = 2; i <= NF; i++) { split($i, kv, "="); if (kv[1] == "rbytes") rb += kv[2]; if (kv[1] == "rios") ri += kv[2] } }
             END { printf "rbytes=%d rios=%d", rb, ri }' "$CGROUP/io.stat"
    else
        printf 'n/a'
    fi
}

PIDS=()
cleanup() {
    for pid in "${PIDS[@]}"; do kill "$pid" 2>/dev/null; done
    wait 2>/dev/null
}
trap 'cleanup; echo "已中斷，結果在 $OUT"; exit 130' INT TERM

echo "開始：$(utc)，共 ${DURATION} 秒；探測間隔 ${PROBE_INTERVAL} 秒；結果：$OUT"

# 1. vmstat（-t 時間戳記為系統時區；VM 為 UTC）
vmstat -t -w 1 "$DURATION" > "$OUT/vmstat.txt" 2>&1 &
PIDS+=($!)

# 2. 探測
if [ "$PROBE_INTERVAL" -gt 0 ]; then
    (
        end=$((SECONDS + DURATION))
        while [ "$SECONDS" -lt "$end" ]; do
            (
                start="$(utc)"
                result="$(curl -s -o /dev/null -m 30 -w '%{http_code} ttfb=%{time_starttransfer} total=%{time_total}' "$URL")"
                code=$?
                echo "$start $result exit=$code"
            ) >> "$OUT/probe.txt" &
            sleep "$PROBE_INTERVAL"
        done
        wait
    ) &
    PIDS+=($!)
fi

# 3. 排程程序的開始與結束
(
    end=$((SECONDS + DURATION))
    prev_collect=0
    prev_snapshot=0
    while [ "$SECONDS" -lt "$end" ]; do
        collect=0
        snapshot=0
        pgrep -f "src/collect.py" > /dev/null && collect=1
        pgrep -f "src/snapshot_job.py" > /dev/null && snapshot=1
        [ "$collect" != "$prev_collect" ] && echo "$(utc) collect $([ "$collect" = 1 ] && echo start || echo end)"
        [ "$snapshot" != "$prev_snapshot" ] && echo "$(utc) snapshot_job $([ "$snapshot" = 1 ] && echo start || echo end)"
        prev_collect=$collect
        prev_snapshot=$snapshot
        sleep 1
    done
) > "$OUT/jobs.txt" &
PIDS+=($!)

# 4. 每 5 秒的壓力指標與 API cgroup 指標
(
    end=$((SECONDS + DURATION))
    while [ "$SECONDS" -lt "$end" ]; do
        echo "== $(utc)"
        for kind in cpu io memory; do
            echo "psi_$kind: $(read_or_na /proc/pressure/$kind)"
        done
        echo "api_memory.current: $(read_or_na "$CGROUP/memory.current")"
        echo "api_memory.swap.current: $(read_or_na "$CGROUP/memory.swap.current")"
        echo "api_pgmajfault: $(stat_value "$CGROUP/memory.stat" pgmajfault)"
        echo "api_memory.events: $(read_or_na "$CGROUP/memory.events")"
        echo "api_cpu: usage_usec=$(stat_value "$CGROUP/cpu.stat" usage_usec) nr_throttled=$(stat_value "$CGROUP/cpu.stat" nr_throttled) throttled_usec=$(stat_value "$CGROUP/cpu.stat" throttled_usec)"
        echo "api_io: $(io_read_bytes)"
        sleep 5
    done
) > "$OUT/metrics.txt" &
PIDS+=($!)

wait

{
    echo "結束：$(utc)"
    if [ -s "$OUT/probe.txt" ]; then
        echo "探測次數：$(wc -l < "$OUT/probe.txt")"
        echo "狀態碼："
        awk '{ print $2 }' "$OUT/probe.txt" | sort | uniq -c
        echo "curl 結束代碼不是 0 的探測（28＝逾時、7＝連不上）："
        awk '$NF != "exit=0"' "$OUT/probe.txt"
        echo "總時間超過 1 秒的探測："
        awk '{ split($4, t, "="); if (t[2] + 0 > 1) print }' "$OUT/probe.txt"
    else
        echo "未探測（探測間隔為 0）"
    fi
    echo "排程開始／結束："
    cat "$OUT/jobs.txt"
} > "$OUT/summary.txt"

cat "$OUT/summary.txt"
echo "完整資料：$OUT"
