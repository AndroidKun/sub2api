#!/usr/bin/env bash
# DOCKER-USER 白名单：仅允许白名单来源访问已发布的 PostgreSQL 端口
# 用法: pg-whitelist [apply|clear]
#
# /etc/pg-whitelist.conf 示例：
#   ALLOW_IPS="1.2.3.4 100.64.0.0/10 2001:db8::/32"   # 空格分隔，支持 CIDR
#   兼容旧写法：ALLOW_IP=1.2.3.4
set -euo pipefail

CONF=/etc/pg-whitelist.conf
PORT=15432

remove_rules() {
  local rules
  # grep 无匹配时返回 1，不能让 set -e 中断整个脚本
  rules=$(/usr/sbin/iptables -S DOCKER-USER | grep -- "--ctorigdstport ${PORT}" || true)
  [ -n "$rules" ] || return 0
  while read -r rule; do
    [ -n "$rule" ] || continue
    set -- $rule
    shift
    /usr/sbin/iptables -D "$@" || true
  done <<< "$rules"
}

apply_rules() {
  # shellcheck disable=SC1090
  . "$CONF"
  local ips="${ALLOW_IPS:-${ALLOW_IP:-}}"
  if [ -z "$ips" ]; then
    echo "ALLOW_IPS/ALLOW_IP 未配置，拒绝开放端口" >&2
    exit 1
  fi

  remove_rules
  for ip in $ips; do
    /usr/sbin/iptables -A DOCKER-USER -i eth0 -p tcp \
      -m conntrack --ctorigdstport "${PORT}" -s "$ip" -j RETURN
  done
  # 兜底：未命中任何白名单来源一律丢弃
  /usr/sbin/iptables -A DOCKER-USER -i eth0 -p tcp \
    -m conntrack --ctorigdstport "${PORT}" -j DROP
}

case "${1:-apply}" in
  apply) apply_rules ;;
  clear) remove_rules ;;
  *)
    echo "usage: $0 [apply|clear]" >&2
    exit 1
    ;;
esac
