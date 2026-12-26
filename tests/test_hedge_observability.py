"""P1 可观测性/定时换币主腿发起/默认止盈策略 测试。"""
import ast
from pathlib import Path

import pytest

from app.core.config_manager import ConfigManager
from app.core.defaults import GRID_DEFAULTS
from app.services import bot_hedge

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


def test_set_hedge_group_whitelist_writes_observability_metadata(kv_store):
    bot_hedge._set_hedge_group_whitelist(
        "g1", ["A", "B", "C"], source="dynamic_scan",
        open_pairs={"A"}, added_pairs=["B", "C"], removed_pairs=["D"],
        closed_pair="D", blocked_reason="", last_scan_result="updated",
    )
    snap = kv_store["hedge_group_whitelist_g1"]
    assert snap["whitelist"] == ["A", "B", "C"]
    assert snap["open_pairs"] == ["A"]
    assert snap["added_pairs"] == ["B", "C"]
    assert snap["removed_pairs"] == ["D"]
    assert snap["closed_pair"] == "D"
    assert snap["blocked_reason"] == ""
    assert snap["last_scan_result"] == "updated"
    assert snap["last_scan_at"] > 0


def test_set_hedge_group_whitelist_records_blocked_reason(kv_store):
    bot_hedge._set_hedge_group_whitelist(
        "g1", ["A"], source="dynamic_scan",
        open_pairs={"A"}, added_pairs=[], removed_pairs=[],
        blocked_reason="cost_gate", last_scan_result="unchanged",
    )
    snap = kv_store["hedge_group_whitelist_g1"]
    assert snap["blocked_reason"] == "cost_gate"
    assert snap["last_scan_result"] == "unchanged"


def test_update_hedge_scan_status_keeps_whitelist(kv_store):
    kv_store["hedge_group_whitelist_g1"] = {
        "whitelist": ["A", "B"], "updated_at": 100.0, "source": "dynamic_scan",
    }
    bot_hedge._update_hedge_scan_status(
        "g1", "deferred_peer_holding",
        blocked_reason="peer_holding_pair", closed_pair="A",
        open_pairs={"A", "B"},
    )
    snap = kv_store["hedge_group_whitelist_g1"]
    assert snap["whitelist"] == ["A", "B"]
    assert snap["last_scan_result"] == "deferred_peer_holding"
    assert snap["blocked_reason"] == "peer_holding_pair"
    assert snap["closed_pair"] == "A"
    assert snap["open_pairs"] == ["A", "B"]


def test_build_hedge_group_status(kv_store):
    bot = {
        "id": 1,
        "maxOpenTrades": 3,
        "gridConfig": {"grid": {"hedge_mode": True, "hedge_group": "g1", "hedge_side": "long"}},
    }
    bot_hedge._set_hedge_group_whitelist(
        "g1", ["A", "B"], source="dynamic_scan",
        open_pairs={"A"}, added_pairs=["B"], removed_pairs=["C"],
        blocked_reason="cost_gate", last_scan_result="unchanged",
    )
    kv_store["hedge_group_scan_lock_g1"] = {"scanning": False, "started_at": 123.0}
    kv_store["hedge_swap_meta_g1"] = {"last_swap_at": 456.0, "whitelist": ["A", "B"]}

    data = bot_hedge._build_hedge_group_status(bot)
    assert data["available"] is True
    assert data["group"] == "g1"
    assert data["max_pairs"] == 3
    assert data["whitelist"] == ["A", "B"]
    assert data["open_pairs"] == ["A"]
    assert data["added_pairs"] == ["B"]
    assert data["removed_pairs"] == ["C"]
    assert data["blocked_reason"] == "cost_gate"
    assert data["last_scan_result"] == "unchanged"
    assert data["last_scan_at"] > 0
    assert data["last_swap_at"] == 456.0
    assert data["scanning"] is False


def test_build_hedge_group_status_non_hedge():
    data = bot_hedge._build_hedge_group_status(
        {"id": 1, "gridConfig": {"grid": {"hedge_mode": False}}}
    )
    assert data == {"available": False, "reason": "not_hedge"}


def test_pure_hedge_should_timed_scan_only_long_leg():
    tree = ast.parse(
        (ROOT / "strategies" / "DcaTpBotBase.py").read_text(encoding="utf-8")
    )
    nodes = [
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "pure_hedge_should_timed_scan"
    ]
    assert nodes
    ns = {}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "DcaTpBotBase.py", "exec"), ns)  # noqa: S102
    fn = ns["pure_hedge_should_timed_scan"]
    # 非对冲：保持原行为
    assert fn("", True) is True
    assert fn("", False) is True
    # 对冲：仅主腿(long)发起定时换币
    assert fn("g1", False) is True
    assert fn("g1", True) is False


def test_grid_defaults_hedge_tp_sl_disabled_by_default():
    # 单币/组合止盈与组合止损默认均关闭；止盈换币开关合并为 hedge_tp_switch
    assert GRID_DEFAULTS["hedge_pair_tp_enabled"] is False
    assert GRID_DEFAULTS["hedge_portfolio_tp_enabled"] is False
    assert GRID_DEFAULTS["hedge_portfolio_sl_enabled"] is False
    assert GRID_DEFAULTS["hedge_tp_switch"] is True
    assert "hedge_pair_tp_switch" not in GRID_DEFAULTS
    assert "hedge_portfolio_tp_switch" not in GRID_DEFAULTS
    assert "hedge_naked_remove_on_timeout" not in GRID_DEFAULTS
    assert GRID_DEFAULTS["dynamic_whitelist_interval_hours"] == 2
