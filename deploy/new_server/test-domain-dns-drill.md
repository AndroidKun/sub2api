# test 域名独立完整演练（DNS 切换 + 新机应用）

> 目的：在正式切流前，用 `test.*` 域名完整验证「停同步 → 启动新机应用 → Cloudflare 切 IP →
> 全链路访问」；演练中产生的数据不保留，演练完成后清库、清 Redis 重新同步。
> 前提：PG 逻辑复制全量完成进入增量、Redis 主从实时同步中（见
> [postgres-logical-replication-runbook.md](postgres-logical-replication-runbook.md)、
> [redis-migration.md](redis-migration.md) 第 10 节）。

## 0. 演练影响面

| 项 | 影响 |
|---|---|
| 旧机两台（生产） | 不动，正常提供服务 |
| 新机数据库 | 停订阅后可写，演练数据后续整体丢弃重建 |
| 新机 Redis | 提升为主库后可写，演练后 `REPLICAOF` 重新全量（8MB，秒级） |
| test 域名 | 演练期间指向新机，仅内部使用 |
| 正式域名 | 全程不动 |
| 演练后重建耗时 | PG 三库重新全量约 2–3 小时（`sub2api_latest` 约 25GB） |

前提条件：

```bash
# 1) 逻辑复制全量完成：pg_stat_progress_copy 无行；三库 srsubstate 全为 r
docker exec sub2api-postgres psql -U sub2api -d postgres -c "select count(*) from pg_stat_progress_copy;"
for db in sub2api sub2api_latest sub2apipay; do
  docker exec sub2api-postgres psql -U sub2api -d "$db" -tAc \
    "select '$db', srsubstate, count(*) from pg_subscription_rel group by 2;"
done

# 2) 主槽 lag 接近 0、临时槽已消失（在源端查）
#    见 runbook 3.1 的 srcq 函数
srcq "select slot_name, active,
       pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), confirmed_flush_lsn)) as lag
      from pg_replication_slots order by 1;"

# 3) Redis 实时同步正常
docker exec sub2api-redis redis-cli INFO replication | grep -E 'role|master_link_status|slave_repl_offset'

# 4) 新机 test 对照通道已部署
ls -l /etc/nginx/prod-extra.d/test-hosts.conf
```

---

## 1. 停止同步（新机）

### 1.1 停 PG 逻辑复制（删除订阅，源端槽自动删除）

```bash
for db in sub2api sub2api_latest sub2apipay; do
  docker exec sub2api-postgres psql -U sub2api -d "$db" -c "DROP SUBSCRIPTION ${db}_sub;"
done
```

校验（应为 0 行）：

```bash
srcq "select slot_name from pg_replication_slots where slot_name like '%\_sub';"
```

> 源端 publication 保留不动，重建订阅时直接复用。

### 1.2 停 Redis 复制，提升为主库

```bash
docker exec sub2api-redis redis-cli REPLICAOF NO ONE
docker exec sub2api-redis redis-cli CONFIG SET masterauth ''
docker exec sub2api-redis redis-cli INFO replication | grep role        # role:master

# 确认可写（提升为主库后 replica-read-only 不再生效）
docker exec sub2api-redis redis-cli SET drill:writable 1 && \
docker exec sub2api-redis redis-cli DEL drill:writable
```

> 隧道（旧机 ssh -R）、socat、ufw 放行保留不动，重建复制时复用。

---

## 2. 新库准备

序列重置（逻辑复制不同步序列，直接启动应用会主键冲突）：

```bash
for db in sub2api sub2api_latest sub2apipay; do
  docker exec -i sub2api-postgres psql -U sub2api -d "$db" < /root/reset-sequences.sql
done
```

`sub2apipay` 输出 0 条属正常（Prisma/text 主键）。

---

## 3. 启动新机应用（按顺序）

```bash
# 18090
cd /opt/sub2api-18090 && docker compose up -d

# 18081-83
for p in 18081 18082 18083; do
  docker compose -p sub2api-$p -f /opt/sub2api-$p/docker-compose.yml up -d
done

# 8080（Docker 部署，不是 systemd）
cd /opt/sub2api-pay-8080-source/sub2api
docker compose -p sub2api-8080 -f deploy/docker-compose.8080.yml up -d

# pay
cd /opt/sub2api-pay-8080-source/sub2apipay && docker compose -p sub2apipay up -d

# 5173
cd /opt/openllm-shop-c && docker compose -f docker/docker-compose.production.yml -p openllm-shop-c up -d
```

等待就绪并检查：

