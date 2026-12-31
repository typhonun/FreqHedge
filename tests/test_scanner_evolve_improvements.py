"""多因子选币器改进：最小增益门、未持仓滞回淘汰、满仓降频（实盘/回测对齐）。"""
import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_pure_refresh_interval():
    tree = ast.parse((ROOT / "strategies" / "DcaTpBotBase.py").read_text(encoding="utf-8"))
    nodes = [
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "pure_effective_refresh_interval"
    ]
    assert nodes
    ns = {"FULL_SLOT_REFRESH_MULT": 3.0}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "DcaTpBotBase.py", "exec"), ns)  # noqa: S102
    return ns["pure_effective_refresh_interval"]


def test_full_slot_refresh_interval():
    fn = _load_pure_refresh_interval()
    assert fn(2.0, False) == 2.0
    assert fn(2.0, True) == 6.0
    assert fn(0.0, True) == 0.0
    assert fn(-1.0, False) == 0.0
    assert fn(2.0, True, 2.0) == 4.0


def test_update_historical_universe_early_return_before_heavy_prep():
    import pandas as pd

    tree = ast.parse(
        (ROOT / "strategies" / "DcaTpBotBase.py").read_text(encoding="utf-8")
    )
    cls = next(
        n for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "DcaTpBotBase"
    )
    names = ("_hist_cfg_cache_enabled", "_update_historical_universe")
    nodes = [
        n for n in cls.body
        if isinstance(n, ast.FunctionDef) and n.name in names
    ]
    assert len(nodes) == len(names)
    ns = {
        "pd": pd,
        "datetime": __import__("datetime").datetime,
        "logger": type("L", (), {
            "info": staticmethod(lambda *a, **k: None),
            "warning": staticmethod(lambda *a, **k: None),
        })(),
        "pure_effective_refresh_interval": _load_pure_refresh_interval(),
    }
    exec(
        compile(ast.Module(body=nodes, type_ignores=[]), "DcaTpBotBase.py", "exec"),
        ns,
    )  # noqa: S102
    update = ns["_update_historical_universe"]

    class _Stub:
        def __init__(self):
            self.config = {"runmode": "backtest"}
            self._historical_universe_last_scan = pd.Timestamp(
                "2024-01-01 00:00:00+00:00"
            )
            self._historical_universe_pending_at = None
            self.heavy_called = False
            self.full_slots_called = False

        def _dynamic_whitelist_interval_hours(self):
            return 1.0

        def _is_full_slots(self, current_time=None):
            self.full_slots_called = True
            return True

        def _historical_universe_settings(self):
            self.heavy_called = True
            return (200, 200, False)

        def _historical_scanner_config(self):
            self.heavy_called = True
            return {}

        def _historical_daily_frames(self):
            self.heavy_called = True
            return {}

        def _historical_mcap_supplies(self):
            self.heavy_called = True
            return {}

    stub = _Stub()
    update(stub, pd.Timestamp("2024-01-01 00:05:00+00:00"))
    assert stub.heavy_called is False
    assert stub.full_slots_called is False

    # 到基础间隔后才会检查满仓；满仓 3x 间隔未到仍早退
    update(stub, pd.Timestamp("2024-01-01 01:00:00+00:00"))
    assert stub.full_slots_called is True
    assert stub.heavy_called is False


def test_resolve_swap_gain_and_evict_params():
    pytest.importorskip("ccxt")
    from app.services.bot_hedge import _resolve_swap_min_score_gain, _resolve_evict_params

    assert _resolve_swap_min_score_gain({}, False) == 5.0
    assert _resolve_swap_min_score_gain({}, True) == 5.0
    assert _resolve_swap_min_score_gain({"scanner_swap_min_score_gain": 0}, False) == 0.0
    assert _resolve_swap_min_score_gain({"hedge_swap_min_score_gain": 7}, True) == 7.0
    assert _resolve_swap_min_score_gain({"scanner_swap_min_score_gain": "bad"}, False) == 5.0
    assert _resolve_evict_params({}) == (2, 5.0)
    assert _resolve_evict_params(
        {"scanner_evict_stale_rounds": 0, "scanner_evict_hysteresis": 3}
    ) == (0, 3.0)
    assert _resolve_evict_params({"scanner_evict_stale_rounds": -2}) == (0, 5.0)


def test_evolve_whitelist_min_gain_parity():
    pytest.importorskip("ccxt")
    from app.services.grid_scanner import evolve_whitelist as live
    from strategies.HistoricalScanner import evolve_whitelist as bt

    for fn in (live, bt):
        # 最弱未持仓 B=60，新候选 C=63 增益 3 < 5 → 不换币
        wl, added = fn(
            ["A", "B"], {"A": 90.0, "B": 60.0, "C": 63.0}, {"A"},
            cap=2, mode="normal", target_count=1, optimal_min_score=50.0, min_gain=5.0,
        )
        assert wl == ["A", "B"] and added == []
        # 增益 6 >= 5 → 替换 B
        wl, added = fn(
            ["A", "B"], {"A": 90.0, "B": 60.0, "C": 66.0}, {"A"},
            cap=2, mode="normal", target_count=1, optimal_min_score=50.0, min_gain=5.0,
        )
        assert wl == ["A", "C"] and added == ["C"]


def test_evolve_whitelist_hysteresis_eviction_parity():
    pytest.importorskip("ccxt")
    from app.services.grid_scanner import evolve_whitelist as live
    from strategies.HistoricalScanner import evolve_whitelist as bt

    for fn in (live, bt):
        stale = {}
        # B=48，门槛 55，滞回 5 → 阈值 50，48 < 50 记一次 stale
        scores = {"A": 90.0, "B": 48.0, "C": 60.0}
        wl, added = fn(
            ["A", "B"], scores, {"A"}, cap=3, mode="normal", target_count=0,
            optimal_min_score=55.0, evict_stale_rounds=2,
            evict_hysteresis=5.0, stale_counts=stale,
        )
        assert "B" in wl and stale.get("B") == 1

        # 第 2 轮 stale 达 2 → B 被淘汰，C 补入空位
        wl, added = fn(
            ["A", "B"], scores, {"A"}, cap=3, mode="normal", target_count=1,
            optimal_min_score=55.0, evict_stale_rounds=2,
            evict_hysteresis=5.0, stale_counts=stale,
        )
        assert "B" not in wl and "C" in wl and "B" not in stale

        # 持仓币即使低分也钉住不淘汰
        stale2 = {}
        wl, added = fn(
            ["A"], {"A": 10.0}, {"A"}, cap=3, mode="normal", target_count=0,
            optimal_min_score=55.0, evict_stale_rounds=1,
            evict_hysteresis=5.0, stale_counts=stale2,
        )
        assert wl == ["A"]

        # 分数回升 → stale 清零，不淘汰
        stale3 = {"B": 1}
        wl, added = fn(
            ["B"], {"B": 60.0}, set(), cap=3, mode="normal", target_count=0,
            optimal_min_score=55.0, evict_stale_rounds=2,
            evict_hysteresis=5.0, stale_counts=stale3,
        )
        assert "B" in wl and stale3.get("B") == 0

        # 评分表中缺失（硬过滤淘汰）也计 stale，连续 1 轮即淘汰
        stale4 = {}
        wl, added = fn(
            ["B"], {}, set(), cap=3, mode="normal", target_count=0,
            optimal_min_score=55.0, evict_stale_rounds=1,
            evict_hysteresis=5.0, stale_counts=stale4,
        )
        assert wl == []
