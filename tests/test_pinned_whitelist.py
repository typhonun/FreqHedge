"""多因子手选常驻白名单（pinned_pairs）：演化/校验/配置生成对齐测试。"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "strategies"))


def test_pinned_defaults_parity():
    from app.core.defaults import GRID_DEFAULTS

    assert GRID_DEFAULTS["pinned_pairs"] == []
    text = (ROOT / "frontend" / "src" / "config" / "gridDefaults.js").read_text(encoding="utf-8")
    assert "pinned_pairs: []" in text


def test_evolve_whitelist_pinned_retained_and_slots_parity():
    pytest.importorskip("ccxt")
    from app.services.grid_scanner import evolve_whitelist as live
    from strategies.HistoricalScanner import evolve_whitelist as bt

    for fn in (live, bt):
        # pinned 恒保留且占用槽位：cap=3, pinned=1 → 扫描容量 2；
        # 即使高分候选 C 替换低分 B，扫描成员也始终不超过 2 个。
        wl, added = fn(
            ["P", "A", "B"],
            {"A": 60.0, "B": 50.0, "C": 95.0},
            set(),
            cap=3,
            mode="normal",
            target_count=3,
            optimal_min_score=55.0,
            pinned=["P"],
        )
        assert wl[0] == "P"
        assert len(wl) == 3 and set(wl[1:]) == {"A", "C"}
        assert added == ["C"]

        # pinned 不被替换/淘汰：即使无评分、滞回淘汰开启也恒保留。
        stale = {}
        wl, added = fn(
            ["P", "B"],
            {"B": 30.0, "C": 90.0},
            set(),
            cap=2,
            mode="normal",
            target_count=1,
            optimal_min_score=55.0,
            min_gain=0.0,
            evict_stale_rounds=1,
            evict_hysteresis=5.0,
            stale_counts=stale,
            pinned=["P"],
        )
        assert wl[0] == "P"
        assert "C" in wl and "B" not in wl
        assert "P" not in stale

        # 空基线 + pinned：pinned 仍被纳入并置于前。
        wl, added = fn(
            [],
            {"C": 90.0},
            set(),
            cap=2,
            mode="normal",
            target_count=1,
            optimal_min_score=55.0,
            pinned=["P"],
        )
        assert wl[0] == "P"
        assert "C" in wl

        # 全部槽位被 pinned 占满：不再新增扫描币。
        wl, added = fn(
            ["P1", "P2"],
            {"C": 99.0},
            set(),
            cap=2,
            mode="normal",
            target_count=1,
            optimal_min_score=55.0,
            pinned=["P1", "P2"],
        )
        assert wl == ["P1", "P2"] and added == []


def test_normalize_and_validate_pinned_pairs():
    from fastapi import HTTPException

    from app.services.bot_validation import (
        _normalize_pinned_pairs,
        _validate_pinned_pairs,
    )

    def _payload(**over):
        base = {
            "strategyType": "grid",
            "pairSelectionMode": "scanner",
            "enableLong": True,
            "enableShort": False,
            "maxOpenTrades": 3,
            "pair": [],
        }
        base.update(over.pop("base", {}))
        grid = {
            "smart_range_mode": "moderate",
            "pinned_pairs": ["ETH/USDT:USDT", "ETH/USDT:USDT", " BTC/USDT:USDT "],
        }
        grid.update(over.pop("grid", {}))
        return {"base": base, "gridConfig": {"grid": grid}}

    data = _normalize_pinned_pairs(_payload())
    assert data["gridConfig"]["grid"]["pinned_pairs"] == ["ETH/USDT:USDT", "BTC/USDT:USDT"]
    assert data["gridConfig"]["grid"]["pinned_pairs_short"] == []
    _validate_pinned_pairs(data)

    # 做空网格：做多字段清空，做空字段保留自己的常驻列表
    short = _normalize_pinned_pairs(
        _payload(
            base={"enableLong": False, "enableShort": True},
            grid={"pinned_pairs": [], "pinned_pairs_short": ["SOL/USDT:USDT"]},
        )
    )
    assert short["gridConfig"]["grid"]["pinned_pairs"] == []
    assert short["gridConfig"]["grid"]["pinned_pairs_short"] == ["SOL/USDT:USDT"]
    _validate_pinned_pairs(short)

    # 双向（both）：两个方向各自保留
    both = _normalize_pinned_pairs(
        _payload(
            base={"enableLong": True, "enableShort": True},
            grid={"pinned_pairs": ["ETH/USDT:USDT"], "pinned_pairs_short": ["SOL/USDT:USDT"]},
        )
    )
    assert both["gridConfig"]["grid"]["pinned_pairs"] == ["ETH/USDT:USDT"]
    assert both["gridConfig"]["grid"]["pinned_pairs_short"] == ["SOL/USDT:USDT"]

    # 对冲模式清空 pinned
    hedge = _normalize_pinned_pairs(_payload(base={"pairSelectionMode": "hedge"}, grid={"hedge_mode": True}))
    assert hedge["gridConfig"]["grid"]["pinned_pairs"] == []
    assert hedge["gridConfig"]["grid"]["pinned_pairs_short"] == []

    # 手动网格清空 pinned
    manual = _normalize_pinned_pairs(_payload(base={"pairSelectionMode": "manual"}, grid={"smart_range_mode": ""}))
    assert manual["gridConfig"]["grid"]["pinned_pairs"] == []
    assert manual["gridConfig"]["grid"]["pinned_pairs_short"] == []

    # 做空侧数量超过最大持仓数同样报错
    short_too_many = _normalize_pinned_pairs(
        _payload(
            base={"enableLong": False, "enableShort": True, "maxOpenTrades": 1},
            grid={"pinned_pairs_short": ["ETH/USDT:USDT", "BTC/USDT:USDT"]},
        )
    )
    with pytest.raises(HTTPException):
        _validate_pinned_pairs(short_too_many)

    # 数量超过最大持仓数报错
    too_many = _normalize_pinned_pairs(_payload(base={"maxOpenTrades": 1}))
    with pytest.raises(HTTPException):
        _validate_pinned_pairs(too_many)

    # 多因子无手选常驻时「网格平仓后入场」强制关闭
    no_pinned = _normalize_pinned_pairs(
        _payload(grid={"pinned_pairs": [], "restart_after_all_tp": True})
    )
    assert no_pinned["gridConfig"]["grid"]["restart_after_all_tp"] is False
    with_pinned = _normalize_pinned_pairs(
        _payload(grid={"pinned_pairs": ["ETH/USDT:USDT"], "restart_after_all_tp": True})
    )
    assert with_pinned["gridConfig"]["grid"]["restart_after_all_tp"] is True


def test_grid_pinned_pairs_helper():
    import ast

    tree = ast.parse((ROOT / "backend" / "app" / "api" / "bots.py").read_text(encoding="utf-8"))
    nodes = [
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "_grid_pinned_pairs"
    ]
    assert nodes
    ns = {}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "bots.py", "exec"), ns)  # noqa: S102
    fn = ns["_grid_pinned_pairs"]
    grid = {
        "pinned_pairs": ["ETH/USDT:USDT"],
        "pinned_pairs_short": ["SOL/USDT:USDT"],
        "hedge_mode": False,
    }
    assert fn(grid, "long") == ["ETH/USDT:USDT"]
    assert fn(grid, "short") == ["SOL/USDT:USDT"]
    assert fn({"pinned_pairs": ["ETH/USDT:USDT"], "hedge_mode": True}, "long") == []
    assert fn({"pinned_pairs": ["ETH/USDT:USDT"]}, "short") == []


def test_config_pair_whitelist_includes_pinned():
    pytest.importorskip("ccxt")
    from app.services.config_service import BASE_TEMPLATE, ConfigService

    base = {
        "name": "pinned-test",
        "pair": [],
        "capital": 1000,
        "stakeAmount": 1,
        "leverage": 5,
        "maxOpenTrades": 3,
        "dryRun": True,
        "enableLong": True,
        "enableShort": False,
        "hedgeMode": False,
        "tradingMode": "futures",
        "marginMode": "cross",
        "strategyType": "grid",
        "pairSelectionMode": "scanner",
    }
    grid_payload = {
        "grid": {
            "smart_range_mode": "moderate",
            "scanner_enabled": True,
            "dynamic_whitelist": True,
            "pinned_pairs": ["ETH/USDT:USDT"],
            "hedge_mode": False,
            "grid_count": 10,
            "spacing_algo": "arithmetic",
            "timeframe": "5m",
        }
    }
    cfg = ConfigService._build_config(
        bot_id=0,
        side="long",
        base=base,
        strategy_params=grid_payload,
        strategy_type="grid",
        template=BASE_TEMPLATE,
        port=8000,
    )
    whitelist = cfg["exchange"]["pair_whitelist"]
    assert "ETH/USDT:USDT" in whitelist

    # 做空侧不并入做多的 pinned（按方向区分）
    cfg_short = ConfigService._build_config(
        bot_id=0,
        side="short",
        base=base,
        strategy_params=grid_payload,
        strategy_type="grid",
        template=BASE_TEMPLATE,
        port=8000,
    )
    assert "ETH/USDT:USDT" not in cfg_short["exchange"]["pair_whitelist"]

    # 做空侧自己的 pinned_pairs_short 会并入 pair_whitelist
    grid_payload_short = {"grid": dict(grid_payload["grid"], pinned_pairs_short=["SOL/USDT:USDT"])}
    cfg_short2 = ConfigService._build_config(
        bot_id=0,
        side="short",
        base=base,
        strategy_params=grid_payload_short,
        strategy_type="grid",
        template=BASE_TEMPLATE,
        port=8000,
    )
    assert "SOL/USDT:USDT" in cfg_short2["exchange"]["pair_whitelist"]
    assert "ETH/USDT:USDT" not in cfg_short2["exchange"]["pair_whitelist"]
