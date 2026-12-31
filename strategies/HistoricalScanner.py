"""Causal scanner selection helpers for backtests."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd


SCAN_TIMEFRAME_SECONDS = 4 * 60 * 60
DAILY_TIMEFRAME_SECONDS = 24 * 60 * 60
# 150 根 4h ≈ 25 天：保证 EMA100 有足够预热（与实盘 grid_scanner.limit=150 一致）
SCAN_CANDLES = 150
# 日线过滤需 EMA200 预热：至少 300 根已收盘日 K
DAILY_SCAN_CANDLES = 300
VOLUME_CANDLES = 6
OPTIMAL_MIN_SCORE = 55.0

# 选币层日线长期趋势过滤默认参数（1D EMA20/50/200）
DAILY_EMA_FAST = 20
DAILY_EMA_MID = 50
DAILY_EMA_SLOW = 200


def daily_trend_flags(
    closes,
    fast: int = DAILY_EMA_FAST,
    mid: int = DAILY_EMA_MID,
    slow: int = DAILY_EMA_SLOW,
) -> dict:
    """基于已收盘 1D 收盘价计算长期趋势否决标志（实盘/回测/策略共用）。

    做多 veto：close < EMA200 或 (EMA20 < EMA50 且 close < EMA50)
    做空 veto：close > EMA200 或 (EMA20 > EMA50 且 close > EMA50)
    数据不足时返回 ok=False 且双向 veto（开启过滤时 fail-closed）。
    """
    try:
        fast = max(2, int(fast))
        mid = max(fast + 1, int(mid))
        slow = max(mid + 1, int(slow))
    except (TypeError, ValueError):
        fast, mid, slow = DAILY_EMA_FAST, DAILY_EMA_MID, DAILY_EMA_SLOW
    try:
        values = np.asarray(list(closes), dtype=float)
        values = values[np.isfinite(values)]
    except Exception:
        values = np.asarray([], dtype=float)
    if len(values) < max(fast, mid, slow):
        return {
            "ok": False,
            "close": None,
            "ema_fast": None,
            "ema_mid": None,
            "ema_slow": None,
            "below_ema_slow": True,
            "above_ema_slow": True,
            "bear_align": True,
            "bull_align": True,
            "veto_long": True,
            "veto_short": True,
        }
    series = pd.Series(values)
    close = float(series.iloc[-1])
    ema_fast = float(series.ewm(span=fast, adjust=False).mean().iloc[-1])
    ema_mid = float(series.ewm(span=mid, adjust=False).mean().iloc[-1])
    ema_slow = float(series.ewm(span=slow, adjust=False).mean().iloc[-1])
    below_slow = close < ema_slow
    above_slow = close > ema_slow
    bear_align = ema_fast < ema_mid
    bull_align = ema_fast > ema_mid
    return {
        "ok": True,
        "close": close,
        "ema_fast": ema_fast,
        "ema_mid": ema_mid,
        "ema_slow": ema_slow,
        "below_ema_slow": bool(below_slow),
        "above_ema_slow": bool(above_slow),
        "bear_align": bool(bear_align),
        "bull_align": bool(bull_align),
        "veto_long": bool(below_slow or (bear_align and close < ema_mid)),
        "veto_short": bool(above_slow or (bull_align and close > ema_mid)),
    }


def evolve_whitelist(
    baseline,
    score_map,
    open_pairs,
    *,
    cap,
    mode="normal",
    target_count=0,
    closed_pairs=None,
    optimal_min_score=OPTIMAL_MIN_SCORE,
    accumulate_batch=None,
    min_gain=0.0,
    evict_hysteresis=0.0,
    evict_stale_rounds=0,
    stale_counts=None,
    pinned=None,
):
    """按扫描模式逐步演化白名单，返回 (new_whitelist, added_pairs)。

    与实盘 backend/app/services/grid_scanner.evolve_whitelist 同口径：
    - 白名单容量 cap 统一为 maxOpenTrades（对冲固定 1）；
    - pinned（多因子手选常驻白名单）：恒保留、置前，永不参与容量裁剪/滞回淘汰/
      替换池；其占用的槽位从 cap 中扣除（扫描部分容量 = cap - len(pinned)）；
    - 已持仓币钉住不动；未持仓白名单成员保留，仅在出现更优达标候选时被替换；
    - 选币门槛 = 开仓门槛：新增/替换候选都必须达到 optimal_min_score；
    - 最小增益门（min_gain）：替换时新候选分数须高出被替换的最弱未持仓成员至少
      min_gain，避免分数微小抖动造成高频换手；0=关闭（旧行为）；
    - 滞回淘汰（evict_hysteresis / evict_stale_rounds）：未持仓成员在最新评分表中
      缺失（被硬过滤淘汰）或分数低于 optimal_min_score - evict_hysteresis 时计一次
      stale；连续 evict_stale_rounds 轮 stale 则移出白名单。stale 计数由调用方通过
      stale_counts 字典跨轮持久化（原地更新）；evict_stale_rounds<=0 时关闭淘汰；
    - 普通模式：每轮最多新增 target_count 个达标候选；
    - 最优筛选模式：每轮新增 accumulate_batch 个（默认 1）达标候选；
    - 分数只用于排序/替换比较，硬过滤由调用方（score_map）保证。
    """
    try:
        cap = max(1, int(cap or 1))
    except (TypeError, ValueError):
        cap = 1

    baseline_list = []
    for item in (baseline or []):
        name = item.get("name") if isinstance(item, dict) else item
        if isinstance(name, str) and name and name not in baseline_list:
            baseline_list.append(name)

    open_set = {str(p) for p in (open_pairs or []) if isinstance(p, str) and p}
    closed_set = {str(p) for p in (closed_pairs or []) if isinstance(p, str) and p}
    scores = {}
    for sym, value in (score_map or {}).items():
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            try:
                scores[str(sym)] = float(value)
            except (TypeError, ValueError):
                continue

    mode_l = str(mode or "normal").lower()
    if mode_l == "accumulate":
        if accumulate_batch is None:
            batch = 1
        else:
            try:
                batch = max(1, min(10, int(accumulate_batch)))
            except (TypeError, ValueError):
                batch = 1
    else:
        batch = max(0, int(target_count or 0))
    try:
        min_score = float(optimal_min_score) if optimal_min_score is not None else None
    except (TypeError, ValueError):
        min_score = None
    try:
        min_gain = max(0.0, float(min_gain or 0.0))
    except (TypeError, ValueError):
        min_gain = 0.0
    try:
        evict_hysteresis = max(0.0, float(evict_hysteresis or 0.0))
    except (TypeError, ValueError):
        evict_hysteresis = 0.0
    try:
        evict_stale_rounds = max(0, int(evict_stale_rounds or 0))
    except (TypeError, ValueError):
        evict_stale_rounds = 0

    pinned_list = []
    pinned_set = set()
    for item in (pinned or []):
        name = item.get("name") if isinstance(item, dict) else item
        if isinstance(name, str) and name and name not in pinned_set:
            pinned_list.append(name)
            pinned_set.add(name)
    for p in baseline_list:
        if p in pinned_set and p not in pinned_list:
            pinned_list.append(p)

    held = []
    seen = set(pinned_list)
    for p in baseline_list:
        if p in pinned_set:
            continue
        if p in open_set and p not in closed_set and p not in seen:
            held.append(p)
            seen.add(p)
    for p in sorted(open_set):
        if p in pinned_set:
            continue
        if p not in seen and p not in closed_set:
            held.append(p)
            seen.add(p)

    retained_non_held = []
    for p in baseline_list:
        if p in pinned_set or p in open_set or p in closed_set or p in seen:
            continue
        retained_non_held.append(p)
        seen.add(p)

    # 滞回淘汰：未持仓成员在最新评分表中缺失（硬过滤淘汰）或低于
    # optimal_min_score - evict_hysteresis 时计一次 stale，连续 evict_stale_rounds
    # 轮 stale 则移出白名单（持仓成员永不淘汰）。
    if evict_stale_rounds > 0 and retained_non_held:
        survivors = []
        for p in retained_non_held:
            sc = scores.get(p)
            stale = (sc is None) or (
                min_score is not None and sc < min_score - evict_hysteresis
            )
            if stale_counts is not None:
                cnt = (int(stale_counts.get(p, 0) or 0) + 1) if stale else 0
                stale_counts[p] = cnt
                evict_now = cnt >= evict_stale_rounds
            else:
                evict_now = stale and evict_stale_rounds <= 1
            if evict_now:
                seen.discard(p)
            else:
                survivors.append(p)
        retained_non_held = survivors
    if stale_counts is not None:
        keep_stale = set(retained_non_held)
        for k in list(stale_counts.keys()):
            if k not in keep_stale:
                stale_counts.pop(k, None)

    scan_cap = max(0, cap - len(pinned_list))
    if len(held) >= scan_cap:
        retained_non_held = []
    else:
        retained_non_held = retained_non_held[:scan_cap - len(held)]
    current = pinned_list + held + retained_non_held

    if batch <= 0:
        return current, []

    ranked = sorted(
        (
            (sym, sc)
            for sym, sc in scores.items()
            if sym not in open_set and sym not in pinned_set
        ),
        key=lambda item: (-item[1], item[0]),
    )
    eligible = [
        (sym, sc)
        for sym, sc in ranked
        if (min_score is None or sc >= min_score) and sym not in seen
    ]

    added = []
    added_set = set()
    free = max(0, cap - len(current))
    take = min(batch, free, len(eligible))
    for sym, _sc in eligible[:take]:
        current.append(sym)
        seen.add(sym)
        added.append(sym)
        added_set.add(sym)

    remaining = batch - take
    if remaining > 0:
        for sym, sc in eligible:
            if remaining <= 0:
                break
            if sym in seen:
                continue
            worst_idx = None
            worst_score = None
            for idx, pair in enumerate(current):
                if pair in open_set or pair in held or pair in added_set or pair in pinned_set:
                    continue
                pair_score = scores.get(pair)
                if pair_score is None:
                    pair_score = float("-inf")
                if worst_score is None or pair_score < worst_score:
                    worst_score = pair_score
                    worst_idx = idx
            if worst_idx is None:
                break
            if sc <= worst_score or (sc - worst_score) < min_gain:
                break
            old = current[worst_idx]
            current[worst_idx] = sym
            seen.discard(old)
            seen.add(sym)
            added.append(sym)
            added_set.add(sym)
            remaining -= 1

    return current, added


def apply_swap_cost_gate(
    baseline,
    new_whitelist,
    added_pairs,
    score_map,
    *,
    closed_pairs=None,
    min_gain=0.0,
):
    """换币成本门（与实盘 bot_hedge._apply_swap_cost_gate 同口径）。

    - 单对止盈（closed_pairs 非空）：对比新对与被平对评分；
    - 定时轮换（closed_pairs 为空）：对比新对与被替换的最弱白名单成员评分；
    - 不满足则原地保留原白名单，added=[]（避免为微弱增益频繁换手）。
    """
    try:
        min_gain = float(min_gain or 0.0)
    except (TypeError, ValueError):
        min_gain = 0.0
    if min_gain <= 0 or not added_pairs:
        return new_whitelist, added_pairs

    baseline = list(baseline or [])
    new_set = set(new_whitelist or [])
    removed = [p for p in baseline if p not in new_set]
    if not removed:
        return new_whitelist, added_pairs

    def _score(pair):
        try:
            return float((score_map or {}).get(pair, float("-inf")))
        except (TypeError, ValueError):
            return float("-inf")

    closed_set = {str(p) for p in (closed_pairs or []) if p}
    if closed_set:
        old_score = max((_score(p) for p in closed_set), default=float("-inf"))
    else:
        old_score = min((_score(p) for p in removed), default=float("-inf"))
    min_added_score = min((_score(p) for p in added_pairs), default=float("-inf"))
    if min_added_score - old_score < min_gain:
        return baseline, []
    return new_whitelist, added_pairs

# EMA 小/中/大周期排列（与实盘 grid_scanner._EMA_* 及策略侧 trend_filter.ema_* 同参数）
EMA_FAST = 20
EMA_MID = 50
EMA_SLOW = 100
EMA_ALIGN_BONUS = 10.0
EMA_ADVERSE_PENALTY = 5.0
HEDGE_EMA_PENALTY = 15.0

# 乖离爆点（EMA20 偏离 ×ATR(4h) 归一化）：与实盘 grid_scanner 同阈值
SHORT_MAX_EMA20_ATR_DEV = 3.0
LONG_MIN_EMA20_ATR_DEV = -3.0
SOFT_SCORE_EMA_ATR_THRESHOLD = 2.0

# 拥挤侧资金费率（逼空/轧空风险，与实盘 grid_scanner._squeeze_funding_score 同阈值）：
# 做空怕 funding 为正（多头拥挤付费），做多怕 funding 为负（空头拥挤付费）
SQUEEZE_FUNDING_VETO = 0.0005  # 0.05% / 8h 直接否决
SQUEEZE_FUNDING_WARN = 0.0002  # 0.02% / 8h 开始线性扣分，最大 -20


def _ema_stack(close) -> tuple[str, float]:
    """EMA 小/中/大周期排列：返回 (stack, ema_mid_dev_pct)。
    与实盘 GridScanner._ema_stack / 策略侧 _ema_stack_signal 排列定义逐字一致。"""
    try:
        c = pd.to_numeric(pd.Series(close), errors="coerce")
        ema_f = c.ewm(span=EMA_FAST, adjust=False).mean()
        ema_m = c.ewm(span=EMA_MID, adjust=False).mean()
        ema_s = c.ewm(span=EMA_SLOW, adjust=False).mean()
        fl, ml, sl, cl = (
            float(ema_f.iloc[-1]), float(ema_m.iloc[-1]),
            float(ema_s.iloc[-1]), float(c.iloc[-1]),
        )
        vals = (fl, ml, sl, cl)
        if not all(np.isfinite(vals)) or ml <= 0:
            return "mixed", 0.0
        if fl > ml > sl and cl > fl:
            stack = "bull"
        elif fl < ml < sl and cl < fl:
            stack = "bear"
        else:
            stack = "mixed"
        return stack, round((cl / ml - 1.0) * 100.0, 3)
    except Exception:
        return "mixed", 0.0


def load_snapshot_cache(path: Path) -> dict:
    """返回 {timestamp: payload}；payload 为 pairs list（常规模式）
    或 scores dict（累积最优模式，{symbol: score}）。"""
    snapshots = {}
    if not path.exists():
        return snapshots
    with path.open("r", encoding="utf-8") as cache_file:
        for line in cache_file:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            timestamp = record.get("timestamp") if isinstance(record, dict) else None
            if not isinstance(timestamp, str):
                continue
            pairs = record.get("pairs")
            if isinstance(pairs, list):
                snapshots[timestamp] = [str(pair) for pair in pairs if isinstance(pair, str)]
                continue
            scores = record.get("scores")
            if isinstance(scores, dict):
                snapshots[timestamp] = {
                    str(sym): float(score)
                    for sym, score in scores.items()
                    if isinstance(score, (int, float))
                }
    return snapshots


def append_snapshot(path: Path, timestamp: str, payload) -> None:
    """payload: pairs list 或 scores dict（累积最优模式）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(payload, dict):
        record = {"timestamp": timestamp, "scores": payload}
    else:
        record = {"timestamp": timestamp, "pairs": list(payload)}
    with path.open("a", encoding="utf-8") as cache_file:
        cache_file.write(
            json.dumps(record, separators=(",", ":")) + "\n"
        )


