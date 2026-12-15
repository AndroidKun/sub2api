#!/bin/sh
# ============================================================
# 支付站生产环境一键检测（在物理机上执行，由物理机通过 docker 检查容器）
#
# 结果用表格输出，五列：结果 | 检查项参数名 | 含义说明 | 正确值 | 容器当前值
#   正确    对上了，容器当前值留空（项目 ID 一行例外，总是打印完整 ID）
#   不通过  没对上，容器当前值写出容器里正在用的值
#   注意    测试环境可以接受，生产不行
#
# WalletConnect 项目 ID 以容器运行时的 ID 是否打包进前端为准。
# 脚本顶部另外填了不一样的 ID 时，这一行显示“注意”。
#
# 用法：
#   sh check-pay-prod.sh
#   容器名不能自动确定时：sh check-pay-prod.sh <容器名>
# ============================================================

# ===== 请填写 =====
EXPECTED_PAY_URL="https://pay.openllm.shop"   # 生产支付站，只写 origin，不带路径
EXPECTED_MALL_URL="https://openllm.shop"     # 生产商城 origin
EXPECTED_WC_PROJECT_ID="0336919e5cb92936e43750e0af6a83fe"  # 可选。留空则只看容器里的项目 ID 有没有打包进去
CHECK_ENV="prod"                              # 生产环境：不安全开关开启记为不通过
# ==================

CONTAINER="${1:-${CONTAINER:-}}"
PASS=0
FAIL=0
WARN=0

ROWS=$(mktemp)
trap 'rm -f "$ROWS"' EXIT

strip_slash() { printf '%s' "$1" | sed 's#/*$##'; }

describe_id() {
  v=$1
  if [ -z "$v" ]; then
    printf '空'
    return
  fi
  len=$(printf '%s' "$v" | wc -c | tr -d ' ')
  suf=$(printf '%s' "$v" | tail -c 3)
  printf '长度 %s，末三位 %s' "$len" "$suf"
}

one_line() {
  printf '%s' "$1" | tr '\n\t' '  ' | sed 's/  */ /g; s/^ //; s/ $//'
}

# add_row 结果 参数名 含义 正确值 当前值
add_row() {
  case "$1" in
    正确) PASS=$((PASS + 1)) ;;
    不通过) FAIL=$((FAIL + 1)) ;;
    注意) WARN=$((WARN + 1)) ;;
  esac
  printf '%s\t%s\t%s\t%s\t%s\n' "$1" "$2" "$3" "$(one_line "$4")" "$(one_line "$5")" >> "$ROWS"
}

section() {
  printf '\t%s\t\t\t\n' "$1" >> "$ROWS"
}

EXPECTED_PAY_URL=$(strip_slash "$EXPECTED_PAY_URL")
EXPECTED_MALL_URL=$(strip_slash "$EXPECTED_MALL_URL")

case "$EXPECTED_PAY_URL$EXPECTED_MALL_URL" in
  *"<"*)
    echo "请先填写脚本顶部的支付站地址和商城地址。"
    exit 1
    ;;
esac

if ! command -v docker >/dev/null 2>&1; then
  echo "这台物理机上没有 docker 命令。"
  exit 1
fi

if [ -z "$CONTAINER" ]; then
  FOUND=$(docker ps --format '{{.Names}}' | grep -i 'sub2apipay' | grep -viE 'db|postgres' || true)
  COUNT=$(printf '%s\n' "$FOUND" | grep -c . || true)
  if [ "$COUNT" = "1" ]; then
    CONTAINER="$FOUND"
  else
    echo "没有自动确定支付站容器。当前运行中的容器："
    docker ps --format '  {{.Names}}    {{.Image}}    {{.CreatedAt}}'
    echo ""
    echo "请指定容器：sh check-pay-prod.sh <容器名>"
    exit 1
  fi
fi

if ! docker inspect "$CONTAINER" >/dev/null 2>&1; then
  echo "找不到容器：$CONTAINER"
  exit 1
fi

IMAGE_ID=$(docker inspect "$CONTAINER" --format '{{.Image}}')
IMAGE_CREATED=$(docker image inspect "$IMAGE_ID" --format '{{.Created}}' 2>/dev/null || echo "未知")
CONTAINER_STARTED=$(docker inspect "$CONTAINER" --format '{{.State.StartedAt}}')

