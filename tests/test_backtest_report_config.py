"""策略配置摘要（配置值 vs 实际生效值）报告测试。"""
import ast
from pathlib import Path
from types import SimpleNamespace

from app.services.backtest_report import (
    _build_backtest_report_text,
    _build_strategy_config_summary,
    _format_strategy_config_lines,
    _merge_wallet_equity_curves,
    _unified_wallet_equity,
)

ROOT = Path(__file__).resolve().parent.parent


def _load_schedule_same_bar_signals():
    tree = ast.parse((ROOT / "strategies" / "HedgeGridBacktest.py").read_text(encoding="utf-8"))
    nodes = [
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "_schedule_same_bar_signals"
    ]
    assert len(nodes) == 1
    namespace = {}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "HedgeGridBacktest.py", "exec"), namespace)  # noqa: S102
    return namespace["_schedule_same_bar_signals"]


def _grid(**overrides):
    grid = {
        "grid_count": 20,
        "max_open_grids": 10,
        "spacing_algo": "arithmetic",
        "grid_mode": "classic",
        "tp_per_grid_pct": 0.5,
        "start_mode": "immediate",
        "smart_range_mode": "moderate",
        "lower_price": 0,
        "upper_price": 0,
        "dynamic_step_enable": True,
        "dynamic_step_factor": 0.1,
        "add_size_decay_enable": False,
        "add_size_decay_factor": 0.9,
        "add_cooldown_minutes": 10,
        "pair_margin_limit_enable": True,
        "pair_margin_ratio": 10,
        "total_margin_limit_enable": False,
        "elastic_slots": {"enable": False},
        "pair_tp_enabled": False,
        "time_stop": {"enable": True, "timeout_hours": 48},
        "stop_below_lower": True,
        "stop_above_upper": False,
        "restart_after_all_tp": False,
        "adaptive_range_enable": False,
        "trailing_up": False,
        "trailing_down": False,
        "dynamic_amount_enable": False,
        "trend_filter": {"enabled": True},
        "scanner_volume_top_n": 200,
        "scanner_mcap_top_n": 200,
        "scanner_target_long": 1,
        "scanner_target_short": 1,
        "scanner_accumulate": False,
        "dynamic_whitelist": True,
        "hedge_joint_switch": True,
    }
    grid.update(overrides)
    return grid


def _row(groups, group_key, label):
    group = next(g for g in groups if g["key"] == group_key)
    return next(row for row in group["rows"] if row["label"] == label)


def test_single_grid_config_summary_shows_configured_and_effective():
    configured_grid = _grid(grid_count=30, dynamic_step_enable=False)
    effective_grid = _grid(grid_count=30, dynamic_step_enable=False)
    bot = {
        "capital": 1000,
        "leverage": 5,
        "maxOpenTrades": 1,
        "tradingMode": "futures",
        "marginMode": "cross",
        "pair": [{"name": "NIGHT/USDT:USDT"}],
        "gridConfig": {"grid": configured_grid},
    }
    effective_config = {
        "trading_mode": "futures",
        "margin_mode": "cross",
        "dry_run_wallet": 1000,
        "leverage": 5,
        "stake_amount": 50,
        "max_open_trades": 1,
        "position_stacking": False,
        "strategy": "GridBotLong",
        "exchange": {"pair_whitelist": ["NIGHT/USDT:USDT"]},
        "custom_params": {"config": {"grid": effective_grid}},
    }
    summary = _build_strategy_config_summary(
        mode="single",
        strategy="GridBotLong",
        side="long",
        legs=[{
            "side": "long",
            "label": "long",
            "bot": bot,
            "configured_grid": configured_grid,
        }],
        effective_config=effective_config,
    )

    groups = summary["groups"]
    assert [g["key"] for g in groups] == ["global", "leg_long_0"]
    assert _row(groups, "global", "最大持仓数(全局)")["effective"] == "1"
    assert _row(groups, "leg_long_0", "网格数量")["configured"] == "30"
    assert _row(groups, "leg_long_0", "网格数量")["effective"] == "30"
    assert _row(groups, "leg_long_0", "动态加仓步长")["configured"] == "未启用"
    assert _row(groups, "leg_long_0", "每格止盈")["configured"] == "0.5%"
    assert _row(groups, "leg_long_0", "单交易对占用率")["configured"] == "启用 (10%)"