def _closed_history(
    frame: pd.DataFrame,
    as_of,
    timeframe_seconds: int = SCAN_TIMEFRAME_SECONDS,
    tail_candles: int = SCAN_CANDLES,
) -> pd.DataFrame:
    if frame is None or frame.empty or "date" not in frame:
        return pd.DataFrame()
    dates = frame["date"]
    if not isinstance(dates.dtype, pd.DatetimeTZDtype):
        dates = pd.to_datetime(dates, utc=True, errors="coerce")
    cutoff = pd.Timestamp(as_of)
    cutoff = cutoff.tz_localize("UTC") if cutoff.tzinfo is None else cutoff.tz_convert("UTC")
    closed_at = dates + pd.to_timedelta(timeframe_seconds, unit="s")
    completed = frame.loc[(closed_at <= cutoff) & dates.notna()]
    if completed.empty or closed_at.loc[completed.index].iloc[-1] < cutoff - pd.Timedelta(
        seconds=2 * timeframe_seconds
    ):
        return pd.DataFrame()
    return completed.tail(tail_candles)


def historical_volume_ranks(frames: dict[str, pd.DataFrame], as_of) -> list[str]:
    """Rank symbols by trailing 24h candle quote-volume estimate, never by tickers."""
    volumes = []
    for symbol, frame in frames.items():
        history = _closed_history(frame, as_of)
        if len(history) < VOLUME_CANDLES:
            continue
        quote_volume = (
            pd.to_numeric(history["close"], errors="coerce")
            * pd.to_numeric(history["volume"], errors="coerce")
        )
        recent_volume = quote_volume.tail(VOLUME_CANDLES).sum(min_count=VOLUME_CANDLES)
        if pd.notna(recent_volume) and np.isfinite(float(recent_volume)):
            volumes.append((symbol, float(recent_volume)))
    volumes.sort(key=lambda item: (-item[1], item[0]))
    return [symbol for symbol, _ in volumes]


