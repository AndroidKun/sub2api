# 切流手册：测试域验证 → 生产域名切换

> 目标：把 `openllm.shop` / `app.openllm.shop` / `pay.openllm.shop` / `api.openllm.shop` / `api-check.openllm.shop`
> 从东京 ECS（`47.245.54.147`）切到新服务器（`sm99x13-02` / `38.150.116.213`）。
> 关联文档：[postgres-sequence-reset.md](postgres-sequence-reset.md)、[redis-migration.md](redis-migration.md)、
> [postgres-logical-replication.md](postgres-logical-replication.md)（官方逻辑复制备选方案）、
> [postgres-logical-replication-runbook.md](postgres-logical-replication-runbook.md)（逻辑复制操作手册）、
> [test-domain-dns-drill.md](test-domain-dns-drill.md)（正式切流前的 test 域名独立完整演练）、
> [database-backup-dr.md](database-backup-dr.md)（切流后数据库灾备与备份方案）、
> [sub2api-pay-8080/sub2api-8080-and-pay.DEPLOY.md](sub2api-pay-8080/sub2api-8080-and-pay.DEPLOY.md)、
> [nginx/nginx-ops.md](nginx/nginx-ops.md)、[ARCHITECTURE.md](ARCHITECTURE.md)。

---

## 当前状态（2026-12-11）

- 已部署：PG/Redis、18090、18081-83、8080（Docker `0.1.104`）、pay、5173（**测试构建**）、Nginx（systemd `nginx-openllm`）；
- 已完成收尾：遗留容器/空卷清理、Nginx 自启动、18090 `.env` 去重、`test-api` 换 Let's Encrypt；防火墙基线加固；
- 监控告警已上线：Prometheus 17 条规则 → Alertmanager → Lark，链路已验证；`monitor.openllm.shop` 灰云 + LE 证书 + IP 白名单；
- 待办：重启演练（0.5）、pay 端到端、生产 Nginx、`api` 证书（Sectigo）、5173 生产镜像、DNS 切换、Feishu 报表任务迁移；
- 待办（告警优化，2026-12-15 记录）：容器处于**非正常运行状态**（stop/paused/exited）时触发告警。
  现状 `ContainerMissing` 仅检测容器被删除，`docker stop` 后 1 分钟即自动恢复，覆盖不到停机场景。

## 切流范围（已确认 2026-12-11）

**全量切流，旧的两台服务器切流完成后完全下掉。** 最终只迁移以下域名：

| 域名 | 后端 | 切流动作 |
|---|---|---|
| `openllm.shop` | 5173 + 8080 + 18090 | 5173 需 `BUILD_ENV=prod` 重建 |
| `app.openllm.shop` | 8080（legacy Docker） | 直接切 |
| `api-check.openllm.shop` | 8080 + LE 证书 | 复制/重签 LE 证书到新服务器 |
| `api.openllm.shop` | `openllm_api`：**仅本机 18081-83** | Sectigo 证书；删除远端节点 |
| `pay.openllm.shop` | 3001 | 确认 `pay.sproutlife.net` 是否保留 |
| `monitor.openllm.shop` | 3000 | 已完成（灰云 + 白名单） |

**明确不迁移、可直接删除的**：

- `traderslife` 全系：`app/admin/apikey/abc.traderslife.xyz`（backend 8081、3310、远端池）；
- `molong.shop`（5174）；
- 已废弃的五个域名：`grok-conversion.openllm.shop`（8000）、`newapi.openllm.shop`（38080）、`cpa.openllm.shop`（8317）、`video.easylife.work`（8567）、`drama.easylife.work`（53210）。

**`openllm_api` 上游只保留新服务器本机**：

```nginx
upstream openllm_api {
    zone openllm_api 64k;
    least_conn;
    server 127.0.0.1:18081 weight=1 max_fails=3 fail_timeout=10s;
    server 127.0.0.1:18082 weight=1 max_fails=3 fail_timeout=10s;
    server 127.0.0.1:18083 weight=1 max_fails=3 fail_timeout=10s;
    keepalive 64;
}
```