def test_hedge_config_summary_marks_merged_and_forced_effective_values():
    long_configured = _grid(grid_count=20, pair_tp_enabled=True)
    short_configured = _grid(grid_count=12, pair_tp_enabled=True)
    long_effective = _grid(grid_count=20, pair_tp_enabled=False, dynamic_whitelist=False)
    short_effective = _grid(grid_count=12, pair_tp_enabled=False, dynamic_whitelist=False)
    long_bot = {
        "capital": 1000,
        "leverage": 5,
        "maxOpenTrades": 1,
        "tradingMode": "futures",
        "marginMode": "cross",
        "pair": [{"name": "NIGHT/USDT:USDT"}],
        "gridConfig": {"grid": long_configured},
    }
    short_bot = {
        "capital": 1000,
        "leverage": 5,
        "maxOpenTrades": 1,
        "tradingMode": "futures",
        "marginMode": "cross",
        "pair": [{"name": "NIGHT/USDT:USDT"}],
        "gridConfig": {"grid": short_configured},
    }
    effective_config = {
        "trading_mode": "futures",
        "margin_mode": "cross",
        "dry_run_wallet": 2000,
        "leverage": 5,
        "stake_amount": 14.2,
        "max_open_trades": 2,
        "position_stacking": True,
        "strategy": "HedgeGridBacktest",
        "exchange": {"pair_whitelist": ["NIGHT/USDT:USDT", "SPX/USDT:USDT"]},
        "custom_params": {
            "hedge_combo": {
                "target_profit": 3.0,
                "combo_close_enabled": True,
                "switch_enabled": True,
            },
            "hedge_legs": [
                {
                    "side": "long",
                    "custom_params": {"config": {"grid": long_effective}},
                    "config": {"stake_amount": 10, "leverage": 3, "max_open_trades": 1},
                },
                {
                    "side": "short",
                    "custom_params": {"config": {"grid": short_effective}},
                    "config": {"stake_amount": 20, "leverage": 5, "max_open_trades": 1},
                },
            ],
        },
    }
    summary = _build_strategy_config_summary(
        mode="hedge",
        strategy="HedgeGridBacktest",
        legs=[
            {
                "side": "long",
                "label": "机器人-多-long",
                "bot": long_bot,
                "configured_grid": long_configured,
            },
            {
                "side": "short",
                "label": "机器人-空-short",
                "bot": short_bot,
                "configured_grid": short_configured,
            },
        ],
        effective_config=effective_config,
        hedge={
            "target_profit": 3.0,
            "combo_close_enabled": True,
            "switch_enabled": True,
        },
    )

    groups = summary["groups"]
    assert [g["key"] for g in groups] == ["global", "leg_long_0", "leg_short_1"]
    max_open = _row(groups, "global", "最大持仓数(全局)")
    assert max_open["configured"] == "多 1 / 空 1"
    assert max_open["effective"] == "2"
    assert max_open["note"] == "单腿按各自配置"
    assert _row(groups, "global", "杠杆")["effective"] == "多 3 / 空 5"
    assert _row(groups, "global", "每格金额")["effective"] == "多 10 / 空 20"

    wallet = _row(groups, "global", "初始资金/钱包")
    assert wallet["configured"] == "1000 + 1000 = 2000"
    assert wallet["effective"] == "2000"
    assert wallet["note"] == "两腿共享钱包合计"

    pairs = _row(groups, "global", "交易对模式")
    assert pairs["effective"] == "扫描器 2 个候选"
    assert "非固定单币" in pairs["note"]

    assert _row(groups, "leg_long_0", "网格数量")["configured"] == "20"
    assert _row(groups, "leg_short_1", "网格数量")["configured"] == "12"
    pair_tp = _row(groups, "leg_long_0", "单币止盈")
    assert pair_tp["configured"].startswith("启用")
    assert pair_tp["effective"] == "未启用"
    assert _row(groups, "leg_long_0", "动态白名单")["effective"] == "未启用"

    text = "\n".join(_format_strategy_config_lines(summary))
    assert "【策略配置】" in text
    assert "[全局配置]" in text
    assert "最大持仓数(全局): 2（单腿按各自配置）" in text
    assert "每格金额: 多 10 / 空 20" in text
    assert "动态加仓步长: 启用 (0.1)" in text
    assert "配置 " not in text and "实际生效" not in text


