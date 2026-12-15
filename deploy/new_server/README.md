# 新服务器信息与安全加固记录

> 记录日期：2026-12-09（部署状态更新：2026-12-11）
> 用途：sub2api 部署宿主机
> 状态：核心组件已部署并在测试域验证，待生产切流

---

## 0. 当前部署状态与文档索引

组件与关系见 [ARCHITECTURE.md](ARCHITECTURE.md)（简要版）；切流步骤见 [CUTOVER.md](CUTOVER.md)。

| 层级 | 组件 | 状态 |
|---|---|---|
| 基础设施 | PostgreSQL 18、Redis 8（`sub2api-net`） | 运行中 |
| 主应用 | `sub2api`（18090）、`sub2api-18081/82/83`（0.2.28） | healthy |
| legacy | `sub2api-8080`（Docker，`0.1.104`） | healthy |
| 支付 | `sub2apipay-app-1`（3001） | 运行中 |
| 前端 | `openllm-shop-c`（5173） | 运行中（**测试构建**） |
| 入口 | Nginx（`nginx-openllm.service` → 测试域配置） | 运行中 |
| 证书 | `test-api` Let's Encrypt | 2027-03-11 到期 |

文档索引：

| 文档 | 内容 |
|---|---|
| [ARCHITECTURE.md](ARCHITECTURE.md) | 已部署组件及关系（简要） |
| [CUTOVER.md](CUTOVER.md) | 生产切流手册、重启演练、DNS 切换 |
| [nginx/nginx-ops.md](nginx/nginx-ops.md) | Nginx 运维手册 |
| [sub2api-18081/sub2api-18081.DEPLOY.md](sub2api-18081/sub2api-18081.DEPLOY.md) | 18081-83 多副本部署 |
| [sub2api-pay-8080/sub2api-8080-docker.md](sub2api-pay-8080/sub2api-8080-docker.md) | 8080 Docker 部署与运维 |
| [sub2api-pay-8080/sub2api-8080-and-pay.DEPLOY.md](sub2api-pay-8080/sub2api-8080-and-pay.DEPLOY.md) | pay 与 8080（source 方式/回退） |
| [postgres-sequence-reset.md](postgres-sequence-reset.md) | DTS 后序列修复 |
| [redis-migration.md](redis-migration.md) | Redis 迁移记录 |

---

## 1. 服务器基本信息

| 项目 | 内容 |
|---|---|
| 主机名 | `openllm` / `sm99x13-02` / `SM99X13-02` |
| 主要 IP | `38.150.116.213` |
| Server ID | `SM99X13-02` |
| IP 归属 | AS26042 FiberState，美国犹他州 Draper 数据中心 |
| 类型 | 独立物理服务器（带 IPMI） |
| 域名服务器 | `ns1`、`ns2`（仅名称，需在域名注册商处配置后才生效） |

### 网络配置

| 项目 | 值 |
|---|---|
| IP 地址 | `38.150.116.213/27` |
| 网关 | `38.150.116.194` |
| 子网掩码 | `255.255.255.224`（/27，子网 `38.150.116.192/27`，广播 `.223`，可用地址 30 个） |
| 网卡 | `eth0`，MAC `ac:1f:6b:ac:44:3c` |
| IPv6 | 仅链路本地地址，无全局 IPv6 |
| 第二网卡 | `enp1s0f1`（DOWN）、USB 网卡 `enxbe3af2b6059f`（DOWN） |

### 硬件规格

| 项目 | 内容 |
|---|---|
| CPU | AMD Ryzen 9 9950X，16 核 32 线程（Zen 5），最高 5.75GHz，支持完整 AVX-512（BF16/VNNI） |
| 内存 | 60 GiB（物理 64GB，约 4GB 被核显 UMA 显存占用），32G Swap |
| 磁盘 | Samsung SSD 990 2TB（消费级 NVMe，型号识别为 990 EVO 系，固件 `0B2QLXL7`），单盘无 RAID |
| 磁盘分区 | `nvme0n1p1` 1G EFI / `p2` 1G /boot / `p3` 32G swap / `p4` 1.8T `/` |
| GPU | **无独立显卡**；核显为 AMD Radeon（iGPU，不用于 LLM 推理） |
| 磁盘健康 | SMART PASSED，Percentage Used 0%，备用空间 100%，温度约 42°C（警告阈值 83°C） |

### 系统

| 项目 | 值 |
|---|---|
| 发行版 | Ubuntu 24.04.5 LTS（Noble Numbat） |
| 内核 | 6.8.0-155-generic |
| 时区 | UTC，NTP 同步正常 |
| 用途判断 | CPU-only 机器；作为 sub2api 网关宿主机配置充裕。若跑本地 LLM，仅适合 CPU 推理小模型（MoE / 7B~14B 量化） |

