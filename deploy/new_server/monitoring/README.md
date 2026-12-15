# 服务器监控（Prometheus + Grafana）

> 服务器：`sm99x13-02`（38.150.116.213）
> 部署日期：2026-12-11
> 目录：`/opt/sub2api-infra/monitoring`

## 1. 架构

```
node-exporter  :9100  宿主网卡带宽/丢包、TCP、CPU/内存/磁盘 ─┐
nginx-exporter :9113  Nginx stub_status（:8090）                ├─► Prometheus :9090 ─► Grafana :3000 ─► Nginx :80 ─► monitor.openllm.shop
cadvisor       :8081  每个容器的网络/CPU/内存                 ─┘
```

所有组件使用 host 网络，但只监听 `127.0.0.1`；公网入口只有 Nginx 的
`monitor.openllm.shop`（basic auth，可再叠加 Cloudflare Access）。

| 组件 | 端口 | 数据/配置 |
|---|---|---|
| node-exporter | 127.0.0.1:9100 | 读宿主 `/proc`、`/sys` |
| nginx-exporter | 127.0.0.1:9113 | 抓 `127.0.0.1:8090/nginx_status` |
| cadvisor | 127.0.0.1:8081 | Docker socket |
| Prometheus | 127.0.0.1:9090 | `/opt/sub2api-infra/data/monitoring/prometheus`（保留 30 天） |
| Grafana | 127.0.0.1:3000 | `/opt/sub2api-infra/data/monitoring/grafana` |

## 2. 部署

### 2.1 拷贝文件

在本机仓库根目录执行：

```bash
scp -r deploy/new_server/monitoring ops@38.150.116.213:/tmp/monitoring

ssh ops@38.150.116.213 '
  sudo mkdir -p /opt/sub2api-infra/monitoring /opt/sub2api-infra/data/monitoring/prometheus /opt/sub2api-infra/data/monitoring/grafana
  sudo cp -r /tmp/monitoring/* /opt/sub2api-infra/monitoring/
  sudo cp -r /tmp/monitoring/.env.example /opt/sub2api-infra/monitoring/.env.example
'
```

### 2.2 设置 Grafana 密码并修正数据目录权限

```bash
cd /opt/sub2api-infra/monitoring
cp .env.example .env
# 编辑 .env，把 GRAFANA_ADMIN_PASSWORD 换成强密码
sudo chown -R 65534:65534 /opt/sub2api-infra/data/monitoring/prometheus
sudo chown -R 472:472     /opt/sub2api-infra/data/monitoring/grafana
```

（官方镜像：Prometheus 以 `nobody`(65534) 运行，Grafana 以 `grafana`(472) 运行，目录必须可写。）

### 2.3 启用 Nginx stub_status

把 `nginx-monitor.conf` 第 1 段（`listen 127.0.0.1:8090` 的 server 块）加到
`/etc/nginx/nginx-active.conf` 对应的源文件（测试阶段是
`nginx-test-domain.config`，切流时同步到生产配置），然后：

```bash
sudo nginx -t -c /etc/nginx/nginx-active.conf
sudo systemctl reload nginx-openllm
curl -s http://127.0.0.1:8090/nginx_status   # 应返回 Active connections/accepts/requests
```

### 2.4 启动

```bash
cd /opt/sub2api-infra/monitoring
docker compose up -d
docker compose ps
```

### 2.5 验证

```bash
curl -s http://127.0.0.1:9100/metrics | head -3
curl -s http://127.0.0.1:9113/metrics | grep -E '^nginx_connections_active'
curl -s http://127.0.0.1:9090/-/ready            # Ready
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:3000/login
```

Prometheus 里确认 target 全部 UP：打开 `http://127.0.0.1:9090/targets`
（或 `curl -s http://127.0.0.1:9090/api/v1/targets | grep -o '"health":"[a-z]*"'`）。

## 3. 公网访问（Grafana）

三种访问方式的完整说明（SSH 隧道 / IP 白名单 / Cloudflare Access）见
[访问Grafana介绍.md](访问Grafana介绍.md)。当前采用 SSH 隧道。

### 3.1 方式一：SSH 隧道（临时，推荐先这样看）

```bash
ssh -L 3000:127.0.0.1:3000 ops@38.150.116.213
# 本地浏览器打开 http://localhost:3000
```

