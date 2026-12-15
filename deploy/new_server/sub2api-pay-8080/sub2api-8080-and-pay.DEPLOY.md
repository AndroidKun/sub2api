# sub2apipay 与 sub2api 8080 部署运维手册

> 环境：`sm99x13-02`（38.150.116.213），Ubuntu 24.04
> 源码目录：`/opt/sub2api-pay-8080-source`（仓库根，含 `sub2api/` 与 `sub2apipay/`）
> 执行日期：2026-12-10
> 相关文档：[sub2apipay.DEPLOY.md](sub2apipay.DEPLOY.md)、[../nginx/nginx-test-domain.config](../nginx/nginx-test-domain.config)

---

## ⚠️ 关键待办：切流前必须重建 openllm 前端生产镜像

当前 5173 容器运行的是**临时 test 构建镜像**（`BUILD_ENV=test`，域名 `https://test.openllm.shop`）。
正式切换 DNS 前，必须用 `BUILD_ENV=prod` 重新构建，否则生产页面仍会调用测试域名。
详见第 7 节。

---

## 1. 架构概览

新服务器上与本手册相关的组件：

| 组件 | 容器/进程 | 监听 | 代码来源 | 数据库 |
|---|---|---|---|---|
| openllm 营销站 | `openllm-shop-c`（容器） | `127.0.0.1:5173` | `/opt/openllm-shop-c` | — |
| 主实例 | `sub2api`（容器） | `127.0.0.1:18090` | `sub2api:0.2.28` 镜像 | `sub2api_latest` |
| API 副本 ×3 | `sub2api-18081/82/83` | `127.0.0.1:18081-18083` | `sub2api:0.2.28` 镜像 | `sub2api_latest` |
| legacy 站点 | source 进程 `bin/server` | `0.0.0.0:8080` | `source-main.sh` 源码构建 | `sub2api` |
| 支付模块 | `sub2apipay-app-1`（容器） | `127.0.0.1:3001` | `docker-services.sh pay-build` | `sub2apipay` |
| PostgreSQL | `sub2api-postgres` | `127.0.0.1:15432` | postgres:18-alpine | 三个库 |
| Redis | `sub2api-redis` | `127.0.0.1:6380` | redis:8-alpine | 共享 db0 |

Nginx 测试配置（`/etc/nginx/nginx-test-domain.config`，`-c` 方式手工启动）把四个测试域分别路由到上述上游。

---

## 2. 部署 sub2apipay

### 2.1 前置

- 源码：`/opt/sub2api-pay-8080-source/sub2apipay`
- 生产 `.env`：从旧服务器 `/opt/sub2api/sub2apipay/.env` 拷贝（线上为准，备份文件可能滞后）
- 本地 PG 库 `sub2apipay` 已由 DTS 迁移

### 2.2 .env 关键调整

```bash
cd /opt/sub2api-pay-8080-source/sub2apipay
ADMIN_KEY=$(grep '^SUB2API_ADMIN_API_KEY=' .env | head -1 | cut -d= -f2- | tr -d '"')
PGPW=$(grep '^POSTGRES_PASSWORD=' /opt/sub2api-infra/postgres/.env | cut -d= -f2-)

sed -i '/^DATABASE_URL=/d;/^SUB2API_BASE_URL=/d;/^SUB2API_TARGETS_JSON=/d;/^APP_PORT=/d' .env

cat >> .env <<EOF
APP_PORT=3001
DATABASE_URL=postgresql://sub2api:${PGPW}@sub2api-postgres:5432/sub2apipay
SUB2API_BASE_URL="http://sub2api:18090"
SUB2API_TARGETS_JSON='{"default":{"baseUrl":"http://sub2api:18090","adminApiKey":"${ADMIN_KEY}"},"app.openllm.shop":{"baseUrl":"http://host.docker.internal:8080","adminApiKey":"${ADMIN_KEY}"}}'
EOF
```

要点：

