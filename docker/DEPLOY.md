# FreqHedge 服务器部署

面向 Linux 服务器（Debian/Ubuntu 系验证）。两种方式二选一，**Docker 方式优先**（不污染宿主机环境、升级换镜像即可）；裸机方式与 `install.ps1`（Windows）流程等价，适合已有 venv 体系的机器。

## 通用准备

- 机器要求：2C4G 起步（回测/数据下载吃内存与磁盘，建议至少 20G 可用空间）；能访问 GitHub 与 PyPI（构建时浅克隆上游 freqtrade 并装 editable）。
- 防火墙/安全组：只放行你需要的一个对外端口（默认前端 `8080`，见下）；**后端 9000 与各 bot 的 freqtrade RPC 端口段 8100–8900 不要对外开放**，它们只在容器/宿主机内网使用。
- 必须固定的密钥（`.env.example` 为模板；默认生产模式下缺失或非法会直接拒绝启动）：
  - `FREQHEDGE_SECRET_KEY`（≥32 字符）、`FREQHEDGE_ENCRYPTION_KEY`（Fernet 32 字节 urlsafe-base64）
  - `FREQHEDGE_SERVICE_TOKEN`、`FREQHEDGE_RPC_PASSWORD`、`FREQHEDGE_RPC_JWT_SECRET`、`FREQHEDGE_RPC_WS_TOKEN`（后三者 ≥32 字符）
  - 可执行 `python backend/scripts/ensure_env_secrets.py backend/.env` 自动补齐缺失/留空项；实例配置若因口令漂移返回 401，健康监控会自动重建配置并重启恢复
  - 仅本地开发可设 `FREQHEDGE_ENV=development`（或 `FREQHEDGE_DEMO_MODE=true`）允许随机回退

## 方式 A：Docker（推荐）

```bash
git clone --depth 1 https://github.com/typhonun/FreqHedge.git
cd FreqHedge

cp .env.example backend/.env
# 自动生成缺失/留空的固定运行期机密（也可手动编辑 backend/.env）
python backend/scripts/ensure_env_secrets.py backend/.env

docker compose up -d --build
```

- 构建阶段（`docker/Dockerfile`）：浅克隆钉死版 freqtrade（`freqtrade_version.txt`）→ `git apply patches/freqtrade-core.patch` → 同一 venv 内先装 `backend/requirements.txt -c constraints.txt` 再装 editable freqtrade → `pip check`；前端 `pnpm build` 后由 nginx 镜像托管。
- 运行拓扑：`web`（nginx:80，映射宿主机 `${WEB_PORT:-8080}`）托管前端静态产物，前端全部走相对路径：按后端路由前缀（`auth|bots|position|chart|logs|exchange|combo`）正则反代到 `backend:9000`（路径原样转发，不剥前缀），带 `/api` 前缀的风险/扫描路由（`/api/risk`、`/api/scanner`）另设 `/api/` 块原样转发；`backend` 只在 compose 网络内暴露 9000。
- 数据持久化：命名卷 `backend-data`（`backend/data`，含主库与回测数据）与 `freqtrade-user-data`（`freqtrade/user_data`，含各 bot 配置/交易库/日志/回测结果）。**镜像重建与容器重建不丢数据**；注意不要对这两个卷执行 `down -v`。
- 升级代码：`git pull` 后重新 `docker compose up -d --build`。改业务代码不会自动同步——镜像内置代码，改完必须 rebuild 后容器才生效（前端同理）。仅改 `.env`（变量类）时 `docker compose up -d` 重启容器即可，不必 rebuild。
- 查日志：`docker compose logs -f backend` / `docker compose logs -f web`。

## 方式 B：裸机（Linux）

```bash
git clone --depth 1 https://github.com/typhonun/FreqHedge.git
cd FreqHedge
bash install.sh        # 浅克隆 freqtrade → 打 patch → venv + 依赖 → 生成 backend/.env
# 编辑 backend/.env 并确认 FREQHEDGE_FREQTRADE_DIR 为绝对路径（指向 freqtrade-src）
cd backend && ../venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 9000 &
cd ../frontend && pnpm build   # 产物 dist/ 交给宿主机 nginx 托管，并按后端路由前缀反代（配置参考 docker/nginx.conf）
```

