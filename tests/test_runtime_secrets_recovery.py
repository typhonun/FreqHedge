"""生产模式固定密钥校验 / 401 自动重建配置并重启 恢复路径测试。"""
import base64
import importlib.util
import json
from pathlib import Path

import pytest

from app.core.defaults import RISK_DEFAULTS
from app.services import config_service, health_monitor
from app.services.config_service import ConfigService
from app.services.risk_service import RiskService
from config import settings

ROOT = Path(__file__).resolve().parent.parent


def _valid_secrets():
    return {
        "FREQHEDGE_RPC_PASSWORD": "rpc-password",
        "FREQHEDGE_RPC_JWT_SECRET": "j" * 32,
        "FREQHEDGE_RPC_WS_TOKEN": "w" * 32,
        "FREQHEDGE_SERVICE_TOKEN": "s" * 32,
        "FREQHEDGE_ENCRYPTION_KEY": base64.urlsafe_b64encode(b"\x01" * 32).decode(),
    }


def test_validate_runtime_secrets_rejects_missing_in_production():
    values = _valid_secrets()
    values["FREQHEDGE_RPC_PASSWORD"] = ""
    values["FREQHEDGE_ENCRYPTION_KEY"] = ""
    with pytest.raises(RuntimeError) as exc:
        settings.validate_runtime_secrets(values, production=True)
    message = str(exc.value)
    assert "FREQHEDGE_RPC_PASSWORD" in message
    assert "FREQHEDGE_ENCRYPTION_KEY" in message


def test_validate_runtime_secrets_allows_missing_in_development():
    result = settings.validate_runtime_secrets({}, production=False)
    assert set(result["missing"]) == set(settings._REQUIRED_SECRET_ENV_KEYS)
    assert result["invalid"] == []


def test_validate_runtime_secrets_rejects_invalid_values_even_in_development():
    values = _valid_secrets()
    values["FREQHEDGE_RPC_JWT_SECRET"] = "too-short"
    values["FREQHEDGE_ENCRYPTION_KEY"] = "not-a-fernet-key"
    with pytest.raises(RuntimeError) as exc:
        settings.validate_runtime_secrets(values, production=False)
    message = str(exc.value)
    assert "FREQHEDGE_RPC_JWT_SECRET" in message
    assert "FREQHEDGE_ENCRYPTION_KEY" in message


def test_build_payload_from_bot_keeps_selection_mode_and_account():
    bot = {
        "id": 7,
        "name": "grid-bot",
        "pair": ["BTC/USDT:USDT"],
        "capital": 100.0,
        "stakeAmount": 10.0,
        "leverage": 5,
        "maxOpenTrades": 2,
        "dryRun": False,
        "enableLong": True,
        "enableShort": False,
        "hedgeMode": False,
        "exchangeAccountId": "acc-1",
        "exchangeAccountJson": {
            "exchange": "binance",
            "apiKey": "key",
            "apiSecret": "secret",
        },
        "tradingMode": "futures",
        "marginMode": "cross",
        "strategyType": "grid",
        "gridConfig": {
            "grid": {
                "smart_range_mode": "moderate",
                "scanner_target_long": 2,
            }
        },
        "longConfig": {},
        "shortConfig": {},
    }
    payload = ConfigService.build_payload_from_bot(bot)
    assert payload["base"]["pairSelectionMode"] == "scanner"
    assert payload["base"]["exchangeAccount"]["apiSecret"] == "secret"
    assert payload["gridConfig"]["grid"]["scanner_target_long"] == 2
    assert payload["risk"]["tp_enabled"] == RISK_DEFAULTS["tp_enabled"]
    assert payload["longConfig"] == {}
    assert payload["shortConfig"] == {}


def test_build_payload_from_bot_infers_dca_scanner_mode():
    bot = {
        "id": 8,
        "name": "dca-bot",
        "pair": ["ETH/USDT:USDT"],
        "strategyType": "dca",
        "longConfig": {"pair_switch": {"mode": "scanner"}},
        "shortConfig": {},
        "gridConfig": {},
    }
    payload = ConfigService.build_payload_from_bot(bot)
    assert payload["base"]["pairSelectionMode"] == "scanner"
    assert payload["longConfig"]["pair_switch"]["mode"] == "scanner"


