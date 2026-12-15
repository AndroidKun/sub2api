# sub2apipay 部署记录（源码方式 → 新服务器）

> 源：东京 ECS `47.245.54.147`，`/opt/sub2api/sub2apipay`，容器 `sub2apipay-app-1`（`0.0.0.0:3001->3000`），数据库为阿里云 RDS `sub2apipay`
> 目标：`sm99x13-02`（38.150.116.213），源码 `/opt/sub2api-pay-8080-source`，容器 `sub2apipay-app-1`（`127.0.0.1:3001->3000`），数据库为本地 `sub2api-postgres` 的 `sub2apipay` 库
> 执行日期：2026-12-10

---

## 1. 结果摘要

| 项目 | 结果 |
|---|---|
| 构建方式 | 源码构建（`./docker-services.sh pay-build`），镜像 `sub2apipay-app` |
| 容器 | `sub2apipay-app-1`，`127.0.0.1:3001->3000`，restart unless-stopped |
| 数据库 | 本地 `sub2api-postgres:5432` 的 `sub2apipay` 库（不再使用内置 db 容器、不再连 RDS） |
| Prisma 迁移 | 17 个迁移全部应用（其中 3 个 12 月迁移 DTS 未同步，启动时补齐） |
| 序列 | 已按 DTS 方案重置 |
| 页面 | `GET /` → `307 /pay`，`Ready in 104ms` |
| 主实例联通 | `x-api-key` 调 `http://sub2api:18090/api/v1/admin/groups/all` → `HTTP 200` |

---

## 2. 架构变化

| 项目 | 旧（ECS） | 新 |
|---|---|---|
| 数据库 | 阿里云 RDS `pgm-0iw3...` | `sub2api-postgres` 容器（共享 `sub2api-net`） |
| sub2api 地址 | `http://172.25.38.93:18090`（VPC 内网） | `http://sub2api:18090`（容器名，同网络 DNS） |
| 多目标路由 | default + `app.openllm.shop → 172.25.38.93:8080` | 仅 default（legacy 8080 未迁移，见遗留事项） |
| 端口绑定 | `0.0.0.0:3001` | `127.0.0.1:3001`（对外由后续 Nginx 接入） |
| 构建参数 | 只传 `DOCKER_IMAGE_PREFIX` | 补传 `NEXT_PUBLIC_APP_URL / CHAIN_ID / WALLETCONNECT_PROJECT_ID` |

> 说明：旧 compose 未传 `NEXT_PUBLIC_*`，前端构建时回退到 `https://localhost`。本次改为 build 时正确注入，`NEXT_PUBLIC_*` 必须在构建前存在于 `.env`，运行时的 `.env` 对前端 bundle 不生效。

---

## 3. 部署前采集（旧服务器）

```bash
# 定位源码与线上 .env
sudo find /opt -maxdepth 3 -type d -name 'sub2apipay*'
sudo ls -l /opt/sub2api-runtime/backups/ | grep -i pay

# 确认端口映射与运行状态
sudo docker ps --filter name=pay --format 'table {{.Names}}\t{{.Ports}}\t{{.Status}}'

# 确认是否有 uploads 数据目录（决定是否挂载）
sudo find /opt -maxdepth 4 -type d -name uploads

# 导出线上 .env（备份文件是 11 月的，以线上为准）
sudo cp /opt/sub2api/sub2apipay/.env /tmp/pay.env.prod
sudo chmod 644 /tmp/pay.env.prod
```

实测：源码 `/opt/sub2api/sub2apipay`，容器 `0.0.0.0:3001->3000`，无 uploads 目录（新部署不需要挂载）。

传输到新服务器：

```bash
# Mac 中转
scp root@47.245.54.147:/tmp/pay.env.prod ~/
scp ~/pay.env.prod ops@38.150.116.213:~/
```

---

## 4. 配置调整（新服务器）

### 4.1 .env

```bash
cd /opt/sub2api-pay-8080-source/sub2apipay
cp ~/pay.env.prod .env
chmod 600 .env
cp .env .env.bak.$(date +%Y%m%d%H%M%S)

ADMIN_KEY=$(grep '^SUB2API_ADMIN_API_KEY=' .env | head -1 | cut -d= -f2- | tr -d '"')
PGPW=$(grep '^POSTGRES_PASSWORD=' /opt/sub2api-infra/postgres/.env | cut -d= -f2-)

sed -i '/^DATABASE_URL=/d;/^SUB2API_BASE_URL=/d;/^SUB2API_TARGETS_JSON=/d;/^APP_PORT=/d' .env

cat >> .env <<EOF
APP_PORT=3001
DATABASE_URL=postgresql://sub2api:${PGPW}@sub2api-postgres:5432/sub2apipay
SUB2API_BASE_URL="http://sub2api:18090"
SUB2API_TARGETS_JSON='{"default":{"baseUrl":"http://sub2api:18090","adminApiKey":"${ADMIN_KEY}"}}'
EOF
```