count_in_build() {
  docker exec "$CONTAINER" sh -c 'grep -rlF "$1" /app/.next 2>/dev/null | wc -l' sh "$1" 2>/dev/null | tr -d ' '
}

runtime_env() {
  docker exec "$CONTAINER" printenv "$1" 2>/dev/null || true
}

# ---------- 一、打包 ----------
PAY_FILES=$(count_in_build "$EXPECTED_PAY_URL")
LOCALHOST_FILES=$(count_in_build "https://localhost")
[ -z "$PAY_FILES" ] && PAY_FILES=0
[ -z "$LOCALHOST_FILES" ] && LOCALHOST_FILES=0

BAKED_URLS=$(docker exec "$CONTAINER" sh -c "grep -rhoE 'https?://[A-Za-z0-9._:-]+' /app/.next/static /app/.next/server 2>/dev/null | sort | uniq -c | sort -nr | head -8" 2>/dev/null || true)

section "【一、打包进镜像】"

P="NEXT_PUBLIC_APP_URL"
M="前端打包时写死的支付站地址"
if [ "$PAY_FILES" -gt 0 ] 2>/dev/null; then
  add_row "正确" "$P" "$M" "$EXPECTED_PAY_URL" ""
elif [ -n "$BAKED_URLS" ]; then
  add_row "不通过" "$P" "$M" "$EXPECTED_PAY_URL" "打包里没有，只扫到：$(one_line "$BAKED_URLS")"
else
  add_row "不通过" "$P" "$M" "$EXPECTED_PAY_URL" "打包产物里没有扫到网址"
fi

P="https://localhost"
M="Dockerfile 默认地址，打包产物里最好没有"
if [ "$LOCALHOST_FILES" -gt 0 ] 2>/dev/null; then
  add_row "注意" "$P" "$M" "不出现" "出现在 ${LOCALHOST_FILES} 个文件"
else
  add_row "正确" "$P" "$M" "不出现" ""
fi

RT_WC=$(runtime_env NEXT_PUBLIC_WALLETCONNECT_PROJECT_ID)
RT_WC_BAKED=0
if [ -n "$RT_WC" ]; then
  RT_WC_BAKED=$(count_in_build "$RT_WC")
  [ -z "$RT_WC_BAKED" ] && RT_WC_BAKED=0
fi

P="NEXT_PUBLIC_WALLETCONNECT_PROJECT_ID"
M="钱包连接项目 ID，必须打包进前端"
if [ -n "$EXPECTED_WC_PROJECT_ID" ]; then
  WC_EXP="$EXPECTED_WC_PROJECT_ID"
else
  WC_EXP="团队 ID，已打包"
fi
WC_MISMATCH=0
if [ -n "$EXPECTED_WC_PROJECT_ID" ] && [ "$EXPECTED_WC_PROJECT_ID" != "$RT_WC" ]; then
  WC_MISMATCH=1
fi

if [ -z "$RT_WC" ]; then
  add_row "不通过" "$P" "$M" "$WC_EXP" "空"
elif [ "$RT_WC_BAKED" -gt 0 ] 2>/dev/null; then
  if [ "$WC_MISMATCH" = "1" ]; then
    add_row "注意" "$P" "$M" "$WC_EXP" "$RT_WC，已打包，和脚本里填的不一样"
  else
    add_row "正确" "$P" "$M" "$WC_EXP" "$RT_WC，已打包"
  fi
else
  add_row "不通过" "$P" "$M" "$WC_EXP" "$RT_WC，打包产物里没有"
fi

# ---------- 二、运行时 ----------
RT_APP_URL=$(strip_slash "$(runtime_env NEXT_PUBLIC_APP_URL)")
RT_SUB2API=$(strip_slash "$(runtime_env SUB2API_BASE_URL)")
RT_IFRAME=$(runtime_env IFRAME_ALLOW_ORIGINS)
RT_TARGETS=$(runtime_env SUB2API_TARGETS_JSON)
RT_CHAIN=$(runtime_env CHAIN_ID)
RT_PUB_CHAIN=$(runtime_env NEXT_PUBLIC_CHAIN_ID)
RT_INSECURE=$(runtime_env ALLOW_INSECURE_WALLETCONNECT)

