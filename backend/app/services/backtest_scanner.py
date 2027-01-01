# ============================================================
# 回测扫描器历史预计算（自 backend/app/api/backtest.py 拆分，1C）
# 含 manifest/selection store（索引文件路径与缓存签名不可变）、
# 多进程 worker（顶层可导入，spawn 安全）、历史扫描预计算入口。
# ============================================================
import hashlib
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
from fastapi import HTTPException

from app.core.defaults import trend_filter_master_enabled
from app.services.backtest_data import (
    FUNDING_RATE_TIMEFRAME,
    LEGACY_FUNDING_RATE_TIMEFRAME,
    _get_data_dir,
    _pair_to_filename,
    _parse_timerange,
    _tf_to_seconds,
)
from app.services.backtest_config import (
    _MCAP_SUPPLY_CACHE_PATH,
    _backtest_universe_pairs,
    _fetch_circulating_supplies,
    _get_htf_timeframes,
    _grid_grid_config,
    _pair_mcap_supplies,
    _require_historic_market_cap_support,
    _scanner_config,
    _scanner_filter_settings,
)
from config.settings import FREQTRADE_DIR

__all__ = [
    "_scanner_selection_identity",
    "_file_content_signature",
    "_mcap_supply_cache_fetched_at",
    "_scanner_manifest_index_identity",
    "_scanner_manifest_index_path",
    "_write_scanner_manifest_index",
    "_scanner_manifest_context",
    "_load_scanner_manifest",
    "_funding_data_signature",
    "_selection_store_path",
    "_load_selection_store",
    "_save_selection_store",
    "_load_scanner_market_data",
    "_scanner_worker_init",
    "_scanner_worker_select",
    "_precompute_historical_scanner",
]

def _scanner_selection_identity(scanner) -> dict:
    """快照选币身份白名单：只收真正影响历史选币结果的字段。

    以前整份 grid 配置进哈希，改 time_stop/elastic_slots/趋势过滤等交易参数
    也会使快照失效并用当时数据重算，选币漂移导致历史回测不可复现。
    白名单须覆盖所有选币消费点（hedge/accumulate/targets/smart_range_mode
    与 filters 的 volume/mcap TopN）；smart_range_mode 本身只影响运行时
    区间边界计算（不进快照），保留进身份是保守做法，切换区间策略时最多
    多重算一次。新增任何影响选币的字段必须同步加进这里。
    """
    if not isinstance(scanner, dict):
        return {}

    def _int(key):
        try:
            return int(float(scanner.get(key, 0) or 0))
        except (TypeError, ValueError):
            return 0

    def _float(key, default=0.0):
        try:
            return float(scanner.get(key, default) or default)
        except (TypeError, ValueError):
            return default

    pinned_pairs = []
    for key in ("pinned_pairs", "pinned_pairs_short"):
        for item in (scanner.get(key) or []):
            name = item.get("name") if isinstance(item, dict) else item
            if isinstance(name, str) and name and name not in pinned_pairs:
                pinned_pairs.append(name)

    return {
        "hedge_mode": bool(scanner.get("hedge_mode", False)),
        "pinned_pairs": sorted(pinned_pairs),
        "scanner_enabled": bool(scanner.get("scanner_enabled", False)),
        "dynamic_whitelist": bool(scanner.get("dynamic_whitelist", False)),
        "dynamic_whitelist_interval_hours": _float("dynamic_whitelist_interval_hours"),
        "scanner_accumulate": bool(scanner.get("scanner_accumulate", False)),
        "scanner_optimal_min_score": _float("scanner_optimal_min_score"),
        # 换币最小增益门与未持仓成员滞回淘汰（影响白名单演化，需进身份）
        "scanner_swap_min_score_gain": _float("scanner_swap_min_score_gain", 5.0),
        "scanner_evict_stale_rounds": _int("scanner_evict_stale_rounds"),
        "scanner_evict_hysteresis": _float("scanner_evict_hysteresis", 5.0),
        "scanner_target_long": _int("scanner_target_long"),
        "scanner_target_short": _int("scanner_target_short"),
        # 候选池硬过滤与每轮新增/替换数量（影响选币与白名单演化，需进身份）
        "scanner_min_atr_pct": _float("scanner_min_atr_pct", 3.0),
        "scanner_max_hurst": _float("scanner_max_hurst", 0.65),
        "scanner_max_adx": _float("scanner_max_adx", 0.0),
        "scanner_daily_trend_enable": bool(scanner.get("scanner_daily_trend_enable", False)),
        "scanner_daily_ema_fast": _int("scanner_daily_ema_fast") or 20,
        "scanner_daily_ema_mid": _int("scanner_daily_ema_mid") or 50,
        "scanner_daily_ema_slow": _int("scanner_daily_ema_slow") or 200,
        "scanner_per_round_batch": _int("scanner_per_round_batch"),
        "smart_range_mode": str(scanner.get("smart_range_mode", "") or "").lower(),
    }


# ── 阶段4：文件内容签名缓存 ────────────────────────────────
# manifest 校验对每个 4h/1d 文件算 sha256；同一进程内文件 (size,mtime_ns)
# 未变时直接复用哈希，变化才重算。签名语义不变（仍以内容哈希为准），
# 只是避免重复读盘。键含绝对路径，容量上限防长驻内存膨胀。
_FILE_SIG_CACHE: dict = {}
_FILE_SIG_CACHE_MAX = 8192


def _file_content_signature(path: Path) -> list:
    """数据文件内容签名 [文件名, 大小, sha256]；文件缺失时后两项为 None。

    以前只用 size+mtime，重下载修正同尺寸内容可能撞签名、反之同内容
    重下载又会白白失效。内容哈希保证签名只随真实数据变化。
    阶段4：(size, mtime_ns) 未变时复用已算哈希，不重复读文件。
    """
    try:
        stat = path.stat()
    except OSError:
        return [path.name, None, None]
    key = str(path)
    cached = _FILE_SIG_CACHE.get(key)
    if cached is not None and cached[0] == stat.st_size and cached[1] == stat.st_mtime_ns:
        return [path.name, stat.st_size, cached[2]]
    digest = hashlib.sha256()
    try:
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return [path.name, None, None]
    hexdigest = digest.hexdigest()
    if len(_FILE_SIG_CACHE) >= _FILE_SIG_CACHE_MAX:
        _FILE_SIG_CACHE.clear()
    _FILE_SIG_CACHE[key] = (stat.st_size, stat.st_mtime_ns, hexdigest)
    return [path.name, stat.st_size, hexdigest]


def _mcap_supply_cache_fetched_at() -> str | None:
    """读取 CoinGecko 供应量缓存的拉取时间（manifest 溯源用），无缓存返回 None。"""
    try:
        cached = json.loads(_MCAP_SUPPLY_CACHE_PATH.read_text(encoding="utf-8"))
        fetched_at = cached.get("fetched_at")
        return str(fetched_at) if fetched_at else None
    except (OSError, json.JSONDecodeError):
        return None


def _scanner_manifest_index_identity(
    bot: dict, bot_id: int, side: str, timerange: str, timeframe: str
) -> dict:
    scanner = _scanner_config(bot, side) or {}
    scanner_identity = _scanner_selection_identity(scanner)
    return {
        "version": 5,
        "bot_id": bot_id,
        "side": "hedge" if scanner.get("hedge_mode") else side,
        "timerange": timerange,
        "timeframe": timeframe,
        "trading_mode": str(bot.get("tradingMode") or "futures").lower(),
        "scanner": scanner_identity,
        "filters": _scanner_filter_settings(bot, side) or {},
    }