关键变更：

| 键 | 旧值 | 新值 |
|---|---|---|
| `DATABASE_URL` | 阿里云 RDS | `postgresql://sub2api:<本地PG密码>@sub2api-postgres:5432/sub2apipay` |
| `SUB2API_BASE_URL` | `http://172.25.38.93:18090` | `http://sub2api:18090` |
| `SUB2API_TARGETS_JSON` | default + `app.openllm.shop` | 仅 default |
| `APP_PORT` | 未显式设置 | `3001` |

注意：旧 `.env` 存在历史重复段（`PAYMENT_PROVIDERS`、`NEXT_PUBLIC_APP_URL` 各出现两次且值相同），dotenv 后者覆盖前者，无影响；`DATABASE_URL` / `SUB2API_BASE_URL` / `SUB2API_TARGETS_JSON` 已由 sed 去重。

`.env` 含 Stripe/Airwallex 密钥，权限固定 600，不进入镜像（`.dockerignore` 已排除 `.env`）。

### 4.2 docker-compose.yml

去掉内置 db 服务，接入外部网络，绑定 loopback：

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

校验：

```bash
docker compose -p sub2apipay config >/dev/null && echo COMPOSE_OK
```

---

## 5. 启动前预检

```bash
# 1) DTS 同步过来的 Prisma 迁移记录
docker exec sub2api-postgres psql -U sub2api -d sub2apipay -c \
  'select count(*) as applied, max(finished_at) as latest from _prisma_migrations;'

# 2) 序列重置（幂等；DTS 不迁移序列当前值）
docker exec -i sub2api-postgres psql -U sub2api -d sub2apipay <<'SQL'
DO $$
DECLARE r record; maxval bigint; seqname text;
BEGIN
  FOR r IN
    SELECT n.nspname AS sch, c.relname AS tbl, a.attname AS col,
           pg_get_expr(d.adbin, d.adrelid) AS def
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
    JOIN pg_attrdef d ON d.adrelid = c.oid AND d.adnum = a.attnum
    WHERE c.relkind = 'r'
      AND n.nspname NOT IN ('pg_catalog','information_schema')
      AND pg_get_expr(d.adbin, d.adrelid) LIKE 'nextval(%'
  LOOP
    seqname := substring(r.def from 'nextval\(''([^'']+)''');
    EXECUTE format('SELECT max(%I) FROM %I.%I', r.col, r.sch, r.tbl) INTO maxval;
    IF maxval IS NOT NULL THEN
      EXECUTE format('SELECT setval(%L, %s, true)', seqname, maxval);
      RAISE NOTICE 'setval % (%) -> %', r.tbl, seqname, maxval;
    END IF;
  END LOOP;
END $$;
SQL
```

实测：启动时 Prisma 报 `Only 14 migrations found` 之外的 3 个新迁移（`20261203`、`20261204`、`20261207`）尚未应用，说明 DTS 快照滞后于最新代码，`start.sh` 的 `prisma migrate deploy` 自动补齐。**如果生产数据库已由旧容器升级过，新库迁移记录会更全，这一步自然为空操作。**

---

## 6. 构建启动

```bash
cd /opt/sub2api-pay-8080-source
git log -1 --oneline
./docker-services.sh pay-build
```

`pay-build` 的实际动作：在 `sub2apipay/` 下执行
`docker compose -p sub2apipay -f docker-compose.yml up -d --build --force-recreate`。

构建完成后：

```bash
cd /opt/sub2api-pay-8080-source/sub2apipay
docker compose -p sub2apipay ps
docker logs sub2apipay-app-1 --tail 40 | grep -iE 'prisma|migrat|ready|listen|error|warn'
```

实测日志：

```
Loaded Prisma config from prisma.config.ts.
Running database migrations...
17 migrations found in prisma/migrations
Applying migration `20261203100000_harden_crypto_transaction_claims`
Applying migration `20261204153000_add_wallet_binding_and_expected_payer`
Applying migration `20261207154500_allow_multiple_wallets_per_user`
All migrations have been successfully applied.
Migrations complete.
Starting application...
✓ Ready in 104ms
Order timeout scheduler started
Crypto reconcile scheduler started
```

---

## 7. 验证