### 3.2 方式二：固定子域 + basic auth

1. Cloudflare 添加 `monitor` A 记录 → `38.150.116.213`，**橙云**（与 openllm 一致，源站走 80）；
2. 生成密码文件：

```bash
sudo apt-get install -y apache2-utils
sudo htpasswd -c /etc/nginx/.htpasswd-monitor admin
```

3. 把 `nginx-monitor.conf` 第 2 段（`monitor.openllm.shop` server 块）加入配置，`nginx -t` 后 reload；
4. 打开 `https://monitor.openllm.shop/`，用 `admin` + 上一步密码登录；
5. 可选加固：Cloudflare Access 只允许指定邮箱，或在 Nginx 里再加 IP allowlist。

Grafana 的 `root_url` 已在 compose 中固定为 `https://monitor.openllm.shop/`，经 Cloudflare Flexible 回源 http 也不会生成错误链接。

## 4. 首次登录与面板

1. 账号 `admin` / `.env` 中的密码（首次登录建议在 UI 改密码）；
2. 数据源已自动配置（`Prometheus`，默认）；
3. 导入面板（Dashboards → Import，输入 ID）：
   - `1860`：Node Exporter Full（带宽、丢包、CPU、内存、磁盘、TCP）；
   - `12708`：Nginx exporter（连接数、requests）；
   - `14282`：cAdvisor（容器级资源）。
   导入时数据源选 `Prometheus`。

## 5. 常用查询（Explore / 面板里直接用）

```promql
# 网卡出/入带宽（bit/s，把 eth0 换成实际网卡）
rate(node_network_receive_bytes_total{device="eth0"}[1m]) * 8
rate(node_network_transmit_bytes_total{device="eth0"}[1m]) * 8

# 丢包速率（个/秒）
rate(node_network_receive_drop_total{device="eth0"}[5m])
rate(node_network_transmit_drop_total{device="eth0"}[5m])

# Nginx 当前连接与读写等待
nginx_connections_active
nginx_connections_reading
nginx_connections_writing
nginx_connections_waiting

# 每秒请求数
rate(nginx_http_requests_total[1m])

# 每个容器的带宽（按容器名）
sum by (name) (rate(container_network_receive_bytes_total{name=~".+"}[1m])) * 8
sum by (name) (rate(container_network_transmit_bytes_total{name=~".+"}[1m])) * 8
```

网卡名确认：`ip -br link | awk '{print $1}'`（通常 `eth0` 或 `ens3`）。

## 6. 安全

- 9100 / 9113 / 8081 / 9090 / 3000 全部只绑 `127.0.0.1`，ufw 无需新增规则；
- Prometheus 无鉴权，不要把 9090 反代到公网；
- Grafana 通过 basic auth 暴露，密码与 `.env` 保管好；`GF_USERS_ALLOW_SIGN_UP=false` 已关闭注册；
- 监控数据目录不在 git 内，不需要提交。

## 7. 运维

```bash
cd /opt/sub2api-infra/monitoring
docker compose ps
docker compose logs -f --tail=50 prometheus grafana
docker compose pull && docker compose up -d     # 升级镜像
docker compose restart grafana
```

数据保留：Prometheus 30 天（`--storage.tsdb.retention.time=30d`），可改 compose 参数。
磁盘占用估算：当前指标量下 30 天约 1-3 GB。

## 8. 可选：旧服务器对比

切流期间在旧阿里云 ECS 上也运行一个 node-exporter（或临时 `docker run -d --net host
-p 127.0.0.1:9100:9100 prom/node-exporter`），通过 SSH 隧道/内网打通后，在
`prometheus.yml` 增加一个 target 即可并排查看新旧带宽。注意不要把它直接暴露公网。

## 9. 故障排查

| 现象 | 排查 |
|---|---|
| `nginx` target DOWN | stub_status 未加或端口不符：`curl 127.0.0.1:8090/nginx_status`；exporter 日志 `docker logs nginx-exporter` |
| `node` target DOWN | `docker logs node-exporter`；确认 `--path.procfs` 挂载正确 |
| `cadvisor` target DOWN | 确认以 `privileged` 运行、`/var/lib/docker` 挂载；`docker logs cadvisor` |
| Prometheus 无数据 | `docker logs prometheus`，检查 `prometheus.yml` 挂载与 `/targets` 页 |
| Grafana 无法启动 | 数据目录权限：`chown -R 472:472 .../grafana` |
| 面板 502 | 确认 Nginx 指向 `127.0.0.1:3000`，且 Grafana 监听 `127.0.0.1` |

