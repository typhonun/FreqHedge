"""bot_kv 缓存 TTL/跨进程绕过、配置原子写入、生成失败回滚 DB 测试。"""
import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest

from app.core import config_manager as backend_cm
from app.services import bot_manager, config_service
from app.services.bot_manager import BotManager
from app.services.config_service import ConfigService

ROOT = Path(__file__).resolve().parent.parent


def _sqlite_get_conn(db_path):
    def _get_conn():
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        return conn

    return _get_conn


def _external_kv_set(db_path, key, value):
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT INTO bot_kv(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value)),
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def backend_kv(monkeypatch, tmp_path):
    db_path = tmp_path / "strategy.db"
    monkeypatch.setattr(backend_cm, "get_conn", _sqlite_get_conn(db_path))
    backend_cm.ConfigManager._bot_kv_cache.clear()
    backend_cm.ConfigManager._bot_kv_cache_time.clear()
    yield db_path
    backend_cm.ConfigManager._bot_kv_cache.clear()
    backend_cm.ConfigManager._bot_kv_cache_time.clear()


def _load_strategy_config_manager():
    path = ROOT / "strategies" / "core" / "config_manager.py"
    spec = importlib.util.spec_from_file_location("strategy_config_manager_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def strategy_kv(monkeypatch, tmp_path):
    module = _load_strategy_config_manager()
    db_path = tmp_path / "strategy_side.db"
    monkeypatch.setattr(module, "_get_conn", _sqlite_get_conn(db_path))
    module.ConfigManager._bot_kv_cache.clear()
    module.ConfigManager._bot_kv_cache_time.clear()
    yield module, db_path
    module.ConfigManager._bot_kv_cache.clear()
    module.ConfigManager._bot_kv_cache_time.clear()


def test_backend_kv_normal_key_uses_short_ttl(backend_kv, monkeypatch):
    db_path = backend_kv
    cm = backend_cm.ConfigManager
    cm.set_bot_kv("normal_key", {"v": 1})
    _external_kv_set(db_path, "normal_key", {"v": 2})

    # TTL 内命中缓存
    monkeypatch.setattr(cm, "BOT_KV_CACHE_SECONDS", 100.0)
    assert cm.get_bot_kv("normal_key") == {"v": 1}

    # 超过 TTL 后重新读库，看到其它进程的更新
    monkeypatch.setattr(cm, "BOT_KV_CACHE_SECONDS", 0.0)
    assert cm.get_bot_kv("normal_key") == {"v": 2}


def test_backend_kv_cross_process_keys_bypass_cache(backend_kv):
    db_path = backend_kv
    cm = backend_cm.ConfigManager
    for key in (
        "grid_whitelist_scan_lock_1_long",
        "grid_whitelist_state_1_long",
        "grid_whitelist_pending_1_long",
        "hedge_pending_switch_group1",
        "grid_runtime_state_1_long",
        "risk_round_1",
    ):
        cm.set_bot_kv(key, {"v": 1})
        _external_kv_set(db_path, key, {"v": 2})
        assert cm.get_bot_kv(key) == {"v": 2}


def test_backend_kv_missing_row_clears_cached_value(backend_kv, monkeypatch):
    db_path = backend_kv
    cm = backend_cm.ConfigManager
    cm.set_bot_kv("normal_key", {"v": 1})
    assert cm.get_bot_kv("normal_key") == {"v": 1}

    conn = sqlite3.connect(str(db_path))
    conn.execute("DELETE FROM bot_kv WHERE key=?", ("normal_key",))
    conn.commit()
    conn.close()

    monkeypatch.setattr(cm, "BOT_KV_CACHE_SECONDS", 0.0)
    assert cm.get_bot_kv("normal_key", "fallback") == "fallback"


def test_strategy_kv_ttl_and_cross_process_keys(strategy_kv, monkeypatch):
    module, db_path = strategy_kv
    cm = module.ConfigManager

    # 普通键 TTL 内缓存、过期后刷新
    cm.set_bot_kv("normal_key", {"v": 1})
    _external_kv_set(db_path, "normal_key", {"v": 2})
    monkeypatch.setattr(cm, "BOT_KV_CACHE_SECONDS", 100.0)
    assert cm.get_bot_kv("normal_key") == {"v": 1}
    monkeypatch.setattr(cm, "BOT_KV_CACHE_SECONDS", 0.0)
    assert cm.get_bot_kv("normal_key") == {"v": 2}

    # 跨进程锁/白名单状态/挂起标记立即读取 DB 新值
    for key in (
        "grid_whitelist_scan_lock_2_short",
        "grid_whitelist_state_2_short",
        "hedge_pending_switch_group2",
        "grid_runtime_state_2_short",
        "combo_exit_reason_2_9",
    ):
        cm.set_bot_kv(key, {"pending": True})
        _external_kv_set(db_path, key, {"pending": False})
        assert cm.get_bot_kv(key) == {"pending": False}


def test_write_json_atomic_keeps_original_on_failure(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"old": 1}), encoding="utf-8")

    def boom(src, dst):
        raise OSError("replace failed")

    monkeypatch.setattr(config_service.os, "replace", boom)
    with pytest.raises(OSError):
        ConfigService.write_json(path, {"new": 2})

    # 原文件保持不变，临时文件被清理
    assert json.loads(path.read_text(encoding="utf-8")) == {"old": 1}
    assert list(tmp_path.glob("*.tmp")) == []
    assert list(tmp_path.glob(".*.tmp")) == []

    monkeypatch.undo()
    ConfigService.write_json(path, {"new": 2})
    assert json.loads(path.read_text(encoding="utf-8")) == {"new": 2}
    assert list(tmp_path.glob("*tmp*")) == []