def historical_mcap_ranks(
    frames: dict[str, pd.DataFrame],
    as_of,
    supplies: dict[str, float],
) -> dict[str, int]:
    """Rank symbols by proxy market cap = last closed 4h close x circulating supply.

    ``supplies`` is keyed by exchange pair symbol (e.g. "BTC/USDT:USDT").
    The ranking domain is the whole candidate universe, so ``mcap_top_n``
    means "top N by proxy market cap within the perp universe" rather than
    the global CoinGecko rank used by the live scanner.
    Symbols without supply or price data are absent (treated as rank infinity).
    """
    if not supplies:
        return {}
    mcaps = []
    for symbol, frame in frames.items():
        supply = supplies.get(symbol)
        if supply is None:
            continue
        try:
            supply = float(supply)
        except (TypeError, ValueError):
            continue
        if not np.isfinite(supply) or supply <= 0:
            continue
        history = _closed_history(frame, as_of)
        if history.empty:
            continue
        try:
            price = float(
                pd.to_numeric(history["close"], errors="coerce").iloc[-1]
            )
        except (TypeError, ValueError, IndexError):
            continue
        if not np.isfinite(price) or price <= 0:
            continue
        mcaps.append((symbol, price * supply))
    mcaps.sort(key=lambda item: (-item[1], item[0]))
    return {symbol: idx for idx, (symbol, _) in enumerate(mcaps, start=1)}


def historical_funding_rates(
    frames: dict[str, pd.DataFrame], as_of, timeframe_seconds: int = 8 * 60 * 60
) -> dict[str, float]:
    """Return only funding candles whose full interval ended by the snapshot."""
    cutoff = pd.Timestamp(as_of)
    cutoff = cutoff.tz_localize("UTC") if cutoff.tzinfo is None else cutoff.tz_convert("UTC")
    rates = {}
    for symbol, frame in frames.items():
        if frame is None or frame.empty or "date" not in frame or "close" not in frame:
            continue
        dates = frame["date"]
        if not isinstance(dates.dtype, pd.DatetimeTZDtype):
            dates = pd.to_datetime(dates, utc=True, errors="coerce")
        closed_at = dates + pd.to_timedelta(timeframe_seconds, unit="s")
        eligible = frame.loc[(closed_at <= cutoff) & dates.notna()]
        if (
            eligible.empty
            or closed_at.loc[eligible.index].iloc[-1]
            < cutoff - pd.to_timedelta(2 * timeframe_seconds, unit="s")
        ):
            continue
        try:
            rate = float(eligible.iloc[-1]["close"])
            if np.isfinite(rate):
                rates[symbol] = rate
        except (TypeError, ValueError):
            continue
    return rates


# ── 预计算向量化：每币一次性构建 numpy 时间序列视图，cutoff 定位走 searchsorted ──
# 视图与 _closed_history / historical_volume_ranks / historical_mcap_ranks /
# historical_funding_rates 的过滤口径逐条对齐；_analyze 仍按原 150 根窗口计算，
# 因此选币结果与逐 cutoff pandas 路径完全一致。


def _cutoff_datetime64(as_of) -> "np.datetime64":
    """与 _closed_history 相同的 cutoff 归一化，返回 naive UTC datetime64[ns]。"""
    cutoff = pd.Timestamp(as_of)
    if cutoff.tzinfo is None:
        cutoff = cutoff.tz_localize("UTC")
    else:
        cutoff = cutoff.tz_convert("UTC")
    return cutoff.tz_localize(None).to_datetime64()


def prepare_scan_views(
    frames: dict[str, pd.DataFrame],
    timeframe_seconds: int = SCAN_TIMEFRAME_SECONDS,
    need_volume: bool = True,
) -> dict[str, dict]:
    """把每币 frame 预计算为 numpy 视图（仅 date 有效行，与 _closed_history 过滤一致）。

    closed_at = date + timeframe_seconds（naive UTC），与原 pandas tz-aware 比较等价。
    """
    views = {}
    for symbol, frame in frames.items():
        if frame is None or frame.empty or "date" not in frame:
            continue
        dates = frame["date"]
        if isinstance(dates.dtype, pd.DatetimeTZDtype):
            dates = dates.dt.tz_convert("UTC").dt.tz_localize(None)
        else:
            dates = pd.to_datetime(dates, utc=True, errors="coerce").dt.tz_localize(None)
        valid = dates.notna().to_numpy()
        if not valid.any():
            continue
        sub = frame.loc[valid]
        view = {
            "sub": sub,
            "closed_at": (
                dates[valid] + pd.to_timedelta(timeframe_seconds, unit="s")
            ).to_numpy(),
        }
        if "close" in sub.columns:
            view["close"] = pd.to_numeric(
                sub["close"], errors="coerce"
            ).to_numpy(dtype="float64", na_value=np.nan)
            if need_volume and "volume" in sub.columns:
                volume = pd.to_numeric(
                    sub["volume"], errors="coerce"
                ).to_numpy(dtype="float64", na_value=np.nan)
                view["quote_volume"] = view["close"] * volume
        views[symbol] = view
    return views


def _ts_last_index(view: dict, cutoff64, timeframe_seconds: int):
    """最后一根 closed_at <= cutoff 的下标；2×tf 内无收盘（新鲜度检查）返回 None。"""
    closed_at = view["closed_at"]
    i = int(np.searchsorted(closed_at, cutoff64, side="right")) - 1
    if i < 0:
        return None
    if closed_at[i] < cutoff64 - np.timedelta64(2 * timeframe_seconds, "s"):
        return None
    return i


def _ts_history_slice(
    view: dict,
    cutoff64,
    timeframe_seconds: int,
    tail_candles: int = SCAN_CANDLES,
):
    """返回 (start, end) iloc 区间，对应 _closed_history(frame, as_of).tail(tail_candles)。"""
    i = _ts_last_index(view, cutoff64, timeframe_seconds)
    if i is None:
        return None
    start = max(0, i + 1 - tail_candles)
    return start, i + 1


def historical_volume_ranks_prepared(views: dict, as_of) -> list[str]:
    """prepare_scan_views 版本的 historical_volume_ranks（同排序与过滤口径）。"""
    cutoff64 = _cutoff_datetime64(as_of)
    vols = []
    for symbol, view in views.items():
        rng = _ts_history_slice(view, cutoff64, SCAN_TIMEFRAME_SECONDS)
        if rng is None or "quote_volume" not in view:
            continue
        start, end = rng
        if end - start < VOLUME_CANDLES:
            continue
        w = view["quote_volume"][end - VOLUME_CANDLES:end]
        if np.isnan(w).any():
            continue
        recent = float(w.sum())
        if not np.isfinite(recent):
            continue
        vols.append((symbol, recent))
    vols.sort(key=lambda item: (-item[1], item[0]))
    return [symbol for symbol, _ in vols]


def historical_mcap_ranks_prepared(
    views: dict, as_of, supplies: dict[str, float]
) -> dict[str, int]:
    """prepare_scan_views 版本的 historical_mcap_ranks（同排序与过滤口径）。"""
    if not supplies:
        return {}
    cutoff64 = _cutoff_datetime64(as_of)
    mcaps = []
    for symbol, view in views.items():
        supply = supplies.get(symbol)
        if supply is None:
            continue
        try:
            supply = float(supply)
        except (TypeError, ValueError):
            continue
        if not np.isfinite(supply) or supply <= 0:
            continue
        rng = _ts_history_slice(view, cutoff64, SCAN_TIMEFRAME_SECONDS)
        if rng is None or "close" not in view:
            continue
        price = float(view["close"][rng[1] - 1])
        if not np.isfinite(price) or price <= 0:
            continue
        mcaps.append((symbol, price * supply))
    mcaps.sort(key=lambda item: (-item[1], item[0]))
    return {symbol: idx for idx, (symbol, _) in enumerate(mcaps, start=1)}


