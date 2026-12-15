# Nginx 运维手册（新服务器 / 测试域 → 生产切换）

> 服务器：`sm99x13-02`（`38.150.116.213`）
> 当前生效配置：测试域配置（切流时切换为生产配置，见第 8 节）
> 记录日期：2026-12-11

---

## 1. 文件布局

### 服务器

| 路径 | 用途 |
|---|---|
| `/etc/nginx/nginx-test-domain.config` | 测试域主配置（完整 `nginx.conf`，手工维护） |
| `/etc/nginx/nginx-active.conf` | 软链，指向当前生效配置；systemd 单元和 reload 都以它为准 |
| `/etc/nginx/test-proxy-common.conf` | 通用代理头，被各 `location` include |
| `/etc/nginx/mime.types` | 主配置第 37 行 include |
| `/var/www/certbot` | Let's Encrypt HTTP-01 验证目录 |
| `/etc/letsencrypt/live/test-api.openllm.shop/` | `test-api` 的 LE 证书 |
| `/etc/systemd/system/nginx-openllm.service` | systemd 单元（`forking` + `Restart=on-failure`） |
| `/run/nginx.pid` | 主进程 PID（单元 `PIDFile`） |

日志：

| 文件 | 内容 |
|---|---|
| `/var/log/nginx/test-access.log` | 测试域常规访问日志（`main` 格式） |
| `/var/log/nginx/test-error.log` | 主错误日志（`warn` 级别） |
| `/var/log/nginx/test-api-access.log` | API 访问日志（`api_timing` JSON，含 upstream 耗时） |
| `/var/log/nginx/test-api-error.log` | API 错误日志 |

### 仓库（配置源文件）

```text
deploy/new_server/nginx/
├── nginx-test-domain.config   # 与服务器 /etc/nginx/nginx-test-domain.config 对应
├── test-proxy-common.conf     # 与服务器 /etc/nginx/test-proxy-common.conf 对应
└── nginx-ops.md               # 本文档
```

> 改配置时建议先改仓库副本，再同步到服务器；服务器上的手工改动也要回写到仓库，避免两处漂移。

---

## 2. 域名与上游

| 域名 | 监听 | 上游 | Cloudflare |
|---|---|---|---|
| `test.openllm.shop` | 80 | 页面 → `127.0.0.1:5173`（openllm-shop-c）；legacy 路径 → `127.0.0.1:8080`；auth/assets/v1 等 → `127.0.0.1:18090` | 橙云，Flexible（源站 HTTP 80） |
| `test-app.openllm.shop` | 80 | `127.0.0.1:8080`（legacy 整站） | 橙云，Flexible |
| `test-pay.openllm.shop` | 80 | `127.0.0.1:3001`（sub2apipay） | 橙云，Flexible |
| `test-api.openllm.shop` | 80 / 443 | `openllm_api` upstream：`127.0.0.1:18081-18083` | 灰云，直连 443 |
| `monitor.openllm.shop` | 80（ACME + 301）/ 443 | `127.0.0.1:3000`（Grafana），仅放行 `183.36.179.219` | 灰云，直连 443 |
| 其他 Host | 80 | `return 444`（直接断开） | — |

关键 upstream：

```nginx
upstream openllm_api {
    zone openllm_api 64k;
    least_conn;
    server 127.0.0.1:18081 weight=1 max_fails=3 fail_timeout=10s;
    server 127.0.0.1:18082 weight=1 max_fails=3 fail_timeout=10s;
    server 127.0.0.1:18083 weight=1 max_fails=3 fail_timeout=10s;
    keepalive 64;
}
```

### legacy 路径分流（test.openllm.shop）

`map $http_referer $legacy_api_port` 决定部分 API 走 8080 还是 18090：

| Referer 包含 | 面板端口 |
|---|---|
| `*/register`、`*/email-verify`、`*/legacy/` | 8080 |
| 其他 / 空 | 18090 |

固定走 8080 的路径：`/legacy/`、`/register`、`/email-verify`、`/channel-agent`、`/api/v1/channel-agent/`、`/api/v1/models` 等；营销页面走 5173；其余 `/auth/`、`/assets/`、`/v1/` 走 18090。

---

## 3. 关键配置说明

### 3.1 真实 IP

仅信任 Cloudflare 网段（IPv4/IPv6 全量列表），并从 `CF-Connecting-IP` 取真实 IP：

```nginx
real_ip_header CF-Connecting-IP;
```

