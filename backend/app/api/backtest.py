# ══════════════════════════════════════════════════════════════
# 回测路由层（自原 backtest.py 拆分瘦身，P1-1E）
# 纯计算/IO 逻辑已拆至 app/services/backtest_data.py（数据工具）、
# app/services/backtest_config.py（配置解读）、
# app/services/backtest_scanner.py（扫描预计算）、
# app/services/backtest_report.py（报告生成与解析）。
# 本文件仅保留 12 个路由处理函数、BacktestRequest 与路由区辅助函数。
# ══════════════════════════════════════════════════════════════
import copy
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel

from app.core.strategy_registry import get_strategy, strategy_class
from app.services import backtest_job
from app.services.license_service import LicenseService
from app.services.backtest_config import (
    FREQTRADE_EXE,
    _backtest_universe_candidates,
    _backtest_universe_pairs,
    _bot_pairs,
    _combo_profit_groups,
    _download_timeframes,
    _extend_timerange_start,
    _fetch_circulating_supplies,
    _filter_download_pairs,
    _pair_mcap_supplies,
    _get_htf_timeframes,
    _grid_grid_config,
    _grid_range_warmup_days,
    _hedge_backtest_plan,
    _prepare_backtest_config,
    _default_timerange,
    _preflight_backtest_config,
    _require_config_path,
    _require_futures_backtest,
    _require_historic_market_cap_support,
    _resolve_backtest_side,
    _scanner_config,
    _scanner_daily_trend_enabled,
    _scanner_filter_settings,
)
from app.services.backtest_data import (
    FUNDING_RATE_TIMEFRAME,
    LEGACY_FUNDING_RATE_TIMEFRAME,
    MARK_PRICE_TIMEFRAME,
    _check_cache,
    _check_local_data,
    _get_data_dir,
    _get_local_range,
    _local_data_gap_flags,
    _merge_feather_files,
    _pair_to_filename,
    _parse_timerange,
    _tf_to_seconds,
    _timerange_to_ts,
)
from app.services.backtest_job import (
    create_job,
    get_job,
    get_job_logs,
    list_jobs,
    run_job_async,
    run_pipeline_async,
)
from app.services.backtest_report import (
    _build_backtest_report_text,
    _build_strategy_config_summary,
    _cleanup_old_results,
    _daily_trade_ratios,
    _equity_curve_ratios,
    _find_latest_backtest_result,
    _merge_hedge_results,
    _note_data_usage,
    _parse_stdout_report,
    _parse_summary,
    _read_backtest_result_json,
    _read_wallet_equity_curve,
    _replay_hedge_combo_triggers,
    _report_timestamp_ms,
    _run_freqtrade_backtest,
    _safe_float,
    _safe_int,
    _usage_stems_for,
    schedule_retention_cleanup,
)
from app.services.backtest_scanner import _load_scanner_manifest, _precompute_historical_scanner
from app.services.bot_manager import BotManager
from app.services.config_service import BASE_TEMPLATE, ConfigService
from config.settings import BASE_DIR, FREQTRADE_DIR

router = APIRouter()

class BacktestRequest(BaseModel):
    side: str = "long"
    timeframe: str = "30m"
    timerange: Optional[str] = None
    dry_run_wallet: float = 100.0
    auto_download: bool = True
    hedge_legs: Optional[list[dict]] = None


class DownloadDataRequest(BaseModel):
    side: str = "long"
    timeframe: str = "30m"
    timerange: Optional[str] = None


@router.post("/{bot_id}/backtest")
async def run_backtest(bot_id: int, req: BacktestRequest):
    LicenseService.ensure_can_start()
    LicenseService.ensure_quota("backtest_concurrency")
    bot = BotManager.get(bot_id)
    if not bot:
        raise HTTPException(404, "bot not found")

    # 对冲机器人：同步接口与 /backtest/start 行为一致，走双腿关联回测（返回 job 信息）
    timerange = req.timerange or _default_timerange()
    if req.hedge_legs:
        return _start_temp_hedge_backtest(bot_id, req, req.hedge_legs, timerange)
    hedge_plan = _hedge_backtest_plan(bot, bot_id)
    if hedge_plan.get("mode") in ("fixed", "joint"):
        return _start_hedge_backtest(bot_id, req, hedge_plan, timerange)
    if (hedge_plan.get("hedge") or {}).get("missing_peer"):
        raise HTTPException(
            400,
            "未找到对冲对侧机器人。请先保存对冲组生成多空两个机器人，或重新打开页面后重试。",
        )

    side = _resolve_backtest_side(bot, req.side)
    _require_historic_market_cap_support(bot, side)

    # 仅记录 exchange 相关字段名（不含值），排查配置来源时用，不回吐任何密钥
    print(f"[debug] bot keys = {list(bot.keys())}")
    print(
        f"[debug] exchange-related fields = {sorted(k for k in bot if 'xchange' in k or 'api' in k.lower())}")

    config_path = _prepare_backtest_config(
        bot,
        bot_id,
        side,
        timerange=timerange,
        timeframe=req.timeframe,
        require_scanner_manifest=_scanner_config(bot, side) is not None,
    )
    config_path, _, cleanup_paths = _preflight_backtest_config(
        config_path, timerange=timerange, timeframe=req.timeframe
    )
    print(f"[backtest] config_path = {config_path}, exists = {config_path.exists()}")

    cfg_dict = ConfigService.read_json(config_path)
    strategy = cfg_dict.get("strategy")
    if not strategy:
        strategy_type = bot.get("strategyType") or "dca"
        strategy = strategy_class(strategy_type, side)
    if not strategy:
        for path in cleanup_paths:
            path.unlink(missing_ok=True)
        raise HTTPException(400, f"无法确定策略类名: bot={bot_id}, side={req.side}")

    print(f"[backtest] auto_download flag = {req.auto_download} (ignored, use /download-data)")

    with tempfile.TemporaryDirectory() as tmp:
        export_dir = Path(tmp)
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            print("=" * 60)
            print(f"[debug] config = {config_path}")
            print(f"[debug] timeframe = {cfg.get('timeframe')}")
            print(f"[debug] max_open_trades = {cfg.get('max_open_trades')}")
            for key in ("longConfig", "shortConfig", "htf_trend_filter",
                        "entry", "htf_trend_filter_enable", "protect_entry"):
                if key in cfg:
                    print(f"[debug] {key} = {cfg[key]}")
            print("=" * 60)
        except Exception as _e:
            print(f"[debug] dump config failed: {_e}")

        try:
            raw = _run_freqtrade_backtest(
                config_path=config_path,
                strategy=strategy,
                timeframe=req.timeframe,
                timerange=timerange,
                export_dir=export_dir,
            )
        except Exception as e:
            raise HTTPException(500, str(e))
        finally:
            for path in cleanup_paths:
                path.unlink(missing_ok=True)

    result = raw
    result["config"] = {
        "side": side,
        "timeframe": req.timeframe,
        "timerange": timerange,
        "strategy": strategy,
    }
    return result


    dry_run_wallet: float = 100.0
    auto_download: bool = True
    hedge_legs: Optional[list[dict]] = None




def _download_artifact_path(
    pair: str, timeframe: str, data_dir: Path, candle_type: str | None = None
) -> Path:
    suffix = candle_type or data_dir.name
    return data_dir / f"{_pair_to_filename(pair)}-{timeframe}-{suffix}.feather"


def _merge_pending_backup(pair: str, timeframe: str, data_dir: Path) -> None:
    """仅当 .bak 存在时才执行合并，避免每次回测对已干净文件重复调用。"""
    fname = f"{_pair_to_filename(pair)}-{timeframe}-{data_dir.name}.feather"
    if (data_dir / f"{fname}.bak").exists():
        _merge_feather_files(pair, timeframe, data_dir)


def _task_file_signature(task: dict, data_dir: Path) -> tuple | None:
    path = _download_artifact_path(
        task["pair"], task["timeframe"], data_dir, task.get("candle_type")
    )
    try:
        stat = path.stat()
        return (stat.st_size, stat.st_mtime_ns)
    except OSError:
        return None


def _make_download_tasks(
    pairs: list[str],
    timeframes: list[str],
    data_dir: Path,
    timerange: str,
    include_funding: bool = False,
    funding_timeframe: str | None = None,
) -> list[dict]:
    target = _timerange_to_ts(timerange)
    if target is None:
        raise HTTPException(400, f"无效的下载区间：{timerange}")
    req_start, req_end = target
    tasks = []
    specs = [(pair, tf, None) for pair in pairs for tf in timeframes]
    if include_funding:
        funding_tf = funding_timeframe or FUNDING_RATE_TIMEFRAME
        specs.extend((pair, funding_tf, "funding_rate") for pair in pairs)
        # freqtrade 回测计算资金费需要 mark 价格与 funding_rate 按 date 内连接，
        # 缺 mark 数据会导致 funding_fees 恒为 0。
        specs.extend((pair, MARK_PRICE_TIMEFRAME, "mark") for pair in pairs)
    for pair, timeframe, candle_type in specs:
        local = _get_local_range(pair, timeframe, data_dir, candle_type)
        tolerance = max(_tf_to_seconds(timeframe), 3600)
        covered = bool(
            local
            and req_start >= local[0] - tolerance
            and req_end <= local[1] + tolerance
        )
        task = {
            "pair": pair,
            "timeframe": timeframe,
            "candle_type": candle_type,
            "covered": covered,
        }
        task["baseline"] = _task_file_signature(task, data_dir)
        tasks.append(task)
    _note_data_usage(
        data_dir,
        [
            _download_artifact_path(pair, tf, data_dir, candle_type).stem
            for pair, tf, candle_type in specs
        ],
    )
    return tasks


def _task_progress_probe(tasks: list[dict], data_dir: Path, label: str):
    last_checked = 0.0
    last_result = (0, len(tasks), f"{label}（0/{len(tasks)} 个数据文件）")

    def probe():
        nonlocal last_checked, last_result
        now = time.time()
        if now - last_checked < 2:
            return last_result
        completed = _count_completed_tasks(tasks, data_dir)
        last_checked = now
        last_result = (
            completed,
            len(tasks),
            f"{label}（{completed}/{len(tasks)} 个数据文件）",
        )
        return last_result

    return probe


def _count_completed_tasks(tasks: list[dict], data_dir: Path) -> int:
    completed = 0
    for task in tasks:
        if task["covered"]:
            completed += 1
            continue
        current = _task_file_signature(task, data_dir)
        if current is not None and current != task["baseline"]:
            completed += 1
    return completed


def _build_download_command(
    config_path: Path,
    pairs: list[str],
    timeframe: str | list[str],
    timerange: str,
    trading_mode: str,
    prepend: bool = False,
    candle_types: list[str] | None = None,
) -> list[str]:
    timeframes = [timeframe] if isinstance(timeframe, str) else list(timeframe)
    cmd = [
        FREQTRADE_EXE,
        "download-data",
        "--config",
        str(config_path),
        "--pairs",
        *pairs,
        "-t",
        *timeframes,
        "--trading-mode",
        trading_mode,
        "--timerange",
        timerange,
    ]
    if candle_types:
        cmd.extend(["--candle-types", *candle_types])
    if prepend:
        cmd.append("--prepend")
    return cmd


def _timerange_end_exclusive_ts(timerange: str):
    _, end_s = _parse_timerange(timerange)
    try:
        return int(
            datetime.strptime(end_s, "%Y%m%d").replace(tzinfo=timezone.utc).timestamp()
        )
    except (TypeError, ValueError):
        return None


