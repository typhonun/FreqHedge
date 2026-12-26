"""强制配对/裸腿/净敞口/组合止损/报告口径 测试。"""
import ast
import math
from pathlib import Path

import numpy as np
import pytest

from app.core.config_manager import ConfigManager
from app.core.defaults import GRID_DEFAULTS
from app.services import bot_hedge
from app.services.hedge_risk_service import HedgeRiskService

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


def _legs(pair="A/USDT:USDT", **grid_overrides):
    grid = {
        "hedge_mode": True,
        "hedge_group": "g1",
        "hedge_pair_tp_enabled": True,
        "hedge_pair_tp_mode": "amount",
        "hedge_pair_tp_amount": 5.0,
        "hedge_tp_switch": False,
        "hedge_portfolio_tp_enabled": False,
        "hedge_portfolio_sl_enabled": False,
        "hedge_naked_leg_max_minutes": 0,
        "hedge_net_exposure_band": 0.0,
    }
    grid.update(grid_overrides)
    return {
        "long": {
            "id": 1, "capital": 500.0, "maxOpenTrades": 1, "pair": [pair],
            "gridConfig": {"grid": {**grid, "hedge_side": "long"}},
        },
        "short": {
            "id": 2, "capital": 500.0, "maxOpenTrades": 1, "pair": [pair],
            "gridConfig": {"grid": {**grid, "hedge_side": "short"}},
        },
    }


def _patch_base(monkeypatch, state):
    calls = {"force_pair": [], "force_all": [], "switch": []}

    def fake_accounting(cls, _legs, cache_seconds=None):
        return dict(state["realized"]), dict(state["floating"]), set(state["open"])

    def fake_force_pair(cls, bot_id, pair, reason):
        calls["force_pair"].append((bot_id, pair, reason))
        state["realized"][pair] = state["realized"].get(pair, 0.0) + state["floating"].get(pair, 0.0)
        state["floating"][pair] = 0.0
        state["open"].discard(pair)
        return []

    def fake_force_all(cls, bot_id, reason):
        calls["force_all"].append((bot_id, reason))
        state["open"] = set()
        state["floating"] = {p: 0.0 for p in state["floating"]}
        return []

    monkeypatch.setattr(HedgeRiskService, "_group_accounting", classmethod(fake_accounting))
    monkeypatch.setattr(HedgeRiskService, "_force_exit_pair", classmethod(fake_force_pair))
    monkeypatch.setattr(HedgeRiskService, "_force_exit_all", classmethod(fake_force_all))
    monkeypatch.setattr(
        HedgeRiskService, "_wait_pair_closed", classmethod(lambda cls, bot_id, pair, **kw: True)
    )
    monkeypatch.setattr(
        HedgeRiskService, "_wait_bot_closed", classmethod(lambda cls, bot_id, **kw: True)
    )
    monkeypatch.setattr(
        HedgeRiskService, "_trigger_switch", classmethod(lambda cls, group, legs, pair: calls["switch"].append(pair))
    )
    monkeypatch.setattr(HedgeRiskService, "_set_switch_pending", classmethod(lambda cls, g, pair=None: None))
    monkeypatch.setattr(HedgeRiskService, "_clear_switch_pending", classmethod(lambda cls, g, r, pair=None: None))
    return calls


def test_pair_tp_requires_both_legs_open(kv_store, monkeypatch):
    pair = "A/USDT:USDT"
    legs = _legs(pair)
    state = {"realized": {pair: 0.0}, "floating": {pair: 8.0}, "open": {pair}}
    calls = _patch_base(monkeypatch, state)
    # 只有多腿在仓（空腿未开）
    monkeypatch.setattr(
        HedgeRiskService, "_group_leg_state",
        classmethod(lambda cls, _legs: ({pair}, set(), {})),
    )
    HedgeRiskService.check_group("g1", legs)
    assert calls["force_pair"] == []  # 单腿不触发 pair TP

    # 双腿都在仓 → 触发
    monkeypatch.setattr(
        HedgeRiskService, "_group_leg_state",
        classmethod(lambda cls, _legs: ({pair}, {pair}, {})),
    )
    HedgeRiskService.check_group("g1", legs)
    assert calls["force_pair"] == [
        (1, pair, "hedge_pair_tp_g1"),
        (2, pair, "hedge_pair_tp_g1"),
    ]


