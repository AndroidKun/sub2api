# 逻辑复制同步操作手册（三库全量 + 增量）

> 目标：用 PostgreSQL 内置逻辑复制，把源端（阿里云 RDS PostgreSQL，东京）的
> `sub2api` / `sub2api_latest` / `sub2apipay` 三个库同步到新服务器（`sm99x13-02` / `38.150.116.213`，
> 本机 Docker `sub2api-postgres`，PG 18）。
> 设计说明与取舍见 [postgres-logical-replication.md](postgres-logical-replication.md)；
> 切流整体流程见 [CUTOVER.md](CUTOVER.md)；序列处理见 [postgres-sequence-reset.md](postgres-sequence-reset.md)。

---

## 0. 环境与约定

| 项 | 值 |
|---|---|
| 源端 | `pgm-0iw3wm52d17li9bcwo.pgsql.japan.rds.aliyuncs.com:5432`（PG 18.6，`wal_level=logical`） |
| 源端复制账号 | `repl_sub2api`（`LOGIN REPLICATION`） |
| 目标端 | `sm99x13-02`，容器 `sub2api-postgres`（PG 18），端口 `127.0.0.1:15432` |
| 库 | `sub2api`（62 表）、`sub2api_latest`（123 表）、`sub2apipay`（10 表） |
| 命名 | 发布 `<库>_pub`，订阅 `<库>_sub`；迁移前快照库保留为 `*_bak`（切流稳定后删除） |
| 连接方式 | 源端未开 SSL，统一 `sslmode=disable`；迁移结束后轮换密码 |

目标端关键参数（已设置）：

```
max_logical_replication_workers = 12   # 三订阅 × (1 apply + 3 sync) 上限
max_worker_processes            = 24
max_sync_workers_per_subscription = 3
synchronous_commit              = off  # 迁移期，切流前恢复 on
```

---

## 1. 一次性准备

### 1.1 源端体检

```sql
SELECT version();
SHOW wal_level;                 -- logical
SHOW max_replication_slots;     -- 16
SHOW max_wal_senders;           -- 64
```

参数组建议：`max_slot_wal_keep_size = 10240`（10GB），防止订阅异常时 WAL 无限保留撑爆磁盘。

源端白名单放行目标公网 IP `38.150.116.213`。

### 1.2 源端账号与发布（每个库分别执行，务必确认当前库）

```sql
-- 幂等建账号（只执行一次）
DO $$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'repl_sub2api') THEN
    CREATE ROLE repl_sub2api LOGIN REPLICATION PASSWORD '<强密码>';
  END IF;
END $$;
```

```sql
-- 对 sub2api / sub2api_latest / sub2apipay 各执行一次
SELECT current_database();          -- 先确认！GRANT/发布错库是高频坑
GRANT USAGE ON SCHEMA public TO repl_sub2api;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO repl_sub2api;
CREATE PUBLICATION <库>_pub FOR ALL TABLES;
```

验证：

```sql
SELECT current_database(), pubname, puballtables FROM pg_publication;
```

### 1.3 目标端连接变量与辅助函数

```bash
read -rs SRC_PGPASSWORD && export SRC_PGPASSWORD   # 或 export SRC_PGPASSWORD='...'（单引号）
export SRC_HOST='pgm-0iw3wm52d17li9bcwo.pgsql.japan.rds.aliyuncs.com'

srcq() {
  docker exec -e PGPASSWORD="$SRC_PGPASSWORD" sub2api-postgres \
    psql -h "$SRC_HOST" -p 5432 -U repl_sub2api -d "${2:-sub2api_latest}" -c "$1"
}
```

连通验证：

```bash
docker exec -e PGPASSWORD="$SRC_PGPASSWORD" sub2api-postgres \
  psql -h "$SRC_HOST" -p 5432 -U repl_sub2api -d sub2api_latest -c "select 1;"
```

### 1.4 目标端参数

`ALTER SYSTEM` 不能放在事务块里：`psql -c` 带多条语句会被包成一个事务，
**必须拆成多个 `-c`**。

```bash
docker exec sub2api-postgres psql -U sub2api -d postgres \
  -c "ALTER SYSTEM SET max_logical_replication_workers = 12;" \
  -c "ALTER SYSTEM SET max_worker_processes = 24;" \
  -c "ALTER SYSTEM SET max_sync_workers_per_subscription = 3;" \
  -c "ALTER SYSTEM SET synchronous_commit = off;"
docker restart sub2api-postgres
```

### 1.5 目标端建库与结构导入

先给已有库改名保留（`ALTER DATABASE` 要求无连接；用 `docker exec -i` 传 heredoc）：

