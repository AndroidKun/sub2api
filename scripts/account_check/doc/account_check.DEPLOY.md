# sub2api-account-check 部署与运维说明

## 功能概述

定时从生产库（`sub2api_latest`）筛选指定分组下优先级 < 3 且可调度的上游渠道账号，
在隔离检测库（`sub2api`）中自动创建对应的检测分组与 API Key，
再通过第三方检测 API 验证各账号对指定模型版本是否存在降智/掺水行为，结果推送 Lark 通知。

- Claude 系列模型 → cctest.ai `/api/v1/check`（需 Bearer token，每次消耗 1 次检测额度）
- GPT 系列模型 → manxue.ai `/api/v1/tests`（无需认证，candy 模式调用上游计费）

---

## 整体架构

```
                    ┌─ cctest.ai  ──┐
定时任务(本机) ─────┤               ├──> https://api-check.openllm.shop
                    └─ manxue.ai ──┘        （隔离系统网关，nginx 80/443）
                                                    │
                                                    ▼
                                        隔离检测系统 sub2api (:8080)
                                                    │
                                                    ▼
                                        上游账号对应中转（如 loomex.cc）
```

关键点：

1. 检测任务由本机的 systemd 服务发起，读写两个数据库：生产库 `sub2api_latest`（只读）、隔离库 `sub2api`（读写）
2. 第三方检测 API（cctest.ai / manxue.ai）从**公网**访问 `https://api-check.openllm.shop`，nginx 反代到隔离系统 `127.0.0.1:8080`
3. 隔离系统再把请求转发到各上游账号配置的中转地址

---

## 目录结构

```
/opt/sub2api-account-check/
├── venv/                        # Python 虚拟环境
├── account_check.py             # 主脚本
├── account_check.yaml           # 配置文件（含 DSN / API Key）
└── account_check.log            # 运行日志（logrotate 管理）
```

---

## 部署步骤

### 1. 创建目录并上传脚本

```bash
mkdir -p /opt/sub2api-account-check
scp scripts/account_check/scripts/account_check.py \
    root@<server>:/opt/sub2api-account-check/account_check.py
```

上传后务必校验完整性（终端粘贴污染会在文件中混入控制字符）：

```bash
# 本地与服务器对比 sha256
shasum -a 256 scripts/account_check/scripts/account_check.py
sha256sum /opt/sub2api-account-check/account_check.py

# 服务器上语法检查
cd /opt/sub2api-account-check
venv/bin/python -m py_compile account_check.py && echo "语法 OK"
```

### 2. 安装依赖

```bash
cd /opt/sub2api-account-check
python3 -m venv venv
venv/bin/pip install "httpx[http2]" "psycopg[binary]" pyyaml
```

### 3. 配置文件

```bash
cp scripts/account_check/scripts/account_check.example.yaml \
   /opt/sub2api-account-check/account_check.yaml
# 按下方说明填写
```

必填项：

```yaml
source_db:
  dsn: "postgres://USER:PASSWORD@<pg-host>:5432/sub2api_latest?sslmode=disable"

target_db:
  dsn: "postgres://USER:PASSWORD@<pg-host>:5432/sub2api?sslmode=disable"

scheduler:
  # 标准 5 段 cron（分 时 日 月 周），非空时优先于 interval_minutes
  # 当前配置：每天 10:00、16:00、22:00 各跑一轮
  # 其他示例："0 * * * *" 每小时整点；"*/30 * * * *" 每 30 分钟
  cron: "0 10,16,22 * * *"
  # cron 为空时的回退间隔（分钟）
  interval_minutes: 60
  source_groups:
    - "GPT Pool"
    - "Claude Pool"
  # 仅选取最近 N 小时内使用过的账号（last_used_at）；0 表示不限制
  last_used_within_hours: 12
  # 检测失败后延迟多少分钟补偿检测一次；0 表示不补偿
  retry_delay_minutes: 10
  models:
    - "claude-opus-5-5"
    - "claude-fable-5-2"
    - "gpt-6.2-astra"
    - "gpt-6.2-sol"

target:
  user_id: 1
  api_key_prefix: "sk-"
  base_url: "https://api-check.openllm.shop"

checkers:
  claude:
    base_url: "https://cctest.ai"
    api_key: "cct-xxxxxxxx"       # cctest.ai 申请的 key；也可写 ${CCTEST_API_KEY}
    provider: "claude"
    check_token_usage: false
    attribution_only: false
    concurrency: 1
    poll_interval_seconds: 3
    poll_timeout_seconds: 600

  gpt:
    base_url: "https://manxue.ai"
    benchmark: "candy"
    reasoning_effort: "low"
    poll_interval_seconds: 3
    poll_timeout_seconds: 600

limits:
  concurrency: 2

alert:
  lark_webhook_url: "https://open.larksuite.com/open-apis/bot/v2/hook/xxxx"
  notify_when_empty: true
```