section "【二、容器运行时】"

P="NEXT_PUBLIC_APP_URL"
M="容器运行时的支付站地址"
if [ "$RT_APP_URL" = "$EXPECTED_PAY_URL" ]; then
  add_row "正确" "$P" "$M" "$EXPECTED_PAY_URL" ""
elif [ -z "$RT_APP_URL" ]; then
  add_row "注意" "$P" "$M" "$EXPECTED_PAY_URL" "空"
else
  add_row "不通过" "$P" "$M" "$EXPECTED_PAY_URL" "$RT_APP_URL"
fi

P="SUB2API_BASE_URL / IFRAME_ALLOW_ORIGINS"
M="允许嵌入支付页的商城地址"
if [ "$RT_SUB2API" = "$EXPECTED_MALL_URL" ] || printf '%s %s' "$RT_IFRAME" "$RT_TARGETS" | grep -qF "$EXPECTED_MALL_URL"; then
  add_row "正确" "$P" "$M" "$EXPECTED_MALL_URL" ""
else
  add_row "不通过" "$P" "$M" "$EXPECTED_MALL_URL" "${RT_SUB2API:-空} / ${RT_IFRAME:-空}"
fi

P="CHAIN_ID"
M="后端用的链，56 是 BSC 主网"
if [ "$RT_CHAIN" = "56" ]; then
  add_row "正确" "$P" "$M" "56" ""
elif [ -z "$RT_CHAIN" ]; then
  add_row "注意" "$P" "$M" "56" "空"
else
  add_row "不通过" "$P" "$M" "56" "$RT_CHAIN"
fi

if [ -n "$RT_PUB_CHAIN" ]; then
  P="NEXT_PUBLIC_CHAIN_ID"
  M="前端用的链"
  if [ "$RT_PUB_CHAIN" = "56" ]; then
    add_row "正确" "$P" "$M" "56" ""
  else
    add_row "不通过" "$P" "$M" "56" "$RT_PUB_CHAIN"
  fi
fi

P="ALLOW_INSECURE_WALLETCONNECT"
M="是否允许 HTTP 下连钱包"
if [ "$CHECK_ENV" = "test" ]; then
  INS_EXP="测试可 true，生产 false"
else
  INS_EXP="false"
fi
INSECURE_LC=$(printf '%s' "$RT_INSECURE" | tr 'A-Z' 'a-z' | tr -d ' ')
case "$INSECURE_LC" in
  ""|false|0|no)
    add_row "正确" "$P" "$M" "$INS_EXP" ""
    ;;
  *)
    if [ "$CHECK_ENV" = "test" ]; then
      add_row "注意" "$P" "$M" "$INS_EXP" "$RT_INSECURE"
    else
      add_row "不通过" "$P" "$M" "$INS_EXP" "$RT_INSECURE"
    fi
    ;;
esac

# ---------- 三、外部 ----------
section "【三、外部访问】"

