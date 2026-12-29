"""Phase 1 多对冲对测试：扫描评分表、多对白名单演化、组快照/挂起锁、组合预算。"""
import pytest

from app.core.config_manager import ConfigManager
from app.services import bot_hedge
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


def test_scan_hedge_scores_returns_full_score_map(monkeypatch):
    from app.services.grid_scanner import GridScanner

    scanner = GridScanner.__new__(GridScanner)
    monkeypatch.setattr(scanner, "_candidate_symbols", lambda *a, **k: ["A", "B", "C"])
    monkeypatch.setattr(scanner, "_fetch_funding_rates", lambda: {})
    monkeypatch.setattr(
        scanner, "_analyze_symbol",
        lambda sym, fm, *a, **k: {"symbol": sym},
    )
    monkeypatch.setattr(
        scanner, "_hedge_score",
        lambda c: {"A": 30.0, "B": None, "C": 12.5}.get(c["symbol"]),
    )

    scores = scanner.scan_hedge_scores(top_n=10, mcap_max_rank=10)

    assert scores == {"A": 30.0, "C": 12.5}
    # 兼容旧接口：按分数降序取前 N
    assert [c["symbol"] for c in scanner.scan_hedge(target_count=2)] == ["A", "C"]


def test_evolve_hedge_whitelist_multi_pair_pins_open_and_replaces_closed():
    baseline = ["A", "B"]
    scores = {"A": 80.0, "C": 70.0, "D": 60.0}

    wl, added = bot_hedge._evolve_hedge_whitelist(
        baseline, scores, {"A"}, cap=2, closed_pairs={"B"},
    )
    assert wl == ["A", "C"]
    assert added == ["C"]

    # 容量 N=3：持仓 A 钉住，B 被移除，空位补 C、D
    wl3, added3 = bot_hedge._evolve_hedge_whitelist(
        baseline, scores, {"A"}, cap=3, closed_pairs={"B"},
    )
    assert wl3 == ["A", "C", "D"]
    assert added3 == ["C", "D"]


def test_hedge_group_whitelist_snapshot_roundtrip(kv_store):
    bot_hedge._set_hedge_group_whitelist("g1", ["A", "B"], source="test")
    assert bot_hedge._get_hedge_group_whitelist("g1") == ["A", "B"]
    assert kv_store["hedge_group_whitelist_g1"]["source"] == "test"


def test_clear_hedge_pending_per_pair_and_group(kv_store):
    kv_store["hedge_pending_switch_g1"] = {"pending": True}
    kv_store["hedge_pending_switch_g1_A"] = {"pending": True}

    bot_hedge._clear_hedge_pending("g1", "done", pair="A")
    assert kv_store["hedge_pending_switch_g1"]["pending"] is False
    assert kv_store["hedge_pending_switch_g1_A"]["pending"] is False

    kv_store["hedge_pending_switch_g1"] = {"pending": True}
    kv_store["hedge_pending_switch_g1_B"] = {"pending": True}
    bot_hedge._clear_hedge_pending("g1", "group_done")
    assert kv_store["hedge_pending_switch_g1"]["pending"] is False
    # 仅清组级时不动 per-pair 键
    assert kv_store["hedge_pending_switch_g1_B"]["pending"] is True


def test_clear_removed_pair_runtime_only_touches_removed_pairs(kv_store):
    kv_store["grid_runtime_lower_A_1_long"] = 1
    kv_store["grid_runtime_state_A_2_short"] = 2
    kv_store["grid_runtime_lower_B_1_long"] = 3

    bot_hedge._clear_removed_pair_runtime(["A"], [(1, "long"), (2, "short")])

    assert kv_store["grid_runtime_lower_A_1_long"] is None
    assert kv_store["grid_runtime_state_A_2_short"] is None
    # 其他交易对不受影响
    assert kv_store["grid_runtime_lower_B_1_long"] == 3


def test_risk_service_pending_keys_per_pair(kv_store):
    assert RiskService._hedge_pending_key("g1") == "hedge_pending_switch_g1"
    assert RiskService._hedge_pending_key("g1", "A") == "hedge_pending_switch_g1_A"
    RiskService._set_hedge_switch_pending("g1", pair="A")
    assert kv_store["hedge_pending_switch_g1_A"]["pending"] is True
    assert "hedge_pending_switch_g1" not in kv_store


def test_pair_budget_divides_by_pair_count():
    legs = {
        "long": {"id": 1, "capital": 500.0, "maxOpenTrades": 3,
                 "gridConfig": {"grid": {}}},
        "short": {"id": 2, "capital": 500.0, "maxOpenTrades": 3,
                  "gridConfig": {"grid": {}}},
    }
    # 组合总资金 1000 / 3 对；组合预算不按对数拆分
    assert HedgeRiskService._group_pair_count(legs) == 3
    assert HedgeRiskService._portfolio_budget(legs) == pytest.approx(1000.0)
    assert HedgeRiskService._pair_budget(legs) == pytest.approx(1000.0 / 3)


