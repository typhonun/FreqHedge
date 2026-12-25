"""Phase 3 测试：HedgeGridBacktest 多对化与两级止盈回测对齐 + 多行情验证。"""
import ast
import json
from pathlib import Path

import pytest

from app.services import backtest_config

ROOT = Path(__file__).resolve().parent.parent


def _load_pure_helpers():
    tree = ast.parse(
        (ROOT / "strategies" / "HedgeGridBacktest.py").read_text(encoding="utf-8")
    )
    names = {"pure_hedge_threshold_hit", "pure_hedge_pair_round_profit"}
    nodes = [
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name in names
    ]
    assert {n.name for n in nodes} == names
    module = ast.Module(body=nodes, type_ignores=[])
    ns = {}
    exec(compile(module, "HedgeGridBacktest.py", "exec"), ns)  # noqa: S102
    return ns["pure_hedge_threshold_hit"], ns["pure_hedge_pair_round_profit"]


def _simulate_series(series, *, mode="amount", threshold=5.0, budget=100.0,
                     baseline=0.0):
    hit, round_profit = _load_pure_helpers()
    triggers = []
    base = baseline
    for idx, equity in enumerate(series):
        rp = round_profit(equity, base)
        if hit(mode, threshold, rp, budget):
            triggers.append((idx, round(rp, 4)))
            base = equity  # 触发后重置基线（对齐本轮增量口径）
    return triggers


def test_pure_threshold_hit_amount_and_ratio():
    hit, round_profit = _load_pure_helpers()
    assert hit("amount", 5.0, 4.99) is False
    assert hit("amount", 5.0, 5.0) is True
    # ratio 相对预算：预算 1000，阈值 1% → 10 USDT
    assert hit("ratio", 1.0, 9.9, 1000.0) is False
    assert hit("ratio", 1.0, 10.0, 1000.0) is True
    assert hit("ratio", 1.0, 100.0, 0.0) is False  # 预算非法不触发
    assert hit("amount", 0.0, 100.0) is False  # 0=关闭
    assert round_profit(12.5, 2.5) == 10.0


def test_multi_regime_range_triggers_and_resets():
    # 震荡行情：组合权益多次越过阈值，触发后重置基线可再次触发
    triggers = _simulate_series([0.0, 2.0, 6.0, 6.0, 8.0, 12.0], threshold=5.0)
    assert triggers == [(2, 6.0), (5, 6.0)]


def test_multi_regime_uptrend_does_not_false_trigger():
    # 单边上涨：顺势腿有界止盈、逆势腿浮亏扩大，组合权益走低 → 不应误触发止盈
    triggers = _simulate_series(
        [-1.0, -3.0, -6.0, -10.0, -15.0, -22.0], threshold=5.0
    )
    assert triggers == []


def test_multi_regime_multi_pair_independent_and_ratio_budget():
    # 多对并行：仅达标的交易对触发，互不影响
    pair_a = _simulate_series([0.0, 3.0, 6.0], threshold=5.0)
    pair_b = _simulate_series([0.0, 1.0, 2.0], threshold=5.0)
    assert pair_a == [(2, 6.0)]
    assert pair_b == []

    # ratio 模式：组合总资金 1000、3 对 → 每对预算 333.33，阈值 1% ≈ 3.333
    budget = 1000.0 / 3
    assert _simulate_series([0.0, 3.2], mode="ratio", threshold=1.0, budget=budget) == []
    assert _simulate_series([0.0, 3.4], mode="ratio", threshold=1.0, budget=budget) == [
        (1, 3.4)
    ]


