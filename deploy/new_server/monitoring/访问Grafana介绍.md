# Grafana 访问方式说明

> 服务器：`sm99x13-02`（38.150.116.213）
> Grafana 监听：`127.0.0.1:3000`（仅回环，不直接暴露公网）
> 当前采用：**方式 2（`monitor.openllm.shop` 灰云 + IP 白名单）**，放行 `183.36.179.219`
> 部署日期：2026-12-11

三种方式按暴露面从小到大排列，任选其一即可。

| 方式 | 公网入口 | 配置量 | 适用场景 |
|---|---|---|---|
| 1. SSH 隧道 | 无 | 零 | 个人运维、只从固定电脑访问（可随时使用） |
| 2. 固定子域 + IP 白名单 | `monitor.openllm.shop` | 少量 Nginx | 固定公网 IP（**当前使用，放行 183.36.179.219**） |
| 3. 固定子域 + Cloudflare Access | `monitor.openllm.shop` | 少量 CF 配置 | 家中动态 IP、手机随时访问 |

## 当前部署状态（2026-12-11）

| 项目 | 状态 |
|---|---|
| DNS | `monitor` A → `38.150.116.213`，**灰云（DNS only）** |
| 80 | ACME 验证 + 301 → HTTPS |
| 443 | Let's Encrypt 证书（`CN=monitor.openllm.shop`，至 **2027-03-11**）+ IP 白名单 + 反代 `127.0.0.1:3000` |
| 白名单 | `183.36.179.219` |
| 续期 | `certbot.timer` 自动续期；deploy hook 已配置，`certbot renew --dry-run` 已通过 |
| 验证结果 | 白名单 IP：`200`；HTTP：`301`；非白名单：`403` |

---

## 方式 1：SSH 隧道

Grafana 只监听 `127.0.0.1:3000`，公网上没有入口；本地通过 SSH 端口转发访问。

```bash
ssh -L 3000:127.0.0.1:3000 ops@38.150.116.213
```

保持这个 SSH 会话不关，浏览器打开：

```
http://localhost:3000
```

账号 `admin`，密码为 `/opt/sub2api-infra/monitoring/.env` 中的 `GRAFANA_ADMIN_PASSWORD`。

要点：

- 不需要修改 Nginx，不需要开 ufw 端口；
- 隧道断开页面即不可用，这是预期行为；
- 手机访问不方便（需要在手机上也有 SSH 客户端并保持会话），此时改用方式 3；
- 换本机端口用 `-L 8080:127.0.0.1:3000` 即可，避免 3000 冲突。

验证：

```bash
# 本地执行，返回 200 即隧道正常
curl -s -o /dev/null -w '%{http_code}\n' http://localhost:3000/login
```

---

## 方式 2：固定子域 + 仅允许指定 IP

把 Grafana 挂到 `monitor.openllm.shop`，但只放行你的公网 IP。

当前实现采用 **Cloudflare 灰云（DNS only）**：客户端直连源站 443，`$remote_addr` 就是真实
IP，不依赖 `real_ip` 还原；代价是需要为 `monitor.openllm.shop` 单独签发源站证书。

### 2.1 获取你的公网 IP

在 Mac 上（注意先关闭代理/VPN，否则拿到的是代理出口 IP）：

```bash
curl --noproxy '*' -s https://ifconfig.me; echo
```

如果有 IPv6，再执行 `curl --noproxy '*' -s -6 https://ifconfig.me; echo`。

### 2.2 Cloudflare DNS

添加 `monitor` A 记录 → `38.150.116.213`，**灰云（DNS only）**，不要保留 AAAA 记录。
灰云会绕过 Cloudflare 的 WAF/Bot 规则，不再出现 "Sorry, you have been blocked"。

切换后确认解析已直连源站：

```bash
dig +short monitor.openllm.shop   # 应直接返回 38.150.116.213
```

### 2.3 签发源站证书

先只启用 80 块（含 ACME 验证），签发证书后再启用 443 块：

