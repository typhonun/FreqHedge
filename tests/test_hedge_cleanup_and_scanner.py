"""碎片尾仓清理可执行性 & 扫描器异常映射测试。"""
import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load_function(file: str, name: str, namespace: dict):
    tree = ast.parse((ROOT / file).read_text(encoding="utf-8"))
    nodes = [
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == name
    ]
    assert len(nodes) == 1, f"{file} 缺失函数 {name}"
    ns = dict(namespace)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), file, "exec"), ns)  # noqa: S102
    return ns[name]


def test_full_close_adjust_allowed_handles_precision_and_min_limits():
    import numpy as np

    fn = _load_function("strategies/GridBotBase.py", "pure_full_close_adjust_allowed", {"np": np})

    # 数量精度对齐，整笔平仓可走负仓位调整
    assert fn(100, 10, 5, 100, 0.001, 5) is True
    # 精度截断后剩余价值 1 USDT < min_exit_stake 5，freqtrade 会拒绝 -> 应走 custom_exit
    assert fn(100, 10, 5, 99.9, 0.001, 5) is False
    # 剩余价值 >= min_exit_stake 可先部分成交，再清理余量
    assert fn(100, 10, 5, 99, 0.001, 5) is True
    # 整笔数量低于最小数量
    assert fn(0.00001, 10, 5, 0.00001, 0.001, 0) is False
    # 整笔名义价值低于最小名义价值
    assert fn(1, 1, 0, 1, 0.001, 5) is False
    # 非法/零数量
    assert fn(0, 10, 5, 0, 0, 0) is False


def test_scanner_http_error_maps_upstream_network_errors():
    class RequestTimeout(Exception):
        pass

    class RateLimitExceeded(Exception):
        pass

    class NetworkError(Exception):
        pass

    class BaseError(Exception):
        pass

    class HTTPException(Exception):
        def __init__(self, status_code, detail):
            super().__init__(detail)
            self.status_code = status_code
            self.detail = detail

    fake_ccxt = SimpleNamespace(
        RequestTimeout=RequestTimeout,
        RateLimitExceeded=RateLimitExceeded,
        NetworkError=NetworkError,
        BaseError=BaseError,
    )
    fn = _load_function(
        "backend/app/api/scanner.py",
        "_scanner_http_error",
        {
            "ccxt": fake_ccxt,
            "HTTPException": HTTPException,
            "logger": SimpleNamespace(warning=lambda *a, **k: None),
        },
    )

    timeout = fn(RequestTimeout("timed out"))
    assert timeout.status_code == 502
    assert "超时" in timeout.detail

    rate = fn(RateLimitExceeded("429"))
    assert rate.status_code == 502
    assert "频繁" in rate.detail

    network = fn(NetworkError("connect failed"))
    assert network.status_code == 502
    assert "失败" in network.detail

    other = fn(BaseError("unknown"))
    assert other.status_code == 502
    assert "失败" in other.detail


def test_scanner_exchange_sets_connect_timeout(monkeypatch):
    pytest.importorskip("ccxt")
    from app.services import grid_scanner

    monkeypatch.setenv("GRID_SCANNER_TIMEOUT_MS", "12345")
    scanner = grid_scanner.GridScanner()
    assert scanner.exchange.timeout == 12345