---

## 2. IPMI / 远程管理

| 项目 | 值 |
|---|---|
| IPMI 地址 | `https://10.20.34.75`（内网，需通过 OpenVPN 访问） |
| VPN 门户 | `https://38.92.25.251:943/`（OpenVPN Access Server） |
| 账号密码 | 见服务商开通邮件（**不要写入代码仓库**，建议转存密码管理器） |

### OpenVPN 常见问题

**1. 导入配置报错 9007**

```
Failed to import profile
You must enroll this user in Authenticator first before you are allowed to login. (9007)
```

原因：账号被 OpenVPN Access Server 强制要求绑定 TOTP 动态口令。解决：

1. 浏览器打开 `https://38.92.25.251:943/`（或 `:443`），用账号登录
2. 按页面提示扫描二维码（Google Authenticator / Authy / 1Password 等），输入 6 位验证码完成注册
3. 回到门户的 Connection Profiles 重新下载 user-locked profile，再导入 OpenVPN Connect
4. 若门户无注册入口，联系服务商：提供注册二维码/密钥，或将账号移出强制 MFA 组

**2. 连接时报 LOCKOUT**

```
LOCKOUT: user temporarily locked out due to multiple authentication failures
```

- 连续认证失败触发临时锁定（默认 3 次 / 60 秒，服务商可能配置更长），**停止重试**，每次重试会刷新锁定计时
- 先排查：客户端系统时间是否同步（TOTP 对 ±30 秒敏感）、客户端是否缓存了旧的错误密码、验证码是否填在独立输入框中
- 可先用浏览器登录门户验证"密码 + 动态码"是否正确，再回客户端连接
- 必要时联系服务商 `Reset lockout` 并查看认证日志确认失败的是密码还是 TOTP

---

## 3. 连接服务器（SSH）

### 认证方式

- 仅允许 **密钥登录**（ed25519），密码认证已禁用
- 禁止 root 远程登录
- 运维账号：`ops`（sudo 权限）

### SSH 客户端（macOS Terminal）

```bash
ssh ops@38.150.116.213
```

私钥：`~/.ssh/id_ed25519`（已配置 passphrase 的按提示输入）

### SecureCRT 配置

1. `File → Connect → New Session`：Protocol `SSH2`，Hostname `38.150.116.213`，Port `22`，Username `ops`
2. `Session Options → Connection → SSH2 → Authentications → PublicKey → Properties`
3. 选 **"OpenSSH Identity File"**，指向 `/Users/kennor/.ssh/id_ed25519`
4. 连接时接受主机密钥指纹（Accept & Save）
5. 注意：ed25519 OpenSSH 密钥需要较新的 SecureCRT 9.x；旧版本可用 `Tools → Create Public Key` 生成 RSA 密钥并把公钥追加到服务器 `~/.ssh/authorized_keys`

---

## 4. 安全加固记录（2026-12-09 已完成）

### 4.1 运维用户

```bash
adduser ops
usermod -aG sudo ops
# ~/.ssh/authorized_keys 写入 ed25519 公钥（kennor@KennordeMacBook-Pro.local）
# 权限：.ssh 700 / authorized_keys 600，属主 ops:ops
```

### 4.2 SSH 加固

直接修正了主配置与 cloud-init drop-in 中的冲突项：

```bash
sed -i 's/^PermitRootLogin yes/PermitRootLogin no/' /etc/ssh/sshd_config
sed -i 's/^PasswordAuthentication yes/PasswordAuthentication no/' /etc/ssh/sshd_config
sed -i 's/^PasswordAuthentication yes/PasswordAuthentication no/' /etc/ssh/sshd_config.d/50-cloud-init.conf
```

新增 `/etc/ssh/sshd_config.d/00-hardening.conf`：

```
KbdInteractiveAuthentication no
PubkeyAuthentication yes
PermitEmptyPasswords no
MaxAuthTries 3
LoginGraceTime 20
X11Forwarding no
```

生效验证（`sshd -T`）：

```
maxauthtries 3
permitrootlogin no
passwordauthentication no
kbdinteractiveauthentication no
```

验证结果：
- `ops` 密钥免密登录正常
- root 远程登录被拒（`Permission denied (publickey)`）

### 4.3 防火墙（UFW）

```bash
ufw default deny incoming
ufw default allow outgoing
ufw allow 22/tcp
ufw --force enable
```

状态：