```bash
docker ps --format 'table {{.Names}}\t{{.Status}}'
for p in 18090 18081 18082 18083 8080 3001 5173; do
  printf '%-6s ' "$p"; curl -s -o /dev/null -w '%{http_code}\n' --max-time 5 "http://127.0.0.1:$p/" || echo fail
done

# 序列是否正确：不应出现 duplicate key
docker logs --since 2m sub2api 2>&1 | grep -ci duplicate
docker logs --since 2m sub2api-18081 2>&1 | grep -ci duplicate
```

> 容器启动会触发 Lark「容器最近启动」告警，可提前建 silence 或忽略。

---

## 4. 切 DNS 前本机验证

```bash
for h in test.openllm.shop test-app.openllm.shop test-pay.openllm.shop; do
  printf '%-25s ' "$h"
  curl -s -o /dev/null -w '%{http_code}\n' -H "Host: $h" http://127.0.0.1/
done
printf '%-25s ' test-api.openllm.shop
curl -s -o /dev/null -w '%{http_code}\n' --resolve test-api.openllm.shop:443:127.0.0.1 https://test-api.openllm.shop/
```

预期：test 301、test-app 200/302、test-pay 200/302、test-api 401/404。

---

## 5. Cloudflare 切 test 域名

当前解析（2026-12-17：4 条记录均指向旧机 `47.245.54.147`，演练时全部改到新机 `38.150.116.213`）：

| 记录 | 代理 | 动作 |
|---|---|---|
| `test.openllm.shop` | 橙云 | A 记录源站改 `38.150.116.213`，Purge 缓存 |
| `test-app.openllm.shop` | 橙云 | 同上 |
| `test-pay.openllm.shop` | 橙云 | 同上 |
| `test-api.openllm.shop` | 灰云（TTL 300） | A 记录改 `38.150.116.213`，等 TTL 生效（最长 5 分钟） |

橙云操作：

1. Cloudflare → DNS → Records → 编辑对应 A 记录，Content 改为 `38.150.116.213`（别动代理开关）；
2. Purge：用 **Custom Purge → By hostname** 填 3 个 test 主机名（**不要 Purge Everything**，避免清掉生产域名缓存）；
3. 等 30–60 秒后验证。

验证请求确实落到新机（看新机 access log）：

```bash
# 新机
tail -f /var/log/nginx/access.log | grep -E 'test\.openllm\.shop|test-app|test-pay'
# 另开终端
curl -s -o /dev/null -w '%{http_code}\n' https://test.openllm.shop/home
```

灰云 test-api 验证证书与解析：

```bash
dig +short test-api.openllm.shop                        # 38.150.116.213
echo | openssl s_client -connect test-api.openllm.shop:443 -servername test-api.openllm.shop 2>/dev/null \
  | openssl x509 -noout -subject -issuer -dates         # CN=test-api.openllm.shop，LE
```

---

## 6. 功能验证

HTTP 层：

```bash
for u in https://test.openllm.shop/home https://test-app.openllm.shop/ https://test-pay.openllm.shop/; do
  curl -s -o /dev/null -w '%{http_code}  %{time_total}s  %{url_effective}\n' -L --max-time 15 "$u"
done
```

API（test-api 走新机 18081-83、新 PG `sub2api_latest`、新 Redis）：

```bash
curl -sS -m 60 https://test-api.openllm.shop/v1/chat/completions \
  -H "x-api-key: <测试 key>" -H 'content-type: application/json' \
  -d '{"model":"<可用模型>","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}' \
  -w '\nHTTP:%{http_code}\n'

# 流式
curl -sSN -m 60 https://test-api.openllm.shop/v1/messages \
  -H "x-api-key: <测试 key>" -H 'anthropic-version: 2023-06-01' -H 'content-type: application/json' \
  -d '{"model":"<可用模型>","max_tokens":16,"stream":true,"messages":[{"role":"user","content":"hi"}]}' \
  | head -20
```

数据确实写入新库：

```bash
docker exec sub2api-postgres psql -U sub2api -d sub2api_latest -tAc "select count(*) from usage_logs;"
docker exec sub2api-postgres psql -U sub2api -d sub2api -tAc "select count(*) from users;"
```

注意：5173（test.openllm.shop 前端）为 prod 构建，页面内 API 地址指向生产域名
`openllm.shop`（旧机），因此 test 页面只验证静态加载；功能验证以 test-api / test-app /
test-pay 和直接 curl 为准。

---

## 7. 演练成功后的重建

### 7.1 停新机应用（逆序，stop 不 down）