def test_naked_leg_timeout_closes_single_leg(kv_store, monkeypatch):
    pair = "B/USDT:USDT"
    legs = _legs(
        pair,
        hedge_naked_leg_max_minutes=1,
        hedge_pair_tp_enabled=False,
    )
    state = {"realized": {pair: 0.0}, "floating": {pair: 0.0}, "open": {pair}}
    calls = _patch_base(monkeypatch, state)
    monkeypatch.setattr(
        HedgeRiskService, "_group_leg_state",
        classmethod(lambda cls, _legs: ({pair}, set(), {})),
    )
    # 裸腿已超过 1 分钟
    kv_store[f"hedge_pair_naked_g1_{pair}"] = {"side": "long", "since": 1.0}
    HedgeRiskService.check_group("g1", legs)
    assert calls["force_pair"] == [(1, pair, "hedge_naked_timeout_g1")]
    assert kv_store[f"hedge_pair_naked_g1_{pair}"] is None
    # 裸腿超时固定换出该对 → 触发换币扫描替换该对
    assert calls["switch"] == [pair]


def test_naked_timeout_always_switches(kv_store, monkeypatch):
    pair = "B2/USDT:USDT"
    legs = _legs(
        pair,
        hedge_naked_leg_max_minutes=1,
        hedge_pair_tp_enabled=False,
    )
    state = {"realized": {pair: 0.0}, "floating": {pair: 0.0}, "open": {pair}}
    calls = _patch_base(monkeypatch, state)
    monkeypatch.setattr(
        HedgeRiskService, "_group_leg_state",
        classmethod(lambda cls, _legs: ({pair}, set(), {})),
    )
    kv_store[f"hedge_pair_naked_g1_{pair}"] = {"side": "long", "since": 1.0}
    HedgeRiskService.check_group("g1", legs)
    assert calls["force_pair"] == [(1, pair, "hedge_naked_timeout_g1")]
    assert calls["switch"] == [pair]


def test_check_group_clears_stale_naked_state_for_flat_pair(kv_store, monkeypatch):
    pair = "D/USDT:USDT"
    legs = _legs(pair, hedge_naked_leg_max_minutes=120, hedge_pair_tp_enabled=False)
    state = {"realized": {pair: 0.0}, "floating": {pair: 0.0}, "open": set()}
    calls = _patch_base(monkeypatch, state)
    monkeypatch.setattr(
        HedgeRiskService, "_group_leg_state",
        classmethod(lambda cls, _legs: (set(), set(), {})),
    )
    # 已平仓交易对残留的旧裸腿计时应在巡检时被清理
    kv_store[f"hedge_pair_naked_g1_{pair}"] = {"side": "long", "since": 1.0}
    HedgeRiskService.check_group("g1", legs)
    assert kv_store[f"hedge_pair_naked_g1_{pair}"] is None
    assert calls["force_pair"] == []


def test_pair_tp_exit_clears_naked_state(kv_store, monkeypatch):
    pair = "E/USDT:USDT"
    legs = _legs(pair)
    state = {"realized": {pair: 0.0}, "floating": {pair: 6.0}, "open": {pair}}
    calls = _patch_base(monkeypatch, state)
    monkeypatch.setattr(
        HedgeRiskService, "_group_leg_state",
        classmethod(lambda cls, _legs: ({pair}, {pair}, {})),
    )
    kv_store[f"hedge_pair_naked_g1_{pair}"] = {"side": "long", "since": 1.0}
    HedgeRiskService.check_group("g1", legs)
    assert calls["force_pair"]
    assert kv_store[f"hedge_pair_naked_g1_{pair}"] is None


