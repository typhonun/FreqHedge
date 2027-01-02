# 快速开始

FreqHedge 既可在本机开发运行，也可部署到 Linux 服务器。**服务器部署推荐 Docker**；已有 Python 环境管理体系时，Linux 裸机方式可作备选。

| 方式 | 适用场景 | 入口 |
| --- | --- | --- |
| **Docker（推荐）** | 服务器长期运行 | `docker compose up -d --build` |
| Windows 本机开发 | 开发与调试 | `install.ps1` + `pnpm dev` |
| Linux 裸机 | 已有 venv 体系 / 需在宿主机直接调试 | `install.sh` |

## Docker 部署（推荐）

前置：Linux 主机已装 Docker Engine + Compose v2。

```bash
git clone --depth 1 https://github.com/typhonun/FreqHedge.git
cd FreqHedge

cp .env.example backend/.env
# 补齐/固定全部运行期机密（缺失或留空项会生成固定随机值）
python backend/scripts/ensure_env_secrets.py backend/.env
# 生产模式必填：FREQHEDGE_SECRET_KEY / FREQHEDGE_ENCRYPTION_KEY /
# FREQHEDGE_SERVICE_TOKEN / FREQHEDGE_RPC_PASSWORD /
# FREQHEDGE_RPC_JWT_SECRET / FREQHEDGE_RPC_WS_TOKEN（后三者 ≥32 字符）

docker compose up -d --build
```

浏览器访问 `http://<服务器IP>:8080`（可在 `.env` 中用 `WEB_PORT` 覆盖）。

- 构建阶段浅克隆钉死版上游 Freqtrade（见 `freqtrade_version.txt`）→ 应用 `patches/freqtrade-core.patch` → 安装 `backend/requirements.txt -c backend/constraints.txt` → editable 安装 Freqtrade；
- 运行数据保存在命名卷（`backend-data`、`freqtrade-user-data`）中，镜像重建不丢配置与历史；
- 代码更新不会自动同步：`git pull` 后需重新 `docker compose up -d --build`；
- 仅 Web 端口对外暴露；反代 + HTTPS、内网/VPN、端口避让、先 `dry_run` 等完整部署说明见 [安全与部署](security.md)。

## 本机开发

### 前置

- [Python 3.12.x](https://www.python.org/downloads/)（支持 3.11–3.12，安装时勾选 `Add Python to PATH`）
- [Node.js 20 LTS](https://nodejs.org/)（支持 18+）与 [pnpm 10](https://pnpm.io/installation)
- [Git](https://git-scm.com/)

### 安装项目依赖

FreqHedge 运行在本地打过 patch 的 Freqtrade 之上（双向持仓、回测日志/进度、配置编码修复等）。上游源码不随仓库分发，需单独克隆、checkout 钉死版本、应用 `patches/` 后再 editable 安装：

```powershell
git clone --depth 1 https://github.com/typhonun/FreqHedge
cd FreqHedge

# 一键安装：浅克隆上游 freqtrade → 打 patches → 建 venv 并装依赖 → 生成 backend/.env
powershell -ExecutionPolicy Bypass -File .\install.ps1

# 安装脚本已自动生成固定运行期机密；请在 backend/.env 中确认：
#   FREQHEDGE_FREQTRADE_DIR=<指向 .\freqtrade-src 的绝对路径>
notepad backend\.env
```

> **说明**
>
> - 脚本会处理钉死版本 `2026.5.1`、已打 patch 检测、venv + editable 安装和前端 `pnpm install`，重复执行是安全的；
> - 不要在仓库内创建名为 `freqtrade` 的 junction/symlink——该目录已存在（仅含 `requirements.txt`），请用 `FREQHEDGE_FREQTRADE_DIR` 指向单独的 `freqtrade-src` 绝对路径；
> - 手动等价步骤：`git clone --depth 1 --branch 2026.5.1 https://github.com/freqtrade/freqtrade.git freqtrade-src` → 在 checkout 内 `git apply patches\freqtrade-core.patch` → `py -3.12 -m venv venv` 并激活 → `pip install -r backend\requirements.txt -c backend\constraints.txt && pip install -e .\freqtrade-src` → 复制 `.env.example` 为 `backend/.env`，执行 `python backend/scripts/ensure_env_secrets.py backend/.env` 并设置 `FREQHEDGE_FREQTRADE_DIR` → `cd frontend; pnpm install`。

策略源码位于仓库根目录 `strategies/`（唯一事实来源）。后端会在启动、生成配置和启动 bot 前自动复制到 `<FREQTRADE_DIR>/user_data/strategies/`；修改策略请只改 `strategies/` 下的文件。

### 启动服务

后端和前端分别使用两个终端窗口。

```powershell
# 终端 1：后端（仓库根目录）
venv\Scripts\activate
cd backend
python -m uvicorn app.main:app --reload --port 9000

# 终端 2：前端
cd frontend
pnpm dev
```

打开浏览器访问 http://localhost:5173 即可进入 FreqHedge 控制台。

## Linux 裸机部署（备选）

```bash
git clone --depth 1 https://github.com/typhonun/FreqHedge.git
cd FreqHedge
bash install.sh        # 浅克隆钉死版 Freqtrade → 打 patch → venv + 依赖 → 生成 backend/.env
# 编辑 backend/.env：填写 FREQHEDGE_SECRET_KEY，并确认 FREQHEDGE_FREQTRADE_DIR 为绝对路径
cd backend && ../venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 9000
cd ../frontend && pnpm build   # dist/ 交给宿主机 nginx 托管，并按后端路由前缀反代（参考 docker/nginx.conf）
```

无特殊需求时请优先使用 Docker。

## 下一步

- 了解功能：[功能总览](features.md)
- 了解部署安全：[安全与部署](security.md)