## 10. 告警（Prometheus → Alertmanager → Lark）

### 10.1 链路

```
Prometheus 规则(/etc/prometheus/rules/*.yml) ─► Alertmanager(127.0.0.1:9093)
                                                   │ webhook
                                                   ▼
                                       lark-relay(127.0.0.1:8095)
                                                   │ 转成 Lark 文本
                                                   ▼
                                     Lark 自定义机器人 webhook
```

告警不依赖 Grafana：即使 Grafana 挂掉，Prometheus 仍会评估规则并推送。

### 10.2 规则清单（`prometheus/rules/infra-alerts.yml`）

| 告警 | 条件 | 持续 | 级别 |
|---|---|---|---|
| HostDown | node_exporter 抓取失败 | 1m | critical |
| HostCpuHigh | CPU >85% | 10m | warning |
| HostMemoryHigh | 可用内存 <10% | 10m | warning |
| HostDiskLow | 磁盘可用 <15% | 10m | warning |
| HostInodeLow | inode 可用 <10% | 10m | warning |
| HostDiskIOSaturated | 磁盘利用率 >90% | 10m | warning |
| HostLoadHigh | load1 >1.5×核数 | 10m | warning |
| HostFileDescriptorsHigh | 句柄使用 >85% | 10m | warning |
| NetReceiveDrops | 接收丢包 >1 个/秒 | 5m | warning |
| NetErrors | 收发错误 >0.1 个/秒 | 5m | warning |
| NetBandwidthHigh | 出带宽 >80% 网卡速率 | 5m | warning |
| NginxDown | `nginx_up == 0` | 1m | critical |
| NginxConnectionsHigh | 活跃连接 >1000 | 5m | warning |
| ContainerRecentlyStarted | 关键容器 10 分钟内启动过 | 1m | warning |
| ContainerMissing | 容器 2 分钟未见 | 2m | critical |
| ContainerMemoryHigh | 工作集 >90% 限额 | 10m | warning |
| ContainerCpuHigh | 单容器 CPU >80% | 10m | warning |

阈值直接改 `infra-alerts.yml`，reload 方式见 10.5。

### 10.3 配置 Lark webhook

webhook 是凭证，只放服务器 `.env`（`600`），不要提交仓库：

```bash
cd /opt/sub2api-infra/monitoring
grep -q '^LARK_WEBHOOK_URL=' .env \
  || echo 'LARK_WEBHOOK_URL=https://open.larksuite.com/open-apis/bot/v2/hook/<token>' >> .env
chmod 600 .env
```

### 10.4 首次部署

```bash
# 1) 同步文件（monitoring 目录含新增的 alertmanager/、lark-relay/、prometheus/rules/）
scp -r deploy/new_server/monitoring ops@38.150.116.213:/tmp/monitoring

ssh ops@38.150.116.213 '
  sudo cp -r /tmp/monitoring/. /opt/sub2api-infra/monitoring/
  sudo mkdir -p /opt/sub2api-infra/data/monitoring/alertmanager
  sudo chown -R 65534:65534 /opt/sub2api-infra/data/monitoring/alertmanager
  cd /opt/sub2api-infra/monitoring
  sudo docker compose up -d
'
```

### 10.5 验证

```bash
# 规则语法
sudo docker exec prometheus promtool check rules /etc/prometheus/rules/infra-alerts.yml

# 规则已加载（health=ok 的组）
curl -s http://127.0.0.1:9090/api/v1/rules | python3 -c \
 'import sys,json; d=json.load(sys.stdin)["data"]; [print(g["name"], r["name"], r["health"]) for g in d["groups"] for r in g["rules"]]'

# Alertmanager 就绪
curl -s http://127.0.0.1:9093/-/ready; echo

# 转发器就绪
curl -s http://127.0.0.1:8095/healthz; echo
```

模拟一条告警验证 Lark 通路：

```bash
curl -s -X POST http://127.0.0.1:8095/alertmanager \
  -H 'Content-Type: application/json' \
  -d '{"status":"firing","alerts":[{"status":"firing","labels":{"alertname":"LarkRelayTest","severity":"warning","instance":"manual"},"annotations":{"summary":"Lark 告警链路测试","description":"看到这条消息说明 relay 工作正常"},"startsAt":"2026-12-11T09:00:00Z"}]}'
```

