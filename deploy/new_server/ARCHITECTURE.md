# 已部署组件与关系（简要）

> 服务器：`sm99x13-02` / `38.150.116.213`
> 状态：测试域验证中，待生产切流。详细操作见 [CUTOVER.md](CUTOVER.md)、[nginx/nginx-ops.md](nginx/nginx-ops.md)。

---

## 1. 组件清单

所有容器在 `sub2api-net` 网络，互相用容器名访问。

| 组件 | 容器名 | 镜像/类型 | 宿主监听 | 作用 |
|---|---|---|---|---|
| PostgreSQL | `sub2api-postgres` | `postgres:18-alpine` | `127.0.0.1:15432` | 三个库：`sub2api`、`sub2api_latest`、`sub2apipay` |
| Redis | `sub2api-redis` | `redis:8-alpine` | `127.0.0.1:6380` | 共享会话/缓存/限流 |
| 主应用 | `sub2api` | `sub2api:0.2.28` | `127.0.0.1:18090` | 0.2.28 主实例（monitor 目标 API） |
| API 副本 | `sub2api-18081/82/83` | `sub2api:0.2.28` | `127.0.0.1:1808x` | `openllm_api` upstream 三副本 |
| legacy | `sub2api-8080` | `sub2api-8080:0.1.104` | `127.0.0.1:8080` | 旧版站点、legacy 注册/渠道代理页面 |
| 支付 | `sub2apipay-app-1` | `sub2apipay-app` | `127.0.0.1:3001` | 充值/订单服务 |
| 前端 | `openllm-shop-c` | `openllm-shop-c:latest` | `127.0.0.1:5173` | 营销站（**当前为 test 构建**） |
| 入口 | `nginx-openllm.service` | 宿主 Nginx | 80 / 443 | 域名路由、TLS、Cloudflare real_ip |
| 证书 | certbot | Let's Encrypt | — | `test-api`（至 2027-03-11） |
| 监控采集 | `node-exporter` / `nginx-exporter` / `cadvisor` | Docker | `127.0.0.1:9100/9113/8081` | 宿主带宽/丢包、Nginx 连接、容器级资源 |
| 指标存储 | `prometheus` | `prom/prometheus` | `127.0.0.1:9090` | 抓取 + 30 天存储 |
| 监控面板 | `grafana` | `grafana/grafana` | `127.0.0.1:3000` | Web 查看，SSH 隧道访问 |
| 告警评估 | `alertmanager` | `prom/alertmanager` | `127.0.0.1:9093` | 告警分组、去重、恢复通知 |
| 告警转发 | `lark-relay` | `python:3.12-alpine` | `127.0.0.1:8095` | Alertmanager webhook → Lark 文本 |

---

## 2. 关系图

```
                      Cloudflare
                          │
                    ┌─────┴─────┐
                    │   Nginx   │  (宿主, nginx-openllm.service)
                    └─────┬─────┘
        ┌─────────────┬───┴────┬──────────────┬─────────────┐
        │             │        │              │             │
   test.openllm   test-app   test-pay     test-api      (未知 Host)
        │             │        │              │              │
   页面→5173        8080      3001     18081/82/83        444
   legacy→8080
   auth/v1→18090
        │
        ▼
   ┌─────────┐     ┌──────────────┐
   │  18090  │     │  18081-83    │
   └────┬────┘     └──────┬───────┘
        │  sub2api_latest │
        └────────┬────────┘
                 ▼
        ┌─────────────────┐
        │ PostgreSQL 18   │◄──── DTS（阿里云 RDS → 本地，临时/切流用）
        └─────────────────┘
                 ▲
        ┌────────┴────────┐
        │       Redis     │
        └────────┬────────┘
                 ▲
        ┌────────┴────────┐
        │   8080 legacy   │──► 18090（monitor/target API）
        └────────┬────────┘
                 │ sub2api 库
                 └──────────────► PostgreSQL

        pay ──► 18090（default target）
            └─► 8080（app.openllm.shop target）
        5173 ──► 同源请求经 Nginx ──► 18090

  监控与告警（独立于业务链路）:
    node-exporter(9100) ┐
    nginx-exporter(9113)├─► Prometheus(9090) ─► Grafana(3000) ─► SSH 隧道
    cadvisor(8081)      ┘        │
                                └─ 规则 ─► Alertmanager(9093) ─► lark-relay(8095) ─► Lark 群
                                ▲
                                └── nginx-exporter ◄── Nginx stub_status(127.0.0.1:8090)
```