def test_portfolio_stop_loss_triggers_force_exit_all(kv_store, monkeypatch):
    pair = "C/USDT:USDT"
    legs = _legs(
        pair,
        hedge_pair_tp_enabled=False,
        hedge_portfolio_sl_enabled=True,
        hedge_portfolio_sl_mode="amount",
        hedge_portfolio_sl_amount=50.0,
    )
    state = {"realized": {pair: 0.0}, "floating": {pair: -60.0}, "open": {pair}}
    calls = _patch_base(monkeypatch, state)
    monkeypatch.setattr(
        HedgeRiskService, "_group_leg_state",
        classmethod(lambda cls, _legs: ({pair}, {pair}, {})),
    )
    HedgeRiskService.check_group("g1", legs)
    assert calls["force_all"] == [(1, "hedge_portfolio_sl_g1"), (2, "hedge_portfolio_sl_g1")]


def test_group_leg_state_exposure_ratio(monkeypatch):
    class _Pos:
        pass

    def fake_snapshot(cls, bot_id, cache_seconds=None):
        if int(bot_id) == 1:
            return {
                "long_status": {"trades": [{"pair": "A/USDT:USDT", "stake_amount": 100.0}]},
                "short_status": {"trades": []},
                "long_trades": {"trades": []}, "short_trades": {"trades": []},
            }
        return {
            "long_status": {"trades": []},
            "short_status": {"trades": [{"pair": "A/USDT:USDT", "stake_amount": 40.0}]},
            "long_trades": {"trades": []}, "short_trades": {"trades": []},
        }

    monkeypatch.setattr(
        "app.services.position_service.PositionService.get_snapshot",
        classmethod(fake_snapshot),
    )
    long_pairs, short_pairs, exposure = HedgeRiskService._group_leg_state(_legs())
    assert long_pairs == {"A/USDT:USDT"}
    assert short_pairs == {"A/USDT:USDT"}
    info = exposure["A/USDT:USDT"]
    assert info["long"] == 100.0 and info["short"] == 40.0
    assert info["ratio"] == pytest.approx(0.6)
    assert info["dominant"] == "long"


def _load_ast_fn(path: Path, name: str, ns=None):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    nodes = [
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == name
    ]
    assert nodes, name
    env = {"np": np, "math": math}
    if ns:
        env.update(ns)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"), env)  # noqa: S102
    return env[name]


def test_pure_hedge_exposure_blocks_add():
    fn = _load_ast_fn(ROOT / "strategies" / "GridBotBase.py", "pure_hedge_exposure_blocks_add")
    info = {"ratio": 1.0, "dominant": "long"}
    assert fn(0.5, "long", info) is True
    assert fn(0.5, "short", info) is False
    assert fn(0.0, "long", info) is False
    assert fn(0.5, "long", {"ratio": 0.2, "dominant": "long"}) is False


def test_pure_hedge_portfolio_sl_and_union_cap():
    sl = _load_ast_fn(ROOT / "strategies" / "HedgeGridBacktest.py", "pure_hedge_portfolio_sl_hit")
    assert sl("amount", 50.0, -49.9, 1000.0) is False
    assert sl("amount", 50.0, -50.0, 1000.0) is True
    assert sl("ratio", 8.0, -79.9, 1000.0) is False
    assert sl("ratio", 8.0, -80.0, 1000.0) is True
    assert sl("ratio", 8.0, -100.0, 0.0) is False

    cap = _load_ast_fn(ROOT / "strategies" / "HedgeGridBacktest.py", "pure_hedge_union_cap_blocked")
    assert cap({"A", "B"}, "C", 2) is True
    assert cap({"A", "B"}, "A", 2) is False  # 已在仓允许加仓
    assert cap({"A"}, "C", 2) is False