```bash
# 1) 首页跳转（307 → /pay 属正常设计）
curl -sI http://127.0.0.1:3001/ | grep -iE '^(HTTP|location)'

# 2) 运行期日志
docker logs sub2apipay-app-1 --since 5m 2>&1 | grep -viE 'prisma|^$' | tail -30

# 3) 数据库表数量
docker exec sub2api-postgres psql -U sub2api -d sub2apipay -c \
  "select count(*) as tables from information_schema.tables where table_schema='public';"

# 4) 调主实例 admin API（注意用 x-api-key，不是 Bearer）
docker exec sub2apipay-app-1 node -e "
fetch(process.env.SUB2API_BASE_URL + '/api/v1/admin/groups/all', {
  headers: { 'x-api-key': process.env.SUB2API_ADMIN_API_KEY }
}).then(async r => console.log('HTTP', r.status, (await r.text()).slice(0, 300)))
  .catch(e => console.error('ERR', e.message))
"
```

实测结果：

- `HTTP/1.1 307 Temporary Redirect`，`location: /pay`；
- 日志无报错，两个调度器正常启动；
- `sub2apipay` 库 10 张表；
- `HTTP 200` 返回 groups JSON。

---

## 8. 坑与说明

1. **admin API 认证头**：pay 的 `src/lib/sub2api/client.ts` 使用 `x-api-key: <admin-api-key>`；`Authorization: Bearer` 是管理员 JWT 通道。用 Bearer 传 admin key 会得到 `401 INVALID_TOKEN`，不是配置错误。
2. **`docker-services.sh pay-build` 附带报错**：脚本在展示「Main app containers」时会解析主应用 compose，因当前 shell 缺 `POSTGRES_PASSWORD` 输出 `error while interpolating ... required variable POSTGRES_PASSWORD is missing a value`。与 pay 无关，pay 构建/启动已成功；后续可修脚本或在该步骤注入 env。
3. **迁移补齐**：DTS 只同步数据快照，`_prisma_migrations` 可能落后于代码；`start.sh` 每次启动执行 `prisma migrate deploy`，新库上是安全的补齐操作。
4. **序列**：DTS 重建表丢失序列 `OWNED BY` 且不迁移序列值，pay 库也有同样问题，已统一重置（见 [reset-sequences.sql](../reset-sequences.sql)）。
5. **没有 uploads**：旧服务器无 uploads 数据目录，因此新 compose 不挂载 `./uploads`。
6. **`NEXT_PUBLIC_*` 构建期注入**：`NEXT_PUBLIC_APP_URL=https://pay.openllm.shop/`、`NEXT_PUBLIC_CHAIN_ID=56`、`NEXT_PUBLIC_WALLETCONNECT_PROJECT_ID=0336...` 由 compose build args 从 `.env` 传入；修改后必须 `pay-build` 重新构建才生效。

---

## 9. 遗留事项

1. **`app.openllm.shop` 目标**：旧配置映射到 legacy 8080（`sub2api` 库、不同 admin key），该实例未迁移。流量切换前需决定：迁移 legacy、或确认 app.openllm.shop 不再产生支付、或将其指向合适后端后补回 `SUB2API_TARGETS_JSON`。
2. **对外暴露**：当前只监听 `127.0.0.1:3001`，需在 Nginx 迁移（任务 4）时配置 `pay.openllm.shop` 反代并启用 TLS。
3. **密钥轮换**：`.env` 中的 Stripe/Airwallex/链上私钥等均为生产值，曾以明文形式在迁移过程中转存，建议切换完成后按需轮换。
4. **旧服务器 pay 仍在运行**：DNS 未切换前新旧并存，两边都会写各自的数据库；切换瞬间需注意进行中的订单。

---

## 10. 回滚

新服务器上：

```bash
cd /opt/sub2api-pay-8080-source/sub2apipay
cp .env.bak.<时间戳> .env
cp docker-compose.yml.bak docker-compose.yml
docker compose -p sub2apipay up -d --force-recreate
```

回滚后 `DATABASE_URL` 恢复为 RDS，容器重新连接旧库；如需彻底移除，`docker compose -p sub2apipay down` 即可（不使用 volume，数据都在外部 PG）。

---

## 11. 相关文件

| 文件 | 说明 |
|---|---|
| `.env` | 线上配置副本（本地副本中 RDS 密码已脱敏，**勿提交仓库**） |
| `docker-compose.yml` | 旧服务器实际使用的 compose（仅 build + 端口） |
| `sub2apipay.DEPLOY.md` | 本文档 |
| `../postgres-sequence-reset.md` | DTS 序列问题与修复 |
| `../redis-migration.md` | Redis 迁移记录 |