def _scanner_manifest_index_path(
    bot: dict, bot_id: int, side: str, timerange: str, timeframe: str
) -> Path:
    identity = _scanner_manifest_index_identity(
        bot, bot_id, side, timerange, timeframe
    )
    key = hashlib.sha256(
        json.dumps(identity, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:24]
    return (
        FREQTRADE_DIR
        / "user_data"
        / "backtest_results"
        / "historical_scanner"
        / f"{key}.index.json"
    )


def _write_scanner_manifest_index(
    bot: dict,
    bot_id: int,
    side: str,
    timerange: str,
    timeframe: str,
    manifest_path: Path,
) -> None:
    index_path = _scanner_manifest_index_path(
        bot, bot_id, side, timerange, timeframe
    )
    index_path.parent.mkdir(parents=True, exist_ok=True)
    index = {
        "identity": _scanner_manifest_index_identity(
            bot, bot_id, side, timerange, timeframe
        ),
        "manifest_path": str(manifest_path),
    }
    temporary_index = index_path.with_suffix(".tmp")
    temporary_index.write_text(
        json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    os.replace(temporary_index, index_path)


def _scanner_manifest_context(
    bot: dict,
    bot_id: int,
    side: str,
    timerange: str,
    timeframe: str,
    candidate_pairs: list[str] | None = None,
) -> tuple[list[str], dict, Path, Path]:
    pairs = candidate_pairs or _backtest_universe_pairs(bot, side)
    trading_mode = str(bot.get("tradingMode") or "futures").lower()
    exchange_name = "binance"
    data_dir = _get_data_dir(exchange_name, trading_mode)
    scanner = _scanner_config(bot, side) or {}
    if not bool(scanner.get("hedge_mode")):
        pinned_key = "pinned_pairs_short" if str(side).lower() == "short" else "pinned_pairs"
        pinned_candidates = []
        for item in (scanner.get(pinned_key) or []):
            name = item.get("name") if isinstance(item, dict) else item
            if isinstance(name, str) and name and name not in pinned_candidates:
                pinned_candidates.append(name)
        if pinned_candidates:
            pairs = list(dict.fromkeys(list(pairs) + pinned_candidates))
    scanner_identity = _scanner_selection_identity(scanner)
    settings = _scanner_filter_settings(bot, side) or {}
    data_signature = []
    # 4h 参与选币打分；仅当日线趋势过滤开启（非对冲）时 1d 才参与选币，
    # 关闭时不应要求/校验候选池 1d 数据，避免额外下载与无谓的签名失效。
    daily_enabled = (
        bool(scanner.get("scanner_daily_trend_enable", False))
        and not bool(scanner.get("hedge_mode"))
    )
    candle_specs = [("4h", trading_mode)]
    if daily_enabled:
        candle_specs.append(("1d", trading_mode))
    for pair in pairs:
        stem = _pair_to_filename(pair)
        for tf, candle_type in candle_specs:
            path = data_dir / f"{stem}-{tf}-{candle_type}.feather"
            data_signature.append(_file_content_signature(path))
    if settings.get("mcap_top_n"):
        # 市值代理依赖流通供应量：用供应量值内容哈希进签名（非缓存文件 stat），
        # 缓存文件被重写但数值不变时不误失效，数值变化时必然失效重算。
        try:
            supplies_cached = json.loads(
                _MCAP_SUPPLY_CACHE_PATH.read_text(encoding="utf-8")
            ).get("supplies") or {}
        except (OSError, json.JSONDecodeError):
            supplies_cached = {}
        supplies_digest = hashlib.sha256(
            json.dumps(supplies_cached, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        data_signature.append([_MCAP_SUPPLY_CACHE_PATH.name, supplies_digest])
    identity = {
        "version": 4,
        "bot_id": bot_id,
        "side": "hedge" if scanner.get("hedge_mode") else side,
        "timerange": timerange,
        "timeframe": timeframe,
        "trading_mode": trading_mode,
        "scanner": scanner_identity,
        "filters": settings,
        "pairs": pairs,
        "data": data_signature,
    }
    key = hashlib.sha256(
        json.dumps(identity, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:24]
    root = FREQTRADE_DIR / "user_data" / "backtest_results" / "historical_scanner"
    return pairs, identity, root / f"{key}.json", root / f"{key}.jsonl"


def _load_scanner_manifest(
    bot: dict, bot_id: int, side: str, timerange: str, timeframe: str
) -> dict | None:
    index_path = _scanner_manifest_index_path(
        bot, bot_id, side, timerange, timeframe
    )
    try:
        index = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if index.get("identity") != _scanner_manifest_index_identity(
        bot, bot_id, side, timerange, timeframe
    ):
        return None
    manifest_path = Path(index.get("manifest_path", ""))
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    candidate_pairs = manifest.get("candidate_pairs")
    if not isinstance(candidate_pairs, list):
        return None
    _, identity, expected_path, snapshots_path = _scanner_manifest_context(
        bot, bot_id, side, timerange, timeframe, candidate_pairs
    )
    if (
        manifest.get("identity") != identity
        or manifest_path != expected_path
        or manifest.get("snapshot_path") != str(snapshots_path)
        or not isinstance(manifest.get("selected_union"), list)
        or not snapshots_path.exists()
    ):
        return None
    return manifest


def _latest_scanner_manifest_hint(bot: dict, bot_id: int, side: str) -> str:
    """找出与当前 bot/side 的 scanner 身份一致的最近一次 manifest 区间，
    供回测失败文案提示用户用同一区间回测或重新下载。无匹配返回空串。"""
    root = FREQTRADE_DIR / "user_data" / "backtest_results" / "historical_scanner"
    if not root.exists():
        return ""
    scanner = _scanner_config(bot, side)
    if scanner is None:
        return ""
    try:
        from app.services.backtest_scanner import _scanner_selection_identity as _ident_fn
    except Exception:
        return ""
    want = _ident_fn(scanner)
    best = None
    for idx_path in root.glob("*.index.json"):
        try:
            idx = json.loads(idx_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        ident = idx.get("identity") or {}
        if ident.get("bot_id") != bot_id or ident.get("side") != side:
            continue
        if (ident.get("scanner") or {}) != want:
            continue
        tr, tf = ident.get("timerange"), ident.get("timeframe")
        if not tr or not tf:
            continue
        mtime = idx_path.stat().st_mtime
        if best is None or mtime > best[0]:
            best = (mtime, tr, tf)
    if best is None:
        return ""
    return f"最近一次可用区间为 {best[1]}（周期 {best[2]}），请用该区间重新回测，或重新下载数据。"


def _funding_data_signature(pairs: list[str], data_dir: Path, include_funding: bool) -> list:
    """资金费率 feather 文件指纹：funding 参与选币打分，数据更新须使快照复用失效。"""
    if not include_funding:
        return []
    signature = []
    for pair in pairs:
        stem = _pair_to_filename(pair)
        for tf in (LEGACY_FUNDING_RATE_TIMEFRAME, FUNDING_RATE_TIMEFRAME):
            path = data_dir / f"{stem}-{tf}-funding_rate.feather"
            signature.append(_file_content_signature(path))
    return signature


def _selection_store_path(selection_identity: dict) -> Path:
    """跨 timerange 的按 cutoff 选币结果存储路径。

    identity 只含选币相关字段（scanner/filters/方向/数量/数据指纹），
    不含 timerange/bot_id/策略参数——改区间或策略配置可复用，
    数据文件更新则整体失效重算。
    """
    key = hashlib.sha256(
        json.dumps(selection_identity, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:24]
    return (
        FREQTRADE_DIR
        / "user_data"
        / "backtest_results"
        / "historical_scanner"
        / f"selections_{key}.json"
    )


def _load_selection_store(path: Path, selection_identity: dict) -> dict:
    try:
        store = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if store.get("version") != 6 or store.get("identity") != selection_identity:
        return {}
    cutoffs = store.get("cutoffs")
    if not isinstance(cutoffs, dict):
        return {}
    # 值为 pairs list（常规模式）或 scores dict（累积最优模式 {symbol: score}）
    normalized = {}
    for cutoff, value in cutoffs.items():
        if isinstance(value, dict):
            normalized[str(cutoff)] = {
                str(sym): float(score)
                for sym, score in value.items()
                if isinstance(score, (int, float))
            }
        elif isinstance(value, list):
            normalized[str(cutoff)] = [
                str(pair) for pair in value if isinstance(pair, str)
            ]
    return normalized


def _save_selection_store(path: Path, selection_identity: dict, cutoffs: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(
            {
                "version": 6,
                "identity": selection_identity,
                "cutoffs": cutoffs,
            },
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    os.replace(temporary, path)


def _load_scanner_market_data(
    pairs: list[str], data_dir: Path, candle_type: str, include_funding: bool
) -> tuple[dict, dict, dict]:
    """加载全市场 4h K 线与可选资金费率 feather，主进程与并行 worker 共用。"""
    frames = {}
    funding_frames_1h = {}
    funding_frames_8h = {}
    for pair in pairs:
        stem = _pair_to_filename(pair)
        candle_path = data_dir / f"{stem}-4h-{candle_type}.feather"
        try:
            frame = pd.read_feather(candle_path)
        except (OSError, ValueError):
            continue
        if not frame.empty:
            frames[pair] = frame
        if include_funding:
            funding_1h_path = (
                data_dir / f"{stem}-{FUNDING_RATE_TIMEFRAME}-funding_rate.feather"
            )
            funding_8h_path = (
                data_dir
                / f"{stem}-{LEGACY_FUNDING_RATE_TIMEFRAME}-funding_rate.feather"
            )
            loaded = False
            try:
                funding_frame = pd.read_feather(funding_1h_path)
                if not funding_frame.empty:
                    funding_frames_1h[pair] = funding_frame
                    loaded = True
            except (OSError, ValueError):
                pass
            if not loaded:
                try:
                    funding_frame = pd.read_feather(funding_8h_path)
                    if not funding_frame.empty:
                        funding_frames_8h[pair] = funding_frame
                except (OSError, ValueError):
                    pass
    return frames, funding_frames_1h, funding_frames_8h


def _load_scanner_daily_data(pairs: list[str], data_dir: Path, candle_type: str) -> dict:
    """加载全市场 1d K 线（选币日线趋势过滤用）；缺失币不加入，由调用方 fail-closed。"""
    daily_frames = {}
    for pair in pairs:
        stem = _pair_to_filename(pair)
        daily_path = data_dir / f"{stem}-1d-{candle_type}.feather"
        try:
            frame = pd.read_feather(daily_path)
        except (OSError, ValueError):
            continue
        if not frame.empty:
            daily_frames[pair] = frame
    return daily_frames


# ── 预计算并行 worker（spawn 进程，各自独立加载数据，纯本地计算无 API 调用）──
# 阶段4：fork 继承用父进程已加载数据（模块全局，fork 后子进程直接可见）
_SCANNER_PARENT_FRAMES = None
_SCANNER_PARENT_FUNDING_1H = None
_SCANNER_PARENT_FUNDING_8H = None
_SCANNER_PARENT_VIEWS = None
_SCANNER_PARENT_FV1H = None
_SCANNER_PARENT_FV8H = None
_SCANNER_PARENT_DAILY_FRAMES = None
_SCANNER_PARENT_DAILY_VIEWS = None
_SCANNER_PARENT_INDICATOR_VIEWS = None
_SCANNER_PARENT_DAILY_TREND_VIEWS = None
_SCANNER_IV_VIEWS = None
_SCANNER_WORKER_FRAMES = None
_SCANNER_WORKER_FUNDING_1H = None
_SCANNER_WORKER_FUNDING_8H = None
_SCANNER_WORKER_PARAMS = None
_SCANNER_WORKER_HFR_PREPARED = None
_SCANNER_WORKER_SELECT = None
_SCANNER_WORKER_DIRECTION_SCORES = None
_SCANNER_WORKER_VIEWS = None
_SCANNER_WORKER_FV1H = None
_SCANNER_WORKER_FV8H = None
_SCANNER_WORKER_DAILY_FRAMES = None
_SCANNER_WORKER_DAILY_VIEWS = None
_SCANNER_WORKER_INDICATOR_VIEWS = None
_SCANNER_WORKER_DAILY_TREND_VIEWS = None
_SCANNER_WORKER_INIT_ERROR = None


def _scanner_worker_init(
    data_dir: str,
    candle_type: str,
    pairs: list[str],
    include_funding: bool,
    params: dict,
) -> None:
    global _SCANNER_WORKER_FRAMES, _SCANNER_WORKER_FUNDING_1H
    global _SCANNER_WORKER_FUNDING_8H, _SCANNER_WORKER_PARAMS
    global _SCANNER_WORKER_SELECT, _SCANNER_WORKER_DIRECTION_SCORES
    global _SCANNER_WORKER_HFR_PREPARED
    global _SCANNER_WORKER_VIEWS, _SCANNER_WORKER_FV1H, _SCANNER_WORKER_FV8H
    global _SCANNER_WORKER_DAILY_FRAMES, _SCANNER_WORKER_DAILY_VIEWS
    global _SCANNER_WORKER_INDICATOR_VIEWS, _SCANNER_WORKER_DAILY_TREND_VIEWS
    global _SCANNER_WORKER_INIT_ERROR
    _SCANNER_WORKER_INIT_ERROR = None
    try:
        if str(FREQTRADE_DIR) not in sys.path:
            sys.path.insert(0, str(FREQTRADE_DIR))
        # 策略同步由主进程在创建进程池前完成，worker 内不再重复 sync_strategies()
        from user_data.strategies.HistoricalScanner import (
            historical_direction_scores,
            historical_funding_rates_prepared,
            prepare_daily_trend_views,
            prepare_indicator_views,
            prepare_scan_views,
            select_historical_candidates,
        )

        _SCANNER_WORKER_HFR_PREPARED = (
            historical_funding_rates_prepared if include_funding else None
        )
        _SCANNER_WORKER_SELECT = select_historical_candidates
        _SCANNER_WORKER_DIRECTION_SCORES = historical_direction_scores
        _SCANNER_WORKER_FRAMES, _SCANNER_WORKER_FUNDING_1H, _SCANNER_WORKER_FUNDING_8H = (
            _load_scanner_market_data(
                pairs, Path(data_dir), candle_type, include_funding
            )
        )
        _SCANNER_WORKER_VIEWS = prepare_scan_views(_SCANNER_WORKER_FRAMES)
        _SCANNER_WORKER_INDICATOR_VIEWS = prepare_indicator_views(_SCANNER_WORKER_VIEWS)
        if params.get("daily_trend_enable"):
            _SCANNER_WORKER_DAILY_FRAMES = _load_scanner_daily_data(
                pairs, Path(data_dir), candle_type
            )
            _SCANNER_WORKER_DAILY_VIEWS = prepare_scan_views(
                _SCANNER_WORKER_DAILY_FRAMES,
                timeframe_seconds=_tf_to_seconds("1d"),
                need_volume=False,
            )
            _SCANNER_WORKER_DAILY_TREND_VIEWS = prepare_daily_trend_views(
                _SCANNER_WORKER_DAILY_VIEWS,
                params.get("daily_ema_fast", 20),
                params.get("daily_ema_mid", 50),
                params.get("daily_ema_slow", 200),
            )
        else:
            _SCANNER_WORKER_DAILY_FRAMES = {}
            _SCANNER_WORKER_DAILY_VIEWS = {}
            _SCANNER_WORKER_DAILY_TREND_VIEWS = {}
        _SCANNER_WORKER_FV1H = (
            prepare_scan_views(
                _SCANNER_WORKER_FUNDING_1H,
                timeframe_seconds=_tf_to_seconds(FUNDING_RATE_TIMEFRAME),
                need_volume=False,
            )
            if include_funding
            else {}
        )
        _SCANNER_WORKER_FV8H = (
            prepare_scan_views(
                _SCANNER_WORKER_FUNDING_8H,
                timeframe_seconds=_tf_to_seconds(LEGACY_FUNDING_RATE_TIMEFRAME),
                need_volume=False,
            )
            if include_funding
            else {}
        )
        _SCANNER_WORKER_PARAMS = params
    except Exception as exc:
        # initializer 抛异常会让 Pool 静默重建 worker 并永久无结果；
        # 记录错误交给任务函数抛出，使父进程能捕获并回退顺序计算。
        _SCANNER_WORKER_INIT_ERROR = f"{type(exc).__name__}: {exc}"


def _scanner_worker_init_fork(
    frames: dict,
    funding_1h: dict,
    funding_8h: dict,
    scan_views: dict,
    funding_views_1h: dict,
    funding_views_8h: dict,
    params: dict,
    include_funding: bool,
    daily_frames: dict | None = None,
    daily_views: dict | None = None,
    indicator_views: dict | None = None,
    daily_trend_views: dict | None = None,
) -> None:
    """fork 上下文初始化：直接继承父进程已加载的 frames/views（零重读）。

    仅 Linux fork 安全；Windows spawn 不可用（initializer 参数需可 pickle，
    大 dict 序列化反而更慢）。spawn 路径保持原 _scanner_worker_init 不变。
    """
    global _SCANNER_WORKER_FRAMES, _SCANNER_WORKER_FUNDING_1H
    global _SCANNER_WORKER_FUNDING_8H, _SCANNER_WORKER_PARAMS
    global _SCANNER_WORKER_SELECT, _SCANNER_WORKER_DIRECTION_SCORES
    global _SCANNER_WORKER_HFR_PREPARED
    global _SCANNER_WORKER_VIEWS, _SCANNER_WORKER_FV1H, _SCANNER_WORKER_FV8H
    global _SCANNER_WORKER_DAILY_FRAMES, _SCANNER_WORKER_DAILY_VIEWS
    global _SCANNER_WORKER_INDICATOR_VIEWS, _SCANNER_WORKER_DAILY_TREND_VIEWS
    global _SCANNER_WORKER_INIT_ERROR
    _SCANNER_WORKER_INIT_ERROR = None
    if str(FREQTRADE_DIR) not in sys.path:
        sys.path.insert(0, str(FREQTRADE_DIR))
    from user_data.strategies.HistoricalScanner import (
        historical_direction_scores,
        historical_funding_rates_prepared,
        select_historical_candidates,
    )
    _SCANNER_WORKER_HFR_PREPARED = (
        historical_funding_rates_prepared if include_funding else None
    )
    _SCANNER_WORKER_SELECT = select_historical_candidates
    _SCANNER_WORKER_DIRECTION_SCORES = historical_direction_scores
    _SCANNER_WORKER_FRAMES = frames
    _SCANNER_WORKER_FUNDING_1H = funding_1h
    _SCANNER_WORKER_FUNDING_8H = funding_8h
    _SCANNER_WORKER_VIEWS = scan_views
    _SCANNER_WORKER_FV1H = funding_views_1h
    _SCANNER_WORKER_FV8H = funding_views_8h
    _SCANNER_WORKER_DAILY_FRAMES = daily_frames or {}
    _SCANNER_WORKER_DAILY_VIEWS = daily_views or {}
    _SCANNER_WORKER_INDICATOR_VIEWS = indicator_views or {}
    _SCANNER_WORKER_DAILY_TREND_VIEWS = daily_trend_views or {}
    _SCANNER_WORKER_PARAMS = params


def _prefetched_scanner_globals() -> dict | None:
    """fork 时把父进程已加载全局打包进模块全局，init 直接取用（避免 pickle 大对象）。

    fork 子进程与父进程共享同一内存快照，模块全局变量天然可见；
    本函数仅做存在性检查，取不到返回 None 由调用方回退 spawn 全量加载。
    """
    frames = globals().get("_SCANNER_PARENT_FRAMES")
    if frames is None:
        return None
    return {
        "frames": frames,
        "funding_1h": globals().get("_SCANNER_PARENT_FUNDING_1H", {}),
        "funding_8h": globals().get("_SCANNER_PARENT_FUNDING_8H", {}),
        "views": globals().get("_SCANNER_PARENT_VIEWS", {}),
        "fv1h": globals().get("_SCANNER_PARENT_FV1H", {}),
        "fv8h": globals().get("_SCANNER_PARENT_FV8H", {}),
        "daily_frames": globals().get("_SCANNER_PARENT_DAILY_FRAMES", {}),
        "daily_views": globals().get("_SCANNER_PARENT_DAILY_VIEWS", {}),
        "indicator_views": globals().get("_SCANNER_PARENT_INDICATOR_VIEWS", {}),
        "daily_trend_views": globals().get("_SCANNER_PARENT_DAILY_TREND_VIEWS", {}),
    }


def _scanner_worker_init_inherited(params: dict, include_funding: bool) -> None:
    """fork 初始化（继承路径）：frames/views 已由父进程写入模块全局，零 IO。"""
    packed = _prefetched_scanner_globals()
    if packed is None:
        raise RuntimeError("fork 继承数据不可用，应回退 spawn 路径")
    _scanner_worker_init_fork(
        packed["frames"], packed["funding_1h"], packed["funding_8h"],
        packed["views"], packed["fv1h"], packed["fv8h"],
        params, include_funding,
        packed.get("daily_frames", {}), packed.get("daily_views", {}),
        packed.get("indicator_views", {}), packed.get("daily_trend_views", {}),
    )


def _scanner_iv_chunk_worker(symbols: list) -> dict:
    """fork worker：对父进程 scan_views 的一片 symbol 子集跑 prepare_indicator_views。

    结果与串行 prepare_indicator_views(全量 views) 逐 symbol 完全一致；
    输入经 fork 继承的模块全局 _SCANNER_IV_VIEWS 读取，零 pickle 开销。
    """
    from user_data.strategies.HistoricalScanner import prepare_indicator_views

    parent_views = _SCANNER_IV_VIEWS or {}
    views = {s: parent_views[s] for s in symbols if s in parent_views}
    return prepare_indicator_views(views) if views else {}


def _scanner_iv_spawn_chunk_worker(chunk_views: dict) -> dict:
    """spawn worker：对传入的 symbol 子集视图跑 prepare_indicator_views。

    与串行 prepare_indicator_views 逐 symbol 完全一致；仅无 fork 平台使用，
    父进程按 symbol 切片经 pickle 传入，避免每个 worker 重复全市场加载/计算。
    """
    if str(FREQTRADE_DIR) not in sys.path:
        sys.path.insert(0, str(FREQTRADE_DIR))
    from user_data.strategies.HistoricalScanner import prepare_indicator_views

    return prepare_indicator_views(chunk_views) if chunk_views else {}


def _scanner_worker_select(task: tuple[str, str]) -> tuple[str, object]:
    """计算单个 cutoff 的选币结果；与主进程顺序路径逐字同口径。"""
    if _SCANNER_WORKER_INIT_ERROR:
        raise RuntimeError(f"scanner worker 初始化失败: {_SCANNER_WORKER_INIT_ERROR}")
    cutoff, as_of_iso = task
    as_of = pd.Timestamp(as_of_iso)
    params = _SCANNER_WORKER_PARAMS
    rates = {}
    if _SCANNER_WORKER_HFR_PREPARED is not None:
        rates.update(
            _SCANNER_WORKER_HFR_PREPARED(
                _SCANNER_WORKER_FV8H,
                as_of,
                timeframe_seconds=_tf_to_seconds(LEGACY_FUNDING_RATE_TIMEFRAME),
            )
        )
        rates.update(
            _SCANNER_WORKER_HFR_PREPARED(
                _SCANNER_WORKER_FV1H,
                as_of,
                timeframe_seconds=_tf_to_seconds(FUNDING_RATE_TIMEFRAME),
            )
        )
    if not params.get("hedge"):
        # 普通/最优筛选统一返回 {symbol: score} 分数表（按分数降序，top score_keep），
        # 白名单由策略侧按实盘同口径逐 cutoff 逐步累积演化
        return cutoff, _SCANNER_WORKER_DIRECTION_SCORES(
            _SCANNER_WORKER_FRAMES,
            as_of,
            volume_top_n=params["volume_top_n"],
            direction=params["direction"],
            funding_rates=rates,
            mcap_top_n=params["mcap_top_n"],
            mcap_supplies=params["mcap_supplies"],
            prepared=_SCANNER_WORKER_VIEWS,
            keep=None if not hedge else params.get("score_keep"),
            min_atr_pct=params.get("min_atr_pct"),
            max_hurst=params.get("max_hurst"),
            max_adx=params.get("max_adx"),
            daily_frames=_SCANNER_WORKER_DAILY_FRAMES,
            daily_prepared=_SCANNER_WORKER_DAILY_VIEWS,
            daily_trend_enable=params.get("daily_trend_enable", False),
            daily_ema_fast=params.get("daily_ema_fast", 20),
            daily_ema_mid=params.get("daily_ema_mid", 50),
            daily_ema_slow=params.get("daily_ema_slow", 200),
            indicator_views=_SCANNER_WORKER_INDICATOR_VIEWS,
            daily_trend_views=_SCANNER_WORKER_DAILY_TREND_VIEWS,
        )
    selected = _SCANNER_WORKER_SELECT(
        _SCANNER_WORKER_FRAMES,
        as_of,
        volume_top_n=params["volume_top_n"],
        target_count=params["target_count"],
        direction=params["direction"],
        hedge=True,
        funding_rates=rates,
        mcap_top_n=params["mcap_top_n"],
        mcap_supplies=params["mcap_supplies"],
        prepared=_SCANNER_WORKER_VIEWS,
        min_atr_pct=params.get("min_atr_pct"),
        max_hurst=params.get("max_hurst"),
        max_adx=params.get("max_adx"),
        daily_frames=_SCANNER_WORKER_DAILY_FRAMES,
        daily_prepared=_SCANNER_WORKER_DAILY_VIEWS,
        daily_trend_enable=params.get("daily_trend_enable", False),
        daily_ema_fast=params.get("daily_ema_fast", 20),
        daily_ema_mid=params.get("daily_ema_mid", 50),
        daily_ema_slow=params.get("daily_ema_slow", 200),
        indicator_views=_SCANNER_WORKER_INDICATOR_VIEWS,
        daily_trend_views=_SCANNER_WORKER_DAILY_TREND_VIEWS,
    )
    return cutoff, selected


def _precompute_historical_scanner(
    bot: dict,
    bot_id: int,
    side: str,
    timerange: str,
    timeframe: str,
    prepared_timerange: str | None = None,
    progress_callback=None,
    init_progress_callback=None,
) -> dict:
    def _report_init(current, total, label):
        if init_progress_callback is None:
            return
        try:
            init_progress_callback(current, total, label)
        except Exception:
            pass

    _require_historic_market_cap_support(bot, side)
    pairs, identity, manifest_path, snapshots_path = _scanner_manifest_context(
        bot, bot_id, side, timerange, timeframe
    )
    if manifest_path.exists() and snapshots_path.exists():
        try:
            cached = json.loads(manifest_path.read_text(encoding="utf-8"))
            if cached.get("identity") == identity:
                _write_scanner_manifest_index(
                    bot, bot_id, side, timerange, timeframe, manifest_path
                )
                return cached
        except (OSError, json.JSONDecodeError):
            pass

    if str(FREQTRADE_DIR) not in sys.path:
        sys.path.insert(0, str(FREQTRADE_DIR))
    # 确保 user_data.strategies 为最新同步版本（根目录 strategies/ 为事实来源）
    try:
        from app.core.strategy_sync import sync_strategies
        sync_strategies()
    except Exception:
        pass
    if str(bot.get("tradingMode") or "futures").lower() == "futures":
        from user_data.strategies.HistoricalScanner import (
            historical_direction_scores,
            historical_funding_rates,
            historical_funding_rates_prepared,
            prepare_daily_trend_views,
            prepare_indicator_views,
            prepare_scan_views,
            select_historical_candidates,
        )
    else:
        from user_data.strategies.HistoricalScanner import (
            historical_direction_scores,
            prepare_daily_trend_views,
            prepare_indicator_views,
            prepare_scan_views,
            select_historical_candidates,
        )

        historical_funding_rates = None
        historical_funding_rates_prepared = None

    data_dir = _get_data_dir(
        "binance", str(bot.get("tradingMode") or "futures").lower()
    )
    candle_type = data_dir.name
    _report_init(0, 1, "加载全市场 4h/资金费率数据")
    frames, funding_frames_1h, funding_frames_8h = _load_scanner_market_data(
        pairs, data_dir, candle_type, historical_funding_rates is not None
    )
    if not frames:
        raise HTTPException(
            400,
            "筛选阶段没有可用的 4h 历史数据，请先检查交易所下载日志和候选市场数据覆盖。",
        )
    # 向量化预计算视图：每币一次性构建，逐 cutoff 走 searchsorted（结果与 pandas 路径一致）
    scan_views = prepare_scan_views(frames)
    funding_views_1h = (
        prepare_scan_views(
            funding_frames_1h,
            timeframe_seconds=_tf_to_seconds(FUNDING_RATE_TIMEFRAME),
            need_volume=False,
        )
        if historical_funding_rates is not None
        else {}
    )
    funding_views_8h = (
        prepare_scan_views(
            funding_frames_8h,
            timeframe_seconds=_tf_to_seconds(LEGACY_FUNDING_RATE_TIMEFRAME),
            need_volume=False,
        )
        if historical_funding_rates is not None
        else {}
    )
    _report_init(1, 1, "加载全市场 4h/资金费率数据")

    scanner = _scanner_config(bot, side) or {}
    settings = _scanner_filter_settings(bot, side) or {}
    hedge = bool(scanner.get("hedge_mode"))
    direction = "SHORT" if side == "short" else "LONG"
    pinned_pairs = []
    if not hedge:
        pinned_key = "pinned_pairs_short" if side == "short" else "pinned_pairs"
        for item in (scanner.get(pinned_key) or []):
            name = item.get("name") if isinstance(item, dict) else item
            if isinstance(name, str) and name and name not in pinned_pairs:
                pinned_pairs.append(name)
    # 非对冲（普通/最优）逐 cutoff 统一存分数表（按分数降序，top score_keep），
    # 白名单由策略侧按实盘同口径逐步累积演化；容量统一为 maxOpenTrades
    accumulate = bool(scanner.get("scanner_accumulate")) and not hedge
    try:
        if hedge:
            whitelist_cap = 1
        else:
            slot_cap = max(1, int(bot.get("maxOpenTrades") or 1))
            pinned_count = len(pinned_pairs)
            scan_slots = max(0, slot_cap - pinned_count)
            whitelist_cap = pinned_count + scan_slots
            # 与实盘/策略侧同口径：多因子扫描候选池 = 剩余扫描槽位 × 3
            if bool(scanner.get("dynamic_whitelist") or scanner.get("scanner_enabled")):
                try:
                    mult = int(float(scanner.get("signal_candidate_pool_mult", 3) or 3))
                except (TypeError, ValueError):
                    mult = 3
                whitelist_cap = pinned_count + scan_slots * max(1, min(10, mult))
    except (TypeError, ValueError):
        whitelist_cap = 1
    score_keep = max(8, whitelist_cap * 2) if not hedge else 0
    try:
        optimal_min_score = float(scanner.get("scanner_optimal_min_score", 55.0))
    except (TypeError, ValueError):
        optimal_min_score = 55.0
    # 候选池硬过滤默认值与现行一致：ATR>0 低于阈值丢弃，Hurst>上限丢弃，ADX>上限丢弃（0=禁用）
    try:
        min_atr_pct = float(scanner.get("scanner_min_atr_pct", 3.0))
    except (TypeError, ValueError):
        min_atr_pct = 3.0
    try:
        max_hurst = float(scanner.get("scanner_max_hurst", 0.65))
    except (TypeError, ValueError):
        max_hurst = 0.65
    try:
        max_adx = float(scanner.get("scanner_max_adx", 0.0))
    except (TypeError, ValueError):
        max_adx = 0.0
    daily_trend_enable = bool(scanner.get("scanner_daily_trend_enable", False)) and not hedge
    try:
        daily_ema_fast = max(2, int(scanner.get("scanner_daily_ema_fast", 20) or 20))
    except (TypeError, ValueError):
        daily_ema_fast = 20
    try:
        daily_ema_mid = max(daily_ema_fast + 1, int(scanner.get("scanner_daily_ema_mid", 50) or 50))
    except (TypeError, ValueError):
        daily_ema_mid = max(daily_ema_fast + 1, 50)
    try:
        daily_ema_slow = max(daily_ema_mid + 1, int(scanner.get("scanner_daily_ema_slow", 200) or 200))
    except (TypeError, ValueError):
        daily_ema_slow = max(daily_ema_mid + 1, 200)
    if daily_trend_enable:
        _report_init(0, 1, "加载全市场 1d 数据")
    daily_frames = (
        _load_scanner_daily_data(pairs, data_dir, candle_type)
        if daily_trend_enable else {}
    )
    daily_views = (
        prepare_scan_views(
            daily_frames,
            timeframe_seconds=_tf_to_seconds("1d"),
            need_volume=False,
        )
        if daily_frames else {}
    )
    if daily_trend_enable:
        _report_init(1, 1, "加载全市场 1d 数据")
    # indicator_views / daily_trend_views 延迟到 pending 与并行模式确定后再构建：
    # spawn 并行时每个 worker 会自行构建，父进程避免重复计算一份无用视图。
    # 每轮新增/替换数量：0=自动（普通 min(3,cap)、最优 1、对冲 1）
    try:
        per_round_batch = int(scanner.get("scanner_per_round_batch", 0) or 0)
    except (TypeError, ValueError):
        per_round_batch = 0
    if per_round_batch <= 0:
        if hedge:
            target_count = 1
        elif accumulate:
            target_count = 1
        else:
            target_count = min(3, whitelist_cap)
    else:
        target_count = max(1, min(per_round_batch, whitelist_cap))

    mcap_top_n = int(settings.get("mcap_top_n", 0) or 0)
    mcap_supplies = None
    if mcap_top_n > 0:
        supplies = _fetch_circulating_supplies()
        if supplies is None:
            raise HTTPException(
                400,
                "历史市值代理数据（CoinGecko 流通供应量）获取失败，无法应用市值 TopN 过滤。"
                "请稍后重试或将市值 TopN 设为 0。",
            )
        mcap_supplies = _pair_mcap_supplies(pairs, supplies)

    selection_identity = {
        "version": 7,
        "side": identity["side"],
        "trading_mode": identity["trading_mode"],
        "scanner": identity["scanner"],
        "filters": identity["filters"],
        "pairs": sorted(pairs),
        "data": identity["data"],
        "funding_data": _funding_data_signature(
            pairs, data_dir, historical_funding_rates is not None
        ),
        "direction": direction,
        "hedge": hedge,
        "target_count": target_count,
        "accumulate": accumulate,
        "whitelist_cap": whitelist_cap,
        "optimal_min_score": optimal_min_score,
        "score_keep": score_keep,
        "volume_top_n": settings.get("volume_top_n", 200),
        "mcap_top_n": mcap_top_n,
    }
    # 评分表身份与策略演化参数分离：非对冲缓存完整分数表，只改持仓/准入分/每轮数量时不重算选币
    score_identity = {
        k: v for k, v in selection_identity.items()
        if k not in (
            "version", "target_count", "whitelist_cap",
            "optimal_min_score", "score_keep", "accumulate",
        )
    }
    # 手选常驻白名单只影响白名单演化/数据下载集合，不参与选币评分；
    # 从评分缓存身份中剔除，改 pinned 不触发全市场评分重算。
    if isinstance(score_identity.get("scanner"), dict):
        score_identity["scanner"] = {
            k: v for k, v in score_identity["scanner"].items()
            if k != "pinned_pairs"
        }
    score_identity["version"] = 8
    store_identity = selection_identity if hedge else score_identity
    selection_store_path = _selection_store_path(store_identity)
    stored_cutoffs = _load_selection_store(selection_store_path, store_identity)

    start_text, end_text = _parse_timerange(prepared_timerange or timerange)
    start = datetime.strptime(start_text, "%Y%m%d").replace(tzinfo=timezone.utc)
    end = datetime.strptime(end_text, "%Y%m%d").replace(
        hour=23, minute=59, second=59, tzinfo=timezone.utc
    )
    step_seconds = 4 * 60 * 60
    step = timedelta(seconds=step_seconds)
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    first_step = ((int((start - epoch).total_seconds()) + step_seconds - 1) // step_seconds) * step_seconds
    cursor = epoch + timedelta(seconds=first_step)
    steps = []
    cursor = epoch + timedelta(seconds=first_step)
    while cursor <= end:
        as_of = pd.Timestamp(cursor)
        steps.append((as_of, as_of.floor("4h").isoformat()))
        cursor += step

    pending = [
        (cutoff, as_of.isoformat())
        for as_of, cutoff in steps
        if cutoff not in stored_cutoffs
    ]

    import multiprocessing
    import platform as _platform
    _cpu_count = os.cpu_count() or 1
    _env_workers = str(os.getenv("DCATP_SCANNER_PRECOMPUTE_WORKERS", "") or "").strip()
    if not _env_workers or _env_workers.lower() in ("auto", "0"):
        workers = min(_cpu_count, 8)
    else:
        try:
            workers = max(1, min(int(_env_workers), _cpu_count))
        except (TypeError, ValueError):
            workers = min(_cpu_count, 8)
    try:
        chunksize = max(1, int(os.getenv("DCATP_SCANNER_PRECOMPUTE_CHUNKSIZE", "16") or 16))
    except (TypeError, ValueError):
        chunksize = 16
    _env_mode = str(os.getenv("DCATP_SCANNER_PRECOMPUTE_MODE", "") or "").strip().lower()
    _fork_available = (
        _platform.system() != "Windows"
        and "fork" in multiprocessing.get_all_start_methods()
    )
    if not _env_mode or _env_mode == "auto":
        # 默认线程模式：父进程只加载/预计算一次全市场数据与 indicator_views，
        # 线程共享同一份只读视图。旧的 spawn 路径会让每个 worker 重复全量读盘
        # 并重算 Hurst 循环（内存/耗时按 worker 数放大，且首个 cutoff 完成前无
        # 任何进度输出，表现为卡在“按历史时点预计算多因子名单”）。
        #
        # Linux 上不能默认 fork：后端是 uvicorn 多线程进程（线程池/调度器），
        # 多线程进程 fork 会继承其它线程持有的锁并在子进程里永远等待——
        # 表现为所有 worker 0% CPU 卡死（Docker 下曾卡 2 小时）。需要进程并行
        # 可显式设置 DCATP_SCANNER_PRECOMPUTE_MODE=spawn（安全）或 process。
        _mode = "thread"
    else:
        _mode = _env_mode
    _use_threads = _mode in ("thread", "threads", "threadpool")
    _use_fork = not _use_threads and _fork_available
    _spawn_parallel = (
        not _use_threads and not _use_fork and workers > 1 and len(pending) > 1
    )

    def _prepare_indicator_views_with_progress(views: dict) -> dict:
        if not views:
            return {}
        symbols = list(views)
        total = len(symbols)
        label = "预计算技术指标（Hurst/ADX/EMA）"
        _report_init(0, total, label)
        # 无 fork 平台（Windows）用 spawn 进程池按 symbol 分片并行：每个 symbol
        # 只计算一次，结果与串行逐字一致；避免父进程单线程跑数分钟 Hurst 循环。
        if workers > 1 and total > 1 and not _fork_available:
            try:
                chunk_count = min(workers, total)
                iv_chunks = [
                    {s: views[s] for s in symbols[i::chunk_count]}
                    for i in range(chunk_count)
                ]
                iv_chunks = [chunk for chunk in iv_chunks if chunk]
                context = multiprocessing.get_context("spawn")
                out = {}
                completed_chunks = 0
                step = max(1, total // len(iv_chunks))
                with context.Pool(
                    processes=min(workers, len(iv_chunks))
                ) as iv_pool:
                    for part in iv_pool.imap_unordered(
                        _scanner_iv_spawn_chunk_worker, iv_chunks
                    ):
                        out.update(part)
                        completed_chunks += 1
                        _report_init(
                            min(total, completed_chunks * step), total, label
                        )
                return out
            except Exception as exc:
                print(f"[HistoricalScanner] 指标预计算并行失败，回退串行: {exc}")
                _report_init(0, total, label)
        # Linux 线程模式（默认）：不 fork，用线程池按 symbol 分片并行；
        # 视图共享只读，结果与串行完全一致。
        elif workers > 1 and total > 1 and _use_threads:
            try:
                from concurrent.futures import ThreadPoolExecutor, as_completed
                chunk_count = min(workers, total)
                iv_chunks = [
                    {s: views[s] for s in symbols[i::chunk_count]}
                    for i in range(chunk_count)
                ]
                iv_chunks = [chunk for chunk in iv_chunks if chunk]
                out = {}
                completed_chunks = 0
                step = max(1, total // len(iv_chunks))
                with ThreadPoolExecutor(max_workers=len(iv_chunks)) as iv_pool:
                    futures = [
                        iv_pool.submit(prepare_indicator_views, chunk)
                        for chunk in iv_chunks
                    ]
                    for fut in as_completed(futures):
                        out.update(fut.result())
                        completed_chunks += 1
                        _report_init(
                            min(total, completed_chunks * step), total, label
                        )
                return out
            except Exception as exc:
                print(f"[HistoricalScanner] 指标预计算线程并行失败，回退串行: {exc}")
                _report_init(0, total, label)
        out = {}
        batch_size = 16
        for start_idx in range(0, total, batch_size):
            batch = {
                symbol: views[symbol]
                for symbol in symbols[start_idx:start_idx + batch_size]
            }
            # 与一次性 prepare_indicator_views 逐 symbol 完全等价
            out.update(prepare_indicator_views(batch))
            _report_init(min(start_idx + batch_size, total), total, label)
        return out

    # spawn 并行时每个 worker 自行加载数据并构建视图，父进程不重复构建
    if _spawn_parallel or not pending:
        indicator_views = {}
    elif _use_fork and workers > 1 and len(scan_views) > 1:
        # prepare_indicator_views 是全市场串行热点（每 symbol 数千次 _hurst
        # 纯 Python 循环），fork 按 symbol 分片并行；结果与串行逐字一致。
        global _SCANNER_IV_VIEWS
        _SCANNER_IV_VIEWS = scan_views
        try:
            _iv_symbols = sorted(scan_views)
            _iv_chunks = [_iv_symbols[i::workers] for i in range(workers)]
            _iv_context = multiprocessing.get_context("fork")
            with _iv_context.Pool(processes=workers) as _iv_pool:
                _iv_parts = _iv_pool.map(_scanner_iv_chunk_worker, _iv_chunks)
            indicator_views = {}
            for _iv_part in _iv_parts:
                indicator_views.update(_iv_part)
        finally:
            _SCANNER_IV_VIEWS = None
    else:
        indicator_views = _prepare_indicator_views_with_progress(scan_views)
    if _spawn_parallel or not pending or not (daily_trend_enable and daily_views):
        daily_trend_views = {}
    else:
        _report_init(0, 1, "预计算日线趋势过滤")
        daily_trend_views = prepare_daily_trend_views(
            daily_views, daily_ema_fast, daily_ema_mid, daily_ema_slow
        )
        _report_init(1, 1, "预计算日线趋势过滤")

    def _compute_selection(as_of: pd.Timestamp) -> list[str]:
        rates = {}
        if historical_funding_rates_prepared is not None:
            rates.update(
                historical_funding_rates_prepared(
                    funding_views_8h,
                    as_of,
                    timeframe_seconds=_tf_to_seconds(LEGACY_FUNDING_RATE_TIMEFRAME),
                )
            )
            rates.update(
                historical_funding_rates_prepared(
                    funding_views_1h,
                    as_of,
                    timeframe_seconds=_tf_to_seconds(FUNDING_RATE_TIMEFRAME),
                )
            )
        if not hedge:
            return historical_direction_scores(
                frames,
                as_of,
                volume_top_n=settings.get("volume_top_n", 200),
                direction=direction,
                funding_rates=rates,
                mcap_top_n=mcap_top_n,
                mcap_supplies=mcap_supplies,
                prepared=scan_views,
                keep=None,
                min_atr_pct=min_atr_pct,
                max_hurst=max_hurst,
                max_adx=max_adx,
                daily_frames=daily_frames,
                daily_prepared=daily_views,
                daily_trend_enable=daily_trend_enable,
                daily_ema_fast=daily_ema_fast,
                daily_ema_mid=daily_ema_mid,
                daily_ema_slow=daily_ema_slow,
                indicator_views=indicator_views,
                daily_trend_views=daily_trend_views,
            )
        return select_historical_candidates(
            frames,
            as_of,
            volume_top_n=settings.get("volume_top_n", 200),
            target_count=target_count,
            direction=direction,
            hedge=True,
            funding_rates=rates,
            mcap_top_n=mcap_top_n,
            mcap_supplies=mcap_supplies,
            prepared=scan_views,
            min_atr_pct=min_atr_pct,
            max_hurst=max_hurst,
            max_adx=max_adx,
            daily_frames=daily_frames,
            daily_prepared=daily_views,
            daily_trend_enable=daily_trend_enable,
            daily_ema_fast=daily_ema_fast,
            daily_ema_mid=daily_ema_mid,
            daily_ema_slow=daily_ema_slow,
            indicator_views=indicator_views,
            daily_trend_views=daily_trend_views,
        )

    if pending:
        worker_params = {
            "volume_top_n": settings.get("volume_top_n", 200),
            "target_count": target_count,
            "direction": direction,
            "hedge": hedge,
            "mcap_top_n": mcap_top_n,
            "mcap_supplies": mcap_supplies,
            "accumulate": accumulate,
            "score_keep": score_keep,
            "min_atr_pct": min_atr_pct,
            "max_hurst": max_hurst,
            "max_adx": max_adx,
            "daily_trend_enable": daily_trend_enable,
            "daily_ema_fast": daily_ema_fast,
            "daily_ema_mid": daily_ema_mid,
            "daily_ema_slow": daily_ema_slow,
        }
        computed = {}
        done = 0
        if workers > 1 and len(pending) > 1:
            # 阶段4：每完成 M 个 cutoff 增量落 selection store，中途失败/取消后
            # 重跑只补 pending（口径与最终一次性落盘完全一致）。
            def _maybe_flush(force: bool = False):
                if force or _flush_counter[0] >= _FLUSH_EVERY:
                    _save_selection_store(selection_store_path, store_identity, stored_cutoffs)
                    _flush_counter[0] = 0

            _FLUSH_EVERY = 50
            _flush_counter = [0]

            def _track(cutoff_val, selected_val):
                nonlocal done
                computed[cutoff_val] = selected_val
                stored_cutoffs[cutoff_val] = selected_val
                done += 1
                _flush_counter[0] += 1
                _maybe_flush()
                if progress_callback is not None:
                    progress_callback(done, len(pending))

            try:
                if _use_threads:
                    # 线程模式：共享父进程已加载数据/视图，适合 Windows 无 fork 且避免多进程重复读盘
                    _scanner_worker_init_fork(
                        frames, funding_frames_1h, funding_frames_8h,
                        scan_views, funding_views_1h, funding_views_8h,
                        worker_params, historical_funding_rates is not None,
                        daily_frames, daily_views, indicator_views, daily_trend_views,
                    )
                    from concurrent.futures import ThreadPoolExecutor, as_completed
                    with ThreadPoolExecutor(max_workers=workers) as executor:
                        futures = [
                            executor.submit(_scanner_worker_select, task)
                            for task in pending
                        ]
                        for fut in as_completed(futures):
                            cutoff_val, selected_val = fut.result()
                            _track(cutoff_val, selected_val)
                elif _use_fork:
                    # fork：先把父进程 frames/views 写入模块全局，子进程零重读零 pickle
                    global _SCANNER_PARENT_FRAMES, _SCANNER_PARENT_FUNDING_1H
                    global _SCANNER_PARENT_FUNDING_8H, _SCANNER_PARENT_VIEWS
                    global _SCANNER_PARENT_FV1H, _SCANNER_PARENT_FV8H
                    global _SCANNER_PARENT_DAILY_FRAMES, _SCANNER_PARENT_DAILY_VIEWS
                    global _SCANNER_PARENT_INDICATOR_VIEWS, _SCANNER_PARENT_DAILY_TREND_VIEWS
                    _SCANNER_PARENT_FRAMES = frames
                    _SCANNER_PARENT_FUNDING_1H = funding_frames_1h
                    _SCANNER_PARENT_FUNDING_8H = funding_frames_8h
                    _SCANNER_PARENT_VIEWS = scan_views
                    _SCANNER_PARENT_FV1H = funding_views_1h
                    _SCANNER_PARENT_FV8H = funding_views_8h
                    _SCANNER_PARENT_DAILY_FRAMES = daily_frames
                    _SCANNER_PARENT_DAILY_VIEWS = daily_views
                    _SCANNER_PARENT_INDICATOR_VIEWS = indicator_views
                    _SCANNER_PARENT_DAILY_TREND_VIEWS = daily_trend_views
                    context = multiprocessing.get_context("fork")
                    with context.Pool(
                        processes=workers,
                        initializer=_scanner_worker_init_inherited,
                        initargs=(worker_params, historical_funding_rates is not None),
                    ) as pool:
                        for cutoff_val, selected_val in pool.imap_unordered(
                            _scanner_worker_select, pending, chunksize=chunksize
                        ):
                            _track(cutoff_val, selected_val)
                else:
                    _report_init(0, 1, "并行 worker 加载数据并预计算（spawn）")
                    context = multiprocessing.get_context("spawn")
                    with context.Pool(
                        processes=workers,
                        initializer=_scanner_worker_init,
                        initargs=(
                            str(data_dir),
                            candle_type,
                            pairs,
                            historical_funding_rates is not None,
                            worker_params,
                        ),
                    ) as pool:
                        for cutoff_val, selected_val in pool.imap_unordered(
                            _scanner_worker_select, pending, chunksize=chunksize
                        ):
                            _track(cutoff_val, selected_val)
                _maybe_flush(force=True)
            except Exception as exc:
                print(
                    f"[HistoricalScanner] 并行预计算失败，回退顺序计算: {exc}"
                )
                try:
                    _maybe_flush(force=True)
                except Exception:
                    pass
        for cutoff, as_of_iso in pending:
            if cutoff in computed:
                continue
            selected = _compute_selection(pd.Timestamp(as_of_iso))
            computed[cutoff] = selected
            stored_cutoffs[cutoff] = selected
            done += 1
            if progress_callback is not None:
                progress_callback(done, len(pending))

    snapshots = []
    selected_union = set()
    for as_of, cutoff in steps:
        selected = stored_cutoffs.get(cutoff, [] if hedge else {})
        if not hedge:
            # 缓存保存完整排序分数表；manifest 仍按原 score_keep 截断，保持策略输入口径不变
            if isinstance(selected, dict) and score_keep and len(selected) > score_keep:
                selected = dict(list(selected.items())[:score_keep])
            snapshots.append(
                json.dumps(
                    {"timestamp": as_of.isoformat(), "scores": selected},
                    separators=(",", ":"),
                )
            )
        else:
            snapshots.append(
                json.dumps(
                    {"timestamp": as_of.isoformat(), "pairs": selected},
                    separators=(",", ":"),
                )
            )
        # 非对冲 selected 为 {symbol: score} dict，update 取键即得币种集合
        selected_union.update(selected)
    # 手选常驻白名单恒纳入入选并集（保证数据下载与回测配置白名单包含 pinned）
    selected_union.update(pinned_pairs)
    if not selected_union:
        raise HTTPException(
            400,
            "所选回测区间内多因子筛选没有选出可交易对，无法准备交易周期数据。",
        )

    _save_selection_store(selection_store_path, store_identity, stored_cutoffs)

    snapshots_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_snapshots = snapshots_path.with_suffix(".jsonl.tmp")
    temporary_snapshots.write_text("\n".join(snapshots) + "\n", encoding="utf-8")
    os.replace(temporary_snapshots, snapshots_path)
    manifest = {
        "version": 4,
        "identity": identity,
        "source": "local Freqtrade feather cache (4h OHLCV; optional historical funding)",
        "candidate_pairs": pairs,
        "candidate_count": len(pairs),
        "available_4h_count": len(frames),
        "missing_4h_count": len(pairs) - len(frames),
        "available_funding_count": len(
            set(funding_frames_1h) | set(funding_frames_8h)
        ),
        "missing_funding_count": (
            max(
                0,
                len(pairs) - len(set(funding_frames_1h) | set(funding_frames_8h)),
            )
            if historical_funding_rates is not None
            else 0
        ),
        "selected_union": sorted(selected_union),
        "pinned_pairs": list(pinned_pairs),
        "snapshot_count": len(snapshots),
        "snapshot_path": str(snapshots_path),
        "market_cap_filter": (
            "proxy_price_x_supply_within_perp_universe"
            if settings.get("mcap_top_n")
            else "disabled"
        ),
        # 溯源/冻结：本次选币实际使用的流通供应量（pair→supply）随 manifest 落盘，
        # 配置准备阶段复用此冻结值而非重拉当前值，保证同快照可复现；
        # fetched_at 记录拉取时点（CoinGecko 缓存时间），供报告审计。
        "mcap_supplies": mcap_supplies or {},
        "mcap_supplies_fetched_at": _mcap_supply_cache_fetched_at() if mcap_top_n > 0 else None,
    }
    temporary_manifest = manifest_path.with_suffix(".json.tmp")
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_manifest.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    os.replace(temporary_manifest, manifest_path)
    _write_scanner_manifest_index(
        bot, bot_id, side, timerange, timeframe, manifest_path
    )
    return manifest


