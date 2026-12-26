"""对冲专用止盈服务（Phase 0）测试。

覆盖：
- 本轮增量口径（不因生命周期累计已实现而立即触发）
- per-pair 与 per-portfolio 两级止盈
- 基线在平仓/空仓后重置
- 旧 combo_profit.json 作为组合止盈兜底（N=1 向后兼容）
- 外部 combo 跳过含 hedge bot 的组合
- 配置键改名迁移 hedge_joint_switch -> hedge_portfolio_tp_switch
"""
import json

import pytest

from app.core.config_manager import ConfigManager
from app.core.defaults import normalize_hedge_tp_config
from app.services.hedge_risk_service import HedgeRiskService
from app.services.risk_service import RiskService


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


def _grid(**overrides):
    grid = {
        "hedge_mode": True,
        "hedge_side": "long",
        "hedge_group": "g1",
        "hedge_pair_tp_enabled": False,
        "hedge_pair_tp_mode": "amount",
        "hedge_pair_tp_amount": 5.0,
        "hedge_pair_tp_ratio": 1.0,
        "hedge_portfolio_tp_enabled": False,
        "hedge_portfolio_tp_mode": "amount",
        "hedge_portfolio_tp_amount": 10.0,
        "hedge_portfolio_tp_ratio": 1.0,
        "hedge_tp_switch": False,
    }
    grid.update(overrides)
    return grid


def _legs(pair="AAA/USDT:USDT", capital=500.0, **grid_overrides):
    long_grid = _grid(hedge_side="long", **grid_overrides)
    short_grid = _grid(hedge_side="short", **grid_overrides)
    return {
        "long": {
            "id": 1, "capital": capital, "pair": [pair],
            "gridConfig": {"grid": long_grid},
        },
        "short": {
            "id": 2, "capital": capital, "pair": [pair],
            "gridConfig": {"grid": short_grid},
        },
    }


def _patch_actions(monkeypatch, legs, state, *, closed_state):
    calls = {"force_pair": [], "force_all": [], "switch": []}

    def fake_accounting(cls, _legs, cache_seconds=None):
        return (
            dict(state["realized"]),
            dict(state["floating"]),
            set(state["open"]),
        )

    def fake_force_pair(cls, bot_id, pair, reason):
        calls["force_pair"].append((bot_id, pair))
        state["realized"][pair] = closed_state["realized"].get(pair, 0.0)
        state["floating"][pair] = 0.0
        state["open"].discard(pair)
        return []

    def fake_force_all(cls, bot_id, reason):
        calls["force_all"].append(bot_id)
        state["realized"] = dict(closed_state["realized"])
        state["floating"] = {p: 0.0 for p in state["floating"]}
        state["open"] = set()
        return []

    def fake_switch(cls, group, _legs, pair):
        calls["switch"].append((group, pair))

    def fake_leg_state(cls, _legs):
        open_set = set(state["open"])
        return open_set, open_set, {}

    monkeypatch.setattr(HedgeRiskService, "_group_accounting", classmethod(fake_accounting))
    monkeypatch.setattr(HedgeRiskService, "_group_leg_state", classmethod(fake_leg_state))
    monkeypatch.setattr(HedgeRiskService, "_force_exit_pair", classmethod(fake_force_pair))
    monkeypatch.setattr(HedgeRiskService, "_force_exit_all", classmethod(fake_force_all))
    monkeypatch.setattr(
        HedgeRiskService, "_wait_pair_closed",
        classmethod(lambda cls, bot_id, pair, **kw: True),
    )
    monkeypatch.setattr(
        HedgeRiskService, "_wait_bot_closed",
        classmethod(lambda cls, bot_id, **kw: True),
    )
    monkeypatch.setattr(HedgeRiskService, "_trigger_switch", classmethod(fake_switch))
    monkeypatch.setattr(
        HedgeRiskService, "_set_switch_pending",
        classmethod(lambda cls, group, pair=None: None),
    )
    monkeypatch.setattr(
        HedgeRiskService, "_clear_switch_pending",
        classmethod(lambda cls, group, reason, pair=None: None),
    )
    return calls