```bash
# 1) 备份并同步配置（仓库版本含 80/443 两块）
sudo cp /etc/nginx/nginx-test-domain.config /etc/nginx/nginx-test-domain.config.bak-$(date +%Y%m%d)
sudo cp /tmp/nginx-test-domain.config /etc/nginx/nginx-test-domain.config

# 2) 先注释 443 段（证书还不存在，否则 nginx -t 失败）
sudo sed -i '/MONITOR-443-BEGIN/,/MONITOR-443-END/ s/^/#/' /etc/nginx/nginx-test-domain.config
sudo nginx -t -c /etc/nginx/nginx-active.conf && sudo systemctl reload nginx-openllm

# 3) 签发证书（HTTP-01，webroot 复用 test-api 的目录）
sudo certbot certonly --webroot -w /var/www/certbot -d monitor.openllm.shop

# 4) 取消注释并生效
sudo sed -i '/MONITOR-443-BEGIN/,/MONITOR-443-END/ s/^#//' /etc/nginx/nginx-test-domain.config
sudo nginx -t -c /etc/nginx/nginx-active.conf && sudo systemctl reload nginx-openllm
```

续期后需要 reload 才会加载新证书：

```bash
sudo tee /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh >/dev/null <<'EOF'
#!/bin/sh
systemctl reload nginx-openllm
EOF
sudo chmod +x /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh
```

### 2.4 Nginx 配置（仓库 `nginx-test-domain.config` 已包含）