```bash
docker exec sub2api-postgres psql -U sub2api -d postgres -c "
select datname, count(*) from pg_stat_activity
where datname in ('sub2api','sub2api_latest','sub2apipay') group by 1;"   # 必须为空

docker exec -i sub2api-postgres psql -U sub2api -d postgres <<'SQL'
ALTER DATABASE <库> RENAME TO <库>_bak;
SQL
```

建新库并导入结构（结构以源端为准）：

```bash
for db in sub2api sub2api_latest sub2apipay; do
  docker exec sub2api-postgres psql -U sub2api -d postgres -c \
    "CREATE DATABASE $db OWNER sub2api;" || { echo "CREATE FAILED"; continue; }

  docker exec -e PGPASSWORD="$SRC_PGPASSWORD" sub2api-postgres sh -c \
    "pg_dump -h $SRC_HOST -p 5432 -U repl_sub2api -d $db \
       --schema-only --no-owner --no-privileges \
     | psql -U sub2api -d $db -v ON_ERROR_STOP=1" >/tmp/dump_$db.log 2>&1
  echo "$db exit=$? errors=$(grep -c '^ERROR\|pg_dump: error' /tmp/dump_$db.log)"

  docker exec sub2api-postgres psql -U sub2api -d $db -tAc \
    "select 'tables='||count(*) from information_schema.tables
     where table_schema='public';"
done
```

通过标准：每库 `exit=0`、`errors=0`、表数 = 源端（62 / 123 / 10）。

> 注意：`pg_dump | psql` 管道退出码取 psql，pg_dump 失败会产生「空流但 exit=0」的假成功，
> 所以必须同时检查日志里的 `errors=` 和表数两项。

建订阅前确认目标表为空：

```bash
docker exec sub2api-postgres psql -U sub2api -d sub2api -tAc "select count(*) from users;"
docker exec sub2api-postgres psql -U sub2api -d sub2api_latest -tAc "select count(*) from usage_logs;"
```

---

## 2. 创建订阅

密码走 psql 变量注入 + `\gexec` 拼语句：密码不出现在 SQL 文本和 shell 历史中，
内层 `replace(replace(...))` 负责 libpq conninfo 转义（反斜杠翻倍、单引号加 `\`）。

```bash
for pair in \
  "sub2api:sub2api_sub:sub2api_pub" \
  "sub2api_latest:sub2api_latest_sub:sub2api_latest_pub" \
  "sub2apipay:sub2apipay_sub:sub2apipay_pub"; do

  db=${pair%%:*}; rest=${pair#*:}; sub=${rest%%:*}; pub=${rest##*:}
  echo "=== $db -> $sub ==="

  docker exec -i sub2api-postgres psql -U sub2api -d "$db" \
    -v pw="$SRC_PGPASSWORD" -v srchost="$SRC_HOST" \
    -v subname="$sub" -v dbname="$db" -v pubname="$pub" <<'SQL'
SELECT format(
  'CREATE SUBSCRIPTION %I CONNECTION %L PUBLICATION %I WITH (copy_data = true)',
  :'subname',
  format('host=%s port=5432 dbname=%s user=repl_sub2api password=''%s'' sslmode=disable',
         :'srchost', :'dbname',
         replace(replace(:'pw', E'\\', E'\\\\'), '''', E'\\''')),
  :'pubname'
)
\gexec
SQL
done
```

- 正常输出：每库一行 `CREATE SUBSCRIPTION`（伴随 `NOTICE: created replication slot ...`）；
- 创建失败**不会留下任何残留**（槽自动清理），修好后重跑该库即可；
- `docker exec` **必须带 `-i`**，否则 heredoc 不会进入容器，命令静默空跑。

---

## 3. 进度与健康监控

### 3.1 三个常用查询

> `pg_stat_subscription` 和 `pg_stat_progress_copy` 都是**集群级视图**，
> 在任意一个库里查都能看到全部订阅/COPY，不要按库分别比对。

```bash
# ① 订阅 worker（relid 为空的是 apply worker，带 relid 的是表同步 worker）
docker exec sub2api-postgres psql -U sub2api -d postgres -c "
select subname, pid, relid from pg_stat_subscription
order by subname, relid nulls first;"

# ② 表级同步状态（在对应库执行）
docker exec sub2api-postgres psql -U sub2api -d sub2api_latest -c "
select srsubstate, count(*) from pg_subscription_rel group by 1 order by 1;"

# ③ COPY 进度（cluster 级；分区表 bytes_total 恒为 0，只看 bytes_processed 增长）
docker exec sub2api-postgres psql -U sub2api -d sub2api_latest -c "
select relid::regclass, bytes_processed/1048576 as mb_done
from pg_stat_progress_copy order by bytes_processed desc;"

# ④ 源端槽位与落后
srcq "select slot_name, active,
       pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), confirmed_flush_lsn)) as lag
      from pg_replication_slots order by 2 desc;"
