# 数据库迁移备选方案：官方逻辑复制（全量 + 增量）

> 目标：用 PostgreSQL 内置逻辑复制替代阿里云 DTS，把东京源的 `sub2api` / `sub2api_latest` / `sub2apipay`
> 三个库同步到新服务器（`38.150.116.213` / 盐湖城，本机 PG `127.0.0.1:15432`）。
> `CREATE SUBSCRIPTION ... WITH (copy_data = true)` 一条命令完成「全量快照 + 增量 WAL 流」，
> 一致性衔接由内核保证，不存在 DTS 分批拷贝窗口内的重复插入问题。
> 关联文档：[postgres-logical-replication-runbook.md](postgres-logical-replication-runbook.md)（操作手册）、
> [CUTOVER.md](CUTOVER.md)、[postgres-sequence-reset.md](postgres-sequence-reset.md)、
> [ARCHITECTURE.md](ARCHITECTURE.md)、[sub2api-infra/postgres/db-remote-access.md](sub2api-infra/postgres/db-remote-access.md)。

---

## 0. 什么时候启用本方案（2026-12-16 记录）

DTS 任务（源：东京云 PG → 目标：盐湖城公网 PG）实测暴露了两个结构性问题：

1. **应用端逐行往返**：158ms RTT 下增量只有 ~25 行/秒，而源端写入约 ~110 行/秒，**永远追不上**；
2. **全量拷贝窗口内冲突风暴**：增量起点落在全量拷贝时间段内（15:13–18:10），
   重放的 INSERT 全部撞主键，需要目标端 `ENABLE ALWAYS` 的跳过触发器才能压住
   （DTS 写入会话在 `session_replication_role=replica` 下，普通触发器不生效）。

**启用判据**：按新任务（硅谷 region + 公网IP，预期 RTT ~25ms）启动后——
若位点倍率（推进源分钟数 ÷ 墙上分钟数）**持续 30 分钟低于 0.5**，或目标端行吞吐明显低于源端产生速率，
则停止在 DTS 上继续投入，切本方案。DTS 任务保留至本方案全量完成后再删除，作为回退路径。

---

## 1. 方案概述

| 环节 | 机制 | 说明 |
|---|---|---|
| 全量 | 订阅建立时的初始表同步（`copy_data=true`） | 每张表一个 sync worker 执行 COPY，可在订阅端并行 |
| 增量 | WAL 逻辑解码 → apply worker 按事务批量重放 | 一次往返发送一个事务的多条语句，RTT 影响远小于 DTS |
| 一致性衔接 | 订阅端记录快照 LSN，COPY 完成后从该 LSN 追 WAL | 不会出现「拷贝窗口内的行被重复重放」 |
| 范围 | 每个库一个 `publication` + 一个 `subscription` | 因为 publication 是库级对象，三个库 = 三条订阅 |

与 DTS 的关键差异：

| | DTS | 逻辑复制 |
|---|---|---|
| 写入模式 | 逐行语句、行级往返 | 按事务批量、协议流水线 |
| 高 RTT 影响 | 吞吐 = 1/RTT，致命 | 影响小，主要受带宽限制 |
| 冲突处理 | 无策略，靠触发器兜底 | 快照一致，正常无冲突；冲突即停止 apply，需人工处理 |
| 结构迁移 | 支持（含视图） | **不支持**，需先手工铺结构 |
| 序列 | 不同步 | 不同步 |
| DDL | 可选同步 | 不同步（窗口内冻结表结构） |

---

## 2. 前置条件（逐项确认，缺一不可）

- [ ] **源端 `wal_level = logical`**：`show wal_level;`。DTS 已在用逻辑解码，大概率已开；
      若为云实例，可能需要通过参数组/控制台修改并重启；
- [ ] 源端 `max_replication_slots` ≥ 3、`max_wal_senders` ≥ 3；
- [ ] 复制账号具备复制权限（SQL 见 3.1）；
- [ ] 源端白名单放行**目标服务器公网 IP**（订阅端主动连源端，方向与 DTS 相反）；
- [ ] 目标端 PG 18 版本 ≥ 源端大版本；
- [ ] 三个库结构已在目标端就绪（4.1），表均有主键（已核对：三个库 0 张无 PK 表）；
- [ ] 目标端 `postgresql.conf`：`max_logical_replication_workers ≥ 3`，
      `max_worker_processes` 相应上调，`max_sync_workers_per_subscription = 2`；
- [ ] **删除 DTS 遗留触发器**（见 4.3）——逻辑复制 apply 进程同样以 `replica` 角色运行，
      但 `ENABLE ALWAYS` 的触发器仍会点火，会静默吞掉重复行，必须清掉；
- [ ] 目标库数据已清空（全量由订阅的初始 COPY 完成，目标表必须为空）。

---

## 3. 源端（东京）配置

### 3.1 复制账号与权限