> 风险：旧生产池实际有 4 个活跃副本（旧网关本机 + `172.25.38.90` 三副本），切流后只剩 3 个。
> 切流前需要确认新服务器 CPU/内存/带宽能承载全量 API 流量；不够则先扩容副本或升配。

---

## 0. 立即收尾（不涉及切流，可先做）

### 0.1 清理误创建的容器与空卷（✅ 已完成 2026-12-11）

```bash
# 确认为 Created 状态、无 compose 项目标签后删除
docker inspect 53b2e6a9a0e7_sub2api-postgres \
  --format 'status={{.State.Status}} project={{index .Config.Labels "com.docker.compose.project"}} mounts={{range .Mounts}}{{.Name}} {{end}}'

docker rm 53b2e6a9a0e7_sub2api-postgres
docker volume rm sub2api_postgres_data
```

### 0.2 证书续期自动 reload（暂缓）

已决定后续改用商业证书，本节暂不配置。注意 `test-api.openllm.shop` 当前是 LE 证书（2027-03-11），
certbot 会自动续期，但续期后需要 reload Nginx 才生效；若继续使用 LE，补上：

```bash
mkdir -p /etc/letsencrypt/renewal-hooks/deploy
cat > /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh <<'EOF'
#!/bin/sh
nginx -t -c /etc/nginx/nginx-active.conf && nginx -s reload -c /etc/nginx/nginx-active.conf
EOF
chmod +x /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh
```

### 0.3 Nginx systemd 自启动（✅ 已完成 2026-12-11）

8080 已改为 Docker 部署（`restart: unless-stopped`），不再需要 systemd 单元。
Nginx 仍由手工 `nginx -c` 启动，**服务器重启后不会恢复**。单元文件见 `deploy/new_server/systemd/nginx-openllm.service`。

```bash
# 1) 安装单元
install -m 644 /path/to/nginx-openllm.service /etc/systemd/system/nginx-openllm.service

# 2) Nginx：用 active 软链指向当前生效配置
ln -sfn /etc/nginx/nginx-test-domain.config /etc/nginx/nginx-active.conf

# 3) 停掉手工 Nginx，避免与 systemd 抢端口
nginx -s quit -c /etc/nginx/nginx-test-domain.config
systemctl disable --now nginx 2>/dev/null || true    # 发行版默认单元，避免冲突

# 4) 启动并设置开机自启
systemctl daemon-reload
systemctl enable --now nginx-openllm

# 5) 验证
systemctl status nginx-openllm --no-pager
ss -lntp | grep -E ':(80|443|8080)\b'
```

> 8080 的启停、更新统一走 Docker compose，见 [sub2api-pay-8080/sub2api-8080-docker.md](sub2api-pay-8080/sub2api-8080-docker.md)。

### 0.4 整理 18090 的 `.env` 重复段（✅ 已完成 2026-12-11）

```bash
# 先看重复键（同名键出现多次，docker compose env_file 以最后一条为准）
grep -vE '^\s*(#|$)' /opt/sub2api-18090/.env | cut -d= -f1 | sort | uniq -d
```

备份后将重复键合并为一条（保留生效值），再 `docker compose up -d --force-recreate`。

### 0.5 重启演练（已决定跳过，改为静态检查）

> 2026-12-15 决定：为缩短切流窗口、避免影响正在进行的 DTS 同步，**不做真实重启演练**，
> 改为检查 restart 策略与单元启用状态。残余风险：首次真实重启（意外宕机或日后维护）
> 时可能发现某个组件未自恢复，届时按下面清单补齐。

静态检查：

```bash
# 所有容器的重启策略（应为 unless-stopped 或 always）
docker inspect -f '{{.Name}} -> {{.HostConfig.RestartPolicy.Name}}' $(docker ps -aq)

# 关键单元是否 enabled
systemctl is-enabled nginx-openllm pg-whitelist certbot.timer

# compose 中 restart 声明
grep -rn 'restart:' /opt/sub2api-18090/*.yml /opt/sub2api-1808*/*.yml \
  /opt/sub2api-8080/*.yml /opt/sub2api-infra/postgres/*.yml \
  /opt/sub2api-infra/redis/*.yml /opt/sub2api-infra/monitoring/*.yml 2>/dev/null
```

