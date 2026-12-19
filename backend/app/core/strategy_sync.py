# backend/app/core/strategy_sync.py
# 把仓库根目录 strategies/（唯一事实来源）同步到 freqtrade 的 user_data/strategies/。
# freqtrade 通过 --strategy-path 读取该目录；同步采用拷贝（更新才覆盖），
# 避免 symlink 在部分 Windows 权限配置下不可用。
import shutil
from pathlib import Path

from config.settings import BASE_DIR, FREQTRADE_DIR

STRATEGIES_SRC = BASE_DIR / "strategies"
STRATEGIES_DST = Path(FREQTRADE_DIR) / "user_data" / "strategies"

_SKIP_DIRS = {"__pycache__"}


def sync_strategies() -> list[str]:
    """拷贝 strategies/ → freqtrade/user_data/strategies/，返回本次变更的文件名列表。"""
    changed: list[str] = []
    if not STRATEGIES_SRC.is_dir():
        print(f"[strategy-sync] 源目录不存在，跳过同步: {STRATEGIES_SRC}")
        return changed
    STRATEGIES_DST.mkdir(parents=True, exist_ok=True)
    for src in sorted(STRATEGIES_SRC.rglob("*")):
        if not src.is_file():
            continue
        rel = src.relative_to(STRATEGIES_SRC)
        if any(part in _SKIP_DIRS for part in rel.parts):
            continue
        if rel.name == "config_template.json":
            continue  # 模板由 ConfigService 直接读 strategies/config_template.json，不进 strategies 目录
        dst = STRATEGIES_DST / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            try:
                if dst.read_bytes() == src.read_bytes():
                    continue
            except OSError:
                pass
        shutil.copy2(src, dst)
        changed.append(str(rel))
    if changed:
        print(f"[strategy-sync] 已同步 {len(changed)} 个策略文件到 {STRATEGIES_DST}: {changed}")
    return changed


def ensure_strategies_synced() -> Path:
    sync_strategies()
    return STRATEGIES_DST
