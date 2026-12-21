# Redis 数据迁移记录（阿里云 ECS → 新服务器）

> 源：东京 ECS `47.245.54.147`，容器 `sub2api-source-redis`，镜像 `redis:8-alpine`（8.10.3）
> 目标：`sm99x13-02`（38.150.116.213），`/opt/sub2api-infra/redis`，容器 `sub2api-redis`，镜像 `redis:8-alpine`（8.12.2）
> 执行日期：2026-12-09

> **当前状态（2026-12-11）**：上一轮 RDB 导入已完成。切流停写后需要按本文档重新导出/导入，
> 以包含最后一段写入，见 [CUTOVER.md](CUTOVER.md) 第 3 节。
>
> **完整演练（2026-12-15）**：切流前按本文档从头演练通过——导出基准 68771 keys → 新机加载
> 57760（过期 11079）→ `config set appendonly yes` → 重启后 `dbsize 57004`，AOF 正常接管。
> 窗口内正式导入复用同一流程，只需替换 RDB 文件。演练时顺带设置 `vm.overcommit_memory=1`。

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

备选方案（未采用）：临时 `0.0.0.0:6380` + `DOCKER-USER` 来源白名单，供 redis-shake 之类工具实时同步。注意 Docker 发布端口绕过 UFW，白名单必须写在 `DOCKER-USER` 链（做法同 [sub2api-infra/postgres/db-remote-access.md](sub2api-infra/postgres/db-remote-access.md)）。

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

---

## 10. 实时主从复制（2026-12-16 已验证可用）

切流窗口内免去 RDB 导入，旧机 Redis 作为主库实时同步到新机从库，切流时提升。

```
旧机 Redis (127.0.0.1:6380, master)
   ▲ ssh -R 16380（旧机→新机，key /root/.ssh/id_new_server）
新机 sshd (127.0.0.1:16380)
   ▲ socat (172.18.0.1:16381 → 127.0.0.1:16380)
新机 Redis 容器 (172.18.0.1:16381, replica)
```

### 10.1 建立复制

隧道（旧机）和 socat（新机）均用 **systemd 服务**常驻（2026-12-17 起；此前用 nohup 启的进程
会随 SSH 会话断开丢失，见 10.5）：

```bash
# ① 旧机：隧道服务（短脚本包一层，避免 unit 里长行被 heredoc 粘贴断行）
cat > /usr/local/sbin/redis-repl-tunnel.sh <<'EOF'
#!/bin/sh
exec /usr/bin/ssh -N \
  -R 16380:127.0.0.1:6380 \
  -o ServerAliveInterval=15 \
  -o ServerAliveCountMax=3 \
  -o ExitOnForwardFailure=yes \
  -i /root/.ssh/id_new_server \
  ops@38.150.116.213
EOF
chmod +x /usr/local/sbin/redis-repl-tunnel.sh

cat > /etc/systemd/system/redis-repl-tunnel.service <<'EOF'
[Unit]
Description=Redis replication SSH tunnel to sm99x13-02
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=/usr/local/sbin/redis-repl-tunnel.sh
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now redis-repl-tunnel

# ② 新机：socat 服务
cat > /etc/systemd/system/redis-repl-socat.service <<'EOF'
[Unit]
Description=socat bridge for Redis replication tunnel
After=network-online.target docker.service
Wants=network-online.target docker.service

[Service]
Type=simple
ExecStart=/usr/bin/socat TCP-LISTEN:16381,bind=172.18.0.1,reuseaddr,fork TCP:127.0.0.1:16380
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now redis-repl-socat

# ③ 新机：ufw 放行容器→宿主网桥流量（否则 60s connect 超时循环）
ufw allow from 172.18.0.0/16 to 172.18.0.1 port 16381 proto tcp

# ④ 新机容器：设置主库认证并开启复制（会先 FLUSH 从库现有数据）
docker exec sub2api-redis redis-cli CONFIG SET masterauth '<旧机Redis密码>'
docker exec sub2api-redis redis-cli REPLICAOF 172.18.0.1 16381
```

### 10.2 验证

```bash
docker exec sub2api-redis redis-cli INFO replication | grep -E 'role|master_link_status|master_sync_in_progress|slave_repl_offset'
docker exec sub2api-redis redis-cli DBSIZE
# 旧机对比
sudo docker exec -e REDISCLI_AUTH="$REDIS_PW" sub2api-source-redis redis-cli INFO replication | grep -E 'connected_slaves|master_repl_offset'
```

预期：`role:slave`、`master_link_status:up`、`master_sync_in_progress:0`、`connected_slaves:1`、offset 接近、DBSIZE 接近。

### 10.3 坑

1. **密码来源**：新机 compose 只注入 `REDISCLI_AUTH`，没有 `REDIS_PASSWORD`；`docker inspect` 提不到密码，
   直接用 `docker exec sub2api-redis redis-cli ...`（REDISCLI_AUTH 自动认证），不要加 `-a`。
2. **ufw 拦截**：宿主自测 `172.18.0.1:16381` 通，但容器视角超时（`nc` rc=143），
   日志表现为 `Timeout connecting to the MASTER` 每 61 秒循环——就是 ufw INPUT 链 DROP，第 ③ 步解决。
3. **REPLICAOF 会清空从库**：执行前确认新机现有数据可丢弃（演练数据无妨）。
4. 复制期间从库只读（`replica-read-only yes`），业务应用不能启动。

### 10.4 切流时提升

```bash
# 1) 停旧机应用后，确认 offset 追平（差值为 0 或个位数）
docker exec sub2api-redis redis-cli INFO replication | grep -E 'master_link_status|slave_repl_offset'

# 2) 提升为主库
docker exec sub2api-redis redis-cli REPLICAOF NO ONE
docker exec sub2api-redis redis-cli INFO replication | grep role          # role:master
docker exec sub2api-redis redis-cli CONFIG SET masterauth ''

# 3) 清理隧道与放行规则
pkill -f 'socat TCP-LISTEN:16381'
ufw delete allow from 172.18.0.0/16 to 172.18.0.1 port 16381 proto tcp
# 旧机：
pkill -f 'ssh -N -R 16380'
```

提升后 Redis 数据即为切流时刻最新状态，无需再导 RDB；RDB 导入流程保留作兜底。

### 10.5 事故记录：隧道/socat 进程丢失（2026-12-17）

- **现象**：演练前置检查新机 Redis `master_link_status:down`
  （`master_link_down_since_seconds:26711`，约 7.4 小时），日志刷 `Connection refused`；
  旧机 `ssh -N -R` 隧道和新机 socat 进程都已不存在（16380/16381 无监听）。
- **原因**：两者此前是在 SSH 会话里用 `nohup ... &` 启动的，会话断开/进程被带走后丢失；
  旧机隧道日志有 `Timeout, server 38.150.116.213 not responding`。
  另外第一次写 systemd unit 时 ExecStart 长行被 heredoc 粘贴断成两行，
  systemd 报 `status=255/EXCEPTION`，改用 `/usr/local/sbin/redis-repl-tunnel.sh` 包裹后正常。
- **处置**：改为 systemd 常驻服务（见 10.1 ① ②，`Restart=always` + `ServerAliveInterval=15`），
  重启后从库自动重连：`master_link_status:up`、`connected_slaves:1`，
  offset 追上主库（实测主 4253731493 / 从 4253776013，采样时差），DBSIZE 82221。
- **教训**：跨机长连接一律用 systemd（或 autossh）常驻，不要依赖终端会话。