必须满足的恢复条件（重启后备查）：

| 组件 | 依赖 |
|---|---|
| `sub2api-postgres`、`sub2api-redis` | `restart: unless-stopped` |
| `sub2api-8080` | compose `restart: unless-stopped` |
| `sub2api`（18090）、`sub2api-18081/82/83` | 各 compose 的 restart 策略 |
| `sub2apipay-app-1`、`openllm-shop-c` | compose restart 策略 |
| `nginx-openllm.service`、`pg-whitelist.service`、`certbot.timer` | systemd enabled |

注意：业务容器是用 `docker stop` 手工停的，`unless-stopped` 语义下重启后**保持停止**，
这是切流窗口期望的行为；PG/Redis/监控会随 Docker 自动恢复。

---

## 1. 切流前提

- 测试域全链路验证通过（5173 / 8080 legacy / pay / api / 机器人 / 充值，渠道代理需登录属正常）；
- 新服务器三副本 `18081-18083`、`18090`、`8080`（Docker）、`pay`、`5173` 全部 healthy；
- **三库同步已切换为 PostgreSQL 官方逻辑复制**（2026-12-16，见 [postgres-logical-replication.md](postgres-logical-replication.md)）：
  三个库各一个 publication + subscription，`copy_data = true` 完成全量并持续增量；
  结构由源端 `pg_dump --schema-only` 铺底（62 / 123 / 10 张表），逻辑复制**不同步序列**，切流后仍按第 3 节重置；
  `sub2api` 与 `sub2api_latest` 是两个不同的用户群体，不做合并或一致性比对；
- 生产 Nginx 配置（见第 6 节）已 `nginx -t` 通过；
- 已备份新服务器 PG 三库与 Redis；
- Cloudflare 各记录 TTL 提前调至 300s（至少提前 1 小时）。

## 2. 数据库同步（主方案：PG 官方逻辑复制）

> 2026-12-16 起，三库同步从 DTS 切换为 PostgreSQL 内置逻辑复制。原因：DTS 在 ~158ms RTT 下
> 增量只有 ~25 行/秒（源端 ~110 行/秒），永远追不上，且全量窗口内的增量重放会撞主键。
> 设计见 [postgres-logical-replication.md](postgres-logical-replication.md)，
> 操作/监控见 [postgres-logical-replication-runbook.md](postgres-logical-replication-runbook.md)。

目标库（本地 PG `127.0.0.1:15432`）：

| 库 | 使用方 |
|---|---|
| `sub2api` | 8080 legacy 应用 |
| `sub2api_latest` | 18090 / 18081-18083 / monitor target |
| `sub2apipay` | sub2apipay |

要点：

1. 结构以源端为准：`pg_dump --schema-only` 导入，表数应为 62 / 123 / 10；目标表在订阅建立前必须为空；
2. 每库一个 publication + subscription（`copy_data = true`），全量与增量由内核衔接；
3. 迁移期目标端 `synchronous_commit = off`，切流启动应用前恢复 `on`；
4. 全量完成判定：`pg_stat_progress_copy` 无行、`pg_subscription_rel` 全部 `r`、源端临时槽消失、主槽 lag 字节级；
5. 同步期间不要在新服务器启动任何会写入的应用；
6. DTS 旧任务保留作回退，确认逻辑复制健康并全量完成后删除。

## 3. 停写窗口与数据收尾

1. 发布维护公告，确认三个订阅主槽 `lag_bytes` 接近 0（`pg_replication_slots`）；
2. 停止旧服务器写入：按 9.1 的脚本，B 机先停、A 机后停（Nginx 最后断）；
3. 等 tail 落库，确认 `confirmed_flush_lsn = pg_current_wal_lsn()`（lag 归零）；
4. 拆除复制：各库执行 `DROP SUBSCRIPTION <库>_sub`（自动删除源端槽；源端不可达时按 runbook 6.1 处理）；
5. 校验行数（旧 RDS ↕ 新库）：
   ```bash
   for db in sub2api sub2api_latest sub2apipay; do
     docker exec sub2api-postgres psql -U sub2api -d "$db" -tAc \
       "select '$db', (select count(*) from users), (select count(*) from api_keys), (select count(*) from usage_logs);"
   done
   ```