def test_pair_tp_uses_round_increment_not_lifetime_cumulative(kv_store, monkeypatch):
    pair = "AAA/USDT:USDT"
    legs = _legs(pair=pair, hedge_pair_tp_enabled=True, hedge_pair_tp_amount=5.0)
    # 生命周期累计已实现 100 远超阈值，但本轮刚开始（基线=100）
    state = {"realized": {pair: 100.0}, "floating": {pair: 0.0}, "open": {pair}}
    closed = {"realized": {pair: 106.0}}
    calls = _patch_actions(monkeypatch, legs, state, closed_state=closed)

    # 首次巡检：初始化基线，本轮净利 0，不触发
    HedgeRiskService.check_group("g1", legs)
    assert calls["force_pair"] == []

    # 本轮净利 4 < 5，不触发
    state["realized"][pair] = 103.0
    state["floating"][pair] = 1.0
    HedgeRiskService.check_group("g1", legs)
    assert calls["force_pair"] == []

    # 本轮净利 = (105-100) + 1 = 6 >= 5 → 触发该对双腿平仓
    state["realized"][pair] = 105.0
    state["floating"][pair] = 1.0
    HedgeRiskService.check_group("g1", legs)
    assert calls["force_pair"] == [(1, pair), (2, pair)]

    # 平仓后基线重置为 106，再次巡检不重复触发
    calls["force_pair"].clear()
    HedgeRiskService.check_group("g1", legs)
    assert calls["force_pair"] == []


def test_pair_tp_ratio_uses_pair_budget(kv_store, monkeypatch):
    pair = "BBB/USDT:USDT"
    # 两腿各 500 → 该对预算 1000；ratio 1% → 阈值 10 USDT
    legs = _legs(
        pair=pair, hedge_pair_tp_enabled=True,
        hedge_pair_tp_mode="ratio", hedge_pair_tp_ratio=1.0,
    )
    state = {"realized": {pair: 0.0}, "floating": {pair: 9.0}, "open": {pair}}
    closed = {"realized": {pair: 10.0}}
    calls = _patch_actions(monkeypatch, legs, state, closed_state=closed)

    HedgeRiskService.check_group("g1", legs)
    assert calls["force_pair"] == []
    state["floating"][pair] = 10.0
    HedgeRiskService.check_group("g1", legs)
    assert calls["force_pair"] == [(1, pair), (2, pair)]


def test_portfolio_tp_uses_round_increment_and_resets_pair_baseline(kv_store, monkeypatch):
    pair = "CCC/USDT:USDT"
    legs = _legs(
        pair=pair,
        hedge_portfolio_tp_enabled=True,
        hedge_portfolio_tp_amount=10.0,
    )
    state = {"realized": {pair: 50.0}, "floating": {pair: 3.0}, "open": {pair}}
    closed = {"realized": {pair: 60.0}}
    calls = _patch_actions(monkeypatch, legs, state, closed_state=closed)

    # 本轮净利 3 < 10
    HedgeRiskService.check_group("g1", legs)
    assert calls["force_all"] == []

    # 本轮净利 = (60-50) + 0 = 10 >= 10 → 平全组
    state["realized"][pair] = 60.0
    state["floating"][pair] = 0.0
    HedgeRiskService.check_group("g1", legs)
    assert calls["force_all"] == [1, 2]

    # 基线重置后不重复触发
    calls["force_all"].clear()
    HedgeRiskService.check_group("g1", legs)
    assert calls["force_all"] == []


def test_legacy_combo_group_fallback_enables_portfolio_tp(tmp_path, kv_store, monkeypatch):
    pair = "DDD/USDT:USDT"
    combo_file = tmp_path / "combo_profit.json"
    combo_file.write_text(json.dumps({
        "groups": [{
            "name": "legacy",
            "enabled": True,
            "target_profit": 5.0,
            "bot_ids": [1, 2],
        }]
    }))
    monkeypatch.setattr(
        "app.services.hedge_risk_service.COMBO_CONFIG_PATH", combo_file
    )
    # 旧开关 hedge_joint_switch=True（未迁移场景：新键缺失）应驱动止盈换币
    legs = _legs(
        pair=pair,
        hedge_tp_switch=None,
        hedge_joint_switch=True,
    )
    cfg = HedgeRiskService._portfolio_cfg("g1", legs)
    assert cfg["enabled"] is True
    assert cfg["source"] == "legacy_combo"
    assert cfg["threshold"] == 5.0
    assert cfg["switch"] is True

    state = {"realized": {pair: 0.0}, "floating": {pair: 6.0}, "open": {pair}}
    closed = {"realized": {pair: 6.0}}
    calls = _patch_actions(monkeypatch, legs, state, closed_state=closed)
    HedgeRiskService.check_group("g1", legs)
    assert calls["force_all"] == [1, 2]
    assert calls["switch"] == [("g1", "")]


