"""对冲最优筛选模式测试：多选/最优筛选、评分门槛标定、空白名单启动、回测同口径。"""
import ast
from pathlib import Path

import numpy as np
import pytest

from app.core.config_manager import ConfigManager
from app.core.defaults import GRID_DEFAULTS, HEDGE_OPTIMAL_MIN_SCORE
from app.services import bot_hedge
from app.services.bot_validation import _initialize_empty_scanner_whitelist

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


def test_resolve_optimal_min_score_hedge_and_normal():
    # 对冲默认 65（独立标定）
    assert bot_hedge._resolve_optimal_min_score({}, True, 65.0, 55.0) == 65.0
    # 对冲显式配置优先
    assert bot_hedge._resolve_optimal_min_score(
        {"hedge_optimal_min_score": 72}, True, 65.0, 55.0
    ) == 72.0
    # 旧配置只有 scanner_optimal_min_score 时回退
    assert bot_hedge._resolve_optimal_min_score(
        {"scanner_optimal_min_score": 58}, True, 65.0, 55.0
    ) == 58.0
    # 非对冲仍用 scanner_optimal_min_score
    assert bot_hedge._resolve_optimal_min_score({}, False, 65.0, 55.0) == 55.0
    # 非法/越界夹取
    assert bot_hedge._resolve_optimal_min_score(
        {"hedge_optimal_min_score": "abc"}, True, 65.0, 55.0
    ) == 65.0
    assert bot_hedge._resolve_optimal_min_score(
        {"hedge_optimal_min_score": 200}, True, 65.0, 55.0
    ) == 100.0
    assert bot_hedge._resolve_optimal_min_score(
        {"hedge_optimal_min_score": -5}, True, 65.0, 55.0
    ) == 0.0


def test_evolve_hedge_whitelist_accumulate_one_per_round_with_threshold():
    scores = {"A": 70.0, "B": 50.0, "C": 80.0, "D": 66.0}

    # 第 1 轮：只加最高分且达标的 1 个（C=80）
    wl1, added1 = bot_hedge._evolve_hedge_whitelist(
        [], scores, set(), cap=3,
        mode="accumulate", target_count=3, optimal_min_score=65.0,
    )
    assert wl1 == ["C"] and added1 == ["C"]

    # 第 2 轮：再加下一个达标最高分 A=70（C 仍在白名单）
    wl2, added2 = bot_hedge._evolve_hedge_whitelist(
        wl1, scores, set(), cap=3,
        mode="accumulate", target_count=3, optimal_min_score=65.0,
    )
    assert wl2 == ["C", "A"] and added2 == ["A"]

    # 第 3 轮：再加 D=66
    wl3, added3 = bot_hedge._evolve_hedge_whitelist(
        wl2, scores, set(), cap=3,
        mode="accumulate", target_count=3, optimal_min_score=65.0,
    )
    assert wl3 == ["C", "A", "D"] and added3 == ["D"]

    # 第 4 轮：容量已满，B=50 未达标 → 不新增
    wl4, added4 = bot_hedge._evolve_hedge_whitelist(
        wl3, scores, set(), cap=3,
        mode="accumulate", target_count=3, optimal_min_score=65.0,
    )
    assert wl4 == ["C", "A", "D"] and added4 == []


def test_evolve_hedge_whitelist_accumulate_no_qualified_keeps_empty():
    wl, added = bot_hedge._evolve_hedge_whitelist(
        [], {"B": 50.0}, set(), cap=2,
        mode="accumulate", target_count=2, optimal_min_score=65.0,
    )
    assert wl == [] and added == []


def test_evolve_hedge_whitelist_normal_enforces_threshold():
    # 选币门槛 = 开仓门槛：普通模式同样只纳入 >= optimal_min_score 的候选
    wl, added = bot_hedge._evolve_hedge_whitelist(
        [], {"A": 70.0, "B": 50.0, "C": 80.0}, set(), cap=3,
        mode="normal", target_count=3,
    )
    assert wl == ["C", "A"]
    assert added == ["C", "A"]

    # 门槛降低到 40 时 B=50 才可入选
    wl2, added2 = bot_hedge._evolve_hedge_whitelist(
        [], {"A": 70.0, "B": 50.0, "C": 80.0}, set(), cap=3,
        mode="normal", target_count=3, optimal_min_score=40.0,
    )
    assert wl2 == ["C", "A", "B"]
    assert added2 == ["C", "A", "B"]