6. 序列重置（先把 `deploy/new_server/reset-sequences.sql` 拷到服务器 `/root/reset-sequences.sql`，三库分别执行）。
   **注意 `sub2apipay` 输出 0 条是正常的**：它是 Prisma 项目，主键为 `text`/`varchar`（cuid），
   库内无序列（`pg_sequences` 为空），只需关注 `sub2api`（46 个候选）与 `sub2api_latest`（87 个候选）的 NOTICE 输出：
   ```bash
   for db in sub2api sub2api_latest sub2apipay; do
     docker exec -i sub2api-postgres psql -U sub2api -d "$db" < /root/reset-sequences.sql
   done
   ```
   注意：逻辑复制不同步序列，这一步不能省；结构由 `pg_dump` 铺底，`OWNED BY` 可能保留，仍以 [postgres-sequence-reset.md](postgres-sequence-reset.md) 的脚本与校验为准；
7. 恢复持久性参数：`ALTER SYSTEM SET synchronous_commit = on;` + `SELECT pg_reload_conf();`（迁移期是 off）；
8. Redis 提升主库：`REPLICAOF NO ONE` → 清 masterauth → 停隧道/socat → 删 ufw 放行规则（见 [redis-migration.md](redis-migration.md) 10.4）；RDB 导入流程保留作兜底；
9. 启动新服务器应用（顺序）：18090/18081-83 → 8080（`cd /opt/sub2api-pay-8080-source/sub2api && docker compose -p sub2api-8080 -f deploy/docker-compose.8080.yml up -d`）→ pay → 5173；
10. 本机健康检查（见第 8 节）。

## 4. api.openllm.shop 证书

**现状（2026-12-16 更新）**：新 Sectigo 证书（2026-12-14 → **2027-06-03**）已同时安装到
新机（`/etc/ssl/sub2api/api.openllm.shop/fullchain.pem`）与旧机
（`/etc/nginx/ssl/api.openllm.shop/api.openllm.shop.pem`），两处均验证 `issuer=Sectigo`、
`notAfter=Jun 3 2027`，且与私钥公钥 md5 配对一致（`ba72265d...`）；旧机已平滑 reload，
公网 `/health` 返回 200。`api-check` 的 LE 证书到 2027-03-03。
`api.openllm.shop` 走 Cloudflare **灰云直连 443**，必须使用公共 CA 证书；橙云域名（openllm/app/pay）由 CF 终止 TLS，不依赖此处证书。

两条路线，二选一（推荐先按 4.1 买/续 Sectigo，LE 作为兜底）：

### 4.1 购买/续费 Sectigo 并安装（主方案）

**为什么选它**：Sectigo 走 DNS 验证，可以**在切流前**就在新服务器完成签发和安装，不依赖 `api.openllm.shop` 的解析是否已经指向新服务器；LE 的 HTTP-01 必须等 DNS 切换后才能签。

#### 4.1.1 续费 or 重新购买

1. 登录原证书渠道（阿里云 SSL 证书控制台或 Sectigo 经销商账号），查 `api.openllm.shop` 所在订单：
   - **能续费**：直接续费，优点是不用重装、验证记录不变；
   - **不能续费**（旧订单在阿里云已下架/迁移）：重新购买 **单域名 DV** 证书即可，sub2api 的 api 只对外暴露这一个主机名，不需要 OV/EV，也不必买通配符（通配符只在同域多子域统一管理时有意义，价格约 5-10 倍）。
2. 有效期上限 **398 天**（CA/B Forum 规定），购买时注意选 1 年档；续费提醒建议在到期前 30 天处理。

#### 4.1.2 在新服务器生成私钥与 CSR

私钥在**新服务器**生成，私钥不出服务器；CSR 提交给证书商：