- `DATABASE_URL` 指向容器内网 `sub2api-postgres:5432`（不是宿主机 15432）；
- `app.openllm.shop` target 指向宿主机 8080（legacy 站点），容器需 `extra_hosts`；
- 两把 admin key 实测线上一致（`...2781`），旧 env 中 app target 的 `...2777` 是过期值；
- `.env` 中存在历史重复段（`PAYMENT_PROVIDERS`、`NEXT_PUBLIC_APP_URL`），dotenv 后者生效，无影响；
- `NEXT_PUBLIC_*` 是**构建期**注入，改 `.env` 后必须重新 build。

### 2.3 docker-compose.yml

```yaml
services:
  app:
    build:
      context: .
      args:
        DOCKER_IMAGE_PREFIX: ${DOCKER_IMAGE_PREFIX:-}
        NEXT_PUBLIC_WALLETCONNECT_PROJECT_ID: ${NEXT_PUBLIC_WALLETCONNECT_PROJECT_ID:-}
        NEXT_PUBLIC_CHAIN_ID: ${NEXT_PUBLIC_CHAIN_ID:-}
        NEXT_PUBLIC_APP_URL: ${NEXT_PUBLIC_APP_URL:-https://localhost}
    ports:
      - '127.0.0.1:${APP_PORT:-3001}:3000'
    env_file: .env
    extra_hosts:
      - "host.docker.internal:host-gateway"
    environment:
      - TZ=Asia/Shanghai
    restart: unless-stopped
    logging:
      driver: json-file
      options:
        max-size: "50m"
        max-file: "5"
    networks:
      - sub2api-net

networks:
  sub2api-net:
    external: true
```

### 2.4 预检

```bash
# Prisma 迁移记录
docker exec sub2api-postgres psql -U sub2api -d sub2apipay -c \
  'select count(*) as applied, max(finished_at) from _prisma_migrations;'

# 序列重置（DTS 不迁移序列值，幂等）
docker exec -i sub2api-postgres psql -U sub2api -d sub2apipay < /path/to/reset-sequences.sql
```

本次实测：DTS 快照滞后，启动时 `prisma migrate deploy` 自动补齐了 3 个 12 月迁移（`20261203`、`20261204`、`20261207`）。

### 2.5 构建启动

```bash
cd /opt/sub2api-pay-8080-source
./docker-services.sh pay-build
```

`pay-build` 实际执行：`docker compose -p sub2apipay -f docker-compose.yml up -d --build --force-recreate`。输出中的 `[INFO] Main app containers` 段落与 `POSTGRES_PASSWORD is missing` 报错是脚本展示主应用容器时的附加步骤，与 pay 无关。

### 2.6 验证

```bash
docker compose -p sub2apipay ps
docker logs sub2apipay-app-1 --tail 30
curl -s -o /dev/null -w 'HTTP %{http_code}\n' http://127.0.0.1:3001/        # 307 -> /pay

# default target（新主实例）
docker exec sub2apipay-app-1 node -e "
fetch('http://sub2api:18090/api/v1/admin/groups/all', {
  headers: { 'x-api-key': process.env.SUB2API_ADMIN_API_KEY }
}).then(async r => console.log('default', r.status, (await r.text()).slice(0,80)))
"
# app target（宿主机 8080）
docker exec sub2apipay-app-1 node -e "
fetch('http://host.docker.internal:8080/api/v1/admin/groups/all', {
  headers: { 'x-api-key': process.env.SUB2API_ADMIN_API_KEY }
}).then(async r => console.log('app', r.status, (await r.text()).slice(0,80)))
"
```

两个均返回 200 为准。

---

## 3. 部署 sub2api 8080（source-main）

> ⚠️ **2026-12-11 起 8080 已改为 Docker 部署**（镜像 `sub2api-8080:<version>`，compose 项目 `sub2api-8080`）。
> 日常部署与运维请看 **[sub2api-8080-docker.md](sub2api-8080-docker.md)**。
> 本节保留为 source 方式的首次部署记录，也是容器化出问题时的回退方案。

### 3.1 旧服务器运行信息（采集结果）