def test_pair_tp_switch_triggers_switch_with_pair(kv_store, monkeypatch):
    pair = "EEE/USDT:USDT"
    legs = _legs(
        pair=pair,
        hedge_pair_tp_enabled=True,
        hedge_pair_tp_amount=5.0,
        hedge_tp_switch=True,
    )
    state = {"realized": {pair: 0.0}, "floating": {pair: 6.0}, "open": {pair}}
    closed = {"realized": {pair: 6.0}}
    calls = _patch_actions(monkeypatch, legs, state, closed_state=closed)
    HedgeRiskService.check_group("g1", legs)
    assert calls["force_pair"] == [(1, pair), (2, pair)]
    assert calls["switch"] == [("g1", pair)]


def test_pair_tp_requires_both_legs_enabled(kv_store):
    pair = "FFF/USDT:USDT"
    legs = _legs(pair=pair, hedge_pair_tp_enabled=True)
    legs["short"]["gridConfig"]["grid"]["hedge_pair_tp_enabled"] = False
    assert HedgeRiskService._pair_cfg(legs)["enabled"] is False


def test_combo_profit_skips_group_with_hedge_bot(tmp_path, monkeypatch):
    combo_file = tmp_path / "combo_profit.json"
    combo_file.write_text(json.dumps({
        "groups": [{
            "name": "mixed",
            "enabled": True,
            "target_profit": 5.0,
            "bot_ids": [1, 2],
        }]
    }))
    monkeypatch.setattr(
        "app.services.risk_service.COMBO_CONFIG_PATH", combo_file
    )
    hedge_bot = {
        "id": 1,
        "gridConfig": {"grid": {"hedge_mode": True, "hedge_group": "g1"}},
    }
    monkeypatch.setattr(
        "app.services.bot_manager.BotManager.get",
        classmethod(lambda cls, bid: hedge_bot if int(bid) == 1 else {"id": 2}),
    )
    called = []
    monkeypatch.setattr(
        RiskService, "_hedge_combo_switches",
        classmethod(lambda cls, ids: called.append(ids) or {}),
    )
    monkeypatch.setattr(
        "app.services.position_service.PositionService.get_total_profit_summary",
        staticmethod(lambda *a, **k: called.append("summary") or {"total_profit": 100.0}),
    )

    RiskService.check_combo_profit()

    # 含对冲机器人的组合被跳过：不汇总盈亏、不触发平仓
    assert called == []
    data = json.loads(combo_file.read_text())
    assert data["groups"][0]["enabled"] is True


def test_normalize_hedge_tp_config_migrates_legacy_key():
    grid = {"hedge_joint_switch": True}
    normalize_hedge_tp_config(grid)
    assert grid["hedge_tp_switch"] is True
    assert "hedge_joint_switch" not in grid

    # 旧键按 pair -> portfolio -> joint 优先级迁移，且全部清理
    grid2 = {"hedge_joint_switch": True, "hedge_portfolio_tp_switch": False}
    normalize_hedge_tp_config(grid2)
    assert grid2["hedge_tp_switch"] is False
    assert "hedge_joint_switch" not in grid2
    assert "hedge_portfolio_tp_switch" not in grid2

    grid3 = {"hedge_pair_tp_switch": True, "hedge_portfolio_tp_switch": False}
    normalize_hedge_tp_config(grid3)
    assert grid3["hedge_tp_switch"] is True
    assert "hedge_pair_tp_switch" not in grid3

    # 新键优先，旧键被清理
    grid4 = {"hedge_tp_switch": False, "hedge_pair_tp_switch": True}
    normalize_hedge_tp_config(grid4)
    assert grid4["hedge_tp_switch"] is False
    assert "hedge_pair_tp_switch" not in grid4
