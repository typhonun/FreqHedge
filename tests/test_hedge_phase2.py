"""Phase 2 测试：软轮换热重载语义、换币成本门/冷却、单腿护栏配置解析。"""
import ast
from pathlib import Path

import numpy as np
import pytest

from app.core.config_manager import ConfigManager
from app.services import bot_hedge
from app.services.config_service import ConfigService

ROOT = Path(__file__).resolve().parent.parent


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


def test_swap_cost_gate_pair_tp_requires_min_gain():
    baseline = ["A", "B"]
    new = ["A", "C"]
    # 被平 B=50，新 C=52，增益 2 < 5 → 原地重置保留 baseline
    wl, added = bot_hedge._apply_swap_cost_gate(
        baseline, new, ["C"], {"B": 50.0, "C": 52.0},
        closed_pairs={"B"}, min_gain=5.0,
    )
    assert wl == baseline and added == []

    # 增益 10 >= 5 → 允许换币
    wl2, added2 = bot_hedge._apply_swap_cost_gate(
        baseline, new, ["C"], {"B": 50.0, "C": 60.0},
        closed_pairs={"B"}, min_gain=5.0,
    )
    assert wl2 == new and added2 == ["C"]


def test_swap_cost_gate_timed_rotation_compares_worst_removed():
    baseline = ["A", "B"]
    new = ["A", "C"]
    # 被替换的最弱成员 B=40，新 C=44，增益 4 < 5 → 不换
    wl, added = bot_hedge._apply_swap_cost_gate(
        baseline, new, ["C"], {"B": 40.0, "C": 44.0},
        closed_pairs=set(), min_gain=5.0,
    )
    assert wl == baseline and added == []

    wl2, added2 = bot_hedge._apply_swap_cost_gate(
        baseline, new, ["C"], {"B": 40.0, "C": 46.0},
        closed_pairs=set(), min_gain=5.0,
    )
    assert wl2 == new and added2 == ["C"]


def test_swap_cost_gate_disabled_when_min_gain_zero():
    wl, added = bot_hedge._apply_swap_cost_gate(
        ["A", "B"], ["A", "C"], ["C"], {"B": 50.0, "C": 50.1},
        closed_pairs={"B"}, min_gain=0.0,
    )
    assert wl == ["A", "C"] and added == ["C"]


def test_swap_cooldown_blocked(kv_store):
    kv_store["hedge_swap_meta_g1"] = {"last_swap_at": 1000.0}
    assert bot_hedge._swap_cooldown_blocked("g1", 30, now_ts=1000.0 + 60) is True
    assert bot_hedge._swap_cooldown_blocked("g1", 30, now_ts=1000.0 + 1801) is False
    assert bot_hedge._swap_cooldown_blocked("g1", 0, now_ts=1000.0 + 1) is False
    assert bot_hedge._swap_cooldown_blocked("other", 30, now_ts=1000.0 + 1) is False


def _load_pure_hedge_guard():
    tree = ast.parse((ROOT / "strategies" / "GridBotBase.py").read_text(encoding="utf-8"))
    nodes = [
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "pure_hedge_leg_guard_cfg"
    ]
    assert nodes
    module = ast.Module(body=nodes, type_ignores=[])
    ns = {"np": np}
    exec(compile(module, "GridBotBase.py", "exec"), ns)  # noqa: S102
    return ns["pure_hedge_leg_guard_cfg"]


def test_pure_hedge_leg_guard_cfg():
    fn = _load_pure_hedge_guard()
    assert fn({"hedge_mode": False, "hedge_leg_max_float_loss_ratio": 10}) == {}
    cfg = fn({
        "hedge_mode": True,
        "hedge_leg_max_float_loss_ratio": 12.5,
        "hedge_leg_max_margin_ratio": 40,
        "hedge_adverse_max_hold_hours": 6,
    })
    assert cfg == {
        "max_float_loss_ratio": 12.5,
        "max_margin_ratio": 40.0,
        "adverse_max_hold_hours": 6.0,
    }
    # 非法/非正视为关闭
    cfg2 = fn({
        "hedge_mode": True,
        "hedge_leg_max_float_loss_ratio": -1,
        "hedge_leg_max_margin_ratio": "abc",
        "hedge_adverse_max_hold_hours": None,
    })
    assert cfg2 == {
        "max_float_loss_ratio": 0.0,
        "max_margin_ratio": 0.0,
        "adverse_max_hold_hours": 0.0,
    }


def test_update_whitelist_strict_reload_semantics(monkeypatch):
    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, *a, **k):
            return self

        def commit(self):
            return None

    monkeypatch.setattr(
        "app.services.bot_manager.BotManager.get",
        classmethod(lambda cls, bid: {"id": bid, "pair": ["A"]}),
    )
    monkeypatch.setattr(
        "app.services.bot_manager.BotManager.snapshot_bot_row",
        classmethod(lambda cls, bid: {}),
    )
    monkeypatch.setattr("app.services.bot_manager._conn", lambda: _Conn())
    monkeypatch.setattr(
        ConfigService, "build_payload_from_bot",
        staticmethod(lambda bot: {}),
    )
    monkeypatch.setattr(
        ConfigService, "generate_configs",
        staticmethod(lambda bot_id, data: None),
    )
    monkeypatch.setattr(
        "app.services.process_service.ProcessService.get_freqtrade_url",
        classmethod(lambda cls, bid, side: "http://127.0.0.1:1"),
    )

    def _boom(url):
        raise RuntimeError("reload failed")

    monkeypatch.setattr(
        "app.services.freqtrade_client.FreqtradeClient.reload_config",
        classmethod(lambda cls, url: _boom(url)),
    )
    # 严格模式：热重载失败返回 False（上层据此重启兜底）
    assert ConfigService.update_whitelist(1, "long", ["A", "B"], True) is False
    # 默认模式：兼容旧语义，配置已落盘仍返回 True
    assert ConfigService.update_whitelist(1, "long", ["A", "B"]) is True

    monkeypatch.setattr(
        "app.services.freqtrade_client.FreqtradeClient.reload_config",
        classmethod(lambda cls, url: {"status": "ok"}),
    )
    assert ConfigService.update_whitelist(1, "long", ["A", "B"], True) is True