- 二进位置：`/opt/sub2api/sub2api/backend/bin/server`（`CGO_ENABLED=0` 静态链接，前端已 embed）
- 启动：`/opt/sub2api/source-main.sh restart`（stop → 前端 pnpm build → 后端 make build → 启动）
- env：`SERVER_PORT=8080`、`DATA_DIR=/opt/sub2api/sub2api/deploy/data`、DB 指向 RDS 的 `sub2api` 库
- Redis：`127.0.0.1:6380`，实际是容器 `sub2api-source-redis`（`redis:8-alpine`，卷 `sub2api-source-redis-data`）
- 定价文件：`backend/data/model_pricing.json`（相对进程 cwd=backend）

> 旧服务器上 8080、18090、18081-83 共享同一个 Redis 容器（该容器同时绑定 VPC 地址 `172.25.38.93:6380`），新服务器相应改为共享 `sub2api-redis`，拓扑一致。

### 3.2 工具链（新服务器直接构建）

```bash
# Go 1.26.1（go.mod 要求）
cd /tmp
curl -LO https://go.dev/dl/go1.26.1.linux-amd64.tar.gz
rm -rf /usr/local/go && tar -C /usr/local -xzf go1.26.1.linux-amd64.tar.gz
echo 'export PATH=$PATH:/usr/local/go/bin' > /etc/profile.d/go.sh
export PATH=$PATH:/usr/local/go/bin && go version

# Node 22（Ubuntu 自带 Node 18 不够，Next.js 16 需要 20+）
curl -fsSL https://deb.nodesource.com/setup_22.x | bash -
apt-get install -y nodejs
corepack enable
corepack prepare pnpm@10.30.3 --activate   # 若 corepack 缺失：npm i -g pnpm@10.30.3

apt-get install -y make
```

### 3.3 文件准备

从旧服务器拷贝（经 Mac 中转）：

```bash
# 旧服务器
sudo tar czf /tmp/source-8080-conf.tar.gz   -C /opt/sub2api/sub2api/deploy data
sudo tar czf /tmp/source-8080-backend-data.tar.gz -C /opt/sub2api/sub2api/backend data
# 新服务器
cd /opt/sub2api-pay-8080-source
rm -rf sub2api/deploy/data && tar xzf ~/source-8080-conf.tar.gz -C sub2api/deploy
tar xzf ~/source-8080-backend-data.tar.gz -C sub2api/backend
```

`deploy/data` 必须包含 `config.yaml` 与 `.installed`，否则应用会进入首次安装向导（setup wizard）而不连接数据库。
`backend/data` 包含 `model_pricing.json` 等定价文件，缺失会触发 fallback 并产生 `Local pricing file not found` 告警。

### 3.4 deploy/.env 调整

```bash
cd /opt/sub2api-pay-8080-source/sub2api/deploy
PGPW=$(grep '^POSTGRES_PASSWORD=' /opt/sub2api-infra/postgres/.env | cut -d= -f2-)
REDISPW=$(grep '^REDIS_PASSWORD=' /opt/sub2api-infra/redis/.env | tail -1 | cut -d= -f2-)

sed -i -E "s/^DATABASE_USER=.*/DATABASE_USER=sub2api/" .env
sed -i -E "s/^DATABASE_PASSWORD=.*/DATABASE_PASSWORD=${PGPW}/" .env
sed -i -E "s/^DATABASE_HOST=.*/DATABASE_HOST=127.0.0.1/" .env
sed -i -E "s/^REDIS_HOST=.*/REDIS_HOST=127.0.0.1/" .env
sed -i -E "s/^REDIS_PASSWORD=.*/REDIS_PASSWORD=${REDISPW}/" .env
sed -i 's#^MONITOR_TARGET_API_BASE_URL=.*#MONITOR_TARGET_API_BASE_URL=http://127.0.0.1:18090#' .env
chmod 600 .env
```

### 3.5 config.yaml（monitor 段）

`config.yaml` 的 `monitor` 段在旧环境连接 RDS（`sub2api_latest`、`sub2apipay`）与旧 VPC API 地址；新服务器必须改本地，否则启动时监控模块连接 RDS 私网地址会超时退出：