```bash
sudo mkdir -p /etc/ssl/sub2api/api.openllm.shop
cd /etc/ssl/sub2api/api.openllm.shop

sudo openssl req -new -newkey rsa:2048 -nodes \
  -keyout privkey.pem \
  -out api.openllm.shop.csr \
  -subj "/CN=api.openllm.shop"

sudo chmod 600 privkey.pem
sudo openssl req -in api.openllm.shop.csr -noout -subject -verify   # 应输出 verify OK
cat api.openllm.shop.csr
```

把 CSR 内容粘贴到证书商的申请页（不要提交私钥）。

#### 4.1.3 DNS 验证（Cloudflare）

证书商一般给出两种验证记录之一，按页面提示在 Cloudflare DNS 添加：

| 类型 | 名称（示例） | 值 |
|---|---|---|
| CNAME | `_dnsauth.api` 或 `_xxxxx.api` | 证书商页面给出的验证域名（按原样填写） |
| TXT | `_dnsauth.api` 或 `_xxxxx.api` | 一长串哈希 |

要点：

- **必须灰云（DNS only）**：验证记录不要开代理，否则 CF 会替换解析值导致验证失败；
- 名称里已含 `api`，在 CF 面板只填 `_dnsauth`，CF 自动补 `.openllm.shop`；
- 添加后 `dig +short CNAME _dnsauth.api.openllm.shop` / `dig +short TXT _dnsauth.api.openllm.shop` 确认生效，再回到证书商页面点“验证”；
- CA 验证通过后通常几分钟内签发，最长可能等 24h；
- 签发完成后可删除验证记录（不影响已签证书，只影响下次续费时的自动验证，删前确认续费方式）。

#### 4.1.4 下载并安装证书

证书商下载页选 **Nginx 格式**，得到两个文件：

- 证书文件（可能叫 `api.openllm.shop.crt`、`_bundle.crt` 或 `fullchain.crt`，需含**中间证书**）；
- 私钥：直接用第 4.1.2 步生成的 `privkey.pem`，**不要**使用下载包里的私钥（那是证书商代生成的，私钥已泄露给第三方）。

```bash
# 上传下载的证书文件到服务器后（示例路径按实际文件名调整）
sudo cp ~/api.openllm.shop_bundle.crt /etc/ssl/sub2api/api.openllm.shop/fullchain.pem
sudo chmod 644 /etc/ssl/sub2api/api.openllm.shop/fullchain.pem

# 校验：证书与私钥是否配对（两处 hash 必须一致；RSA/ECDSA 通用）
sudo openssl x509 -in /etc/ssl/sub2api/api.openllm.shop/fullchain.pem -noout -pubkey | openssl md5
sudo openssl pkey -in /etc/ssl/sub2api/api.openllm.shop/privkey.pem -pubout          | openssl md5

# 校验：包含几级证书（应为 2 段以上：站点证书 + 中间证书）
grep -c "BEGIN CERTIFICATE" /etc/ssl/sub2api/api.openllm.shop/fullchain.pem

# 校验：域名与有效期
sudo openssl x509 -in /etc/ssl/sub2api/api.openllm.shop/fullchain.pem -noout -issuer -subject -dates
```

#### 4.1.5 生产 Nginx 引用并生效

生产配置（`nginx-prod.config`）的 `api.openllm.shop` server 块中：

```nginx
ssl_certificate     /etc/ssl/sub2api/api.openllm.shop/fullchain.pem;
ssl_certificate_key /etc/ssl/sub2api/api.openllm.shop/privkey.pem;
```

切换前先只改 test 配置做验证，切流时再切 `nginx-active.conf` 软链到生产配置：

```bash
sudo nginx -t -c /etc/nginx/nginx-active.conf
sudo systemctl reload nginx-openllm
```

验证：

```bash
# 1) 新服务器本机直连（走 SNI，避免 Host 干扰）
echo | openssl s_client -connect 127.0.0.1:443 -servername api.openllm.shop 2>/dev/null \
  | openssl x509 -noout -issuer -subject -dates

# 2) 公网（DNS 已切到新服务器后）
echo | openssl s_client -connect api.openllm.shop:443 -servername api.openllm.shop 2>/dev/null \
  | openssl x509 -noout -issuer -subject -dates

# 3) 客户端视角（含证书链校验）
curl -sv https://api.openllm.shop/health 2>&1 | grep -E 'SSL certificate|subject:|issuer:|HTTP/'
```