> **注意**：
> - `models` 必须填写上游中转实际支持的模型名。例如 loomex 只有 `gpt-6-sol` / `gpt-6.1-sol` / `gpt-6.2-sol` / `gpt-6.2-astra`，**没有** `gpt-6-astra`，填错会导致该模型检测必然失败。
> - `poll_timeout_seconds` 默认 600。cctest.ai 完整检测通常需要 1~5 分钟，300 秒会提前超时退出（表现为 `status=error`）。

### 4. 验证（不创建分组/Key，不发 Lark）

```bash
cd /opt/sub2api-account-check
venv/bin/python account_check.py --config account_check.yaml --dry-run
```

dry-run 只打印将被选中的账号和模型列表，不连隔离库、不创建任何数据。

### 5. 单次运行（确认 Lark 能收到卡片）

```bash
venv/bin/python account_check.py --config account_check.yaml --once
```

### 6. systemd 守护进程

```bash
cat > /etc/systemd/system/sub2api-account-check.service << 'EOF'
[Unit]
Description=Sub2API Account Check
After=network.target

[Service]
WorkingDirectory=/opt/sub2api-account-check
ExecStart=/opt/sub2api-account-check/venv/bin/python account_check.py \
    --config account_check.yaml \
    --log-file /opt/sub2api-account-check/account_check.log
Restart=on-failure
RestartSec=15

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now sub2api-account-check
```

> 如果 `checkers.claude.api_key` 使用 `${CCTEST_API_KEY}` 环境变量形式，需在 `[Service]` 中增加
> `Environment=CCTEST_API_KEY=cct-xxxx`。

### 7. 日志轮转

```bash
cat > /etc/logrotate.d/sub2api-account-check << 'EOF'
/opt/sub2api-account-check/account_check.log {
    daily
    rotate 14
    compress
    delaycompress
    missingok
    notifempty
    copytruncate
}
EOF
```

---

## 隔离系统网关配置（本服务独有）

第三方检测 API 需要能从公网访问隔离系统，且 `base_url` 必须是公网 HTTPS。
这部分配置在**运行隔离系统的服务器**上完成。

### 1. nginx 反向代理

在 `/etc/nginx/nginx.conf` 的 `http {}` 中加入（放在其他 server block 之间即可，不影响现有业务）：