- 橙云域名：`$remote_addr` 为客户端真实 IP；
- 灰云（`test-api`）：请求直连源站，`$remote_addr` 本来就是客户端 IP；
- **新增非 Cloudflare 代理时不要随意加 `set_real_ip_from`**，否则可被伪造。

### 3.2 API 超时与缓冲

`test-api` 的 443 配置：

| 位置 | 缓冲 | 超时 |
|---|---|---|
| `= /v1/chat/completions`（非流式） | `proxy_buffering on`，64k×16，临时文件上限 64m | connect 5s / send、read 3600s |
| `/`（流式、SSE、WebSocket） | `proxy_buffering off`、`proxy_request_buffering off` | connect 5s / send、read 3600s |

其他注意：

- `proxy_next_upstream off`：不自动重试到其他副本，避免重复计费/重复生成；
- `gzip off`、`Accept-Encoding ""`：避免上游压缩影响流式；
- `X-Accel-Buffering no`：页面/接口 location 中用于关闭后端缓冲。

### 3.3 其他

- `client_max_body_size`：API 200M、app 100M、pay 20M、默认 20M；
- 全局 `proxy_connect_timeout/send/read` 120s，API location 单独放宽到 3600s；
- `user root;`、`worker_processes auto`、`worker_rlimit_nofile 65535`；
- `default_server` 对未知 Host 返回 444，扫描请求不会进业务日志。

---

## 4. systemd 管理

Nginx 由 `nginx-openllm.service` 托管（不再用 `nginx -c` 手工启动）：

```bash
systemctl status nginx-openllm
systemctl start nginx-openllm
systemctl stop nginx-openllm
systemctl restart nginx-openllm
systemctl reload nginx-openllm     # 等价 nginx -s reload -c active
```

单元要点：

```ini
Type=forking
PIDFile=/run/nginx.pid
ExecStartPre=/usr/sbin/nginx -t -c /etc/nginx/nginx-active.conf
ExecStart=/usr/sbin/nginx -c /etc/nginx/nginx-active.conf
ExecReload=/usr/sbin/nginx -s reload -c /etc/nginx/nginx-active.conf
ExecStop=/usr/sbin/nginx -s quit -c /etc/nginx/nginx-active.conf
Restart=on-failure
RestartSec=2
```

- 发行版自带的 `nginx.service` 已 `disable`，避免争抢 80/443；
- 手工执行 `nginx -c ...` 会与 systemd 管理冲突，除排障外不要用；
- `reload` 前 `ExecReload` 会先 `-t` 校验；`restart` 会先停后起（有瞬时中断）。

---

## 5. 证书管理

### 当前状态

| 域名 | 证书 | 到期 | 说明 |
|---|---|---|---|
| `test-api.openllm.shop` | Let's Encrypt | 2027-03-11 | HTTP-01，webroot `/var/www/certbot` |
| `monitor.openllm.shop` | Let's Encrypt | 2027-03-11 | 灰云源站证书，HTTP-01；renewal hook 已配置 |
| `test.openllm.shop` 等橙云域 | Cloudflare 边缘证书 | — | 源站只走 80，无源站证书 |
| `api.openllm.shop`（生产） | Sectigo | **2026-12-18** | 切流前更换（计划商业证书） |
| `api-check.openllm.shop` | Let's Encrypt | 2027-03-03 | — |

### 续期

certbot 已配置自动续期。**续期后必须 reload Nginx** 才会加载新证书：

```bash
certbot renew --dry-run
systemctl reload nginx-openllm
```

自动 reload hook 已配置（2026-12-11，`certbot renew --dry-run` 验证通过）：

```bash
cat /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh
#!/bin/sh
systemctl reload nginx-openllm
```

### 更换证书

1. 把新证书放到固定路径；
2. 修改生效配置的 `ssl_certificate` / `ssl_certificate_key`；
3. `nginx -t -c /etc/nginx/nginx-active.conf && systemctl reload nginx-openllm`；
4. 验证：

```bash
echo | openssl s_client -connect <域名>:443 -servername <域名> 2>/dev/null \
  | openssl x509 -noout -issuer -subject -dates
```

---

## 6. 日常操作

### 6.1 修改配置（标准流程）