def test_pure_hedge_entry_filter_bypass_and_paired_entry():
    bypass = _load_ast_fn(
        ROOT / "strategies" / "GridBotBase.py", "pure_hedge_entry_filter_bypass"
    )
    assert bypass({"hedge_mode": True}) is True
    assert bypass({"hedge_mode": True, "hedge_require_paired_entry": False}) is True
    assert bypass({"hedge_mode": False, "hedge_require_paired_entry": True}) is False

    range_ok = _load_ast_fn(
        ROOT / "strategies" / "GridBotBase.py", "pure_hedge_entry_range_ok"
    )
    # 立即重开标记允许区间外重开
    assert range_ok(True, 10.0, 20.0, 25.0) is True
    assert range_ok(True, 0.0, 0.0, 25.0) is True
    # 无标记时必须在区间内
    assert range_ok(False, 10.0, 20.0, 15.0) is True
    assert range_ok(False, 10.0, 20.0, 25.0) is False
    assert range_ok(False, 0.0, 20.0, 15.0) is False

    paired = _load_ast_fn(
        ROOT / "strategies" / "HedgeGridBacktest.py",
        "pure_hedge_paired_entry_allowed",
    )
    assert paired(False, False, False) is True
    assert paired(True, True, False) is True   # 对侧已持仓
    assert paired(True, False, True) is True   # 对侧此刻可入场
    assert paired(True, False, False) is False  # 对侧不可入场 → 拒绝单腿


def test_pure_hedge_live_paired_entry_and_peer_ready_decision():
    paired = _load_ast_fn(
        ROOT / "strategies" / "GridBotBase.py", "pure_hedge_paired_entry_allowed"
    )
    assert paired(False, False, False) is True
    assert paired(True, True, False) is True
    assert paired(True, False, True) is True
    assert paired(True, False, False) is False

    decide = _load_ast_fn(
        ROOT / "strategies" / "GridBotBase.py", "pure_hedge_peer_ready_decision"
    )
    # 无记录 → 未知
    assert decide(None, "c1", 1000.0, 600.0) == (False, False, False)
    # 对侧已持仓
    assert decide({"open": True, "ready": False}, "c1", 1000.0, 600.0) == (True, True, True)
    # 同 K 线 ready 值
    assert decide({"candle": "c1", "ts": 900.0, "ready": True}, "c1", 1000.0, 600.0) == (False, True, True)
    assert decide({"candle": "c1", "ts": 900.0, "ready": False}, "c1", 1000.0, 600.0) == (False, False, True)
    # 不同 K 线但未过期仍采信 ready
    assert decide({"candle": "c0", "ts": 900.0, "ready": True}, "c1", 1000.0, 600.0) == (False, True, True)
    # 过期 → 未知
    assert decide({"candle": "c0", "ts": 100.0, "ready": True}, "c1", 1000.0, 600.0) == (False, False, False)