def _download_window_ranges(timerange: str, timeframe: str) -> list[str]:
    start_s, end_s = _parse_timerange(timerange)
    try:
        start_dt = datetime.strptime(start_s, "%Y%m%d")
        end_dt = datetime.strptime(end_s, "%Y%m%d")
    except (TypeError, ValueError):
        return [timerange]
    if end_dt <= start_dt:
        return [timerange]
    tf_seconds = _tf_to_seconds(timeframe)
    # 分窗大小对齐 Binance 单次 K 线拉取上限（499 根）附近：每个分窗内每对通常只需
    # 1 次分页请求，且最后一段分窗起点落在 freqtrade 并行快下阈值内时，可走
    # `download_data_parallel_quick` 批量并发下载，显著快于逐对串行。
    if tf_seconds <= 300:
        window_days = 30
    elif tf_seconds <= 3600:
        window_days = 20
    elif tf_seconds <= 8 * 3600:
        window_days = 75
    else:
        window_days = 365
    windows = []
    cursor = start_dt
    while cursor < end_dt:
        window_end = min(cursor + timedelta(days=window_days), end_dt)
        windows.append(
            f"{cursor.strftime('%Y%m%d')}-{window_end.strftime('%Y%m%d')}"
        )
        cursor = window_end
    return windows


def _run_scanner_download(
    run_command,
    config_path: Path,
    data_dir: Path,
    tasks: list[dict],
    timerange: str,
    trading_mode: str,
    stage: str,
    candle_types: list[str] | None = None,
) -> tuple[bool, str]:
    if not tasks:
        return True, ""
    target = _timerange_to_ts(timerange)
    if target is None:
        return False, f"无效的下载区间：{timerange}"
    req_start, req_end = target
    groups: dict[tuple[str, str | None], dict[str, set[str]]] = {}
    for task in tasks:
        local = _get_local_range(
            task["pair"],
            task["timeframe"],
            data_dir,
            task.get("candle_type"),
        )
        tolerance = max(_tf_to_seconds(task["timeframe"]), 3600)
        if local is not None and req_start >= local[0] - tolerance and req_end <= local[1] + tolerance:
            continue
        tf = task["timeframe"]
        candle_type = task.get("candle_type")
        bucket = groups.setdefault(
            (tf, candle_type),
            {"pending": set(), "prepend": set(), "local": {}},
        )
        bucket["pending"].add(task["pair"])
        bucket["local"][task["pair"]] = local
        if local is not None and req_start < local[0] - tolerance:
            bucket["prepend"].add(task["pair"])

    requests = []
    for (tf, candle_type), bucket in groups.items():
        pending_pairs = bucket["pending"]
        prepend_pairs = bucket["prepend"]
        local_map = bucket.get("local", {})
        group_candle_types = [candle_type] if candle_type else candle_types
        tolerance = max(_tf_to_seconds(tf), 3600)
        if prepend_pairs:
            # 仅请求实际历史前段缺口（req_start → 各对现有最早 K 线），不再把整个
            # timerange 交给 --prepend：尾段由下方分窗按现有终点追加，避免同一条
            # prepend 请求把尾段也纳入描述范围（freqtrade prepend 虽会按现有起点截断，
            # 收紧区间可让请求范围与真实缺口一致，便于限频估算与日志排查）。
            prepend_ends = []
            for pair in prepend_pairs:
                local = local_map.get(pair)
                if local is not None:
                    prepend_ends.append(int(local[0]))
            if prepend_ends:
                gap_start = datetime.fromtimestamp(
                    req_start, tz=timezone.utc
                ).strftime("%Y%m%d")
                gap_end = datetime.fromtimestamp(
                    max(prepend_ends), tz=timezone.utc
                ).strftime("%Y%m%d")
                prepend_timerange = f"{gap_start}-{gap_end}"
            else:
                prepend_timerange = timerange
            requests.append({
                "pairs": sorted(prepend_pairs),
                "timeframes": [tf],
                "timerange": prepend_timerange,
                "prepend": True,
                "candle_types": list(group_candle_types or []),
                "label": f"{stage}：补齐 {tf}{'/' + candle_type if candle_type else ''} 历史前段",
            })
            # prepend 成功后本地起点前移到 req_start，保持区间跟踪一致（尾段仍按现有终点判定）
            for pair in prepend_pairs:
                previous = local_map.get(pair)
                if previous is not None:
                    local_map[pair] = (min(previous[0], req_start), previous[1])

        for window in _download_window_ranges(timerange, tf):
            window_range = _timerange_to_ts(window)
            if window_range is None:
                continue
            window_start = window_range[0]
            window_end = _timerange_end_exclusive_ts(window)
            if window_end is None:
                continue
            window_pairs = []
            fresh_pairs = []
            existing_pairs = []
            for pair in pending_pairs:
                local = local_map.get(pair)
                if local is None:
                    fresh_pairs.append(pair)
                    window_pairs.append(pair)
                elif local[1] < window_end - tolerance:
                    existing_pairs.append(pair)
                    window_pairs.append(pair)
            if not window_pairs:
                continue
            if fresh_pairs:
                requests.append({
                    "pairs": sorted(fresh_pairs),
                    "timeframes": [tf],
                    "timerange": window,
                    "prepend": False,
                    "candle_types": list(group_candle_types or []),
                    "label": (
                        f"{stage}：下载 {tf}{'/' + candle_type if candle_type else ''} "
                        f"{window}（断点续传分片）"
                    ),
                })
            if existing_pairs:
                # 已有本地数据时 freqtrade 会把每对起点截到各自最后一根 K 线，
                # 但 timerange 起点过旧会让它无法走并行快下。这里把请求起点收紧到
                # 这些交易对里最新的本地终点日期：活跃对进入批量并发快下，落后对
                # 仍由 freqtrade 按各自本地终点补齐，语义与逐对缺口一致。
                latest_local_end = max(local_map[pair][1] for pair in existing_pairs)
                gap_start_date = datetime.fromtimestamp(
                    latest_local_end, tz=timezone.utc
                ).strftime("%Y%m%d")
                window_start_text, window_end_text = _parse_timerange(window)
                tight_start = max(window_start_text, gap_start_date)
                if tight_start >= window_end_text:
                    tight_start = window_start_text
                tight_range = f"{tight_start}-{window_end_text}"
                requests.append({
                    "pairs": sorted(existing_pairs),
                    "timeframes": [tf],
                    "timerange": tight_range,
                    "prepend": False,
                    "candle_types": list(group_candle_types or []),
                    "label": (
                        f"{stage}：补齐 {tf}{'/' + candle_type if candle_type else ''} "
                        f"{tight_range}（断点续传分片）"
                    ),
                })
            for pair in window_pairs:
                previous = local_map.get(pair)
                local_start = previous[0] if previous else window_start
                local_end = max(previous[1] if previous else window_start, window_end)
                local_map[pair] = (local_start, local_end)

    # 合并相同 (pairs, timerange, prepend, 是否自定义 candle_type) 的请求：
    # 同一命令可同时传多个 -t 与多个 --candle-types，减少 freqtrade 子进程启动次数。
    merged: dict[tuple, dict] = {}
    order = []
    for req in requests:
        key = (
            tuple(req["pairs"]),
            req["timerange"],
            bool(req["prepend"]),
            bool(req["candle_types"]),
        )
        if key not in merged:
            merged[key] = {
                "pairs": req["pairs"],
                "timeframes": list(req["timeframes"]),
                "timerange": req["timerange"],
                "prepend": req["prepend"],
                "candle_types": list(req["candle_types"]),
                "labels": [req["label"]],
            }
            order.append(key)
        else:
            entry = merged[key]
            for tf_item in req["timeframes"]:
                if tf_item not in entry["timeframes"]:
                    entry["timeframes"].append(tf_item)
            for ct_item in req["candle_types"]:
                if ct_item not in entry["candle_types"]:
                    entry["candle_types"].append(ct_item)
            entry["labels"].append(req["label"])

    for key in order:
        req = merged[key]
        label_tf = "/".join(req["timeframes"])
        label_ct = "/".join(req["candle_types"])
        stage_label = (
            f"{stage}：合并下载 {label_tf}"
            f"{'/' + label_ct if label_ct else ''} {req['timerange']}"
            + ("（历史前段）" if req["prepend"] else "（断点续传分片）")
        )
        result = run_command(
            _build_download_command(
                config_path,
                req["pairs"],
                req["timeframes"],
                req["timerange"],
                trading_mode,
                prepend=req["prepend"],
                candle_types=req["candle_types"] or None,
            ),
            str(FREQTRADE_DIR),
            stage_label,
        )
        if not result.get("success"):
            return False, result.get("error") or result.get("stdout", "")[-3000:]
    return True, ""


def _download_concurrency() -> int:
    """下载并发上限（同时运行的 freqtrade 子进程数）。

    实盘与下载共用同一 IP 权重池(2400次/分钟)。保守默认 1：
    单进程 ccxt_async rateLimit=200ms 时约 5次/秒，远低于 IP 上限，
    且给实盘扫描/下单留足余量。可用 DCATP_DOWNLOAD_WORKERS 调高，
    硬顶 2（多进程请求速率简单相加，必须留安全边际防 429/418）。
    """
    try:
        return max(1, min(2, int(os.getenv("DCATP_DOWNLOAD_WORKERS", "1") or 1)))
    except (TypeError, ValueError):
        return 1


def _download_workers_for_tasks(tasks: list[dict]) -> int:
    """按待下载任务规模自适应并发（纯调度，不改变请求总量与内容）。

    - 无任务/任务很少（<=2 个 pair 的任务）：1，避免多进程启动与权重峰值。
    - 任务少于 4 个文件：降为 1。
    - 否则取 _download_concurrency() 上限。
    """
    if not tasks:
        return 1
    pairs = {t.get("pair") for t in tasks if t.get("pair")}
    if len(tasks) < 4 or len(pairs) <= 2:
        return 1
    return _download_concurrency()


def _shard_tasks_by_pair(tasks: list[dict], workers: int) -> list[list[dict]]:
    """按 pair 把下载任务轮询均分为 workers 片；每片写不同数据文件互不干扰。"""
    pair_order = list(dict.fromkeys(task["pair"] for task in tasks))
    if not pair_order:
        return []
    n = max(1, min(workers, len(pair_order)))
    shards = [set(pair_order[i::n]) for i in range(n)]
    return [
        [task for task in tasks if task["pair"] in shard]
        for shard in shards
        if shard
    ]


def _run_downloads_parallel(specs: list[dict], run_command) -> tuple[bool, str]:
    """并发执行多个 _run_scanner_download 任务（线程级，每任务一个 freqtrade 子进程）。

    specs 元素为 _run_scanner_download 的关键字参数（不含 run_command）。
    任一失败则返回首个错误；其余任务仍会跑完（子进程无法中途安全取消）。
    """
    specs = [spec for spec in specs if spec.get("tasks")]
    if not specs:
        return True, ""
    if len(specs) == 1:
        return _run_scanner_download(run_command, **specs[0])
    # 阶段1：按总待下载规模自适应并发（小任务单进程，大任务封顶并发）
    total_tasks = sum(len(spec.get("tasks") or []) for spec in specs)
    if total_tasks < 4:
        workers = 1
    else:
        workers = min(_download_concurrency(), len(specs))
    if workers <= 1:
        for spec in specs:
            ok, error = _run_scanner_download(run_command, **spec)
            if not ok:
                return False, error
        return True, ""
    from concurrent.futures import ThreadPoolExecutor

    def _submit_staggered(spec):
        # 分片启动错峰：避免多个 freqtrade 子进程同瞬打满交易所权重窗口，
        # 总请求量不变，仅降低峰值速率（2~5s 抖动，429 敏感场景加严）。
        import random
        import time as _time
        _time.sleep(random.uniform(2.0, 5.0))
        return _run_scanner_download(run_command, **spec)

    first_error = None
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [
            executor.submit(_submit_staggered, spec)
            for spec in specs
        ]
        for future in futures:
            try:
                ok, error = future.result()
            except Exception as exc:
                ok, error = False, str(exc)
            if not ok and first_error is None:
                first_error = error
    if first_error is not None:
        return False, first_error
    return True, ""