```bash
# 1) 找到当前生效文件
readlink -f /etc/nginx/nginx-active.conf

# 2) 备份
cp "$(readlink -f /etc/nginx/nginx-active.conf)" \
   "$(readlink -f /etc/nginx/nginx-active.conf).bak-$(date +%F)"

# 3) 编辑（vim /etc/nginx/nginx-test-domain.config）

# 4) 校验并热加载（不断连接）
nginx -t -c /etc/nginx/nginx-active.conf
systemctl reload nginx-openllm

# 5) 验证
curl -s -o /dev/null -w '%{http_code}\n' https://test-app.openllm.shop/
curl -s -o /dev/null -w '%{http_code}\n' https://test-api.openllm.shop/v1/models
```

### 6.2 回滚

```bash
cp /etc/nginx/nginx-test-domain.config.bak-YYYY-MM-DD /etc/nginx/nginx-test-domain.config
nginx -t -c /etc/nginx/nginx-active.conf
systemctl reload nginx-openllm
```

### 6.3 日志查看

```bash
# 实时错误
tail -f /var/log/nginx/test-error.log

# API 5xx / 慢请求（api_timing 为 JSON）
tail -1000 /var/log/nginx/test-api-access.log \
  | grep -E '"status":5|"request_time":[1-9][0-9]'

# 按 upstream 统计
grep -o '"upstream_addr":"[^"]*"' /var/log/nginx/test-api-access.log | sort | uniq -c | sort -rn | head
```

日志轮转由系统 logrotate（`/etc/logrotate.d/nginx`）负责。

### 6.4 上游健康检查（无 stub_status，手工探测）

```bash
for p in 18081 18082 18083; do
  printf '%s ' "$p"; curl -s -o /dev/null -w '%{http_code}\n' "http://127.0.0.1:$p/health"
done
printf '8080 ';  curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8080/health
printf '18090 '; curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:18090/health
printf '5173 ';  curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:5173/api/health
printf '3001 ';  curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:3001/health
```

---

## 7. 故障排查

| 现象 | 排查方向 | 处理 |
|---|---|---|
| 502 Bad Gateway | 上游进程未监听 / 刚重启 | 按 6.4 探测端口；查 `docker ps` / `systemctl status sub2api-8080`；看 `test-error.log` |
| 504 Gateway Timeout | 请求超过 120s（非 API location）或 3600s 仍超时 | 确认是否走到预期 location；模型请求应在 `test-api` 的 443，且超时为 3600s |
| 413 Request Entity Too Large | `client_max_body_size` 太小 | 按域名调整（API 200M / app 100M / pay 20M） |
| 证书错误 / `Self-signed certificate` | 访问了未换证书的域名或旧进程未 reload | `openssl s_client` 检查 issuer；`systemctl reload nginx-openllm` |
| 配置改了不生效 | 改的不是 active 文件 / 未 reload / 有第二个 Nginx | `readlink -f /etc/nginx/nginx-active.conf`；`ps -ef \| grep nginx`；确认发行版 `nginx.service` 已停用 |
| 80/443 被占用 | 手工 Nginx 与 systemd 同时运行 | `ss -lntp \| grep -E ':(80\|443)'`，停掉多余进程后 `systemctl restart nginx-openllm` |
| Cloudflare 521/522 | 源站未监听 80/443 或安全组拦截 | 本机 `curl http://127.0.0.1/...`；检查 UFW |
| 525/526（SSL handshake） | 灰云域名源站证书无效/不被 CF 信任 | 灰云走 443 直连，必须公共 CA 证书；橙云不要开 Full 模式 |
| 未知域名返回 444 | 命中 `default_server` | 检查 Host/DNS；确属扫描可忽略 |
| WebSocket 连接失败 | Upgrade/Connection 头未透传 | 确认 location include 了 `test-proxy-common.conf`；API 443 使用 `$api_connection` |
| 登录页/注册页 API 走错端口 | Referer 不匹配 `legacy_api_port` map | 检查浏览器 Referer；必要时显式添加 location |
| 页面/iframe 报 CSP/CORS | 属应用层响应头，不是 Nginx | 去 8080/18090/pay 的 CSP/CORS 配置排查 |
| 流式响应被缓冲 | 走了非流式 location 或开了 `proxy_buffering on` | 确认路径匹配 `/` 分支，`Proxy-Buffering off`、`X-Accel-Buffering no` |

---

## 8. 切流切换（测试配置 → 生产配置）

1. 准备 `/etc/nginx/nginx-production.config`：由测试配置替换域名与证书，按 `../CUTOVER.md` 第 6 节执行；
2. 与 `docs/nginx-prod.config` 对照，明确未迁移服务（8081、3310、8000、cpa、new-api、video、drama）是迁移还是删除，**不能保留指向旧服务器的 upstream**；
3. 校验：

