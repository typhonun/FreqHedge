# FreqHedge 部署镜像（后端 + freqtrade 同 venv）
# 构建： docker build -f docker/Dockerfile -t freqhedge:latest .
# 说明：代码与依赖在构建阶段打入镜像；运行数据（data/user_data 日志与回测结果）
#       由 docker-compose 以命名卷外挂，容器重建不丢数据（见 docker-compose.yml）。

# ============ 阶段 1：浅克隆上游 freqtrade 并打补丁（等价于 install.ps1 的前两步）============
FROM python:3.12-slim AS freqtrade-src

RUN apt-get update && apt-get install -y --no-install-recommends \
        git curl build-essential libssl-dev libffi-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /build
# 版本钉子从 freqtrade_version.txt 读取（构建时需把该文件 COPY 进来，见下）
COPY freqtrade_version.txt /build/freqtrade_version.txt
COPY patches/ /build/patches/
RUN VERSION=$(tr -d '\r' < /build/freqtrade_version.txt | grep -E '^[0-9]{4}\.' | head -1); \
    VERSION=${VERSION:-2026.5.1}; \
    echo "freqtrade version: $VERSION"; \
    git clone --depth 1 --branch "$VERSION" https://github.com/freqtrade/freqtrade.git /build/freqtrade-src \
    && cd /build/freqtrade-src \
    && git apply --check /build/patches/freqtrade-core.patch \
    && git apply /build/patches/freqtrade-core.patch \
    && echo "patch applied OK"

# ============ 阶段 2：前端构建 + nginx 托管镜像（web 服务直接构建此 target）============
# Node 22 LTS：pnpm-lock 中的少数包要求 >=22.18；pnpm 钉 10.x 与本地/CI 一致，
# 避开 pnpm 11+ 忽略 package.json pnpm.* 批准清单导致的 ERR_PNPM_IGNORED_BUILDS。
FROM node:22-slim AS frontend-build

WORKDIR /src
COPY frontend/package.json frontend/pnpm-lock.yaml frontend/pnpm-workspace.yaml ./
RUN corepack enable && corepack prepare pnpm@10 --activate && pnpm install --frozen-lockfile
COPY frontend/ ./
RUN pnpm build

FROM nginx:1.27-alpine AS frontend
COPY docker/nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=frontend-build /src/dist /usr/share/nginx/html
EXPOSE 80

# ============ 阶段 3：运行时镜像 ============
FROM python:3.12-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    FREQHEDGE_FREQTRADE_DIR=/opt/freqtrade-src \
    FREQHEDGE_DATA_DIR=/app/backend/data \
    FREQHEDGE_STRATEGIES_DIR=/app/strategies

# freqtrade 运行时依赖（编译型轮子之外仍需的系统库）
# iproute2 + lsof：ProcessService.get_port_pids 需要在容器内按端口查 PID
# （停止/重启 bot 依赖它；缺了会静默失效）。没有时仍有 /proc 纯 Python 兜底。
RUN apt-get update && apt-get install -y --no-install-recommends \
        curl ca-certificates libssl3 libffi8 iproute2 lsof \
    && rm -rf /var/lib/apt/lists/*

# 代码：后端 + 策略（唯一事实来源）+ 模板
WORKDIR /app
COPY backend/ ./backend/
COPY strategies/ ./strategies/

# freqtrade 源码（已打补丁）进 /opt/freqtrade-src
COPY --from=freqtrade-src /build/freqtrade-src /opt/freqtrade-src

# venv 置于 FREQHEDGE_FREQTRADE_DIR 父级（backtest_config 的 Linux 候选路径之一）
# 实际优先命中：/opt/venv/bin/freqtrade
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --upgrade pip \
    && /opt/venv/bin/pip install -r backend/requirements.txt -c backend/constraints.txt \
    && /opt/venv/bin/pip install -e /opt/freqtrade-src \
    && /opt/venv/bin/pip check

# 前端静态产物不进后端镜像（由 web 服务的 frontend target 独立托管），此处不复制

# 运行数据目录（volume 挂载点，首次启动由后端自动建库/同步策略）
# 构建时即把全量策略（含 core/ 子包）预置进 user_data/strategies：
# named volume 首次挂载为空卷时 Docker 会自动以镜像内容填充，杜绝 core 包缺失导致的
# ModuleNotFoundError("No module named 'core'")（实测：仅顶层文件同步时基类秒退）。
COPY strategies/ /opt/freqtrade-src/user_data/strategies/
RUN mkdir -p /app/backend/data /opt/freqtrade-src/user_data/bots \
             /opt/freqtrade-src/user_data/data /opt/freqtrade-src/user_data/backtest_results \
             /opt/freqtrade-src/user_data/logs \
    && rm -f /opt/freqtrade-src/user_data/strategies/config_template.json

EXPOSE 9000

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD curl -sf http://127.0.0.1:9000/ || exit 1

CMD ["/opt/venv/bin/python", "-m", "uvicorn", "app.main:app", \
     "--app-dir", "/app/backend", "--host", "0.0.0.0", "--port", "9000"]
