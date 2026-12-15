# PostgreSQL 外网访问与防火墙配置说明

> 服务器：`sm99x13-02` / `38.150.116.213`（Ubuntu 24.04，Docker 29.9.3）
> 数据库：`postgres:18-alpine` 容器 `sub2api-postgres`，实质 PG 18.7
> 更新日期：2026-12-09

---

## 1. 访问模型

宿主机端口 **15432** 映射到容器内 5432，外网仅白名单 IP 可连：

```
Mac / 任何白名单客户端
   │ TCP 183.36.179.219:15432
   ▼
eth0 (38.150.116.213)
   │ nat PREROUTING: DNAT 38.150.116.213:15432 → 容器IP:5432
   ▼
filter FORWARD
   ├─ DOCKER-USER: 来源 != 白名单 → DROP
   └─ DOCKER:      ACCEPT → sub2api-postgres:5432
```

**为什么不能用 UFW 控制？** Docker 发布端口时在 nat 表加 DNAT 规则、在 filter 表的 `DOCKER` 链加 ACCEPT，数据包走 FORWARD 链而不是 INPUT 链，UFW 规则看不到这些流量。`DOCKER-USER` 链位于 `DOCKER` 链之前，是 Docker 官方留的自定义过滤入口。

另外注意：DNAT 之后包的目的端口已变成 5432，所以匹配必须用 `--ctorigdstport 15432`（原始目的端口），不能用 `--dport`。

---

## 2. 配置组成

| 文件 | 作用 |
|---|---|
| `/opt/sub2api-infra/docker-compose.yml` | 端口发布：`0.0.0.0:15432:5432` |
| `/etc/pg-whitelist.conf` | 白名单 IP：`ALLOW_IP=...` |
| `/usr/local/sbin/pg-whitelist` | 幂等应用/清除 DOCKER-USER 规则 |
| `/etc/systemd/system/pg-whitelist.service` | 开机在 docker.service 之后应用规则 |

仓库内对应记录：`postgres-compose.yml`、`pg-whitelist.sh`、`pg-whitelist.service`、`pg-whitelist.conf.example`。

### 2.1 初始安装

```bash
# 白名单配置
cat > /etc/pg-whitelist.conf <<'EOF'
ALLOW_IP=183.36.179.219
EOF
chmod 644 /etc/pg-whitelist.conf

# 规则脚本
cat > /usr/local/sbin/pg-whitelist <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
CONF=/etc/pg-whitelist.conf
PORT=15432
remove_rules() {
  /usr/sbin/iptables -S DOCKER-USER | grep -- "--ctorigdstport ${PORT}" | while read -r rule; do
    set -- $rule
    shift
    /usr/sbin/iptables -D "$@" || true
  done
}
case "${1:-apply}" in
  apply)
    . "$CONF"
    remove_rules
    /usr/sbin/iptables -I DOCKER-USER -i eth0 -p tcp \
      -m conntrack --ctorigdstport "${PORT}" ! -s "${ALLOW_IP}" -j DROP
    ;;
  clear) remove_rules ;;
  *) echo "usage: $0 [apply|clear]" >&2; exit 1 ;;
esac
EOF
chmod +x /usr/local/sbin/pg-whitelist

# systemd 单元
cat > /etc/systemd/system/pg-whitelist.service <<'EOF'
[Unit]
Description=Restrict published Postgres port to allow-listed IP
After=docker.service
Requires=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/pg-whitelist apply
ExecStop=/usr/local/sbin/pg-whitelist clear

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now pg-whitelist
```

脚本每次 `apply` 会先删除所有含 `--ctorigdstport 15432` 的 DOCKER-USER 规则再插入，**天然幂等**，重复执行不会产生重复规则。

---

## 3. 从客户端连接

### 3.1 查看本机公网 IP

```bash
curl -4 -s https://ifconfig.me
```

### 3.2 psql（macOS）

```bash
brew install libpq
brew link --force libpq

psql "postgresql://sub2api:<密码>@38.150.116.213:15432/sub2api?sslmode=disable" -c 'select version();'
```

密码见服务器 `/opt/sub2api-infra/.env` 的 `POSTGRES_PASSWORD`。

### 3.3 GUI 工具

DBeaver / TablePlus / DataGrip：主机 `38.150.116.213`，端口 `15432`，库 `sub2api`，用户 `sub2api`，SSL 关闭（当前未启用 TLS）。

> 走公网时密码和查询内容均为明文（未开 SSL），敏感操作建议用 SSH 隧道：
> `ssh -N -L 15432:127.0.0.1:15432 ops@38.150.116.213`，然后连 `127.0.0.1:15432`。