def _multi_pair_legs(pairs, **grid_overrides):
    grid = {
        "hedge_mode": True,
        "hedge_group": "g1",
        "hedge_pair_tp_enabled": True,
        "hedge_pair_tp_mode": "amount",
        "hedge_pair_tp_amount": 5.0,
        "hedge_pair_tp_switch": False,
        "hedge_portfolio_tp_enabled": False,
        "hedge_portfolio_tp_switch": False,
    }
    grid.update(grid_overrides)
    return {
        "long": {
            "id": 1, "capital": 500.0, "maxOpenTrades": len(pairs),
            "pair": list(pairs),
            "gridConfig": {"grid": {**grid, "hedge_side": "long"}},
        },
        "short": {
            "id": 2, "capital": 500.0, "maxOpenTrades": len(pairs),
            "pair": list(pairs),
            "gridConfig": {"grid": {**grid, "hedge_side": "short"}},
        },
    }


def test_multi_pair_tp_closes_one_pair_and_leaves_other_open(kv_store, monkeypatch):
    pair_a, pair_b = "AAA/USDT:USDT", "BBB/USDT:USDT"
    legs = _multi_pair_legs([pair_a, pair_b])
    state = {
        "realized": {pair_a: 0.0, pair_b: 0.0},
        "floating": {pair_a: 6.0, pair_b: 1.0},
        "open": {pair_a, pair_b},
    }
    calls = []

    def fake_accounting(cls, _legs, cache_seconds=None):
        return dict(state["realized"]), dict(state["floating"]), set(state["open"])

    def fake_force_pair(cls, bot_id, pair, reason):
        calls.append((bot_id, pair))
        if pair in state["open"]:
            state["realized"][pair] = state["realized"].get(pair, 0.0) + state["floating"].get(pair, 0.0)
            state["floating"][pair] = 0.0
            state["open"].discard(pair)
        return []

    def fake_leg_state(cls, _legs):
        open_set = set(state["open"])
        return open_set, open_set, {}

    monkeypatch.setattr(HedgeRiskService, "_group_accounting", classmethod(fake_accounting))
    monkeypatch.setattr(HedgeRiskService, "_group_leg_state", classmethod(fake_leg_state))
    monkeypatch.setattr(HedgeRiskService, "_force_exit_pair", classmethod(fake_force_pair))
    monkeypatch.setattr(
        HedgeRiskService, "_wait_pair_closed",
        classmethod(lambda cls, bot_id, pair, **kw: True),
    )
    monkeypatch.setattr(
        HedgeRiskService, "_set_switch_pending",
        classmethod(lambda cls, group, pair=None: None),
    )
    monkeypatch.setattr(
        HedgeRiskService, "_clear_switch_pending",
        classmethod(lambda cls, group, reason, pair=None: None),
    )

    # 仅 A 达标：只平 A 的双腿，B 保持持仓
    HedgeRiskService.check_group("g1", legs)
    assert calls == [(1, pair_a), (2, pair_a)]
    assert pair_b in state["open"]

    # 下一轮 B 达标：只平 B
    calls.clear()
    state["floating"][pair_b] = 5.0
    HedgeRiskService.check_group("g1", legs)
    assert calls == [(1, pair_b), (2, pair_b)]
    assert pair_a not in state["open"]
    assert pair_b not in state["open"]


def test_portfolio_ratio_uses_total_budget_not_pair_budget(kv_store, monkeypatch):
    pairs = [f"P{i}/USDT:USDT" for i in range(3)]
    legs = _multi_pair_legs(
        pairs,
        hedge_pair_tp_enabled=False,
        hedge_portfolio_sl_enabled=True,
        hedge_portfolio_sl_mode="ratio",
        hedge_portfolio_sl_ratio=5.0,
    )
    state = {
        "realized": {p: 0.0 for p in pairs},
        "floating": {pairs[0]: -20.0, pairs[1]: 0.0, pairs[2]: 0.0},
        "open": set(pairs),
    }
    calls = []

    def fake_accounting(cls, _legs, cache_seconds=None):
        return dict(state["realized"]), dict(state["floating"]), set(state["open"])

    def fake_leg_state(cls, _legs):
        return set(state["open"]), set(state["open"]), {}

    def fake_force_all(cls, bot_id, reason):
        calls.append((bot_id, reason))
        return []

    monkeypatch.setattr(HedgeRiskService, "_group_accounting", classmethod(fake_accounting))
    monkeypatch.setattr(HedgeRiskService, "_group_leg_state", classmethod(fake_leg_state))
    monkeypatch.setattr(HedgeRiskService, "_force_exit_all", classmethod(fake_force_all))
    monkeypatch.setattr(
        HedgeRiskService, "_wait_bot_closed",
        classmethod(lambda cls, *a, **k: True),
    )

    # 总资金 1000，5% = 50；亏 20（相对每对预算 333 是 6%）按总资金口径不触发
    HedgeRiskService.check_group("g1", legs)
    assert calls == []

    # 亏 50 = 总资金 5% → 触发组合止损
    state["floating"][pairs[0]] = -50.0
    HedgeRiskService.check_group("g1", legs)
    assert calls == [(1, "hedge_portfolio_sl_g1"), (2, "hedge_portfolio_sl_g1")]
