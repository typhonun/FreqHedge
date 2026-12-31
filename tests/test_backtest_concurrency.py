"""阶段5 回测并发治理单测：信号量互斥/queued 取消/上限解析。"""
import threading

from app.services.backtest_job import (
    BacktestJob,
    reset_backtest_semaphore_for_test,
    _acquire_backtest_slot,
    _backtest_job_limit,
    _release_backtest_slot,
)


def _job():
    return BacktestJob(job_id="t1", bot_id=1, kind="backtest")


def test_limit_parsing_and_clamp(monkeypatch):
    monkeypatch.setenv("DCATP_BACKTEST_JOBS", "3")
    assert _backtest_job_limit() == 3
    monkeypatch.setenv("DCATP_BACKTEST_JOBS", "0")
    assert _backtest_job_limit() == 1
    monkeypatch.setenv("DCATP_BACKTEST_JOBS", "bad")
    assert _backtest_job_limit() == 1


def test_acquire_blocks_until_release(monkeypatch):
    monkeypatch.setenv("DCATP_BACKTEST_JOBS", "1")
    reset_backtest_semaphore_for_test()
    try:
        j1 = _job()
        assert _acquire_backtest_slot(j1) is True
        j2 = _job(); j2.job_id = "t2"
        result = {}
        t = threading.Thread(
            target=lambda: result.update(ok=_acquire_backtest_slot(j2)))
        t.start()
        t.join(timeout=1.0)
        assert t.is_alive()  # 第二个应阻塞在 queued
        assert j2.status == "queued"
        _release_backtest_slot()
        t.join(timeout=3)
        assert result.get("ok") is True
        _release_backtest_slot()
    finally:
        reset_backtest_semaphore_for_test()


def test_append_log_batches_trim_and_preserves_cursor():
    from app.services.backtest_job import MAX_LOG_LINES, get_job_logs

    job = _job()
    for i in range(MAX_LOG_LINES + 10):
        job.append_log(f"line-{i}\n")
    # 未达到批量阈值前保留少量超出，避免每追加一行都 O(n) 裁剪
    assert MAX_LOG_LINES < len(job.log_lines) <= MAX_LOG_LINES + 2000
    assert job.log_lines[-1] == f"line-{MAX_LOG_LINES + 9}\n"

    for i in range(MAX_LOG_LINES + 10, MAX_LOG_LINES + 3000):
        job.append_log(f"line-{i}\n")
    assert len(job.log_lines) <= MAX_LOG_LINES + 2000
    assert job.log_base > 0
    logs = get_job_logs(job, cursor=job.log_base)
    assert f"line-{MAX_LOG_LINES + 2999}\n" in logs["lines"]


def test_acquire_aborts_on_cancel(monkeypatch):
    monkeypatch.setenv("DCATP_BACKTEST_JOBS", "1")
    reset_backtest_semaphore_for_test()
    try:
        j1 = _job()
        assert _acquire_backtest_slot(j1) is True
        j2 = _job(); j2.job_id = "t2"
        result = {}
        t = threading.Thread(
            target=lambda: result.update(ok=_acquire_backtest_slot(j2)))
        t.start()
        t.join(timeout=0.5)
        j2.cancel()
        t.join(timeout=3)
        assert result.get("ok") is False
        _release_backtest_slot()
    finally:
        reset_backtest_semaphore_for_test()
