#!/usr/bin/env bash
# YouBike API-3 收尾：小量並行壓測（唯讀查詢，不需要第三方套件）
#
# 用法（VM）：
#   bash /opt/youbike-api/deploy/load-test.sh <local|https> [請求數，預設 100] [並行數，預設 10] [align-4c]
#
#   local      直接打 http://127.0.0.1:8000（不經 DNS、TLS、Caddy）
#   https      經 https://youbike-data-mvp.duckdns.org（DNS、TLS、Caddy 都算在內）
#   align-4c   先等到下一次 4C 執行的那一分鐘（每 5 分鐘的第 1、6、11…分）的第 2 秒才開始，
#              讓壓測和 4C 重疊；不加則立刻開始
#
# 輸出：開始與結束的 UTC 時間、各 HTTP 狀態碼次數、curl 結束代碼不是 0 的次數、
#       總時間的 min／p50／p95／p99／max（nearest-rank：第 ceil(p × N) 小的值）。
# 查詢固定為台北 101 附近 500 m（最耗資源的一種查詢），不含使用者資料。

set -u

MODE="${1:-}"
REQUESTS="${2:-100}"
CONCURRENCY="${3:-10}"
ALIGN="${4:-}"
QUERY="/stations/nearby?lat=25.0330&lng=121.5654&radius_m=500&limit=10"

case "$MODE" in
    local) URL="http://127.0.0.1:8000$QUERY" ;;
    https) URL="https://youbike-data-mvp.duckdns.org$QUERY" ;;
    *) echo "第一個參數要是 local 或 https" >&2; exit 2 ;;
esac
case "$REQUESTS$CONCURRENCY" in '' | *[!0-9]*) echo "請求數與並行數必須是正整數" >&2; exit 2 ;; esac
case "$ALIGN" in '' | align-4c) ;; *) echo "第四個參數只能是 align-4c" >&2; exit 2 ;; esac

if [ "$ALIGN" = "align-4c" ]; then
    # 現在離下一個「分鐘 % 5 == 1 的第 2 秒」還有幾秒
    now=$(date -u +%s)
    minute=$(( (now / 60) % 60 ))
    wait_minutes=$(( (1 - minute % 5 + 5) % 5 ))
    target=$(( (now / 60 + wait_minutes) * 60 + 2 ))
    [ "$target" -le "$now" ] && target=$((target + 300))
    echo "等待 $((target - now)) 秒，到 $(date -u -d "@$target" +%H:%M:%S) UTC（4C 執行的那一分鐘）"
    sleep $((target - now))
fi

RESULT="$(mktemp)"
trap 'rm -f "$RESULT"' EXIT

echo "開始：$(date -u +%Y-%m-%dT%H:%M:%SZ)  模式：$MODE  請求：$REQUESTS  並行：$CONCURRENCY"
# 每個請求的結果組成一整行後才寫出（printf 一次寫入），避免並行時兩行交錯
seq "$REQUESTS" | xargs -P "$CONCURRENCY" -I{} \
    sh -c 'r=$(curl -s -o /dev/null -m 30 -w "%{http_code} %{time_total}" "$1"); printf "%s %s\n" "$r" "$?"' _ "$URL" > "$RESULT"
echo "結束：$(date -u +%Y-%m-%dT%H:%M:%SZ)"

echo "HTTP 狀態碼（000＝沒有收到回應）："
awk '{ print $1 }' "$RESULT" | sort | uniq -c
echo "curl 結束代碼不是 0 的次數（7＝連不上、28＝逾時）：$(awk '$3 != 0' "$RESULT" | wc -l)"
awk '{ print $2 }' "$RESULT" | sort -g | awk '
    { t[NR] = $1 }
    function rank(p,   i) { i = int(p * NR); if (i < p * NR) i++; if (i < 1) i = 1; return t[i] }
    END { printf "總時間（秒）：min=%s p50=%s p95=%s p99=%s max=%s\n", t[1], rank(0.50), rank(0.95), rank(0.99), t[NR] }'