```bash
nginx -t -c /etc/nginx/nginx-production.config
```

4. 切换生效配置（秒级，无中断）：

```bash
ln -sfn /etc/nginx/nginx-production.config /etc/nginx/nginx-active.conf
systemctl reload nginx-openllm
```

5. 验证 5 个生产域名与 API 冒烟（见 `../CUTOVER.md` 第 8 节）。

回滚：把软链指回测试配置（或旧生产配置）并 reload。

---

## 9. 安全与变更记录

- 只信任 Cloudflare 网段的 `real_ip`，新增代理需谨慎；
- 配置文件含管理端口信息，保持 `600`/`644` 按需收紧；
- 不在配置中写死密钥（密钥在应用侧 `.env`）；
- 变更记录：
  - 2026-12-11：`test-api` 自签证书换成 Let's Encrypt；Nginx 改为 `nginx-openllm.service` 托管（forking + on-failure）；
  - 2026-12-11：防火墙基线核查与加固（见下方 9.1）；
  - 待办：生产配置生成、`api.openllm.shop` 证书更换、LE 续期 reload hook（或商业证书方案）。

### 9.1 防火墙与端口基线（2026-12-11 核查）

**ufw（宿主）**：

```
Status: active
Default: deny (incoming), allow (outgoing), deny (routed)

To                         Action      From
22/tcp                     LIMIT IN    Anywhere
80/tcp                     ALLOW IN    Anywhere
443/tcp                    ALLOW IN    Anywhere
22/tcp (v6)                LIMIT IN    Anywhere (v6)
80/tcp (v6)                ALLOW IN    Anywhere (v6)
443/tcp (v6)                ALLOW IN    Anywhere (v6)
```

- `iptables INPUT` 默认策略为 `DROP`；
- 22 使用 `ufw limit`（同 IP 30 秒内超过约 6 次新连接会临时封禁），适用于暴力破解防护，不影响正常运维；
- 已删除两条历史遗留的 `8080/tcp ALLOW from 172.17/172.18` 规则（8080 已改为仅绑定 `127.0.0.1`，规则无实际作用）。

**SSH（`/etc/ssh/sshd_config` 生效值，`sshd -T` 验证）**：

```
permitrootlogin no
passwordauthentication no
```

仅允许密钥登录，且禁止 root 直接登录。

**监听端口清单（`ss -tlnp`）**：

| 端口 | 绑定 | 组件 |
|---|---|---|
| 22 | `0.0.0.0` / `[::]` | sshd（仅密钥 + 限速） |
| 80 / 443 | `0.0.0.0` / `[::]` | nginx |
| 8080 | `127.0.0.1` | sub2api-8080（legacy） |
| 18081-18083 | `127.0.0.1` | API 三副本 |
| 18090 | `127.0.0.1` | sub2api 主实例 |
| 3001 | `127.0.0.1` | sub2apipay |
| 5173 | `127.0.0.1` | openllm-shop 前端 |
| 15432 | `127.0.0.1` | PostgreSQL 18 |
| 6380 | `127.0.0.1` | Redis |
| 53 | `127.0.0.53` / `127.0.0.54` | systemd-resolved |

除 SSH 与 Nginx 外，所有业务端口均只绑定回环地址，外部无法直接访问。

**注意事项**：

- Docker 发布的端口走 `FORWARD`/`DOCKER-USER` 链，**绕过 ufw INPUT 规则**。目前全部端口都显式绑 `127.0.0.1`，所以安全；以后任何 compose 若写成 `- "15432:5432"` 这类未限定 IP 的写法，会直接暴露到公网。需要临时开放时按 [db-remote-access.md](../sub2api-infra/postgres/db-remote-access.md) 在 `DOCKER-USER` 链做来源白名单；
- `DOCKER-USER` 链当前为空，属预期状态；
- 云厂商控制台的安全组无法从机器内部读取，需在服务商控制台保持同样的「仅 22/80/443 入站」策略。

---

## 10. 相关文档

- [nginx-test-domain.config](nginx-test-domain.config)：测试域配置源文件
- [test-proxy-common.conf](test-proxy-common.conf)：通用代理头
- [../CUTOVER.md](../CUTOVER.md)：生产切流手册（第 4、6、8 节涉及证书与 Nginx）
- [../systemd/nginx-openllm.service](../systemd/nginx-openllm.service)：systemd 单元
