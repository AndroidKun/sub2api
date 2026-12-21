#!/usr/bin/env bash
# 正式域名切换期间持续探测脚本（openllm.shop / app / pay / api / api-check）
#
# 用法：
#   PROD_API_KEY=sk-xxx PROD_MODEL=<模型名> ./probe-prod-domains.sh [间隔秒=5]
#
# 可选环境变量：
#   PROD_API_KEY   必需（否则跳过 API 探针；也可用 TEST_API_KEY 兜底）
#   PROD_MODEL     API 探针用的模型，默认 claude-haiku-4-5
#   PROD_STREAM_MAX_TOKENS  流式探针 max_tokens，默认 64
#   API_EVERY      每隔几个循环做一次 API 探针（默认 2，节省额度）
#   MAX_CYCLES     最多循环几次（0=无限，默认 0；调试可设 1）
#   LOG_DIR        日志目录，默认 ./probe-logs
#
# 输出：标准输出 + $LOG_DIR/prod-probe-<时间>.log
# 停止：Ctrl+C，退出时打印各探针成功/失败汇总

set -uo pipefail

INTERVAL="${1:-5}"
PROD_API_KEY="${PROD_API_KEY:-${TEST_API_KEY:-}}"
PROD_MODEL="${PROD_MODEL:-claude-haiku-4-5}"
PROD_STREAM_MAX_TOKENS="${PROD_STREAM_MAX_TOKENS:-64}"
API_EVERY="${API_EVERY:-2}"
MAX_CYCLES="${MAX_CYCLES:-0}"
LOG_DIR="${LOG_DIR:-./probe-logs}"

API_BASE="https://api.openllm.shop"
mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/prod-probe-$(date +%Y%m%d-%H%M%S).log"
UA='Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36'

log() {
  printf '%s %s\n' "$(date '+%F %T')" "$*" | tee -a "$LOG"
}

# http_probe <名称> <URL> <允许状态码,逗号分隔>
http_probe() {
  local name="$1" url="$2" allow="$3"
  local out code t ip
  out=$(curl -sS -o /dev/null -A "$UA" --max-time 10 \
        -w '%{http_code} %{time_total} %{remote_ip}' "$url" 2>&1) || true
  read -r code t ip <<<"$out"
  if [[ ",$allow," == *",$code,"* ]]; then
    log "[OK] $name code=$code t=${t}s ip=${ip:-?}"
  else
    log "[FAIL] $name allow=$allow got=${code:-ERR} t=${t:-?}s ip=${ip:-?} resp=$out"
  fi
}

api_sync_probe() {
  local out code t tmp body
  tmp=$(mktemp)
  out=$(curl -sS -o "$tmp" -w '%{http_code} %{time_total}' \
        --max-time 30 "$API_BASE/v1/chat/completions" \
        -H "x-api-key: $PROD_API_KEY" -H 'content-type: application/json' \
        -d "{\"model\":\"$PROD_MODEL\",\"max_tokens\":4,\"messages\":[{\"role\":\"user\",\"content\":\"ping\"}]}" 2>&1) || true
  read -r code t <<<"$out"
  if [ "$code" = "200" ]; then
    log "[OK] api-sync code=$code t=${t}s"
  else
    body=$(head -c 200 "$tmp" 2>/dev/null | tr '\n' ' ')
    log "[FAIL] api-sync got=${code:-ERR} t=${t:-?}s body=$body"
  fi
  rm -f "$tmp"
}

api_stream_probe() {
  local max_tokens="$PROD_STREAM_MAX_TOKENS"
  local out code t first size tmp body has events
  tmp=$(mktemp)
  out=$(curl -sSN -o "$tmp" \
        -w '%{http_code} %{time_total} %{time_starttransfer} %{size_download}' \
        --max-time 120 "$API_BASE/v1/messages" \
        -H "x-api-key: $PROD_API_KEY" -H 'anthropic-version: 2023-06-01' -H 'content-type: application/json' \
        -d "{\"model\":\"$PROD_MODEL\",\"max_tokens\":$max_tokens,\"stream\":true,\"messages\":[{\"role\":\"user\",\"content\":\"Count from 1 to 40, separated by commas, no other text.\"}]}" 2>&1) || true
  read -r code t first size <<<"$out"
  has=0
  grep -qE 'content_block_delta|message_stop|^data:' "$tmp" 2>/dev/null && has=1
  events=$(grep -c '^data:' "$tmp" 2>/dev/null); events=${events:-0}
  if [ "$code" = "200" ] && [ "$has" = "1" ]; then
    log "[OK] api-stream code=$code t=${t}s first=${first}s bytes=${size:-?} events=$events max_tokens=$max_tokens"
  else
    body=$(head -c 200 "$tmp" 2>/dev/null | tr '\n' ' ')
    log "[FAIL] api-stream got=${code:-ERR} t=${t:-?}s first=${first:-?}s bytes=${size:-?} events=${events:-0} body=$body"
  fi
  rm -f "$tmp"
}

summary() {
  log "=== 汇总 ==="
  if [ -f "$LOG" ]; then
    awk '
      /\[OK\]/ || /\[FAIL\]/ {
        st = ($3 == "[OK]") ? "OK" : "FAIL"
        name = $4
        k = name " " st
        cnt[k]++
      }
      END {
        for (k in cnt) printf "  %s: %d\n", k, cnt[k]
      }
    ' "$LOG" | sort | while read -r line; do log "$line"; done
  fi
}

trap 'echo; summary; exit 0' INT TERM

log "start interval=${INTERVAL}s api_every=${API_EVERY} max_cycles=${MAX_CYCLES} log=$LOG"
[ -z "$PROD_API_KEY" ] && log "WARN: PROD_API_KEY 未设置，跳过 API 探针"

i=0
while :; do
  i=$((i + 1))
  log "[DNS] api=$(dig +short api.openllm.shop | tr '\n' ' ') api-check=$(dig +short api-check.openllm.shop | tr '\n' ' ') openllm=$(dig +short openllm.shop | tr '\n' ' ') app=$(dig +short app.openllm.shop | tr '\n' ' ') pay=$(dig +short pay.openllm.shop | tr '\n' ' ')"

  http_probe openllm-models "https://openllm.shop/models" 200
  http_probe openllm-root   "https://openllm.shop/"       301
  http_probe openllm-docs   "https://openllm.shop/docs"   200
  http_probe app-root       "https://app.openllm.shop/"   200
  http_probe app-models     "https://app.openllm.shop/api/v1/models" 200
  http_probe pay-root       "https://pay.openllm.shop/"   "200,302,307"
  http_probe api-models     "https://api.openllm.shop/v1/models" "200,401"
  http_probe api-check-root "https://api-check.openllm.shop/" 200

  if [ -n "$PROD_API_KEY" ] && [ $(( i % API_EVERY )) -eq 0 ]; then
    api_sync_probe
    api_stream_probe
  fi

  if [ "$MAX_CYCLES" -gt 0 ] && [ "$i" -ge "$MAX_CYCLES" ]; then
    summary
    break
  fi
  sleep "$INTERVAL"
done
