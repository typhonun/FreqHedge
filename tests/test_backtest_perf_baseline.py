"""阶段0 性能基线：分阶段计时/下载请求量统计/等价性指纹回归。

纯单元测试，不启动 freqtrade、不访问交易所，只验证埋点逻辑
与指纹对等价结果的稳定性（同输入同指纹、关键字段变化必变）。
"""
from app.services.backtest_perf import (
    PerfRecorder,
    baseline_fingerprint,
    parse_download_command,
)


def test_perf_recorder_stages_and_download_counts():
    perf = PerfRecorder()
    with perf.stage("preflight"):
        pass
    perf.record_stage("freqtrade_download", 1.5)
    perf.record_download_call(pairs_count=3, timeframe="4h", timerange="20240101-20240201")
    perf.record_download_call(pairs_count=2, timeframe="1d", timerange="20240101-20240201",
                              prepend=True)
    summary = perf.summary()
    assert summary["stage_counts"]["preflight"] == 1
    assert summary["stages_seconds"]["freqtrade_download"] == 1.5
    assert summary["download_calls"] == 2
    assert summary["download_pairs_requests"] == 5
    assert summary["download_detail"][1]["prepend"] is True


def test_parse_download_command_standard():
    cmd = ["freqtrade", "download-data", "--config", "c.json",
           "--pairs", "BTC/USDT:USDT", "ETH/USDT:USDT",
           "-t", "4h", "--trading-mode", "futures",
           "--timerange", "20240101-20240201",
           "--candle-types", "futures", "--prepend"]
    parsed = parse_download_command(cmd)
    assert parsed == {
        "pairs_count": 2,
        "timeframe": "4h",
        "timerange": "20240101-20240201",
        "prepend": True,
        "candle_types": ["futures"],
    }


def test_parse_download_command_non_download_returns_none():
    assert parse_download_command(["freqtrade", "backtesting", "--config", "c.json"]) is None
    assert parse_download_command([]) is None


def test_baseline_fingerprint_stable_and_sensitive():
    summary = {"total_trades": 12, "profit_total": 123.456, "starting_balance": 1000.0}
    fp1 = baseline_fingerprint(summary=summary, trades_count=12,
                               selected_union=["ETH/USDT:USDT", "BTC/USDT:USDT"])
    fp2 = baseline_fingerprint(summary=dict(summary), trades_count=12,
                               selected_union=["BTC/USDT:USDT", "ETH/USDT:USDT"])
    assert fp1["fingerprint"] == fp2["fingerprint"]
    changed = baseline_fingerprint(summary={**summary, "profit_total": 124.0},
                                   trades_count=12,
                                   selected_union=["BTC/USDT:USDT", "ETH/USDT:USDT"])
    assert changed["fingerprint"] != fp1["fingerprint"]
    changed2 = baseline_fingerprint(summary=summary, trades_count=13,
                                    selected_union=["BTC/USDT:USDT", "ETH/USDT:USDT"])
    assert changed2["fingerprint"] != fp1["fingerprint"]