def test_live_hedge_peer_paired_entry_ok_uses_kv_readiness(kv_store):
    import time as _time

    tree = ast.parse((ROOT / "strategies" / "GridBotBase.py").read_text(encoding="utf-8"))
    cls = next(
        n for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "GridBotBase"
    )
    nodes = [
        n for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name == "_hedge_peer_paired_entry_ok"
    ]
    assert nodes
    paired = _load_ast_fn(
        ROOT / "strategies" / "GridBotBase.py", "pure_hedge_paired_entry_allowed"
    )
    decide = _load_ast_fn(
        ROOT / "strategies" / "GridBotBase.py", "pure_hedge_peer_ready_decision"
    )
    ns = {
        "ConfigManager": ConfigManager,
        "time": _time,
        "pure_hedge_peer_ready_decision": decide,
        "pure_hedge_paired_entry_allowed": paired,
    }
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "GridBotBase.py", "exec"), ns)  # noqa: S102
    fn = ns["_hedge_peer_paired_entry_ok"]

    class _Stub:
        def _hedge_shared_bounds_enabled(self):
            return True

        def _hedge_group(self):
            return "g1"

        def _hedge_peer_side(self):
            return "short"

        def _hedge_entry_ready_kv_key(self, pair, side=None):
            return f"hedge_entry_ready_g1_{side or 'long'}_{pair}"

        def _hedge_ready_max_age(self):
            return 600.0

    stub = _Stub()
    pair = "A/USDT:USDT"
    key = "hedge_entry_ready_g1_short_A/USDT:USDT"

    # 对侧未发布就绪状态 → 视为未就绪，拒绝单腿开仓
    assert fn(stub, pair, None, "c1") is False
    # 对侧就绪 → 允许
    kv_store[key] = {"candle": "c1", "ts": _time.time(), "ready": True, "open": False}
    assert fn(stub, pair, None, "c1") is True
    # 对侧不可入场 → 拒绝
    kv_store[key] = {"candle": "c1", "ts": _time.time(), "ready": False, "open": False}
    assert fn(stub, pair, None, "c1") is False
    # 对侧已持仓 → 允许（不是裸腿）
    kv_store[key] = {"candle": "c1", "ts": 0.0, "ready": False, "open": True}
    assert fn(stub, pair, None, "c1") is True


def test_pure_hedge_immediate_reentry_and_time_stop_source():
    reentry = _load_ast_fn(
        ROOT / "strategies" / "GridBotBase.py",
        "pure_hedge_immediate_reentry_enabled",
    )
    assert reentry({"hedge_mode": True, "restart_after_all_tp": True}) is True
    assert reentry({"hedge_mode": True, "restart_after_all_tp": False}) is False
    assert reentry({"hedge_mode": False, "restart_after_all_tp": True}) is False

    ts = _load_ast_fn(
        ROOT / "strategies" / "GridBotBase.py",
        "pure_grid_time_stop_cfg",
    )
    # 显式 time_stop → grid_time_stop
    cfg = ts({"time_stop": {"enable": True, "timeout_hours": 6, "slot_rule": "oldest"}}, {})
    assert cfg["source"] == "grid_time_stop"
    assert cfg["timeout_hours"] == 6.0
    # 仅对冲逆势护栏 → hedge_adverse_timeout
    cfg2 = ts({"time_stop": {"enable": False}}, {"adverse_max_hold_hours": 48.0})
    assert cfg2["source"] == "hedge_adverse_timeout"
    assert cfg2["slot_rule"] == "max_loss"
    assert ts({}, {}) == {}


def test_pure_hedge_adjust_bounds_for_price():
    fn = _load_ast_fn(
        ROOT / "strategies" / "GridBotBase.py",
        "pure_hedge_adjust_bounds_for_price",
    )
    # 区间内不动
    assert fn(100.0, 200.0, 150.0, step=5.0, trailing_up=True, trailing_down=True) == (
        100.0, 200.0, ""
    )
    # 向上突破缓冲带 → 按格上移并包含现价
    lo, hi, action = fn(
        100.0, 200.0, 218.0, step=5.0, trailing_up=True, trailing_down=True
    )
    assert action == "trailing_up"
    assert lo <= 218.0 <= hi
    # 向下突破 → 下移
    lo2, hi2, action2 = fn(
        100.0, 200.0, 82.0, step=5.0, trailing_up=True, trailing_down=True
    )
    assert action2 == "trailing_down"
    assert lo2 <= 82.0 <= hi2
    # 追踪关闭且区间外：补腿重锚（保持宽度、以现价居中）
    lo3, hi3, action3 = fn(
        100.0, 200.0, 260.0, step=5.0, trailing_up=False, trailing_down=False,
        allow_reanchor=True,
    )
    assert action3 == "repair_reanchor"
    assert (lo3, hi3) == (210.0, 310.0)
    # 追踪关闭且非补腿：不越界放行
    assert fn(
        100.0, 200.0, 260.0, step=5.0, trailing_up=False, trailing_down=False,
        allow_reanchor=False,
    ) == (100.0, 200.0, "")
    # 几何网格向上追踪
    lo4, hi4, action4 = fn(
        100.0, 200.0, 260.0, geometric=True, ratio=1.1,
        trailing_up=True, trailing_down=True,
    )
    assert action4 == "trailing_up"
    assert lo4 <= 260.0 <= hi4


