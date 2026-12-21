# 数据库灾备与备份方案（数据库备份 + PITR）

> 状态：**方案已设计，待切流完成后实施**（见 CUTOVER.md 第 10 节待办）。
> 适用：新服务器 `sm99x13-02`（38.150.116.213）本机 PostgreSQL 18（容器 `sub2api-postgres`，
> 库 `sub2api` / `sub2api_latest` / `sub2apipay`）以及 Redis（`sub2api-redis`）。

---

## 0. 背景与现状

切流完成后，数据集中在新服务器单机 Docker PG 上：

| 项 | 现状 |
|---|---|
| 实例 | 单机 `sub2api-postgres`（PG 18，Docker），数据目录 `/opt/sub2api-infra/data/postgres` |
| 磁盘 | 单块 `nvme0n1`（1.8T），**无 RAID、无冗余** |
| 库规模 | `sub2api_latest` 数十 GB；`sub2api` ~57MB、`sub2apipay` ~11MB |
| 备份 | 目前无自动备份（切流后旧机 RDS 下线） |

风险：磁盘/VPS 故障 → 数据全丢；误删/误更新 → 无时间点回退；勒索/凭证泄露 → 无隔离副本。

### 目标指标

| 指标 | 目标 |
|---|---|
| RPO（最多丢多少数据） | ≤ 1 分钟（WAL 连续归档） |
| RTO（恢复耗时） | 1–2 小时（拉备份 + 启 PG + 切应用） |
| 保留窗口 | 任意时间点回退 7 天；周级保留 4 周 |

> 前提：`synchronous_commit` 已恢复 `on`（迁移期 `off`，切流启动应用前必须恢复）；
> 同步期间不要配置归档/备份，等全量同步与切流完成后再做。

---

## 1. 方案总览

**对象存储 + 物理备份 + WAL 连续归档（PITR）**，工具选 pgBackRest；备选 WAL-G。

```
                ┌─────────────── 新机 sm99x13-02 ───────────────┐
                │  postgres:18 (Docker)                        │
                │   ├─ archive_mode=on → archive_command        │
                │   │     → pgBackRest 归档 WAL                 │
                │   └─ 每周 full / 每日 diff / 每日 pg_dump      │
                └───────────────┬───────────────────────────────┘
                                │ HTTPS（加密）
                                ▼
                  对象存储（Cloudflare R2 / Backblaze B2 / S3 兼容）
                   - base backup（全量/差异）
                   - WAL 归档（连续）
                   - 独立 bucket + 独立 token + 版本控制
```

### 1.1 备份组合

| 类型 | 工具 | 频率 | 作用 |
|---|---|---|---|
| WAL 连续归档 | `archive_command` + pgBackRest（或 rclone） | `archive_timeout=60s` | RPO ≤1 分钟，任意时间点恢复 |
| 物理全量 | pgBackRest `full` | 每周日 03:00（北京时间） | 恢复基础 |
| 物理差异 | pgBackRest `diff` | 每天 03:00 | 日常恢复点 |
| 逻辑导出（补充） | `pg_dump -Fc` | 每日一次，仅 `sub2api` / `sub2apipay`（几十 MB） | 小库快速回单表/单库，防备份工具链损坏 |
| Redis RDB | `redis-cli --rdb` 或 `save` | 每日 | Redis 会话/缓存非核心，顺带备份 |

保留策略：全量保留 4 周，差异 7 天，WAL 归档 7–14 天（pgBackRest 自动清理）；逻辑 dump 7 份。

### 1.2 存储选型

- **Cloudflare R2**（推荐：无出口流量费，约 $0.015/GB/月）或 Backblaze B2（约 $6/TB/月）；
- 独立 bucket `sub2api-pg-backup`，**独立 API token（仅该 bucket 权限）**，开启版本控制/对象锁；
- 启用 pgBackRest 内置 AES-256 加密（`repo1-cipher-type=aes-256-cbc` + `repo1-cipher-pass`，
  passphrase 单独保存，不要和备份放同一处）；
- 预估体积：压缩后全量 20–50GB、每周一次 + 每日差异 + WAL（每天 1–5GB）；
  月成本大约几美元到十几美元量级（以实际库大小为准）。

### 1.3 部署方式（Docker 环境）

- pgBackRest 装在 PG 容器内（alpine 包/二进制需确认），或单独一个 `pgbackrest` 容器挂载
  `/opt/sub2api-infra/data/postgres`（PGDATA）与配置文件；
- 定时任务用 **systemd timer**（与现有管理方式一致），不放 crontab 裸跑；
- 恢复演练启动独立 PG 容器（不同端口、临时卷），不动生产容器。

---

## 2. 实施步骤（切流完成后执行）

### 2.1 准备对象存储

