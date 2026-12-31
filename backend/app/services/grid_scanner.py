# backend/app/services/grid_scanner.py
import ccxt
import pandas as pd
import numpy as np
import os
import time
import threading
import logging
import re
import requests
from concurrent.futures import ThreadPoolExecutor
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type

logger = logging.getLogger(__name__)


OPTIMAL_MIN_SCORE = 55.0

try:
    from strategies.HistoricalScanner import daily_trend_flags as _daily_trend_flags
except Exception:
    try:
        from user_data.strategies.HistoricalScanner import daily_trend_flags as _daily_trend_flags
    except Exception:
        _daily_trend_flags = None


def daily_trend_flags(closes, fast=20, mid=50, slow=200):
    """共享日线趋势判定；导入失败时的本地兜底（与 HistoricalScanner 同口径）。"""
    if _daily_trend_flags is not None:
        return _daily_trend_flags(closes, fast, mid, slow)
    try:
        fast = max(2, int(fast))
        mid = max(fast + 1, int(mid))
        slow = max(mid + 1, int(slow))
    except (TypeError, ValueError):
        fast, mid, slow = 20, 50, 200
    try:
        values = np.asarray(list(closes), dtype=float)
        values = values[np.isfinite(values)]
    except Exception:
        values = np.asarray([], dtype=float)
    if len(values) < max(fast, mid, slow):
        return {
            "ok": False, "close": None, "ema_fast": None, "ema_mid": None,
            "ema_slow": None, "below_ema_slow": True, "above_ema_slow": True,
            "bear_align": True, "bull_align": True,
            "veto_long": True, "veto_short": True,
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
        "ok": True, "close": close, "ema_fast": ema_fast, "ema_mid": ema_mid,
        "ema_slow": ema_slow,
        "below_ema_slow": bool(below_slow), "above_ema_slow": bool(above_slow),
        "bear_align": bool(bear_align), "bull_align": bool(bull_align),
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


class GridScanner:
    # 候选池硬过滤默认值（与现行行为一致；0/禁用时不过滤）
    MIN_ATR_PCT = 3.0
    MAX_HURST = 0.65
    MAX_ADX = 0.0
    DAILY_EMA_FAST = 20
    DAILY_EMA_MID = 50
    DAILY_EMA_SLOW = 200
    DAILY_LIMIT = 300
    DAILY_CACHE_TTL = 3600.0
    # 每轮新增/替换数量：0 表示自动（普通 min(3, cap)，最优 1，对冲 1）
    DEFAULT_PER_ROUND_BATCH = 0

    # 入选门槛：24h 成交额排名 与 市值排名 都必须 <= 该值
    VOLUME_TOP_N = 200
    MARKET_CAP_TOP_N = 200
    # OHLCV 抓取并发数（ccxt enableRateLimit 负责限频兜底）
    SCAN_WORKERS = 6
    # 市值排名缓存时长（秒）
    MCAP_CACHE_TTL = 3600

    # 做空防逼空硬过滤阈值（仅长周期，极端情况才拦截）
    _SHORT_MAX_RET_6B = 20.0     # 近 6 根 4h（约 24h）累计涨幅超过此值，禁止做空
    _SHORT_MAX_RET_12B = 35.0    # 近 12 根 4h（约 48h）累计涨幅超过此值，禁止做空
    _SHORT_MAX_EMA20_DEV = 12.0  # 价格高出 EMA20 超过此比例，禁止做空
    _SHORT_MAX_EMA20_ATR_DEV = 3.0  # 价格高出 EMA20 超过 3×ATR(4h)，禁止做空（乖离爆点）

    # 做多防暴跌硬过滤阈值（仅长周期，极端情况才拦截）
    _LONG_MIN_RET_6B = -20.0     # 近 6 根 4h（约 24h）累计跌幅超过此值，禁止做多
    _LONG_MIN_RET_12B = -35.0    # 近 12 根 4h（约 48h）累计跌幅超过此值，禁止做多
    _LONG_MIN_EMA20_DEV = -12.0  # 价格低于 EMA20 超过此比例，禁止做多
    _LONG_MIN_EMA20_ATR_DEV = -3.0  # 价格低于 EMA20 超过 3×ATR(4h)，禁止做多（乖离爆点）

    # 乖离爆点软扣分触发阈值（×ATR(4h)，超过才开始扣分）
    _SOFT_SCORE_EMA_ATR_THRESHOLD = 2.0

    # 拥挤侧资金费率（逼空/轧空风险，与持有成本费率正交）：
    # 做空怕 funding 为正（多头拥挤付费），做多怕 funding 为负（空头拥挤付费）
    _SQUEEZE_FUNDING_VETO = 0.0005  # 0.05% / 8h 直接否决
    _SQUEEZE_FUNDING_WARN = 0.0002  # 0.02% / 8h 开始线性扣分，最大 -20

    # 软扣分触发阈值（超过此值才开始扣分，避免正常波动也被扣分）
    _SOFT_SCORE_RET_THRESHOLD = 8.0   # 涨跌幅超过 8% 才开始扣分
    _SOFT_SCORE_EMA_THRESHOLD = 6.0   # EMA 偏离超过 6% 才开始扣分

    # EMA 小/中/大周期排列（与策略侧 trend_filter.ema_* 及 HistoricalScanner 同参数）
    _EMA_FAST = 20
    _EMA_MID = 50
    _EMA_SLOW = 100
    # 顺向排列加分 / 逆向弱排列扣分
    _EMA_ALIGN_BONUS = 10.0
    _EMA_ADVERSE_PENALTY = 5.0
    # 对冲打分：强单边排列（多头或空头）扣分
    _HEDGE_EMA_PENALTY = 15.0

    def __init__(self):
        try:
            timeout_ms = int(os.getenv("GRID_SCANNER_TIMEOUT_MS", "15000") or "15000")
        except (TypeError, ValueError):
            timeout_ms = 15000
        self.exchange = ccxt.binance({
            'enableRateLimit': True,
            'timeout': max(1000, timeout_ms),
            'options': {'defaultType': 'future'}
        })
        self.timeframe = '4h'
        # 150 根 4h ≈ 25 天：保证 EMA100 有足够预热（策略侧同参数 20/50/100）
        self.limit = 150
        self._cache_lock = threading.Lock()
        self._range_cache = {}
        self._mcap_cache = {'ts': 0.0, 'data': None}
        self._daily_cache = {}

    def _calculate_hurst(self, price_series):
        try:
            lags = range(2, min(20, len(price_series) // 2))
            tau = [np.std(np.subtract(price_series[lag:], price_series[:-lag])) for lag in lags]
            poly = np.polyfit(np.log(lags), np.log(tau), 1)
            return poly[0]
        except Exception:
            return 0.5

    def _calculate_adx(self, df, period=14):
        try:
            high, low, close = df['high'], df['low'], df['close']
            plus_dm, minus_dm = high.diff(), low.diff()
            plus_dm[plus_dm < 0] = 0
            minus_dm[minus_dm > 0] = 0
            tr = pd.concat([high - low, abs(high - close.shift(1)), abs(low - close.shift(1))], axis=1).max(axis=1)
            atr = tr.rolling(period).mean()
            plus_di = 100 * (plus_dm.ewm(alpha=1 / period).mean() / atr)
            minus_di = abs(100 * (minus_dm.ewm(alpha=1 / period).mean() / atr))
            dx = (abs(plus_di - minus_di) / (plus_di + minus_di)) * 100
            return dx.rolling(period).mean().iloc[-1]
        except Exception:
            return 50.0

    def _calculate_rsi(self, df, period=14):
        try:
            delta = df['close'].diff()
            gain = (delta.where(delta > 0, 0)).rolling(window=period).mean()
            loss = (-delta.where(delta < 0, 0)).rolling(window=period).mean()
            rs = gain / loss
            return 100 - (100 / (1 + rs)).iloc[-1]
        except Exception:
            return 50.0

    # ============================================================
    # 大趋势三档判定 / 区间相对位置 / 极端行情 / 资金费率
    # ============================================================

    def _classify_regime(self, df, adx):
        """
        大趋势三档：'up' / 'range' / 'down'
        判据（全部满足才判趋势，避免把回调/横盘误判成单边）：
          1) EMA20/EMA50 排列：上行要求 EMA20 > EMA50（多头排列），下行反之；
          2) EMA50 斜率 >= 0.6% / 10 根（4h 上原 0.3 过于敏感），且
             ADX>=22 或 |斜率|>=0.8 提供趋势强度确认；
          3) 收盘价在 EMA50 同侧；
          4) 回撤/反弹过滤：价格距近 30 根高/低点回撤 <=6%，
             且距 EMA20 偏离 <=2%（偏离过大视为回调/中继，归为震荡）；
          5) 路径效率 ER<0.25（近 30 根净位移/路径总长过低）视为横盘拉锯，归为震荡。
        """
        try:
            close = df['close']
            ema_fast = close.ewm(span=20, adjust=False).mean()
            ema_slow = close.ewm(span=50, adjust=False).mean()
            lookback = min(10, len(ema_slow) - 1)
            slope_pct = (ema_slow.iloc[-1] / ema_slow.iloc[-1 - lookback] - 1.0) * 100.0
            price_vs_slow_pct = (close.iloc[-1] / ema_slow.iloc[-1] - 1.0) * 100.0
            price_vs_fast_pct = (close.iloc[-1] / ema_fast.iloc[-1] - 1.0) * 100.0

            ema_align_up = ema_fast.iloc[-1] > ema_slow.iloc[-1]
            ema_align_down = ema_fast.iloc[-1] < ema_slow.iloc[-1]

            # 近 30 根（约 5 天）的极值回撤/反弹幅度
            seg = df.tail(30)
            high30 = float(seg['high'].max())
            low30 = float(seg['low'].min())
            last_close = float(close.iloc[-1])
            drawdown_pct = (high30 - last_close) / high30 * 100.0 if high30 > 0 else 100.0
            rebound_pct = (last_close - low30) / low30 * 100.0 if low30 > 0 else 100.0

            # 路径效率（Kaufman ER）：净位移 / 路径总长，过滤中继横盘/来回拉锯
            seg_c = close.tail(31)
            path = float(seg_c.diff().abs().sum())
            er = abs(float(seg_c.iloc[-1]) - float(seg_c.iloc[0])) / path if path > 0 else 0.0
            if er < 0.25:
                return 'range', round(slope_pct, 3)

            trend_confirmed = (adx >= 22.0) or (abs(slope_pct) >= 0.8)
            if not trend_confirmed:
                return 'range', round(slope_pct, 3)

            if (ema_align_up and slope_pct >= 0.6
                    and price_vs_slow_pct > 0
                    and drawdown_pct <= 6.0
                    and price_vs_fast_pct > -2.0):
                return 'up', round(slope_pct, 3)
            if (ema_align_down and slope_pct <= -0.6
                    and price_vs_slow_pct < 0
                    and rebound_pct <= 6.0
                    and price_vs_fast_pct < 2.0):
                return 'down', round(slope_pct, 3)
            return 'range', round(slope_pct, 3)
        except Exception:
            return 'range', 0.0

    def _range_position(self, df, n=24):
        """小周期相对位置：收盘价在近 n 根 K 线高低区间中的百分比 (0~1)"""
        try:
            seg = df.tail(n)
            hi = float(seg['high'].max())
            lo = float(seg['low'].min())
            if hi <= lo:
                return 0.5
            pos = (float(df['close'].iloc[-1]) - lo) / (hi - lo)
            return round(min(1.0, max(0.0, pos)), 3)
        except Exception:
            return 0.5

    def _extreme_move_metrics(self, df, n=6):
        """
        近 n 根 K 线（约 1 天）的极端行情指标：
        - max_bar_range_pct: 单根 K 线振幅最大值 %
        - max_bar_ret_pct:   单根 K 线涨跌幅绝对值最大 %
        - cum_ret_pct:       n 根累计涨跌幅绝对值 %
        """
        try:
            tail = df.tail(n)
            closes = tail['close']
            bar_range = ((tail['high'] - tail['low']) / closes * 100.0).max()
            bar_ret = closes.pct_change().abs().max() * 100.0
            cum_ret = abs(float(closes.iloc[-1]) / float(closes.iloc[0]) - 1.0) * 100.0 if len(closes) > 1 else 0.0
            return float(bar_range), float(bar_ret), float(cum_ret)
        except Exception:
            return 0.0, 0.0, 0.0

    def _fetch_funding_rates(self):
        """一次性拉取全市场资金费率 {symbol: fundingRate(小数, 如0.0001=0.01%)}，失败返回空"""
        try:
            data = self.exchange.fetch_funding_rates()
            out = {}
            for sym, info in (data or {}).items():
                if not isinstance(info, dict):
                    continue
                fr = info.get('fundingRate')
                if fr is None:
                    continue
                try:
                    out[sym] = float(fr)
                except Exception:
                    continue
            return out
        except Exception:
            return {}

    @staticmethod
    def _coingecko_symbols(base):
        """
        币安 base -> CoinGecko symbol 候选列表。
        处理 1000PEPE/1MBABYDOGE 这类倍数前缀币对。
        """
        base = str(base or '').upper()
        candidates = [base]
        stripped = re.sub(r'^(\d+M|1000)', '', base)
        if stripped and stripped != base:
            candidates.append(stripped)
        return candidates

    def _fetch_market_cap_ranks(self):
        """
        拉取 CoinGecko 市值排名 {SYMBOL: rank(1~250)}，缓存 1 小时。
        失败返回 None（调用方降级为仅成交量过滤）。
        """
        now = time.time()
        with self._cache_lock:
            if self._mcap_cache['data'] is not None and now - self._mcap_cache['ts'] < self.MCAP_CACHE_TTL:
                return self._mcap_cache['data']

        try:
            resp = requests.get(
                'https://api.coingecko.com/api/v3/coins/markets',
                params={
                    'vs_currency': 'usd',
                    'order': 'market_cap_desc',
                    'per_page': 250,
                    'page': 1,
                    'sparkline': 'false',
                },
                timeout=15,
            )
            resp.raise_for_status()
            coins = resp.json()
            ranks = {}
            for idx, coin in enumerate(coins, start=1):
                sym = str(coin.get('symbol') or '').upper()
                if sym and sym not in ranks:
                    ranks[sym] = idx
            with self._cache_lock:
                self._mcap_cache = {'ts': now, 'data': ranks}
            logger.info(f"[GridScanner] 市值排名已更新 | 共 {len(ranks)} 个币种")
            return ranks
        except Exception as e:
            logger.warning(f"[GridScanner] 市值排名拉取失败（降级为仅成交量过滤）: {e}")
            return None

    def _market_cap_rank(self, symbol, mcap_ranks):
        """币安 symbol -> 市值排名；查不到返回 None"""
        base = str(symbol).split('/')[0].split(':')[0]
        for cand in self._coingecko_symbols(base):
            rank = mcap_ranks.get(cand)
            if rank is not None:
                return rank
        return None

    # ============================================================
    # 选币打分与挑选
    # ============================================================

    # 各方向允许的大趋势档位
    _DIRECTION_REGIMES = {
        'LONG': ('up', 'range'),
        'SHORT': ('down', 'range'),
    }

    # 极端行情否决阈值（近 6 根 4h ≈ 1 天）
    _EXTREME_VETO = {'bar_range': 12.0, 'bar_ret': 10.0, 'cum_ret': 25.0}
    # 中等极端行情扣分阈值
    _EXTREME_WARN = {'bar_range': 8.0, 'bar_ret': 6.0, 'cum_ret': 12.0}

    # 资金费率：超过该绝对值视为"极端"直接否决；超过 _FUNDING_WARN 扣分
    _FUNDING_VETO = 0.001    # 0.1% / 8h
    _FUNDING_WARN = 0.0002   # 0.02% / 8h

    # 评分分层（仅用于展示/标识，不再作为剔除门槛）：
    # >= STRICT_SCORE 为优选，>= SCORE_MIN 为补位，低于 SCORE_MIN 为低分补位
    _SCORE_STRICT = 55.0
    _SCORE_MIN = 35.0

    @classmethod
    def _ema_stack(cls, close):
        """EMA 小/中/大周期排列：返回 (stack, ema_mid_dev_pct)。
        stack ∈ {'bull','bear','mixed'}；ema_mid_dev_pct = 价格相对 EMA中轨 的偏离%。
        与策略侧 _ema_stack_signal 的排列定义逐字一致（span 20/50/100，adjust=False）。"""
        try:
            c = pd.to_numeric(pd.Series(close), errors='coerce')
            ema_f = c.ewm(span=cls._EMA_FAST, adjust=False).mean()
            ema_m = c.ewm(span=cls._EMA_MID, adjust=False).mean()
            ema_s = c.ewm(span=cls._EMA_SLOW, adjust=False).mean()
            fl, ml, sl, cl = (
                float(ema_f.iloc[-1]), float(ema_m.iloc[-1]),
                float(ema_s.iloc[-1]), float(c.iloc[-1]),
            )
            vals = (fl, ml, sl, cl)
            if not all(np.isfinite(vals)) or ml <= 0:
                return 'mixed', 0.0
            if fl > ml > sl and cl > fl:
                stack = 'bull'
            elif fl < ml < sl and cl < fl:
                stack = 'bear'
            else:
                stack = 'mixed'
            return stack, round((cl / ml - 1.0) * 100.0, 3)
        except Exception:
            return 'mixed', 0.0

    def _position_score(self, range_pos, direction):
        """
        小周期相对位置赋分：
        做多偏好区间偏低位置（<35% 回踩），顶部（>70%）追多扣分；
        做空偏好区间偏高位置（>65% 冲高），底部（<30%）追空扣分。
        """
        if direction == 'LONG':
            if range_pos <= 0.35:
                return 15.0
            if range_pos <= 0.55:
                return 5.0
            if range_pos > 0.70:
                return -15.0
            return 0.0
        else:
            if range_pos >= 0.65:
                return 15.0
            if range_pos >= 0.45:
                return 5.0
            if range_pos < 0.30:
                return -15.0
            return 0.0

    def _funding_score(self, funding_rate, direction):
        """
        资金费率成本惩罚：
        做多时费率为正 = 多头付费给空头，越高越伤；
        做空时费率为负 = 空头倒贴利息给多头，越负越伤。
        返回 (score_delta, vetoed)
        """
        if funding_rate is None:
            return 0.0, False
        bad = funding_rate if direction == 'LONG' else -funding_rate
        if bad <= 0:
            return 0.0, False
        if bad >= self._FUNDING_VETO:
            return -999.0, True
        if bad <= self._FUNDING_WARN:
            return 0.0, False
        # 0.02%~0.1% 之间线性扣分，最大 -30
        penalty = min(30.0, (bad - self._FUNDING_WARN) / (self._FUNDING_VETO - self._FUNDING_WARN) * 30.0)
        return -penalty, False

    def _squeeze_funding_score(self, funding_rate, direction):
        """
        拥挤侧资金费率惩罚（逼空/轧空风险，与 _funding_score 的持有成本正交）：
        做空时 funding 为正 = 多头拥挤付费，逼空燃料，越高越伤；
        做多时 funding 为负 = 空头拥挤付费，轧空燃料，越负越伤。
        返回 (score_delta, vetoed)
        """
        if funding_rate is None:
            return 0.0, False
        bad = funding_rate if direction == 'SHORT' else -funding_rate
        if bad <= 0:
            return 0.0, False
        if bad >= self._SQUEEZE_FUNDING_VETO:
            return -999.0, True
        if bad <= self._SQUEEZE_FUNDING_WARN:
            return 0.0, False
        # 0.02%~0.05% 之间线性扣分，最大 -20
        penalty = min(20.0, (bad - self._SQUEEZE_FUNDING_WARN)
                      / (self._SQUEEZE_FUNDING_VETO - self._SQUEEZE_FUNDING_WARN) * 20.0)
        return -penalty, False

    def _extreme_score(self, bar_range, bar_ret, cum_ret):
        """极端行情：触发否决阈值返回 None（应剔除），否则返回扣分值"""
        if (bar_range >= self._EXTREME_VETO['bar_range']
                or bar_ret >= self._EXTREME_VETO['bar_ret']
                or cum_ret >= self._EXTREME_VETO['cum_ret']):
            return None
        penalty = 0.0
        if bar_range >= self._EXTREME_WARN['bar_range'] or bar_ret >= self._EXTREME_WARN['bar_ret']:
            penalty += 10.0
        if cum_ret >= self._EXTREME_WARN['cum_ret']:
            penalty += 10.0
        return penalty

    def _candidate_score(self, c, direction):
        """综合赋分：基础分(波动/震荡适配) + 趋势方向加成 + 区间位置 + 资金费率 - 极端扣分 - 动量偏离扣分"""
        score = float(c.get('base_score', 0.0) or 0.0)

        # 大趋势方向加成：顺大方向做额外奖励，趋势越强(ADX越高)奖励越高
        regime = c.get('regime')
        if (regime == 'up' and direction == 'LONG') or (regime == 'down' and direction == 'SHORT'):
            adx = float(c.get('adx', 0.0) or 0.0)
            score += 20.0 + min(15.0, max(0.0, adx - 20.0) * 0.75)

        # EMA 小中大周期排列：顺向加分，逆向弱排列扣分
        # （强逆向排列已在 _score_direction 硬过滤剔除，到不了这里）
        stack = c.get('ema_stack')
        ema50_dev = float(c.get('ema50_dev_pct', 0.0) or 0.0)
        if direction == 'SHORT':
            if stack == 'bear':
                score += self._EMA_ALIGN_BONUS
            elif stack == 'mixed' and ema50_dev > 0:
                score -= self._EMA_ADVERSE_PENALTY
        else:
            if stack == 'bull':
                score += self._EMA_ALIGN_BONUS
            elif stack == 'mixed' and ema50_dev < 0:
                score -= self._EMA_ADVERSE_PENALTY

        score += self._position_score(float(c.get('range_pos', 0.5) or 0.5), direction)

        f_delta, f_veto = self._funding_score(c.get('funding_rate'), direction)
        score += f_delta
        if f_veto:
            return None

        # 拥挤侧资金费率（逼空/轧空风险）：与持有成本费率独立判定
        s_delta, s_veto = self._squeeze_funding_score(c.get('funding_rate'), direction)
        score += s_delta
        if s_veto:
            return None

        e_penalty = self._extreme_score(
            float(c.get('bar_range_pct', 0.0) or 0.0),
            float(c.get('bar_ret_pct', 0.0) or 0.0),
            float(c.get('cum_ret_pct', 0.0) or 0.0),
        )
        if e_penalty is None:
            return None
        score -= e_penalty

        # 动量偏离软扣分（分段式，仅对接近硬阈值的标的扣分，避免正常波动也被扣）
        ret_6b = float(c.get('ret_6b_pct', 0.0) or 0.0)
        ema_dev = float(c.get('ema20_dev_pct', 0.0) or 0.0)
        ema_atr_dev = float(c.get('ema20_atr_dev', 0.0) or 0.0)

        if direction == 'SHORT':
            # 做空：涨幅越大扣分越多，但只在超过阈值后才开始扣
            if ret_6b > self._SOFT_SCORE_RET_THRESHOLD:
                excess = ret_6b - self._SOFT_SCORE_RET_THRESHOLD
                score -= min(8.0, excess * 0.8)  # 最大扣 8 分
            if ema_dev > self._SOFT_SCORE_EMA_THRESHOLD:
                excess = ema_dev - self._SOFT_SCORE_EMA_THRESHOLD
                score -= min(6.0, excess * 0.6)  # 最大扣 6 分
            # 乖离爆点（EMA20 偏离 ×ATR 归一化）：价格被甩离均线越远越伤
            if ema_atr_dev > self._SOFT_SCORE_EMA_ATR_THRESHOLD:
                excess = ema_atr_dev - self._SOFT_SCORE_EMA_ATR_THRESHOLD
                score -= min(8.0, excess * 4.0)  # 最大扣 8 分
        else:
            # 做多：跌幅越大扣分越多
            if ret_6b < -self._SOFT_SCORE_RET_THRESHOLD:
                excess = abs(ret_6b + self._SOFT_SCORE_RET_THRESHOLD)
                score -= min(8.0, excess * 0.8)
            if ema_dev < -self._SOFT_SCORE_EMA_THRESHOLD:
                excess = abs(ema_dev + self._SOFT_SCORE_EMA_THRESHOLD)
                score -= min(6.0, excess * 0.6)
            if ema_atr_dev < -self._SOFT_SCORE_EMA_ATR_THRESHOLD:
                excess = abs(ema_atr_dev + self._SOFT_SCORE_EMA_ATR_THRESHOLD)
                score -= min(8.0, excess * 4.0)

        return score

    def _score_direction(self, pool, direction):
        """对全候选池按方向打分，返回按 score 降序的候选列表（含 score/direction 字段）。
        过滤+打分口径与原 _select_candidates 逐字一致；供 scan() 按评分取前 N
        与「累积最优」模式的全池比分共用（scores 覆盖所有已打分候选，
        含低分项，供白名单成员挤出比较）。"""
        allowed_regimes = self._DIRECTION_REGIMES.get(direction, ('range',))
        scored = []
        for c in pool:
            if c.get('regime') not in allowed_regimes:
                continue
            # EMA 小中大周期强排列硬过滤：做空避开已确立的多头趋势，做多反之
            stack = c.get('ema_stack')
            if direction == 'SHORT' and stack == 'bull':
                continue
            if direction == 'LONG' and stack == 'bear':
                continue
            # Z-Score 过度延伸保护：多头不追 z>1.5 的过热币，空头不追 z<-1.5 的超跌币
            z = float(c.get('z_score', 0.0) or 0.0)
            if direction == 'LONG' and z > 1.5:
                continue
            if direction == 'SHORT' and z < -1.5:
                continue
            # 区间极值硬门槛：做多不接区间顶部(>80%)，做空不接区间底部(<20%)
            rp = float(c.get('range_pos', 0.5) or 0.5)
            if direction == 'LONG' and rp > 0.80:
                continue
            if direction == 'SHORT' and rp < 0.20:
                continue

            # 防逼空/防暴跌硬过滤（宽松阈值，仅拦截极端情况）
            ret_6b = float(c.get('ret_6b_pct', 0.0) or 0.0)
            ret_12b = float(c.get('ret_12b_pct', 0.0) or 0.0)
            ema_dev = float(c.get('ema20_dev_pct', 0.0) or 0.0)
            ema_atr_dev = float(c.get('ema20_atr_dev', 0.0) or 0.0)

            if direction == 'SHORT':
                # 做空：仅拦截极端暴涨/严重超买/乖离爆点
                if ret_6b >= self._SHORT_MAX_RET_6B or ret_12b >= self._SHORT_MAX_RET_12B:
                    continue
                if ema_dev >= self._SHORT_MAX_EMA20_DEV:
                    continue
                if ema_atr_dev >= self._SHORT_MAX_EMA20_ATR_DEV:
                    continue
            elif direction == 'LONG':
                # 做多：仅拦截极端暴跌/严重超卖/乖离爆点
                if ret_6b <= self._LONG_MIN_RET_6B or ret_12b <= self._LONG_MIN_RET_12B:
                    continue
                if ema_dev <= self._LONG_MIN_EMA20_DEV:
                    continue
                if ema_atr_dev <= self._LONG_MIN_EMA20_ATR_DEV:
                    continue

            daily = c.get('daily_trend')
            if daily is not None:
                if direction == 'LONG' and daily.get('veto_long'):
                    continue
                if direction == 'SHORT' and daily.get('veto_short'):
                    continue

            score = self._candidate_score(c, direction)
            if score is None:
                continue
            c_copy = c.copy()
            c_copy['score'] = round(score, 2)
            c_copy['direction'] = direction
            scored.append(c_copy)

        scored.sort(key=lambda x: x['score'], reverse=True)
        return scored

    def _analyze_symbol(self, symbol, funding_map, min_atr_pct=None, max_hurst=None, max_adx=None):
        """单币种多因子分析，返回候选池条目；不满足基础条件返回 None。
        min_atr_pct/max_hurst/max_adx 来自机器人配置；None 回退类常量（现行 3.0/0.65/0）。"""
        if min_atr_pct is None:
            min_atr_pct = self.MIN_ATR_PCT
        if max_hurst is None:
            max_hurst = self.MAX_HURST
        if max_adx is None:
            max_adx = self.MAX_ADX
        try:
            min_atr_pct = float(min_atr_pct)
            max_hurst = float(max_hurst)
            max_adx = float(max_adx)
        except (TypeError, ValueError):
            min_atr_pct = self.MIN_ATR_PCT
            max_hurst = self.MAX_HURST
            max_adx = self.MAX_ADX
        try:
            ohlcv = self.exchange.fetch_ohlcv(symbol, self.timeframe, limit=self.limit)
            if len(ohlcv) < 50:
                return None

            df = pd.DataFrame(ohlcv, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
            closes = df['close'].values
            price = closes[-1]

            tr = pd.concat([df['high'] - df['low'], abs(df['high'] - df['close'].shift()),
                            abs(df['low'] - df['close'].shift())], axis=1).max(axis=1)
            atr_pct = (tr.rolling(14).mean().iloc[-1] / price) * 100

            hurst = self._calculate_hurst(closes)
            adx = self._calculate_adx(df)

            # 基础过滤：波动太小或持续性过强（单边极端）的币直接丢弃。
            # ADX 门槛默认 0（禁用），与现行一致；开启后 ADX > max_adx 丢弃。
            if min_atr_pct > 0 and atr_pct < min_atr_pct:
                return None
            if max_hurst > 0 and hurst > max_hurst:
                return None
            if max_adx > 0 and adx > max_adx:
                return None

            z_score = (price - np.mean(closes)) / np.std(closes) if np.std(closes) > 0 else 0
            rsi = self._calculate_rsi(df)

            # 大趋势三档 + 小周期相对位置 + 近 N 根极端行情指标 + 资金费率
            regime, ema_slope = self._classify_regime(df, adx)
            range_pos = self._range_position(df)
            bar_range_pct, bar_ret_pct, cum_ret_pct = self._extreme_move_metrics(df)
            funding_rate = funding_map.get(symbol)
            if funding_rate is None:
                funding_rate = funding_map.get(symbol.replace(':USDT', ''))

            # 有向涨跌幅（保留正负号：正为涨，负为跌）
            ret_6b_pct = (
                (float(closes[-1]) / float(closes[-7]) - 1.0) * 100.0
                if len(closes) > 6 and float(closes[-7]) > 0
                else 0.0
            )
            ret_12b_pct = (
                (float(closes[-1]) / float(closes[-13]) - 1.0) * 100.0
                if len(closes) > 12 and float(closes[-13]) > 0
                else ret_6b_pct
            )

            # 相对 EMA20 的偏离度（%）与 ATR 归一化乖离（×ATR(4h)，乖离爆点）
            ema20_series = df['close'].ewm(span=20, adjust=False).mean()
            ema20_last = float(ema20_series.iloc[-1]) if len(ema20_series) > 0 else float(price)
            ema20_dev_pct = (
                (float(price) / ema20_last - 1.0) * 100.0
                if ema20_last > 0
                else 0.0
            )
            atr_abs = float(tr.rolling(14).mean().iloc[-1]) if len(tr) >= 14 else 0.0
            ema20_atr_dev = (
                (float(price) - ema20_last) / atr_abs
                if atr_abs > 0 and np.isfinite(atr_abs)
                else 0.0
            )

            # EMA 小/中/大周期排列（与策略侧 trend_filter.ema_* 同参数同定义）
            ema_stack, ema50_dev_pct = self._ema_stack(df['close'])

            # 波动/震荡适配基础分（均值回归因子只对震荡市有意义，故 clamp 非负）
            base_score = (min(30, atr_pct * 3)
                          + max(0.0, (0.5 - hurst)) * 80
                          + max(0.0, (25 - adx) * 1.5))

            return {
                'symbol': symbol,
                'price': price,
                'base_score': round(base_score, 2),
                'atr_pct': round(atr_pct, 2),
                'hurst': round(hurst, 3),
                'adx': round(adx, 2),
                'z_score': round(z_score, 2),
                'rsi': round(rsi, 2),
                'regime': regime,
                'ema_slope_pct': ema_slope,
                'range_pos': range_pos,
                'funding_rate': funding_rate,
                'funding_rate_pct': round(funding_rate * 100, 4) if funding_rate is not None else None,
                'bar_range_pct': round(bar_range_pct, 2),
                'bar_ret_pct': round(bar_ret_pct, 2),
                'cum_ret_pct': round(cum_ret_pct, 2),
                'ret_6b_pct': round(ret_6b_pct, 2),
                'ret_12b_pct': round(ret_12b_pct, 2),
                'ema20_dev_pct': round(ema20_dev_pct, 2),
                'ema20_atr_dev': round(ema20_atr_dev, 3),
                'ema_stack': ema_stack,
                'ema50_dev_pct': ema50_dev_pct,
            }
        except Exception:
            return None

    def _daily_trend_for_symbol(self, symbol, fast=None, mid=None, slow=None):
        """拉取/缓存已收盘 1D K 线并计算长期趋势否决标志。"""
        fast = self.DAILY_EMA_FAST if fast is None else int(fast)
        mid = self.DAILY_EMA_MID if mid is None else int(mid)
        slow = self.DAILY_EMA_SLOW if slow is None else int(slow)
        now = time.time()
        cache_key = (symbol, fast, mid, slow)
        with self._cache_lock:
            cached = self._daily_cache.get(cache_key)
            if cached and now - float(cached.get("ts") or 0.0) < self.DAILY_CACHE_TTL:
                return cached.get("flags")
        try:
            ohlcv = self.exchange.fetch_ohlcv(symbol, "1d", limit=self.DAILY_LIMIT)
            # 丢弃最后一根未收盘日 K，与策略 _get_1d_frame 实盘口径一致
            if len(ohlcv) > 1:
                ohlcv = ohlcv[:-1]
            closes = [float(row[4]) for row in ohlcv if row and row[4] is not None]
            flags = daily_trend_flags(closes, fast, mid, slow)
        except Exception as exc:
            logger.warning(f"[GridScanner] {symbol} 1d 数据获取失败，日线过滤按不通过处理: {exc}")
            flags = daily_trend_flags([], fast, mid, slow)
        with self._cache_lock:
            self._daily_cache[cache_key] = {"ts": now, "flags": flags}
        return flags

    def scan(self, target_long=3, target_short=0, top_n=None, mcap_max_rank=None,
             min_score=None, min_atr_pct=None, max_hurst=None, max_adx=None,
             per_round_batch=None, daily_trend_enable=None, daily_ema_fast=None,
             daily_ema_mid=None, daily_ema_slow=None):
        """
        多因子扫描。
        过滤参数（None = 使用默认值；传 0 表示关闭该维度）：
        - top_n:         24h 成交额排名上限（默认 VOLUME_TOP_N；0 = 不限）
        - mcap_max_rank: 市值排名上限（默认 MARKET_CAP_TOP_N；0 = 不限市值）
        - min_score:     选币门槛（默认 OPTIMAL_MIN_SCORE，与开仓准入门槛同口径）
        - min_atr_pct:   候选池 ATR 门槛（0 = 禁用；默认 3.0）
        - max_hurst:     候选池 Hurst 上限（0 = 禁用；默认 0.65）
        - max_adx:       候选池 ADX 上限（0 = 禁用；默认 0）
        - per_round_batch: 每轮新增/替换数量（0 = 自动）
        """
        if top_n is None:
            top_n = self.VOLUME_TOP_N
        if mcap_max_rank is None:
            mcap_max_rank = self.MARKET_CAP_TOP_N
        if min_score is None:
            min_score = OPTIMAL_MIN_SCORE
        # 候选池硬过滤：None 回退类常量（现行 ATR=3.0 / Hurst=0.65 / ADX=0 禁用）
        if min_atr_pct is None:
            min_atr_pct = self.MIN_ATR_PCT
        if max_hurst is None:
            max_hurst = self.MAX_HURST
        if max_adx is None:
            max_adx = self.MAX_ADX

        symbols = self._candidate_symbols(top_n, mcap_max_rank)

        # 资金费率全市场一次性拉取（做多防极正费率 / 做空防极负费率）
        funding_map = self._fetch_funding_rates()

        # 并发抓取 OHLCV 并做单币种分析（缩短白名单切换等待窗口）
        valid_pool = []
        with ThreadPoolExecutor(max_workers=self.SCAN_WORKERS) as ex:
            for result in ex.map(lambda sym: self._analyze_symbol(
                sym, funding_map, min_atr_pct, max_hurst, max_adx
            ), symbols):
                if result is not None:
                    valid_pool.append(result)

        if daily_trend_enable:
            try:
                d_fast = int(daily_ema_fast if daily_ema_fast is not None else self.DAILY_EMA_FAST)
                d_mid = int(daily_ema_mid if daily_ema_mid is not None else self.DAILY_EMA_MID)
                d_slow = int(daily_ema_slow if daily_ema_slow is not None else self.DAILY_EMA_SLOW)
            except (TypeError, ValueError):
                d_fast, d_mid, d_slow = self.DAILY_EMA_FAST, self.DAILY_EMA_MID, self.DAILY_EMA_SLOW
            d_fast = max(2, d_fast)
            d_mid = max(d_fast + 1, d_mid)
            d_slow = max(d_mid + 1, d_slow)
            filtered_pool = []
            with ThreadPoolExecutor(max_workers=self.SCAN_WORKERS) as ex:
                def _enrich(c):
                    flags = self._daily_trend_for_symbol(c["symbol"], d_fast, d_mid, d_slow)
                    c["daily_trend"] = flags
                    return c
                for c in ex.map(_enrich, valid_pool):
                    if c.get("daily_trend") and not (
                        c["daily_trend"].get("veto_long") and c["daily_trend"].get("veto_short")
                    ):
                        filtered_pool.append(c)
            valid_pool = filtered_pool

        long_scored = self._score_direction(valid_pool, 'LONG')
        short_scored = self._score_direction(valid_pool, 'SHORT')

        def _tier_select(scored, target_count):
            if target_count <= 0:
                return []
            selected = []
            # 选币门槛 = 开仓门槛：先过滤达到 min_score 的候选，再按分数取前 target_count 个
            qualified = [c for c in scored if float(c.get('score', 0) or 0) >= float(min_score)]
            for c in qualified[:target_count]:
                cp = c.copy()
                cp['is_fallback'] = c['score'] < self._SCORE_STRICT
                cp['is_low_score'] = c['score'] < self._SCORE_MIN
                selected.append(cp)
            return selected

        # 全池分数表：供「累积最优」模式对候选/白名单成员统一比分
        # （与 _tier_select 同源，覆盖所有已打分候选）
        scores = {
            'LONG': {c['symbol']: c['score'] for c in long_scored},
            'SHORT': {c['symbol']: c['score'] for c in short_scored},
        }

        return {
            "longs": _tier_select(long_scored, target_long),
            "shorts": _tier_select(short_scored, target_short),
            "scores": scores,
        }

    @retry(
        stop=stop_after_attempt(2),
        wait=wait_exponential(multiplier=1, min=1, max=4),
        retry=retry_if_exception_type((ccxt.NetworkError, ccxt.RequestTimeout, ccxt.RateLimitExceeded)),
        reraise=True,
    )
    def _candidate_symbols(self, top_n, mcap_max_rank):
        """公共候选池：USDT 永续 + 成交量 TopN + 市值 TopN 过滤，返回 symbol 列表"""
        markets = self.exchange.load_markets()
        tickers = self.exchange.fetch_tickers()

        usdt_futures = []
        for s, market in markets.items():
            # ① 必须是 USDT 永续合约
            if market.get('linear') is not True or market.get('quote') != 'USDT':
                continue
            # ② 必须处于激活状态
            if not market.get('active', True):
                continue
            # ③ 必须在 tickers 中有成交量
            t = tickers.get(s)
            if not t or not t.get('quoteVolume'):
                continue
            # ★ 删掉黑名单和 ETF 过滤，所有交易对都进入候选池
            usdt_futures.append({'symbol': s, 'volume': t['quoteVolume']})

        # 按 24 小时成交量从大到小排序，取前 top_n 个（top_n<=0 表示不限数量）
        usdt_futures.sort(key=lambda x: x['volume'], reverse=True)
        pool = usdt_futures[:top_n] if top_n > 0 else usdt_futures
        symbols = [item['symbol'] for item in pool]

        # 市值门槛：市值排名 <= mcap_max_rank（CoinGecko，缓存 1h）。
        # mcap_max_rank=0 时跳过市值过滤；拉取失败时降级为仅成交量过滤
        if mcap_max_rank > 0:
            mcap_ranks = self._fetch_market_cap_ranks()
            if mcap_ranks is not None:
                before = len(symbols)
                symbols = [
                    s for s in symbols
                    if (self._market_cap_rank(s, mcap_ranks) or 10 ** 9) <= mcap_max_rank
                ]
                logger.info(
                    f"[GridScanner] 市值过滤 | 成交量top{top_n}={before} -> "
                    f"市值top{mcap_max_rank}={len(symbols)}"
                )
            else:
                logger.warning("[GridScanner] 市值数据不可用，跳过市值过滤")

        return symbols

    # ============================================================
    # 对冲模式选币：高波动 + 低方向性（震荡市）评分
    # ============================================================

    # 对冲硬门槛：ADX 超过该值视为明显单边趋势，不适合对冲
    _HEDGE_ADX_MAX = 40.0

    def _hedge_score(self, c):
        """
        对冲适配评分（方向中性，多空共用同一榜单）：
        - 高 ATR（高波动，网格有肉）：越高越好，封顶 40 分
        - 低 ADX（趋势弱/震荡市）：越低越好；ADX<20 再加奖励
        - EMA 均线纠缠：|EMA50 斜率| 越小越好
        - 大趋势档位：震荡市加分，单边趋势扣分
        - 低 Hurst（均值回归倾向）：越低越好
        - 极端行情沿用 _extreme_score 否决/扣分
        返回 None 表示不合格应剔除。
        """
        adx = float(c.get('adx', 50.0) or 50.0)
        if adx >= self._HEDGE_ADX_MAX:
            return None

        atr = float(c.get('atr_pct', 0.0) or 0.0)
        hurst = float(c.get('hurst', 0.5) or 0.5)
        slope = abs(float(c.get('ema_slope_pct', 0.0) or 0.0))
        regime = c.get('regime')

        score = 0.0
        # 高波动：ATR% 越高越好（4.0 -> 16 分，10%+ 封顶 40 分）
        score += min(40.0, atr * 4.0)
        # 低方向性：ADX 越低越好
        score += max(0.0, (30.0 - adx)) * 1.5
        if adx < 20.0:
            score += 15.0
        # EMA 纠缠：斜率越接近 0 越好（|slope|<1.5% 有分，超出归零）
        score += max(0.0, (1.5 - slope)) * 15.0
        # 大趋势档位：震荡市显著加分，单边趋势扣分
        if regime == 'range':
            score += 20.0
        elif regime in ('up', 'down'):
            score -= 15.0
        # EMA 小中大周期强排列（多头或空头）= 单边趋势，对冲双腿一亏一赚还付资金费
        if c.get('ema_stack') in ('bull', 'bear'):
            score -= self._HEDGE_EMA_PENALTY
        # 低 Hurst（均值回归）：0.5 -> 6 分，0.4 -> 12 分，封顶 ~36 分
        score += max(0.0, (0.60 - hurst)) * 60.0

        # 极端行情否决/扣分（近 6 根 ≈ 1 天出现暴涨暴跌不适合对冲）
        e_penalty = self._extreme_score(
            float(c.get('bar_range_pct', 0.0) or 0.0),
            float(c.get('bar_ret_pct', 0.0) or 0.0),
            float(c.get('cum_ret_pct', 0.0) or 0.0),
        )
        if e_penalty is None:
            return None
        score -= e_penalty

        return score

    def _hedge_ranked_pool(self, top_n=None, mcap_max_rank=None, min_atr_pct=None,
                           max_hurst=None, max_adx=None):
        """对冲适配度全池评分（按分数降序），多空共用方向中性榜单。"""
        if top_n is None:
            top_n = self.VOLUME_TOP_N
        if mcap_max_rank is None:
            mcap_max_rank = self.MARKET_CAP_TOP_N
        if min_atr_pct is None:
            min_atr_pct = self.MIN_ATR_PCT
        if max_hurst is None:
            max_hurst = self.MAX_HURST
        if max_adx is None:
            max_adx = self.MAX_ADX

        symbols = self._candidate_symbols(top_n, mcap_max_rank)
        funding_map = self._fetch_funding_rates()

        pool = []
        with ThreadPoolExecutor(max_workers=self.SCAN_WORKERS) as ex:
            for c in ex.map(lambda sym: self._analyze_symbol(
                sym, funding_map, min_atr_pct, max_hurst, max_adx
            ), symbols):
                if c is None:
                    continue
                score = self._hedge_score(c)
                if score is None:
                    continue
                c['score'] = round(score, 2)
                c['direction'] = 'HEDGE'
                pool.append(c)
        pool.sort(key=lambda x: x['score'], reverse=True)
        return pool

    def scan_hedge(self, target_count=10, top_n=None, mcap_max_rank=None,
                   exclude_pairs=None, min_score=None, min_atr_pct=None,
                   max_hurst=None, max_adx=None):
        """
        对冲模式扫描：返回按对冲适配度降序的候选列表。
        方向中性（direction='HEDGE'），多空两侧共用同一榜单，
        保证动态白名单轮换时多空始终切换到同一个交易对。
        min_score: 选币门槛（None=不过滤，保持旧调用兼容；前端预览传入对冲最优门槛）。
        """
        target_count = max(0, int(target_count or 0))
        if target_count <= 0:
            return []
        exclude = set(exclude_pairs or [])
        pool = [
            c for c in self._hedge_ranked_pool(top_n, mcap_max_rank, min_atr_pct, max_hurst, max_adx)
            if c.get('symbol') not in exclude
            and (min_score is None or float(c.get('score', 0) or 0) >= float(min_score))
        ]
        return pool[:target_count]

    def scan_hedge_scores(self, top_n=None, mcap_max_rank=None, min_atr_pct=None,
                          max_hurst=None, max_adx=None):
        """返回 {symbol: score} 全池对冲评分表（供 evolve_whitelist 多对轮换）。"""
        pool = self._hedge_ranked_pool(top_n, mcap_max_rank, min_atr_pct, max_hurst, max_adx)
        return {
            str(c.get("symbol")): float(c.get("score"))
            for c in pool
            if c.get("symbol")
        }

    def select_hedge_pairs(self, count=1, exclude_pairs=None, **kwargs):
        """动态白名单用：按对冲评分取前 count 个交易对"""
        count = max(0, int(count or 0))
        if count <= 0:
            return []
        candidates = self.scan_hedge(
            target_count=count,
            exclude_pairs=exclude_pairs,
            **kwargs,
        )
        picked = []
        for c in candidates:
            item = c.copy()
            item.setdefault('name', item.get('symbol'))
            picked.append(item)
            if len(picked) >= count:
                break
        return picked

    def select_best_pair(self, direction='LONG', exclude_pairs=None):
        """
        动态白名单模式：根据方向选择得分最高的单个交易对
        排除已有的持仓交易对
        """
        if exclude_pairs is None:
            exclude_pairs = []

        # 获取候选池（扫描 100 个币）
        result = self.scan(target_long=10, target_short=10)

        candidates = result['longs'] if direction == 'LONG' else result['shorts']

        # 排除已有的交易对
        exclude_set = set(exclude_pairs)
        filtered = [c for c in candidates if c['symbol'] not in exclude_set]

        if not filtered:
            return None

        # 返回得分最高的
        best = filtered[0]
        return {
            'name': best['symbol'],
            'direction': direction,
            'score': best['score'],
            'price': best['price'],
            'z_score': best['z_score'],
            'rsi': best['rsi'],
            'regime': best.get('regime'),
            'range_pos': best.get('range_pos'),
        }

    def select_top_pairs(self, direction='LONG', count=5, exclude_pairs=None,
                         top_n=None, mcap_max_rank=None):
        """
        动态白名单模式：按评分降序返回前 count 个候选交易对
        只扫描所需方向，exclude_pairs 排除已有持仓
        """
        if exclude_pairs is None:
            exclude_pairs = []
        count = max(0, int(count or 0))
        if count <= 0:
            return []

        result = self.scan(
            target_long=count if direction == 'LONG' else 0,
            target_short=count if direction == 'SHORT' else 0,
            top_n=top_n,
            mcap_max_rank=mcap_max_rank,
        )
        candidates = result['longs'] if direction == 'LONG' else result['shorts']
        exclude_set = set(exclude_pairs)

        picked = []
        for c in candidates:
            sym = c.get('symbol')
            if not sym or sym in exclude_set:
                continue
            item = c.copy()
            item.setdefault('name', sym)
            picked.append(item)
            if len(picked) >= count:
                break
        return picked

    # ★ 加入重试机制：遇到网络或限频错误，等待并重试 3 次
    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        retry=retry_if_exception_type((ccxt.NetworkError, ccxt.RateLimitExceeded))
    )
    def _fetch_ohlcv_with_retry(self, symbol, timeframe, limit):
        return self.exchange.fetch_ohlcv(symbol, timeframe, limit=limit)

    def get_range(self, symbol: str, days: int = 30) -> dict:
        symbol = str(symbol)
        if days not in (7, 30, 90):
            days = 30

        cache_key = f"{symbol}_{days}"
        now = time.time()

        # 读取缓存（加锁）
        with self._cache_lock:
            if cache_key in self._range_cache:
                cached_time, cached_data = self._range_cache[cache_key]
                if now - cached_time < 300:
                    res = cached_data.copy()
                    res['source'] = 'cache'
                    return res

        result = {
            'pair': symbol, 'days': days,
            'high': 0.0, 'low': 0.0,
            'lower': 0.0, 'upper': 0.0,
            'source': 'ccxt', 'error': None
        }

        try:
            ohlcv = self._fetch_ohlcv_with_retry(symbol, '1d', limit=days + 5)
            if not ohlcv:
                raise ValueError("日线数据为空")

            df = pd.DataFrame(ohlcv, columns=['timestamp', 'open', 'high', 'low', 'close', 'volume'])
            df = df.dropna(subset=['high', 'low'])
            recent = df.tail(days)

            if recent.empty:
                raise ValueError("有效日线数据为空")

            raw_high = float(recent['high'].max())
            raw_low = float(recent['low'].min())

            if raw_high <= 0 or raw_low <= 0 or raw_high <= raw_low:
                raise ValueError(f"极值异常 high={raw_high} low={raw_low}")

            result.update({
                'high': raw_high, 'low': raw_low,
                'lower': round(raw_low * 0.99, 8),
                'upper': round(raw_high * 1.01, 8)
            })

            # 写入缓存（加锁）
            with self._cache_lock:
                self._range_cache[cache_key] = (now, result.copy())
            return result

        except Exception as e:
            result['error'] = str(e)
            result['source'] = 'fallback'
            try:
                # 降级处理也加入重试
                ticker = self._fetch_ticker_with_retry(symbol)
                price = float(ticker.get('last') or 0)
                if price > 0:
                    result.update({
                        'high': price, 'low': price,
                        'lower': round(price * 0.9, 8),
                        'upper': round(price * 1.1, 8)
                    })
            except Exception as e2:
                result['error'] = f"{e} | fallback失败: {e2}"
            return result

    @retry(stop=stop_after_attempt(2), wait=wait_exponential(multiplier=1, min=1, max=5))
    def _fetch_ticker_with_retry(self, symbol):
        return self.exchange.fetch_ticker(symbol)

    def get_all_ranges(self, symbols: list, days: int = 30) -> dict:
        return {s: self.get_range(s, days) for s in symbols}
