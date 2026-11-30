# usage_tps_alert 部署与运维说明

## 功能概述

每 5 分钟扫描 `usage_logs`，对指定分组下 **输出 TPS > 250 tok/s** 的记录推送 Lark 告警卡片。

TPS 口径：`output_tokens * 1000.0 / duration_ms`（同管理后台仪表盘）。严格大于，恰好 250.0 不触发。

监控分组（`usage_tps_alert.yaml` 的 `groups` 字段）：

- CCMAX
- SVIP-CCMAX
- GPT PRO
- GPT Pool
- GPT Discount

告警卡片按分组聚合，每组展示最高 TPS 的 3 条，超出部分显示"另有 N 条未展开"，摘要行显示总数和峰值。每条记录含：模型、TPS、token 数、耗时、用户邮箱、API Key 名称、账号名称。

---

## 目录结构

```
/opt/sub2api-usage-tps/
├── venv/                          # Python 虚拟环境
├── usage_tps_alert.py             # 主脚本
├── usage_tps_alert.yaml           # 配置文件（含数据库 DSN）
├── usage_tps_alert.log            # 运行日志（logrotate 管理）
└── .usage_tps_alert_state.json    # 水位线状态文件（自动生成）
```

---

## 部署步骤

### 1. 安装依赖

```bash
cd /opt/sub2api-usage-tps
python3 -m venv venv
venv/bin/pip install "psycopg[binary]" pyyaml httpx
```

### 2. 配置文件

从示例复制并填写数据库连接：

```bash
cp usage_tps_alert.example.yaml usage_tps_alert.yaml
```

必填项：

```yaml
database:
  dsn: "postgres://USER:PASSWORD@127.0.0.1:5432/sub2api?sslmode=disable"
```

关键配置说明：

| 字段 | 默认值 | 说明 |
|---|---|---|
| `tps_threshold` | 250 | 告警阈值（tok/s，严格大于） |
| `window_minutes` | 5 | 每轮扫描的时间窗口 |
| `poll_interval_minutes` | 5 | 守护进程轮询间隔 |
| `lookback_minutes` | 60 | 重启后最多回溯多久 |
| `state_file` | `.usage_tps_alert_state.json` | 水位线文件路径 |
| `alert.lark_webhook_url` | — | Lark 机器人 webhook 地址 |
| `alert.per_group_max` | 3 | 每个分组展开的最大条数 |
| `alert.notify_when_clear` | false | 无命中时是否发空消息 |

### 3. 验证（不发送，只打印命中记录）

```bash
venv/bin/python usage_tps_alert.py --config usage_tps_alert.yaml --dry-run
```

### 4. 单次运行（确认 Lark 能收到卡片）

```bash
venv/bin/python usage_tps_alert.py --config usage_tps_alert.yaml --once
```

### 5. systemd 守护进程

```bash
cat > /etc/systemd/system/usage-tps-alert.service << 'EOF'
[Unit]
Description=Usage TPS Alert
After=network.target

[Service]
WorkingDirectory=/opt/sub2api-usage-tps
ExecStart=/opt/sub2api-usage-tps/venv/bin/python usage_tps_alert.py \
    --config usage_tps_alert.yaml \
    --log-file /opt/sub2api-usage-tps/usage_tps_alert.log
Restart=on-failure
RestartSec=15

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now usage-tps-alert
```

### 6. 日志轮转

```bash
cat > /etc/logrotate.d/usage-tps-alert << 'EOF'
/opt/sub2api-usage-tps/usage_tps_alert.log {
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

## 运维操作

### 查看状态和日志

```bash
# 进程状态
systemctl status usage-tps-alert

# 实时日志（journald）
journalctl -u usage-tps-alert -f

# 告警记录文件
tail -f /opt/sub2api-usage-tps/usage_tps_alert.log
```

### 控制进程

```bash
systemctl stop usage-tps-alert       # 停止
systemctl restart usage-tps-alert    # 重启（更新脚本或配置后执行）
systemctl disable usage-tps-alert    # 取消开机自启
```

### 更新脚本

```bash
# 本地上传新版本
scp scripts/usage_tps_alert.py root@<server>:/opt/sub2api-usage-tps/usage_tps_alert.py

# 服务器重启服务
systemctl restart usage-tps-alert
```

---

## 水位线机制

状态文件 `.usage_tps_alert_state.json` 保存上次处理的 `usage_logs.id` 和运行时间：

- 进程重启后从上次位置续查，最多回溯 `lookback_minutes`（默认 60 分钟），不重复告警历史记录。
- 告警发送失败时**不推进水位**，下一轮重试同一批。
- 需要强制重扫（如测试）：删除状态文件，下次启动时从当前 `window_minutes` 重新开始。

```bash
rm /opt/sub2api-usage-tps/.usage_tps_alert_state.json
systemctl restart usage-tps-alert
```

---

## 只读说明

脚本只读 `usage_logs`、`users`、`api_keys`、`accounts`、`groups` 五张表，不写入任何业务表，状态仅存本地 JSON 文件。
