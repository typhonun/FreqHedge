"""策略配置摘要（配置值 vs 实际生效值）报告测试。"""
from types import SimpleNamespace

from app.services.backtest_report import (
    _build_backtest_report_text,
    _build_strategy_config_summary,
    _format_strategy_config_lines,
)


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
    assert _row(groups, "global", "最大持仓数")["effective"] == "1"
    assert _row(groups, "leg_long_0", "网格数量")["configured"] == "30"
    assert _row(groups, "leg_long_0", "网格数量")["effective"] == "30"
    assert _row(groups, "leg_long_0", "动态加仓步长")["configured"] == "关"
    assert _row(groups, "leg_long_0", "每格止盈")["configured"] == "0.5%"
    assert _row(groups, "leg_long_0", "单交易对占用率")["configured"] == "开 (10%)"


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
                },
                {
                    "side": "short",
                    "custom_params": {"config": {"grid": short_effective}},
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
    max_open = _row(groups, "global", "最大持仓数")
    assert max_open["configured"] == "多 1 / 空 1"
    assert max_open["effective"] == "2"
    assert max_open["note"] == "两腿合并值"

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
    assert pair_tp["configured"].startswith("开")
    assert pair_tp["effective"] == "关"
    assert _row(groups, "leg_long_0", "动态白名单")["effective"] == "关"

    text = "\n".join(_format_strategy_config_lines(summary))
    assert "【策略配置】" in text
    assert "[全局配置]" in text
    assert "最大持仓数: 配置 多 1 / 空 1 | 实际生效 2（两腿合并值）" in text
    assert "动态加仓步长: 配置 开 (0.1) | 实际生效 开 (0.1)" in text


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
    assert "网格数量: 配置 25 | 实际生效 25" in report