```nginx
    # api-check.openllm.shop — 隔离检测系统（8080）纯透传，供第三方检测 API 访问
    server {
        listen 80;
        listen [::]:80;
        server_name api-check.openllm.shop;

        charset utf-8;
        client_max_body_size 100M;

        # Let's Encrypt HTTP-01 验证目录
        location /.well-known/acme-challenge/ {
            root /var/www/certbot;
        }

        location / {
            proxy_pass http://127.0.0.1:8080;
            proxy_http_version 1.1;
            proxy_set_header Upgrade $http_upgrade;
            proxy_set_header Connection "";
            proxy_set_header Host $host;
            proxy_set_header User-Agent $http_user_agent;
            proxy_set_header X-Real-IP $remote_addr;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header CF-Connecting-IP $http_cf_connecting_ip;
            proxy_set_header X-Forwarded-Proto $forwarded_proto;
            proxy_connect_timeout 600s;
            proxy_send_timeout 600s;
            proxy_read_timeout 600s;
        }
    }

    # api-check.openllm.shop HTTPS — manxue.ai 检测要求 HTTPS
    server {
        listen 443 ssl;
        listen [::]:443 ssl;
        server_name api-check.openllm.shop;

        ssl_certificate /etc/letsencrypt/live/api-check.openllm.shop/fullchain.pem;
        ssl_certificate_key /etc/letsencrypt/live/api-check.openllm.shop/privkey.pem;
        ssl_protocols TLSv1.2 TLSv1.3;

        charset utf-8;
        client_max_body_size 100M;

        location / {
            proxy_pass http://127.0.0.1:8080;
            proxy_http_version 1.1;
            proxy_set_header Upgrade $http_upgrade;
            proxy_set_header Connection "";
            proxy_set_header Host $host;
            proxy_set_header User-Agent $http_user_agent;
            proxy_set_header X-Real-IP $remote_addr;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header CF-Connecting-IP $http_cf_connecting_ip;
            proxy_set_header X-Forwarded-Proto $forwarded_proto;
            proxy_connect_timeout 600s;
            proxy_send_timeout 600s;
            proxy_read_timeout 600s;
        }
    }
```

生效：

```bash
nginx -t && nginx -s reload
```

> 本机 nginx 由手工启动（非 systemd 管理），重载用 `nginx -s reload`，不要用 `systemctl reload nginx`。

### 2. DNS 与 Cloudflare（重要）

**该子域名必须使用「仅 DNS」模式（灰色云），不要开 Cloudflare 代理（橙色云）。**

原因：Cloudflare 对机房 IP（manxue.ai 服务器、检测脚本服务器）的无浏览器指纹 POST 请求会注入
`managed_challenge`（人机验证页），请求根本到不了源站，manxue 会报
`API Key 没有访问权限` 或 `无法连接 API 服务`。

配置：Cloudflare → DNS → `api-check` A 记录 → 目标 `47.245.54.147` → **代理状态关闭（灰色云）**。
不要添加 AAAA 记录。

### 3. Let's Encrypt 证书

灰云后需在源站自备公信证书：

```bash
apt-get install -y certbot

# 申请（HTTP-01，通过 /var/www/certbot webroot 验证）
mkdir -p /var/www/certbot/.well-known/acme-challenge
echo "acme-ok" > /var/www/certbot/.well-known/acme-challenge/test.txt
curl -s http://api-check.openllm.shop/.well-known/acme-challenge/test.txt   # 必须返回 acme-ok

certbot certonly --webroot -w /var/www/certbot -d api-check.openllm.shop
```

> 若跳过 ACME location 直接跑 `certbot --nginx`，验证请求会落到 `location /` 被代理到 8080，
> 返回大 HTML 页面，报错 `reader size limit exceeded`。必须先用 webroot 方式。

#### 自动续期配置（必须）

`certbot certonly` 成功后会自动安装续期任务（`certbot.timer` 或 `/etc/cron.d/certbot`），
但**续期后不会自动重载 nginx**，必须额外配置 deploy hook，否则证书文件更新了、nginx 仍在用旧证书。

```bash
# 1. 安装 deploy hook：每次成功续期后自动 reload nginx
mkdir -p /etc/letsencrypt/renewal-hooks/deploy
printf '#!/bin/sh\nnginx -s reload\n' > /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh
chmod +x /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh

# 2. 确认续期定时任务存在（timer 或 cron 有一个即可）
systemctl list-timers | grep -i certbot
ls /etc/cron.d/ | grep -i certbot
```

**验证续期链路：**

