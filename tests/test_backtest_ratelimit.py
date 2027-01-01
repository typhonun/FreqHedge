"""阶段2 限频治理单测：识别/退避/信号量/粗估，纯函数与进程内并发。"""
import threading

from app.services.backtest_ratelimit import (
    RateLimitBackoff,
    estimate_download_weight_hint,
    is_rate_limit_error,
    parse_retry_after_seconds,
    release_global_download,
    reset_global_download_semaphore_for_test,
    try_acquire_global_download,
)


def test_rate_limit_detection():
    assert is_rate_limit_error("HTTP 429 Too Many Requests")
    assert is_rate_limit_error("Way too much request weight used")
    assert is_rate_limit_error("ccxt.RateLimitExceeded: ...")
    assert not is_rate_limit_error("downloaded 100 candles successfully")
    assert not is_rate_limit_error("")
    # 正常日志里的数字不能触发限频：K 线根数 / 毫秒时间戳
    assert not is_rate_limit_error(
        "Downloaded data for AT/USDT:USDT, 1d, futures with length 429."
    )
    assert not is_rate_limit_error(
        "2027-01-01 12:06:01,429 - freqtrade.data.history.history_utils - INFO - Downloaded data"
    )
    assert not is_rate_limit_error(
        "2027-01-01 12:10:40,418 - freqtrade.data.history.history_utils - INFO - Download history data"
    )
    # 真实 ccxt 限频文案
    assert is_rate_limit_error("binance 429 Client Error: Too Many Requests for url: ...")
    assert is_rate_limit_error("HTTP 418 I'm a teapot")
    assert is_rate_limit_error("IP banned until 1798806000000")


def test_retry_after_parsing():
    assert parse_retry_after_seconds("Retry-After: 12") == 12
    assert parse_retry_after_seconds("no hint") is None


def test_backoff_exponential_and_exhausted():
    bo = RateLimitBackoff(max_attempts=3)
    assert bo.next_delay() == 30.0
    assert bo.next_delay() == 60.0
    assert bo.next_delay() == 120.0
    assert bo.next_delay() is None
    assert bo.exhausted is True
    bo2 = RateLimitBackoff()
    assert bo2.next_delay(retry_after=45) == 45.0


def test_weight_hint_levels():
    assert estimate_download_weight_hint(10, 1, 1)["level"] == "ok"
    assert estimate_download_weight_hint(100, 5, 1)["level"] == "warn"
    assert estimate_download_weight_hint(300, 10, 2)["level"] == "high"


def test_global_download_semaphore_blocks_second(monkeypatch):
    monkeypatch.setenv("DCATP_DOWNLOAD_JOBS", "1")
    reset_global_download_semaphore_for_test()
    try:
        assert try_acquire_global_download(timeout=0.1) is True
        # 第二个获取者应被限流（短超时）
        result = {}
        t = threading.Thread(
            target=lambda: result.update(ok=try_acquire_global_download(timeout=0.2)))
        t.start(); t.join(timeout=2)
        assert result.get("ok") is False
        release_global_download()
        assert try_acquire_global_download(timeout=0.5) is True
        release_global_download()
        release_global_download()  # 重复释放不抛
    finally:
        reset_global_download_semaphore_for_test()
