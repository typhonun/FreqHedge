import json
import time
import logging
import sqlite3
from pathlib import Path

logger = logging.getLogger(__name__)

# ★ 计算 strategy.db 的绝对路径（freqtrade 子进程也能用）
# 本机 layout：仓库根/strategies/core/config_manager.py → parents[3] 为仓库根，DB 在 backend/data/。
# 容器 layout：/opt/freqtrade-src/user_data/strategies/core/config_manager.py → parents[3] 为 /，
# 原推导会把 DB 算到 /backend/data/ 而连错库。改为向上找 backend/data 标记目录，
# 找不到时优先读环境变量 FREQHEDGE_DATA_DIR（Docker/后端已有该变量），最后回退原推导。
import os as _os


def _resolve_db_file() -> Path:
    env_data = _os.environ.get("FREQHEDGE_DATA_DIR")
    if env_data:
        return Path(env_data) / "strategy.db"
    here = Path(__file__).resolve()
    for parent in here.parents:
        cand = parent / "backend" / "data"
        if cand.is_dir():
            return cand / "strategy.db"
    return here.parents[3] / "backend" / "data" / "strategy.db"


DB_FILE = _resolve_db_file()


def _get_conn():
    """
    独立连接，不依赖 backend 的 app.db。
    先尝试复用 backend.app.db.get_conn（同进程后端场景），
    失败则自己 sqlite3.connect。
    """
    # 1) 后端进程里：优先复用 backend 的连接（row_factory 已设好）
    try:
        from app.db import get_conn as _backend_get_conn
        return _backend_get_conn()
    except Exception:
        pass

    # 2) freqtrade 子进程：自己连
    conn = sqlite3.connect(str(DB_FILE), timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.Error:
        pass
    return conn


class ConfigManager:
    _cache = {}
    _last_load = {}
    _bot_kv_cache = {}
    _bot_kv_cache_time = {}
    CACHE_SECONDS = 3
    # 策略进程与后端进程共享 bot_kv：普通键短 TTL，跨进程协调键完全绕过缓存。
    BOT_KV_CACHE_SECONDS = 2.0
    _BOT_KV_SKIP_CACHE_PREFIXES = (
        "grid_prefetch_range_",
        "combo_exit_reason_",
        "hedge_exit_reason_",
        "hedge_pair_round_",
        "hedge_portfolio_round_",
        "hedge_pair_lock_",
        "hedge_group_lock_",
        "hedge_group_whitelist_",
        "hedge_group_scan_lock_",
        "hedge_group_exposure_",
        "hedge_pair_bounds_",
        "hedge_entry_ready_",
        "hedge_pair_naked_",
        "hedge_swap_meta_",
        "grid_whitelist_scan_lock_",
        "grid_whitelist_state_",
        "grid_whitelist_pending_",
        "hedge_pending_switch_",
        "grid_runtime_state_",
        "grid_runtime_lower_",
        "grid_runtime_upper_",
        "grid_runtime_signature_",
        "risk_round_",
    )

    @classmethod
    def _skip_bot_kv_cache(cls, key) -> bool:
        return isinstance(key, str) and key.startswith(cls._BOT_KV_SKIP_CACHE_PREFIXES)

    @classmethod
    def get(cls, side):
        now = time.time()

        if (
            side in cls._cache
            and now - cls._last_load.get(side, 0) < cls.CACHE_SECONDS
        ):
            return cls._cache[side]

        try:
            conn = _get_conn()
            try:
                row = conn.execute(
                    "SELECT config_json FROM strategy_config WHERE side=?",
                    (side,)
                ).fetchone()
            finally:
                conn.close()

            if row:
                raw = row["config_json"] if hasattr(row, "keys") else row[0]
                config = json.loads(raw)
                cls._cache[side] = config
                cls._last_load[side] = now
                return config
        except Exception as e:
            logger.error(f"load strategy config error: {e}")

        return {}

    @classmethod
    def force_reload(cls, side=None):
        if side:
            cls._cache.pop(side, None)
            cls._last_load.pop(side, None)
        else:
            cls._cache.clear()
            cls._last_load.clear()
        cls._bot_kv_cache.clear()
        cls._bot_kv_cache_time.clear()

    # ============================================================
    # bot 级 KV 持久化（用于网格状态）
    # ============================================================
    _kv_table_ready = False

    @classmethod
    def _ensure_kv_table(cls):
        # CREATE TABLE + commit 只需每进程一次：原实现每次 get/set 都执行，
        # skip-cache 键（白名单/对冲协调键）在回测热路径会被调用数十万次。
        if cls._kv_table_ready:
            return
        conn = _get_conn()
        try:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS bot_kv (
                    key   TEXT PRIMARY KEY,
                    value TEXT
                )
            """)
            conn.commit()
        finally:
            conn.close()
        cls._kv_table_ready = True

    @classmethod
    def get_bot_kv(cls, key, default=None):
        skip_cache = cls._skip_bot_kv_cache(key)
        if not skip_cache and key in cls._bot_kv_cache:
            cached_at = cls._bot_kv_cache_time.get(key, 0)
            if time.time() - cached_at < cls.BOT_KV_CACHE_SECONDS:
                return cls._bot_kv_cache[key]
            cls._bot_kv_cache.pop(key, None)
            cls._bot_kv_cache_time.pop(key, None)

        cls._ensure_kv_table()
        conn = _get_conn()
        try:
            row = conn.execute(
                "SELECT value FROM bot_kv WHERE key=?", (key,)
            ).fetchone()
        finally:
            conn.close()

        if row is None:
            cls._bot_kv_cache.pop(key, None)
            cls._bot_kv_cache_time.pop(key, None)
            return default
        raw = row["value"] if hasattr(row, "keys") else row[0]
        try:
            val = json.loads(raw)
        except Exception:
            val = raw
        if not skip_cache:
            cls._bot_kv_cache[key] = val
            cls._bot_kv_cache_time[key] = time.time()
        return val

    @classmethod
    def set_bot_kv(cls, key, value):
        cls._ensure_kv_table()
        conn = _get_conn()
        try:
            conn.execute(
                "INSERT INTO bot_kv(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value))
            )
            conn.commit()
        finally:
            conn.close()
        if cls._skip_bot_kv_cache(key):
            cls._bot_kv_cache.pop(key, None)
            cls._bot_kv_cache_time.pop(key, None)
        else:
            cls._bot_kv_cache[key] = value
            cls._bot_kv_cache_time[key] = time.time()