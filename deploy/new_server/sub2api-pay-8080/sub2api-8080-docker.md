# sub2api 8080（Docker）部署与运维手册

> 服务器：`sm99x13-02`（`38.150.116.213`）
> 镜像：`sub2api-8080:<version>`（当前 `0.1.104`）
> compose 项目：`sub2api-8080`
> 代码目录：`/opt/sub2api-pay-8080-source`
> 记录日期：2026-12-11

---

## 1. 架构与网络

8080 是 legacy 应用，容器化后与现有服务共用 `sub2api-net` 网络，全部通过容器名互联：

| 依赖 | 容器内地址 | 容器名 | 说明 |
|---|---|---|---|
| PostgreSQL | `sub2api-postgres:5432` | `sub2api-postgres` | 库 `sub2api`；宿主端口 `127.0.0.1:15432` 仅供 source 回退使用 |
| Redis | `sub2api-redis:6379` | `sub2api-redis` | 宿主端口 `127.0.0.1:6380` 仅供 source 回退使用 |
| 18090 API | `http://sub2api:18090` | `sub2api` | monitor 的 target API / 订单来源 |
| pay | `http://sub2api-8080:8080` | `sub2apipay-app-1` | pay 的 `app.openllm.shop` target |
| Nginx（宿主机） | `127.0.0.1:8080` | — | compose 发布 `127.0.0.1:8080:8080` |

```
Cloudflare → Nginx(宿主机) → 127.0.0.1:8080 → sub2api-8080 容器
                                                  ├─ sub2api-postgres:5432
                                                  ├─ sub2api-redis:6379
                                                  ├─ sub2api:18090
                                                  └─ (pay 反向调用) sub2apipay-app-1
```

---

## 2. 文件与目录

```text
/opt/sub2api-pay-8080-source/
├── sub2api/
│   ├── deploy/
│   │   ├── docker-compose.8080.yml   # 本文档对应的 compose（仅 app 服务）
│   │   ├── .env                      # 运行环境变量（source 与容器共用，容器内被 compose 覆盖）
│   │   └── data/
│   │       ├── config.yaml           # 宿主机/source 使用（monitor 指向 127.0.0.1）
│   │       ├── config.docker.yaml    # 容器专用副本（monitor 指向容器名），挂载为 /app/data/config.yaml
│   │       ├── .installed            # 安装标记
│   │       └── model_pricing.json    # 定价文件
│   └── backend/bin/server            # source 方式的可执行文件（回退用）
└── sub2apipay/                       # pay 应用
```

镜像：`sub2api-8080:0.1.104`，构建上下文 `sub2api/`，Dockerfile `sub2api/deploy/Dockerfile`。

---

## 3. 配置优先级（重要）

应用读取顺序：**环境变量 > `DATA_DIR/config.yaml`**。

| 配置项 | 来源 | 容器内取值 |
|---|---|---|
| `DATABASE_*` | `.env`，被 compose `environment` 覆盖 | `sub2api-postgres:5432/sub2api` |
| `REDIS_*` | `.env`，被 compose `environment` 覆盖 | `sub2api-redis:6379` |
| `MONITOR_TARGET_API_BASE_URL` | `.env`，被 compose `environment` 覆盖 | `http://sub2api:18090` |
| `monitor.target_database` | 仅 `config.docker.yaml`（无 env 绑定） | `sub2api-postgres:5432/sub2api_latest` |
| `monitor.orders_database_url` | 仅 `config.docker.yaml` | `sub2api-postgres:5432/sub2apipay` |
| `jwt.secret` | `config.docker.yaml` / `.env` | **必须与 18090 一致**，否则内嵌 token 验签失败 |

> `.env` 里的 `MONITOR_TARGET_API_BASE_URL` 曾导致容器连自己的 `127.0.0.1:18090`，compose 已显式覆盖。
> 修改 monitor 配置前先 `docker exec sub2api-8080 printenv | grep -E 'MONITOR|DATABASE|REDIS'` 确认生效值。

---

## 4. 首次部署 / 重建

### 4.1 前置检查

```bash
docker network inspect sub2api-net >/dev/null && echo net-ok
docker inspect sub2api-postgres --format '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}'
docker inspect sub2api-redis   --format '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}'
docker ps --format '{{.Names}}\t{{.Status}}' | grep -E 'sub2api$|sub2apipay|postgres|redis'
```

### 4.2 生成容器专用 config

