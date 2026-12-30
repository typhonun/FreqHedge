"""阶段1 下载侧速赢项回归：本地区间缓存与自适应并发的纯逻辑测试。

只验证调度/缓存行为不改变任务集合与请求语义；不启动 freqtrade、
不访问交易所。
"""
from pathlib import Path

import pandas as pd


def test_local_range_cache_hit_and_invalidate(tmp_path: Path):
    from app.services.backtest_data import (
        _get_local_range,
        _invalidate_local_range_cache,
    )
    data_dir = tmp_path / "futures"
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / "BTC_USDT_USDT-4h-futures.feather"
    dates = pd.date_range("2024-01-01", periods=3, freq="4h", tz="UTC")
    pd.DataFrame({"date": dates, "open": [1.0] * 3}).to_feather(path)
    _invalidate_local_range_cache()
    first = _get_local_range("BTC/USDT:USDT", "4h", data_dir)
    assert first == (int(dates[0].timestamp()), int(dates[-1].timestamp()))
    # 文件不变时命中缓存（通过修改缓存值无法感知，故以二次调用结果一致+失效后重读校验）
    second = _get_local_range("BTC/USDT:USDT", "4h", data_dir)
    assert second == first
    _invalidate_local_range_cache(path)
    assert _get_local_range("BTC/USDT:USDT", "4h", data_dir) == first
    assert _get_local_range("ETH/USDT:USDT", "4h", data_dir) is None


def test_local_range_cache_detects_file_change(tmp_path: Path):
    from app.services.backtest_data import _get_local_range, _invalidate_local_range_cache
    data_dir = tmp_path / "futures"
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / "BTC_USDT_USDT-4h-futures.feather"
    dates = pd.date_range("2024-01-01", periods=2, freq="4h", tz="UTC")
    pd.DataFrame({"date": dates}).to_feather(path)
    _invalidate_local_range_cache()
    first = _get_local_range("BTC/USDT:USDT", "4h", data_dir)
    # 追加一根并确保 mtime/size 变化，重写后应读到新区间
    dates2 = pd.date_range("2024-01-01", periods=4, freq="4h", tz="UTC")
    pd.DataFrame({"date": dates2}).to_feather(path)
    second = _get_local_range("BTC/USDT:USDT", "4h", data_dir)
    assert second != first
    assert second == (int(dates2[0].timestamp()), int(dates2[-1].timestamp()))


def test_download_workers_for_tasks_adaptive(monkeypatch):
    monkeypatch.setenv("DCATP_DOWNLOAD_WORKERS", "9")  # 越界应被硬顶 2(防同IP 429)
    from app.api.backtest import _download_concurrency, _download_workers_for_tasks
    from app.api.backtest import _shard_tasks_by_pair
    assert _download_concurrency() == 2
    many = [{"pair": f"P{i}/USDT:USDT", "timeframe": "4h"} for i in range(10)]
    assert _download_workers_for_tasks(many) == 2
    assert _download_workers_for_tasks([]) == 1
    assert _download_workers_for_tasks(many[:2]) == 1
    assert _download_workers_for_tasks([{"pair": "A", "timeframe": "4h"}] * 2) == 1
    shards = _shard_tasks_by_pair(many, 3)
    flat = [t for shard in shards for t in shard]
    assert sorted(t["pair"] for t in flat) == sorted(t["pair"] for t in many)
    assert len(shards) == 3


def test_build_download_specs_shards_by_pair_only_with_budget(monkeypatch):
    from app.api.backtest import _build_download_specs
    tasks = [
        {"pair": f"P{i}/USDT:USDT", "timeframe": "5m", "covered": False}
        for i in range(6)
    ]
    common = dict(
        config_path=Path("cfg.json"),
        data_dir=Path("data"),
        timerange="20240101-20240201",
        trading_mode="futures",
        stage="下载数据（5m）",
        candle_types=["futures"],
    )
    # 默认权重预算=1：不分片，单 spec 覆盖全部任务
    monkeypatch.setenv("DCATP_DOWNLOAD_WORKERS", "1")
    single = _build_download_specs(tasks, **common)
    assert len(single) == 1
    assert sorted(t["pair"] for t in single[0]["tasks"]) == sorted(
        t["pair"] for t in tasks
    )
    # 预算放宽到 2：按 pair 分片且不重不漏
    monkeypatch.setenv("DCATP_DOWNLOAD_WORKERS", "2")
    split = _build_download_specs(tasks, **common)
    assert len(split) == 2
    flat = [t for spec in split for t in spec["tasks"]]
    assert sorted(t["pair"] for t in flat) == sorted(t["pair"] for t in tasks)
    assert all("分片" in spec["stage"] for spec in split)
    # 空任务不生成 spec
    assert _build_download_specs([], **common) == []


def test_run_scanner_download_tightens_incremental_window(tmp_path: Path):
    from app.api.backtest import _run_scanner_download
    from app.services.backtest_data import _invalidate_local_range_cache

    data_dir = tmp_path / "futures"
    data_dir.mkdir(parents=True, exist_ok=True)
    dates = pd.date_range("2024-01-01", "2024-01-20 20:00", freq="4h", tz="UTC")
    pd.DataFrame({"date": dates, "open": [1.0] * len(dates)}).to_feather(
        data_dir / "BTC_USDT_USDT-4h-futures.feather"
    )
    _invalidate_local_range_cache()
    commands = []

    def run_command(cmd, cwd, stage):
        commands.append((cmd, stage))
        return {"success": True, "stdout": ""}

    ok, err = _run_scanner_download(
        run_command,
        config_path=tmp_path / "cfg.json",
        data_dir=data_dir,
        tasks=[{
            "pair": "BTC/USDT:USDT",
            "timeframe": "4h",
            "candle_type": None,
            "covered": False,
        }],
        timerange="20240101-20240201",
        trading_mode="futures",
        stage="test",
        candle_types=["futures"],
    )
    assert ok and err == ""
    assert commands
    cmd, _stage = commands[-1]
    # 已有本地数据时请求起点收紧到本地最后日期，便于 freqtrade 并行快下尾部缺口
    assert "20240120-20240201" in cmd