1. 创建 bucket（如 `sub2api-pg-backup`），开启版本控制；
2. 创建仅该 bucket 读写权限的 API token；
3. 记录 endpoint / bucket / access key / secret（放 `/etc/pgbackrest/` root-only 文件）。

### 2.2 配置 WAL 归档

在 PG 容器 `postgresql.conf` 增加（`ALTER SYSTEM` 或挂载配置）：

```conf
archive_mode = on
archive_command = 'pgbackrest --stanza=sub2api archive-push %p'
archive_timeout = 60s
```

> 修改 `archive_mode` 需要重启 PG，选低峰；先确认 `synchronous_commit=on` 已恢复。

### 2.3 pgBackRest stanza 与首次备份

```bash
# 初始化 stanza（创建 pgBackRest 需要的元数据）
pgbackrest --stanza=sub2api stanza-create
pgbackrest --stanza=sub2api check
pgbackrest --stanza=sub2api backup --type=full
```

`pgbackrest.conf` 关键项（示例，按实际路径/凭据替换）：

```ini
[global]
repo1-type=s3
repo1-s3-endpoint=<R2 endpoint>
repo1-s3-bucket=sub2api-pg-backup
repo1-s3-region=auto
repo1-s3-key=<access key>
repo1-s3-key-secret=<secret>
repo1-cipher-type=aes-256-cbc
repo1-cipher-pass=<passphrase>
repo1-retention-full=4
repo1-retention-diff=7

[sub2api]
pg1-path=/var/lib/postgresql/data
pg1-port=5432
pg1-user=sub2api
```

### 2.4 定时任务（systemd timer）

- `pgbackrest-full.timer`：每周日 03:00 `pgbackrest --stanza=sub2api backup --type=full`
- `pgbackrest-diff.timer`：每天 03:00 `pgbackrest --stanza=sub2api backup --type=diff`
- 每日逻辑导出：`pg_dump -Fc sub2api` / `sub2apipay` → 上传对象存储，保留 7 份
- 每日 Redis RDB 备份 → 同 bucket（可选）

### 2.5 监控告警（复用现有 Prometheus + Alertmanager + Lark）

- 备份任务成功/失败写 Prometheus textfile 指标；
- 新增规则：
  - `BackupLastSuccess > 26h`（24 小时无成功备份）
  - `WALArchiveLag > 10min`（WAL 归档滞后）
- 备份脚本失败退出码非 0，同时发 Lark 通知。

### 2.6 首次恢复演练（必须做）

恢复到一个临时 PG 容器（不同端口、临时卷）→ 校验行数/关键表 checksum → 记录 RTO；
之后每月/每季度演练一次。

---

## 3. 恢复 Runbook（三种场景）

| 场景 | 做法 |
|---|---|
| 误删/误改数据 | `pgbackrest restore --type=time --target="2026-12-18 10:00:00+08"` 到临时实例 → 校验 → 切换应用连接或导出受影响表回灌 |
| 单机磁盘/系统故障 | 新建 VPS → 装 Docker + PG 18 → `pgbackrest restore` 最新备份 + WAL → 启动 → 应用切库（RTO 1–2h） |
| 机房/云商故障 | 同“单机故障”，在另一区域/云商恢复，DNS 切过去 |

---

## 4. 可选进阶：第二台机器做热备（阶段 2）

- 再开一台 VPS 做**异步流复制 standby**（`pg_basebackup` + `primary_conninfo`，只读、可 promote）；
- 好处：机器故障 RTO 分钟级、RPO 秒级；缺点：多一台服务器成本，且防不了逻辑误删
  （错误会同步过去）——**不能替代对象存储的 PITR 备份**；
- 建议切流稳定运行一两个月、确认业务量后再决定是否上。

---

## 5. 实施检查清单

- [ ] 创建对象存储 bucket + 独立 token + 版本控制
- [ ] `synchronous_commit = on` 已恢复
- [ ] 配置 `archive_mode = on`、`archive_command`、`archive_timeout = 60s` 并重启 PG
- [ ] `stanza-create` + `check` + 首次 `backup --type=full`
- [ ] systemd timer：full（每周日）/ diff（每日）/ 逻辑 dump（每日）/ Redis RDB（每日）
- [ ] Prometheus 告警规则（BackupLastSuccess / WALArchiveLag）+ Lark
- [ ] 首次 restore 演练并记录 RTO
- [ ] 更新 CUTOVER.md 第 10 节状态

## 6. 注意事项

- 备份必须在**对象存储（异地）**，不要只放本机盘；不要只依赖 VPS 快照
  （不能时间点恢复，成本高）；
- 备份 passphrase / token 与备份数据分开保存；
- WAL 归档配置改动 PG 需重启，避开业务高峰；
- `synchronous_commit=off` 迁移期不要配归档/备份，等正式切流恢复 `on` 后实施。