def historical_funding_rates_prepared(
    views: dict, as_of, timeframe_seconds: int = 8 * 60 * 60
) -> dict[str, float]:
    """prepare_scan_views 版本的 historical_funding_rates（同口径）。"""
    cutoff64 = _cutoff_datetime64(as_of)
    rates = {}
    for symbol, view in views.items():
        i = _ts_last_index(view, cutoff64, timeframe_seconds)
        if i is None or "close" not in view:
            continue
        try:
            rate = float(view["close"][i])
            if np.isfinite(rate):
                rates[symbol] = rate
        except (TypeError, ValueError):
            continue
    return rates


def _rolling_ema_last(values, span: int, window: int = SCAN_CANDLES) -> np.ndarray:
    """与 _analyze 窗口口径一致：每个位置 i 只用尾部 window 根计算 EMA(adjust=False)。"""
    arr = np.asarray(values, dtype=float)
    n = len(arr)
    if n == 0:
        return arr
    alpha = 2.0 / (float(span) + 1.0)
    beta = 1.0 - alpha
    out = pd.Series(arr).ewm(span=span, adjust=False).mean().to_numpy(dtype=float, copy=True)
    if n >= window:
        w = np.empty(window, dtype=float)
        w[:window - 1] = alpha * (beta ** np.arange(window - 1))
        w[window - 1] = beta ** (window - 1)
        conv = np.convolve(arr, w, mode="full")[:n]
        out[window - 1:] = conv[window - 1:]
    return out


def _adx_series(high: np.ndarray, low: np.ndarray, close: np.ndarray,
                period: int = 14) -> np.ndarray:
    """全序列 ADX（与 _adx 公式一致；窗口截断差异在 150 根外权重 <1e-5）。"""
    if len(close) == 0:
        return np.asarray([], dtype=float)
    high_s = pd.Series(high)
    low_s = pd.Series(low)
    close_s = pd.Series(close)
    plus_dm = high_s.diff().clip(lower=0)
    minus_dm = -low_s.diff().clip(upper=0)
    tr = pd.concat(
        [high_s - low_s, (high_s - close_s.shift()).abs(), (low_s - close_s.shift()).abs()],
        axis=1,
    ).max(axis=1)
    atr = tr.rolling(period).mean()
    plus_di = 100 * plus_dm.ewm(alpha=1 / period).mean() / atr
    minus_di = 100 * minus_dm.ewm(alpha=1 / period).mean() / atr
    denom = plus_di + minus_di
    dx = (100 * (plus_di - minus_di).abs() / denom.replace(0, np.nan)).fillna(0)
    return dx.rolling(period).mean().to_numpy(dtype=float)


def prepare_indicator_views(views: dict[str, dict]) -> dict[str, dict]:
    """对每个 symbol 一次性预计算全 4h 序列指标，cutoff 阶段只做索引取值。"""
    out = {}
    for symbol, view in views.items():
        sub = view.get("sub")
        if sub is None or len(sub) < 50:
            continue
        if not {"close", "high", "low"}.issubset(sub.columns):
            continue
        close = pd.to_numeric(sub["close"], errors="coerce").to_numpy(dtype=float, na_value=np.nan)
        high = pd.to_numeric(sub["high"], errors="coerce").to_numpy(dtype=float, na_value=np.nan)
        low = pd.to_numeric(sub["low"], errors="coerce").to_numpy(dtype=float, na_value=np.nan)
        n = len(close)
        if n == 0:
            continue
        close_s = pd.Series(close)
        high_s = pd.Series(high)
        low_s = pd.Series(low)
        tr = pd.concat(
            [high_s - low_s, (high_s - close_s.shift()).abs(), (low_s - close_s.shift()).abs()],
            axis=1,
        ).max(axis=1)
        atr = tr.rolling(14).mean().to_numpy(dtype=float)
        atr_pct = atr / close * 100.0

        # Hurst 依赖 150 根窗口，无法简单滚动：逐行一次性预计算并缓存
        hurst = np.full(n, 0.5, dtype=float)
        for i in range(49, n):
            start = max(0, i + 1 - SCAN_CANDLES)
            hurst[i] = _hurst(close[start:i + 1])

        adx = _adx_series(high, low, close, period=14)
        ema20 = _rolling_ema_last(close, 20, SCAN_CANDLES)
        ema50 = _rolling_ema_last(close, 50, SCAN_CANDLES)
        ema100 = _rolling_ema_last(close, 100, SCAN_CANDLES)

        # EMA 排列（与 _ema_stack 同定义；ema50_dev 保留 3 位）
        stack = np.full(n, "mixed", dtype=object)
        ema50_dev = np.zeros(n, dtype=float)
        valid_ema = (
            np.isfinite(ema20) & np.isfinite(ema50) & np.isfinite(ema100)
            & np.isfinite(close) & (ema50 > 0)
        )
        with np.errstate(divide="ignore", invalid="ignore"):
            dev = np.where(valid_ema, (close / ema50 - 1.0) * 100.0, 0.0)
        ema50_dev = np.round(dev, 3)
        bull = valid_ema & (ema20 > ema50) & (ema50 > ema100) & (close > ema20)
        bear = valid_ema & (ema20 < ema50) & (ema50 < ema100) & (close < ema20)
        stack[bull] = "bull"
        stack[bear] = "bear"

        ema20_dev = np.where(ema20 > 0, (close / ema20 - 1.0) * 100.0, 0.0)
        ema20_atr_dev = np.where(
            np.isfinite(atr) & (atr > 0), (close - ema20) / atr, 0.0
        )
        ret_6b = np.zeros(n, dtype=float)
        ret_12b = np.zeros(n, dtype=float)
        if n > 6:
            with np.errstate(divide="ignore", invalid="ignore"):
                r6 = np.where(close[:-6] > 0, (close[6:] / close[:-6] - 1.0) * 100.0, 0.0)
            ret_6b[6:] = r6
        if n > 12:
            with np.errstate(divide="ignore", invalid="ignore"):
                r12 = np.where(close[:-12] > 0, (close[12:] / close[:-12] - 1.0) * 100.0, 0.0)
            ret_12b[12:] = r12
        else:
            ret_12b = ret_6b.copy()

        # rolling 150 z-score（ddof=0，与 _analyze 的 close.std(ddof=0) 一致）
        mean150 = close_s.rolling(SCAN_CANDLES, min_periods=1).mean().to_numpy(dtype=float)
        std150 = close_s.rolling(SCAN_CANDLES, min_periods=1).std(ddof=0).to_numpy(dtype=float)
        z_score = np.zeros(n, dtype=float)
        valid_std = np.isfinite(std150) & (std150 > 0) & np.isfinite(mean150) & np.isfinite(close)
        z_score[valid_std] = (close[valid_std] - mean150[valid_std]) / std150[valid_std]

        delta = close_s.diff()
        gain = delta.clip(lower=0).rolling(14).mean().to_numpy(dtype=float)
        loss = (-delta.clip(upper=0)).rolling(14).mean().to_numpy(dtype=float)
        rsi = np.full(n, 50.0, dtype=float)
        valid_rsi = np.isfinite(loss) & (loss > 0)
        rsi[valid_rsi] = 100.0 - 100.0 / (1.0 + gain[valid_rsi] / loss[valid_rsi])

        high24 = high_s.rolling(24, min_periods=1).max().to_numpy(dtype=float)
        low24 = low_s.rolling(24, min_periods=1).min().to_numpy(dtype=float)
        with np.errstate(divide="ignore", invalid="ignore"):
            range_pos = np.where(high24 > low24, (close - low24) / (high24 - low24), 0.5)
        range_pos = np.clip(range_pos, 0.0, 1.0)

        high30 = high_s.rolling(30, min_periods=1).max().to_numpy(dtype=float)
        low30 = low_s.rolling(30, min_periods=1).min().to_numpy(dtype=float)
        abs_diff = close_s.diff().abs()
        path30 = abs_diff.rolling(30, min_periods=1).sum().to_numpy(dtype=float)
        # tail(31) 的路径长度 = 最近 30 个差分绝对值和
        eff = np.zeros(n, dtype=float)
        if n > 30:
            path = path30[30:]
            with np.errstate(divide="ignore", invalid="ignore"):
                eff[30:] = np.where(path > 0, np.abs(close[30:] - close[:-30]) / path, 0.0)

        base_score = (
            np.minimum(30.0, atr_pct * 3.0)
            + np.maximum(0.0, 0.5 - hurst) * 80.0
            + np.maximum(0.0, 25.0 - adx) * 1.5
        )
        out[symbol] = {
            "close": close, "high": high, "low": low,
            "atr": atr, "atr_pct": atr_pct, "hurst": hurst, "adx": adx,
            "ema20": ema20, "ema50": ema50, "ema100": ema100,
            "ema_stack": stack, "ema50_dev": ema50_dev,
            "ema20_dev": ema20_dev, "ema20_atr_dev": ema20_atr_dev,
            "ret_6b": ret_6b, "ret_12b": ret_12b,
            "z_score": z_score, "rsi": rsi,
            "range_pos": range_pos, "high30": high30, "low30": low30,
            "eff": eff, "base_score": base_score,
        }
    return out