群里收到消息即链路完整。

修改规则后重载：

```bash
curl -s -X POST http://127.0.0.1:9090/-/reload   # 需 --web.enable-lifecycle；未开启则 docker compose restart prometheus
```

### 10.6 噪音控制

- `group_wait 30s`、`group_interval 5m`、`repeat_interval 4h`：同一告警 4 小时内只重复一次；
- 磁盘/CPU 类阈值先观察一周再收紧；
- 容器重启告警在发布/升级时会触发，属预期，可接受后再调 `for` 或排除窗口。

### 10.7 后续维护要点

**修改阈值 / 新增规则**

1. 改 `prometheus/rules/infra-alerts.yml`（服务器上为
   `/opt/sub2api-infra/monitoring/prometheus/rules/infra-alerts.yml`）；
2. 先校验再做热加载，不要直接 reload：

```bash
sudo docker exec prometheus promtool check rules /etc/prometheus/rules/infra-alerts.yml
curl -s -X POST http://127.0.0.1:9090/-/reload
```

3. 确认加载结果（`health` 应为 `ok`）：

```bash
curl -s http://127.0.0.1:9090/api/v1/rules | python3 -c \
 'import sys,json; d=json.load(sys.stdin)["data"]; [print(g["name"], r["name"], r["health"]) for g in d["groups"] for r in g["rules"]]'
```

**查看当前告警与历史**

```bash
# 未恢复的告警（JSON）
curl -s http://127.0.0.1:9093/api/v2/alerts | python3 -m json.tool | head -40

# Alertmanager Web UI（本机隧道）
ssh -L 9093:127.0.0.1:9093 ops@38.150.116.213
# 浏览器打开 http://localhost:9093
```

**修改通知节奏**

在 `alertmanager/alertmanager.yml` 中调整，然后校验并重载：

```bash
sudo docker exec alertmanager amtool check-config /etc/alertmanager/alertmanager.yml
sudo docker compose restart alertmanager
```

- `group_wait`：同一组告警等待多久合并发送（默认 30s）；
- `group_interval`：同一组新增告警的最短发车间隔（5m）；
- `repeat_interval`：未恢复告警的重复提醒间隔（4h）。

**轮换 Lark webhook（建议尽快做一次）**

webhook 等同于群机器人发送凭证，曾出现在聊天/日志中的应视为已泄露：

1. Lark 群 → 机器人设置 → 重置 webhook；
2. 更新服务器 `.env` 的 `LARK_WEBHOOK_URL`；
3. `sudo docker compose up -d lark-relay`；
4. 重发 10.5 的模拟告警确认。

**规则与仓库同步**

服务器上的配置是运行副本，仓库 `deploy/new_server/monitoring/` 是唯一事实来源。修改后先改仓库，
再 `scp` 到 `/opt/sub2api-infra/monitoring/`；不要只在服务器上 `vi`，否则下次同步会被覆盖。

**镜像升级**

```bash
cd /opt/sub2api-infra/monitoring
sudo docker compose pull
sudo docker compose up -d
sudo docker compose ps
```

升级后检查 Prometheus 规则是否仍为 `health=ok`，并发送一条模拟告警确认 Lark 通路。

**全链路验证（可选）**

```bash
sudo docker stop node-exporter
sleep 130   # HostDown 需要持续 1 分钟才会触发
sudo docker start node-exporter
```

Lark 应收到 `HostDown`（critical）与随后的「已恢复」两条消息。

**常见排障**

| 现象 | 排查 |
|---|---|
| `prometheus` 反复重启 | `sudo docker logs prometheus --tail 30`；多为规则 YAML/PromQL/模板函数错误 |
| relay 返回 400 | 手工测试 JSON 非法（常见是折行）；改用 Python 构造请求 |
| relay 返回 502 | Lark 拒绝：`sudo docker logs lark-relay --tail 20` 查看 `Lark 返回错误` |
| Lark 没收到但 relay 200 | 确认群机器人仍在目标群、未被移除；检查 webhook 是否已重置 |
| 告警一直不触发 | 确认规则 `health=ok`、`for` 时长已满足；在 Prometheus UI 的 Alerts 页看状态 |
