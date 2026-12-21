# PostgreSQL 迁移后序列修复记录（DTS 同步 → 主键冲突）

> 环境：`sm99x13-02`，容器 `sub2api-postgres`（`postgres:18-alpine`）
> 数据库：`sub2api` / `sub2api_latest` / `sub2apipay`（阿里云 DTS 从 RDS 同步）
> 执行日期：2026-12-09

> **当前状态（2026-12-11）**：序列已在本轮迁移后修复。最终切流重同步会重建表，必须对
> `sub2api`、`sub2api_latest`、`sub2apipay` 三个库重新执行本脚本，见 [CUTOVER.md](CUTOVER.md) 第 3 节。
>
> **补充（2026-12-15）**：`sub2apipay` 为 Prisma 项目，主键是 `text`/`varchar`（cuid），库内无序列，
> 脚本在该库执行输出 0 条属正常，无需处理。需要核对的是 `sub2api`、`sub2api_latest`。

---

## 1. 现象

sub2api 0.2.28 在新服务器启动后，健康检查通过、HTTP 200，但日志持续报主键冲突：

```
ERROR [OpsMetricsCollector] collect failed:
  pq: duplicate key value violates unique constraint "ops_system_metrics_pkey"

ERROR channel_monitor: insert history failed:
  pq: duplicate key value violates unique constraint "channel_monitor_histories_pkey"

WARN  ops system log sink flush failed:
  pq: duplicate key value violates unique constraint "ops_system_logs_pkey"
```

## 2. 根因

DTS 只同步**数据**，不同步**序列当前值**：

- 表里最大 id 已经是 661470，而对应序列 `last_value` 只有 16；
- 应用插入不指定 id，依赖 `DEFAULT nextval(...)`，nextval 从 16 之后开始，与已有行主键碰撞。

另外发现 DTS 重建表时**丢失了序列与列的 `OWNED BY` 关联**（`pg_depend` 中无关联记录），因此常见的修复脚本 `pg_get_serial_sequence(...)` 会返回 NULL，循环匹配不到任何列——第一版修复脚本执行后没有任何 NOTICE、序列未变，就是这个原因。

## 3. 诊断

```bash
# 序列值与表最大 id 对比
docker exec sub2api-postgres psql -U sub2api -d sub2api_latest -c "
select max(id) as max_id,
       (select last_value from ops_system_metrics_id_seq) as seq_last,
       (select is_called from ops_system_metrics_id_seq) as seq_called
from ops_system_metrics;"
```

实测（修复前）：

```
 max_id | seq_last | seq_called
--------+----------+------------
 661470 |       16 | t
```

确认没有重复行（排除双写导致的数据重复）：

```bash
docker exec sub2api-postgres psql -U sub2api -d sub2api_latest -c "
select id, count(*) from ops_system_metrics group by id having count(*) > 1;"
```

验证 `pg_get_serial_sequence` 是否失效（返回 NULL 即证明 OWNED BY 丢失）：

```bash
docker exec sub2api-postgres psql -U sub2api -d sub2api_latest -c "
select pg_get_serial_sequence('ops_system_metrics','id');"
```

## 4. 修复

脚本：[reset-sequences.sql](reset-sequences.sql)。核心思路：不依赖 `pg_get_serial_sequence`，改为从 `pg_attrdef` 中列的默认值 `nextval('seq'::regclass)` 解析序列名，再把序列 `setval` 到该表当前最大 id。

```sql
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
```

对全部三个库执行：

```bash
for db in sub2api_latest sub2api sub2apipay; do
  echo "===== $db ====="
  docker exec -i sub2api-postgres psql -U sub2api -d "$db" -f /path/to/reset-sequences.sql
done
```

## 5. 验证

```bash
# 1) 序列已追平（seq_last >= max_id）
docker exec sub2api-postgres psql -U sub2api -d sub2api_latest -c "
select max(id) as max_id,
       (select last_value from ops_system_metrics_id_seq) as seq_last
from ops_system_metrics;"

# 2) 日志不再出现 duplicate key（返回 0）
docker logs --since 5m sub2api 2>&1 | grep -ci duplicate

# 3) 服务正常
curl -s -o /dev/null -w 'HTTP %{http_code}\n' http://127.0.0.1:18090/

# 4) 业务数据量正常（旧库约 1400+）
docker exec sub2api-postgres psql -U sub2api -d sub2api_latest -tAc "select count(*) from users;"
```

实测结果：

- `sub2api_latest` 共修复 45 个序列，关键值：`users -> 1457`、`usage_logs -> 57294550`、`settings -> 31541`、`ops_system_metrics -> 661470`；
- `seq_last = max_id`；
- 日志中 duplicate key 消失；
- `HTTP 200`，`users = 1423`。

## 6. 遗留事项与建议

1. **恢复序列归属**：DTS 未保留 `OWNED BY`，导致 `pg_get_serial_sequence` 失效、`pg_dump` 不带序列归属。可在业务稳定后批量执行：
   ```sql
   ALTER SEQUENCE ops_system_metrics_id_seq OWNED BY ops_system_metrics.id;
   ```
   其余表同理（可用 `\d 表名` 查看默认值确认序列名）。
2. **DTS 双写期间不要同时启动新实例**：源库应用持续生成新 id，DTS 以显式 id 写入目标库，与新实例序列生成的 id 空间重叠，主键冲突是结构性问题，重置序列也解决不了。切换前必须停止增量同步。
3. **迁移检查清单补充**：任何 DTS/逻辑复制迁移完成后，固定执行本脚本作为收尾步骤。