def test_hedge_guard_and_pairing_defaults():
    assert GRID_DEFAULTS["hedge_leg_max_float_loss_ratio"] == 15.0
    assert GRID_DEFAULTS["hedge_leg_max_margin_ratio"] == 60.0
    assert GRID_DEFAULTS["hedge_adverse_max_hold_hours"] == 48.0
    assert GRID_DEFAULTS["hedge_naked_leg_max_minutes"] == 120
    assert GRID_DEFAULTS["hedge_net_exposure_band"] == 0.5
    assert GRID_DEFAULTS["hedge_portfolio_sl_enabled"] is False
    assert GRID_DEFAULTS["hedge_portfolio_sl_ratio"] == 8.0
    assert "hedge_naked_reentry_cooldown_min" not in GRID_DEFAULTS
    assert "hedge_require_paired_entry" not in GRID_DEFAULTS


def test_temp_hedge_meta_and_joint_config_include_guards(monkeypatch, tmp_path):
    from app.api import backtest as bt

    grid = {
        "hedge_mode": True, "hedge_group": "g1", "dynamic_whitelist": True,
        "hedge_pair_tp_enabled": True, "hedge_pair_tp_mode": "ratio",
        "hedge_pair_tp_ratio": 3.0,
        "hedge_portfolio_tp_enabled": False,
        "hedge_tp_switch": True,
        "hedge_portfolio_sl_enabled": True, "hedge_portfolio_sl_mode": "ratio",
        "hedge_portfolio_sl_ratio": 8.0, "hedge_portfolio_sl_amount": 80.0,
        "hedge_naked_leg_max_minutes": 120,
        "hedge_net_exposure_band": 0.5,
    }
    first_leg = {
        "pairs": ["A/USDT:USDT"], "max_pairs": 2, "scanner_enabled": True,
        "bot": {"id": 1, "strategyType": "grid", "tradingMode": "futures",
                "gridConfig": {"grid": grid}},
    }
    meta = bt._temp_hedge_combo_meta(first_leg)
    assert meta["portfolio_sl_enabled"] is True
    assert meta["portfolio_sl_mode"] == "ratio"
    assert meta["portfolio_sl_ratio"] == 8.0
    assert meta["naked_leg_max_minutes"] == 120.0
    assert meta["require_paired_entry"] is True
    assert meta["naked_remove_on_timeout"] is True
    assert meta["net_exposure_band"] == 0.5

    cfg = {"max_open_trades": 2, "dry_run_wallet": 500.0,
           "custom_params": {"config": {"grid": dict(grid)}}}
    written = {}
    monkeypatch.setattr(
        bt.ConfigService, "read_json", staticmethod(lambda p: cfg),
    )
    monkeypatch.setattr(
        bt.ConfigService, "write_json",
        staticmethod(lambda p, d: written.update(data=d)),
    )
    bt._prepare_hedge_joint_config(
        tmp_path / "long.json", tmp_path / "short.json",
        {"max_pairs": 2, "combo_close_enabled": True, "switch_enabled": True,
         "mode_label": "joint_switch"},
        tmp_path / "report.json",
    )
    combo = written["data"]["custom_params"]["hedge_combo"]
    assert combo["portfolio_sl_enabled"] is True
    assert combo["portfolio_sl_ratio"] == 8.0
    assert combo["naked_leg_max_minutes"] == 120.0
    assert combo["require_paired_entry"] is True
    assert combo["naked_remove_on_timeout"] is True
    assert combo["net_exposure_band"] == 0.5