预期：`issuer` 为 Sectigo CA，`notAfter` 为新的到期日，`curl` 不报 `SSL certificate problem`。

#### 4.1.6 清理与提醒

- 旧服务器上 12-18 到期的证书**不要**拷到新服务器继续用（切流时必然过期，客户端直接报错）；
- 记下新证书到期日，**提前 30 天**续费：续费时用同一私钥重新生成 CSR（`openssl req -new -key privkey.pem -out renew.csr -subj "/CN=api.openllm.shop"`），验证流程相同；
- 私钥 `600`、仅 `root` 可读，不要提交进 git。

### 4.2 Let's Encrypt（备选/免费）

不想买商业证书时使用，两个时机：

**切流前（推荐）——DNS-01 预签**，不依赖解析指向：

```bash
# 在 Cloudflare 创建 API Token（Zone:DNS:Edit，仅 openllm.shop）
sudo certbot certonly --dns-cloudflare \
  --dns-cloudflare-credentials /etc/letsencrypt/cloudflare.ini \
  -d api.openllm.shop
```

`cloudflare.ini` 内容：`dns_cloudflare_api_token = <TOKEN>`，权限 `600`。签发后证书在 `/etc/letsencrypt/live/api.openllm.shop/`。

**切流后——HTTP-01**（webroot `/var/www/certbot` 已配好）：

```bash
sudo certbot certonly --webroot -w /var/www/certbot -d api.openllm.shop
```

**临时过渡**：如果两者都来不及，先把旧服务器 Sectigo 证书 + 私钥拷到新服务器作临时证书，DNS 切换后立刻换 LE；但 12-18 当天之后再切流就没有缓冲了。

### 4.3 注意事项

- **橙云域名**（openllm/app/pay）源站是 HTTP 80，证书在 Cloudflare 边缘，不需要为新服务器准备源站证书；
- `api-check`（灰云）已有 LE 至 2027-03-03，不用动；
- 通配符证书 `*.openllm.shop` 仅在需要给多个子域统一管理时购买；当前仅 `api` 灰云，单域名足够；
- 更换证书后**必须** `openssl s_client` 验证实际下发的是新证书（避免 Nginx reload 未生效或软链指错配置）。

## 5. 5173 生产镜像重建（必办）

见 [sub2api-8080-and-pay.DEPLOY.md 第 7.2 节](sub2api-pay-8080/sub2api-8080-and-pay.DEPLOY.md)：

```bash
cd /opt/openllm-shop-c
grep -E '^NEXT_PUBLIC_(DOMAIN|API_BASE_URL|API_REWRITE_DOMAIN)=' .env.prod
docker compose -f docker/docker-compose.production.yml -p openllm-shop-c build
docker compose -f docker/docker-compose.production.yml -p openllm-shop-c up -d
docker exec openllm-shop-c sh -c "grep -rl 'test.openllm.shop' .next/static | head"   # 应无输出
```

## 6. 生产 Nginx 配置

**已生成**（2026-12-15）：`nginx/nginx-production.config` + `nginx/prod-proxy-common.conf`；
逐步部署、校验、切换、验证与回滚见 [nginx/nginx-production-deploy.md](nginx/nginx-production-deploy.md)。

1. 文件内容已按生产域名写好（`openllm.shop` / `app` / `api` / `api-check` / `pay` / `monitor`），
   api 用 Sectigo（`/etc/ssl/sub2api/api.openllm.shop/`），api-check 用 LE，monitor 用 LE + IP 白名单；
   `pay.sproutlife.net` 已加入 pay 的 `server_name`，如不保留删掉该主机名即可；
