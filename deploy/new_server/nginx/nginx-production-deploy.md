# 生产 Nginx 配置部署手册

> 服务器：`sm99x13-02` / `38.150.116.213`
> 配置源文件：`nginx-production.config`、`prod-proxy-common.conf`、`nginx-test-hosts-extra.conf`
> 部署位置：`/etc/nginx/`
> 适用时机：切流当天（DNS 切换前完成配置加载）
> 关联文档：[CUTOVER.md](../CUTOVER.md) 第 6 节、[nginx-ops.md](nginx-ops.md)

---

## 1. 部署前检查

Nginx 的 `-t` 会校验证书文件必须存在，所以以下文件必须先就位：

| 文件 | 用途 | 来源 |
|---|---|---|
| `/etc/ssl/sub2api/api.openllm.shop/fullchain.pem` | api 站点证书 | Sectigo（CUTOVER 第 4.1 节） |
| `/etc/ssl/sub2api/api.openllm.shop/privkey.pem` | api 私钥（600） | 本机生成 |
| `/etc/letsencrypt/live/api-check.openllm.shop/fullchain.pem` | api-check 证书 | 旧机复制（见第 2 节） |
| `/etc/letsencrypt/live/monitor.openllm.shop/fullchain.pem` | monitor + 443 默认兜底 | 已存在 |

### 1.1 复制 api-check 的 LE 证书

```bash
# 旧服务器（47.245.54.147）
cd /etc/letsencrypt
sudo tar czf /tmp/api-check-le.tar.gz live/api-check.openllm.shop archive/api-check.openllm.shop

# 传到新服务器后解压（注意先备份已有的 /etc/letsencrypt）
scp root@47.245.54.147:/tmp/api-check-le.tar.gz ops@38.150.116.213:/tmp/

ssh ops@38.150.116.213 '
  sudo tar xzf /tmp/api-check-le.tar.gz -C /etc/letsencrypt
  sudo certbot certificates | grep -A4 api-check
  sudo certbot renew --dry-run
'
```

`renew --dry-run` 会走 HTTP-01，因此执行时 `api-check.openllm.shop` 的 DNS 必须已指向新服务器。若此时还未切 DNS，可先跳过 `--dry-run`，切流后再补：

```bash
sudo certbot renew --dry-run --cert-name api-check.openllm.shop
```

### 1.2 校验 api 证书与私钥配对

> 证书可能是 RSA 或 ECDSA（新签的 LE 证书默认 ECDSA）。`openssl rsa -modulus`
> 只支持 RSA 私钥，统一改用公钥比对，两种类型都适用。

```bash
C=/etc/ssl/sub2api/api.openllm.shop
sudo openssl x509 -in $C/fullchain.pem -noout -pubkey | openssl md5
sudo openssl pkey -in $C/privkey.pem -pubout          | openssl md5
# 两个 md5 必须一致
sudo openssl x509 -in $C/fullchain.pem -noout -subject -issuer -dates
grep -c 'BEGIN CERTIFICATE' $C/fullchain.pem   # 证书链段数应 >= 2
```

---

## 2. 上传与安装

```bash
# 在 Mac 的仓库根目录
scp deploy/new_server/nginx/nginx-production.config \
    deploy/new_server/nginx/prod-proxy-common.conf \
    deploy/new_server/nginx/nginx-test-hosts-extra.conf \
    ops@38.150.116.213:/tmp/
```

```bash
ssh ops@38.150.116.213 '
  sudo cp /tmp/nginx-production.config /etc/nginx/
  sudo cp /tmp/prod-proxy-common.conf  /etc/nginx/
  sudo mkdir -p /etc/nginx/prod-extra.d

  # 保留 test.* 对照通道（不保留则跳过这一行）
  sudo cp /tmp/nginx-test-hosts-extra.conf /etc/nginx/prod-extra.d/test-hosts.conf
'
```

> `include /etc/nginx/prod-extra.d/*.conf;` 在目录为空或无匹配文件时会被 Nginx 自动忽略，
> 不报错。需要停用 test 域时删除该文件即可。

---

## 3. 语法校验（切换前）

```bash
ssh ops@38.150.116.213 '
  sudo nginx -t -c /etc/nginx/nginx-production.config
'
```

预期：

```
nginx: the configuration file /etc/nginx/nginx-production.config syntax is ok
nginx: configuration file /etc/nginx/nginx-production.config test is successful
```

此时测试域配置仍在服务，不影响线上。

**校验失败常见原因**：

| 报错 | 原因 |
|---|---|
| `cannot load certificate ... No such file` | 证书未就位（见第 1 节） |
| `duplicate default server for 0.0.0.0:443` | extra 文件中重复定义了 default_server（不应出现） |
| `unknown "lexy_api_port" variable` | `prod-proxy-common.conf` 未拷贝到 `/etc/nginx/` |
| `"proxy_pass" cannot have URI part` | 重写规则被误改 |