def test_hedge_empty_pair_start_requires_group_whitelist_when_timed_swap_off(monkeypatch):
    grid = {
        "hedge_mode": True,
        "hedge_group": "g1",
        "dynamic_whitelist": True,
        "dynamic_whitelist_interval_hours": 0,
    }

    monkeypatch.setattr(
        ConfigManager, "get_bot_kv",
        classmethod(lambda cls, key, default=None: default),
    )
    # 空名单 + 关闭定时换币 + 无组快照 → 拒绝
    with pytest.raises(ValueError) as exc:
        bot_hedge._validate_hedge_empty_whitelist(
            grid, {"pair": [], "name": "g1-多"}
        )
    assert "已有对冲组白名单快照" in str(exc.value)

    # 空名单 + 关闭定时换币 + 已有组快照 → 允许
    def fake_get(cls, key, default=None):
        if key == "hedge_group_whitelist_g1":
            return {"whitelist": ["A/USDT:USDT"]}
        return default

    monkeypatch.setattr(ConfigManager, "get_bot_kv", classmethod(fake_get))
    bot_hedge._validate_hedge_empty_whitelist(grid, {"pair": [], "name": "g1-多"})

    # 空名单 + 开启定时换币（间隔>0）→ 允许
    monkeypatch.setattr(
        ConfigManager, "get_bot_kv",
        classmethod(lambda cls, key, default=None: default),
    )
    bot_hedge._validate_hedge_empty_whitelist(
        {**grid, "dynamic_whitelist_interval_hours": 2},
        {"pair": [], "name": "g1-多"},
    )

    # 非空名单 + 关闭定时换币 → 允许
    bot_hedge._validate_hedge_empty_whitelist(
        grid, {"pair": ["A/USDT:USDT"], "name": "g1-多"}
    )

    # 组名缺失时从机器人名称推导（组名-多）
    with pytest.raises(ValueError):
        bot_hedge._validate_hedge_empty_whitelist(
            {**grid, "hedge_group": ""}, {"pair": [], "name": "g2-多"}
        )


def test_report_counts_by_event_subtype(tmp_path):
    import json
    from app.api import backtest as bt

    report = {
        "trigger_count": 5,
        "pair_trigger_count": 99,  # 旧版把 naked_timeout 混入，应按 subtype 重算
        "portfolio_trigger_count": 99,
        "events": [
            {"level": "pair", "subtype": "take_profit", "pair": "A"},
            {"level": "pair", "subtype": "naked_timeout", "pair": "B"},
            {"level": "pair", "subtype": "naked_timeout", "pair": "C"},
            {"level": "portfolio", "subtype": "take_profit"},
            {"level": "portfolio", "subtype": "stop_loss"},
        ],
    }
    path = tmp_path / "combo.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    loaded = bt._load_hedge_combo_report(path)
    assert loaded["pair_trigger_count"] == 1
    assert loaded["naked_timeout_count"] == 2
    assert loaded["portfolio_trigger_count"] == 1
    assert loaded["portfolio_sl_count"] == 1
    assert loaded["trigger_count"] == 5