```sql
CREATE ROLE repl_sub2api LOGIN REPLICATION PASSWORD '<强密码>';

-- 每个库执行（PG15+；低版本去掉 FOR PUBLICATION 的写法差异）
\c sub2api
GRANT SELECT ON ALL TABLES IN SCHEMA public TO repl_sub2api;
GRANT USAGE ON SCHEMA public TO repl_sub2api;

\c sub2api_latest
GRANT SELECT ON ALL TABLES IN SCHEMA public TO repl_sub2api;
GRANT USAGE ON SCHEMA public TO repl_sub2api;

\c sub2apipay
GRANT SELECT ON ALL TABLES IN SCHEMA public TO repl_sub2api;
GRANT USAGE ON SCHEMA public TO repl_sub2api;
```

> 云实例若不允许 `CREATE ROLE ... REPLICATION`，改在控制台创建高权限账号，或复用现有账号。

### 3.2 创建 publication（每库一条）

```sql
-- 三个库分别执行（ALL TABLES 会包含此后新建的表）
CREATE PUBLICATION sub2api_pub FOR ALL TABLES;
```

确认：

```sql
SELECT pubname, puballtables FROM pg_publication;
```

### 3.3 核对网络与参数

```sql
SHOW wal_level;                -- logical
SHOW max_replication_slots;    -- >= 3
SHOW max_wal_senders;          -- >= 3
```

从目标服务器验证连通（源端白名单加到目标公网 IP 后）：

```bash
nc -z -w 5 <源库公网地址> <源库端口> && echo OK
```

---

## 4. 目标端（盐湖城）操作

### 4.1 铺表结构（如果尚未就绪）

结构以**源端**为准，不要用 DTS 产物（`sub2api_latest_bak`）替代。在能访问源端的机器上：

```bash
# 结构导出（不含数据）
pg_dump -h <源库公网地址> -p <端口> -U repl_sub2api -d <库> \
  --schema-only --no-owner --no-privileges -f /tmp/<库>_schema.sql

# 上传到新服务器后导入
docker exec -i sub2api-postgres psql -U sub2api -d <库> < /tmp/<库>_schema.sql
```

> 若某库已按 bak 复制过结构（如 `sub2api_latest`，2026-12-16 已完成，123 张表），
> 仍需与源端 `pg_dump -s` 输出核对差异：DTS 产物可能含 DTS 特有对象。

### 4.2 参数调整

```bash
docker exec sub2api-postgres psql -U sub2api -d postgres -c "
ALTER SYSTEM SET max_logical_replication_workers = 6;
ALTER SYSTEM SET max_sync_workers_per_subscription = 2;
ALTER SYSTEM SET synchronous_commit = off;"   # 迁移期放宽持久性，切流前恢复 on
docker restart sub2api-postgres
```

> `synchronous_commit=off` 只影响 apply 性能，迁移期可接受；切流启动应用前恢复 `on`。

### 4.3 清理 DTS 遗留对象

```sql
DROP TRIGGER IF EXISTS dts_skip_dup ON usage_logs;
DROP TRIGGER IF EXISTS dts_skip_dup ON usage_billing_dedup;
DROP FUNCTION IF EXISTS dts_skip_dup();
```

### 4.4 创建订阅（每库一条，`copy_data=true`）

```sql
CREATE SUBSCRIPTION sub2api_sub
  CONNECTION 'host=<源库公网地址> port=<端口> dbname=sub2api user=repl_sub2api password=<密码> sslmode=require'
  PUBLICATION sub2api_pub
  WITH (copy_data = true);

CREATE SUBSCRIPTION sub2api_latest_sub
  CONNECTION 'host=<源库公网地址> port=<端口> dbname=sub2api_latest user=repl_sub2api password=<密码> sslmode=require'
  PUBLICATION sub2api_latest_pub
  WITH (copy_data = true);

CREATE SUBSCRIPTION sub2apipay_sub
  CONNECTION 'host=<源库公网地址> port=<端口> dbname=sub2apipay user=repl_sub2api password=<密码> sslmode=require'
  PUBLICATION sub2apipay_pub
  WITH (copy_data = true);
```

要点：

- 订阅端必须是超级用户（或 PG16+ 的 `pg_create_subscription` 角色）；
- `CREATE SUBSCRIPTION` 会自动在源端建复制槽；**如果源端不可达，命令会失败且不留下订阅**，
  反之若用 `connect = false` 建订阅，需手工 `CREATE_REPLICATION_SLOT`，**不要混用**；
- 三个订阅同时跑全量会共享带宽，全量期间关注源端 `pg_stat_replication` 的 `write_lag`。

---

## 5. 监控与验证

### 5.1 全量阶段

```sql
-- 目标端：每个订阅的初始同步进度（COPY 在哪个表、已传多少）
SELECT pid, datid::regclass, relid::regclass, command, bytes_processed, bytes_total
FROM pg_stat_progress_copy;

-- 源端：复制的整体位点
SELECT application_name, state, sent_lsn, write_lsn, flush_lsn, write_lag, flush_lag
FROM pg_stat_replication;
```

### 5.2 增量阶段

```sql
-- 目标端：worker 是否正常、有没有卡在 error
SELECT subname, pid, relid, last_msg_send_time, last_msg_receipt_time
FROM pg_stat_subscription;

-- 源端：落后多少字节（0 或接近 0 即追平）
SELECT slot_name, active,
       pg_wal_lsn_diff(pg_current_wal_lsn(), confirmed_flush_lsn) AS lag_bytes
FROM pg_replication_slots;
```