白名单在 443 块中维护；80 块只有 ACME 与跳转，不需要白名单。
增加可访问 IP 见 [2.5](#25-增加可访问-ip)。

```nginx
# 80：仅 ACME 验证 + 跳转 HTTPS
server {
    listen 80;
    listen [::]:80;
    server_name monitor.openllm.shop;

    location /.well-known/acme-challenge/ {
        root /var/www/certbot;
    }

    location / {
        return 301 https://$host$request_uri;
    }
}

# 443：证书 + 白名单 + 反代
server {
    listen 443 ssl;
    listen [::]:443 ssl;
    server_name monitor.openllm.shop;

    ssl_certificate     /etc/letsencrypt/live/monitor.openllm.shop/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/monitor.openllm.shop/privkey.pem;

    allow 183.36.179.219;     # 当前放行的公网 IP
    deny all;

    # 如需再加一层 basic auth：
    # auth_basic "monitoring";
    # auth_basic_user_file /etc/nginx/.htpasswd-monitor;

    location / {
        proxy_pass http://127.0.0.1:3000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

### 2.5 增加可访问 IP

在 443 块的 `deny all;` 之前追加 `allow`，规则自上而下匹配：

```nginx
allow 183.36.179.219;      # 原有
allow 1.2.3.4;             # 新增单个 IP
allow 203.0.113.0/24;      # 或网段
# allow 2001:db8::/32;     # IPv6 需单独添加
deny all;                  # 必须保持在最后
```

生效并验证：

```bash
sudo nginx -t -c /etc/nginx/nginx-active.conf && sudo systemctl reload nginx-openllm
# 从新 IP 访问应 200，未列入的网络仍为 403
```

改动同步回仓库的 `deploy/new_server/nginx/nginx-test-domain.config` 与
`monitoring/nginx-monitor.conf`。

验证：

```bash
# 白名单 IP
curl --noproxy '*' -s -o /dev/null -w '%{http_code}\n' https://monitor.openllm.shop/login   # 200
curl --noproxy '*' -s -o /dev/null -w '%{http_code}\n' http://monitor.openllm.shop/          # 301

# 非白名单网络（手机热点）
curl -s -o /dev/null -w '%{http_code}\n' https://monitor.openllm.shop/login                  # 403
```

### 2.6 访问异常排查

| 现象 | 可能原因 | 处理 |
|---|---|---|
| 白名单内的 IP 仍 403 | 出口 IP 已变化（动态宽带） | `curl --noproxy '*' https://ifconfig.me` 核对，更新 `allow` |
| 证书显示 `CN=openllm.shop` 且 403 | 本机代理/TUN 仍把域名解析到 Cloudflare 边缘（DNS 缓存） | 刷新系统与代理 DNS；用 `curl --resolve monitor.openllm.shop:443:38.150.116.213` 验证源站 |
| 访问走 IPv6 被拒 | 只加了 IPv4 allow | 添加对应 IPv6 地址/前缀，或给代理加直连规则 |
| 80 直接出现 Grafana 页面 | 443 未启用，旧反代块仍在 | 确认 `MONITOR-443` 段未注释、`nginx -T` 中 443 块存在 |

局限：

- 家庭宽带/移动网络 IP 通常是动态的，变化后需要修改 `allow` 并 reload；
- 多人/多地点访问需要逐条维护 IP；
- IP 白名单挡不住同一 NAT 下的其他人；
- 如果日常必须挂代理，代理出口 IP 会变化，建议改用方式 3 或给 `openllm.shop` 配置直连分流。

---

## 方式 3：固定子域 + Cloudflare Access（推荐用于随时访问）

用身份认证替代 IP 白名单，适合动态 IP、手机访问。

### 3.1 前置

- `monitor.openllm.shop` 的 DNS 记录为**橙云**（Access 只对经过 Cloudflare 的流量生效）；
- Nginx 侧完成方式 2 的 2.4 小节中的 server 块（可以**去掉** `allow/deny`，保留或去掉 basic auth 均可）。

### 3.2 创建 Access 应用

1. Cloudflare 控制台 → **Zero Trust** → **Access** → **Applications** → **Add an application** → **Self-hosted**；
2. Application name：`Grafana Monitor`；
3. Session duration：按需（如 24h）；
4. Application domain：`monitor.openllm.shop`；
5. Policy：
   - Action：`Allow`
   - Include：`Emails` = 你的邮箱（或 `Emails ending in @你的域名`）；
6. 保存。

### 3.3 验证

- 浏览器访问 `https://monitor.openllm.shop/`，应先跳转到 Cloudflare 登录页（邮箱验证码或 SSO），验证通过后才进入 Grafana；
- 未通过身份验证的请求不会到达源站，Grafana 日志中不会出现对应访问记录。

要点：

- 免费版支持 50 个用户，个人使用足够；
- 邮箱验证码方式零成本，不需要接 IdP；
- 可同时保留 Nginx basic auth 作为第二层防护；
- 不再需要维护 IP 白名单。

---

## 安全注意事项（三种方式通用）

1. Grafana 的 `admin` 密码保存在 `/opt/sub2api-infra/monitoring/.env`，权限保持 `600`，不要提交到 git；
2. Prometheus（9090）、node-exporter（9100）、nginx-exporter（9113）、cAdvisor（8081）**任何情况下都不要**反代到公网，它们没有鉴权；
3. 若要公网访问，只暴露 Grafana 一个入口，并至少有一种认证（basic auth / Cloudflare Access）；
4. 不要把 `127.0.0.1` 绑定改成 `0.0.0.0`，否则会绕过 Nginx 直接暴露 3000 端口；
5. 如果以后在 compose 里给 Grafana 加 `ports:` 映射，务必写成 `127.0.0.1:3000:3000`，不要写成 `3000:3000`（Docker 发布端口会绕过 ufw）。

## 切换方式时的操作

| 从 → 到 | 操作 |
|---|---|
| 1 → 2 | 加 DNS 记录、Nginx server 块（含 allow/deny）、reload；隧道可继续用 |
| 1 → 3 | 加 DNS 记录、Nginx server 块、创建 Cloudflare Access 应用 |
| 2 → 3 | 去掉 Nginx 的 allow/deny（可选），创建 Access 应用 |
| 任意 → 1 | 删除或注释 `monitor.openllm.shop` 的 server 块，reload，恢复 SSH 隧道 |