def test_sync_rpc_auth_config_updates_only_rpc_credentials(tmp_path, monkeypatch):
    monkeypatch.setattr(config_service, "BOTS_DIR", tmp_path)
    monkeypatch.setattr(config_service, "AUTH_USER", "new-user")
    monkeypatch.setattr(config_service, "AUTH_PASSWORD", "new-password")
    monkeypatch.setattr(config_service, "RPC_JWT_SECRET", "j" * 40)
    monkeypatch.setattr(config_service, "RPC_WS_TOKEN", "w" * 40)

    bot_dir = tmp_path / "3"
    bot_dir.mkdir()
    cfg_path = bot_dir / "config_bot3_long.json"
    cfg_path.write_text(
        json.dumps({
            "api_server": {
                "username": "old-user",
                "password": "old-password",
                "jwt_secret_key": "old-jwt",
                "ws_token": "old-ws",
                "listen_port": 8100,
            },
            "exchange": {"name": "binance", "key": "k", "secret": "s"},
        }),
        encoding="utf-8",
    )

    assert ConfigService.sync_rpc_auth_config(3, "long") is True
    updated = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert updated["api_server"]["username"] == "new-user"
    assert updated["api_server"]["password"] == "new-password"
    assert updated["api_server"]["jwt_secret_key"] == "j" * 40
    assert updated["api_server"]["ws_token"] == "w" * 40
    assert updated["api_server"]["listen_port"] == 8100
    assert updated["exchange"] == {"name": "binance", "key": "k", "secret": "s"}
    assert not list(bot_dir.glob("*.tmp"))


def test_health_monitor_401_rebuilds_config_and_restarts_with_cooldown(monkeypatch):
    health_monitor._health_state.clear()
    calls = {"regen": 0, "restart": 0, "init_round": 0}
    probe_state = {"value": "unauthorized"}

    monkeypatch.setattr(health_monitor, "_has_open_trades", lambda db_path: True)
    monkeypatch.setattr(health_monitor, "get_bot_url", lambda bot_id, side: "http://127.0.0.1:8100")
    monkeypatch.setattr(health_monitor, "get_bot_db_path", lambda bot_id, side: "unused.sqlite")
    monkeypatch.setattr(
        health_monitor.FreqtradeClient, "probe",
        staticmethod(lambda url: probe_state["value"]),
    )
    monkeypatch.setattr(
        health_monitor.FreqtradeClient, "start_bot",
        staticmethod(lambda url: {"status": "already running"}),
    )
    monkeypatch.setattr(
        ConfigService, "regenerate_bot_configs",
        staticmethod(lambda bot_id: calls.__setitem__("regen", calls["regen"] + 1) or True),
    )
    monkeypatch.setattr(
        health_monitor.ProcessService, "restart_bot_side",
        staticmethod(lambda bot_id, side: calls.__setitem__("restart", calls["restart"] + 1) or {"success": True}),
    )
    monkeypatch.setattr(
        health_monitor.ProcessService, "wait_until_alive",
        staticmethod(lambda url, timeout=30: True),
    )
    monkeypatch.setattr(
        RiskService, "init_round",
        lambda bot_id: calls.__setitem__("init_round", calls["init_round"] + 1),
    )

    try:
        health_monitor._check_one(11, "long")
        assert calls == {"regen": 1, "restart": 1, "init_round": 1}
        state = health_monitor._state(11, "long")
        assert state["auth_recover_count"] == 1
        assert state["last_alive"] is True
        assert "unauthorized" not in state

        # 冷却期内再次探测到 401 不再重复重建/重启
        health_monitor._check_one(11, "long")
        assert calls == {"regen": 1, "restart": 1, "init_round": 1}

        # 冷却期后允许再次尝试恢复
        state["last_auth_recovery_ts"] = 0
        health_monitor._check_one(11, "long")
        assert calls == {"regen": 2, "restart": 2, "init_round": 2}
    finally:
        health_monitor._health_state.clear()


def test_ensure_env_secrets_fills_only_missing_or_empty(tmp_path):
    script = ROOT / "backend" / "scripts" / "ensure_env_secrets.py"
    spec = importlib.util.spec_from_file_location("ensure_env_secrets", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    env_path = tmp_path / ".env"
    env_path.write_text(
        "# comment\nFREQHEDGE_SECRET_KEY=keep-me\nFREQHEDGE_RPC_PASSWORD=\n",
        encoding="utf-8",
    )
    generated = module.ensure_env_secrets(env_path)
    assert "FREQHEDGE_SECRET_KEY" not in generated
    assert "FREQHEDGE_RPC_PASSWORD" in generated
    assert "FREQHEDGE_ENCRYPTION_KEY" in generated
    content = env_path.read_text(encoding="utf-8")
    assert "# comment" in content
    assert "FREQHEDGE_SECRET_KEY=keep-me" in content
    values = {}
    for line in content.splitlines():
        if "=" in line and not line.startswith("#"):
            key, _, value = line.partition("=")
            values[key] = value
    assert len(values["FREQHEDGE_SERVICE_TOKEN"]) >= 32
    assert len(values["FREQHEDGE_RPC_JWT_SECRET"]) >= 32
    assert len(values["FREQHEDGE_RPC_WS_TOKEN"]) >= 32
    assert values["FREQHEDGE_RPC_PASSWORD"]
    from cryptography.fernet import Fernet

    Fernet(values["FREQHEDGE_ENCRYPTION_KEY"].encode())