```
Status: active
Default: deny (incoming), allow (outgoing), disabled (routed)
22/tcp  ALLOW IN  Anywhere
```

### 4.4 fail2ban

`/etc/fail2ban/jail.local`：

```ini
[sshd]
enabled = true
maxretry = 5
bantime = 1h
findtime = 10m
```

启用后立即封禁爆破源 IP `77.239.124.247`（fail2ban 启动后计数 152 次即触发封禁）。

加固后复核（journalctl / lastb）：本次开机以来 sshd 记录 `Failed password` 共 **1943 次**，`lastb` 显示全部来自 `77.239.124.247`，以 2 分钟内连续尝试 `nexus`、`admin1`、`hadoop`、`git`、`kingbase`、`niaoyun` 等数十个用户名的字典爆破方式攻击。即服务器从开通起公网 SSH 就持续被爆破，加固前处于高风险状态。

> 说明：fail2ban 的 `Total failed` 只统计其运行期间捕获的失败（且受 findtime 窗口限制），历史总量以 `journalctl _COMM=sshd | grep -c 'Failed password'` 为准。

### 4.5 系统更新

```bash
apt update && apt full-upgrade      # 已执行，内核仍为 6.8.0-155（无内核升级）
```

- 已启用自动安全更新（unattended-upgrades）
- 已配置 `Unattended-Upgrade::Automatic-Reboot "false"`（不自动重启）
- 修改了 root 密码（原密码来自明文邮件，已轮换）

### 4.6 加固后验证清单

```bash
ssh ops@38.150.116.213            # 免密登录
sudo ufw status                   # active
sudo fail2ban-client status sshd  # running
timedatectl                       # 时钟同步
sshd -T | grep -Ei 'permitrootlogin|passwordauthentication'
```

### 4.7 入侵排查结果（2026-12-09）

- `last`：本次开机以来所有成功登录均来自本人 IP（`183.6.117.3` / `183.36.179.219`）与本机 console，无陌生来源
- `journalctl _COMM=sshd | grep 'Accepted'`：非本人 IP 的 `Accepted` 成功认证记录为零；仅有 `ssh-rsa not in PubkeyAcceptedAlgorithms` 类旧算法尝试被拒的 `[preauth]` 日志，属扫描行为
- `/etc/passwd` 中 UID ≥ 1000 的账号：`nobody`（系统）、`dcim-setup`（UID 1000，服务商装机/管理账号，shell `/bin/sh`）、`ops`（运维账号）
- `dcim-setup` 账号核查结果：密码已锁定（`passwd -S` 显示 `L`）、从未登录（`lastlog` Never）、无 sudoers 条目、`~/.ssh/authorized_keys` 为空文件（0 字节）。该账号无任何可用登录入口，属服务商装机残留，风险为零，无需处理（不要删除，属服务商侧资产）

---

## 5. 运维注意事项

1. **单盘无 RAID**：Samsung 990 为消费级 NVMe，无掉电保护。务必建立异地备份（至少 `/etc`、项目配置、数据库）。
2. **磁盘监控**：定期检查 `sudo smartctl -a /dev/nvme0n1`，关注 `Percentage Used`、温度（警告 83°C，持续负载注意散热）、`Media and Data Integrity Errors`。
3. **CPU 温度**：空载 Tctl 约 57°C，部署后观察负载下温度，持续 >90°C 需检查散热。
4. **Docker 与 UFW**：若后续用 Docker，发布的端口会绕过 UFW，需绑定 `127.0.0.1` 或使用 `ufw-docker` 规则。
5. **凭据管理**：IPMI、VPN、root 密码不写入代码仓库，统一放密码管理器。
6. **第二网卡**：`enp1s0f1` 处于 DOWN 状态，若服务商提供内网段（IPMI 所在的 10.x），可向服务商确认用途。

---

## 6. 待办

- [x] 部署 sub2api 主应用与 18081-83 多副本（Docker）
- [x] 部署 8080 legacy（Docker）与 sub2apipay
- [x] Nginx 反向代理、测试域与 TLS（test-api 用 Let's Encrypt）
- [ ] 重启演练（见 CUTOVER.md 0.5）
- [ ] 核对 RDS 与 `sub2api` / `sub2api_latest` 数据一致性、确认 DTS 覆盖三个库
- [ ] 生产 Nginx 配置、`api.openllm.shop` 证书、5173 `BUILD_ENV=prod` 重建
- [ ] 双库/Redis 最终重同步 → DNS 切换（CUTOVER.md）
- [ ] 备份策略与监控（磁盘健康、温度、服务存活）
- [ ] 密钥轮换（迁移期间暴露的值）