```bash
cd /opt/openllm-shop-c && docker compose -f docker/docker-compose.production.yml -p openllm-shop-c stop
cd /opt/sub2api-pay-8080-source/sub2apipay && docker compose -p sub2apipay stop
cd /opt/sub2api-pay-8080-source/sub2api && docker compose -p sub2api-8080 -f deploy/docker-compose.8080.yml stop
for p in 18081 18082 18083; do docker compose -p sub2api-$p -f /opt/sub2api-$p/docker-compose.yml stop; done
cd /opt/sub2api-18090 && docker compose stop
```

### 7.2 重建 PG（清库 → 重新全量）

```bash
# 删库重建（owner 保持 sub2api）
for db in sub2api sub2api_latest sub2apipay; do
  docker exec sub2api-postgres psql -U sub2api -d postgres \
    -c "DROP DATABASE \"$db\" WITH (FORCE);" \
    -c "CREATE DATABASE \"$db\" OWNER sub2api;"
done

# 重新导入结构（源端 schema；需 SRC_PGPASSWORD / SRC_HOST，见 runbook 1.3/1.5）
for db in sub2api sub2api_latest sub2apipay; do
  docker exec -e PGPASSWORD="$SRC_PGPASSWORD" sub2api-postgres sh -c \
    "pg_dump -h $SRC_HOST -p 5432 -U repl_sub2api -d $db \
       --schema-only --no-owner --no-privileges \
     | psql -U sub2api -d $db -v ON_ERROR_STOP=1" >/tmp/dump_$db.log 2>&1
  echo "$db exit=$? errors=$(grep -c '^ERROR\|pg_dump: error' /tmp/dump_$db.log)"
done

# 重建三个订阅（runbook 第 2 节的循环，copy_data = true）
```

之后按 runbook 第 3、4 节监控全量进度直到全量完成 + lag 归零。

### 7.3 重建 Redis 复制

```bash
docker exec sub2api-redis redis-cli CONFIG SET masterauth '<旧机Redis密码>'
docker exec sub2api-redis redis-cli REPLICAOF 172.18.0.1 16381

# 验证
docker exec sub2api-redis redis-cli INFO replication | grep -E 'role|master_link_status'
docker exec sub2api-redis redis-cli DBSIZE
```

全量约 8MB，随后回到 replica 角色（只读）。

### 7.4 test 域名收尾

- 保持指向新机（重建期间应用停止，访问会 502，可接受）；
- 重建完成并进入增量后，等正式切流时再一起验证；
- 若希望演练后 test 域名可用，可把 3 条橙云记录源站改回旧机并 purge
  （旧机需有 test server 块；未配置则保持现状）。

---

## 8. 演练失败时的回退

- 演练失败不影响旧机生产，只需按第 7 节重建即可回到「同步中」状态；
- 注意：重建完成后，正式切流仍按 `CUTOVER.md` 第 3 节执行（序列重置、`synchronous_commit = on`、
  Redis 提升、DNS 切换等都要做）。
- `synchronous_commit = off` 在演练和重建期间保持即可，正式切流启动应用前恢复 `on`。

---

## 9. 演练执行记录（2026-12-17）

- 旧机 Nginx 增加 4 个 test server 块并 reload（旧机本地验证 301/200/307/200）；
- CF 把 4 条 test 记录先指旧机（`47.245.54.147`），本地/公网验证通过；
- 停同步：三库 `DROP SUBSCRIPTION`（源端槽自动删除）、Redis `REPLICAOF NO ONE`（role:master）；
- 序列重置：`sub2api` 28 条 setval、`sub2api_latest` 50 条 setval、`sub2apipay` 无序列；
- 启动新机应用（18090 → 18081-83 → 8080 → pay → 5173），全部 healthy，duplicate 日志 0；
- CF 把 4 条 test 记录改指新机 `38.150.116.213` + 橙云 Custom Purge；
  **切换全程探针（`probe-test-domains.sh`）0 条 FAIL**；test-api 由灰云直连新机 401 + LE 证书正常；
- 新机日志确认 test-api 流量到达 18081/18082/18083；`usage_logs` max(id) 增长 → 新库写入正常；
- test-app / test-pay 公网 200；test.openllm.shop UI 登录：
  需用 `BUILD_ENV=test` 重构建 5173（prod 构建把 API 写死为 `https://openllm.shop`，跨域被拦），
  重建后登录成功（同源 `https://test.openllm.shop/api/v1/auth/login`）；
- **重要**：5173 当前是 test 构建，正式切流前必须按文档 7.2 用 `BUILD_ENV=prod` 重建回 prod；
  演练数据随第 7 节重建丢弃。