```bash
# dry-run 模拟续期（验证 DNS/80 端口/ACME 路径全链路）
certbot renew --dry-run
```

> **注意**：`renew --dry-run` 会明确跳过 deploy hook（日志显示
> `Dry run: skipping deploy hook command`），这是 certbot 的正常行为，不代表 hook 没装好。

因此 hook 需单独验证：

```bash
bash -n /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh   # 语法检查
/etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh           # 手动执行一次
curl -s https://api-check.openllm.shop/health                   # 确认 reload 后服务正常
```

两项都通过即表示：到期前约 30 天自动续期 → 自动 `nginx -s reload` → 新证书生效，无需人工介入。

**续期检查与排查：**

```bash
# 证书当前有效期
certbot certificates

# 查看最近续期日志（真实续期时 deploy hook 的执行记录也在这里）
grep -i "deploy-hook\|renewal\|reload-nginx" /var/log/letsencrypt/letsencrypt.log | tail -10

# 手动立即续期（跳过自动调度的等待）
certbot renew

# 验证外部看到的证书是否是新的
echo | openssl s_client -connect api-check.openllm.shop:443 -servername api-check.openllm.shop 2>/dev/null \
  | openssl x509 -noout -dates
```

常见问题：

| 现象 | 原因 | 处理 |
|------|------|------|
| dry-run 通过但真实续期失败 | DNS 变更（如改回橙云）/ 80 端口被防火墙关闭 | 确认 A 记录仍为灰云、80 端口对公网可用 |
| 证书续期成功但浏览器仍是旧证书 | 未配置 deploy hook 或 hook 执行失败 | 检查 hook 存在且可执行，查看 letsencrypt.log |
| `certbot.timer` 与 `/etc/cron.d/certbot` 同时存在 | 安装残留的重复任务 | 幂等无副作用，可删除其一（推荐保留 timer） |

### 4. 隔离系统 binary 补丁（必须）

隔离系统若为旧版，`/v1/responses`（manxue 使用的协议）会把**所有未知模型名强制改写为 `gpt-5.1`**
（`service/openai_codex_transform.go` 的 `normalizeCodexModel` 末尾兜底），导致上游返回
`Model "gpt-5.1" is not supported`，表现为 502 / `candy.status=error`。

补丁：把 `normalizeCodexModel` 末尾的兜底 `return "gpt-5.1"` 改为 `return model`，重新编译：

```bash
cd /opt/sub2api/sub2api/backend
cp bin/server bin/server.bak.$(date +%Y%m%d%H%M)   # 先备份
go build -o bin/server ./cmd/server
# 重启隔离系统进程
```

验证：

```bash
curl -s -X POST http://127.0.0.1:8080/v1/responses \
  -H 'Authorization: Bearer <检测Key>' \
  -H 'Content-Type: application/json' \
  -d '{"model":"gpt-6.2-sol","max_tokens":32,"messages":[{"role":"user","content":"hi"}]}'
# 返回 response JSON（model 字段为 gpt-6.2-sol）即正常
```

---

## 检测筛选逻辑

每轮对候选账号做三层过滤，全部通过才发起检测：

1. **来源过滤**（SQL）：`source_groups` 指定分组、`last_used_at` 在最近 `last_used_within_hours` 小时内、`status='active'`、`schedulable=true`
2. **platform 过滤**：`anthropic` 账号只测 `claude*` 模型；其他（openai 等）只测非 claude 模型
3. **model_mapping 过滤**：读取账号 `credentials.model_mapping`
   - 映射为空 → 视为支持全部模型
   - 映射非空 → 仅当配置模型命中键（精确或 `*` 通配）才检测
   - 未命中 → 打日志 `[skip] 账号 不支持模型 xxx（model_mapping 未匹配），跳过`

所有（账号 × 模型）组合按 `limits.concurrency` 并发执行。

