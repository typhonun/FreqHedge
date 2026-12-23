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


def test_scanner_takes_top_n_without_score_floor(monkeypatch):
    pytest.importorskip("ccxt")
    from app.services import grid_scanner

    scanner = grid_scanner.GridScanner()
    monkeypatch.setattr(scanner, "_candidate_symbols", lambda *a, **k: ["A", "B", "C", "D"])
    monkeypatch.setattr(scanner, "_fetch_funding_rates", lambda: {})
    monkeypatch.setattr(scanner, "_analyze_symbol", lambda sym, fm: {"symbol": sym})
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

    result = scanner.scan(target_long=3, target_short=0, top_n=0, mcap_max_rank=0)

    assert [c["symbol"] for c in result["longs"]] == [
        "A/USDT:USDT", "B/USDT:USDT", "C/USDT:USDT",
    ]
    assert all(c["is_low_score"] for c in result["longs"])
    assert all(c["is_fallback"] for c in result["longs"])
    assert set(result["scores"]["LONG"]) == {
        "A/USDT:USDT", "B/USDT:USDT", "C/USDT:USDT", "D/USDT:USDT",
    }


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
    wl, added = evolve_whitelist([], scores, set(), cap=5, mode="normal", target_count=1)
    assert wl == ["A"] and added == ["A"]

    wl, added = evolve_whitelist(wl, scores, {"A"}, cap=5, mode="normal", target_count=1)
    assert wl == ["A", "B"] and added == ["B"]

    wl, added = evolve_whitelist(wl, scores, set(), cap=5, mode="normal", target_count=1)
    assert wl == ["A", "B", "C"] and added == ["C"]

    # 满容量后：已持仓 A 钉住，最差未持仓 E 被更高分 F 替换
    full = ["A", "B", "C", "D", "E"]
    scores_with_f = {**scores, "F": 90.0}
    wl, added = evolve_whitelist(
        full, scores_with_f, {"A"}, cap=5, mode="normal", target_count=1,
    )
    assert wl == ["A", "B", "C", "D", "F"] and added == ["F"]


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


def test_evolve_whitelist_closed_pair_removed_and_live_backtest_parity():
    pytest.importorskip("ccxt")
    from app.services.grid_scanner import evolve_whitelist
    from strategies.HistoricalScanner import evolve_whitelist as hist_evolve

    scores = {"A": 90.0, "C": 50.0}
    for fn in (evolve_whitelist, hist_evolve):
        wl, added = fn(
            ["A", "B"], scores, {"A"},
            cap=5, mode="normal", target_count=1, closed_pairs={"B"},
        )
        assert wl == ["A", "C"] and added == ["C"]