def test_scanner_filters_by_min_score_and_keeps_full_scores(monkeypatch):
    pytest.importorskip("ccxt")
    from app.services import grid_scanner

    scanner = grid_scanner.GridScanner()
    monkeypatch.setattr(scanner, "_candidate_symbols", lambda *a, **k: ["A", "B", "C", "D"])
    monkeypatch.setattr(scanner, "_fetch_funding_rates", lambda: {})
    monkeypatch.setattr(scanner, "_analyze_symbol", lambda sym, fm, *a, **k: {"symbol": sym})
    scored = [
        {"symbol": "A/USDT:USDT", "score": 28.0, "price": 1.0, "z_score": 0.0, "rsi": 50.0},
        {"symbol": "B/USDT:USDT", "score": 12.0, "price": 1.0, "z_score": 0.0, "rsi": 50.0},
        {"symbol": "C/USDT:USDT", "score": -5.0, "price": 1.0, "z_score": 0.0, "rsi": 50.0},
        {"symbol": "D/USDT:USDT", "score": -10.0, "price": 1.0, "z_score": 0.0, "rsi": 50.0},
    ]
    monkeypatch.setattr(
        scanner,
        "_score_direction",
        lambda pool, direction: list(scored) if direction == "LONG" else [],
    )

    # 默认门槛 55：全部低于门槛 → 预览为空，但全池分数表仍保留（供演化比较）
    result = scanner.scan(target_long=3, target_short=0, top_n=0, mcap_max_rank=0)
    assert result["longs"] == []
    assert set(result["scores"]["LONG"]) == {
        "A/USDT:USDT", "B/USDT:USDT", "C/USDT:USDT", "D/USDT:USDT",
    }

    # 门槛 20：只返回达标候选，按分数降序取前 target_count
    result2 = scanner.scan(
        target_long=3, target_short=0, top_n=0, mcap_max_rank=0, min_score=20.0,
    )
    assert [c["symbol"] for c in result2["longs"]] == ["A/USDT:USDT"]
    assert result2["longs"][0]["is_low_score"] is True


def test_historical_selection_takes_top_n_without_score_floor(monkeypatch):
    from strategies import HistoricalScanner as hs

    monkeypatch.setattr(hs, "_build_candidate_pool", lambda *a, **k: [])
    monkeypatch.setattr(
        hs,
        "_factor_ranked",
        lambda pool, direction: [("A", 20.0), ("B", 5.0), ("C", -1.0)],
    )

    assert hs._select_factor_candidates([], 3, "LONG") == ["A", "B", "C"]
    assert hs._select_factor_candidates([], 2, "LONG") == ["A", "B"]
    assert hs.historical_direction_scores(
        {}, None, volume_top_n=0, direction="LONG",
    ) == {"A": 20.0, "B": 5.0, "C": -1.0}


def test_evolve_whitelist_normal_gradual_and_replacement():
    pytest.importorskip("ccxt")
    from app.services.grid_scanner import evolve_whitelist

    scores = {
        "A": 80.0, "B": 60.0, "C": 40.0, "D": 20.0, "E": -5.0,
    }
    # 选币门槛 = 开仓门槛：普通模式也只新增 >= optimal_min_score 的候选
    wl, added = evolve_whitelist(
        [], scores, set(), cap=5, mode="normal", target_count=1, optimal_min_score=30.0,
    )
    assert wl == ["A"] and added == ["A"]

    wl, added = evolve_whitelist(
        wl, scores, {"A"}, cap=5, mode="normal", target_count=1, optimal_min_score=30.0,
    )
    assert wl == ["A", "B"] and added == ["B"]

    wl, added = evolve_whitelist(
        wl, scores, set(), cap=5, mode="normal", target_count=1, optimal_min_score=30.0,
    )
    assert wl == ["A", "B", "C"] and added == ["C"]

    # 成员保留与准入分离：存量低分成员 D 不被清退；低于门槛 D/E 不会被新增
    wl, added = evolve_whitelist(
        ["A", "D"], scores, set(), cap=5, mode="normal", target_count=5, optimal_min_score=30.0,
    )
    assert wl == ["A", "D", "B", "C"] and "D" in wl
    assert added == ["B", "C"] and "E" not in wl

    # 满容量后：已持仓 A 钉住，未持仓最低分 C 被更高分 F 替换
    full = ["A", "B", "C"]
    scores_with_f = {**scores, "F": 90.0}
    wl, added = evolve_whitelist(
        full, scores_with_f, {"A"}, cap=3, mode="normal", target_count=1,
        optimal_min_score=30.0,
    )
    assert wl == ["A", "B", "F"] and added == ["F"]

    # 持仓币即使低于门槛也钉住不踢
    wl, added = evolve_whitelist(
        ["A"], {"A": 10.0, "B": 80.0}, {"A"}, cap=3, mode="normal",
        target_count=1, optimal_min_score=55.0,
    )
    assert wl == ["A", "B"] and added == ["B"]