```bash
cd /opt/sub2api-pay-8080-source/sub2api/deploy

python3 - <<'PY'
import pathlib, re

src = pathlib.Path("data/config.yaml")
dst = pathlib.Path("data/config.docker.yaml")
text = src.read_text()

def patch(name, fn):
    global text
    m = re.search(rf"(?ms)^{name}:\s*\n(.*?)(?=^\S|\Z)", text)
    if not m:
        raise SystemExit(f"未找到 {name} 段")
    text = text[:m.start()] + fn(m.group(0)) + text[m.end():]

patch("database", lambda b: re.sub(r"(?m)^(\s*host:\s*).*$", r"\1sub2api-postgres",
      re.sub(r"(?m)^(\s*user:\s*).*$", r"\1sub2api", b)))
patch("redis", lambda b: re.sub(r"(?m)^(\s*host:\s*).*$", r"\1sub2api-redis",
      re.sub(r"(?m)^(\s*port:\s*)6380\s*$", r"\g<1>6379", b)))
patch("monitor", lambda b: b
      .replace("127.0.0.1:15432", "sub2api-postgres:5432")
      .replace("http://127.0.0.1:18090", "http://sub2api:18090")
      .replace("host: 127.0.0.1", "host: sub2api-postgres"))

dst.write_text(text)
PY

grep -nE '127\.0\.0\.1|aliyuncs|root_pg' data/config.docker.yaml || echo "OK"
```

### 4.3 构建与启动

```bash
cd /opt/sub2api-pay-8080-source/sub2api

SUB2API_8080_VERSION=0.1.104 \
  docker compose -p sub2api-8080 -f deploy/docker-compose.8080.yml build
SUB2API_8080_VERSION=0.1.104 \
  docker compose -p sub2api-8080 -f deploy/docker-compose.8080.yml up -d
```

首次构建会执行 pnpm + Go 编译，约 1–2 分钟，需要能访问 npm/Go 模块源（Dockerfile 默认 `GOPROXY=goproxy.cn`）。

### 4.4 pay 的 target 地址

```bash
cd /opt/sub2api-pay-8080-source/sub2apipay
grep -n "sub2api-8080:8080\|host.docker.internal:8080" .env
# SUB2API_TARGETS_JSON 中 app.openllm.shop 的 baseUrl 应为 http://sub2api-8080:8080
docker compose -p sub2apipay up -d --force-recreate
```

### 4.5 验证

```bash
docker ps --filter name=sub2api-8080 --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'
curl -s -o /dev/null -w 'health: %{http_code}\n' http://127.0.0.1:8080/health
curl -s -o /dev/null -w 'site:   %{http_code}\n' https://test-app.openllm.shop/
docker exec sub2apipay-app-1 wget -q -O- http://sub2api-8080:8080/health
docker logs --tail 120 sub2api-8080 | grep -E "migrations applied|\[Pricing\] Loaded|connection refused"
```

启动日志应包含：

- `Database migrations applied successfully`
- `[Pricing] Loaded 322 models from data/model_pricing.json`
- 无 `dial tcp 127.0.0.1:15432`、`:18090` 报错

---

## 5. 日常运维

### 5.1 状态与日志

```bash
cd /opt/sub2api-pay-8080-source/sub2api

docker compose -p sub2api-8080 -f deploy/docker-compose.8080.yml ps
docker logs --tail 200 -f sub2api-8080
docker inspect sub2api-8080 --format '{{.State.Health.Status}}'
```

### 5.2 启停

```bash
docker compose -p sub2api-8080 -f deploy/docker-compose.8080.yml stop
docker compose -p sub2api-8080 -f deploy/docker-compose.8080.yml start
docker compose -p sub2api-8080 -f deploy/docker-compose.8080.yml restart
```

`restart: unless-stopped` 已配置，宿主机重启后自动恢复；不需要 systemd 单元。

### 5.3 更新发布

```bash
cd /opt/sub2api-pay-8080-source
git pull

cd sub2api
# 版本号递增，例如 0.1.105
SUB2API_8080_VERSION=0.1.105 \
  docker compose -p sub2api-8080 -f deploy/docker-compose.8080.yml build
SUB2API_8080_VERSION=0.1.105 \
  docker compose -p sub2api-8080 -f deploy/docker-compose.8080.yml up -d
```

镜像按版本打 tag，旧镜像不要删除，便于回滚：

```bash
docker images | grep sub2api-8080
SUB2API_8080_VERSION=0.1.104 \
  docker compose -p sub2api-8080 -f deploy/docker-compose.8080.yml up -d   # 回滚上一版
```

### 5.4 备份