```bash
cd /opt/sub2api-pay-8080-source/sub2api/deploy
cp data/config.yaml data/config.yaml.bak.$(date +%Y%m%d%H%M%S)
export PGPW=$(grep '^POSTGRES_PASSWORD=' /opt/sub2api-infra/postgres/.env | cut -d= -f2-)

python3 - <<'PY'
import re, os
p='data/config.yaml'; s=open(p).read(); pgpw=os.environ['PGPW']
head, sep, mon = s.partition('\nmonitor:')
mon = mon.replace('host: pgm-0iw3wm52d17li9bc.pgsql.japan.rds.aliyuncs.com', 'host: 127.0.0.1')
mon = mon.replace('port: 5432', 'port: 15432')
mon = mon.replace('user: root_pg', 'user: sub2api')
mon = re.sub(r'password: .*', 'password: ' + pgpw, mon)
mon = re.sub(r'orders_database_url: .*',
  'orders_database_url: postgresql://sub2api:' + pgpw + '@127.0.0.1:15432/sub2apipay?sslmode=disable', mon)
mon = mon.replace('target_api_base_url: "http://172.25.38.93:18090"',
                  'target_api_base_url: "http://127.0.0.1:18090"')
open(p,'w').write(head + sep + mon)
PY
```

### 3.6 构建并启动

```bash
cd /opt/sub2api-pay-8080-source
./source-main.sh build        # 前端 pnpm build + 后端 make build

SOURCE_DATABASE_HOST=127.0.0.1 SOURCE_DATABASE_PORT=15432 \
SOURCE_AUTO_POSTGRES=false SOURCE_USE_DOCKER_POSTGRES=false \
SOURCE_USE_DOCKER_REDIS=false SOURCE_AUTO_REDIS=false \
SOURCE_REDIS_PORT=6380 \
./source-main.sh start-no-build
```

参数含义：

- `SOURCE_AUTO_POSTGRES=false` / `SOURCE_USE_DOCKER_POSTGRES=false`：不启动脚本自带的 5433 PG，直接连宿主机 `127.0.0.1:15432`；
- `SOURCE_USE_DOCKER_REDIS=false` / `SOURCE_AUTO_REDIS=false`：不再创建 `sub2api-source-redis`，共享现有 `sub2api-redis`（`127.0.0.1:6380`，与旧拓扑一致）。

也可用 `restart-no-build` 在二进制已存在时重启。

### 3.7 防火墙（容器 → 宿主机 8080）

pay 容器通过 `host.docker.internal` 访问宿主机 8080，而 8080 是宿主机进程，不享受 Docker 的端口放行规则；UFW 默认 DROP 会拦截：

```bash
ufw allow from 172.17.0.0/16 to any port 8080 proto tcp
ufw allow from 172.18.0.0/16 to any port 8080 proto tcp
ufw reload
```

诊断特征：`dmesg | grep 'UFW BLOCK'` 出现 `SRC=172.18.0.x DST=172.17.0.1 DPT=8080`；容器内 `fetch` 报 `UND_ERR_CONNECT_TIMEOUT`。

### 3.8 验证

```bash
./source-main.sh status
ss -ltnp | grep 8080
curl -s -o /dev/null -w '8080 -> %{http_code}\n' http://127.0.0.1:8080/
tail -n 60 sub2api/tmp/source-main/console.log
```

日志重点：数据库迁移成功、monitor 初始化成功（无 RDS 私网连接超时）、`[Pricing] Loaded N models from data/model_pricing.json`。

数据库连接确认：

```bash
docker exec sub2api-postgres psql -U sub2api -c "
select datname, client_addr, count(*) from pg_stat_activity
where datname in ('sub2api','sub2api_latest','sub2apipay')
group by 1,2 order by 1;"
```

宿主机侧的连接（`client_addr` 为 `172.18.0.1`）同时覆盖三个库，说明 8080 应用与 monitor 模块正常。

---

## 4. 部署过程中遇到的问题汇总