---

## 4. 切换生效

```bash
ssh ops@38.150.116.213 '
  # 记录切换前的指向
  readlink -f /etc/nginx/nginx-active.conf

  sudo ln -sfn /etc/nginx/nginx-production.config /etc/nginx/nginx-active.conf
  readlink -f /etc/nginx/nginx-active.conf

  sudo systemctl reload nginx-openllm
  systemctl status nginx-openllm --no-pager
'
```

预期：软链指向 `nginx-production.config`，服务 `active (running)`、无 reload 报错。

---

## 5. 切换后验证

### 5.1 本机（源站直连，绕过 DNS 与 Cloudflare）

```bash
ssh ops@38.150.116.213 '
  # 橙云域：源站走 80
  for h in openllm.shop app.openllm.shop pay.openllm.shop; do
    printf "%-25s " "$h"
    curl -s -o /dev/null -w "%{http_code}\n" -H "Host: $h" http://127.0.0.1/
  done

  # 灰云域：源站走 443（注意 SNI）
  for h in api.openllm.shop api-check.openllm.shop monitor.openllm.shop; do
    printf "%-25s " "$h"
    curl -s -o /dev/null -w "%{http_code}\n" --resolve $h:443:127.0.0.1 https://$h/
  done

  # 未知域名应断开（无输出或 exit 52）
  curl -s -o /dev/null -w "unknown:%{http_code}\n" -H "Host: foo.example.com" http://127.0.0.1/ || echo "unknown: closed"
  echo | openssl s_client -connect 127.0.0.1:443 -servername unknown.example.com 2>/dev/null | tail -2
'
```

预期：

| 请求 | 结果 |
|---|---|
| `openllm.shop` | 301（→ /home） |
| `app.openllm.shop` | 200/302 |
| `pay.openllm.shop` | 200/302 |
| `api.openllm.shop` | 401/404（无 API key 属正常） |
| `api-check.openllm.shop` | 200/302 |
| `monitor.openllm.shop` | 127.0.0.1 不在白名单 → 403（正常） |
| 未知 Host | 连接被断开（444） |

### 5.2 证书检查

```bash
echo | openssl s_client -connect api.openllm.shop:443 -servername api.openllm.shop 2>/dev/null \
  | openssl x509 -noout -subject -issuer -dates
# 预期：CN=api.openllm.shop；issuer=Sectigo；有效期为新证书到期日

echo | openssl s_client -connect api-check.openllm.shop:443 -servername api-check.openllm.shop 2>/dev/null \
  | openssl x509 -noout -subject -issuer -dates
# 预期：CN=api-check.openllm.shop；issuer=Let's Encrypt
```

### 5.3 test 域（如部署了 extra 文件）

```bash
for h in test.openllm.shop test-app.openllm.shop test-api.openllm.shop; do
  printf "%-25s " "$h"
  curl -s -o /dev/null -w "%{http_code}\n" https://$h/
done
```

### 5.4 DNS 切换后（公网）

见 [CUTOVER.md](../CUTOVER.md) 第 8 节验证清单，重点：

- 登录/注册、机器人 iframe、渠道代理（提示重新登录属预期）、充值 iframe；
- `api` 流式与非流式各调一次；
- 监控面板与 Lark 告警无异常激增。

---

## 6. 回滚

```bash
ssh ops@38.150.116.213 '
  sudo ln -sfn /etc/nginx/nginx-test-domain.config /etc/nginx/nginx-active.conf
  sudo nginx -t -c /etc/nginx/nginx-active.conf
  sudo systemctl reload nginx-openllm
  readlink -f /etc/nginx/nginx-active.conf
'
```

回滚只影响 Nginx 层的域名路由；若已切 DNS，还需在 Cloudflare 把 A 记录改回旧服务器 IP。

---

## 7. 切流后清理（稳定 72h 后）

```bash
# 停止 test 对照通道
ssh ops@38.150.116.213 '
  sudo rm /etc/nginx/prod-extra.d/test-hosts.conf
  sudo nginx -t -c /etc/nginx/nginx-active.conf
  sudo systemctl reload nginx-openllm
'
```

- Cloudflare 删除 `test.*` 四条记录；
- 删除旧机上的 `api-check` 证书副本（新机已有）；
- 同步更新 [CUTOVER.md](../CUTOVER.md) 与 [nginx-ops.md](nginx-ops.md) 的当前状态。

---

## 8. 变更记录

| 日期 | 内容 |
|---|---|
| 2026-12-15 | 生成 `nginx-production.config` / `prod-proxy-common.conf`；新增 443 默认兜底与 `prod-extra.d` include；整理本手册 |