def prepare_daily_trend_views(
    daily_views: dict[str, dict],
    fast: int = DAILY_EMA_FAST,
    mid: int = DAILY_EMA_MID,
    slow: int = DAILY_EMA_SLOW,
) -> dict[str, dict]:
    """对每个 symbol 一次性预计算全 1D 序列趋势否决标志。"""
    out = {}
    fast = max(2, int(fast))
    mid = max(fast + 1, int(mid))
    slow = max(mid + 1, int(slow))
    need = max(fast, mid, slow)
    for symbol, view in daily_views.items():
        if "close" not in view:
            continue
        close = np.asarray(view["close"], dtype=float)
        n = len(close)
        if n == 0:
            continue
        ema_f = _rolling_ema_last(close, fast, DAILY_SCAN_CANDLES)
        ema_m = _rolling_ema_last(close, mid, DAILY_SCAN_CANDLES)
        ema_s = _rolling_ema_last(close, slow, DAILY_SCAN_CANDLES)
        ok = np.arange(1, n + 1) >= need
        below_slow = close < ema_s
        above_slow = close > ema_s
        bear_align = ema_f < ema_m
        bull_align = ema_f > ema_m
        veto_long = below_slow | (bear_align & (close < ema_m))
        veto_short = above_slow | (bull_align & (close > ema_m))
        # 数据不足 fail-closed
        veto_long = np.where(ok, veto_long, True)
        veto_short = np.where(ok, veto_short, True)
        out[symbol] = {
            "veto_long": veto_long,
            "veto_short": veto_short,
            "below_ema_slow": np.where(ok, below_slow, True),
            "bear_align": np.where(ok, bear_align, True),
        }
    return out


def analyze_from_view(view: dict, idx: int, min_atr_pct=None, max_hurst=None, max_adx=None):
    """用预计算指标视图在 cutoff 索引 idx 处还原 _analyze 结果。"""
    if idx is None or idx < 49 or idx >= len(view.get("close", [])):
        return None
    start = max(0, idx + 1 - SCAN_CANDLES)
    close = view["close"]
    price = float(close[idx])
    atr = float(view["atr"][idx])
    if price <= 0 or not np.isfinite(atr):
        return None
    atr_pct = float(view["atr_pct"][idx])
    hurst = float(view["hurst"][idx])
    adx = float(view["adx"][idx])
    if min_atr_pct is None:
        min_atr_pct = 3
    if max_hurst is None:
        max_hurst = 0.65
    if max_adx is None:
        max_adx = 0
    if min_atr_pct > 0 and atr_pct < min_atr_pct:
        return None
    if max_hurst > 0 and hurst > max_hurst:
        return None
    if max_adx > 0 and adx > max_adx:
        return None

    ema20 = float(view["ema20"][idx])
    ema50 = float(view["ema50"][idx])
    ema100 = float(view["ema100"][idx])
    # regime：与 _regime 同条件；EMA 斜率用预计算窗口 EMA
    L = idx - start + 1
    lookback = min(10, L - 1)
    slope = 0.0
    if lookback > 0 and ema50 > 0:
        prev = float(view["ema50"][idx - lookback])
        if prev > 0:
            slope = (ema50 / prev - 1.0) * 100.0
    price_vs_slow = (price / ema50 - 1.0) * 100.0 if ema50 > 0 else 0.0
    price_vs_fast = (price / ema20 - 1.0) * 100.0 if ema20 > 0 else 0.0
    high30 = float(view["high30"][idx])
    low30 = float(view["low30"][idx])
    drawdown = (high30 - price) / high30 * 100.0 if high30 > 0 else 100.0
    rebound = (price - low30) / low30 * 100.0 if low30 > 0 else 100.0
    efficiency = float(view["eff"][idx])
    if efficiency < 0.25 or not ((adx >= 22) or (abs(slope) >= 0.8)):
        regime = "range"
    elif ema20 > ema50 and slope >= 0.6 and price_vs_slow > 0 and drawdown <= 6 and price_vs_fast > -2:
        regime = "up"
    elif ema20 < ema50 and slope <= -0.6 and price_vs_slow < 0 and rebound <= 6 and price_vs_fast < 2:
        regime = "down"
    else:
        regime = "range"

    high = view["high"]
    low = view["low"]
    recent_slice = slice(max(0, idx + 1 - 24), idx + 1)
    high_range = float(np.nanmax(high[recent_slice]))
    low_range = float(np.nanmin(low[recent_slice]))
    range_pos = (price - low_range) / (high_range - low_range) if high_range > low_range else 0.5
    ext_slice = slice(max(0, idx + 1 - 6), idx + 1)
    ext_close = close[ext_slice]
    ext_high = high[ext_slice]
    ext_low = low[ext_slice]
    with np.errstate(divide="ignore", invalid="ignore"):
        bar_range = float(np.nanmax((ext_high - ext_low) / ext_close * 100.0))
        pct = np.diff(ext_close) / ext_close[:-1] * 100.0 if len(ext_close) > 1 else np.asarray([])
        bar_return = float(np.nanmax(np.abs(pct))) if len(pct) else 0.0
        cumulative = abs(float(ext_close[-1]) / float(ext_close[0]) - 1.0) * 100.0 if ext_close[0] else 0.0
    return {
        "atr_pct": atr_pct,
        "hurst": hurst,
        "adx": adx,
        "z_score": float(view["z_score"][idx]),
        "rsi": float(view["rsi"][idx]),
        "regime": regime,
        "ema_slope_pct": float(slope),
        "range_pos": float(np.clip(range_pos, 0, 1)),
        "bar_range_pct": float(bar_range or 0),
        "bar_ret_pct": float(bar_return or 0),
        "cum_ret_pct": float(cumulative or 0),
        "ret_6b_pct": float(view["ret_6b"][idx]),
        "ret_12b_pct": float(view["ret_12b"][idx]),
        "ema20_dev_pct": float(view["ema20_dev"][idx]),
        "ema20_atr_dev": float(view["ema20_atr_dev"][idx]),
        "ema_stack": str(view["ema_stack"][idx]),
        "ema50_dev_pct": float(view["ema50_dev"][idx]),
        "base_score": float(view["base_score"][idx]),
    }


def prepared_history(
    view: dict,
    as_of,
    timeframe_seconds: int = SCAN_TIMEFRAME_SECONDS,
    tail_candles: int = SCAN_CANDLES,
) -> pd.DataFrame:
    """视图版本的 _closed_history(frame, as_of)：返回等价的已收盘窗口 DataFrame。"""
    cutoff64 = _cutoff_datetime64(as_of)
    rng = _ts_history_slice(view, cutoff64, timeframe_seconds, tail_candles)
    if rng is None:
        return pd.DataFrame()
    return view["sub"].iloc[rng[0]:rng[1]]