2. 生产配置**只保留以下 server 块**：

   | server | 监听 | 上游/证书 |
   |---|---|---|
   | `_` 默认 | 80 | `return 444` |
   | `openllm.shop` | 80 | 5173 / 8080 / 18090 |
   | `app.openllm.shop` | 80 | 8080 |
   | `api-check.openllm.shop` | 80 + 443 | 8080；LE 证书 |
   | `api.openllm.shop` | 80 + 443 | `openllm_api`（仅本机 18081-83）；Sectigo 证书 |
   | `pay.openllm.shop` | 80 | 3001 |
   | `monitor.openllm.shop` | 80 + 443 | 3000；LE 证书 + IP 白名单 |
   | stub_status | 127.0.0.1:8090 | Prometheus |

   **必须删除**：`traderslife` 全系（`app/admin/apikey/abc`）、`molong.shop`、`grok-conversion`、`newapi`、`cpa`、`video.easylife.work`、`drama.easylife.work`，以及 `backend`（8081）、`backend_3310`、`grok2api_backend`、`abc_traderslife` 四个 upstream。生产配置里不能保留任何指向旧服务器的地址。
3. `api-check` 证书：可直接从旧服务器复制（LE 至 2027-03-03）——
   ```bash
   # 旧机
   sudo tar czf /tmp/api-check-le.tar.gz -C /etc/letsencrypt live/api-check.openllm.shop archive/api-check.openllm.shop
   # 新机
   sudo tar xzf /tmp/api-check-le.tar.gz -C /etc/letsencrypt
   sudo certbot renew --dry-run   # 确认 renewal 配置仍可用，必要时按新机路径重签
   ```
4. 校验并切换：
   ```bash
   nginx -t -c /etc/nginx/nginx-production.config
   ln -sfn /etc/nginx/nginx-production.config /etc/nginx/nginx-active.conf
   systemctl reload nginx-openllm
   ```

## 7. Cloudflare DNS 切换

| 记录 | 代理状态 | 源站协议 | SSL 模式 |
|---|---|---|---|
| `openllm.shop` | 橙云 | HTTP 80 | Flexible |
| `app.openllm.shop` | 橙云 | HTTP 80 | Flexible |
| `pay.openllm.shop` | 橙云 | HTTP 80 | Flexible |
| `api.openllm.shop` | 灰云 | HTTPS 443 | — |
| `api-check.openllm.shop` | 灰云 | HTTPS 443 | — |
| `monitor.openllm.shop` | 灰云 | HTTPS 443 | —（已切） |
| `pay.sproutlife.net` | 视是否保留 | 同 pay | — |

1. 逐条把 A 记录从旧 IP 改为 `38.150.116.213`（`monitor` 已完成）；
2. 切换后 Cloudflare Purge Everything；
3. 观察 5–10 分钟，逐域验证（第 8 节）；
4. 废弃域名（`traderslife` 全系、`molong.shop`、`grok-conversion`、`newapi`、`cpa`、`video`、`drama`）
   的 DNS 记录在旧服务器下线后删除，避免继续指向不存在的源站。

## 8. 验证清单

```bash
for u in https://openllm.shop/home https://app.openllm.shop/ https://pay.openllm.shop/; do
  curl -s -o /dev/null -w "%{http_code}  $u\n" --max-time 15 "$u"
done

# API 冒烟
curl -sS -m 60 https://api.openllm.shop/v1/messages \
  -H "x-api-key: <测试 key>" -H 'anthropic-version: 2023-06-01' -H 'content-type: application/json' \
  -d '{"model":"claude-opus-5-5","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}' \
  -w '\nHTTP:%{http_code}\n'
```

人工检查：

- 5173 首页登录/注册请求发往 `https://openllm.shop`；
- 后台「机器人」iframe 正常；
- 「渠道代理」提示重新登录（预期）、登录后可用；
- 充值 iframe 正常、CSP 无报错；
- 18081-83 error 日志为 0；8080 `console.log` 无连接错误；
- pay 下单页与订单回调正常（**测试期不要用真实支付**，切流后做一笔小额验证）。

## 9. 回滚

> **前提变化（2026-12-11 确认）**：旧的两台服务器切流完成后会完全下掉，`openllm_api` 也不再包含远端节点。
> 因此“DNS 改回旧 IP”只在**旧机尚未关机/仍可启动**时有效。

### 9.1 旧机停止与回滚脚本（2026-12-15 已准备）