def test_evolve_whitelist_optimal_threshold_and_slow_accumulation():
    pytest.importorskip("ccxt")
    from app.services.grid_scanner import evolve_whitelist

    scores = {"A": 80.0, "B": 70.0, "C": 50.0}
    wl, added = evolve_whitelist(
        [], scores, set(), cap=5, mode="accumulate", optimal_min_score=55.0,
    )
    assert wl == ["A"] and added == ["A"]

    wl, added = evolve_whitelist(
        wl, scores, set(), cap=5, mode="accumulate", optimal_min_score=55.0,
    )
    assert wl == ["A", "B"] and added == ["B"]

    # C=50 低于最优门槛 55，不降级补位
    wl, added = evolve_whitelist(
        wl, scores, set(), cap=5, mode="accumulate", optimal_min_score=55.0,
    )
    assert wl == ["A", "B"] and added == []

    # accumulate_batch 可让多因子每轮新增多个达标候选（对冲默认仍为 1）
    from strategies.HistoricalScanner import evolve_whitelist as hist_evolve
    for fn in (evolve_whitelist, hist_evolve):
        wl_b, added_b = fn(
            [], {"A": 80.0, "B": 70.0, "C": 60.0, "D": 50.0}, set(),
            cap=10, mode="accumulate", optimal_min_score=55.0, accumulate_batch=3,
        )
        assert wl_b == ["A", "B", "C"] and added_b == ["A", "B", "C"]


def test_evolve_whitelist_closed_pair_can_reenter_when_score_still_high():
    pytest.importorskip("ccxt")
    from app.services.grid_scanner import evolve_whitelist
    from strategies.HistoricalScanner import evolve_whitelist as hist_evolve

    for fn in (evolve_whitelist, hist_evolve):
        # 平仓移出成员后，若评分仍高，允许下次扫描快速重新入选
        scores = {"A": 80.0, "B": 60.0}
        wl, added = fn(
            [], scores, set(), cap=5, mode="accumulate",
            optimal_min_score=55.0, closed_pairs=set(),
        )
        assert wl == ["A"] and added == ["A"]
        # 下一轮（closed_pairs 已清空）A 仍为最高分 → 可再次入选
        wl2, added2 = fn(
            ["A"], scores, set(), cap=1, mode="accumulate",
            optimal_min_score=55.0, closed_pairs=set(),
        )
        assert wl2 == ["A"] and added2 == []
        # 平仓当轮：A 被移出后若仍达标且为最高分，也允许立即重新入选
        wl3, added3 = fn(
            ["A"], scores, set(), cap=5, mode="accumulate",
            optimal_min_score=55.0, closed_pairs={"A"},
        )
        assert wl3 == ["A"] and added3 == ["A"]
        # 平仓当轮评分低于门槛 → 不允许重新入选
        wl4, added4 = fn(
            ["A"], {"A": 50.0, "B": 60.0}, set(), cap=5, mode="accumulate",
            optimal_min_score=55.0, closed_pairs={"A"},
        )
        assert wl4 == ["B"] and added4 == ["B"]


def test_evolve_whitelist_closed_pair_removed_and_live_backtest_parity():
    pytest.importorskip("ccxt")
    from app.services.grid_scanner import evolve_whitelist
    from strategies.HistoricalScanner import evolve_whitelist as hist_evolve

    scores = {"A": 90.0, "C": 50.0}
    for fn in (evolve_whitelist, hist_evolve):
        wl, added = fn(
            ["A", "B"], scores, {"A"},
            cap=5, mode="normal", target_count=1, closed_pairs={"B"},
            optimal_min_score=50.0,
        )
        assert wl == ["A", "C"] and added == ["C"]


def test_apply_swap_cost_gate_parity_live_and_backtest():
    pytest.importorskip("ccxt")
    from app.services.bot_hedge import _apply_swap_cost_gate as live_gate
    from strategies.HistoricalScanner import apply_swap_cost_gate as bt_gate

    for fn in (live_gate, bt_gate):
        # 定时轮换：最弱成员 B=50，新对 C=53，增益 3 < 5 → 拦截，保留 baseline
        wl, added = fn(
            ["A", "B"], ["A", "C"], ["C"], {"A": 90.0, "B": 50.0, "C": 53.0},
            min_gain=5.0,
        )
        assert wl == ["A", "B"] and added == []

        # 增益 6 >= 5 → 放行
        wl, added = fn(
            ["A", "B"], ["A", "C"], ["C"], {"A": 90.0, "B": 50.0, "C": 56.0},
            min_gain=5.0,
        )
        assert wl == ["A", "C"] and added == ["C"]

        # 单对止盈：被平 B=55，新对 C=58，增益 3 < 5 → 拦截
        wl, added = fn(
            ["A", "B"], ["A", "C"], ["C"], {"A": 90.0, "B": 55.0, "C": 58.0},
            closed_pairs={"B"}, min_gain=5.0,
        )
        assert wl == ["A", "B"] and added == []

        # 增益 6 >= 5 → 放行
        wl, added = fn(
            ["A", "B"], ["A", "C"], ["C"], {"A": 90.0, "B": 55.0, "C": 61.0},
            closed_pairs={"B"}, min_gain=5.0,
        )
        assert wl == ["A", "C"] and added == ["C"]