- `install.sh` 与 `install.ps1` 逻辑一致：补丁先规范化为 LF、已应用自动跳过、依赖顺序为“constraints 锁定后再 editable freqtrade”、`.env` 已存在不覆盖（`--force-env` 强制）。路径全部由环境变量驱动（`FREQHEDGE_FREQTRADE_DIR` 等），不依赖盘符/PowerShell。
- 前端静态托管：用宿主机 nginx 托管 `frontend/dist` 并按同样规则反代到 `127.0.0.1:9000`——按后端路由前缀（`auth|bots|position|chart|logs|exchange|combo`）正则匹配后原样转发（不剥前缀），`/api/` 前缀亦原样转发（配置示例见 `docker/nginx.conf`，把 `backend:9000` 换成 `127.0.0.1:9000` 即可）。
- 后端进程保活：建议用 systemd unit 或 `nohup` 包裹；裸机方式下代码变更需 `git pull` + 重启后端进程（前端需重新 `pnpm build`）。

## 服务器部署须知

- **绑内网/VPN**：默认只把 `web` 的 8080 映射到宿主机；若服务器有公网 IP，请在安全组里只允许你的固定 IP 或 VPN 网段访问该端口，不要对全网开放——登录页虽有 JWT，但无 HTTPS 的明文会裸奔 token。
- **反代 + HTTPS**：在 `web` 之前再套一层宿主机 nginx/Caddy 做 TLS 终止，证书用 Let's Encrypt/Certbot；`backend/.env` 中的 `FREQHEDGE_FRONTEND_URL`、`FREQHEDGE_CORS_ORIGINS` 同步改为你的 HTTPS 域名。同源部署（前端经 nginx 同源调 `/api`）下 CORS 实际不触发，但邮件链接等仍需正确域名。
- **端口段避让**：后端 bot 实例端口走 `FREQHEDGE_PORT_START`–`FREQHEDGE_PORT_END`（默认 8100–8900，每 bot 占 2 个）。宿主机若有同段占用，改 `.env` 中的 `FREQHEDGE_PORT_START/END` 并重启；Docker 下该段只在容器网络内，无宿主机冲突问题。
- **先 dry_run 验证**：新服务器上建 bot 后先开 `dry_run` 跑一轮回测与小额模拟盘，确认数据下载、RPC、事件上报链路通畅，再切真实账户。真实 API 密钥经页面加密落库（本地主机保留 `.env` 的 `FREQHEDGE_ENCRYPTION_KEY` 固定值，换机迁移时一并迁移）。

## 验收清单

- [ ] Linux 空机按本文 15 分钟内跑通 登录 → 建 bot → 一次 dry_run 回测（两种方式任一）
- [ ] `docker compose restart backend`（或重建容器）后，已保存的 bot 配置、用户、历史回测/交易记录不丢失
- [ ] 对外仅 web 端口可达；`curl http://127.0.0.1:9000/` 从宿主机无法直达后端（Docker 方式）
- [ ] 改一行后端展示文案并 `git pull` + rebuild 后，页面生效；未 rebuild 时确认仍是旧版本（验证“内置代码需 rebuild”的预期）

## 订阅与授权（License）

自托管实例默认按**免费档**运行（1 个机器人 / 1 个交易所账户 / 1 个并发回测，高级功能未解锁）。订阅后输入 License Key 激活即可解锁配额与高级功能（多因子选币、网格多空对冲、组合级风控、回测报告导出）。

1. 在 `license-server/` 按 `license-server/README.md` 部署授权服务并生成密钥对；
2. 在自托管实例的 `backend/.env` 中设置：
   - `FREQHEDGE_LICENSE_SERVER_URL=https://<授权服务域名>`
   - `FREQHEDGE_LICENSE_PUBLIC_KEY=<license-server 生成的公钥>`
3. 登录 FreqHedge → 设置 → 订阅，粘贴 License Key 并点击“激活”。
4. 激活后后端每 6 小时自动心跳续签；断网时宽限 7 天内功能正常，超过宽限期进入只读模式（不影响已运行 bot，仅禁止新建/启动/回测/扫描/导出）。
5. 常见报错：
   - `ACTIVATION_LIMIT`（409）：该 License 已绑定其他实例，需在授权服务执行 `python scripts/admin.py reset-activations --key <key>` 重置；
   - `REVOKED` / `EXPIRED`：订阅被吊销或到期，续费后重新激活；
   - `TOKEN_INVALID`：公钥与授权服务私钥不匹配，检查 `FREQHEDGE_LICENSE_PUBLIC_KEY`；
   - 无法连接授权服务：检查 `FREQHEDGE_LICENSE_SERVER_URL` 与网络。
6. 自托管默认 `FREQHEDGE_LICENSE_ENFORCE=false`（不启用门控，前端也不显示订阅入口，功能完整）。仅在部署云版、需要授权控制时显式置 `true`。
