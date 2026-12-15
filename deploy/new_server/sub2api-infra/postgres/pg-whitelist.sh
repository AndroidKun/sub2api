#!/usr/bin/env bash
# DOCKER-USER 白名单：仅允许 ALLOW_IP 访问已发布的 PostgreSQL 端口
# 用法: pg-whitelist [apply|clear]
set -euo pipefail

CONF=/etc/pg-whitelist.conf
PORT=15432

remove_rules() {
  /usr/sbin/iptables -S DOCKER-USER | grep -- "--ctorigdstport ${PORT}" | while read -r rule; do
    set -- $rule
    shift
    /usr/sbin/iptables -D "$@" || true
  done
}

case "${1:-apply}" in
  apply)
    . "$CONF"
    remove_rules
    /usr/sbin/iptables -I DOCKER-USER -i eth0 -p tcp \
      -m conntrack --ctorigdstport "${PORT}" ! -s "${ALLOW_IP}" -j DROP
    ;;
  clear)
    remove_rules
    ;;
  *)
    echo "usage: $0 [apply|clear]" >&2
    exit 1
    ;;
esac