```

`srsubstate` 状态码：

| 值 | 含义 |
|---|---|
| `i` | 初始化/排队，等表同步 worker |
| `d` | 正在 COPY 数据 |
| `f` | 表拷贝完成，等待切换流式 |
| `s` | 已同步（旧版本） |
| `r` | **已同步并在流式中**（PG 16+，正常终态） |

源端槽位判读：

- `<库>_sub` 主槽：lag 应为**字节级～几百 KB**，说明增量近实时；
- `pg_*_sync_*` 临时槽：COPY 期间保留的 WAL，几十～几百 MB 属正常，表拷完自动删除并释放；
- 临时槽 lag 超过 10GB → 目标端跟不上，检查 worker 是否还活着。

### 3.2 吞吐与剩余时间

```bash
# 隔 10 分钟采样两次，mb_done 差 ÷ 时间 = 拷贝速率
docker exec sub2api-postgres psql -U sub2api -d sub2api_latest -c \
  "select relid::regclass, bytes_processed/1048576 as mb_done from pg_stat_progress_copy;"
```

实测参考：单订阅双表并行约 **4.5MB/s**；三订阅并发约 **2MB/s**。
`sub2api_latest` 全量（数据约 25GB）约 **2–3 小时**，`sub2api`/`sub2apipay` 几分钟内完成。

### 3.3 告警信号（每 15–20 分钟看一次）

| 现象 | 处理 |
|---|---|
| `out of logical replication worker slots` 日志 | 扩 `max_logical_replication_workers` / `max_worker_processes` 后重启 |
| `pg_stat_progress_copy` 某表 mb_done 20 分钟不动 | 查 `pg_stat_subscription` worker 是否消失；查容器日志有无 apply 报错 |
| 主槽 lag 持续增长 | 目标端 apply 卡住，看日志 |
| 临时槽 lag > 10GB | 同上，注意源端磁盘 |
| 只有部分订阅有 worker | 检查 `subenabled`、worker 池余量；可对该订阅 `DISABLE/ENABLE` 重启 worker |

---

## 4. 全量完成判定

三个条件同时满足：

1. `pg_stat_progress_copy` 返回 0 行（所有 COPY 结束）；
2. 每库 `pg_subscription_rel` 全部为 `r`：
   ```bash
   for db in sub2api sub2api_latest sub2apipay; do
     docker exec sub2api-postgres psql -U sub2api -d $db -tAc \
       "select '$db', srsubstate, count(*) from pg_subscription_rel group by 2;"
   done
   ```
3. 源端三个主槽 `lag` 压到字节级并稳定，临时槽全部消失：
   ```bash
   srcq "select slot_name, active,
          pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), confirmed_flush_lsn)) as lag
         from pg_replication_slots order by 1;"
   ```

记录三个数：**全量总耗时 / 追平耗时 / 最终 lag**。

行数对照（目标端 vs 源端，抽关键表）：

```bash
for db in sub2api sub2api_latest sub2apipay; do
  echo "--- $db ---"
  echo -n "目标: "; docker exec sub2api-postgres psql -U sub2api -d $db -tAc \
    "select count(*) from users;" 2>/dev/null || echo "(无 users 表)"
  echo -n "源端: "; docker exec -e PGPASSWORD="$SRC_PGPASSWORD" sub2api-postgres \
    psql -h "$SRC_HOST" -p 5432 -U repl_sub2api -d $db -tAc \
    "select count(*) from users;" 2>/dev/null || echo "(无 users 表)"