def _hurst(values: np.ndarray) -> float:
    try:
        lags = np.arange(2, min(20, len(values) // 2))
        tau = np.asarray([np.std(values[lag:] - values[:-lag]) for lag in lags])
        valid = np.isfinite(tau) & (tau > 0)
        if valid.sum() < 2:
            return 0.5
        return float(np.polyfit(np.log(lags[valid]), np.log(tau[valid]), 1)[0])
    except (ValueError, FloatingPointError, TypeError):
        return 0.5


def _adx(frame: pd.DataFrame, period: int = 14) -> float:
    high, low, close = (frame["high"], frame["low"], frame["close"])
    plus_dm = high.diff().clip(lower=0)
    minus_dm = -low.diff().clip(upper=0)
    tr = pd.concat(
        [high - low, (high - close.shift()).abs(), (low - close.shift()).abs()],
        axis=1,
    ).max(axis=1)
    atr = tr.rolling(period).mean()
    plus_di = 100 * plus_dm.ewm(alpha=1 / period).mean() / atr
    minus_di = 100 * minus_dm.ewm(alpha=1 / period).mean() / atr
    denominator = plus_di + minus_di
    dx = (100 * (plus_di - minus_di).abs() / denominator.replace(0, np.nan)).fillna(0)
    value = dx.rolling(period).mean().iloc[-1]
    return float(value) if pd.notna(value) else 50.0


def _regime(frame: pd.DataFrame, adx: float) -> tuple[str, float]:
    close = frame["close"]
    fast = close.ewm(span=20, adjust=False).mean()
    slow = close.ewm(span=50, adjust=False).mean()
    lookback = min(10, len(slow) - 1)
    slope = (slow.iloc[-1] / slow.iloc[-1 - lookback] - 1) * 100
    price_vs_slow = (close.iloc[-1] / slow.iloc[-1] - 1) * 100
    price_vs_fast = (close.iloc[-1] / fast.iloc[-1] - 1) * 100

    last_30 = frame.tail(30)
    high_30 = float(last_30["high"].max())
    low_30 = float(last_30["low"].min())
    current = float(close.iloc[-1])
    drawdown = (high_30 - current) / high_30 * 100 if high_30 > 0 else 100
    rebound = (current - low_30) / low_30 * 100 if low_30 > 0 else 100
    segment = close.tail(31)
    path = float(segment.diff().abs().sum())
    efficiency = abs(float(segment.iloc[-1]) - float(segment.iloc[0])) / path if path else 0

    if efficiency < 0.25 or not ((adx >= 22) or (abs(slope) >= 0.8)):
        return "range", float(slope)
    if fast.iloc[-1] > slow.iloc[-1] and slope >= 0.6 and price_vs_slow > 0 and drawdown <= 6 and price_vs_fast > -2:
        return "up", float(slope)
    if fast.iloc[-1] < slow.iloc[-1] and slope <= -0.6 and price_vs_slow < 0 and rebound <= 6 and price_vs_fast < 2:
        return "down", float(slope)
    return "range", float(slope)


def _analyze(frame: pd.DataFrame, min_atr_pct: float | None = None,
             max_hurst: float | None = None, max_adx: float | None = None) -> dict | None:
    if len(frame) < 50:
        return None
    data = frame.tail(SCAN_CANDLES)
    close = data["close"].astype(float)
    high = data["high"].astype(float)
    low = data["low"].astype(float)
    tr = pd.concat([high - low, (high - close.shift()).abs(), (low - close.shift()).abs()], axis=1).max(axis=1)
    atr = tr.rolling(14).mean().iloc[-1]
    price = float(close.iloc[-1])
    if price <= 0 or pd.isna(atr):
        return None
    atr_pct = float(atr / price * 100)
    hurst = _hurst(close.to_numpy())
    adx = _adx(data)
    # 候选池硬过滤：None 回退现行常量（ATR=3 / Hurst=0.65 / ADX 禁用）
    if min_atr_pct is None:
        min_atr_pct = 3
    if max_hurst is None:
        max_hurst = 0.65
    if max_adx is None:
        max_adx = 0
    if min_atr_pct > 0 and atr_pct < min_atr_pct:
        return None
    if max_hurst > 0 and hurst > max_hurst:
        return None
    if max_adx > 0 and adx > max_adx:
        return None

    std = float(close.std(ddof=0))
    z_score = (price - float(close.mean())) / std if std else 0.0
    rsi_delta = close.diff()
    gain = rsi_delta.clip(lower=0).rolling(14).mean().iloc[-1]
    loss = (-rsi_delta.clip(upper=0)).rolling(14).mean().iloc[-1]
    rsi = 100 - 100 / (1 + gain / loss) if loss and pd.notna(loss) else 50.0
    regime, slope = _regime(data, adx)

    # 有向涨跌幅与 EMA20 偏离（与实盘 grid_scanner 的防逼空/防暴跌指标一致）
    ret_6b = (
        (float(close.iloc[-1]) / float(close.iloc[-7]) - 1.0) * 100.0
        if len(close) > 6 and float(close.iloc[-7]) > 0
        else 0.0
    )
    ret_12b = (
        (float(close.iloc[-1]) / float(close.iloc[-13]) - 1.0) * 100.0
        if len(close) > 12 and float(close.iloc[-13]) > 0
        else ret_6b
    )
    ema20 = float(close.ewm(span=20, adjust=False).mean().iloc[-1])
    ema20_dev = (price / ema20 - 1.0) * 100.0 if ema20 > 0 else 0.0
    # EMA20 的 ATR 归一化乖离（×ATR(4h)，乖离爆点；与实盘 grid_scanner 同口径）
    ema20_atr_dev = (price - ema20) / float(atr) if atr and atr > 0 else 0.0
    # EMA 小/中/大周期排列（与实盘 grid_scanner 同参数同定义）
    ema_stack, ema50_dev = _ema_stack(close)

    recent = data.tail(24)
    high_range = float(recent["high"].max())
    low_range = float(recent["low"].min())
    range_pos = (price - low_range) / (high_range - low_range) if high_range > low_range else 0.5
    extreme = data.tail(6)
    bar_range = ((extreme["high"] - extreme["low"]) / extreme["close"] * 100).max()
    bar_return = extreme["close"].pct_change().abs().max() * 100
    cumulative = abs(float(extreme["close"].iloc[-1]) / float(extreme["close"].iloc[0]) - 1) * 100
    base_score = min(30, atr_pct * 3) + max(0, 0.5 - hurst) * 80 + max(0, 25 - adx) * 1.5
    return {
        "atr_pct": atr_pct,
        "hurst": hurst,
        "adx": adx,
        "z_score": z_score,
        "rsi": float(rsi),
        "regime": regime,
        "ema_slope_pct": slope,
        "range_pos": float(np.clip(range_pos, 0, 1)),
        "bar_range_pct": float(bar_range or 0),
        "bar_ret_pct": float(bar_return or 0),
        "cum_ret_pct": float(cumulative or 0),
        "ret_6b_pct": float(ret_6b),
        "ret_12b_pct": float(ret_12b),
        "ema20_dev_pct": float(ema20_dev),
        "ema20_atr_dev": float(ema20_atr_dev),
        "ema_stack": ema_stack,
        "ema50_dev_pct": float(ema50_dev),
        "base_score": float(base_score),
    }


def _extreme_penalty(candidate: dict) -> float | None:
    bar_range = candidate["bar_range_pct"]
    bar_return = candidate["bar_ret_pct"]
    cumulative = candidate["cum_ret_pct"]
    if bar_range >= 12 or bar_return >= 10 or cumulative >= 25:
        return None
    return (10 if bar_range >= 8 or bar_return >= 6 else 0) + (10 if cumulative >= 12 else 0)


def _factor_score(candidate: dict, direction: str) -> float | None:
    score = candidate["base_score"]
    if (candidate["regime"] == "up" and direction == "LONG") or (
        candidate["regime"] == "down" and direction == "SHORT"
    ):
        score += 20 + min(15, max(0, candidate["adx"] - 20) * 0.75)
    # EMA 小中大周期排列：顺向加分，逆向弱排列扣分（强逆向已在硬过滤剔除）
    stack = candidate.get("ema_stack")
    ema50_dev = float(candidate.get("ema50_dev_pct", 0.0) or 0.0)
    if direction == "SHORT":
        if stack == "bear":
            score += EMA_ALIGN_BONUS
        elif stack == "mixed" and ema50_dev > 0:
            score -= EMA_ADVERSE_PENALTY
    else:
        if stack == "bull":
            score += EMA_ALIGN_BONUS
        elif stack == "mixed" and ema50_dev < 0:
            score -= EMA_ADVERSE_PENALTY

    position = candidate["range_pos"]
    if direction == "LONG":
        score += 15 if position <= 0.35 else 5 if position <= 0.55 else -15 if position > 0.70 else 0
    else:
        score += 15 if position >= 0.65 else 5 if position >= 0.45 else -15 if position < 0.30 else 0
    funding = candidate.get("funding_rate")
    if funding is not None:
        adverse = funding if direction == "LONG" else -funding
        if adverse >= 0.001:
            return None
        if adverse > 0.0002:
            score -= min(30, (adverse - 0.0002) / 0.0008 * 30)
        # 拥挤侧资金费率（逼空/轧空风险，与实盘 _squeeze_funding_score 同阈值）：
        # 做空怕 funding 为正（多头拥挤付费），做多怕 funding 为负（空头拥挤付费）
        crowded = funding if direction == "SHORT" else -funding
        if crowded >= SQUEEZE_FUNDING_VETO:
            return None
        if crowded > SQUEEZE_FUNDING_WARN:
            score -= min(20, (crowded - SQUEEZE_FUNDING_WARN)
                         / (SQUEEZE_FUNDING_VETO - SQUEEZE_FUNDING_WARN) * 20)
    penalty = _extreme_penalty(candidate)
    if penalty is None:
        return None
    score -= penalty

    # 动量偏离软扣分（与实盘 grid_scanner._candidate_score 一致：
    # 仅超过阈值后才开始扣分，做多防暴跌 / 做空防暴涨）
    ret_6b = float(candidate.get("ret_6b_pct", 0.0) or 0.0)
    ema_dev = float(candidate.get("ema20_dev_pct", 0.0) or 0.0)
    ema_atr_dev = float(candidate.get("ema20_atr_dev", 0.0) or 0.0)
    if direction == "SHORT":
        if ret_6b > 8.0:
            score -= min(8.0, (ret_6b - 8.0) * 0.8)
        if ema_dev > 6.0:
            score -= min(6.0, (ema_dev - 6.0) * 0.6)
        if ema_atr_dev > SOFT_SCORE_EMA_ATR_THRESHOLD:
            score -= min(8.0, (ema_atr_dev - SOFT_SCORE_EMA_ATR_THRESHOLD) * 4.0)
    else:
        if ret_6b < -8.0:
            score -= min(8.0, abs(ret_6b + 8.0) * 0.8)
        if ema_dev < -6.0:
            score -= min(6.0, abs(ema_dev + 6.0) * 0.6)
        if ema_atr_dev < -SOFT_SCORE_EMA_ATR_THRESHOLD:
            score -= min(8.0, abs(ema_atr_dev + SOFT_SCORE_EMA_ATR_THRESHOLD) * 4.0)
    return score


def _factor_ranked(pool: list[dict], direction: str) -> list[tuple[str, float]]:
    """全池按方向打分排序，返回 [(symbol, score)]（含 <MIN_SCORE 的低分项，
    与实盘 GridScanner._score_direction 同口径：硬过滤/veto 的不进入）。"""
    regimes = ("up", "range") if direction == "LONG" else ("down", "range")
    ranked = []
    for item in pool:
        if item["regime"] not in regimes:
            continue
        # EMA 小中大周期强排列硬过滤：做空避开已确立的多头趋势，做多反之
        stack = item.get("ema_stack")
        if direction == "SHORT" and stack == "bull":
            continue
        if direction == "LONG" and stack == "bear":
            continue
        if direction == "LONG" and item["z_score"] > 1.5:
            continue
        if direction == "SHORT" and item["z_score"] < -1.5:
            continue
        if direction == "LONG" and item["range_pos"] > 0.80:
            continue
        if direction == "SHORT" and item["range_pos"] < 0.20:
            continue
        # 防逼空/防暴跌硬过滤（与实盘 grid_scanner._select_candidates 一致，
        # 宽松阈值，仅拦截极端情况）
        ret_6b = float(item.get("ret_6b_pct", 0.0) or 0.0)
        ret_12b = float(item.get("ret_12b_pct", 0.0) or 0.0)
        ema_dev = float(item.get("ema20_dev_pct", 0.0) or 0.0)
        ema_atr_dev = float(item.get("ema20_atr_dev", 0.0) or 0.0)
        if direction == "SHORT":
            if (ret_6b >= 20.0 or ret_12b >= 35.0 or ema_dev >= 12.0
                    or ema_atr_dev >= SHORT_MAX_EMA20_ATR_DEV):
                continue
        else:
            if (ret_6b <= -20.0 or ret_12b <= -35.0 or ema_dev <= -12.0
                    or ema_atr_dev <= LONG_MIN_EMA20_ATR_DEV):
                continue
        daily = item.get("daily_trend")
        if daily is not None:
            if direction == "LONG" and daily.get("veto_long"):
                continue
            if direction == "SHORT" and daily.get("veto_short"):
                continue
        score = _factor_score(item, direction)
        if score is not None:
            ranked.append((item["symbol"], score))
    ranked.sort(key=lambda item: (-item[1], item[0]))
    return ranked


def _select_factor_candidates(pool: list[dict], count: int, direction: str) -> list[str]:
    return [
        symbol
        for symbol, _score in _factor_ranked(pool, direction)
    ][:max(0, count)]


def _hedge_score(candidate: dict) -> float | None:
    adx = candidate["adx"]
    if adx >= 40:
        return None
    score = min(40, candidate["atr_pct"] * 4)
    score += max(0, 30 - adx) * 1.5
    if adx < 20:
        score += 15
    score += max(0, 1.5 - abs(candidate["ema_slope_pct"])) * 15
    score += 20 if candidate["regime"] == "range" else -15
    # EMA 小中大周期强排列（多头或空头）= 单边趋势，对冲双腿一亏一赚还付资金费
    if candidate.get("ema_stack") in ("bull", "bear"):
        score -= HEDGE_EMA_PENALTY
    score += max(0, 0.60 - candidate["hurst"]) * 60
    penalty = _extreme_penalty(candidate)
    return None if penalty is None else score - penalty


def _build_candidate_pool(
    frames: dict[str, pd.DataFrame],
    as_of,
    volume_top_n: int,
    funding_rates: dict[str, float] | None = None,
    mcap_top_n: int = 0,
    mcap_supplies: dict[str, float] | None = None,
    prepared: dict[str, dict] | None = None,
    min_atr_pct: float | None = None,
    max_hurst: float | None = None,
    max_adx: float | None = None,
    daily_frames: dict[str, pd.DataFrame] | None = None,
    daily_prepared: dict[str, dict] | None = None,
    daily_trend_enable: bool = False,
    daily_ema_fast: int = DAILY_EMA_FAST,
    daily_ema_mid: int = DAILY_EMA_MID,
    daily_ema_slow: int = DAILY_EMA_SLOW,
    indicator_views: dict[str, dict] | None = None,
    daily_trend_views: dict[str, dict] | None = None,
) -> list[dict]:
    """成交量/市值过滤 + 逐币因子分析，返回候选池（与 select_historical_candidates 同口径）。"""
    if prepared is not None:
        ranked_symbols = historical_volume_ranks_prepared(prepared, as_of)
    else:
        ranked_symbols = historical_volume_ranks(frames, as_of)
    if volume_top_n > 0:
        ranked_symbols = ranked_symbols[:volume_top_n]
    if mcap_top_n > 0 and mcap_supplies:
        if prepared is not None:
            mcap_ranks = historical_mcap_ranks_prepared(prepared, as_of, mcap_supplies)
        else:
            mcap_ranks = historical_mcap_ranks(frames, as_of, mcap_supplies)
        ranked_symbols = [
            symbol
            for symbol in ranked_symbols
            if (mcap_ranks.get(symbol) or 10 ** 9) <= mcap_top_n
        ]

    cutoff64 = _cutoff_datetime64(as_of)
    pool = []
    for symbol in ranked_symbols:
        candidate = None
        if indicator_views is not None and symbol in indicator_views and prepared is not None and symbol in prepared:
            idx = _ts_last_index(prepared[symbol], cutoff64, SCAN_TIMEFRAME_SECONDS)
            if idx is not None:
                candidate = analyze_from_view(
                    indicator_views[symbol], idx,
                    min_atr_pct=min_atr_pct,
                    max_hurst=max_hurst,
                    max_adx=max_adx,
                )
        if candidate is None:
            if prepared is not None and symbol in prepared:
                history = prepared_history(prepared[symbol], as_of)
            else:
                history = _closed_history(frames[symbol], as_of)
            candidate = _analyze(
                history,
                min_atr_pct=min_atr_pct,
                max_hurst=max_hurst,
                max_adx=max_adx,
            )
        if candidate is None:
            continue
        if daily_trend_enable:
            flags = None
            if daily_trend_views is not None and symbol in daily_trend_views and daily_prepared is not None and symbol in daily_prepared:
                didx = _ts_last_index(daily_prepared[symbol], cutoff64, DAILY_TIMEFRAME_SECONDS)
                if didx is not None:
                    dv = daily_trend_views[symbol]
                    try:
                        flags = {
                            "veto_long": bool(dv["veto_long"][didx]),
                            "veto_short": bool(dv["veto_short"][didx]),
                            "below_ema_slow": bool(dv["below_ema_slow"][didx]),
                            "bear_align": bool(dv["bear_align"][didx]),
                        }
                    except (KeyError, IndexError, TypeError):
                        flags = None
            if flags is None:
                daily_hist = None
                if daily_frames and symbol in daily_frames:
                    try:
                        if daily_prepared is not None and symbol in daily_prepared:
                            daily_hist = prepared_history(
                                daily_prepared[symbol], as_of,
                                DAILY_TIMEFRAME_SECONDS, DAILY_SCAN_CANDLES,
                            )
                        else:
                            daily_hist = _closed_history(
                                daily_frames[symbol], as_of,
                                DAILY_TIMEFRAME_SECONDS, DAILY_SCAN_CANDLES,
                            )
                    except Exception:
                        daily_hist = None
                if daily_hist is None or "close" not in daily_hist:
                    flags = daily_trend_flags([], daily_ema_fast, daily_ema_mid, daily_ema_slow)
                else:
                    flags = daily_trend_flags(
                        daily_hist["close"].to_numpy(),
                        daily_ema_fast, daily_ema_mid, daily_ema_slow,
                    )
            candidate["daily_trend"] = flags
        candidate["symbol"] = symbol
        candidate["funding_rate"] = (funding_rates or {}).get(symbol)
        pool.append(candidate)
    return pool


def select_historical_candidates(
    frames: dict[str, pd.DataFrame],
    as_of,
    volume_top_n: int,
    target_count: int,
    direction: str,
    hedge: bool = False,
    funding_rates: dict[str, float] | None = None,
    mcap_top_n: int = 0,
    mcap_supplies: dict[str, float] | None = None,
    prepared: dict[str, dict] | None = None,
    min_atr_pct: float | None = None,
    max_hurst: float | None = None,
    max_adx: float | None = None,
    daily_frames: dict[str, pd.DataFrame] | None = None,
    daily_prepared: dict[str, dict] | None = None,
    daily_trend_enable: bool = False,
    daily_ema_fast: int = DAILY_EMA_FAST,
    daily_ema_mid: int = DAILY_EMA_MID,
    daily_ema_slow: int = DAILY_EMA_SLOW,
    indicator_views: dict[str, dict] | None = None,
    daily_trend_views: dict[str, dict] | None = None,
) -> list[str]:
    """Apply historical volume TopN then scanner factor scoring using closed 4h bars.

    ``mcap_top_n``/``mcap_supplies`` mirror the live scanner's market-cap gate:
    after the volume cut, only symbols whose proxy market-cap rank
    (last closed price x circulating supply, ranked within this universe)
    is <= ``mcap_top_n`` survive. ``mcap_top_n=0`` disables the gate.

    ``prepared``：prepare_scan_views 预计算视图，提供时走 searchsorted 快速路径，
    结果与逐币 _closed_history 路径一致；缺省时保持原 pandas 路径。
    """
    pool = _build_candidate_pool(
        frames, as_of, volume_top_n, funding_rates,
        mcap_top_n, mcap_supplies, prepared,
        min_atr_pct=min_atr_pct,
        max_hurst=max_hurst,
        max_adx=max_adx,
        daily_frames=daily_frames,
        daily_prepared=daily_prepared,
        daily_trend_enable=daily_trend_enable,
        daily_ema_fast=daily_ema_fast,
        daily_ema_mid=daily_ema_mid,
        daily_ema_slow=daily_ema_slow,
        indicator_views=indicator_views,
        daily_trend_views=daily_trend_views,
    )

    if hedge:
        ranked = []
        for candidate in pool:
            score = _hedge_score(candidate)
            if score is not None:
                ranked.append((candidate["symbol"], score))
        ranked.sort(key=lambda item: (-item[1], item[0]))
        return [symbol for symbol, _ in ranked[:max(0, target_count)]]
    return _select_factor_candidates(pool, target_count, direction.upper())


def historical_direction_scores(
    frames: dict[str, pd.DataFrame],
    as_of,
    volume_top_n: int,
    direction: str,
    funding_rates: dict[str, float] | None = None,
    mcap_top_n: int = 0,
    mcap_supplies: dict[str, float] | None = None,
    prepared: dict[str, dict] | None = None,
    min_score: float | None = None,
    keep: int | None = None,
    min_atr_pct: float | None = None,
    max_hurst: float | None = None,
    max_adx: float | None = None,
    daily_frames: dict[str, pd.DataFrame] | None = None,
    daily_prepared: dict[str, dict] | None = None,
    daily_trend_enable: bool = False,
    daily_ema_fast: int = DAILY_EMA_FAST,
    daily_ema_mid: int = DAILY_EMA_MID,
    daily_ema_slow: int = DAILY_EMA_SLOW,
    indicator_views: dict[str, dict] | None = None,
    daily_trend_views: dict[str, dict] | None = None,
) -> dict[str, float]:
    """「累积最优」模式用：返回 {symbol: score} 分数表（默认不设分数下限，
    按分数降序；keep>0 时截断前 keep 名）。与实盘 GridScanner.scan 的
    scores 输出同口径（硬过滤/veto 的币不在表内）。"""
    pool = _build_candidate_pool(
        frames, as_of, volume_top_n, funding_rates,
        mcap_top_n, mcap_supplies, prepared,
        min_atr_pct=min_atr_pct,
        max_hurst=max_hurst,
        max_adx=max_adx,
        daily_frames=daily_frames,
        daily_prepared=daily_prepared,
        daily_trend_enable=daily_trend_enable,
        daily_ema_fast=daily_ema_fast,
        daily_ema_mid=daily_ema_mid,
        daily_ema_slow=daily_ema_slow,
        indicator_views=indicator_views,
        daily_trend_views=daily_trend_views,
    )
    ranked = _factor_ranked(pool, direction.upper())
    scores = {
        symbol: score
        for symbol, score in ranked
        if min_score is None or score >= min_score
    }
    if keep is not None and keep > 0:
        scores = dict(list(scores.items())[:keep])
    return scores


def historical_hedge_scores(
    frames: dict[str, pd.DataFrame],
    as_of,
    volume_top_n: int,
    funding_rates: dict[str, float] | None = None,
    mcap_top_n: int = 0,
    mcap_supplies: dict[str, float] | None = None,
    prepared: dict[str, dict] | None = None,
    keep: int | None = None,
    min_atr_pct: float | None = None,
    max_hurst: float | None = None,
    max_adx: float | None = None,
    daily_frames: dict[str, pd.DataFrame] | None = None,
    daily_prepared: dict[str, dict] | None = None,
    daily_trend_enable: bool = False,
    daily_ema_fast: int = DAILY_EMA_FAST,
    daily_ema_mid: int = DAILY_EMA_MID,
    daily_ema_slow: int = DAILY_EMA_SLOW,
    indicator_views: dict[str, dict] | None = None,
    daily_trend_views: dict[str, dict] | None = None,
) -> dict[str, float]:
    """对冲模式用：返回 {symbol: score} 全池方向中性评分表。

    与实盘 GridScanner.scan_hedge_scores 同口径，供回测侧 evolve_whitelist
    做多对轮换（持仓钉住、空位替换、容量=max_open_trades）。
    """
    pool = _build_candidate_pool(
        frames, as_of, volume_top_n, funding_rates,
        mcap_top_n, mcap_supplies, prepared,
        min_atr_pct=min_atr_pct,
        max_hurst=max_hurst,
        max_adx=max_adx,
        daily_frames=daily_frames,
        daily_prepared=daily_prepared,
        daily_trend_enable=daily_trend_enable,
        daily_ema_fast=daily_ema_fast,
        daily_ema_mid=daily_ema_mid,
        daily_ema_slow=daily_ema_slow,
        indicator_views=indicator_views,
        daily_trend_views=daily_trend_views,
    )
    ranked = []
    for candidate in pool:
        score = _hedge_score(candidate)
        if score is not None:
            ranked.append((candidate["symbol"], float(score)))
    ranked.sort(key=lambda item: (-item[1], item[0]))
    scores = {symbol: score for symbol, score in ranked}
    if keep is not None and keep > 0:
        scores = dict(list(scores.items())[:keep])
    return scores