def _build_download_specs(
    tasks: list[dict],
    *,
    config_path: Path,
    data_dir: Path,
    timerange: str,
    trading_mode: str,
    stage: str,
    candle_types: list[str] | None,
) -> list[dict]:
    """按 pair 把一组下载任务分片为多个 spec（每片写不同 pair 文件，互不干扰）。

    分片数由 `_download_workers_for_tasks` 决定并受权重预算约束
    （`_download_concurrency` 默认 1 = 不分片、顺序执行；调高
    `DCATP_DOWNLOAD_WORKERS` 后才真正多进程并行）。不改变请求总量与内容。
    """
    if not tasks:
        return []
    workers = _download_workers_for_tasks(tasks)
    shards = _shard_tasks_by_pair(tasks, workers)
    if len(shards) <= 1:
        return [{
            "config_path": config_path,
            "data_dir": data_dir,
            "tasks": tasks,
            "timerange": timerange,
            "trading_mode": trading_mode,
            "stage": stage,
            "candle_types": candle_types,
        }]
    return [
        {
            "config_path": config_path,
            "data_dir": data_dir,
            "tasks": shard,
            "timerange": timerange,
            "trading_mode": trading_mode,
            "stage": f"{stage}（分片 {index + 1}/{len(shards)}）",
            "candle_types": candle_types,
        }
        for index, shard in enumerate(shards)
    ]




@router.post("/{bot_id}/download-data")
async def download_data(bot_id: int, req: DownloadDataRequest):
    return await download_data_start(bot_id, req)