def test_report_text_includes_strategy_config_section():
    summary = _build_strategy_config_summary(
        mode="single",
        strategy="GridBotLong",
        side="long",
        legs=[{
            "side": "long",
            "label": "long",
            "bot": {
                "capital": 1000,
                "leverage": 5,
                "maxOpenTrades": 1,
                "tradingMode": "futures",
                "marginMode": "cross",
                "pair": [{"name": "NIGHT/USDT:USDT"}],
            },
            "configured_grid": _grid(grid_count=25),
        }],
        effective_config={
            "trading_mode": "futures",
            "margin_mode": "cross",
            "dry_run_wallet": 1000,
            "leverage": 5,
            "stake_amount": 40,
            "max_open_trades": 1,
            "strategy": "GridBotLong",
            "exchange": {"pair_whitelist": ["NIGHT/USDT:USDT"]},
            "custom_params": {"config": {"grid": _grid(grid_count=25)}},
        },
    )
    job = SimpleNamespace(
        bot_id=7,
        job_id="job123",
        result={
            "summary": {},
            "trades": [],
            "config": {
                "side": "long",
                "timeframe": "5m",
                "timerange": "20250101-20250102",
                "strategy": "GridBotLong",
                "strategy_config": summary,
            },
            "result_file": None,
        },
    )
    report = _build_backtest_report_text(job)
    assert "【策略配置】" in report
    assert "网格数量: 25" in report


def test_schedule_same_bar_signals_delays_other_side_by_one_bar():
    schedule = _load_schedule_same_bar_signals()

    out_long, out_short = schedule([1, 0, 0], [1, 0, 0])
    assert out_long == [1, 0, 0]
    assert out_short == [0, 1, 0]

    out_long, out_short = schedule([1, 1, 1], [1, 1, 1])
    assert out_long == [1, 0, 1]
    assert out_short == [0, 1, 0]
    assert all(not (l and s) for l, s in zip(out_long, out_short))

    out_long, out_short = schedule([1, 0, 1], [0, 1, 0])
    assert out_long == [1, 0, 1]
    assert out_short == [0, 1, 0]


def test_hedge_switch_report_does_not_show_fixed_pair():
    job = SimpleNamespace(
        bot_id=33,
        job_id="job456",
        result={
            "summary": {},
            "trades": [],
            "config": {
                "side": "hedge",
                "timeframe": "5m",
                "timerange": "20250101-20250102",
                "strategy": "HedgeGridBacktest",
            },
            "hedge": {
                "mode": "joint_switch",
                "pair_mode": "switch_scan",
                "pair": None,
                "switch_enabled": True,
                "combo_close_enabled": True,
                "target_profit": 3.0,
                "legs": [],
                "combo_replay": {"events": [], "trigger_count": 0},
            },
            "result_file": None,
        },
    )
    report = _build_backtest_report_text(job)
    assert "扫描换币" in report
    assert "固定交易对: NIGHT/USDT:USDT" not in report


def test_unified_wallet_equity_forward_fills_missing_adjustment():
    import pandas as pd

    df = pd.DataFrame([
        {"date": "2026-01-01 00:00:00+00:00", "total_quote": 1000.0},
        {"date": "2026-01-01 00:05:00+00:00", "total_quote": 1000.0},
        {"date": "2026-01-01 00:05:00+00:00", "total_quote": -100.0},
        # 子钱包行缺失：仅剩主行，应沿用上一 adj=-100，而不是跳到 1000
        {"date": "2026-01-01 00:10:00+00:00", "total_quote": 1000.0},
        {"date": "2026-01-01 00:15:00+00:00", "total_quote": 1000.0},
        {"date": "2026-01-01 00:15:00+00:00", "total_quote": -50.0},
        # 结算尾点：与前一点仅差 1 微秒、主行跳到最终结算值，直接取主行
        {"date": "2026-01-01 00:15:00.000001+00:00", "total_quote": 950.0},
    ])
    df["date"] = pd.to_datetime(df["date"], utc=True, format="mixed")
    curve = _unified_wallet_equity(df)
    assert curve.tolist() == [1000.0, 900.0, 900.0, 950.0, 950.0]


def test_merge_wallet_equity_curves_forward_fills_timestamps():
    long_curve = [
        {"time": 1, "balance": 100.0},
        {"time": 3, "balance": 110.0},
        {"time": 5, "balance": 120.0},
    ]
    short_curve = [
        {"time": 2, "balance": 50.0},
        {"time": 4, "balance": 55.0},
    ]
    merged = _merge_wallet_equity_curves(long_curve, short_curve)
    assert merged == [
        {"time": 1.0, "balance": 150.0},
        {"time": 2.0, "balance": 150.0},
        {"time": 3.0, "balance": 160.0},
        {"time": 4.0, "balance": 165.0},
        {"time": 5.0, "balance": 175.0},
    ]