| # | 现象 | 根因 | 处理 |
|---|---|---|---|
| 1 | pay admin 调用 401 `INVALID_TOKEN` | 用 `Authorization: Bearer` 传 admin key，走了 JWT 通道 | 改用 `x-api-key` 头 |
| 2 | `pay-build` 输出 `POSTGRES_PASSWORD is missing` | 脚本展示主应用容器时解析主应用 compose，与 pay 无关 | 忽略 |
| 3 | pay 启动补应用 3 个迁移 | DTS 只同步数据快照，`_prisma_migrations` 落后于代码 | 正常补齐，验证即可 |
| 4 | 8080 启动进入 setup wizard | `deploy/data` 为空（脚本 mkdir），缺 `config.yaml` / `.installed` | 从旧服务器整包拷贝 `deploy/data` |
| 5 | 8080 启动 3 分钟后退出：`dial tcp 172.25.38.92:5432: connection timed out` | monitor 段 `target_database` 指向 RDS，域名在新服务器解析为 VPC 内网 IP | 改为本地 PG（3.5 节） |
| 6 | `[Pricing] Local pricing file not found` | 定价按进程 cwd（`backend/`）相对路径读取 | 拷贝旧服务器 `backend/data` |
| 7 | pay 容器访问 `host.docker.internal:8080` 超时 | UFW 拦截容器到宿主机 INPUT；且 host-gateway 解析为 `172.17.0.1` | 放行 `172.17.0.0/16`、`172.18.0.0/16` 到 8080 |
| 8 | pay 调 8080 返回 401 `INVALID_ADMIN_KEY` | pay env 中 app target 的 key 是过期值 `...2777` | 旧服务器实测 `...2781` 有效，更新 pay env 并重建容器 |
| 9 | Node/corepack 缺失 | 系统只有 Ubuntu 自带 Node 18 | NodeSource 安装 Node 22 + corepack pnpm |
| 10 | 渠道代理 iframe 提示「会话已过期」，接口返回 401 `TOKEN_REVOKED` | **预期行为，不是 bug**。8080 连 `sub2api` 库、18090 连 `sub2api_latest` 库；两库 `users` 均无 `token_version` 列，8080 侧版本恒为 0，而 18090 签发的是 `email+password_hash` 指纹版本，校验必然不通过 | 保持现状：渠道代理需在嵌入页用 sub2api 账号重新登录。**不要给 8080 打「跳过 TokenVersion 校验」的补丁**（曾尝试并已回滚），也不要给两库补 `token_version` 列 |
| 11 | `restart-no-build` 报 `container name "/sub2api-postgres" is already in use` | `.env` 中 `DATABASE_PORT=5432`、实际 PG 在 `127.0.0.1:15432`；脚本在 `SOURCE_USE_DOCKER_POSTGRES=true` 时默认用 5433，连不上就尝试用 compose（项目名 `sub2api`）另起一个 PG，与现有容器撞名 | `.env` 固定 `DATABASE_PORT=15432`、`SOURCE_DATABASE_PORT=15432`、`SOURCE_AUTO_POSTGRES=false`、`SOURCE_REDIS_PORT=6380`、`SOURCE_AUTO_REDIS=false`（见 5.1）；并清理遗留容器/空卷 |
| 12 | Docker 部署后 `[ModelQuality] ... Get "http://127.0.0.1:18090": connection refused` | `.env` 里 `MONITOR_TARGET_API_BASE_URL` 是环境变量，优先级高于 `config.docker.yaml` 的 monitor 段 | compose `environment` 显式覆盖 `MONITOR_TARGET_API_BASE_URL=http://sub2api:18090`（容器名 18090） |
| 13 | 容器启动报 `not a directory: Are you trying to mount a directory onto a file` | `data/config.docker.yaml` 不存在时 Docker 先创建了同名目录 | `rmdir data/config.docker.yaml` 后生成文件再 `up` |

---

## 5. 运维操作

### 5.1 启停与状态

**8080（Docker，当前方式）**

```bash
cd /opt/sub2api-pay-8080-source/sub2api
docker compose -p sub2api-8080 -f deploy/docker-compose.8080.yml ps
docker logs --tail 200 -f sub2api-8080
docker compose -p sub2api-8080 -f deploy/docker-compose.8080.yml restart
```

完整说明见 [sub2api-8080-docker.md](sub2api-8080-docker.md)。

**8080（source，仅回退方式）**