if command -v curl >/dev/null 2>&1; then
  P="CSP frame-ancestors"
  M="响应头里允许嵌入支付页的站点"
  CSP=$(curl -sI --max-time 15 "$EXPECTED_PAY_URL/pay" | tr -d '\r' | grep -i '^content-security-policy:' || true)
  CSP_SHORT=$(printf '%s' "$CSP" | sed 's/.*\(frame-ancestors\)/\1/')
  if [ -z "$CSP" ]; then
    add_row "注意" "$P" "$M" "包含 $EXPECTED_MALL_URL" "没取到"
  elif printf '%s' "$CSP" | grep -qF "$EXPECTED_MALL_URL"; then
    add_row "正确" "$P" "$M" "包含 $EXPECTED_MALL_URL" ""
  else
    add_row "不通过" "$P" "$M" "包含 $EXPECTED_MALL_URL" "$CSP_SHORT"
  fi

  P="sub2api-allowed-parent-origins"
  M="页面 meta 里的商城白名单"
  META=$(curl -s --max-time 15 "$EXPECTED_PAY_URL/pay" | grep -o '<meta name="sub2api-allowed-parent-origins"[^>]*>' | head -1 || true)
  META_VAL=$(printf '%s' "$META" | sed -n 's/.*content="\([^"]*\)".*/\1/p')
  if [ -z "$META" ]; then
    add_row "注意" "$P" "$M" "包含 $EXPECTED_MALL_URL" "没找到"
  elif printf '%s' "$META" | grep -qF "$EXPECTED_MALL_URL"; then
    add_row "正确" "$P" "$M" "包含 $EXPECTED_MALL_URL" ""
  else
    add_row "不通过" "$P" "$M" "包含 $EXPECTED_MALL_URL" "${META_VAL:-$META}"
  fi

  P="allowInsecureHttpIp"
  M="接口返回的 HTTP 连钱包开关"
  if [ "$CHECK_ENV" = "test" ]; then
    API_EXP="测试可 true，生产 false"
  else
    API_EXP="false"
  fi
  WC_API=$(curl -s --max-time 15 "$EXPECTED_PAY_URL/api/crypto/walletconnect-origin" || true)
  if printf '%s' "$WC_API" | grep -q '"allowInsecureHttpIp":false'; then
    add_row "正确" "$P" "$M" "$API_EXP" ""
  elif printf '%s' "$WC_API" | grep -q '"allowInsecureHttpIp":true'; then
    if [ "$CHECK_ENV" = "test" ]; then
      add_row "注意" "$P" "$M" "$API_EXP" "true"
    else
      add_row "不通过" "$P" "$M" "$API_EXP" "true"
    fi
  else
    add_row "注意" "$P" "$M" "$API_EXP" "没取到"
  fi
else
  add_row "注意" "curl" "外部访问检查需要 curl" "已安装" "没有 curl，已跳过"
fi

echo "支付站生产检测    容器：$CONTAINER"
echo "镜像创建时间：$IMAGE_CREATED    容器启动时间：$CONTAINER_STARTED"
echo ""

USE_COLOR=0
if [ -t 1 ]; then
  USE_COLOR=1
fi

# LC_ALL=C：让所有 awk 都按字节处理，中文宽度按 UTF-8 字节规则计算，表格才能对齐
LC_ALL=C awk -v color="$USE_COLOR" '
function dispw(s,    t, b, cont, wide) {
  t = s
  b = length(t)
  cont = gsub(/[\200-\277]/, "", t)
  wide = gsub(/[\340-\367]/, "", t)
  return b - cont + wide
}
function pad(s, width,    d, p) {
  p = " " s
  d = width - dispw(p)
  while (d > 0) { p = p " "; d-- }
  return p
}
function line(n,    s, i) {
  s = ""
  for (i = 0; i < n; i++) s = s "-"
  return s
}
BEGIN {
  FS = "\t"
  h[1] = "结果"; h[2] = "检查项参数名"; h[3] = "含义说明"; h[4] = "正确值"; h[5] = "容器当前值"
  for (c = 1; c <= 5; c++) w[c] = dispw(h[c]) + 3
}
{
  for (c = 1; c <= 5; c++) {
    v[NR, c] = $c
    if (dispw($c) + 3 > w[c]) w[c] = dispw($c) + 3
  }
}
END {
  sep = "+"
  for (c = 1; c <= 5; c++) sep = sep line(w[c]) "+"
  print sep
  row = "|"
  for (c = 1; c <= 5; c++) row = row pad(h[c], w[c]) "|"
  print row
  print sep
  for (i = 1; i <= NR; i++) {
    row = "|"
    for (c = 1; c <= 5; c++) row = row pad(v[i, c], w[c]) "|"
    st = v[i, 1]
    if (color == 1 && st == "正确") row = "\033[32m" row "\033[0m"
    else if (color == 1 && st == "不通过") row = "\033[31m" row "\033[0m"
    else if (color == 1 && st == "注意") row = "\033[33m" row "\033[0m"
    print row
  }
  print sep
}
' "$ROWS"

echo ""
echo "合计：正确 $PASS 项，不通过 $FAIL 项，注意 $WARN 项"
if [ "$FAIL" -gt 0 ]; then
  echo "打包项不通过时，在构建目录执行：docker compose -f docker-compose.yml build --no-cache app"
fi