def _grid(**overrides):
    grid = {
        "hedge_mode": True,
        "dynamic_whitelist": True,
        "hedge_group": "g1",
        "hedge_peer_id": 2,
        "hedge_side": "long",
        "hedge_pair_tp_enabled": True,
        "hedge_pair_tp_mode": "ratio",
        "hedge_pair_tp_ratio": 2.0,
        "hedge_pair_tp_amount": 10.0,
        "hedge_pair_tp_switch": True,
        "hedge_portfolio_tp_enabled": False,
        "hedge_portfolio_tp_mode": "amount",
        "hedge_portfolio_tp_ratio": 3.0,
        "hedge_portfolio_tp_amount": 20.0,
        "hedge_portfolio_tp_switch": False,
    }
    grid.update(overrides)
    return grid


def test_hedge_backtest_plan_multi_pair_two_level_tp(monkeypatch):
    long_bot = {
        "id": 1,
        "name": "g1-多",
        "pair": ["A/USDT:USDT", "B/USDT:USDT", "C/USDT:USDT"],
        "maxOpenTrades": 3,
        "gridConfig": {"grid": _grid(hedge_side="long")},
    }
    short_bot = {
        "id": 2,
        "name": "g1-空",
        "pair": ["A/USDT:USDT", "B/USDT:USDT", "C/USDT:USDT"],
        "maxOpenTrades": 3,
        "gridConfig": {"grid": _grid(
            hedge_side="short",
            hedge_portfolio_tp_enabled=True,
            hedge_portfolio_tp_mode="amount",
            hedge_portfolio_tp_amount=20.0,
            hedge_portfolio_tp_switch=True,
        )},
    }
    monkeypatch.setattr(
        "app.services.bot_manager.BotManager.get",
        classmethod(lambda cls, bid: short_bot if int(bid) == 2 else long_bot),
    )
    monkeypatch.setattr(
        backtest_config, "_combo_group_for_bot_ids",
        lambda ids: None,
    )
    plan = backtest_config._hedge_backtest_plan(long_bot, 1)
    hedge = plan["hedge"]
    assert plan["mode"] == "joint"
    assert hedge["max_pairs"] == 3
    assert hedge["scanner_enabled"] is True
    assert hedge["pair_tp_enabled"] is True
    assert hedge["pair_tp_mode"] == "ratio"
    assert hedge["pair_tp_ratio"] == 2.0
    assert hedge["pair_tp_switch"] is True
    # 两腿需同时开启才启用组合止盈（short 开启、long 未开启 → False）
    assert hedge["portfolio_tp_enabled"] is False
    assert hedge["switch_enabled"] is True  # pair switch 触发 joint 模式
    assert hedge["pairs"] == ["A/USDT:USDT", "B/USDT:USDT", "C/USDT:USDT"]
    assert hedge["mode_label"] == "joint_switch"


def test_prepare_hedge_joint_config_two_level_tp(monkeypatch, tmp_path):
    from app.api import backtest as bt

    long_cfg = {
        "max_open_trades": 3,
        "dry_run_wallet": 500.0,
        "custom_params": {"config": {"grid": _grid(
            hedge_side="long",
            hedge_portfolio_tp_enabled=True,
            hedge_portfolio_tp_mode="amount",
            hedge_portfolio_tp_amount=20.0,
            hedge_portfolio_tp_switch=True,
        )}},
    }
    short_cfg = {
        "max_open_trades": 3,
        "dry_run_wallet": 500.0,
        "custom_params": {"config": {"grid": _grid(
            hedge_side="short",
            hedge_portfolio_tp_enabled=True,
            hedge_portfolio_tp_mode="amount",
            hedge_portfolio_tp_amount=20.0,
            hedge_portfolio_tp_switch=True,
        )}},
    }
    written = {}
    monkeypatch.setattr(
        bt.ConfigService, "read_json",
        staticmethod(lambda p: long_cfg if "long" in str(p) else short_cfg),
    )
    monkeypatch.setattr(
        bt.ConfigService, "write_json",
        staticmethod(lambda p, d: written.update({"path": p, "data": d})),
    )
    hedge_meta = {
        "group_name": "g1",
        "target_profit": 0.0,
        "combo_close_enabled": True,
        "switch_enabled": True,
        "mode_label": "joint_switch",
    }
    out = bt._prepare_hedge_joint_config(
        tmp_path / "long.json", tmp_path / "short.json", hedge_meta,
        tmp_path / "report.json",
    )
    assert out == tmp_path / "long_hedge_joint.json"
    data = written["data"]
    combo = data["custom_params"]["hedge_combo"]
    assert combo["max_pairs"] == 3
    assert combo["pair_tp_enabled"] is True
    assert combo["pair_tp_mode"] == "ratio"
    assert combo["pair_tp_ratio"] == 2.0
    assert combo["pair_tp_switch"] is True
    # 组合止盈两腿一致开启
    assert combo["portfolio_tp_enabled"] is True
    assert combo["portfolio_tp_mode"] == "amount"
    assert combo["portfolio_tp_amount"] == 20.0
    assert combo["portfolio_tp_switch"] is True
    # 合并顶层持仓上限 = 两腿之和（每腿 3 对）
    assert data["max_open_trades"] == 6
    assert data["strategy"] == "HedgeGridBacktest"