```bash
cd /opt/sub2api-pay-8080-source
./source-main.sh status          # 进程/PID/监听/db/redis
./source-main.sh stop
./source-main.sh start-no-build  # 端口覆盖已写入 deploy/.env，见下
```

`sub2api/deploy/.env` 必须包含以下配置（否则脚本会尝试另起 PG 并撞 `sub2api-postgres` 容器名）：

```ini
DATABASE_PORT=15432
SOURCE_DATABASE_PORT=15432
SOURCE_USE_DOCKER_POSTGRES=false
SOURCE_AUTO_POSTGRES=false
SOURCE_REDIS_PORT=6380
SOURCE_USE_DOCKER_REDIS=false
SOURCE_AUTO_REDIS=false
```

> `SOURCE_AUTO_*=false` 的作用：目标端口不可达时直接报错退出，而不是悄悄拉起一个空库。
> 若曾误触发，检查并清理遗留的 `*_sub2api-postgres` 容器和 `sub2api_postgres_data` 空卷。
./source-main.sh logs            # tail -f console.log
```

**pay**

```bash
cd /opt/sub2api-pay-8080-source/sub2apipay
docker compose -p sub2apipay ps
docker compose -p sub2apipay restart
docker compose -p sub2apipay up -d --force-recreate     # 仅改 env 时
docker logs -f sub2apipay-app-1
```

**全部组件**

```bash
docker ps --filter name=sub2api --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'
cd /opt/sub2api-18090 && docker compose up -d
for p in 18081 18082 18083; do docker compose -p sub2api-$p -f /opt/sub2api-$p/docker-compose.yml up -d; done
```

### 5.2 更新发布

**pay 源码更新**

```bash
cd /opt/sub2api-pay-8080-source/sub2apipay
git pull        # 或按发布方式更新代码
cd ..
./docker-services.sh pay-build
```

**8080 源码更新**

```bash
cd /opt/sub2api-pay-8080-source
git pull
./source-main.sh restart        # 自动构建并重启；构建时间较长
# 或：./source-main.sh build && ./source-main.sh stop && ./source-main.sh start-no-build
```

> 8080 已改为 Docker 部署，日常更新请用 [sub2api-8080-docker.md](sub2api-8080-docker.md) 第 5.3 节；
> 上面的 source 流程仅作为回退方式。

### 5.3 备份

```bash
# PostgreSQL 三库（每日）
mkdir -p /opt/backup
for db in sub2api sub2api_latest sub2apipay; do
  docker exec sub2api-postgres pg_dump -U sub2api -Fc "$db" > /opt/backup/${db}-$(date +%F).dump
done

# Redis（AOF 运行中可持续备份，或定期 BGSAVE 后拷 dump.rdb）
docker exec -e REDISCLI_AUTH=$(grep '^REDIS_PASSWORD=' /opt/sub2api-infra/redis/.env | tail -1 | cut -d= -f2-) \
  sub2api-redis redis-cli bgsave
