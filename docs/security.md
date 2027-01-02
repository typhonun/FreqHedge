# 安全与部署

面向 Linux 服务器的部署细节与安全建议。

## 通用准备

- **机器要求**：2C4G 起步（回测/数据下载吃内存与磁盘，建议至少 20G 可用空间）；能访问 GitHub 与 PyPI（构建时浅克隆上游 freqtrade 并装 editable）。
- **防火墙/安全组**：只放行你需要的一个对外端口（默认前端 `8080`）；**后端 9000 与各 bot 的 freqtrade RPC 端口段 8100–8900 不要对外开放**，它们只在容器/宿主机内网使用。
- **必须固定的密钥**（`.env.example` 为模板；默认生产模式下缺失或非法会直接拒绝启动）：
  - `FREQHEDGE_SECRET_KEY`（≥32 字符）、`FREQHEDGE_ENCRYPTION_KEY`（Fernet 32 字节 urlsafe-base64）
  - `FREQHEDGE_SERVICE_TOKEN`、`FREQHEDGE_RPC_PASSWORD`、`FREQHEDGE_RPC_JWT_SECRET`、`FREQHEDGE_RPC_WS_TOKEN`（后三者 ≥32 字符）
  - 可执行 `python backend/scripts/ensure_env_secrets.py backend/.env` 自动补齐缺失/留空项；实例配置若因口令漂移返回 401，健康监控会自动重建配置并重启恢复
  - 仅本地开发可设 `FREQHEDGE_ENV=development`（或 `FREQHEDGE_DEMO_MODE=true`）允许随机回退

## Docker 部署要点

- 构建：`docker/Dockerfile` 浅克隆钉死版 freqtrade（`freqtrade_version.txt`）→ `git apply patches/freqtrade-core.patch` → 同一 venv 内先装 `backend/requirements.txt -c constraints.txt` 再装 editable freqtrade → `pip check`；前端 `pnpm build` 后由 nginx 镜像托管。
- 拓扑：`web`（nginx:80，映射宿主机 `${WEB_PORT:-8080}`）托管前端静态产物，按后端路由前缀反代到 `backend:9000`；`backend` 只在 compose 网络内暴露 9000。
- 数据：命名卷 `backend-data`（`backend/data`）与 `freqtrade-user-data`（`freqtrade/user_data`）。**镜像重建与容器重建不丢数据**；不要对这两个卷执行 `down -v`。
- 升级：`git pull` 后 `docker compose up -d --build`；仅改 `.env` 变量时 `docker compose up -d` 即可。

## 服务器部署须知

- **绑内网/VPN**：默认只把 `web` 的 8080 映射到宿主机；若服务器有公网 IP，请在安全组里只允许你的固定 IP 或 VPN 网段访问该端口，不要对全网开放——登录页虽有 JWT，但无 HTTPS 的明文会裸奔 token。
- **反代 + HTTPS**：在 `web` 之前再套一层宿主机 nginx/Caddy 做 TLS 终止，证书用 Let's Encrypt/Certbot；`backend/.env` 中的 `FREQHEDGE_FRONTEND_URL`、`FREQHEDGE_CORS_ORIGINS` 同步改为你的 HTTPS 域名。
- **端口段避让**：后端 bot 实例端口走 `FREQHEDGE_PORT_START`–`FREQHEDGE_PORT_END`（默认 8100–8900，每 bot 占 2 个）。宿主机若有同段占用，改 `.env` 后重启；Docker 下该段只在容器网络内。
- **先 dry_run 验证**：新服务器上建 bot 后先开 `dry_run` 跑一轮回测与小额模拟盘，确认数据下载、RPC、事件上报链路通畅，再切真实账户。真实 API 密钥经页面加密落库（本地主机保留 `.env` 的 `FREQHEDGE_ENCRYPTION_KEY` 固定值，换机迁移时一并迁移）。

## 用户侧鉴权

- **JWT Bearer 认证**：登录后签发 HS256 JWT，载荷包含用户 `sub`、邮箱与 `exp`（默认 7 天）；后端统一校验签名、过期时间和用户启用状态，失败统一返回 401；
- **前端令牌管理**：Axios 拦截器自动注入 `Authorization: Bearer <token>`，收到 401 时清理本地令牌并跳转登录页；
- **密码安全**：密码使用 Passlib 的 PBKDF2-SHA256 哈希存储，不保存明文；
- **登录限速**：按 `IP + 邮箱` 统计失败次数，默认 5 次失败后锁定 5 分钟，成功登录后清零；
- **找回与验证**：忘记密码接口不泄露邮箱是否存在；重置令牌随机生成、30 分钟过期且一次性消费；支持邮箱验证与重新发送验证邮件（未配置 SMTP 时在开发模式下降级为本地回显）；
- **启动即校验密钥**：`FREQHEDGE_SECRET_KEY` 必须由环境变量或 `backend/.env` 提供，未设置时后端拒绝启动；默认生产模式还会强制校验 `FREQHEDGE_RPC_PASSWORD` / `FREQHEDGE_RPC_JWT_SECRET` / `FREQHEDGE_RPC_WS_TOKEN` / `FREQHEDGE_SERVICE_TOKEN` / `FREQHEDGE_ENCRYPTION_KEY`，缺失或非法直接拒绝启动；本地开发可设 `FREQHEDGE_ENV=development`（或 `FREQHEDGE_DEMO_MODE=true`）允许随机回退；CORS 使用显式白名单而不是通配符。

## 服务间鉴权与密钥保护

- **策略回调白名单**：策略进程没有用户登录态，反向调用后端时携带 `X-Service-Token`，使用常量时间比较；该密钥只在扫描区间预取、方向风控、图表事件、动态白名单扫描等白名单端点上被认可，其余接口仍然只认用户 JWT；
- **Freqtrade RPC 密钥**：每个实例的 `jwt_secret_key`、`ws_token` 与 RPC 口令在生产模式由固定环境变量提供（JWT/WS 长度不低于 32 字符）；若存量实例配置出现凭据漂移（HTTP 401），健康监控会按数据库记录与当前运行期密钥自动重建配置并重启该方向实例（带冷却时间）；
- **交易所密钥加密**：`apiSecret` / `passphrase` 使用 Fernet 对称加密后以 `enc:v1:` 前缀落库，生成配置时再解密；接口回吐一律脱敏；生产模式强制要求配置 `FREQHEDGE_ENCRYPTION_KEY`，未配置仅允许在本地开发模式运行；
- **部署隔离**：Docker 部署只对外暴露 Web 端口，后端 9000 与各 bot 的 RPC 端口段 8100–8900 仅在 Compose 网络内可达。

## 验收清单

- [ ] Linux 空机按流程 15 分钟内跑通 登录 → 建 bot → 一次 dry_run 回测（Docker / 裸机任一）
- [ ] `docker compose restart backend`（或重建容器）后，已保存的 bot 配置、用户、历史回测/交易记录不丢失
- [ ] 对外仅 web 端口可达；`curl http://127.0.0.1:9000/` 从宿主机无法直达后端（Docker 方式）
- [ ] 改一行后端展示文案并 `git pull` + rebuild 后，页面生效；未 rebuild 时确认仍是旧版本

## 订阅与授权（可选，默认关闭）

自托管实例**默认不启用门控**（`FREQHEDGE_LICENSE_ENFORCE=false`，前端也不显示订阅入口），全部功能可用。仅在部署云版、需要授权控制时才显式启用；该层为守约型（honor-based），不是 DRM。详见仓库 `NOTICE.md` 与 `docker/DEPLOY.md`。