**账号自动同步**：隔离库中找不到同名账号时，自动从生产库 `accounts` 表复制一行插入隔离库
（列取两库交集、`proxy_id`/`parent_account_id` 等跨库外键置空），随后正常创建检测分组和 Key。

**失败补偿**：一轮检测结束后，`status` 为 `error/failed/cancelled/timeout` 的组合会等待
`retry_delay_minutes`（默认 10 分钟）后逐个补偿检测一次，结果以「（补偿检测）」标题单独推送 Lark。

---

## 结果判定口径

| 检测线 | 字段 | 异常条件 |
|--------|------|----------|
| cctest.ai（Claude） | `verdictKey` | 非 `official`（包括 `official_flawed` / `unofficial` / `reversed` / `not_claude`） |
| manxue.ai（GPT） | `candy.status` / `assessment.quality` | `incorrect` / `error` / `degraded` |

卡片中文映射：

- 状态：`检测完成` / `检测失败` / `检测超时` / `进行中` / `已取消`
- 判定：`官方直连` / `官方直连（有瑕疵）` / `非官方渠道` / `疑似反向渠道` / `非 Claude 模型` / `通过` / `未通过` / `检测异常` / `正常` / `疑似降智` / `无法判定`

运行日志 / `--jsonl` 中的 GPT 检测结果额外包含 `manxue_raw` 字段：manxue 的完整原始返回
（`candy.answer` 回答正文、`duration_ms`、token 统计等）。manxue 任务仅保留 1 小时，
该字段用于事后复盘，**不会进入 Lark 通知**。

卡片展示规则：

- 每条结果在状态/判定后追加 `分数：<得分>`：Claude 检测显示 `82/100`，GPT 检测若返回 `score` 则显示原始分数
- 判定为异常（Claude 非 `official`、GPT 为 `incorrect/error/degraded`，或检测失败）时，额外展示 `原因：`：
  - Claude：扣分维度（`scores` 中低于 10 分的项）+ 数字指纹归因（模型与置信度）+ 疑似模型替换标记
  - GPT / 检测失败：优先使用第三方返回的 `error` / `candy.error` / `assessment.reason`
  - GPT 糖果结果无上述字段时，用糖果状态 + 回答节选（80 字截断）+ 耗时 + reasoning tokens
    拼出原因，例如「糖果答案不符，耗时 11.1s，推理 20 tokens，回答节选：最少取出 27 颗…」
  - 第三方未返回任何明细时，Claude 显示「检测服务未返回扣分明细」，GPT 显示「检测服务未返回判定明细」

---

## 配置说明

| 字段 | 默认值 | 说明 |
|------|--------|------|
| `scheduler.cron` | `""` | 标准 5 段 cron（分 时 日 月 周），非空时优先于 `interval_minutes`；支持 `*`、`a-b`、`*/n`、`a-b/n`、逗号列表 |
| `scheduler.interval_minutes` | 60 | cron 为空时的回退间隔（分钟） |
| `scheduler.source_groups` | — | 从哪些分组筛选待检测账号 |
| `scheduler.last_used_within_hours` | 12 | 仅选取最近 N 小时内使用过的账号（`last_used_at`）；0 表示不限制 |
| `scheduler.retry_delay_minutes` | 10 | 失败检测的补偿延迟（分钟）；0 表示不补偿 |
| `scheduler.models` | — | 要检测的模型列表；必须为上游实际支持的模型名 |
| `target.user_id` | 1 | 自动创建 API Key 时关联的用户 ID |
| `target.base_url` | — | 隔离系统公网地址（第三方检测 API 的 base_url） |
| `checkers.claude.api_key` | — | cctest.ai 的 Bearer token（`cct-` 开头） |
| `checkers.claude.poll_timeout_seconds` | 600 | cctest.ai 轮询超时，300 可能不够 |
| `checkers.gpt.benchmark` | candy | manxue.ai 检测模式：candy / pelican / creative / html |
| `limits.concurrency` | 2 | 同时进行中的（账号×模型）任务数 |
| `alert.notify_when_empty` | true | 本轮无候选账号时是否发空通知 |

