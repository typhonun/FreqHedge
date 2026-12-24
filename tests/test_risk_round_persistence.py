"""风控轮次状态持久化 / start_balance 延迟初始化 测试。"""
import pytest

from app.core import runtime
from app.core.config_manager import ConfigManager
from app.services.position_service import PositionService
from app.services.risk_service import RiskService


@pytest.fixture(autouse=True)
def _clean_round_state():
    runtime.ROUND_INFO_BY_BOT.clear()
    RiskService._bot_risk_cache.clear()
    RiskService._bot_risk_cache_time.clear()
    yield
    runtime.ROUND_INFO_BY_BOT.clear()


@pytest.fixture
def kv_store(monkeypatch):
    store = {}

    def fake_get(cls, key, default=None):
        return store.get(key, default)

    def fake_set(cls, key, value):
        store[key] = value

    monkeypatch.setattr(ConfigManager, "get_bot_kv", classmethod(fake_get))
    monkeypatch.setattr(ConfigManager, "set_bot_kv", classmethod(fake_set))
    return store


def _snapshot():
    return {
        "long_status": [],
        "short_status": [],
        "long_trades": [],
        "short_trades": [],
        "long_balance": {},
        "short_balance": {},
    }


def test_init_round_keeps_start_balance_none_when_unavailable_and_lazy_inits(kv_store, monkeypatch):
    closed = {"total_closed_profit": 10.0, "long_closed_profit": 10.0, "short_closed_profit": 0.0}
    balance = {"total": None}

    monkeypatch.setattr(
        PositionService, "get_closed_profit_summary",
        staticmethod(lambda *args, **kwargs: dict(closed)),
    )
    monkeypatch.setattr(
        PositionService, "get_account_summary",
        staticmethod(lambda *args, **kwargs: {"total_balance": balance["total"]}),
    )
    monkeypatch.setattr(
        PositionService, "get_snapshot",
        staticmethod(lambda *args, **kwargs: _snapshot()),
    )
    monkeypatch.setattr(
        PositionService, "get_floating_profit",
        staticmethod(lambda *args, **kwargs: {"long_float": 5.0, "short_float": 0.0, "total_float": 5.0}),
    )

    RiskService.init_round(1)
    info = RiskService._round_info(1)
    assert info["start_balance"] is None
    persisted = kv_store[RiskService._round_key(1)]
    assert persisted["start_balance"] is None
    assert persisted["start_profit"] == 10.0

    # 余额仍不可用：round_ratio 不可用（0），start_balance 仍为 None（不是 0）
    closed["total_closed_profit"] = 15.0
    closed["long_closed_profit"] = 15.0
    RiskService.calc_round_profit(1)
    assert info["start_balance"] is None
    assert info["round_ratio"] == 0
    assert info["round_profit"] == 10.0  # (15-10) + 5
    assert kv_store[RiskService._round_key(1)]["start_balance"] is None

    # 余额恢复后延迟初始化 start_balance，并按新余额计算比例
    balance["total"] = 100.0
    RiskService.calc_round_profit(1)
    assert info["start_balance"] == 100.0
    assert info["round_profit"] == 10.0
    assert info["round_ratio"] == 10.0
    assert kv_store[RiskService._round_key(1)]["start_balance"] == 100.0


def test_restore_round_recovers_persisted_state_after_restart(kv_store, monkeypatch):
    closed = {"total_closed_profit": 10.0, "long_closed_profit": 10.0, "short_closed_profit": 0.0}
    monkeypatch.setattr(
        PositionService, "get_closed_profit_summary",
        staticmethod(lambda *args, **kwargs: dict(closed)),
    )
    monkeypatch.setattr(
        PositionService, "get_account_summary",
        staticmethod(lambda *args, **kwargs: {"total_balance": 100.0}),
    )
    monkeypatch.setattr(
        PositionService, "get_snapshot",
        staticmethod(lambda *args, **kwargs: _snapshot()),
    )
    monkeypatch.setattr(
        PositionService, "get_floating_profit",
        staticmethod(lambda *args, **kwargs: {"long_float": 0.0, "short_float": 0.0, "total_float": 0.0}),
    )

    RiskService.init_round(2)
    closed["total_closed_profit"] = 30.0
    closed["long_closed_profit"] = 30.0
    RiskService.calc_round_profit(2)
    info = RiskService._round_info(2)
    info["trail_active"] = True
    info["trail_direction"] = "profit"
    info["global_tp_count"] = 2
    RiskService._save_round(2, info)

    # 模拟后端重启：清空内存后恢复
    runtime.ROUND_INFO_BY_BOT.clear()
    restored = RiskService.restore_round(2)
    assert restored["start_profit"] == 10.0
    assert restored["start_long_closed"] == 10.0
    assert restored["start_balance"] == 100.0
    assert restored["peak_profit"] == 20.0
    assert restored["peak_ratio"] == 20.0
    assert restored["trail_active"] is True
    assert restored["trail_direction"] == "profit"
    assert restored["global_tp_count"] == 2
    assert restored["exiting"] is False


def test_restore_round_without_persisted_state_initializes_new_round(kv_store, monkeypatch):
    closed = {"total_closed_profit": 7.0, "long_closed_profit": 7.0, "short_closed_profit": 0.0}
    monkeypatch.setattr(
        PositionService, "get_closed_profit_summary",
        staticmethod(lambda *args, **kwargs: dict(closed)),
    )
    monkeypatch.setattr(
        PositionService, "get_account_summary",
        staticmethod(lambda *args, **kwargs: {"total_balance": 0.0}),
    )
    restored = RiskService.restore_round(3)
    assert restored["start_profit"] == 7.0
    assert restored["start_balance"] is None
    assert kv_store[RiskService._round_key(3)]["start_profit"] == 7.0


def test_check_risk_persists_trail_activation(kv_store, monkeypatch):
    monkeypatch.setattr(
        PositionService, "get_closed_profit_summary",
        staticmethod(lambda *args, **kwargs: {"total_closed_profit": 0.0, "long_closed_profit": 0.0, "short_closed_profit": 0.0}),
    )
    monkeypatch.setattr(
        PositionService, "get_account_summary",
        staticmethod(lambda *args, **kwargs: {"total_balance": 100.0}),
    )
    monkeypatch.setattr(
        PositionService, "get_position_count",
        staticmethod(lambda bot_id=None: {"long": 1, "short": 0, "total": 1}),
    )
    monkeypatch.setattr(
        RiskService, "_get_bot_risk",
        classmethod(lambda cls, bot_id: {
            "tp_enabled": False,
            "sl_enabled": False,
            "trail_enabled": True,
            "trail_mode": "ratio",
            "trail_activate_ratio": 5.0,
            "trail_drawdown_ratio": 2.0,
        }),
    )

    def fake_calc(bot_id):
        info = RiskService._round_info(bot_id)
        info["round_profit"] = 6.0
        info["round_ratio"] = 6.0
        info["peak_profit"] = 6.0
        info["peak_ratio"] = 6.0

    monkeypatch.setattr(RiskService, "calc_round_profit", classmethod(lambda cls, bot_id: fake_calc(bot_id)))

    RiskService.init_round(4)
    info = RiskService._round_info(4)
    info["last_tp_time"] = 0
    RiskService.check_risk(4)
    assert info["trail_active"] is True
    assert info["trail_direction"] == "profit"

    persisted = kv_store[RiskService._round_key(4)]
    assert persisted["trail_active"] is True
    assert persisted["trail_direction"] == "profit"
    assert persisted["peak_ratio"] == 6.0
