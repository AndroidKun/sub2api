#!/usr/bin/env bash
# sub2api 新服务器基础环境安装（Ubuntu 24.04）
# 对齐目标：阿里云 ECS — Docker 29.9.3 / Compose v5.7.0 / PostgreSQL 18 / Node 22
set -euo pipefail

DOCKER_ENGINE_VERSION="29.9.3"
COMPOSE_VERSION="5.7.0"
PG_MAJOR=18

log() { printf '\n==> %s\n' "$*"; }

if [[ $EUID -eq 0 ]]; then
  echo "请用 ops 用户执行（脚本内部使用 sudo）" >&2
  exit 1
fi

. /etc/os-release
if [[ "$ID" != "ubuntu" || "$VERSION_ID" != "24.04" ]]; then
  echo "仅适用于 Ubuntu 24.04，当前: $ID $VERSION_ID" >&2
  exit 1
fi

if dpkg -l docker.io 2>/dev/null | grep -q '^ii'; then
  echo "检测到已安装发行版 docker.io，与 docker-ce 冲突，请先处理：" >&2
  echo "  sudo apt-get remove -y docker.io containerd runc" >&2
  exit 1
fi

log "1/6 基础软件包"
sudo apt-get update
sudo apt-get install -y ca-certificates curl gnupg git jq

log "2/6 Docker Engine ${DOCKER_ENGINE_VERSION} + Compose ${COMPOSE_VERSION}"
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${VERSION_CODENAME} stable" \
  | sudo tee /etc/apt/sources.list.d/docker.list >/dev/null
sudo apt-get update

pick() {
  apt-cache madison "$1" | awk -v re="$2" '$3 ~ re { print $3; exit }'
}

CE=$(pick docker-ce "^5:${DOCKER_ENGINE_VERSION}-")
CLI=$(pick docker-ce-cli "^5:${DOCKER_ENGINE_VERSION}-")
CP=$(pick docker-compose-plugin "^[0-9]+:?${COMPOSE_VERSION}-")

if [[ -z "$CE" || -z "$CLI" ]]; then
  echo "找不到 docker-ce ${DOCKER_ENGINE_VERSION}，当前可用版本：" >&2
  apt-cache madison docker-ce | head -5 >&2
  exit 1
fi
if [[ -z "$CP" ]]; then
  echo "找不到 docker-compose-plugin ${COMPOSE_VERSION}，当前可用版本：" >&2
  apt-cache madison docker-compose-plugin | head -5 >&2
  exit 1
fi

sudo apt-get install -y \
  "docker-ce=${CE}" \
  "docker-ce-cli=${CLI}" \
  containerd.io docker-buildx-plugin \
  "docker-compose-plugin=${CP}"
sudo systemctl enable --now docker
sudo usermod -aG docker "$USER"

log "3/6 Nginx"
sudo apt-get install -y nginx

log "4/6 PostgreSQL ${PG_MAJOR}（PGDG 官方源）"
sudo curl -fsSL https://www.postgresql.org/media/keys/ACCC4CF8.asc -o /etc/apt/keyrings/pgdg.asc
sudo chmod a+r /etc/apt/keyrings/pgdg.asc
echo "deb [signed-by=/etc/apt/keyrings/pgdg.asc] http://apt.postgresql.org/pub/repos/apt ${VERSION_CODENAME}-pgdg main" \
  | sudo tee /etc/apt/sources.list.d/pgdg.list >/dev/null
sudo apt-get update
sudo apt-get install -y "postgresql-${PG_MAJOR}" "postgresql-client-${PG_MAJOR}"

PG_CONF="/etc/postgresql/${PG_MAJOR}/main/postgresql.conf"
if ! grep -q 'sub2api-tuning' "$PG_CONF"; then
  sudo tee -a "$PG_CONF" >/dev/null <<'EOF'

# sub2api-tuning（60GB 内存宿主机，与 sub2api 容器共用；追加于文件末尾，后定义覆盖前定义）
listen_addresses = 'localhost,172.17.0.1'
max_connections = 500
shared_buffers = 8GB
effective_cache_size = 24GB
maintenance_work_mem = 1GB
work_mem = 16MB
wal_compression = on
checkpoint_completion_target = 0.9
max_wal_size = 4GB
min_wal_size = 1GB
random_page_cost = 1.1
effective_io_concurrency = 200
timezone = 'UTC'
log_min_duration_statement = 1000
EOF
fi

HBA="/etc/postgresql/${PG_MAJOR}/main/pg_hba.conf"
if ! grep -q '^host all all 172.17.0.0/16 scram-sha-256' "$HBA"; then
  echo 'host all all 172.17.0.0/16 scram-sha-256' | sudo tee -a "$HBA" >/dev/null
fi
sudo systemctl restart postgresql

log "5/6 Node.js 22 LTS"
curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
sudo apt-get install -y nodejs

log "6/6 验证"
sudo docker version --format 'docker engine={{.Server.Version}} client={{.Client.Version}}'
sudo docker compose version
git --version
nginx -v 2>&1
psql --version
node -v
sudo -u postgres psql -tAc 'show server_version' | sed 's/^/postgres /'
echo
echo "完成。退出 SSH 重新登录后 docker 组权限生效，可去掉 sudo 使用 docker。"