---

## 3. 关键调用关系

| 调用方 | 被调用方 | 说明 |
|---|---|---|
| 浏览器 | Cloudflare → Nginx | 橙云域走 HTTP 80（Flexible）；`test-api` 灰云直连 443 |
| Nginx | 5173 / 8080 / 18090 / 3001 / 18081-83 | 按域名和路径分流 |
| 5173 | Nginx → 18090 | 登录、注册等同源 API |
| pay | `sub2api:18090`、`sub2api-8080:8080` | 订单与 legacy 管理 API，`x-api-key` 认证 |
| 8080 | `sub2api-postgres:5432`（`sub2api` 库）、`sub2api-redis:6379`、`sub2api:18090` | 主库、缓存、monitor 目标 |
| 18090 / 18081-83 | `sub2api-postgres:5432`（`sub2api_latest` 库）、`sub2api-redis:6379` | 主应用数据 |
| pay | `sub2api-postgres:5432`（`sub2apipay` 库） | 自身订单库 |
| DTS | RDS → `sub2api-postgres` | 全量+增量同步，切流前重做 |
| Prometheus | `127.0.0.1:9100/9113/8081/9090` | 抓取 node/nginx/cadvisor 自身指标 |
| nginx-exporter | `127.0.0.1:8090/nginx_status` | Nginx stub_status |
| 浏览器 | SSH 隧道 → Grafana `127.0.0.1:3000` | 当前不开放公网入口 |
| Prometheus | Alertmanager `127.0.0.1:9093` | 规则触发后推送告警 |
| Alertmanager | lark-relay `127.0.0.1:8095` | webhook 转发 |
| lark-relay | Lark 自定义机器人 webhook | 格式化为 Lark 文本并推送 |

---

## 4. 端口

| 端口 | 绑定 | 组件 |
|---|---|---|
| 80 / 443 | 公网 | Nginx |
| 8080 | `127.0.0.1` | `sub2api-8080` |
| 3001 | `127.0.0.1` | `sub2apipay-app-1` |
| 5173 | `127.0.0.1` | `openllm-shop-c` |
| 18090 | `127.0.0.1` | `sub2api` |
| 18081-18083 | `127.0.0.1` | `sub2api-18081/82/83` |
| 15432 | `127.0.0.1` | PostgreSQL |
| 6380 | `127.0.0.1` | Redis |
| 9100 | `127.0.0.1` | node-exporter |
| 9113 | `127.0.0.1` | nginx-exporter |
| 8081 | `127.0.0.1` | cadvisor |
| 9090 | `127.0.0.1` | Prometheus |
| 3000 | `127.0.0.1` | Grafana |
| 8090 | `127.0.0.1` | Nginx stub_status |
| 9093 | `127.0.0.1` | Alertmanager |
| 8095 | `127.0.0.1` | lark-relay |

---

## 5. 当前阶段与风险

- **测试域可用**：`test.openllm.shop`、`test-app`、`test-pay`、`test-api`；
- **数据一致性待核对**：`sub2api`（8080）与 `sub2api_latest`（18090）的同一 user id 可能对应不同用户；切流前必须对照 RDS 确认，并确保 DTS 覆盖三个库；
- **5173 是 test 构建**：`latest` 指向 `BUILD_ENV=test`，切流前必须按 `BUILD_ENV=prod` 重建；
- **`api.openllm.shop` 证书**：现用 Sectigo 至 2026-12-18，切流前更换；
- **监控告警已上线**：Prometheus 17 条规则（主机/网络/Nginx/容器）→ Alertmanager → lark-relay → Lark，链路已验证；
- **未做重启演练**：见 [CUTOVER.md](CUTOVER.md) 0.5。