**旧机 A（47.245.54.147 / iZ6webw9nymcqx43nwbhbwZ）**

- 脚本：`/root/cutover-stop-old-a.sh`、`/root/cutover-start-old-a.sh`（只 stop 不 rm，保留回滚能力）；
- Nginx 为手工 `-c /opt/backend/nginx-prod.config -p /opt/backend` 启动，`-s quit|stop` 必须带相同参数；
- 8080 为手工 nohup 的 Go 二进制（`/opt/sub2api/sub2api/backend/bin/server`，`SERVER_PORT=8080`，无 systemd）；
  停止前脚本会将其环境变量导出到 `/root/legacy-server.env`（600），回滚时 `source` 后启动；
- 必须同时停 `sub2api-feishu-report.service`，该服务持续写库；
- 应用自身日志写入 `LOG_OUTPUT_FILE_PATH=/opt/sub2api/sub2api/tmp/source-main/sub2api.log`；
- 保留 `sub2api-source-redis`（回滚需要）。

**旧机 B（iZ6weftyf8ay6awu575mv6Z）**

- 脚本：`/root/cutover-stop-old-b.sh`、`/root/cutover-start-old-b.sh`；
- 只停 `sub2api-18081/18082/18083` 与 `sub2api-account-check.service`；`aigm-*` 为独立业务，不动；
- aigm 业务随旧机下线需单独决策。

**执行顺序**：B 先停 → A 后停（A 的 Nginx 最后断）→ 等 30–60 秒让异步写入落库 → 确认逻辑复制三槽 lag 归零 → 拆除订阅（`DROP SUBSCRIPTION`）。

- 触发条件：任一核心域 5xx、API 大面积失败、支付不可用、数据写入异常；
- 切流前必须完成：
  1. 对旧的两台 ECS **制作快照/镜像**，保留至少 7 天；
  2. 导出旧机 Nginx 配置、证书、各服务 `.env`（脱敏前先归档到安全位置）；
- 回滚动作：
  1. 若旧机仍在线：Cloudflare 记录改回旧 IP，新服务器停止写入类应用（8080/pay/18081-83），避免双写；
  2. 若旧机已关机但未释放：先开机，再按上一步执行；
  3. 若旧机已释放：只能在新服务器上修复，或用快照重建，无法即时回退；
- 注意：切换后在新服务器产生的数据不会自动回到旧服务器，回滚前先评估这部分数据是否需要手工合并。

## 10. 切流后清理

- 关闭 15432 公网放行：停 `pg-whitelist`、compose 端口改回 `127.0.0.1:15432:5432`，确认公网不可达；
  （逻辑复制由新机主动连源端，目标端无需对外；若仍保留 DTS 回退任务，待其删除后再收紧）；
- 从 `nginx/nginx-production.config` 的 pay server 块删除 `pay.sproutlife.net`（2026-12-15 确认不再使用，
  该域名当前无 A 记录），删掉 `server_name` 中的该主机名后 `nginx -t` 并 reload；
- 测试域（`test*`）DNS 记录删除或保留仅内部访问；
- 删除废弃域名的 Cloudflare 记录：`traderslife` 全系、`molong.shop`、`grok-conversion`、`newapi`、`cpa`、`video.easylife.work`、`drama.easylife.work`；
- 轮换迁移期间暴露过的密钥：RDS/PG/Redis 密码、admin key、Stripe/Airwallex 密钥、链上私钥、第三方 API key、Lark webhook；
- **数据库灾备/备份实施（切流完成后）**：按 [database-backup-dr.md](database-backup-dr.md) 落地——
  对象存储 + pgBackRest WAL 连续归档（`archive_mode=on`、`archive_timeout=60s`）+ 每周 full / 每日 diff
  + 每日 `pg_dump`（小库）+ Redis RDB + Prometheus 备份告警（BackupLastSuccess / WALArchiveLag）+
  首次 restore 演练；目标 RPO ≤ 1 分钟、RTO 1–2 小时；
- 更新本手册与各 DEPLOY 文档的「当前状态」；
- 观察 72 小时（保留旧机快照至少 7 天）后下线并释放旧的两台服务器。
