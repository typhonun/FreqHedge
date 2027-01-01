# FreqHedge 授权服务（license-server）

独立部署的小型服务，负责 Paddle 订阅 webhook、License 签发、激活与心跳。

## 快速开始

```bash
cd license-server
cp .env.example .env
python scripts/admin.py generate-key
# 把输出的 LS_SIGNING_PRIVATE_KEY / LS_SIGNING_PUBLIC_KEY 填入 .env
# 把 FREQHEDGE_LICENSE_PUBLIC_KEY = 输出的公钥 写入自托管后端的 backend/.env
python scripts/admin.py init-db
docker compose up -d --build
```

## Paddle 配置

1. 在 Paddle 控制台创建商品与价格（月付/年付），记录 price id。
2. Developer tools → Notifications 新建 webhook：
   - URL：`https://<你的授权服务域名>/webhooks/paddle`
   - 事件：`subscription.created/activated/updated/resumed/paused/canceled/past_due`、`transaction.completed`
   - 保存 webhook secret 到 `.env` 的 `LS_PADDLE_WEBHOOK_SECRET`。
3. 如需自动发送 license key 邮件，配置 `LS_SMTP_*`；否则用 `admin.py list` 查看 key。
4. `LS_PRICE_PLAN_MAP` 可做价格 → 套餐映射，未命中时使用 `LS_DEFAULT_PLAN`。

## 管理命令

```bash
python scripts/admin.py list
python scripts/admin.py issue --email user@example.com --plan pro --days 30
python scripts/admin.py revoke --key FH-XXXX-XXXX-XXXX-XXXX
python scripts/admin.py restore --key FH-XXXX-XXXX-XXXX-XXXX
python scripts/admin.py reset-activations --key FH-XXXX-XXXX-XXXX-XXXX
```

## 接口

- `GET /health`
- `POST /webhooks/paddle`
- `POST /activate` `{license_key, instance_id, app_version}`
- `POST /heartbeat` `{license_key, instance_id}`
- `POST /deactivate` `{license_key, instance_id}`
