# 外部活动额度：PostgreSQL 与 Compose 部署

生产数据库使用 PostgreSQL。SQLite 仍用于本地开发，迁移脚本成对维护。PRD 中的 Migration 040 在 v0.0.18（已发布 schema 35）上落成 **040_promo_events_and_credits**，接在 main 已发布的 039 之后。

## 启动

在仓库根目录：

```bash
cp .env.example docker/event.env
```

至少填写：

- `MOSSWORK_COMPANY_URL`：印在二维码上的 HTTPS 源，不含路径。
- `TURNSTILE_SITE_KEY` / `TURNSTILE_SECRET_KEY`：Cloudflare Turnstile。本地联调可设 `TURNSTILE_MOCK=1`，此时接受 `TURNSTILE_MOCK_TOKEN`（默认 `mock-ok`），不会请求 Cloudflare。
- `MOSSWORK_SMS_SECRET_ID` / `MOSSWORK_SMS_SECRET_KEY` 以及签名、模板、SdkAppId。不要把密钥写进镜像或源码。也可在管理端「活动额度」写入 secrets 表。
- `MOSSWORK_PG_PASSWORD`：替换默认口令。

然后：

```bash
docker compose --env-file docker/event.env -f docker/docker-compose.event.yml up -d --build
```

应用通过 `MOSSWORK_DATABASE_URL=postgresql://…@postgres:5432/mosswork` 连接同一 Compose 网络中的 PostgreSQL。连接池是 `psycopg_pool`，写事务使用 `BEGIN`，领券与兑换在 PostgreSQL 上对凭证行执行 `SELECT … FOR UPDATE`。

`MOSSWORK_PG_USER`、`MOSSWORK_PG_PASSWORD`、`MOSSWORK_PG_DB` 必须显式填写，Compose 不再内置默认口令。应用端口只绑定 `127.0.0.1`。公网流量走 edge（Nginx）或 tunnel（`cloudflared:2026.12.0`）。容器内的 Nginx / cloudflared 属于受信代理：设置 `TRUSTED_PROXY_CIDRS`（事件 Compose 默认包含 Docker 私网网段）后，限流读取 `CF-Connecting-IP`，否则读取最右侧的 `X-Forwarded-For`。

## Nginx 与 Cloudflare Tunnel

同一域名承载内置 H5 `/e/:qrToken` 时启用 edge profile。Nginx 把 `/` 反代到 mosswork，并加上 `Referrer-Policy: no-referrer`。

```bash
docker compose --env-file docker/event.env -f docker/docker-compose.event.yml --profile edge up -d
```

独立静态站调用公网 API 时，把该源站列入 `MOSSWORK_CORS_ORIGINS`（逗号分隔）。不要为此增加 S2S 接口。

Tunnel 使用官方 `cloudflared` 镜像，只在设置 `CLOUDFLARE_TUNNEL_TOKEN` 后启用：

```bash
docker compose --env-file docker/event.env -f docker/docker-compose.event.yml --profile tunnel up -d
```

在 Cloudflare Zero Trust 里把主机名指到 `http://mosswork:8088`，或在同时启用 edge 时指到 `http://nginx:80`。公网入口必须是 HTTPS，以便微信内打开落地页。

## 计费参数

- 并发流式上限 `MOSSWORK_CREDIT_MAX_CONCURRENT_STREAMS` 会被限制在 2–3，默认 3。计数在单个进程内，多 worker 时每个进程各自计数。
- 最低可用余额 `MOSSWORK_CREDIT_MIN_BALANCE_MICRO` 默认 50000（¥0.05）。
- 负向调账余额不足时默认拒绝。`MOSSWORK_CREDIT_ADJUST_ALLOW_PARTIAL=1` 时按实扣记账。

## 上线前确认

1. 腾讯云短信签名和模板已审核通过。
2. Turnstile 站点密钥与服务端密钥属于同一站点，且 `TURNSTILE_MOCK` 在生产为 `0`。
3. `MOSSWORK_COMPANY_URL` 与实际访问域名一致，制卡包里的 `qr_url` 抽检 3 张后作废。
4. 已为活动模型写入人民币单价；未定价模型对活动用户返回 `MODEL_PRICING_MISSING`。
5. 空库执行 PostgreSQL 040 迁移，并从已有 039 版本库升级后再抽查领券与扣费。