---

## 4. 常用运维操作

### 4.1 更换白名单 IP（宽带 IP 变动时）

```bash
sed -i 's/^ALLOW_IP=.*/ALLOW_IP=<新IP>/' /etc/pg-whitelist.conf
systemctl restart pg-whitelist
iptables -S DOCKER-USER
```

`restart` = ExecStop 清掉旧规则 + ExecStart 按新配置写入，不会残留旧 IP 的规则。

### 4.2 多个白名单来源（含 DTS）

`pg-whitelist` 已支持多个 IP/CIDR（2026-12-15 更新），在 `/etc/pg-whitelist.conf` 用
`ALLOW_IPS` 空格分隔即可：

```bash
ALLOW_IPS="100.64.0.0/10 183.36.179.219"
```

脚本会为每个来源插入一条 `RETURN`，最后追加一条兜底 `DROP`；仍是幂等的，重复 `apply` 不会堆积规则。
旧的 `ALLOW_IP=<单 IP>` 写法继续兼容。

完整的 DTS 放行流程见 [4.5](#45-临时放行-dts全量同步窗口)。

### 4.3 临时完全开放（应急）

> 高风险操作，仅限临时排障，结束时务必恢复。compose 已发布在 `0.0.0.0`，开放 = 撤掉 DROP 规则。

```bash
systemctl stop pg-whitelist        # ExecStop 清除 DROP 规则，任意 IP 可连 15432
iptables -S DOCKER-USER            # 确认 15432 的 DROP 规则已消失

# 排障完成后立即恢复
systemctl start pg-whitelist
iptables -S DOCKER-USER
```

服务虽被 stop 但保持 enabled，服务器重启后会自动恢复保护，不会长期裸奔。

推荐叠加一个定时自动恢复：

```bash
systemd-run --on-active=1h --unit=pg-whitelist-restore systemctl start pg-whitelist
# 取消：systemctl stop pg-whitelist-restore.timer
```

窗口期间建议：确认密码已轮换；用 `pg_stat_activity` 观察外部连接；必要时临时开启 `log_connections` 审计。

只加单个临时 IP 时不要整体开放，用 4.2 的 RETURN 规则即可。

### 4.4 完全关闭外网访问（回到仅本机）

```bash
systemctl disable --now pg-whitelist
cd /opt/sub2api-infra
sed -i 's/0.0.0.0:15432:5432/127.0.0.1:15432:5432/' docker-compose.yml
docker compose up -d
```

容器间仍可通过 `sub2api-net` 网络用 `sub2api-postgres:5432` 访问，不受影响。

### 4.4 查看当前规则与命中计数

```bash
iptables -S DOCKER-USER
iptables -L DOCKER-USER -n -v --line-numbers
```

`-v` 输出里的 `pkts` 列是命中数，可确认 DROP 是否在生效。

### 4.5 临时放行 DTS（全量同步窗口）

切流重同步时，DTS 需要从公网连到 `38.150.116.213:15432`。当前端口发布在 `127.0.0.1`（见 4.4），
需要临时改为 `0.0.0.0` 并用白名单限制来源。

**步骤 1：获取 DTS 来源 IP**

阿里云 DTS 控制台 → 配置任务（配置目标库信息）页面会列出「需要加入白名单的 IP」；或任务详情中的
「DTS 服务器 IP」。通常是一组网段，全部加入。

**步骤 2：临时改为公网发布**

```bash
cd /opt/sub2api-infra
cp docker-compose.yml docker-compose.yml.bak-$(date +%Y%m%d-%H%M)
sed -i 's|127.0.0.1:15432:5432|0.0.0.0:15432:5432|' docker-compose.yml
docker compose up -d postgres
ss -lntp | grep 15432      # 应显示 0.0.0.0:15432
```

容器重建只影响发布方式，数据卷不受影响；同步期间业务应用保持停止，不会有写入。

**步骤 3：配置白名单并应用**

```bash
# 脚本升级为多 IP 版本（仓库：deploy/new_server/pg-whitelist.sh）
install -m 755 /path/to/pg-whitelist.sh /usr/local/sbin/pg-whitelist

cat > /etc/pg-whitelist.conf <<'EOF'
# DTS 来源网段 + 管理员出口 IP
ALLOW_IPS="<DTS-IP-1> <DTS-IP-2> <管理员公网IP>"
EOF

systemctl restart pg-whitelist
iptables -S DOCKER-USER
```

期望看到：每个白名单来源一条 `-s <ip> ... -j RETURN`，最后一条无 `-s` 的 `-j DROP`。

**步骤 4：验证连通**

```bash
# 旧服务器或任意白名单客户端
nc -z -w 3 38.150.116.213 15432 && echo OK
psql "postgresql://sub2api:<密码>@38.150.116.213:15432/sub2api" -c '\dt'
```

再在 DTS 控制台点「测试连接」，通过后启动全量同步。

**步骤 5：同步完成后立即收紧**

```bash
systemctl stop pg-whitelist
/usr/local/sbin/pg-whitelist clear
iptables -S DOCKER-USER                 # 15432 相关规则应为空

cd /opt/sub2api-infra
sed -i 's|0.0.0.0:15432:5432|127.0.0.1:15432:5432|' docker-compose.yml
docker compose up -d postgres
ss -lntp | grep 15432                   # 应回到 127.0.0.1
```

**注意**

- 目标库必须是已存在的空库（DTS 只建表，不建库）；
- 同步完成后先执行 `reset-sequences.sql`，再启动应用；
- 窗口期间密码和 SQL 走公网明文，建议窗口结束后轮换 `sub2api` 密码；
- 不要长期保持 `0.0.0.0` 发布：即使有白名单，多一层暴露面。

---

## 5. 验证与排障

### 5.1 连通性

```bash
# 客户端（白名单 IP）
nc -z -w 3 38.150.116.213 15432 && echo OK

# 从非白名单网络（手机热点 / 另一台 VPS）应超时
# 不要在服务器本机测 DROP —— 本机到公网 IP 的流量走 OUTPUT 链，不经过这条 FORWARD 规则
```

### 5.2 常见问题

| 现象 | 排查 |
|---|---|
| `nc` 超时 | ① `iptables -S DOCKER-USER` 规则是否存在、IP 是否正确；② `ss -lntp \| grep 15432` 是否监听 `0.0.0.0`；③ 是否宽带 IP 变了 |
| `Connection refused` | compose 端口改动未生效：`docker compose ps`、`docker compose up -d` 重新应用 |
| `password authentication failed` | `.env` 的 `POSTGRES_PASSWORD` 与库内实际密码不一致。该变量只在首次初始化时生效，后期改密码必须 `ALTER USER` |
| 规则重复堆积 | 手动执行过 `iptables -I`。运行 `/usr/local/sbin/pg-whitelist apply` 会先清空同端口规则再重建 |
| 重启后规则丢失 | `systemctl status pg-whitelist`；确认服务 enabled 且 `After=docker.service` 正常执行 |

### 5.3 PostgreSQL 侧限制

官方镜像默认 `pg_hba.conf` 允许任意来源以密码（scram-sha-256）认证，因此**网络层白名单是唯一的外网访问控制**。如需纵深防御，可挂载自定义 `pg_hba.conf` 只允许白名单 IP，但注意容器重建后要同步维护。

---

## 6. 安全注意事项

1. **密码已在聊天记录中出现，开放外网前务必轮换**：
   ```bash
   docker exec sub2api-postgres psql -U sub2api -d sub2api \
     -c "ALTER USER sub2api WITH PASSWORD '<新密码>';"
   sed -i 's/^POSTGRES_PASSWORD=.*/POSTGRES_PASSWORD=<新密码>/' /opt/sub2api-infra/.env
   chmod 600 /opt/sub2api-infra/.env
   ```
2. **公网无 TLS**：PostgreSQL 连接默认是明文传输，弱网/公共 WiFi 下不建议使用；长期方案优先 WireGuard / Tailscale 组网，或坚持 SSH 隧道。
3. **动态 IP**：家用宽带 IP 变化后必须更新 `/etc/pg-whitelist.conf` 并 `systemctl restart pg-whitelist`。
4. **最小权限**：不要给外部工具分配超级用户。可选：
   ```sql
   CREATE ROLE readonly LOGIN PASSWORD '<pw>';
   GRANT CONNECT ON DATABASE sub2api TO readonly;
   GRANT USAGE ON SCHEMA public TO readonly;
   GRANT SELECT ON ALL TABLES IN SCHEMA public TO readonly;
   ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO readonly;
   ```
5. **IPv6**：服务器 eth0 无全局 IPv6，`0.0.0.0` 发布仅覆盖 IPv4，与预期一致。
6. **UFW 保持现状**：默认 deny incoming、仅放行 22 是有效的；Docker 端口不经过它，白名单由 `DOCKER-USER` 负责。