def test_evolve_hedge_whitelist_accumulate_pins_open_pairs():
    scores = {"A": 40.0, "B": 90.0, "C": 80.0}
    wl, added = bot_hedge._evolve_hedge_whitelist(
        ["A"], scores, {"A"}, cap=2,
        mode="accumulate", target_count=2, optimal_min_score=65.0,
    )
    # A 持仓钉住，虽分低也不被替换；本轮只加 B
    assert "A" in wl and added == ["B"]


def test_initialize_empty_scanner_whitelist_supports_hedge(kv_store):
    data = {
        "base": {
            "pairSelectionMode": "hedge",
            "pair": [],
            "enableLong": True,
            "enableShort": True,
        }
    }
    _initialize_empty_scanner_whitelist(7, data)
    assert kv_store["grid_whitelist_state_7_long"] == {
        "whitelist": [], "pinned_pairs": [],
    }
    assert kv_store["grid_whitelist_state_7_short"] == {
        "whitelist": [], "pinned_pairs": [],
    }


def _load_pure_optimal_min_score():
    tree = ast.parse(
        (ROOT / "strategies" / "DcaTpBotBase.py").read_text(encoding="utf-8")
    )
    nodes = [
        n for n in tree.body
        if isinstance(n, ast.FunctionDef)
        and n.name == "pure_historical_optimal_min_score"
    ]
    assert nodes
    ns = {"np": np, "OPTIMAL_MIN_SCORE": 55.0, "HEDGE_OPTIMAL_MIN_SCORE": 65.0}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "DcaTpBotBase.py", "exec"), ns)  # noqa: S102
    return ns["pure_historical_optimal_min_score"]


def test_pure_historical_optimal_min_score_hedge_and_normal():
    fn = _load_pure_optimal_min_score()
    assert fn({"hedge_mode": True}) == 65.0
    assert fn({"hedge_mode": True, "hedge_optimal_min_score": 70}) == 70.0
    # 旧配置回退 scanner 字段
    assert fn({"hedge_mode": True, "scanner_optimal_min_score": 58}) == 58.0
    assert fn({"hedge_mode": False}) == 55.0
    assert fn({"hedge_mode": False, "scanner_optimal_min_score": 60}) == 60.0
    assert fn({"hedge_mode": True, "hedge_optimal_min_score": "bad"}) == 65.0


def test_hedge_optimal_min_score_defaults_synced():
    assert HEDGE_OPTIMAL_MIN_SCORE == 65.0
    assert GRID_DEFAULTS["hedge_optimal_min_score"] == 65.0
    assert GRID_DEFAULTS["scanner_accumulate"] is False


def test_temp_hedge_scanner_and_combo_meta():
    from app.api import backtest as bt

    grid = {
        "hedge_mode": True,
        "hedge_group": "g1",
        "dynamic_whitelist": True,
        "scanner_accumulate": True,
        "hedge_optimal_min_score": 68.0,
        "hedge_pair_tp_enabled": True,
        "hedge_pair_tp_mode": "ratio",
        "hedge_pair_tp_ratio": 2.5,
        "hedge_portfolio_tp_enabled": True,
        "hedge_portfolio_tp_mode": "amount",
        "hedge_portfolio_tp_amount": 30.0,
        "hedge_tp_switch": True,
    }
    assert bt._temp_hedge_scanner_enabled(grid) is True
    assert bt._temp_hedge_scanner_enabled({"hedge_mode": False}) is False

    first_leg = {
        "pairs": ["A/USDT:USDT", "B/USDT:USDT"],
        "max_pairs": 2,
        "scanner_enabled": True,
        "bot": {
            "id": 1, "strategyType": "grid", "tradingMode": "futures",
            "gridConfig": {"grid": grid},
        },
    }
    meta = bt._temp_hedge_combo_meta(first_leg)
    assert meta["max_pairs"] == 2
    assert meta["scanner_enabled"] is True
    assert meta["pair"] == "A/USDT:USDT"
    assert meta["pairs"] == ["A/USDT:USDT", "B/USDT:USDT"]
    assert meta["pair_tp_enabled"] is True
    assert meta["pair_tp_mode"] == "ratio"
    assert meta["pair_tp_ratio"] == 2.5
    assert meta["tp_switch"] is True
    assert meta["pair_tp_switch"] is True
    assert meta["portfolio_tp_enabled"] is True
    assert meta["portfolio_tp_amount"] == 30.0
    assert meta["portfolio_tp_switch"] is True
    assert meta["combo_close_enabled"] is True
    assert meta["switch_enabled"] is True  # 止盈后换币开启
    assert meta["mode_label"] == "joint_switch"
    assert meta["group_name"] == "g1"