def test_backtest_evolve_historical_whitelist_applies_swap_cost_gate():
    pytest.importorskip("ccxt")
    from strategies.HistoricalScanner import (
        apply_swap_cost_gate,
        evolve_whitelist,
    )

    tree = ast.parse((ROOT / "strategies" / "DcaTpBotBase.py").read_text(encoding="utf-8"))
    cls = next(
        n for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "DcaTpBotBase"
    )
    names = (
        "_evolve_historical_whitelist",
        "_hedge_swap_min_score_gain",
        "_scanner_swap_min_score_gain",
        "_scanner_evict_stale_rounds",
        "_scanner_evict_hysteresis",
    )
    nodes = [
        n for n in cls.body
        if isinstance(n, ast.FunctionDef)
        and n.name in names
    ]
    assert len(nodes) == len(names)
    ns = {
        "evolve_whitelist": evolve_whitelist,
        "apply_swap_cost_gate": apply_swap_cost_gate,
        "Trade": type("Trade", (), {"get_open_trades": staticmethod(lambda: [])}),
    }
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "DcaTpBotBase.py", "exec"), ns)  # noqa: S102
    evolve_fn = ns["_evolve_historical_whitelist"]
    gain_fn = ns["_hedge_swap_min_score_gain"]
    swap_gain_fn = ns["_scanner_swap_min_score_gain"]
    evict_rounds_fn = ns["_scanner_evict_stale_rounds"]
    evict_hyst_fn = ns["_scanner_evict_hysteresis"]

    class _Stub:
        def __init__(self, hedge=True):
            self._historical_universe_whitelist = ["A", "B"]
            self._historical_open_pairs_override = set()
            self._hedge = hedge

        def _historical_scanner_config(self):
            return {
                "hedge_mode": self._hedge,
                "hedge_swap_min_score_gain": 5.0,
                "scanner_swap_min_score_gain": 5.0,
            }

        def _historical_whitelist_cap(self):
            return 2

        def _historical_accumulate_enabled(self):
            return False

        def _historical_target_count(self):
            return 2

        def _historical_optimal_min_score(self):
            return 50.0

        def _hedge_swap_min_score_gain(self):
            return gain_fn(self)

        def _scanner_swap_min_score_gain(self):
            return swap_gain_fn(self)

        def _scanner_evict_stale_rounds(self):
            return evict_rounds_fn(self)

        def _scanner_evict_hysteresis(self):
            return evict_hyst_fn(self)

        def _historical_pinned_pairs(self):
            return []

    # 对冲：C=53 相对被替换最弱 B=50 增益 3 < 5 → 不换币
    stub = _Stub(hedge=True)
    assert evolve_fn(stub, {"A": 90.0, "B": 50.0, "C": 53.0}, None, None) == ["A", "B"]

    # 对冲：C=56 增益 6 >= 5 → 放行替换 B
    stub = _Stub(hedge=True)
    assert evolve_fn(stub, {"A": 90.0, "B": 50.0, "C": 56.0}, None, None) == ["A", "C"]

    # 非对冲：同样应用最小增益门（C=53 增益 3 < 5 → 不换币）
    stub = _Stub(hedge=False)
    assert evolve_fn(stub, {"A": 90.0, "B": 50.0, "C": 53.0}, None, None) == ["A", "B"]
    # 非对冲：增益 6 >= 5 → 放行替换
    stub = _Stub(hedge=False)
    assert evolve_fn(stub, {"A": 90.0, "B": 50.0, "C": 56.0}, None, None) == ["A", "C"]