---

## 运维操作

### 查看状态和日志

```bash
# 进程状态
systemctl status sub2api-account-check

# 实时日志（journald）
journalctl -u sub2api-account-check -f

# 落盘日志
tail -f /opt/sub2api-account-check/account_check.log
```

### 控制进程

```bash
systemctl stop sub2api-account-check       # 停止
systemctl restart sub2api-account-check    # 重启（更新脚本或配置后执行）
systemctl disable sub2api-account-check    # 取消开机自启
```

### 更新脚本

```bash
# 本地上传新版本
scp scripts/account_check/scripts/account_check.py \
    root@<server>:/opt/sub2api-account-check/account_check.py

# 校验完整性后重启
sha256sum /opt/sub2api-account-check/account_check.py
systemctl restart sub2api-account-check
```

### 检测分组 / Key 管理

自动创建的资源命名规则：

- 检测分组：`{账号名}模型检测分组`（`is_exclusive=true`，只调度被测账号）
- 检测 Key：`{账号名}模型检测Key`（关联 `target.user_id`）

重复运行会复用已有分组/Key，不会重复创建。若需重置某个账号，删除对应分组/Key 后下一轮自动重建。

---

## 常见问题排查

| 现象 | 原因 | 处理 |
|------|------|------|
| `INVALID_API_KEY` | `target.base_url` 填成了生产系统域名 | 改为隔离系统网关地址（如 `https://api-check.openllm.shop`） |
| 503 `Service temporarily unavailable` | 分组内无可用账号：账号 `schedulable=false` 或平台不匹配 | 检查隔离库账号状态并修正 |
| 502 / `upstream_error` | 上游账号的 key / base_url 失效 | 对比生产库同步上游凭证，或确认上游中转故障 |
| manxue 报 `API Key 没有访问权限` | Cloudflare 挑战拦截了 manxue 的机房 IP | DNS 改灰云（见「DNS 与 Cloudflare」） |
| manxue 报 `无法连接 API 服务` | 灰云后 443 证书不匹配 / 无 AAAA / 防火墙 | 确认 443 证书为 `api-check.openllm.shop`、无 AAAA 记录 |
| cctest.ai `status=error` 且任务实际能完成 | `poll_timeout_seconds` 太短 | 调整为 600 |
| 上游报 `Model "gpt-5.1" is not supported` | 隔离系统旧版 Codex 模型规范化改写了模型名 | 打补丁重编译（见「binary 补丁」） |
| certbot `reader size limit exceeded` | ACME 验证路径未命中，请求落到 8080 | 确认 80 block 有 `/.well-known/acme-challenge/` 且 webroot 正确 |
| 检查脚本 `SyntaxError: invalid non-printable character` | 上传文件被控制字符污染 | 重新 scp 并 sha256 校验 |

**上游账号故障的判定方法**：用该账号的检测 Key 直接请求隔离系统：

```bash
KEY=$(psql "<target_dsn>" -tAq \
  -c "SELECT key FROM api_keys WHERE name='<账号名>模型检测Key' LIMIT 1;")

curl -s -X POST http://127.0.0.1:8080/v1/responses \
  -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' \
  -d '{"model":"gpt-6.2-sol","max_tokens":32,"messages":[{"role":"user","content":"hi"}]}'
```

返回 `upstream_error` 即上游账号自身问题（key 失效/余额/中转故障），与本脚本无关。

---

## 只读与写入说明

- **只读** `sub2api_latest`：`accounts`、`account_groups`、`groups`
- **读写** `sub2api`：`accounts`（查名称与 model_mapping）、`groups`（建检测分组）、`account_groups`（挂账号）、`api_keys`（建检测 Key）
- 不修改任何业务数据，不影响正式生产调度
- 隔离系统「纯透传」server block 只代理到 `127.0.0.1:8080`，不影响同机其他业务 server block