def test_harden_temp_hedge_config_scanner_vs_fixed():
    from app.api import backtest as bt

    def _cfg():
        return {
            "exchange": {"pair_whitelist": []},
            "custom_params": {"config": {"grid": {
                "hedge_mode": True, "dynamic_whitelist": True,
                "scanner_enabled": True, "pair_tp_enabled": True,
            }}},
            "pairlists": [{"method": "StaticPairList"}],
        }

    cfg_scanner = _cfg()
    bt._harden_temp_hedge_config(
        cfg_scanner, "A/USDT:USDT", scanner_enabled=True, pairs=["A/USDT:USDT"]
    )
    g = cfg_scanner["custom_params"]["config"]["grid"]
    assert cfg_scanner["exchange"]["pair_whitelist"] == ["A/USDT:USDT"]
    assert g["hedge_mode"] is True
    assert g["dynamic_whitelist"] is True
    assert g["scanner_enabled"] is True
    assert g["pair_tp_enabled"] is False

    cfg_fixed = _cfg()
    bt._harden_temp_hedge_config(cfg_fixed, "A/USDT:USDT", scanner_enabled=False)
    g2 = cfg_fixed["custom_params"]["config"]["grid"]
    assert cfg_fixed["exchange"]["pair_whitelist"] == ["A/USDT:USDT"]
    assert g2["hedge_mode"] is False
    assert g2["dynamic_whitelist"] is False
    assert g2["scanner_enabled"] is False


def test_hedge_plan_missing_peer_scanner_enabled(monkeypatch):
    from app.services import backtest_config

    bot = {
        "id": 1,
        "pair": [],
        "maxOpenTrades": 3,
        "gridConfig": {"grid": {
            "hedge_mode": True,
            "hedge_group": "g1",
            "hedge_side": "long",
            "dynamic_whitelist": True,
            "scanner_accumulate": True,
        }},
    }
    monkeypatch.setattr(
        "app.services.bot_manager.BotManager.list_all",
        classmethod(lambda cls, **kw: []),
    )
    plan = backtest_config._hedge_backtest_plan(bot, 1)
    assert plan["mode"] == "single"
    hedge = plan["hedge"]
    assert hedge["missing_peer"] is True
    assert hedge["scanner_enabled"] is True
    assert hedge["pairs"] == []


def test_prepare_hedge_joint_config_passes_accumulate_and_hedge_score(monkeypatch, tmp_path):
    from app.api import backtest as bt

    grid = {
        "hedge_mode": True,
        "dynamic_whitelist": True,
        "hedge_group": "g1",
        "scanner_accumulate": True,
        "hedge_optimal_min_score": 72.0,
        "scanner_volume_top_n": 150,
        "scanner_mcap_top_n": 100,
    }
    long_cfg = {
        "max_open_trades": 3,
        "dry_run_wallet": 500.0,
        "custom_params": {"config": {"grid": dict(grid)}},
    }
    short_cfg = {
        "max_open_trades": 3,
        "dry_run_wallet": 500.0,
        "custom_params": {"config": {"grid": dict(grid)}},
    }
    written = {}
    monkeypatch.setattr(
        bt.ConfigService, "read_json",
        staticmethod(lambda p: long_cfg if "long" in str(p) else short_cfg),
    )
    monkeypatch.setattr(
        bt.ConfigService, "write_json",
        staticmethod(lambda p, d: written.update(data=d)),
    )
    bt._prepare_hedge_joint_config(
        tmp_path / "long.json", tmp_path / "short.json",
        {"max_pairs": 3, "combo_close_enabled": True, "switch_enabled": True,
         "mode_label": "joint_switch"},
        tmp_path / "report.json",
    )
    legs = written["data"]["custom_params"]["hedge_legs"]
    assert len(legs) == 2
    for leg in legs:
        g = leg["custom_params"]["config"]["grid"]
        assert g["scanner_accumulate"] is True
        assert g["hedge_optimal_min_score"] == 72.0
        assert g["scanner_volume_top_n"] == 150
        assert g["scanner_mcap_top_n"] == 100