def test_hedge_summary_shows_max_pairs_and_two_level_tp():
    from app.services.backtest_report import (
        _build_strategy_config_summary,
        _format_strategy_config_lines,
    )

    long_grid = _grid(hedge_side="long")
    short_grid = _grid(
        hedge_side="short",
        hedge_portfolio_tp_enabled=True,
        hedge_portfolio_tp_mode="amount",
        hedge_portfolio_tp_amount=20.0,
        hedge_portfolio_tp_switch=True,
    )
    long_bot = {
        "capital": 1000, "leverage": 5, "maxOpenTrades": 3,
        "tradingMode": "futures", "marginMode": "cross",
        "pair": [{"name": "A/USDT:USDT"}],
        "gridConfig": {"grid": long_grid},
    }
    short_bot = {**long_bot, "gridConfig": {"grid": short_grid}}
    effective_config = {
        "trading_mode": "futures", "margin_mode": "cross",
        "dry_run_wallet": 2000, "leverage": 5, "stake_amount": 14.2,
        "max_open_trades": 6, "position_stacking": True,
        "strategy": "HedgeGridBacktest",
        "exchange": {"pair_whitelist": ["A/USDT:USDT", "B/USDT:USDT", "C/USDT:USDT"]},
        "custom_params": {
            "hedge_combo": {
                "target_profit": 0.0,
                "combo_close_enabled": True,
                "switch_enabled": True,
                "max_pairs": 3,
                "pair_tp_enabled": True,
                "pair_tp_mode": "ratio",
                "pair_tp_ratio": 2.0,
                "pair_tp_amount": 10.0,
                "pair_tp_switch": True,
                "portfolio_tp_enabled": True,
                "portfolio_tp_mode": "amount",
                "portfolio_tp_ratio": 0.0,
                "portfolio_tp_amount": 20.0,
                "portfolio_tp_switch": True,
            },
            "hedge_legs": [
                {"side": "long", "custom_params": {"config": {"grid": long_grid}},
                 "config": {"max_open_trades": 3}},
                {"side": "short", "custom_params": {"config": {"grid": short_grid}},
                 "config": {"max_open_trades": 3}},
            ],
        },
    }
    hedge_meta = {
        "target_profit": 0.0,
        "combo_close_enabled": True,
        "switch_enabled": True,
        "max_pairs": 3,
        "pair_tp_enabled": True,
        "pair_tp_mode": "ratio",
        "pair_tp_ratio": 2.0,
        "pair_tp_amount": 10.0,
        "pair_tp_switch": True,
        "portfolio_tp_enabled": True,
        "portfolio_tp_mode": "amount",
        "portfolio_tp_ratio": 0.0,
        "portfolio_tp_amount": 20.0,
        "portfolio_tp_switch": True,
    }
    summary = _build_strategy_config_summary(
        mode="hedge",
        strategy="HedgeGridBacktest",
        legs=[
            {"side": "long", "label": "多", "bot": long_bot, "configured_grid": long_grid},
            {"side": "short", "label": "空", "bot": short_bot, "configured_grid": short_grid},
        ],
        effective_config=effective_config,
        hedge=hedge_meta,
    )
    groups = summary["groups"]
    global_rows = {row["label"]: row for row in groups[0]["rows"]}

    max_pairs = global_rows["最大对冲对数"]
    assert max_pairs["configured"] == "多 3 / 空 3"
    assert max_pairs["effective"] == "3"
    assert "多/空两腿" in max_pairs["note"]

    assert global_rows["单币对冲止盈"]["effective"] == "开启（2%）"
    assert global_rows["单币止盈换币"]["effective"] == "启用"
    assert global_rows["对冲组合止盈"]["effective"] == "开启（20 USDT）"
    assert global_rows["对冲组合止盈换币"]["effective"] == "启用"

    text = "\n".join(_format_strategy_config_lines(summary))
    assert "最大对冲对数" in text
    assert "单币对冲止盈" in text
    assert "对冲组合止盈" in text


