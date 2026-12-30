"""选币层 1D 长期趋势过滤（EMA200/EMA50）测试。"""
import importlib.util
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent


def _load_historical_scanner():
    path = ROOT / "strategies" / "HistoricalScanner.py"
    spec = importlib.util.spec_from_file_location("test_historical_scanner_daily", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_daily_trend_flags_insufficient_data_fail_closed():
    mod = _load_historical_scanner()
    flags = mod.daily_trend_flags([1.0, 2.0, 3.0])
    assert flags["ok"] is False
    assert flags["veto_long"] is True
    assert flags["veto_short"] is True


def test_daily_trend_flags_below_ema200_veto_long():
    mod = _load_historical_scanner()
    # 长期下行：最新收盘低于 EMA200
    closes = np.linspace(100.0, 20.0, 260)
    flags = mod.daily_trend_flags(closes)
    assert flags["ok"] is True
    assert flags["veto_long"] is True
    assert flags["veto_short"] is False


def test_daily_trend_flags_bull_allows_long():
    mod = _load_historical_scanner()
    closes = np.linspace(20.0, 100.0, 260)
    flags = mod.daily_trend_flags(closes)
    assert flags["ok"] is True
    assert flags["veto_long"] is False
    assert flags["veto_short"] is True


def test_daily_trend_flags_bear_align_veto_long_even_above_slow():
    mod = _load_historical_scanner()
    # 先涨后跌：价格仍高于 EMA200，但 EMA20 已跌破 EMA50 且收盘低于 EMA50
    closes = np.concatenate([np.linspace(50.0, 200.0, 200), np.linspace(200.0, 120.0, 60)])
    flags = mod.daily_trend_flags(closes)
    assert flags["ok"] is True
    assert flags["veto_long"] is True


def test_precomputed_indicators_match_analyze_window():
    import pandas as pd

    mod = _load_historical_scanner()
    rng = np.random.default_rng(0)
    n = 500
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.02, n)))
    high = close * (1 + rng.uniform(0, 0.02, n))
    low = close * (1 - rng.uniform(0, 0.02, n))
    dates = pd.date_range("2024-01-01", periods=n, freq="4h", tz="UTC")
    df = pd.DataFrame({
        "date": dates, "open": close, "high": high, "low": low,
        "close": close, "volume": rng.uniform(1000, 5000, n),
    })
    views = mod.prepare_scan_views({"X": df})
    iv = mod.prepare_indicator_views(views)
    for idx in range(60, n, 37):
        start = max(0, idx + 1 - mod.SCAN_CANDLES)
        expected = mod._analyze(df.iloc[start:idx + 1])
        actual = mod.analyze_from_view(iv["X"], idx)
        assert (expected is None) == (actual is None)
        if expected is None:
            continue
        assert expected["ema_stack"] == actual["ema_stack"]
        assert expected["regime"] == actual["regime"]
        for key in (
            "atr_pct", "hurst", "z_score", "rsi", "range_pos",
            "ret_6b_pct", "ret_12b_pct", "ema20_dev_pct",
            "ema50_dev_pct", "base_score",
        ):
            assert abs(expected[key] - actual[key]) < 0.01, key


def test_daily_trend_views_match_flags():
    import pandas as pd

    mod = _load_historical_scanner()
    dates = pd.date_range("2024-01-01", periods=320, freq="1D", tz="UTC")
    close = np.linspace(100.0, 20.0, 320)
    df = pd.DataFrame({
        "date": dates, "open": close, "high": close, "low": close,
        "close": close, "volume": np.ones(320),
    })
    views = mod.prepare_scan_views(
        {"X": df}, timeframe_seconds=mod.DAILY_TIMEFRAME_SECONDS, need_volume=False
    )
    tv = mod.prepare_daily_trend_views(views)
    flags = mod.daily_trend_flags(close)
    assert bool(tv["X"]["veto_long"][-1]) == flags["veto_long"]
    assert bool(tv["X"]["veto_short"][-1]) == flags["veto_short"]


def test_daily_closed_history_keeps_enough_candles_for_ema200():
    import pandas as pd

    mod = _load_historical_scanner()
    dates = pd.date_range("2025-01-01", periods=260, freq="1D", tz="UTC")
    frame = pd.DataFrame({
        "date": dates,
        "open": np.linspace(100.0, 20.0, 260),
        "high": np.linspace(100.0, 20.0, 260),
        "low": np.linspace(100.0, 20.0, 260),
        "close": np.linspace(100.0, 20.0, 260),
        "volume": np.ones(260),
    })
    as_of = dates[-1] + pd.Timedelta(days=1)
    hist = mod._closed_history(
        frame, as_of,
        timeframe_seconds=mod.DAILY_TIMEFRAME_SECONDS,
        tail_candles=mod.DAILY_SCAN_CANDLES,
    )
    assert len(hist) == 260
    flags = mod.daily_trend_flags(hist["close"].to_numpy())
    assert flags["ok"] is True
    assert flags["veto_long"] is True
