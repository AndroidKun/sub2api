# Redis 数据迁移记录（阿里云 ECS → 新服务器）

> 源：东京 ECS `47.245.54.147`，容器 `sub2api-source-redis`，镜像 `redis:8-alpine`（8.10.3）
> 目标：`sm99x13-02`（38.150.116.213），`/opt/sub2api-infra/redis`，容器 `sub2api-redis`，镜像 `redis:8-alpine`（8.12.2）
> 执行日期：2026-12-09

> **当前状态（2026-12-11）**：上一轮 RDB 导入已完成。切流停写后需要按本文档重新导出/导入，
> 以包含最后一段写入，见 [CUTOVER.md](CUTOVER.md) 第 3 节。

---

## 1. 结果摘要

| 项目 | 数值 |
|---|---|
| 导出时源库 key 数 | 50885 |
| RDB 文件大小 | 5.3 MB（`REDIS0015`） |
| 导入加载 key 数 | 32830（另有 18063 个因 TTL 已过期被丢弃） |
| 最终 `dbsize`（AOF 接管并重启后） | 32542 |

key 数下降属正常：缓存/限流/会话类 key 的 TTL 较短，导出到导入间隔约 17 分钟，过期 key 不会加载。

---

## 2. 方案选择

采用**文件级 RDB 导出/导入**，不向公网暴露 Redis。

备选方案（未采用）：临时 `0.0.0.0:6380` + `DOCKER-USER` 来源白名单，供 redis-shake 之类工具实时同步。注意 Docker 发布端口绕过 UFW，白名单必须写在 `DOCKER-USER` 链（做法同 [db-remote-access.md](db-remote-access.md)）。

---

## 3. 源端导出（东京 ECS）

```bash
# 注意：旧 .env 里 REDIS_PASSWORD 出现两次（历史遗留重复段），必须取最后一条
REDIS_PW=$(sudo grep '^REDIS_PASSWORD=' /opt/sub2api-docker/.env | tail -1 | cut -d= -f2-)
echo "len=${#REDIS_PW}"    # 确认是单个值

sudo docker exec -e REDISCLI_AUTH="$REDIS_PW" sub2api-source-redis redis-cli ping
sudo docker exec -e REDISCLI_AUTH="$REDIS_PW" sub2api-source-redis redis-cli --rdb /tmp/redis-export.rdb
sudo docker cp sub2api-source-redis:/tmp/redis-export.rdb /tmp/redis-export.rdb
sudo docker exec -e REDISCLI_AUTH="$REDIS_PW" sub2api-source-redis redis-cli dbsize   # 记录导出时的基准值
```

**坑 1：AUTH failed: WRONGPASS**

用 `grep` 直接取值会把两行重复的 `REDIS_PASSWORD` 拼成一个多行变量，导致密码错误。必须 `grep ... | tail -1 | cut -d= -f2-`。

---

## 4. 传输

```bash
# 方案 A：经 Mac 中转
scp root@47.245.54.147:/tmp/redis-export.rdb redis-export.rdb
scp redis-export.rdb ops@38.150.116.213:~/

# 方案 B：服务器直传（旧 → 新）
scp /tmp/redis-export.rdb ops@38.150.116.213:~/
```

传输后校验文件：

```bash
ls -lh redis-export.rdb
head -c 9 redis-export.rdb    # 应输出 REDIS0015
```

---

## 5. 目标端导入

**顺序必须严格为：停容器 → 清 AOF 与旧 RDB → 放入导入文件 → 启动。** 验证完成前不要 `down`/`stop`。

```bash
cd /opt/sub2api-infra/redis
docker compose down

rm -rf /opt/sub2api-infra/data/redis/appendonlydir /opt/sub2api-infra/data/redis/dump.rdb
mv ~/redis-export.rdb /opt/sub2api-infra/data/redis/dump.rdb

# 临时关闭 AOF：appendonly "yes" → "no"
sed -i 's/^      - "yes"$/      - "no"/' docker-compose.yml

docker compose up -d
docker compose logs redis --tail 15
docker exec sub2api-redis redis-cli dbsize
```

预期日志：

```
Loading RDB produced by version 8.10.3
RDB age <导出后经过的秒数>
Done loading RDB, keys loaded: 32830, keys expired: 18063.
```

**坑 2：`dbsize` 为 0，日志显示 `keys loaded: 0`（但 RDB 已加载）**

Redis 的已知行为：`appendonly yes` 且 AOF 文件不存在时，Redis **不加载 RDB，直接以空数据集启动**（日志 `BGSAVE done, 0 keys saved`，随后生成空的 AOF base）。因此导入阶段必须先用 `appendonly no` 启动加载 RDB。

**坑 3：导入文件被覆盖成空快照**

compose 中有 `--save "60" "1"`，`docker compose down`/`stop`（SIGTERM 优雅关闭）时 Redis 会把当前数据集落盘为 `dump.rdb`。若在空数据集状态下关闭，导入的 `dump.rdb` 会被覆盖（日志特征：`RDB age 16 seconds`、`keys loaded: 0`）。所以必须先停容器再放文件；或者随时保证 `dump.rdb` 有可用副本（`~/redis-export.rdb`）。

---

## 6. 恢复 AOF 并持久化

确认 `dbsize` 符合预期后：

```bash
docker exec sub2api-redis redis-cli config set appendonly yes
sleep 3
ls /opt/sub2api-infra/data/redis/appendonlydir
# 预期：appendonly.aof.1.base.rdb  appendonly.aof.1.incr.aof  appendonly.aof.manifest

# 恢复 compose 配置
sed -i 's/^      - "no"$/      - "yes"/' docker-compose.yml
docker compose up -d

docker exec sub2api-redis redis-cli dbsize    # 重启后与切换前基本一致即成功
```

最终实测：重启后 `dbsize 32542`（切换前 32822，差额为期间 TTL 过期），AOF 正常接管。

---

## 7. 验证清单

```bash
docker exec sub2api-redis redis-cli dbsize
docker exec sub2api-redis redis-cli info keyspace
docker exec sub2api-redis redis-cli --scan | cut -d: -f1 | sort | uniq -c | sort -rn | head -20
```

- 新旧 `dbsize` 差值在合理范围内（缓存类数据允许轻微偏差）；
- `info keyspace` 的 `db0:keys/expires` 基本一致；
- key 前缀分布逐项对应，没有整个前缀缺失（缺失说明 AOF/RDB 加载出错）。

---

## 8. 重做方式

导入失败或需要重新导入时，从头执行第 5 节即可。注意两点：

1. 每一次重做前都先 `docker compose down`，并删除 `appendonlydir` 与 `dump.rdb`；
2. 保留一份 `~/redis-export.rdb` 副本，避免被优雅关闭落盘覆盖后还要回源端重新导出。

---

## 9. 相关文件

| 文件 | 说明 |
|---|---|
| `redis-compose.yml` | 目标 Redis 的 compose（仓库记录） |
| `db-remote-access.md` | DOCKER-USER 白名单 / 临时开放公网的通用做法 |