def test_prepare_hedge_joint_config_max_pairs_follows_bot(monkeypatch, tmp_path):
    from app.api import backtest as bt

    # 腿配置缺失 max_open_trades 时，回退 hedge_meta.max_pairs（来自 bot.maxOpenTrades）
    long_cfg = {
        "dry_run_wallet": 500.0,
        "custom_params": {"config": {"grid": _grid(hedge_side="long")}},
    }
    short_cfg = {
        "dry_run_wallet": 500.0,
        "custom_params": {"config": {"grid": _grid(hedge_side="short")}},
    }
    written = {}
    monkeypatch.setattr(
        bt.ConfigService, "read_json",
        staticmethod(lambda p: long_cfg if "long" in str(p) else short_cfg),
    )
    monkeypatch.setattr(
        bt.ConfigService, "write_json",
        staticmethod(lambda p, d: written.update({"path": p, "data": d})),
    )
    bt._prepare_hedge_joint_config(
        tmp_path / "long.json", tmp_path / "short.json",
        {"max_pairs": 4, "combo_close_enabled": True, "switch_enabled": True,
         "mode_label": "joint_switch"},
        tmp_path / "report.json",
    )
    assert written["data"]["custom_params"]["hedge_combo"]["max_pairs"] == 4


def test_load_hedge_combo_report_two_level_events(tmp_path):
    from app.api import backtest as bt

    report = {
        "target_profit": 0.0,
        "group_name": "g1",
        "trigger_count": 2,
        "pair_trigger_count": 1,
        "portfolio_trigger_count": 1,
        "max_pairs": 3,
        "pair_tp_enabled": True,
        "pair_tp_mode": "ratio",
        "pair_tp_ratio": 2.0,
        "pair_tp_amount": 10.0,
        "pair_tp_switch": True,
        "portfolio_tp_enabled": True,
        "portfolio_tp_mode": "amount",
        "portfolio_tp_ratio": 0.0,
        "portfolio_tp_amount": 20.0,
        "portfolio_tp_switch": True,
        "combo_close_enabled": True,
        "switch_enabled": True,
        "events": [
            {"level": "pair", "pair": "A/USDT:USDT", "round_profit": 6.0},
            {"level": "portfolio", "round_profit": 21.0},
        ],
    }
    path = tmp_path / "combo.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    loaded = bt._load_hedge_combo_report(path)
    assert loaded is not None
    assert loaded["max_pairs"] == 3
    assert loaded["pair_tp_enabled"] is True
    assert loaded["portfolio_tp_enabled"] is True
    assert loaded["pair_trigger_count"] == 1
    assert loaded["portfolio_trigger_count"] == 1
    assert len(loaded["events"]) == 2
    assert "两级止盈" in loaded["note"]