判定标准：

- `pg_stat_subscription` 各订阅都有 pid 且时间戳持续推进；
- 源端 `lag_bytes` 在增量阶段**稳定缩小**，全量结束后应能压到 MB 以内并趋近 0；
- 与 DTS 对比：观察 `lag_bytes` 每分钟的下降速度，若持续下降即为健康——这正是 DTS 做不到的。

---

## 6. 停写窗口与收尾（替换 CUTOVER.md 第 3 节的数据部分）

1. 发布维护公告，确认三个订阅 `lag_bytes ≈ 0`；
2. 按 [CUTOVER.md](CUTOVER.md) 9.1 停止旧服务器写入（B 先停 → A 后停）；
3. 再次确认 `lag_bytes` 归零后，**先禁用发布端写入压力**，再验数据：

```sql
-- 目标端逐表行数（源端同样执行后比对）
for db in sub2api sub2api_latest sub2apipay; do
  docker exec sub2api-postgres psql -U sub2api -d "$db" -tAc \
    "select '$db', (select count(*) from users), (select count(*) from api_keys), (select count(*) from usage_logs);"
done
```

4. 抽样 checksum（对大表按 id 分段取模，两端比对）：

```sql
SELECT count(*), sum(hashtext(id::text || coalesce(<关键列>::text, '')))
FROM usage_logs WHERE id % 100 = 0;
```

5. 拆除复制（顺序：先删订阅，会自动删源端槽；源端不可达时见 6.1）；
6. 序列重置：按 [postgres-sequence-reset.md](postgres-sequence-reset.md)，三库分别执行；
7. 恢复 `synchronous_commit = on` 并重启 PG；
8. 启动新服务器应用（顺序同 CUTOVER.md 第 3 节第 8 步）；
9. 关闭 15432 公网放行、停 `pg-whitelist`、轮换迁移期密码。

### 6.1 拆除命令

```sql
-- 目标端（正常情况）
DROP SUBSCRIPTION sub2api_sub;
DROP SUBSCRIPTION sub2api_latest_sub;
DROP SUBSCRIPTION sub2apipay_sub;
```

源端不可达导致上述命令报错时：

```sql
ALTER SUBSCRIPTION sub2api_sub DISABLE;
ALTER SUBSCRIPTION sub2api_sub SET (slot_name = NONE);
DROP SUBSCRIPTION sub2api_sub;
```

再在源端手工清理槽：

```sql
SELECT pg_drop_replication_slot('sub2api_sub');
```

---

## 7. 已知坑与排查

| 现象 | 原因 | 处理 |
|---|---|---|
| 订阅端 apply 进程反复报 `duplicate key` 并停止重试 | 目标表预置了数据，与快照重复 | 清空目标表后重建订阅（本方案要求目标表为空） |
| 源端 `wal_level` 改不了 | 云实例参数组限制 | 控制台改参数组；不改则本方案不可行，回退 DTS 或冻结 + COPY |
| 复制延迟卡在某个值不动 | 大事务（如批量 delete）正在应用 | `pg_stat_subscription` 看 pid 是否 alive；等事务完成，或查源端长事务 |
| `CREATE SUBSCRIPTION` 报连接失败 | 源端白名单/SSL/账号权限 | 用同连接串 `psql` 先验证 |
| 初始同步很慢 | 带宽瓶颈或 sync worker 太少 | 调 `max_sync_workers_per_subscription`；关注源端 `pg_stat_progress_copy` |
| 切流后发现序列冲突 | 序列不同步 | 严格执行序列重置脚本，三库都跑 |
| 触发器行为异常 | 忘了清 DTS 遗留的 `dts_skip_dup` | 4.3 节删除；逻辑复制本身不需要任何触发器 |

---

## 8. 回退与降级

- 本方案与 DTS **互斥**：切到逻辑复制前，暂停并保留 DTS 任务（不要删除），
  确认复制健康、全量完成后再删；
- 若逻辑复制中途失败且短时间无法修复：删除三个订阅与槽 → 清空目标库 →
  回到 DTS 硅谷任务重新全量 + 增量（CUTOVER.md 第 2 节流程）；
- 停写窗口内的回退同 [CUTOVER.md](CUTOVER.md) 第 9 节：旧机未释放时可回改 DNS。

---

## 9. 当前状态

- 2026-12-16：**已正式切换为官方逻辑复制**（DTS 增量在高 RTT 下追不上，判据见第 0 节）；
- 三个库结构已按源端 `pg_dump --schema-only` 重建（62 / 123 / 10 张表），
  订阅 `<库>_sub` 已创建，`copy_data = true` 同步进行中；操作细节见
  [postgres-logical-replication-runbook.md](postgres-logical-replication-runbook.md)，实测记录见其第 8 节；
- 目标端迁移期 `synchronous_commit = off`，切流启动应用前恢复 `on`；
- DTS 任务保留作回退，确认逻辑复制健康、全量完成后删除；`*_bak` 快照库保留至切流后 72 小时。