done
```

（`sub2apipay` 为 Prisma 项目、主键为 text/cuid，无 `users` 表属正常，以其 `srsubstate` 全 `r` 为准。）

---

## 5. 收尾流程（停写窗口内执行）

1. **停旧站写入**（按 [CUTOVER.md](CUTOVER.md) 9.1 的停止脚本，B 机先停、A 机后停）；
2. **确认延迟归零**：三个主槽均满足 `confirmed_flush_lsn = pg_current_wal_lsn()`：
   ```bash
   srcq "select slot_name,
           pg_wal_lsn_diff(pg_current_wal_lsn(), confirmed_flush_lsn) as lag_bytes
          from pg_replication_slots where slot_name like '%\_sub' order by 1;"
   ```
   注意：停写后仍有少量 tail 数据，等 `lag_bytes` 归零再继续；
3. **数据校验**：行数对照 + 关键表抽样 checksum（按 id 取模分段对比）；
4. **拆除订阅**（在各自库执行，会自动删除源端槽）：
   ```bash
   for db in sub2api sub2api_latest sub2apipay; do
     docker exec sub2api-postgres psql -U sub2api -d $db -c \
       "DROP SUBSCRIPTION <库>_sub;"
   done
   ```
   读取中途取消拷贝时，临时槽可能残留，逐个清理：
   ```sql
   -- 源端
   SELECT pg_drop_replication_slot('pg_xxxx_sync_yyyy');
   ```
5. **序列重置**：三库分别执行 [postgres-sequence-reset.md](postgres-sequence-reset.md) 的脚本
   （逻辑复制不同步序列，这一步不能省）；
6. **恢复持久性参数**：
   ```bash
   docker exec sub2api-postgres psql -U sub2api -d postgres \
     -c "ALTER SYSTEM SET synchronous_commit = on;" \
     -c "SELECT pg_reload_conf();"
   ```
7. **启动应用**（顺序同 CUTOVER.md 第 3 节：18090/18081-83 → 8080 → pay → 5173）；
8. **源端清理**：删除 `repl_sub2api` 账号（`DROP ROLE repl_sub2api;`），
   或保留但立即轮换密码；删除三个 `<库>_pub` 发布（若不再需要）；
9. **备份库**：`*_bak` 保留至切流后观察 72 小时，确认无回退需求后再 `DROP DATABASE ... WITH (FORCE)`。

---

## 6. 故障处理速查

| 症状 | 根因 | 处理 |
|---|---|---|
| `password authentication failed` | 密码含 `$`/`` ` ``/`\` 被 shell 解析；或账号密码未设置 | 用 `PGPASSWORD` 环境变量 + 单引号；`ALTER ROLE ... PASSWORD` 重设 |
| `server does not support SSL` | 源端未开 SSL | 连接串改 `sslmode=disable` |
| `permission denied for table xxx` | GRANT 执行在了别的库，或执行账号不是 owner | 在正确库用 owner/高权限账号重授，留意 `WARNING` |
| `pg_dump` 后表数为 0 但显示 OK | pg_dump 失败产生空流，管道退出码为 psql 的 0 | 同时检查日志 `errors=` 与表数 |
| `ALTER SYSTEM cannot run inside a transaction block` | 多条语句放进一个 `-c` | 拆成多个 `-c` 或用 heredoc |
| heredoc 命令无输出也无报错 | `docker exec` 缺 `-i` | 补 `-i` |
| `out of logical replication worker slots` | worker 池不够（3 订阅需最多 12） | `max_logical_replication_workers=12`、`max_worker_processes=24` 后重启 |
| 订阅只有 apply 没有表同步 worker | worker 池不足的余波 | 扩池重启；或对该订阅 `DISABLE; ENABLE;` |
| 临时槽残留、`CREATE SUBSCRIPTION` 失败 | 取消的 COPY 不自动删槽 | 源端 `pg_drop_replication_slot(...)` 手工清理 |
| 目标端表数据重复 | 订阅建立前表里已有数据 | 清空表（`TRUNCATE ... RESTART IDENTITY CASCADE`）后重建订阅 |
| 订阅报错后不再推进 | apply worker 退出重试 | `ALTER SUBSCRIPTION <x> DISABLE; ENABLE;` 或整体重启 PG |
| 日志 `apply worker ... could not connect ... Operation timed out` 后退出 | 跨洋连接偶发超时 | 自动重连；槽保留 WAL，无数据丢失，确认 km 内 lag 回落即可 |

---

## 7. 回退

- 订阅误删 / 数据损坏：清空对应库 → 重建订阅（`copy_data = true`）重新全量；
- 切流后发现问题需回旧站：按 CUTOVER.md 第 9 节，旧站未释放前改 DNS 回退；
  逻辑复制拆除后已无法反向同步，回退依赖旧站自身数据 + 备份库。

---

## 8. 本次实测记录（2026-12-16）

| 项 | 值 |
|---|---|
| 源端 | PolarDB PG 18.6，`wal_level=logical`，槽位 16、wal_senders 64 |
| 目标端 | Docker PG 18，32 核 / 60GB 内存，未设 CPU 限制 |
| 全量吞吐（单订阅双表） | ~4.5MB/s（`usage_logs` 单表 3.3MB/s） |
| 全量吞吐（三订阅并发） | ~2MB/s |
| `sub2api` | 62 表；`users` 614 行，与源端一致 |
| `sub2apipay` | 10 表（Prisma，无 `users` 表） |
| `sub2api_latest` | 123 表；主表 `usage_logs` 约 5878 万行（快照时点） |
| 增量延迟 | 主槽常年 < 1MB，停写后归零 |
| 踩坑 | worker 池不足、密码特殊字符、GRANT 落错库、`-i` 遗漏、`ALTER SYSTEM` 事务块 |