```bash
# 配置与数据
tar czf /root/backup-8080-$(date +%F).tgz \
  -C /opt/sub2api-pay-8080-source/sub2api \
  deploy/docker-compose.8080.yml deploy/.env deploy/data/config.yaml deploy/data/config.docker.yaml

# 数据库
docker exec sub2api-postgres pg_dump -U sub2api -d sub2api -Fc > /root/sub2api-$(date +%F).dump
```

### 5.5 健康检查

```bash
curl -s http://127.0.0.1:8080/health          # {"status":"ok"}
curl -s -o /dev/null -w '%{http_code}\n' https://test-app.openllm.shop/
```

重点观察：

- 容器 `healthy`；
- 5xx 比例、`TOKEN_REVOKED`（渠道代理重新登录属预期）；
- monitor 轮询与 `[Pricing]` 定时任务日志无异常；
- pay 调用 8080 是否 200。

### 5.6 日志轮转

compose 已配置 `json-file` 10MB × 5。查看占用：

```bash
docker inspect sub2api-8080 --format '{{json .HostConfig.LogConfig}}'
```

---

## 6. 故障排查

| 现象 | 原因 | 处理 |
|---|---|---|
| `not a directory: Are you trying to mount a directory onto a file` | `data/config.docker.yaml` 不存在，Docker 建了同名目录 | `rmdir data/config.docker.yaml` 后重新生成文件再 `up` |
| `[ModelQuality] Get "http://127.0.0.1:18090": connection refused` | `.env` 的 `MONITOR_TARGET_API_BASE_URL` 覆盖了 config | compose 已设 `MONITOR_TARGET_API_BASE_URL=http://sub2api:18090`，`--force-recreate` |
| `dial tcp 127.0.0.1:15432: connection refused` | config.env 仍是宿主端口 | 确认 compose `DATABASE_HOST=sub2api-postgres`、`REDIS_HOST=sub2api-redis` 生效 |
| pay 调 8080 超时/401 | pay target 仍指向 `host.docker.internal:8080` 或 admin key 不一致 | 改 `SUB2API_TARGETS_JSON` 为 `http://sub2api-8080:8080`，key 与 8080 `MONITOR_TARGET_ADMIN_API_KEY` 对齐 |
| 8080 端口被占 | 残留的 source 进程 | `ss -lntp | grep :8080`，停掉旧进程后再 `up -d` |
| `unhealthy` | 容器内 `/health` 不通或启动慢 | `docker logs` 查迁移/连库；`start_period` 内可等待 30s |
| 页面请求发往错误域名 | 前端在构建期固化 | 重新构建镜像；不能用运行时环境变量修正 |
| 内嵌 token 失效（INVALID_TOKEN/TOKEN_REVOKED） | `jwt.secret` 与 18090 不一致，或跨库版本校验 | 确认两侧 secret 一致；渠道代理要求重新登录属预期，不要改 TokenVersion 校验 |

---

## 7. 回退到 source 方式

宿主机 `deploy/.env` 和 `deploy/data/config.yaml` 未被容器改动，可直接回退：

```bash
cd /opt/sub2api-pay-8080-source/sub2api
docker compose -p sub2api-8080 -f deploy/docker-compose.8080.yml down

cd /opt/sub2api-pay-8080-source
./source-main.sh start-no-build
```

同时把 pay 的 target 改回 `http://host.docker.internal:8080` 并重建容器。
回退前确认 `.env` 仍含 `SOURCE_DATABASE_PORT=15432`、`SOURCE_REDIS_PORT=6380`、`SOURCE_AUTO_*=false`。

---

## 8. 安全注意事项

1. 容器仅发布 `127.0.0.1:8080`，不暴露公网；对外统一走 Nginx。
2. 不使用 `network_mode: host`，依赖走 `sub2api-net` 内部 DNS。
3. `.env`、`config*.yaml` 含数据库密码与 admin key，不要提交仓库；迁移期间暴露过的值按切流清单轮换。
4. `jwt.secret` 两侧必须一致；轮换会让所有会话失效，需单独安排窗口。
5. 镜像来自本仓库构建，不使用第三方 `latest` 标签。

---

## 9. 相关文档

- [sub2api-8080-and-pay.DEPLOY.md](sub2api-8080-and-pay.DEPLOY.md)：source 方式部署、pay 部署与问题汇总（#12/#13 已记录本次 Docker 化问题）
- [../CUTOVER.md](../CUTOVER.md)：生产切流手册
- [../postgres-sequence-reset.md](../postgres-sequence-reset.md)：DTS 后序列修复
- [../redis-migration.md](../redis-migration.md)：Redis 迁移记录