def test_build_payload_keeps_pair_selection_mode_and_extra_config():
    grid_bot = {
        "id": 31,
        "name": "grid-multi",
        "pair": ["BTC/USDT:USDT", "ETH/USDT:USDT"],
        "strategyType": "grid",
        "gridConfig": {"grid": {"dynamic_whitelist": True}},
        "extraConfig": {"extraKey": {"x": 1}},
    }
    payload = ConfigService.build_payload_from_bot(grid_bot)
    assert payload["base"]["pairSelectionMode"] == "scanner"
    assert payload["extraKey"] == {"x": 1}

    future_bot = {
        "id": 32,
        "name": "future-bot",
        "pair": ["BTC/USDT:USDT"],
        "strategyType": "trailing",
        "longConfig": {},
        "shortConfig": {},
        "gridConfig": {},
        "extraConfig": json.dumps({"trailingConfig": {"trail": 1}}),
    }
    payload = ConfigService.build_payload_from_bot(future_bot)
    assert payload["trailingConfig"] == {"trail": 1}


def test_update_whitelist_rolls_back_db_when_generate_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_manager, "DB_PATH", tmp_path / "dcatp_wl.db")
    bot_manager._ensure_table()
    bot_manager._migrate()
    old_pairs = ["BTC/USDT:USDT"]
    with bot_manager._conn() as c:
        cur = c.execute(
            "INSERT INTO bots (name, pair, capital, status, port, strategyType, "
            "longConfig, shortConfig, gridConfig, extraConfig, exchangeAccountJson) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "wl-bot",
                json.dumps(old_pairs),
                100.0,
                "stopped",
                8150,
                "dca",
                json.dumps({"pair_switch": {"mode": "scanner"}}),
                json.dumps({}),
                json.dumps({}),
                json.dumps({}),
                json.dumps({}),
            ),
        )
        bot_id = cur.lastrowid
        c.commit()

    def boom(bot_id_arg, payload):
        raise RuntimeError("generate failed")

    monkeypatch.setattr(ConfigService, "generate_configs", staticmethod(boom))

    with pytest.raises(RuntimeError):
        ConfigService.update_whitelist(bot_id, "long", ["ETH/USDT:USDT"])

    with bot_manager._conn() as c:
        row = c.execute("SELECT pair FROM bots WHERE id=?", (bot_id,)).fetchone()
    assert json.loads(row["pair"]) == old_pairs