@router.post("/{bot_id}/download-data/start")
async def download_data_start(bot_id: int, req: DownloadDataRequest):
    if not FREQTRADE_EXE:
        raise HTTPException(500, "freqtrade 可执行文件未找到")

    bot = BotManager.get(bot_id)
    if not bot:
        raise HTTPException(404, "bot not found")

    # 防止同一 bot 并发多个下载任务
    existing_downloads = [
        j for j in list_jobs(bot_id=bot_id)
        if j["kind"] == "download" and j["status"] in ("pending", "queued", "running")
    ]
    if existing_downloads:
        raise HTTPException(
            409,
            f"该机器人已有下载任务正在运行（job_id: {existing_downloads[0]['job_id']}），请等待完成或先取消。"
        )

    side = _resolve_backtest_side(bot, req.side)
    _require_historic_market_cap_support(bot, side)
    hedge_plan = _hedge_backtest_plan(bot, bot_id)
    hedge = hedge_plan.get("hedge") or {}
    hedge_fixed_pair = None
    if hedge_plan.get("mode") == "fixed":
        hedge_fixed_pair = hedge.get("pair")
        if not hedge_fixed_pair:
            raise HTTPException(400, "对冲固定单币回测缺少可用交易对。")
    elif hedge.get("missing_peer"):
        # 草稿对冲：动态白名单/最优筛选允许空白名单，走全市场扫描下载 + manifest；
        # 仅非扫描模式才回退固定单对。
        if hedge.get("scanner_enabled"):
            hedge_fixed_pair = None
        else:
            hedge_fixed_pair = hedge.get("pair") or (
                (_bot_pairs(bot) or [None])[0]
            )
            if not hedge_fixed_pair:
                raise HTTPException(400, "对冲草稿回测缺少可用交易对，请先选择币种。")

    config_path = _prepare_backtest_config(
        bot,
        bot_id,
        side,
        force_fixed_pairs=[hedge_fixed_pair] if hedge_fixed_pair else None,
        disable_scanner=bool(hedge_fixed_pair),
    )

    with open(config_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    exchange_name = (cfg.get("exchange") or {}).get("name", "binance")
    trading_mode = cfg.get("trading_mode", "futures")
    data_dir = _get_data_dir(exchange_name, trading_mode)

    req_timerange = req.timerange or _default_timerange()
    download_timerange = _extend_timerange_start(
        req_timerange, _grid_range_warmup_days(bot, side)
    )
    scanner_mode = _scanner_config(bot, side) is not None and not hedge_fixed_pair
    candidates = [hedge_fixed_pair] if hedge_fixed_pair else _backtest_universe_candidates(bot, side)
    pairs, excluded_pairs = _filter_download_pairs(
        exchange_name, trading_mode, candidates
    )
    tf_list = _download_timeframes(
        bot, side, req.timeframe, scanner_active=not hedge_fixed_pair
    )
    for pair in pairs:
        for timeframe in set(tf_list) | ({"4h"} if scanner_mode else set()):
            _merge_pending_backup(pair, timeframe, data_dir)

    if scanner_mode:
        # manifest 身份在阶段 1 预计算时对候选池的 4h 与 1d 文件内容签名
        # （backtest_scanner._scanner_manifest_context）。仅当日线趋势过滤开启时才
        # 需要 1d 候选数据；关闭时只准备 4h，避免额外下载与签名失效。
        screen_tfs = ["4h", "1d"] if _scanner_daily_trend_enabled(bot, side) else ["4h"]
        screen_tasks = _make_download_tasks(
            pairs,
            screen_tfs,
            data_dir,
            download_timerange,
        )
        trade_timeframes = [tf for tf in tf_list if tf != "4h"]
        job = create_job(bot_id, kind="download")
        if excluded_pairs:
            job.append_log(
                f"[Preflight] 已过滤 {len(excluded_pairs)} 个不支持的交易对。\n"
                + "".join(
                    f"  {item['pair']}：{item['reason']}\n"
                    for item in excluded_pairs[:50]
                )
            )
        base_config = ConfigService.read_json(config_path)
        screen_config = config_path.with_name(
            f"{config_path.stem}_screen_{job.job_id}.json"
        )
        trade_config = config_path.with_name(
            f"{config_path.stem}_trade_{job.job_id}.json"
        )
        job.cleanup_paths.extend((screen_config, trade_config))
        screen_config_data = json.loads(json.dumps(base_config))
        screen_config_data.setdefault("exchange", {})["pair_whitelist"] = pairs
        ConfigService.write_json(screen_config, screen_config_data)

        def _scanner_pipeline(run_command):
            job.set_progress(
                "阶段 1/2：准备全市场筛选数据（4h/1d）",
                0,
                len(screen_tasks),
                (0, 45),
                _task_progress_probe(screen_tasks, data_dir, "筛选数据（4h/1d）"),
            )
            screen_shards = _shard_tasks_by_pair(
                screen_tasks, _download_workers_for_tasks(screen_tasks)
            )
            screen_specs = [
                {
                    "config_path": screen_config,
                    "data_dir": data_dir,
                    "tasks": shard,
                    "timerange": download_timerange,
                    "trading_mode": trading_mode,
                    "stage": (
                        f"阶段 1/2：筛选数据（4h/1d，分片 {index + 1}/{len(screen_shards)}）"
                    ),
                    "candle_types": ["futures"] if trading_mode == "futures" else None,
                }
                for index, shard in enumerate(screen_shards)
            ]
            ok, error = _run_downloads_parallel(screen_specs, run_command)
            if not ok:
                return {"success": False, "error": error}

            job.set_progress(
                "按历史时点预计算多因子名单",
                0,
                1,
                (45, 50),
                lambda: (0, 1, "按历史时点预计算多因子名单"),
            )

            def _update_precompute_init_progress(current, total, label):
                job.set_progress(
                    label,
                    current,
                    total,
                    (45, 47),
                    lambda: (current, total, label),
                )

            def _update_precompute_progress(current, total):
                job.set_progress(
                    "预计算历史白名单快照",
                    current,
                    total,
                    (47, 50),
                    lambda: (
                        current,
                        total,
                        f"预计算历史白名单快照（{current}/{total} 个时点）",
                    ),
                )

            manifest = _precompute_historical_scanner(
                bot,
                bot_id,
                side,
                req_timerange,
                req.timeframe,
                prepared_timerange=download_timerange,
                progress_callback=_update_precompute_progress,
                init_progress_callback=_update_precompute_init_progress,
            )
            job.append_log(
                "[HistoricalScanner] "
                f"候选市场 {manifest['candidate_count']} 个，"
                f"有效 4h 数据 {manifest['available_4h_count']} 个，"
                f"缺失 4h 数据 {manifest['missing_4h_count']} 个，"
                f"有效资金费率数据 {manifest['available_funding_count']} 个，"
                f"缺失资金费率数据 {manifest['missing_funding_count']} 个，"
                f"历史时点 {manifest['snapshot_count']} 个，"
                f"交易对并集 {len(manifest['selected_union'])} 个，"
                f"供应量冻结时点 {manifest.get('mcap_supplies_fetched_at') or '未启用市值过滤'}，"
                f"manifest {manifest.get('snapshot_path')}。\n"
            )
            job.set_progress(
                "历史名单预计算完成",
                1,
                1,
                (45, 50),
                lambda: (1, 1, "历史名单预计算完成"),
            )

            selected_pairs = manifest["selected_union"]
            trade_tasks = _make_download_tasks(
                selected_pairs,
                trade_timeframes,
                data_dir,
                download_timerange,
            )
            trade_config_data = json.loads(json.dumps(base_config))
            trade_config_data.setdefault("exchange", {})[
                "pair_whitelist"
            ] = selected_pairs
            ConfigService.write_json(trade_config, trade_config_data)
            job.set_progress(
                "阶段 2/2：准备历史入选交易对的回测周期数据",
                0,
                len(trade_tasks),
                (50, 95),
                _task_progress_probe(
                    trade_tasks, data_dir, "交易周期数据"
                ),
            )
            # ★ 阶段间签名保护：阶段 1 预计算已对 4h/1d 文件签名冻结，
            # 阶段 2 若再下载同文件（区间重叠时 freqtrade 会重写 feather 并追加新 K 线），
            # 签名即失效、回测必然报「数据尚未准备好」。故对已覆盖的任务直接过滤，
            # 仅下载真正缺失的 (pair, tf)；计数仍按全量 trade_tasks 统计。
            trade_tasks = [
                t for t in trade_tasks if not t.get("covered")
            ]
            job.append_log(
                "[Stage2] 已过滤阶段 1 已覆盖的回测周期文件，"
                f"待下载 {len(trade_tasks)} 个。\n"
            )
            trade_specs = []
            for timeframe in trade_timeframes:
                tf_tasks = [
                    task for task in trade_tasks
                    if task["timeframe"] == timeframe
                ]
                trade_specs.extend(
                    _build_download_specs(
                        tf_tasks,
                        config_path=trade_config,
                        data_dir=data_dir,
                        timerange=download_timerange,
                        trading_mode=trading_mode,
                        stage=f"阶段 2/2：{timeframe} 回测周期数据",
                        candle_types=(
                            ["futures"] if trading_mode == "futures" else None
                        ),
                    )
                )
            ok, error = _run_downloads_parallel(trade_specs, run_command)
            if not ok:
                return {"success": False, "error": error}

            funding_tasks = []
            funding_completed = 0
            if trading_mode == "futures":
                funding_tasks = _make_download_tasks(
                    selected_pairs,
                    [],
                    data_dir,
                    download_timerange,
                    include_funding=True,
                    funding_timeframe=FUNDING_RATE_TIMEFRAME,
                )
                if funding_tasks:
                    job.set_progress(
                        "阶段 2/2：准备历史入选交易对资金费率",
                        0,
                        len(funding_tasks),
                        (95, 98),
                        _task_progress_probe(
                            funding_tasks, data_dir, "资金费率数据"
                        ),
                    )
                    funding_shards = _shard_tasks_by_pair(
                        funding_tasks, _download_workers_for_tasks(funding_tasks)
                    )
                    funding_specs = [
                        {
                            "config_path": trade_config,
                            "data_dir": data_dir,
                            "tasks": shard,
                            "timerange": download_timerange,
                            "trading_mode": trading_mode,
                            "stage": "阶段 2/2 资金费率",
                        }
                        for shard in funding_shards
                    ]
                    funding_ok, funding_error = _run_downloads_parallel(
                        funding_specs, run_command
                    )
                    funding_completed = _count_completed_tasks(
                        funding_tasks, data_dir
                    )
                    if not funding_ok:
                        job.append_log(
                            "[Funding] 入选交易对资金费率下载失败，已跳过；"
                            "回测继续，资金费率成本可能缺失。\n"
                            f"  原因：{funding_error}\n"
                        )
                    else:
                        job.append_log(
                            f"[Funding] 入选交易对资金费率 "
                            f"{funding_completed}/{len(funding_tasks)} 个文件就绪"
                            f"（{FUNDING_RATE_TIMEFRAME}）。\n"
                        )

            _check_cache.clear()
            screening_completed = _count_completed_tasks(screen_tasks, data_dir)
            trading_completed = _count_completed_tasks(trade_tasks, data_dir)
            job.append_log(
                "[DownloadSummary] "
                f"筛选阶段文件 {screening_completed}/{len(screen_tasks)}，"
                f"交易周期文件 {trading_completed}/{len(trade_tasks)}。\n"
            )
            return {
                "success": True,
                "skipped": False,
                "message": "两阶段动态白名单数据准备完成",
                "excluded_pairs": excluded_pairs,
                "candidate_count": manifest["candidate_count"],
                "available_4h_count": manifest["available_4h_count"],
                "missing_4h_count": manifest["missing_4h_count"],
                "available_funding_count": manifest["available_funding_count"],
                "missing_funding_count": manifest["missing_funding_count"],
                "selected_union_count": len(selected_pairs),
                "snapshot_count": manifest["snapshot_count"],
                # 溯源：同一配置回放时可与历史报告对比候选池/入选集/数据签名是否漂移
                "candidate_pairs": manifest.get("candidate_pairs"),
                "selected_union": selected_pairs,
                "mcap_supplies_fetched_at": manifest.get("mcap_supplies_fetched_at"),
                "data_signature": (manifest.get("identity") or {}).get("data"),
                "screening_files": len(screen_tasks),
                "screening_files_completed": screening_completed,
                "trading_files": len(trade_tasks),
                "trading_files_completed": trading_completed,
                "funding_files": len(funding_tasks),
                "funding_files_completed": funding_completed,
                "timerange": req_timerange,
            }

        run_pipeline_async(job, _scanner_pipeline)
        return {
            "job_id": job.job_id,
            "status": job.status,
            "skipped": False,
            "pipeline": "historical-screen-then-trade",
            "excluded_pairs": excluded_pairs,
        }

    local_check = _check_local_data(
        pairs,
        tf_list,
        download_timerange,
        exchange_name=exchange_name,
        trading_mode=trading_mode,
        include_funding=trading_mode == "futures",
    )
    if local_check["all_covered"]:
        job = create_job(bot_id, kind="download")
        job.status = "success"
        job.stage = "已下载"
        job.percent = 100
        job.finished_at = time.time()
        job.elapsed = 0
        job.result = {
            "skipped": True,
            "message": "数据已完全覆盖，无需下载",
            "timerange": req_timerange,
            "excluded_pairs": excluded_pairs,
        }
        # 数据已覆盖说明这些文件仍被需要，刷新使用时间避免被保留策略误删
        _note_data_usage(
            data_dir,
            _usage_stems_for(
                pairs,
                tf_list,
                data_dir,
                include_funding=trading_mode == "futures",
            ),
        )
        return {
            "job_id": job.job_id,
            "status": job.status,
            "skipped": True,
            "excluded_pairs": excluded_pairs,
        }

    job = create_job(bot_id, kind="download")
    # 阶段2：权重预算粗估提示（仅提示不拦截；下载与实盘共用同一 IP 权重池）
    try:
        from app.services.backtest_ratelimit import estimate_download_weight_hint
        _hint = estimate_download_weight_hint(
            len(pairs),
            len(_download_window_ranges(download_timerange, req.timeframe)),
            len(tf_list),
        )
        job.append_log(
            f"[RateLimitHint] 预计请求规模 pairs={_hint['pairs_count']} "
            f"windows={_hint['windows_count']} timeframes={_hint['timeframes_count']} "
            f"estimated_requests~{_hint['estimated_requests']} level={_hint['level']}。"
            f"{_hint['hint']}\n"
        )
    except Exception:
        pass
    if hedge.get("missing_peer"):
        job.append_log(
            "[HedgeDraft] 草稿对冲未找到对侧机器人，按固定单币共享钱包回测口径下载"
            "（固定交易对，不执行多因子全市场筛选）。\n"
        )
    if excluded_pairs:
        job.append_log(
            f"[Preflight] 已过滤 {len(excluded_pairs)} 个不支持的交易对。\n"
            + "".join(
                f"  {item['pair']}：{item['reason']}\n"
                for item in excluded_pairs[:50]
            )
        )
    download_tasks = _make_download_tasks(
        pairs,
        tf_list,
        data_dir,
        download_timerange,
        include_funding=trading_mode == "futures",
    )
    job.set_progress(
        "下载交易对 K 线数据",
        0,
        len(download_tasks),
        (0, 95),
        _task_progress_probe(download_tasks, data_dir, "下载数据"),
    )

    def _download_pipeline(run_command):
        # 合并所有 timeframe 任务到同一 specs：_run_scanner_download 内部会按
        # (pairs, timerange, prepend) 合并 -t 与 --candle-types，减少子进程启动。
        specs = _build_download_specs(
            download_tasks,
            config_path=config_path,
            data_dir=data_dir,
            timerange=download_timerange,
            trading_mode=trading_mode,
            stage="下载数据",
            candle_types=(
                ["futures"] if trading_mode == "futures" else None
            ),
        )
        ok, error = _run_downloads_parallel(specs, run_command)
        if not ok:
            return {"success": False, "error": error}

        _check_cache.clear()
        for pair in pairs:
            for timeframe in tf_list:
                _merge_pending_backup(pair, timeframe, data_dir)
        completed = _count_completed_tasks(download_tasks, data_dir)
        return {
            "success": True,
            "skipped": False,
            "message": "数据下载完成（仅补齐区间缺口）",
            "excluded_pairs": excluded_pairs,
            "downloaded_files": completed,
            "total_files": len(download_tasks),
            "timerange": req_timerange,
        }

    run_pipeline_async(job, _download_pipeline)
    return {
        "job_id": job.job_id,
        "status": job.status,
        "skipped": False,
        "excluded_pairs": excluded_pairs,
    }


@router.get("/{bot_id}/download-data/progress/{job_id}")
async def download_data_progress(bot_id: int, job_id: str):
    job = get_job(job_id)
    if not job:
        raise HTTPException(404, "job not found")
    if job.bot_id != bot_id:
        raise HTTPException(400, "job / bot 不匹配")
    if job.kind != "download":
        raise HTTPException(400, "job 不是下载任务")

    finished = job.status in ("success", "failed", "cancelled")
    return job.to_public(include_result=finished)


@router.get("/{bot_id}/jobs/{job_id}/logs")
async def backtest_job_logs(bot_id: int, job_id: str, cursor: int = 0):
    job = get_job(job_id)
    if not job:
        raise HTTPException(404, "job not found")
    if job.bot_id != bot_id:
        raise HTTPException(400, "job / bot 不匹配")
    return get_job_logs(job, cursor)


@router.post("/{bot_id}/download-data/cancel/{job_id}")
async def download_data_cancel(bot_id: int, job_id: str):
    job = get_job(job_id)
    if not job:
        raise HTTPException(404, "job not found")
    if job.bot_id != bot_id:
        raise HTTPException(400, "job / bot 不匹配")
    job.cancel()
    return {"success": True, "job_id": job_id, "status": job.status}


@router.get("/{bot_id}/jobs")
async def list_bot_jobs(bot_id: int):
    """查询某 bot 当前所有任务（含运行中和最近 30 分钟内完成的）。"""
    jobs = list_jobs(bot_id=bot_id)
    now = time.time()
    active = [
        j for j in jobs
        if j["status"] in ("pending", "queued", "running")
        or (j.get("finished_at") and now - j["finished_at"] < 1800)
    ]
    # 按开始时间倒序，最新的在前
    active.sort(key=lambda j: j.get("started_at", 0), reverse=True)
    return {"jobs": active}


# ══════════════════════════════════════════════════════════════
# ★ 异步回测：start / progress / cancel
# ══════════════════════════════════════════════════════════════
def _make_parse_fn(started_at: float, config: dict | None = None):
    """返回一个纯函数：stdout -> dict。started_at 用于过滤旧结果文件。"""

    def _parse_from_stdout(stdout: str) -> dict:
        result = None
        result_file = _find_latest_backtest_result()
        if result_file:
            # ★ 结果文件的 mtime 应该 >= 本次回测启动时间（允许 10s 时钟偏差）
            if result_file.stat().st_mtime < started_at - 10:
                age = time.time() - result_file.stat().st_mtime
                print(f"[backtest] 忽略旧结果文件（{age:.0f}s 前生成）：{result_file}")
                result_file = None

        if result_file:
            print(f"[backtest] result file = {result_file}")
            raw_json = _read_backtest_result_json(result_file)
            if raw_json is not None:
                try:
                    result = _parse_summary(raw_json)
                    result["equity_curve"] = _read_wallet_equity_curve(result_file)
                    # Compute MTM Sharpe/Sortino from equity curve
                    equity_curve = result.get("equity_curve", [])
                    starting_balance = _safe_float(result.get("summary", {}).get("starting_balance"), 0.0)
                    if equity_curve and starting_balance > 0:
                        sharpe_mtm, sortino_mtm = _equity_curve_ratios(equity_curve, starting_balance)
                        if sharpe_mtm is not None:
                            result.setdefault("summary", {})["sharpe_mtm"] = round(sharpe_mtm, 2)
                        if sortino_mtm is not None:
                            result.setdefault("summary", {})["sortino_mtm"] = round(sortino_mtm, 2)
                except Exception as e:
                    print(f"[backtest] json parse failed: {e}")

        if result is None:
            print("[backtest] 使用 stdout 解析")
            result = _parse_stdout_report(stdout)

        result["result_file"] = result_file.name if result_file else None
        result["config"] = config or {}

        try:
            _cleanup_old_results(
                FREQTRADE_DIR / "user_data" / "backtest_results",
                keep=10,
            )
        except Exception as e:
            print(f"[cleanup] 失败（不影响回测结果）: {e}")

        return result

    return _parse_from_stdout


def _hedge_leg_public(leg: dict, result: dict | None = None) -> dict:
    item = {
        "bot_id": leg["bot_id"],
        "side": leg["side"],
        "label": leg.get("label"),
        "name": leg["bot"].get("name"),
    }
    if isinstance(result, dict):
        item["summary"] = result.get("summary")
        item["result_file"] = result.get("result_file")
        item["total_trades"] = (result.get("summary") or {}).get("total_trades")
        item["absolute_profit"] = (result.get("summary") or {}).get("absolute_profit")
    return item


_HEDGE_LEG_TOP_LEVEL_KEYS = (
    "stake_amount",
    "leverage",
    "dry_run_wallet",
    "max_open_trades",
    "minimal_roi",
    "stoploss",
    "stoploss_on_exchange",
    "stoploss_on_exchange_interval",
    "trailing_stop",
    "trailing_stop_positive",
    "trailing_stop_positive_offset",
    "trailing_only_offset_is_reached",
    "order_types",
    "order_time_in_force",
    "unfilledtimeout",
    "entry_pricing",
    "exit_pricing",
    "margin_mode",
    "trading_mode",
    "stake_currency",
    "tradable_balance_ratio",
    "max_stake",
    "soft_stop_entry",
)


def _hedge_leg_top_level_overrides(config: dict) -> dict:
    return {
        key: copy.deepcopy(config[key])
        for key in _HEDGE_LEG_TOP_LEVEL_KEYS
        if isinstance(config, dict) and key in config
    }


def _leg_grid_params_from_custom(custom: dict) -> dict:
    """从腿 custom_params 提取网格参数（兼容 config.grid 与顶层 grid 两种布局）。"""
    if not isinstance(custom, dict):
        return {}
    strategy_cfg = custom.get("config")
    grid = strategy_cfg.get("grid") if isinstance(strategy_cfg, dict) else None
    if not isinstance(grid, dict):
        grid = custom.get("grid")
    return grid if isinstance(grid, dict) else {}


def _prepare_hedge_joint_config(
    long_path: Path, short_path: Path, hedge: dict, report_path: Path
) -> Path:
    """以多腿扫描器配置为底，注入两腿 custom_params 与两级止盈参数，生成 HedgeGridBacktest 合并配置。
    两腿的顶层参数（stake_amount/leverage/max_open_trades 等）按腿保存在
    hedge_legs[].config 中，由 HedgeGridBacktest 应用到对应腿引擎；
    合并配置顶层仅保留共享钱包与全局持仓上限。"""
    config = ConfigService.read_json(long_path)
    short_config = ConfigService.read_json(short_path)
    try:
        # max_pairs 跟随 bot 的 maxOpenTrades（每腿=交易对数）；配置缺失时回退 hedge_meta
        max_pairs = max(
            1,
            int(hedge.get("max_pairs") or 1),
            int(config.get("max_open_trades") or 1),
            int(short_config.get("max_open_trades") or 1),
        )
    except (TypeError, ValueError):
        max_pairs = 1
    custom = config.setdefault("custom_params", {})
    long_custom = copy.deepcopy(custom)
    short_custom = copy.deepcopy(short_config.get("custom_params") or {})
    custom["hedge_legs"] = [
        {
            "side": "long",
            "custom_params": long_custom,
            "config": _hedge_leg_top_level_overrides(config),
        },
        {
            "side": "short",
            "custom_params": short_custom,
            "config": _hedge_leg_top_level_overrides(short_config),
        },
    ]
    long_grid = _leg_grid_params_from_custom(long_custom)
    short_grid = _leg_grid_params_from_custom(short_custom)

    def _both_flag(key: str, legacy: str | None = None) -> bool:
        values = []
        for g in (long_grid, short_grid):
            if g.get(key) is not None:
                values.append(bool(g.get(key)))
            elif legacy and g.get(legacy) is not None:
                values.append(bool(g.get(legacy)))
            else:
                values.append(False)
        return len(values) == 2 and all(values)

    def _tp_switch() -> bool:
        values = []
        for g in (long_grid, short_grid):
            val = None
            for key in (
                "hedge_tp_switch",
                "hedge_pair_tp_switch",
                "hedge_portfolio_tp_switch",
                "hedge_joint_switch",
            ):
                if g.get(key) is not None:
                    val = bool(g.get(key))
                    break
            values.append(bool(val) if val is not None else False)
        return len(values) == 2 and all(values)

    def _first_value(key: str, default=None):
        for g in (long_grid, short_grid):
            if g.get(key) is not None:
                return g.get(key)
        return default

    def _num(key: str) -> float:
        try:
            return float(_first_value(key, 0.0) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    try:
        target_profit = float(hedge.get("target_profit") or 0.0)
    except (TypeError, ValueError):
        target_profit = 0.0
    if not hedge.get("combo_close_enabled", target_profit > 0):
        target_profit = 0.0

    tp_switch = _tp_switch()
    pair_tp_enabled = _both_flag("hedge_pair_tp_enabled")
    pair_tp_mode = str(_first_value("hedge_pair_tp_mode", "ratio") or "ratio").lower()
    pair_tp_ratio = _num("hedge_pair_tp_ratio")
    pair_tp_amount = _num("hedge_pair_tp_amount")

    portfolio_tp_enabled = _both_flag("hedge_portfolio_tp_enabled")
    portfolio_tp_mode = str(
        _first_value("hedge_portfolio_tp_mode", "amount") or "amount"
    ).lower()
    portfolio_tp_ratio = _num("hedge_portfolio_tp_ratio")
    portfolio_tp_amount = _num("hedge_portfolio_tp_amount")
    portfolio_sl_enabled = _both_flag("hedge_portfolio_sl_enabled")
    portfolio_sl_mode = str(
        _first_value("hedge_portfolio_sl_mode", "ratio") or "ratio"
    ).lower()
    portfolio_sl_ratio = _num("hedge_portfolio_sl_ratio")
    portfolio_sl_amount = _num("hedge_portfolio_sl_amount")
    naked_leg_max_minutes = _num("hedge_naked_leg_max_minutes")
    net_exposure_band = _num("hedge_net_exposure_band")

    require_paired_entry = True
    naked_remove_on_timeout = True
    # 旧外部 combo 目标作为组合止盈金额兜底（单对向后兼容）
    if not portfolio_tp_enabled and target_profit > 0:
        portfolio_tp_enabled = True
        portfolio_tp_mode = "amount"
        portfolio_tp_amount = target_profit

    custom["hedge_combo"] = {
        "target_profit": target_profit,
        "group_name": hedge.get("group_name"),
        "report_path": str(report_path),
        "combo_close_enabled": bool(
            hedge.get("combo_close_enabled", target_profit > 0)
            or pair_tp_enabled
            or portfolio_tp_enabled
        ),
        "switch_enabled": bool(
            (portfolio_tp_enabled or pair_tp_enabled) and tp_switch
        ),
        "mode_label": hedge.get("mode_label") or "fixed_shared",
        "max_pairs": max_pairs,
        "tp_switch": tp_switch,
        "pair_tp_enabled": pair_tp_enabled,
        "pair_tp_mode": pair_tp_mode,
        "pair_tp_ratio": pair_tp_ratio,
        "pair_tp_amount": pair_tp_amount,
        "pair_tp_switch": tp_switch,
        "portfolio_tp_enabled": portfolio_tp_enabled,
        "portfolio_tp_mode": portfolio_tp_mode,
        "portfolio_tp_ratio": portfolio_tp_ratio,
        "portfolio_tp_amount": portfolio_tp_amount,
        "portfolio_tp_switch": tp_switch,
        "portfolio_sl_enabled": portfolio_sl_enabled,
        "portfolio_sl_mode": portfolio_sl_mode,
        "portfolio_sl_ratio": portfolio_sl_ratio,
        "portfolio_sl_amount": portfolio_sl_amount,
        "naked_leg_max_minutes": naked_leg_max_minutes,
        "require_paired_entry": require_paired_entry,
        "naked_remove_on_timeout": naked_remove_on_timeout,
        "net_exposure_band": net_exposure_band,
    }
    try:
        config["max_open_trades"] = int(config.get("max_open_trades") or 1) + int(
            short_config.get("max_open_trades") or 1
        )
    except (TypeError, ValueError):
        pass
    config["position_stacking"] = True
    try:
        config["dry_run_wallet"] = float(config.get("dry_run_wallet") or 0.0) + float(
            short_config.get("dry_run_wallet") or 0.0
        )
    except (TypeError, ValueError):
        pass
    config["strategy"] = "HedgeGridBacktest"
    out_path = long_path.with_name(f"{long_path.stem}_hedge_joint.json")
    ConfigService.write_json(out_path, config)
    return out_path


def _hedge_leg_split(result: dict, want_short: bool) -> dict:
    """从合并回测结果中按 is_short 拆出单腿视图（用于腿摘要展示）。"""
    trades = [
        t
        for t in ((result or {}).get("trades") or [])
        if isinstance(t, dict) and bool(t.get("is_short")) == want_short
    ]
    closed = [t for t in trades if not t.get("is_open")]
    profit = sum(_safe_float(t.get("profit_abs"), 0.0) for t in closed)
    wins = sum(1 for t in closed if _safe_float(t.get("profit_abs"), 0.0) > 0)
    n = len(closed)
    return {
        "trades": trades,
        "summary": {
            "total_trades": n,
            "absolute_profit": round(profit, 2),
            "win_rate": round(wins / n * 100, 1) if n else 0.0,
        },
    }


def _load_hedge_combo_report(report_path) -> dict | None:
    """读取 HedgeGridBacktest 策略写出的联合止盈仿真事件；文件不存在返回 None。"""
    if not report_path:
        return None
    try:
        data = json.loads(Path(report_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    events = []
    for index, event in enumerate(data.get("events") or [], 1):
        if not isinstance(event, dict):
            continue
        item = dict(event)
        item["index"] = index
        ts = item.get("timestamp")
        if ts:
            item["time"] = _report_timestamp_ms(ts)
        events.append(item)
    switch_enabled = bool(data.get("switch_enabled", True))
    combo_close_enabled = bool(data.get("combo_close_enabled", True))
    live_semantics = data.get("live_semantics")
    if not isinstance(live_semantics, list):
        live_semantics = [
            "仿真口径：组合权益=已平仓已实现+持仓浮盈，触发后重置基线可反复触发；",
            "实盘 combo_tp 为一次性触发（组启用标志触发后自动关闭，需手动重开）；",
            "实盘利润口径为 PositionService 浮盈+已实现汇总，手续费/资金费计入方式不同；",
            "回测强平以 custom_exit 市价单近似，实盘为真实市价单；",
            "回测换币使用历史扫描快照排名，实盘为实时扫描+机器人重启。",
        ]
    pair_tp_enabled = bool(data.get("pair_tp_enabled", False))
    portfolio_tp_enabled = bool(data.get("portfolio_tp_enabled", False))
    tp_switch = bool(
        data.get(
            "tp_switch",
            data.get("pair_tp_switch", data.get("portfolio_tp_switch", False)),
        )
    )
    pair_events = [e for e in events if e.get("level") == "pair"]
    portfolio_events = [e for e in events if e.get("level") == "portfolio"]
    has_subtype = any(e.get("subtype") for e in events)
    pair_tp_events = [
        e for e in pair_events if (e.get("subtype") or "take_profit") == "take_profit"
    ]
    naked_events = [e for e in pair_events if e.get("subtype") == "naked_timeout"]
    portfolio_tp_events = [
        e for e in portfolio_events
        if (e.get("subtype") or "take_profit") == "take_profit"
    ]
    portfolio_sl_events = [
        e for e in portfolio_events if e.get("subtype") == "stop_loss"
    ]
    if has_subtype:
        pair_trigger_count = len(pair_tp_events)
        naked_timeout_count = len(naked_events)
        portfolio_trigger_count = len(portfolio_tp_events)
        portfolio_sl_count = len(portfolio_sl_events)
    else:
        pair_trigger_count = _safe_int(data.get("pair_trigger_count"), len(pair_events))
        naked_timeout_count = 0
        portfolio_trigger_count = _safe_int(
            data.get("portfolio_trigger_count"), len(portfolio_events)
        )
        portfolio_sl_count = 0
    if switch_enabled:
        note = (
            "策略内两级止盈仿真：单币对冲止盈(per-pair)与对冲组合止盈(portfolio)各自"
            "按本轮增量触发并强平，空仓后按历史对冲评分 evolve_whitelist 轮换；"
            "强平以市价单近似。"
        )
    elif combo_close_enabled:
        note = (
            "策略内两级止盈仿真：达阈值时强平对应仓位；按配置不换币，"
            "平仓后继续在原交易对等待重新开仓。"
        )
    else:
        note = "两级止盈未启用，未触发平仓换币。"
    return {
        "target_profit": _safe_float(data.get("target_profit"), 0.0),
        "group_name": data.get("group_name"),
        "trigger_count": _safe_int(data.get("trigger_count"), len(events)),
        "pair_trigger_count": pair_trigger_count,
        "naked_timeout_count": naked_timeout_count,
        "portfolio_trigger_count": portfolio_trigger_count,
        "portfolio_sl_count": portfolio_sl_count,
        "max_pairs": _safe_int(data.get("max_pairs"), 1),
        "pair_tp_enabled": pair_tp_enabled,
        "pair_tp_mode": data.get("pair_tp_mode"),
        "pair_tp_ratio": _safe_float(data.get("pair_tp_ratio"), 0.0),
        "pair_tp_amount": _safe_float(data.get("pair_tp_amount"), 0.0),
        "tp_switch": tp_switch,
        "pair_tp_switch": tp_switch,
        "portfolio_tp_enabled": portfolio_tp_enabled,
        "portfolio_tp_mode": data.get("portfolio_tp_mode"),
        "portfolio_tp_ratio": _safe_float(data.get("portfolio_tp_ratio"), 0.0),
        "portfolio_tp_amount": _safe_float(data.get("portfolio_tp_amount"), 0.0),
        "portfolio_tp_switch": tp_switch,
        "portfolio_sl_enabled": bool(data.get("portfolio_sl_enabled", False)),
        "portfolio_sl_mode": data.get("portfolio_sl_mode"),
        "portfolio_sl_ratio": _safe_float(data.get("portfolio_sl_ratio"), 0.0),
        "portfolio_sl_amount": _safe_float(data.get("portfolio_sl_amount"), 0.0),
        "naked_leg_max_minutes": _safe_float(data.get("naked_leg_max_minutes"), 0.0),
        "require_paired_entry": True,
        "naked_remove_on_timeout": bool(data.get("naked_remove_on_timeout", True)),
        "net_exposure_band": _safe_float(data.get("net_exposure_band"), 0.0),
        "switch_enabled": switch_enabled,
        "combo_close_enabled": combo_close_enabled,
        "events": events,
        "simulated": True,
        "note": note,
        "live_semantics": live_semantics,
    }


def _finish_hedge_joint_result(
    combined: dict,
    legs: list[dict],
    hedge: dict,
    timeframe: str,
    timerange: str,
    report_path,
) -> dict:
    """合并单次 HedgeGridBacktest 回测结果为对冲展示结构。"""
    combined = combined if isinstance(combined, dict) else {}
    by_side = {leg["side"]: leg for leg in legs}
    leg_results = {
        "long": _hedge_leg_split(combined, False),
        "short": _hedge_leg_split(combined, True),
    }
    for trade in combined.get("trades") or []:
        if not isinstance(trade, dict):
            continue
        side = "short" if trade.get("is_short") else "long"
        leg_meta = by_side.get(side) or {}
        trade["hedge_side"] = side
        trade["hedge_bot_id"] = leg_meta.get("bot_id")
        trade["hedge_label"] = leg_meta.get("label")

    switch_enabled = bool(hedge.get("switch_enabled"))
    combo_close_enabled = bool(hedge.get("combo_close_enabled"))
    mode_label = hedge.get("mode_label") or ("joint_switch" if switch_enabled else "fixed_shared")
    max_pairs_note = f"最多 {hedge.get('max_pairs', 1)} 对"
    if switch_enabled:
        note = (
            f"单策略双向回测（{max_pairs_note}）：多空两腿共享同一钱包/时钟/历史名单；"
            "两级止盈为策略内仿真（单对/组合本轮增量触发→强平→空仓后换币）。"
        )
    elif combo_close_enabled:
        note = (
            f"单策略双向回测（{max_pairs_note}）：多空两腿共享同一钱包/时钟/历史名单；"
            "两级止盈为策略内仿真（单对/组合本轮增量触发→强平），按配置不换币。"
        )
    else:
        note = (
            f"单策略双向回测（{max_pairs_note}）：多空两腿共享同一钱包/时钟/固定交易对；"
            "未启用两级止盈，不模拟平仓换币。"
        )
    tp_switch = bool(
        hedge.get(
            "tp_switch",
            hedge.get("pair_tp_switch", hedge.get("portfolio_tp_switch", False)),
        )
    )
    merge_meta = {
        "mode": mode_label,
        "execution_mode": "hedge_shared_wallet",
        "shared_wallet": True,
        "pair_mode": "switch_scan" if switch_enabled else "fixed",
        "pair": None if switch_enabled else hedge.get("pair"),
        "timeframe": timeframe,
        "timerange": timerange,
        "joint_switch": switch_enabled,
        "switch_enabled": switch_enabled,
        "combo_close_enabled": combo_close_enabled,
        "max_pairs": hedge.get("max_pairs", 1),
        "tp_switch": tp_switch,
        "pair_tp_enabled": hedge.get("pair_tp_enabled", False),
        "pair_tp_mode": hedge.get("pair_tp_mode"),
        "pair_tp_ratio": hedge.get("pair_tp_ratio", 0.0),
        "pair_tp_amount": hedge.get("pair_tp_amount", 0.0),
        "pair_tp_switch": tp_switch,
        "portfolio_tp_enabled": hedge.get("portfolio_tp_enabled", False),
        "portfolio_tp_mode": hedge.get("portfolio_tp_mode"),
        "portfolio_tp_ratio": hedge.get("portfolio_tp_ratio", 0.0),
        "portfolio_tp_amount": hedge.get("portfolio_tp_amount", 0.0),
        "portfolio_tp_switch": tp_switch,
        "portfolio_sl_enabled": hedge.get("portfolio_sl_enabled", False),
        "portfolio_sl_mode": hedge.get("portfolio_sl_mode"),
        "portfolio_sl_ratio": hedge.get("portfolio_sl_ratio", 0.0),
        "portfolio_sl_amount": hedge.get("portfolio_sl_amount", 0.0),
        "naked_leg_max_minutes": hedge.get("naked_leg_max_minutes", 0.0),
        "require_paired_entry": True,
        "naked_remove_on_timeout": hedge.get("naked_remove_on_timeout", True),
        "net_exposure_band": hedge.get("net_exposure_band", 0.0),
        "target_profit": hedge.get("target_profit") if combo_close_enabled else 0.0,
        "shared_wallet": True,
        "temporary": bool(hedge.get("temporary")),
        "simulated": True,
        "group_id": hedge.get("group_id"),
        "group_name": hedge.get("group_name"),
        "long": _hedge_leg_public(by_side.get("long") or legs[0], leg_results["long"]),
        "short": _hedge_leg_public(by_side.get("short") or legs[-1], leg_results["short"]),
        "legs": [
            _hedge_leg_public(leg, leg_results.get(leg["side"]))
            for leg in legs
        ],
        "combo_replay": (
            _load_hedge_combo_report(report_path)
            or _replay_hedge_combo_triggers(
                leg_results["long"], leg_results["short"], hedge.get("target_profit")
            )
            if combo_close_enabled
            else None
        ),
        "note": note,
    }
    result = dict(combined)
    result["hedge"] = merge_meta
    result.setdefault("config", {})["hedge"] = mode_label

    # Compute MTM Sharpe/Sortino from equity curve (wallet snapshots)
    equity_curve = result.get("equity_curve", [])
    starting_balance = _safe_float(combined.get("summary", {}).get("starting_balance"), 0.0)
    if equity_curve and starting_balance > 0:
        sharpe_mtm, sortino_mtm = _equity_curve_ratios(equity_curve, starting_balance)
        if sharpe_mtm is not None:
            result.setdefault("summary", {})["sharpe_mtm"] = round(sharpe_mtm, 2)
        if sortino_mtm is not None:
            result.setdefault("summary", {})["sortino_mtm"] = round(sortino_mtm, 2)

    return {"success": True, **result}


def _start_hedge_backtest(bot_id: int, req: BacktestRequest, plan: dict, timerange: str):
    hedge = plan.get("hedge") or {}
    legs = hedge.get("legs") or []
    if len(legs) != 2:
        raise HTTPException(400, "对冲回测需要同时存在多、空两条腿机器人。")
    switch_enabled = bool(hedge.get("switch_enabled"))
    combo_close_enabled = bool(hedge.get("combo_close_enabled"))
    need_scanner = bool(hedge.get("scanner_enabled", switch_enabled))
    mode_label = hedge.get("mode_label") or (
        "joint_switch" if switch_enabled else "fixed_shared"
    )
    mode = "joint" if (need_scanner or switch_enabled) else "fixed"
    timeframe = req.timeframe or "30m"
    manifest = None
    if need_scanner:
        for leg in legs:
            manifest = _load_scanner_manifest(
                leg["bot"], leg["bot_id"], leg["side"], timerange, timeframe
            )
            if manifest is not None:
                break
        if manifest is None:
            raise HTTPException(
                400,
                "对冲多对/止盈换币回测需要先完成两阶段历史筛选数据下载，请重新点击「下载数据」。",
            )

    prepared = []
    cleanup_paths = []
    excluded_pairs = []
    for leg in legs:
        leg_excluded = leg.get("excluded_pairs") or []
        existing_config = leg.get("config_path")
        if existing_config:
            cleanup_paths.extend(
                Path(item) for item in (leg.get("cleanup_paths") or [])
            )
            if leg.get("cleanup_config"):
                cleanup_paths.append(Path(existing_config))
            prepared.append(
                {**leg, "config_path": Path(existing_config), "excluded_pairs": leg_excluded}
            )
            excluded_pairs.extend(leg_excluded)
            continue
        if need_scanner:
            kwargs = {
                "scanner_manifest": manifest,
                "require_scanner_manifest": True,
            }
        else:
            pairs = list(hedge.get("pairs") or [])
            pair = hedge.get("pair")
            if not pairs and pair:
                pairs = [pair]
            kwargs = {
                "force_fixed_pairs": pairs,
                "disable_scanner": True,
            }
        config_path = _prepare_backtest_config(
            leg["bot"],
            leg["bot_id"],
            leg["side"],
            timerange=timerange,
            timeframe=timeframe,
            **kwargs,
        )
        config_path, leg_excluded, leg_cleanup = _preflight_backtest_config(
            config_path, timerange=timerange, timeframe=timeframe
        )
        excluded_pairs.extend(leg_excluded)
        cleanup_paths.extend(leg_cleanup)
        prepared.append({**leg, "config_path": config_path, "excluded_pairs": leg_excluded})

    by_side = {leg["side"]: leg for leg in prepared}
    long_leg = by_side.get("long")
    short_leg = by_side.get("short")
    if long_leg is None or short_leg is None:
        for path in cleanup_paths:
            path.unlink(missing_ok=True)
        raise HTTPException(400, "联合回测需要同时存在多、空两条腿配置。")

    combo_report_path = (
        FREQTRADE_DIR / "user_data" / "backtest_results"
        / f"hedge_combo_{bot_id}_{int(time.time() * 1000)}.json"
    )
    hedge_meta = {
        **hedge,
        "switch_enabled": switch_enabled,
        "combo_close_enabled": combo_close_enabled,
        "target_profit": (
            _safe_float(hedge.get("target_profit"), 0.0) if combo_close_enabled else 0.0
        ),
        "mode_label": mode_label,
    }
    joint_config_path = _prepare_hedge_joint_config(
        long_leg["config_path"], short_leg["config_path"], hedge_meta, combo_report_path
    )
    cleanup_paths.append(joint_config_path)

    strategy_config = None
    try:
        summary_legs = []
        for leg in prepared:
            configured_grid = leg.get("configured_grid")
            if not isinstance(configured_grid, dict):
                configured_grid = _grid_grid_config(leg.get("bot") or {})
            summary_legs.append({
                "side": leg.get("side"),
                "label": leg.get("label"),
                "bot": leg.get("bot") or {},
                "configured_grid": configured_grid,
            })
        strategy_config = _build_strategy_config_summary(
            mode="hedge",
            strategy="HedgeGridBacktest",
            legs=summary_legs,
            effective_config=ConfigService.read_json(joint_config_path),
            hedge=hedge_meta,
        )
    except Exception as exc:
        print(f"[backtest] 构建对冲策略配置摘要失败（不影响回测）: {exc}")

    job = create_job(bot_id)
    job.cleanup_paths.extend(cleanup_paths)
    started_at = time.time()

    def _pipeline(run_command):
        job.set_progress(
            f"对冲回测 HedgeGridBacktest（共享钱包双腿，{mode_label}）",
            0, 1, (0.0, 100.0),
        )
        cmd = [
            FREQTRADE_EXE,
            "backtesting",
            "--config", str(joint_config_path),
            "--strategy", "HedgeGridBacktest",
            "-i", timeframe,
            "--timerange", timerange,
            "--cache", "day",
            "--export", "trades",
        ]
        response = run_command(
            cmd,
            str(FREQTRADE_DIR),
            "对冲回测 HedgeGridBacktest（共享钱包双腿）",
        )
        if not response.get("success"):
            return {
                "success": False,
                "error": response.get("error") or response.get("stdout", "")[-3000:],
            }
        parse_fn = _make_parse_fn(
            started_at,
            config={
                "side": "hedge",
                "timeframe": timeframe,
                "timerange": timerange,
                "strategy": "HedgeGridBacktest",
                "hedge_mode": mode_label,
                "shared_wallet": True,
                "strategy_config": strategy_config,
            },
        )
        combined = parse_fn(response.get("stdout") or "")
        return _finish_hedge_joint_result(
            combined, prepared, hedge_meta, timeframe, timerange, combo_report_path
        )

    run_pipeline_async(job, _pipeline)
    return {
        "job_id": job.job_id,
        "status": job.status,
        "bot_id": bot_id,
        "hedge": {
            "mode": mode_label,
            "execution_mode": "hedge_shared_wallet",
            "pair_mode": "switch_scan" if switch_enabled else "fixed",
            "pair": None if switch_enabled else hedge.get("pair"),
            "joint_switch": switch_enabled,
            "switch_enabled": switch_enabled,
            "combo_close_enabled": combo_close_enabled,
            "target_profit": hedge_meta["target_profit"],
            "shared_wallet": True,
            "temporary": bool(hedge.get("temporary")),
            "legs": [_hedge_leg_public(leg) for leg in prepared],
        },
        "excluded_pairs": excluded_pairs,
    }


def _normalize_temp_hedge_legs(raw_legs) -> list[dict]:
    if not isinstance(raw_legs, list) or len(raw_legs) != 2:
        raise HTTPException(400, "对冲临时回测需要同时提供多、空两条腿配置。")
    legs = []
    seen = set()
    for item in raw_legs:
        if not isinstance(item, dict):
            continue
        data = item.get("data") if isinstance(item.get("data"), dict) else item
        base = data.get("base") if isinstance(data, dict) else None
        if not isinstance(base, dict):
            raise HTTPException(400, "对冲临时回测腿配置缺少 base。")
        side = str(item.get("side") or base.get("hedge_side") or "").lower()
        if side not in ("long", "short"):
            side = (
                "short"
                if bool(base.get("enableShort")) and not bool(base.get("enableLong"))
                else "long"
            )
        if side in seen:
            raise HTTPException(400, "对冲临时回测必须包含 long 和 short 两条腿。")
        seen.add(side)
        legs.append({"side": side, "data": data})
    if seen != {"long", "short"}:
        raise HTTPException(400, "对冲临时回测必须包含 long 和 short 两条腿。")
    legs.sort(key=lambda item: 0 if item["side"] == "long" else 1)
    return legs


def _harden_temp_hedge_config(
    cfg: dict,
    pair: str | None,
    *,
    scanner_enabled: bool = False,
    pairs=None,
) -> dict:
    exchange = cfg.setdefault("exchange", {})
    exchange["pair_whitelist"] = list(pairs or ([pair] if pair else []))
    exchange["key"] = ""
    exchange["secret"] = ""
    exchange.pop("password", None)
    custom = cfg.setdefault("custom_params", {})
    if not scanner_enabled:
        custom.pop("historical_scanner_universe", None)
        custom.pop("historical_scanner_snapshots", None)
        custom.pop("historical_mcap_supplies", None)
    inner = custom.get("config") if isinstance(custom.get("config"), dict) else {}
    candidates = [inner.get("grid"), custom.get("grid")]
    for grid_cfg in candidates:
        if isinstance(grid_cfg, dict):
            if scanner_enabled:
                grid_cfg["hedge_mode"] = True
                grid_cfg["dynamic_whitelist"] = True
                grid_cfg["scanner_enabled"] = True
            else:
                grid_cfg["scanner_enabled"] = False
                grid_cfg["dynamic_whitelist"] = False
                grid_cfg["hedge_mode"] = False
            grid_cfg["pair_tp_enabled"] = False
    for pairlist in cfg.get("pairlists", []):
        if isinstance(pairlist, dict) and pairlist.get("method") == "StaticPairList":
            pairlist["allow_inactive"] = True
    return cfg


def _temp_hedge_scanner_enabled(grid: dict) -> bool:
    if not isinstance(grid, dict):
        return False
    return bool(
        grid.get("dynamic_whitelist")
        or grid.get("scanner_accumulate")
        or grid.get("scanner_enabled")
        or grid.get("smart_range_mode")
        or grid.get("hedge_mode")
    )


def _build_temp_hedge_leg(leg: dict, bot_id: int, timeframe: str, out_dir: Path) -> dict:
    data = leg["data"]
    side = leg["side"]
    base = copy.deepcopy(data.get("base") or {})
    pairs = [
        item.get("name") if isinstance(item, dict) else item
        for item in (base.get("pair") or [])
    ]
    pairs = [pair for pair in pairs if isinstance(pair, str) and pair]

    grid_payload = copy.deepcopy(data.get("gridConfig") or {})
    grid = grid_payload.get("grid") if isinstance(grid_payload.get("grid"), dict) else grid_payload
    if not isinstance(grid, dict):
        raise HTTPException(400, "对冲临时回测缺少网格配置。")
    configured_grid = copy.deepcopy(grid)
    scanner_enabled = _temp_hedge_scanner_enabled(grid)

    if not pairs and not scanner_enabled:
        raise HTTPException(400, "对冲临时回测缺少交易对，请先选择对冲币种。")
    pair = pairs[0] if pairs else None
    try:
        max_pairs = max(1, int(base.get("maxOpenTrades") or 1))
    except (TypeError, ValueError):
        max_pairs = 1
    base["pair"] = list(pairs)
    base["strategyType"] = "grid"
    base["pairSelectionMode"] = "hedge"
    base["enableLong"] = side == "long"
    base["enableShort"] = side == "short"
    base["maxOpenTrades"] = max_pairs
    base["hedgeMode"] = True
    base["tradingMode"] = "futures"

    grid["hedge_mode"] = True
    grid["hedge_side"] = side
    grid["dynamic_whitelist"] = True
    grid["pair_tp_enabled"] = False
    grid_payload["grid"] = grid

    out_path = out_dir / f"config_temp_{side}.json"
    cfg = ConfigService._build_config(
        bot_id=bot_id,
        side=side,
        base=base,
        strategy_params=grid_payload,
        strategy_type="grid",
        template=BASE_TEMPLATE,
        port=8000,
        db_file=out_dir / f"temp_{side}.sqlite",
    )
    cfg["timeframe"] = timeframe
    _harden_temp_hedge_config(
        cfg, pair, scanner_enabled=scanner_enabled, pairs=pairs,
    )
    ConfigService.write_json(out_path, cfg)
    return {
        "bot_id": bot_id,
        "side": side,
        "pair": pair,
        "pairs": list(pairs),
        "max_pairs": max_pairs,
        "scanner_enabled": scanner_enabled,
        "label": f"{base.get('name') or 'hedge-temp'}-{side}",
        "bot": {
            "id": bot_id,
            "name": base.get("name") or f"hedge-temp-{side}",
            "strategyType": "grid",
            "pair": list(pairs),
            "maxOpenTrades": max_pairs,
            "tradingMode": "futures",
            "gridConfig": {"grid": copy.deepcopy(grid)},
        },
        "config_path": out_path,
        "configured_grid": configured_grid,
        "cleanup_config": True,
        "cleanup_paths": [out_path, out_dir / f"temp_{side}.sqlite"],
        "excluded_pairs": [],
        "temporary": True,
    }


def _apply_manifest_to_hedge_temp_config(
    config_path: Path, manifest: dict, bot: dict, side: str
) -> None:
    """把历史扫描 manifest 注入草稿对冲临时腿配置（等价 _prepare_backtest_config 的 manifest 分支）。"""
    cfg = ConfigService.read_json(config_path)
    exchange = cfg.setdefault("exchange", {})
    exchange["pair_whitelist"] = list(manifest.get("selected_union") or [])
    custom = cfg.setdefault("custom_params", {})
    custom["historical_scanner_universe"] = manifest.get("candidate_pairs") or []
    custom["historical_scanner_snapshots"] = manifest.get("snapshot_path")
    settings = _scanner_filter_settings(bot, side)
    if settings and settings.get("mcap_top_n", 0) > 0:
        supply_pairs = manifest.get("candidate_pairs") or []
        frozen = manifest.get("mcap_supplies") or {}
        if isinstance(frozen, dict) and frozen:
            custom["historical_mcap_supplies"] = {
                pair: frozen[pair] for pair in supply_pairs if pair in frozen
            }
        else:
            supplies = _fetch_circulating_supplies()
            custom["historical_mcap_supplies"] = (
                _pair_mcap_supplies(supply_pairs, supplies) if supplies else {}
            )
    else:
        custom.pop("historical_mcap_supplies", None)
    for pairlist in cfg.get("pairlists", []):
        if isinstance(pairlist, dict) and pairlist.get("method") == "StaticPairList":
            pairlist["allow_inactive"] = True
    ConfigService.write_json(config_path, cfg)


def _temp_hedge_combo_meta(first_leg: dict) -> dict:
    """从草稿对冲网格配置构造两级止盈/换币回测元数据（与实盘字段同口径）。"""
    grid = _grid_grid_config(first_leg.get("bot") or {})
    try:
        pair_tp_enabled = bool(grid.get("hedge_pair_tp_enabled"))
        pair_tp_mode = str(grid.get("hedge_pair_tp_mode") or "ratio").lower()
        pair_tp_ratio = float(grid.get("hedge_pair_tp_ratio") or 0.0)
        pair_tp_amount = float(grid.get("hedge_pair_tp_amount") or 0.0)
        tp_switch = bool(
            grid.get(
                "hedge_tp_switch",
                grid.get(
                    "hedge_pair_tp_switch",
                    grid.get(
                        "hedge_portfolio_tp_switch",
                        grid.get("hedge_joint_switch", True),
                    ),
                ),
            )
        )
        portfolio_tp_enabled = bool(grid.get("hedge_portfolio_tp_enabled"))
        portfolio_tp_mode = str(grid.get("hedge_portfolio_tp_mode") or "amount").lower()
        portfolio_tp_ratio = float(grid.get("hedge_portfolio_tp_ratio") or 0.0)
        portfolio_tp_amount = float(grid.get("hedge_portfolio_tp_amount") or 0.0)
        portfolio_sl_enabled = bool(grid.get("hedge_portfolio_sl_enabled"))
        portfolio_sl_mode = str(grid.get("hedge_portfolio_sl_mode") or "ratio").lower()
        portfolio_sl_ratio = float(grid.get("hedge_portfolio_sl_ratio") or 0.0)
        portfolio_sl_amount = float(grid.get("hedge_portfolio_sl_amount") or 0.0)
        naked_leg_max_minutes = float(grid.get("hedge_naked_leg_max_minutes") or 0.0)
        require_paired_entry = True
        naked_remove_on_timeout = True
        net_exposure_band = float(grid.get("hedge_net_exposure_band") or 0.0)
    except (TypeError, ValueError):
        pair_tp_enabled = portfolio_tp_enabled = False
        pair_tp_mode = portfolio_tp_mode = "amount"
        pair_tp_ratio = pair_tp_amount = 0.0
        portfolio_tp_ratio = portfolio_tp_amount = 0.0
        tp_switch = False
        portfolio_sl_enabled = False
        portfolio_sl_mode = "ratio"
        portfolio_sl_ratio = portfolio_sl_amount = 0.0
        naked_leg_max_minutes = net_exposure_band = 0.0
        require_paired_entry = True
        naked_remove_on_timeout = True
    pair_close_enabled = bool(
        pair_tp_enabled
        and (
            (pair_tp_mode == "ratio" and pair_tp_ratio > 0)
            or (pair_tp_mode != "ratio" and pair_tp_amount > 0)
        )
    )
    portfolio_close_enabled = bool(
        portfolio_tp_enabled
        and (
            (portfolio_tp_mode == "ratio" and portfolio_tp_ratio > 0)
            or (portfolio_tp_mode != "ratio" and portfolio_tp_amount > 0)
        )
    )
    combo_close_enabled = bool(pair_close_enabled or portfolio_close_enabled)
    switch_enabled = bool(combo_close_enabled and tp_switch)
    if switch_enabled:
        mode_label = "joint_switch"
    elif combo_close_enabled:
        mode_label = "combo_close_only"
    else:
        mode_label = "fixed_shared"
    pairs = list(first_leg.get("pairs") or [])
    max_pairs = max(1, int(first_leg.get("max_pairs") or 1))
    return {
        "pair": pairs[0] if pairs else None,
        "pairs": pairs,
        "max_pairs": max_pairs,
        "scanner_enabled": bool(first_leg.get("scanner_enabled")),
        "mode_label": mode_label,
        "switch_enabled": switch_enabled,
        "combo_close_enabled": combo_close_enabled,
        "target_profit": (
            portfolio_tp_amount
            if portfolio_close_enabled and portfolio_tp_mode != "ratio"
            else 0.0
        ),
        "group_name": grid.get("hedge_group") or None,
        "tp_switch": tp_switch,
        "pair_tp_enabled": pair_close_enabled,
        "pair_tp_mode": pair_tp_mode,
        "pair_tp_ratio": pair_tp_ratio,
        "pair_tp_amount": pair_tp_amount,
        "pair_tp_switch": tp_switch,
        "portfolio_tp_enabled": portfolio_close_enabled,
        "portfolio_tp_mode": portfolio_tp_mode,
        "portfolio_tp_ratio": portfolio_tp_ratio,
        "portfolio_tp_amount": portfolio_tp_amount,
        "portfolio_tp_switch": tp_switch,
        "portfolio_sl_enabled": portfolio_sl_enabled,
        "portfolio_sl_mode": portfolio_sl_mode,
        "portfolio_sl_ratio": portfolio_sl_ratio,
        "portfolio_sl_amount": portfolio_sl_amount,
        "naked_leg_max_minutes": naked_leg_max_minutes,
        "require_paired_entry": require_paired_entry,
        "naked_remove_on_timeout": naked_remove_on_timeout,
        "net_exposure_band": net_exposure_band,
        "shared_wallet": True,
        "temporary": True,
    }


def _start_temp_hedge_backtest(bot_id: int, req: BacktestRequest, raw_legs, timerange: str):
    legs = _normalize_temp_hedge_legs(raw_legs)
    timeframe = req.timeframe or "30m"
    out_dir = Path(
        tempfile.mkdtemp(
            prefix=f"hedge_bt_{bot_id}_",
            dir=str(FREQTRADE_DIR / "user_data" / "backtest_results"),
        )
    )
    try:
        prepared = [
            _build_temp_hedge_leg(leg, bot_id, timeframe, out_dir) for leg in legs
        ]
        scanner_enabled = any(leg.get("scanner_enabled") for leg in prepared)
        manifest = None
        if scanner_enabled:
            for leg in prepared:
                manifest = _load_scanner_manifest(
                    leg["bot"], leg["bot_id"], leg["side"], timerange, timeframe
                )
                if manifest is not None:
                    break
            if manifest is None:
                raise HTTPException(
                    400,
                    "对冲多对/最优筛选回测需要先完成两阶段历史筛选数据下载，"
                    "请重新点击「下载数据」。",
                )
        for leg in prepared:
            if scanner_enabled:
                _apply_manifest_to_hedge_temp_config(
                    leg["config_path"], manifest, leg["bot"], leg["side"]
                )
            config_path, leg_excluded, leg_cleanup = _preflight_backtest_config(
                leg["config_path"], timerange=timerange, timeframe=timeframe
            )
            leg["config_path"] = config_path
            leg["excluded_pairs"] = leg_excluded
            leg["cleanup_paths"] = list(
                dict.fromkeys(
                    [*(leg.get("cleanup_paths") or []), *leg_cleanup, config_path]
                )
            )
        if not scanner_enabled and prepared[0].get("pair") != prepared[1].get("pair"):
            raise HTTPException(400, "对冲临时回测的两条腿必须使用同一交易对")
        hedge_meta = _temp_hedge_combo_meta(prepared[0])
        hedge_meta["legs"] = prepared
        return _start_hedge_backtest(
            bot_id,
            req,
            {"mode": "joint" if scanner_enabled else "fixed", "hedge": hedge_meta},
            timerange,
        )
    except Exception:
        shutil.rmtree(out_dir, ignore_errors=True)
        raise





@router.post("/{bot_id}/backtest/start")
async def start_backtest(bot_id: int, req: BacktestRequest):
    LicenseService.ensure_can_start()
    LicenseService.ensure_quota("backtest_concurrency")
    if not FREQTRADE_EXE:
        raise HTTPException(500, "freqtrade 可执行文件未找到")

    bot = BotManager.get(bot_id)
    if not bot:
        raise HTTPException(404, "bot not found")

    # 防止同一 bot 并发多个回测任务
    existing_backtests = [
        j for j in list_jobs(bot_id=bot_id)
        if j["kind"] == "backtest" and j["status"] in ("pending", "queued", "running")
    ]
    if existing_backtests:
        raise HTTPException(
            409,
            f"该机器人已有回测任务正在运行（job_id: {existing_backtests[0]['job_id']}），请等待完成或先取消。"
        )

    timerange = req.timerange or _default_timerange()
    if req.hedge_legs:
        return _start_temp_hedge_backtest(bot_id, req, req.hedge_legs, timerange)
    hedge_plan = _hedge_backtest_plan(bot, bot_id)
    if hedge_plan.get("mode") in ("fixed", "joint"):
        return _start_hedge_backtest(bot_id, req, hedge_plan, timerange)
    if (hedge_plan.get("hedge") or {}).get("missing_peer"):
        raise HTTPException(
            400,
            "未找到对冲对侧机器人。请先保存对冲组生成多空两个机器人，或重新打开页面后重试。",
        )
    side = _resolve_backtest_side(bot, req.side)
    _require_historic_market_cap_support(bot, side)

    # 仅记录 exchange 相关字段名（不含值），排查配置来源时用，不回吐任何密钥
    print(f"[debug] bot keys = {list(bot.keys())}")
    print(
        f"[debug] exchange-related fields = {sorted(k for k in bot if 'xchange' in k or 'api' in k.lower())}")

    enable_long = bool(bot.get("enableLong", True))
    enable_short = bool(bot.get("enableShort", False))
    if side == "long" and not enable_long:
        raise HTTPException(400, "当前机器人未启用做多，无法回测 long 方向")
    if side == "short" and not enable_short:
        raise HTTPException(400, "当前机器人未启用做空，无法回测 short 方向")

    timerange = req.timerange or _default_timerange()
    config_path = _prepare_backtest_config(
        bot,
        bot_id,
        side,
        timerange=timerange,
        timeframe=req.timeframe,
        require_scanner_manifest=_scanner_config(bot, side) is not None,
    )
    config_path, excluded_pairs, cleanup_paths = _preflight_backtest_config(
        config_path, timerange=timerange, timeframe=req.timeframe
    )

    strategy_type = bot.get("strategyType") or "dca"
    strategy = strategy_class(strategy_type, side)
    if not strategy:
        for path in cleanup_paths:
            path.unlink(missing_ok=True)
        raise HTTPException(400, f"未知策略类型: {strategy_type}/{side}")

    strategy_config = None
    try:
        if strategy_type == "grid":
            configured_grid = _grid_grid_config(bot)
            configured_params = {}
        else:
            configured_grid = {}
            side_cfg = bot.get(f"{side}Config") or {}
            configured_params = side_cfg if isinstance(side_cfg, dict) else {}
        strategy_config = _build_strategy_config_summary(
            mode="single",
            strategy=strategy,
            side=side,
            legs=[{
                "side": side,
                "label": side,
                "bot": bot,
                "configured_grid": configured_grid,
                "configured_params": configured_params,
            }],
            effective_config=ConfigService.read_json(config_path),
        )
    except Exception as exc:
        print(f"[backtest] 构建策略配置摘要失败（不影响回测）: {exc}")

    cmd = [
        FREQTRADE_EXE,
        "backtesting",
        "--config", str(config_path),
        "--strategy", strategy,
        "-i", req.timeframe,
        "--timerange", timerange,
        "--cache", "day",
        "--export", "trades",
    ]

    print(f"[backtest:start] bot={bot_id} job cmd = {' '.join(cmd)}")

    started_at = time.time()
    job = create_job(bot_id)
    job.cleanup_paths.extend(cleanup_paths)
    run_job_async(
        job=job,
        cmd=cmd,
        cwd=str(FREQTRADE_DIR),
        parse_result_fn=_make_parse_fn(  # ← 传入启动时间和报告元数据
            started_at,
            config={
                "side": side,
                "timeframe": req.timeframe,
                "timerange": timerange,
                "strategy": strategy,
                "strategy_config": strategy_config,
            },
        ),
    )

    return {
        "job_id": job.job_id,
        "status": job.status,
        "bot_id": bot_id,
        "excluded_pairs": excluded_pairs,
    }


@router.get("/{bot_id}/backtest/progress/{job_id}")
async def backtest_progress(bot_id: int, job_id: str):
    job = get_job(job_id)
    if not job:
        raise HTTPException(404, "job not found")
    if job.bot_id != bot_id:
        raise HTTPException(400, "job / bot 不匹配")

    finished = job.status in ("success", "failed", "cancelled")
    return job.to_public(include_result=finished)


@router.get("/{bot_id}/backtest/report/{job_id}")
async def download_backtest_report(bot_id: int, job_id: str):
    LicenseService.ensure_features_allowed(["backtest_export"])
    job = get_job(job_id)
    if not job:
        raise HTTPException(404, "job not found")
    if job.bot_id != bot_id:
        raise HTTPException(400, "job / bot 不匹配")
    if job.kind != "backtest":
        raise HTTPException(400, "job 不是回测任务")
    if job.status != "success" or not isinstance(job.result, dict):
        raise HTTPException(400, "回测尚未成功完成，无法生成报告")

    try:
        report_text = _build_backtest_report_text(job)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(500, f"生成回测报告失败：{exc}") from exc

    filename = (
        f"backtest_report_bot{bot_id}_{job_id}_"
        f"{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.txt"
    )
    return Response(
        content=report_text,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/{bot_id}/backtest/logs/{job_id}")
async def download_backtest_logs(bot_id: int, job_id: str):
    """下载回测运行日志"""
    job = get_job(job_id)
    if not job:
        raise HTTPException(404, "job not found")
    if job.bot_id != bot_id:
        raise HTTPException(400, "job / bot 不匹配")
    if job.kind != "backtest":
        raise HTTPException(400, "job 不是回测任务")

    # 获取完整日志
    log_text = "".join(job.log_lines) if job.log_lines else job.log_tail or ""

    if not log_text:
        raise HTTPException(400, "回测日志为空")

    filename = (
        f"backtest_logs_bot{bot_id}_{job_id}_"
        f"{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.txt"
    )
    return Response(
        content=log_text,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/{bot_id}/backtest/cancel/{job_id}")
async def backtest_cancel(bot_id: int, job_id: str):
    job = get_job(job_id)
    if not job:
        raise HTTPException(404, "job not found")
    job.cancel()
    return {"success": True, "job_id": job_id, "status": job.status}

# 任务结束后调度数据保留清理（等待在跑任务全部结束后执行）
backtest_job.register_job_finished_hook(
    lambda job: schedule_retention_cleanup()
)
