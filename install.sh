#!/usr/bin/env bash
# FreqHedge 一键安装前置步骤（Linux，与 install.ps1 等价）
# 做四件事：浅克隆上游 freqtrade → 应用 patches → 建 venv 并装依赖 → 生成 backend/.env（若不存在）。
# 用法（在本脚本所在仓库根目录执行）：
#   bash install.sh
# 可选参数：
#   --python CMD      指定 python 命令（默认 python3，须为 3.11–3.12）
#   --skip-frontend   跳过前端 pnpm install
#   --force-env       覆盖已有 backend/.env（默认不覆盖，避免冲掉已填密钥）
set -euo pipefail

PYTHON="python3"
SKIP_FRONTEND=0
FORCE_ENV=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --python) PYTHON="$2"; shift 2 ;;
    --skip-frontend) SKIP_FRONTEND=1; shift ;;
    --force-env) FORCE_ENV=1; shift ;;
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
    *) echo "未知参数: $1" >&2; exit 2 ;;
  esac
done

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

# gawk 兼容：版本提取失败时回退到钉死默认值
# 版本提取时剥 \r：Windows checkout 可能把钉子文件转成 CRLF，尾随回车会污染分支名
VERSION="$(tr -d '\r' < freqtrade_version.txt | grep -E '^[0-9]{4}\.' | head -1 || true)"
VERSION="${VERSION:-2026.5.1}"
FT_DIR="$ROOT/freqtrade-src"

# 1) 上游 freqtrade（钉死版本见 freqtrade_version.txt）
if [[ -d "$FT_DIR/.git" ]]; then
  echo "[1/4] freqtrade-src 已存在，检查状态 ..."
  git -C "$FT_DIR" status --porcelain >/dev/null
else
  echo "[1/4] 浅克隆上游 freqtrade $VERSION 到 freqtrade-src ..."
  git clone --depth 1 --branch "$VERSION" https://github.com/freqtrade/freqtrade.git "$FT_DIR" \
    || { echo "克隆 freqtrade 失败，请检查网络后删除 freqtrade-src 重跑。" >&2; exit 1; }
fi

# 2) 应用补丁（已应用过则跳过：先 --reverse --check 探测；先把补丁规范化为 LF-only 临时文件）
echo "[2/4] 应用 FreqHedge 补丁 ..."
PATCH_TMP="$(mktemp)"
trap 'rm -f "$PATCH_TMP"' EXIT
# CRLF→LF：本地仓库的 patch 可能被 core.autocrlf 转成 CRLF，与上游 LF 源码对不上
tr -d '\r' < patches/freqtrade-core.patch > "$PATCH_TMP"
if git -C "$FT_DIR" apply --reverse --check "$PATCH_TMP" 2>/dev/null; then
  echo "  补丁已应用，跳过。"
else
  if ! git -C "$FT_DIR" apply --check "$PATCH_TMP"; then
    echo "补丁 --check 失败：freqtrade-src 不是干净的 $VERSION 基线（或补丁上下文不匹配）。" >&2
    echo "请删除 $FT_DIR 后重跑；仍失败请把 git 输出贴出协助定位。" >&2
    exit 1
  fi
  git -C "$FT_DIR" apply "$PATCH_TMP" || { echo "补丁应用失败。" >&2; exit 1; }
  echo "  补丁应用成功。"
fi

# 3) 虚拟环境 + 依赖（先 requirements+constraints，再 editable freqtrade，避免解析漂移）
echo "[3/4] 创建 venv 并安装依赖 ..."
PY="$ROOT/venv/bin/python"
if [[ ! -x "$PY" ]]; then
  "$PYTHON" -m venv venv
fi
"$PY" -m pip install --upgrade pip
"$PY" -m pip install -r backend/requirements.txt -c backend/constraints.txt
"$PY" -m pip install -e "$FT_DIR"
if [[ "$SKIP_FRONTEND" -eq 0 ]]; then
  echo "  安装前端依赖 (pnpm install) ..."
  (cd frontend && pnpm install)
fi

# 4) backend/.env（不存在才复制模板；存在则不动，避免覆盖已有密钥）
#    随后自动补齐缺失/留空的固定运行期机密，保证生产模式可直接启动且重启不漂移。
echo "[4/4] 准备 backend/.env ..."
if [[ -f backend/.env && "$FORCE_ENV" -eq 0 ]]; then
  echo "  backend/.env 已存在，跳过模板覆盖（加 --force-env 可覆盖模板）。"
else
  cp .env.example backend/.env
  echo "  已生成 backend/.env。"
fi
"$PY" backend/scripts/ensure_env_secrets.py backend/.env
echo "  请确认 backend/.env 中 FREQHEDGE_FREQTRADE_DIR 指向 $FT_DIR（绝对路径）。"

echo ""
echo "完成。启动后端：cd backend && ../venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 9000"
echo "启动前端：cd frontend && pnpm dev"