cp /opt/sub2api-infra/data/redis/appendonlydir/* /opt/backup/redis-$(date +%F)- 2>/dev/null || true

# 配置
tar czf /opt/backup/conf-$(date +%F).tar.gz \
  /opt/sub2api-pay-8080-source/sub2api/deploy/.env \
  /opt/sub2api-pay-8080-source/sub2api/deploy/data/config.yaml \
  /opt/sub2api-pay-8080-source/sub2apipay/.env \
  /opt/sub2api-18090 /opt/sub2api-18081 /opt/sub2api-18082 /opt/sub2api-18083 \
  /opt/sub2api-infra/postgres/.env /opt/sub2api-infra/redis/.env
```

### 5.4 健康检查

```bash
curl -s -o /dev/null -w '5173  %{http_code}\n' http://127.0.0.1:5173/
curl -s -o /dev/null -w '18090 %{http_code}\n' http://127.0.0.1:18090/
for p in 18081 18082 18083; do curl -s -o /dev/null -w "$p %{http_code}\n" http://127.0.0.1:$p/; done
curl -s -o /dev/null -w '8080  %{http_code}\n' http://127.0.0.1:8080/
curl -s -o /dev/null -w '3001  %{http_code}\n' http://127.0.0.1:3001/

docker exec sub2api-postgres pg_isready -U sub2api
docker exec -e REDISCLI_AUTH=$(grep '^REDIS_PASSWORD=' /opt/sub2api-infra/redis/.env | tail -1 | cut -d= -f2-) \
  sub2api-redis redis-cli ping
```

### 5.5 常见故障排查

| 现象 | 排查方向 |
|---|---|
| 8080 未监听、进程已退出 | `tail console.log`：setup wizard（data 缺失）、monitor 连接超时、DB/Redis 认证失败 |
| 8080 监听但 curl 000 | `ss -ltnp`、进程 cwd、`./source-main.sh status` |
| pay 502/无法登录 | `docker logs sub2apipay-app-1`、`DATABASE_URL` 主机、Prisma 迁移 |
| pay 调 sub2api 401 | header 必须是 `x-api-key`；key 与库中 `settings.admin_api_key` 一致 |
| duplicate key 报错 | 序列未重置（DTS 后必须执行 reset-sequences.sql） |
| 容器连宿主机端口超时 | UFW 放行对应网段（5.7） |
| Redis WRONGPASS | `.env` 密码重复行，取 `tail -1` |
| 定价模型数偏少 | `backend/data/model_pricing.json` 是否存在且可读 |

### 5.6 自启动说明（当前状态）

| 组件 | 重启后是否自动恢复 |
|---|---|
| Docker 容器（sub2api-8080、sub2api、18081-83、pay、PG、Redis、5173） | ✅ `restart: unless-stopped` |
| Nginx（`nginx-openllm.service`） | ✅ 已启用，`Type=forking` + `Restart=on-failure` |
| 8080 source 进程（回退方式） | ❌ 需手工 `start-no-build` |

8080 的启停、更新统一走 Docker compose，见 [sub2api-8080-docker.md](sub2api-8080-docker.md)；
`/etc/systemd/system/sub2api-8080.service` 不再需要。

### 5.7 端口与防火墙现状

| 端口 | 绑定 | UFW |
|---|---|---|
| 22 | 公网 | allow |
| 80 / 443 | 公网（Nginx） | allow |
| 15432 | `127.0.0.1` | 不需要 |
| 6380 | `127.0.0.1` | 不需要 |
| 8080 | `127.0.0.1`（容器 `sub2api-8080`） | 不需要 |
| 18090 / 18081-83 / 3001 / 5173 | `127.0.0.1` | 不需要 |

### 5.8 敏感信息

- `sub2api/deploy/.env`、`sub2apipay/.env`、`config.yaml` 均含生产密钥，权限保持 `600`；
- 迁移期间曾有明文凭据出现在聊天/文档中，建议切换完成后统一轮换（DB、Redis、Stripe/Airwallex、链上私钥、admin key）；
- 仓库中 `*.env` 已被 `.gitignore` 忽略，提交前用 `git status` 确认未误加。

---

## 6. 当前状态快照（2026-12-11）

- sub2apipay：容器运行中，app target 已改为 `http://sub2api-8080:8080`，容器内健康检查互通；
- 8080：**Docker 运行中**（`sub2api-8080:0.1.104`，healthy，`127.0.0.1:8080`），monitor 指向容器名，定价 322 models；
- 测试域：`test.openllm.shop`、`test-app`、`test-pay` 200，`test-api` 正常（LE 证书，2027-03-11 到期）；
- 续期 hook 暂缓（计划改用商业证书）；8080 不再需要 systemd 单元；
- 待办：Nginx systemd 自启动 → 生产 Nginx 配置 → 5173 `BUILD_ENV=prod` 重建 → 双库/Redis 重同步 → DNS 切换（见 [../CUTOVER.md](../CUTOVER.md)）。

---

## 7. openllm 前端镜像（5173）与切流重建

> ⚠️ **2026-12-10 起，`openllm-shop-c:latest` 是临时 test 构建**（`BUILD_ENV=test`，`NEXT_PUBLIC_DOMAIN=https://test.openllm.shop`）。正式切流前必须重建生产镜像。

`NEXT_PUBLIC_*` 变量在 `pnpm build` 时写死进前端 bundle，**容器运行时修改 env 不生效**。Dockerfile 根据 `BUILD_ENV` 选择环境文件：

```
RUN cp .env.${BUILD_ENV} .env.production
```

| 用途 | 构建参数 | 前端调用域名 | API 路径 |
|---|---|---|---|
| 测试（当前运行） | `BUILD_ENV=test` | `https://test.openllm.shop` | `/api/v1`（同源） |
| 生产（切流时必须） | `BUILD_ENV=prod` | `https://openllm.shop` | `/api/v1`（同源） |

### 7.1 构建测试镜像（当前状态）

```bash
cd /opt/openllm-shop-c

# 备份生产镜像
docker tag openllm-shop-c:latest openllm-shop-c:prod-$(date +%Y%m%d)

# .env.test 指向测试域
cat > .env.test <<'EOF'
NEXT_PUBLIC_ENV=test
NEXT_PUBLIC_API_BASE_URL=/api/v1
NEXT_PUBLIC_DOMAIN=https://test.openllm.shop
NEXT_PUBLIC_API_REWRITE_DOMAIN=https://test.openllm.shop
EOF

# 临时切换构建环境
sed -i 's/- BUILD_ENV=prod/- BUILD_ENV=test/' docker/docker-compose.production.yml
docker compose -f docker/docker-compose.production.yml -p openllm-shop-c build
docker compose -f docker/docker-compose.production.yml -p openllm-shop-c up -d

# 构建完成后把 compose 默认值改回生产（镜像已是 test）
sed -i 's/- BUILD_ENV=test/- BUILD_ENV=prod/' docker/docker-compose.production.yml

# 验证 bundle 内是测试域
docker exec openllm-shop-c sh -c "grep -rl 'test.openllm.shop' .next/static | head"
```

### 7.2 切流时重建生产镜像（必办）

```bash
cd /opt/openllm-shop-c

# 1) 确认 .env.prod 内容正确（应为同源相对路径 + 生产域名）
grep -E '^NEXT_PUBLIC_(DOMAIN|API_BASE_URL|API_REWRITE_DOMAIN)=' .env.prod

# 2) compose 的 BUILD_ENV 已恢复为 prod，直接构建
docker compose -f docker/docker-compose.production.yml -p openllm-shop-c build
docker compose -f docker/docker-compose.production.yml -p openllm-shop-c up -d

# 3) 验证：bundle 内不应再有 test 域名，应包含生产域名
docker exec openllm-shop-c sh -c "grep -rl 'test.openllm.shop' .next/static | head"   # 应无输出
docker exec openllm-shop-c sh -c "grep -rl 'https://openllm.shop' .next/static | head"
curl -s -o /dev/null -w 'home: %{http_code}\n' https://openllm.shop/home
```

**忘记重建的后果**：生产域名上线后，页面内的登录、注册、充值等请求仍会发往 `https://test.openllm.shop`，导致登录失败、支付异常。

### 7.3 快速回退到旧生产镜像

```bash
docker tag openllm-shop-c:prod-<日期> openllm-shop-c:latest
docker compose -f docker/docker-compose.production.yml -p openllm-shop-c up -d
```

（不需要重新 build，`up -d` 会使用 `latest` 指向的镜像。）

### 7.4 其他注意

- `src/components/login/LoginColumn.tsx` 中 Google OAuth 地址硬编码为 `https://openllm.shop/api/v1/auth/oauth/google/start`，测试域点击会跳生产，正式上线后无影响，建议后续改为相对路径；
- `.env.test` 原有值（`192.168.110.100`、`openllm.traderslife.xyz`）已过期，本次已替换。

---

## 8. 相关文件

| 文件 | 说明 |
|---|---|
| `sub2apipay.DEPLOY.md` | pay 首次部署的详细记录（与本文互补） |
| `../nginx/nginx-test-domain.config` | 测试域 Nginx 配置 |
| `../nginx/test-proxy-common.conf` | 公共代理头片段 |
| `../postgres-sequence-reset.md` | DTS 序列问题与修复 |
| `../redis-migration.md` | Redis RDB 迁移流程 |
