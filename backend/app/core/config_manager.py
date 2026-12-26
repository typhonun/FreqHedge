# E:\code\python_code\DcaTp\backend\app\core\config_manager.py
import json
import time
from app.db import get_conn       # ← 复用 db 的连接


class ConfigManager:
    _cache = {}
    _last_load = {}
    _bot_kv_cache = {}
    _bot_kv_cache_time = {}
    CACHE_SECONDS = 3
    # bot_kv 进程内缓存短 TTL：跨进程/重启写入后最多 2 秒可见；
    # 跨进程协调类键（锁/白名单状态/挂起标记/运行态/轮次状态）完全绕过缓存。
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

        conn = get_conn()        # ← 用 db.py 的连接
        try:
            row = conn.execute(
                """
                SELECT config_json
                FROM strategy_config
                WHERE side=?
                """,
                (side,)
            ).fetchone()
        finally:
            conn.close()

        if not row:
            return {}

        config = json.loads(row["config_json"])
        cls._cache[side] = config
        cls._last_load[side] = now
        return config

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
    # ★ 新增：bot 级 KV 持久化（用于网格状态）
    # ============================================================
    @classmethod
    def _ensure_kv_table(cls):
        conn = get_conn()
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
        conn = get_conn()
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
        try:
            val = json.loads(row["value"])
        except Exception:
            val = row["value"]
        if not skip_cache:
            cls._bot_kv_cache[key] = val
            cls._bot_kv_cache_time[key] = time.time()
        return val

    @classmethod
    def set_bot_kv(cls, key, value):
        cls._ensure_kv_table()
        conn = get_conn()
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

    @classmethod
    def delete_bot_kv_like(cls, pattern: str) -> int:
        """按 SQL LIKE 模式删除 bot_kv，并同步清理内存缓存。

        仅用于清理某个 bot/side 的运行态键，pattern 必须由固定前缀 +
        数字 bot_id + long/short 后缀组成，禁止拼接用户输入。
        """
        cls._ensure_kv_table()
        conn = get_conn()
        try:
            rows = conn.execute(
                "SELECT key FROM bot_kv WHERE key LIKE ?", (pattern,)
            ).fetchall()
            deleted = len(rows)
            if deleted:
                conn.execute("DELETE FROM bot_kv WHERE key LIKE ?", (pattern,))
                conn.commit()
            for row in rows:
                cls._bot_kv_cache.pop(row["key"], None)
                cls._bot_kv_cache_time.pop(row["key"], None)
            return deleted
        finally:
            conn.close()