def test_report_hedge_optimal_score_and_portfolio_switch_semantics():
    from app.services.backtest_report import (
        _build_strategy_config_summary,
        _cfg_grid_rows,
        _format_strategy_config_lines,
    )

    configured_grid = {
        "hedge_mode": True,
        "scanner_optimal_min_score": 55,
        "hedge_optimal_min_score": 65,
        "scanner_accumulate": True,
        "hedge_pair_tp_enabled": True,
        "hedge_pair_tp_mode": "ratio",
        "hedge_pair_tp_ratio": 3.0,
        "hedge_tp_switch": True,
        "hedge_portfolio_tp_enabled": False,
        "hedge_portfolio_sl_enabled": True,
        "hedge_portfolio_sl_mode": "ratio",
        "hedge_portfolio_sl_ratio": 8.0,
        "hedge_naked_leg_max_minutes": 120,
        "hedge_net_exposure_band": 0.5,
        "hedge_leg_max_float_loss_ratio": 15.0,
        "hedge_leg_max_margin_ratio": 60.0,
        "hedge_adverse_max_hold_hours": 48.0,
    }
    rows = {r["label"]: r for r in _cfg_grid_rows(configured_grid, configured_grid)}
    assert rows["最优入选分"]["configured"] == "65"  # 对冲用 hedge_optimal_min_score 而非 55
    assert rows["单币对冲止盈"]["configured"] == "启用（3%）"
    assert rows["对冲组合止损"]["configured"] == "启用（8%）"
    assert rows["裸腿超时(分钟)"]["configured"] == "120min"

    bot = {
        "capital": 1000, "leverage": 10, "maxOpenTrades": 5,
        "tradingMode": "futures", "marginMode": "cross",
        "pair": [{"name": "A/USDT:USDT"}],
        "gridConfig": {"grid": configured_grid},
    }
    effective_config = {
        "trading_mode": "futures", "margin_mode": "cross",
        "dry_run_wallet": 1000, "leverage": 10, "stake_amount": 5,
        "max_open_trades": 10, "position_stacking": True,
        "strategy": "HedgeGridBacktest",
        "exchange": {"pair_whitelist": ["A/USDT:USDT"]},
        "custom_params": {
            "hedge_combo": {
                "target_profit": 0.0,
                "combo_close_enabled": True,
                "switch_enabled": True,
                "portfolio_tp_enabled": False,
                "portfolio_tp_switch": True,
                "pair_tp_enabled": True,
                "pair_tp_mode": "ratio",
                "pair_tp_ratio": 3.0,
                "pair_tp_switch": True,
                "tp_switch": True,
                "portfolio_sl_enabled": True,
                "portfolio_sl_mode": "ratio",
                "portfolio_sl_ratio": 8.0,
                "naked_leg_max_minutes": 120,
                "net_exposure_band": 0.5,
                "max_pairs": 5,
            },
            "hedge_legs": [
                {"side": "long", "custom_params": {"config": {"grid": configured_grid}},
                 "config": {"max_open_trades": 5}},
                {"side": "short", "custom_params": {"config": {"grid": configured_grid}},
                 "config": {"max_open_trades": 5}},
            ],
        },
    }
    hedge_meta = {
        "target_profit": 0.0, "combo_close_enabled": True, "switch_enabled": True,
        "max_pairs": 5,
        "pair_tp_enabled": True, "pair_tp_mode": "ratio", "pair_tp_ratio": 3.0,
        "pair_tp_switch": True, "tp_switch": True,
        "portfolio_tp_enabled": False, "portfolio_tp_switch": True,
        "portfolio_sl_enabled": True, "portfolio_sl_mode": "ratio",
        "portfolio_sl_ratio": 8.0,
        "naked_leg_max_minutes": 120, "net_exposure_band": 0.5,
    }
    summary = _build_strategy_config_summary(
        mode="hedge", strategy="HedgeGridBacktest",
        legs=[
            {"side": "long", "label": "多", "bot": bot, "configured_grid": configured_grid},
            {"side": "short", "label": "空", "bot": bot, "configured_grid": configured_grid},
        ],
        effective_config=effective_config, hedge=hedge_meta,
    )
    global_rows = {r["label"]: r for r in summary["groups"][0]["rows"]}
    # 止盈换币已合并为单一开关
    assert global_rows["止盈后换币"]["effective"] == "启用"
    assert global_rows["对冲组合止损"]["effective"] == "开启（8%）"
    text = "\n".join(_format_strategy_config_lines(summary))
    assert "止盈后换币: 启用" in text
    assert "对冲组合止损: 开启（8%）" in text
    assert "单币对冲止盈平仓: 启用" in text
    assert "对冲组合止盈平仓: 未启用" in text
    assert "联合止盈平仓" not in text
