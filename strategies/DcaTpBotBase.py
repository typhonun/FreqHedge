# freqtrade/user_data/strategies/DcaTpBotBase.py
import sys
import traceback
import hashlib
import json
from contextlib import contextmanager
from pathlib import Path
import requests
import time as _time
import numpy as np

USER_DATA_DIR = Path(__file__).resolve().parents[1]
if str(USER_DATA_DIR) not in sys.path:
    sys.path.insert(0, str(USER_DATA_DIR))
# `from core...` 引导：按候选顺序逐一尝试插入 sys.path，首个含 core 包的目录胜出。
# 候选来源：环境变量 FREQHEDGE_STRATEGIES_DIR（容器内置 /app/strategies）、
# 策略文件同级目录、文件祖先链、固定根 /app。此顺序避免只查祖先在映射布局下落空
# （容器实测：策略在 /opt/freqtrade-src/user_data/strategies，core 真正位于 /app/strategies，
# 祖先链根本不经过 /app；无此兜底必报 ModuleNotFoundError("No module named 'core'")）。
import os as _os

_STRATEGIES_DIR = Path(__file__).resolve().parent


def _bootstrap_core_path() -> None:
    cands: list[Path] = []
    env_dir = _os.environ.get("FREQHEDGE_STRATEGIES_DIR")
    if env_dir:
        cands.append(Path(env_dir))
    cands.append(_STRATEGIES_DIR)
    cands.extend(_STRATEGIES_DIR.parents)
    cands.append(Path("/app/strategies"))
    cands.append(Path("/app"))
    seen: set[str] = set()
    for cand in cands:
        key = str(cand)
        if key in seen:
            continue
        seen.add(key)
        if (cand / "core" / "config_manager.py").exists() and key not in sys.path:
            sys.path.insert(0, key)
            return
        if (cand / "strategies" / "core" / "config_manager.py").exists():
            sub = cand / "strategies"
            if str(sub) not in sys.path:
                sys.path.insert(0, str(sub))
            return
    # 无候选命中时打印诊断（容器实测定位用）：此时 import core 必失败，
    # 把全部候选与关键环境打出来，下次日志即可直接确诊而非再靠行号猜版本。
    logger.warning(
        "[core-bootstrap] 无候选命中 core 包: file=%s env=%s strategies_dir=%s tried=%s",
        __file__,
        _os.environ.get("FREQHEDGE_STRATEGIES_DIR"),
        _STRATEGIES_DIR,
        sorted(seen),
    )


_bootstrap_core_path()

from freqtrade.strategy.interface import IStrategy
from freqtrade.strategy import merge_informative_pair
from freqtrade.strategy import informative
from freqtrade.persistence import Trade, Order
from freqtrade.exceptions import OperationalException
from freqtrade.misc import pair_to_filename
from pandas import DataFrame, Timestamp
import pandas as pd
from typing import Any, Optional
import talib.abstract as ta
from datetime import datetime
from event_logger import record_event
from HistoricalScanner import (
    OPTIMAL_MIN_SCORE,
    DAILY_EMA_FAST,
    DAILY_EMA_MID,
    DAILY_EMA_SLOW,
    DAILY_TIMEFRAME_SECONDS,
    append_snapshot,
    apply_swap_cost_gate,
    evolve_whitelist,
    historical_direction_scores,
    historical_hedge_scores,
    historical_funding_rates_prepared,
    load_snapshot_cache,
    prepare_daily_trend_views,
    prepare_indicator_views,
    prepare_scan_views,
)
import logging

RED = "\033[31m"
GREEN = "\033[32m"
BLUE = "\033[34m"
YELLOW = "\033[33m"
CYAN = "\033[36m"
RESET = "\033[0m"
PAIR_SWITCH_TAG = f"{CYAN}[PairSwitch]{RESET}"
logger = logging.getLogger(__name__)

# 支持的 HTF 周期集合（用来做合法性校验）
_ALLOWED_HTF = {"4h", "12h", "1d"}
_direction_cache = {
    "ts": 0,
    "data": None,
}

RISK_API_URL = _os.environ.get("DCATP_API_URL", "http://127.0.0.1:9000").rstrip("/") + "/api/risk/direction"


def pure_roi_target(levels, elapsed):
    """ROI 阶梯纯函数（与 GridBotBase.pure_roi_target 同实现，DCA 基类自包含不跨文件导入）：
    取已达阈值的最高档，返回 (roi_fraction, minutes)；无达标返回 (None, 0)。"""
    import numpy as _np
    parsed = []
    for level in levels or []:
        if not isinstance(level, dict):
            continue
        try:
            minutes = float(level.get("minutes", 0))
            roi = float(level.get("roi", 0))
        except (TypeError, ValueError):
            continue
        parsed.append((minutes, roi / 100.0))
    parsed.sort(key=lambda x: x[0], reverse=True)
    try:
        e = float(elapsed)
    except (TypeError, ValueError):
        return None, 0
    for minutes, roi in parsed:
        if e >= minutes:
            return roi, minutes
    return None, 0


HEDGE_OPTIMAL_MIN_SCORE = 65.0


def pure_historical_optimal_min_score(config, default_normal=None, default_hedge=None) -> float:
    """回测最优入选分：对冲使用独立标定字段 hedge_optimal_min_score（默认 65）。"""
    cfg = config if isinstance(config, dict) else {}
    is_hedge = bool(cfg.get("hedge_mode"))
    normal_default = OPTIMAL_MIN_SCORE if default_normal is None else float(default_normal)
    hedge_default = HEDGE_OPTIMAL_MIN_SCORE if default_hedge is None else float(default_hedge)
    default = hedge_default if is_hedge else normal_default
    if is_hedge:
        raw = cfg.get("hedge_optimal_min_score")
        if raw is None:
            raw = cfg.get("scanner_optimal_min_score", default)
    else:
        raw = cfg.get("scanner_optimal_min_score", default)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if np.isfinite(value) else default


def pure_hedge_should_timed_scan(hedge_group, is_short) -> bool:
    """对冲定时换币发起判定（纯函数）：仅主腿(long)单边发起，避免两腿重复请求。"""
    if not hedge_group:
        return True
    return not bool(is_short)


FULL_SLOT_REFRESH_MULT = 3.0


def pure_effective_refresh_interval(interval_hours, full_slots, full_mult=FULL_SLOT_REFRESH_MULT) -> float:
    """满仓降频（纯函数）：满仓时候选池备胎替换无开仓收益，定时刷新间隔放大。
    interval<=0 保持 0（仅平仓/信号触发）；full_slots=False 返回原间隔。"""
    try:
        base = float(interval_hours or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if base <= 0:
        return 0.0
    try:
        mult = float(full_mult or 1.0)
    except (TypeError, ValueError):
        mult = 1.0
    if mult < 1.0:
        mult = 1.0
    return base * mult if full_slots else base


class DcaTpBotBase(IStrategy):
    """多空共用基类：所有逻辑都在这里，用 self._is_short 判方向"""

    # DCA uses limit orders so simulated fees use the exchange maker tier.
    strategy_order_types = {
        "entry": "limit",
        "exit": "limit",
    }

    timeframe = '30m'
    # ⚠️ can_short 必须由子类覆盖，不要在这里写 True
    can_short = False

    use_exit_signal = True
    trailing_stop = False
    position_adjustment_enable = True
    use_custom_stoploss = False

    # 白名单扫描重试控制（不暴露配置）：空白名单/上次失败时按短间隔重试
    _WHITELIST_RETRY_MIN_SECONDS = 300.0   # 空白名单/失败重试最小间隔（5 分钟）
    _EMPTY_WL_SIGNAL_RESCAN_SECONDS = 120.0  # 空白名单时信号定向补扫最短间隔（2 分钟）

    # ============================================================
    # ★ 方向判定：所有 long/short 分支的唯一入口
    # ============================================================
    @property
    def _is_short(self) -> bool:
        return bool(self.can_short)

    @property
    def _side_str(self) -> str:
        return "short" if self._is_short else "long"

    @property
    def _entry_order_side(self) -> str:
        # 开仓成交时 freqtrade 报的 side
        return "sell" if self._is_short else "buy"

    @property
    def _exit_order_side(self) -> str:
        return "buy" if self._is_short else "sell"

    # ============================================================
    # HTF 数据（4h / 12h / 1d）★ 动态：只加载 UI 选中的周期
    # ============================================================

    def _get_htf_timeframe(self) -> str:
        """
        从 runtime config 读 UI 选的 HTF 周期。
        没配置或非法值 → 兜底 '4h'
        """
        try:
            cfg = self.get_runtime_config() or {}
            htf_cfg = self._cfg(cfg, "htf_trend_filter", default={}) or {}
            tf = str(htf_cfg.get("timeframe", "4h")).lower()
            if tf in _ALLOWED_HTF:
                return tf
        except Exception as e:
            logger.warning(f"[HTF] 读取 timeframe 失败: {e}")
        return "4h"

    def _is_htf_effective(self) -> bool:
        """
        HTF 过滤是否真正生效：
          - enable = True
          - 且至少一个 protect_* 开关打开

        用于决定是否加载 / 计算 HTF 数据（性能优化）。
        """
        try:
            cfg = self.get_runtime_config() or {}
            htf_cfg = self._cfg(cfg, "htf_trend_filter", default={}) or {}

            if not bool(htf_cfg.get("enable", False)):
                return False

            return any([
                bool(htf_cfg.get("protect_entry", False)),
                bool(htf_cfg.get("protect_dca", False)),
                bool(htf_cfg.get("protect_grid", False)),
                bool(htf_cfg.get("protect_rebuy", False)),
                bool(htf_cfg.get("protect_trend", False)),
            ])
        except Exception as e:
            logger.warning(f"[HTF] _is_htf_effective 检查失败: {e}")
            return False

    def informative_pairs(self):
        """
        ★ 始终声明 HTF 周期（不再用 _is_htf_effective 做开关）。
        这样热加载时，从「关」→「开」也能生效。
        """
        pairs = self.dp.current_whitelist()
        htf_tf = self._get_htf_timeframe()
        timeframes = [htf_tf]
        if self._historical_scanner_enabled():
            timeframes.append("4h")
        return list(dict.fromkeys((pair, tf) for pair in pairs for tf in timeframes))

    def _calc_htf_ema(self, dataframe: DataFrame) -> DataFrame:
        """
        计算 HTF 的 EMA 列。
        ★ 注意：这里不再直接挂到主 df 上，而是返回一个独立的 DataFrame，
          由 merge_informative_pair 负责加周期后缀并合并。
        """
        cfg = self.get_runtime_config()
        ema_cfg = self._cfg(cfg, "indicator", "ema", default={}) or {}

        ema_fast = self._cfg_int(ema_cfg, "fast", 9)
        ema_mid = self._cfg_int(ema_cfg, "mid", 21)
        ema_slow = self._cfg_int(ema_cfg, "slow", 99)

        dataframe = dataframe.copy()
        dataframe['ema_fast'] = ta.EMA(dataframe['close'], timeperiod=ema_fast)
        dataframe['ema_mid'] = ta.EMA(dataframe['close'], timeperiod=ema_mid)
        dataframe['ema_slow'] = ta.EMA(dataframe['close'], timeperiod=ema_slow)
        return dataframe

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._stop_loss_logged = set()
        self._pair_limit_logged = set()
        self._htf_block_logged = set()
        self._pump_block_logged = set()
        self._historical_universe_frames = None
        self._historical_funding_frames = None
        self._historical_prepared_views = None
        self._historical_daily_prepared_views = None
        self._historical_funding_prepared = None
        self._historical_indicator_views = None
        self._historical_daily_trend_views = None
        self._historical_universe_whitelist = None
        self._historical_universe_ranked = None
        self._historical_universe_scores = None
        self._historical_universe_last_scan = None
        self._historical_universe_pending_at = None
        self._historical_universe_pending_closed = set()
        self._historical_snapshot_cache = {}
        self._historical_snapshot_cache_path = None
        self._bt_custom_cache = {}
        self._last_whitelist_scan_attempt_ts = 0.0
        self._whitelist_scan_failed = False
        # 回测性能剖析（GRID_PERF_PROFILE=1 启用；关闭时 _prof 直接穿透，零开销）
        self._perf = {} if _os.environ.get("GRID_PERF_PROFILE") == "1" else None
        self._perf_calls = {}
        self._bt_perf_logged = False
        self._bt_last_candle_time = None

    # ============================================================
    # bot_start：日志统一，方向标签用 self._side_str
    # ============================================================
    def bot_start(self, **kwargs) -> None:
        ft_cfg = self.config or {}
        if self._is_backtesting() and self._historical_scanner_enabled():
            _, mcap_top_n, _ = self._historical_universe_settings()
            if mcap_top_n > 0 and not self._historical_mcap_supplies():
                raise OperationalException(
                    "Scanner backtests with market-cap TopN require circulating-supply "
                    "data (custom_params.historical_mcap_supplies). Re-run data download "
                    "or set scanner_mcap_top_n=0 to use volume-only filtering."
                )

        dry_run_wallet       = ft_cfg.get("dry_run_wallet", 0)
        stake_amount         = ft_cfg.get("stake_amount", 0)
        max_open_trades      = ft_cfg.get("max_open_trades", 0)
        tradable_balance_ratio = ft_cfg.get("tradable_balance_ratio", 0)
        leverage             = ft_cfg.get("leverage", 1)

        exchange_cfg   = ft_cfg.get("exchange", {}) or {}
        pair_whitelist = exchange_cfg.get("pair_whitelist", []) or []
        pair_blacklist = exchange_cfg.get("pair_blacklist", []) or []

        # ★ 失衡控制：按方向读不同的 key
        if self._is_short:
            imbalance_enable = ft_cfg.get("imbalance_short_enable", False)
            imbalance_count  = ft_cfg.get("imbalance_short_count", 2)
            dir_cn = "空头"
        else:
            imbalance_enable = ft_cfg.get("imbalance_long_enable", False)
            imbalance_count  = ft_cfg.get("imbalance_long_count", 2)
            dir_cn = "多头"

        logger.info(
            "\n"
            f"==================== {dir_cn}配置概览 ====================\n"
            f"初始资金          : {dry_run_wallet} USDT\n"
            f"开仓金额          : {stake_amount} USDT\n"
            f"最大持仓          : {max_open_trades}\n"
            f"资金利用率        : {tradable_balance_ratio}\n"
            f"持仓杠杆          : {leverage}x\n"
            f"K线时间周期       : {self.timeframe}\n"
            f"白名单            : {', '.join(pair_whitelist) if pair_whitelist else '(空)'}\n"
            f"黑名单            : {', '.join(pair_blacklist) if pair_blacklist else '(空)'}\n"
            f"------------------------------------------------------\n"
            f"持仓差上限        : {'开启' if imbalance_enable else '关闭'}, 上限={imbalance_count}\n"
            f"======================================================"
        )

        # 运行时策略配置详情
        try:
            cfg = self.get_runtime_config() or {}
        except Exception as e:
            logger.error(f"读取运行时策略配置失败: {e}")
            return

        amount_mode = str(cfg.get("amount_mode", "percent")).lower()

        def _fmt(v, digits=4):
            if isinstance(v, bool):
                return "开" if v else "关"
            if isinstance(v, float):
                return f"{v:.{digits}f}"
            if v is None:
                return "(空)"
            return str(v)

        def _section(title):
            logger.info(f"\n-------------------- {title} --------------------")

        _section("金额模式")
        logger.info(
            f"amount_mode       : {amount_mode} "
            f"({'百分比' if amount_mode == 'percent' else '固定金额 USDT'})"
        )

        _section("指标配置")
        ind = cfg.get("indicator", {}) or {}
        macd = ind.get("macd", {}) or {}
        kdj  = ind.get("kdj",  {}) or {}
        ema  = ind.get("ema",  {}) or {}
        rsi  = ind.get("rsi",  {}) or {}
        bb   = ind.get("bb",   {}) or {}
        logger.info(
            f"MACD              : fast={_fmt(macd.get('fast'))}, "
            f"slow={_fmt(macd.get('slow'))}, signal={_fmt(macd.get('signal'))}\n"
            f"KDJ               : fastk={_fmt(kdj.get('fastk'))}, "
            f"slowk={_fmt(kdj.get('slowk'))}, slowd={_fmt(kdj.get('slowd'))}\n"
            f"EMA               : fast={_fmt(ema.get('fast'))}, "
            f"mid={_fmt(ema.get('mid'))}, slow={_fmt(ema.get('slow'))}\n"
            f"RSI.period        : {_fmt(rsi.get('period'))}\n"
            f"BB                : period={_fmt(bb.get('period'))}, std={_fmt(bb.get('std'), 2)}"
        )

        _section("ROI止盈规则")
        tp_cfg = cfg.get("tp", {}) or {}
        roi_levels = tp_cfg.get("roi_levels", []) or []
        if roi_levels:
            for i, lv in enumerate(roi_levels, start=1):
                logger.info(
                    f"  [{i}] minutes={_fmt(lv.get('minutes'))}, "
                    f"roi={_fmt(lv.get('roi'), 2)}%"
                )
        else:
            logger.info("  (空)")

        _section("开仓信号")
        entry = cfg.get("entry", {}) or {}
        e_rsi  = entry.get("rsi", {})  or {}
        e_macd = entry.get("macd", {}) or {}
        e_bb   = entry.get("bb", {})   or {}
        e_pump = entry.get("pump_protect", {}) or {}
        logger.info(
            f"condition         : {entry.get('condition', 'and')}\n"
            f"RSI  enable={_fmt(e_rsi.get('enable'))}, value={_fmt(e_rsi.get('value'))}\n"
            f"MACD enable={_fmt(e_macd.get('enable'))}\n"
            f"BB   enable={_fmt(e_bb.get('enable'))}\n"
            f"Pump 保护 enable={_fmt(e_pump.get('enable'))}"
        )

        _section("TP止盈")
        logger.info(
            f"rebuy_enable         : {_fmt(tp_cfg.get('rebuy_enable'))}\n"
            f"reduce_amount        : {_fmt(tp_cfg.get('reduce_amount'), 2)}\n"
            f"reduce_percent       : {_fmt(tp_cfg.get('reduce_percent'))}\n"
            f"target_wallet_amount : {_fmt(tp_cfg.get('target_wallet_amount'), 2)}\n"
            f"target_wallet_percent: {_fmt(tp_cfg.get('target_wallet_percent'), 2)}"
        )

        _section("止损配置")
        sl = cfg.get("sl", {}) or {}
        ts = sl.get("time_stop", {}) or {}
        logger.info(
            f"enable            : {_fmt(sl.get('enable'))}\n"
            f"stoploss          : {_fmt(sl.get('stoploss'))}%\n"
            f"时间止损 enable   : {_fmt(ts.get('enable'))}\n"
            f"未成交时长        : {_fmt(ts.get('hours'), 1)}h\n"
            f"收益阈值模式      : {ts.get('mode', 'percent')}\n"
            f"收益阈值          : {_fmt(ts.get('profit_threshold'), 2)}"
        )

        _section("DCA配置")
        dca = cfg.get("dca", {}) or {}
        logger.info(
            f"enable            : {_fmt(dca.get('enable'))}\n"
            f"amount_mode       : {dca.get('amount_mode', 'auto')}\n"
            f"condition         : {dca.get('condition', 'or')}\n"
            f"max_count         : {_fmt(dca.get('max_count'))}\n"
            f"cooldown_minutes  : {_fmt(dca.get('cooldown_minutes'))}\n"
            f"price_offset      : {_fmt(dca.get('price_offset'), 2)}\n"
            f"price_multiplier  : {_fmt(dca.get('price_multiplier'), 2)}\n"
            f"base_amount       : {_fmt(dca.get('base_amount'), 2)}\n"
            f"base_percent      : {_fmt(dca.get('base_percent'), 2)}\n"
            f"amount_multiplier : {_fmt(dca.get('amount_multiplier'), 2)}"
        )
        dca_levels = dca.get("levels", []) or []
        if dca_levels:
            for i, lv in enumerate(dca_levels, start=1):
                logger.info(
                    f"  level[{i}] amount={_fmt(lv.get('amount'), 2)}, "
                    f"percent={_fmt(lv.get('percent'), 2)}, "
                    f"rsi_limit={_fmt(lv.get('rsi_limit'))}, "
                    f"j_limit={_fmt(lv.get('j_limit'))}"
                )
        else:
            logger.info("  levels: (空)")

        _section("DCA止盈")
        loss_tp = cfg.get("loss_tp", {}) or {}
        logger.info(
            f"enable               : {_fmt(loss_tp.get('enable'))}\n"
            f"dca_tp_profit        : {_fmt(loss_tp.get('dca_tp_profit'), 2)}%\n"
            f"is_partial(部分减仓) : {_fmt(loss_tp.get('is_partial'))} \n"
            f"target_wallet_amount : {_fmt(loss_tp.get('target_wallet_amount'), 2)}\n"
            f"target_wallet_percent: {_fmt(loss_tp.get('target_wallet_percent'), 2)}"
        )

        _section("趋势加仓")
        trend = cfg.get("trend_add", {}) or {}
        kdj_reduce = trend.get("kdj_reduce", {}) or {}
        logger.info(
            f"enable            : {_fmt(trend.get('enable'))}\n"
            f"amount_amount     : {_fmt(trend.get('amount_amount'), 2)}\n"
            f"amount_percent    : {_fmt(trend.get('amount_percent'), 2)}\n"
            f"condition         : {trend.get('condition', 'and')}\n"
            f"macd_enable       : {_fmt(trend.get('macd_enable'))}\n"
            f"kdj_enable        : {_fmt(trend.get('kdj_enable'))}\n"
            f"ema_enable        : {_fmt(trend.get('ema_enable'))}\n"
            f"KDJ减仓 enable    : {_fmt(kdj_reduce.get('enable'))}\n"
            f"KDJ减仓 reduce_amount : {_fmt(kdj_reduce.get('reduce_amount'), 2)}\n"
            f"KDJ减仓 reduce_percent: {_fmt(kdj_reduce.get('reduce_percent'))}"
        )

        _section("网格配置")
        grid = cfg.get("grid", {}) or {}
        logger.info(
            f"enable            : {_fmt(grid.get('enable'))}\n"
            f"max_count         : {_fmt(grid.get('max_count'))}\n"
            f"cooldown_minutes  : {_fmt(grid.get('cooldown_minutes'))}\n"
            f"grid_lower        : {_fmt(grid.get('grid_lower'), 2)}%\n"
            f"grid_upper        : {_fmt(grid.get('grid_upper'), 2)}%\n"
            f"buy_amount        : {_fmt(grid.get('buy_amount'), 2)}\n"
            f"buy_percent       : {_fmt(grid.get('buy_percent'), 2)}\n"
            f"sell_amount       : {_fmt(grid.get('sell_amount'), 2)}\n"
            f"sell_percent      : {_fmt(grid.get('sell_percent'), 2)}\n"
            f"order_scale       : {_fmt(grid.get('order_scale'), 2)}"
        )

        _section("单交易对持仓限制")
        pm = cfg.get("pair_max_position", {}) or {}
        logger.info(
            f"enable            : {_fmt(pm.get('enable'))}\n"
            f"percent           : {_fmt(pm.get('percent'), 2)}%"
        )

        logger.info("\n==================== 策略配置详情结束 ====================\n")

        _section("HTF 趋势过滤")
        htf = cfg.get("htf_trend_filter", {}) or {}
        ema_cfg_print = ind.get("ema", {}) or {}
        logger.info(
            f"enable            : {_fmt(htf.get('enable'))}\n"
            f"HTF 周期          : {htf.get('timeframe', '4h')}\n"
            f"EMA 参数          : {_fmt(ema_cfg_print.get('fast'))} / "
            f"{_fmt(ema_cfg_print.get('mid'))} / "
            f"{_fmt(ema_cfg_print.get('slow'))}（复用指标配置）\n"
            f"保护开仓          : {_fmt(htf.get('protect_entry'))}\n"
            f"保护 DCA          : {_fmt(htf.get('protect_dca'))}\n"
            f"保护网格          : {_fmt(htf.get('protect_grid'))}\n"
            f"保护浮盈回补      : {_fmt(htf.get('protect_rebuy'))}\n"
            f"保护趋势加仓      : {_fmt(htf.get('protect_trend'))}"
        )

        # ★ 启动后补扫队列：扫描触发 bot 重启会杀死本进程，
        #   待扫描请求持久化在 KV 里，这里延迟消费，保证不丢
        try:
            import threading as _threading
            def _delayed_drain():
                try:
                    self._drain_pending_whitelist_scans()
                except Exception as e:
                    logger.warning(f"{PAIR_SWITCH_TAG} 启动补扫待扫描队列异常: {e}")
            _threading.Thread(target=lambda: (_time.sleep(8), _delayed_drain()), daemon=True).start()
        except Exception as e:
            logger.warning(f"{PAIR_SWITCH_TAG} 启动补扫待扫描队列失败: {e}")

    # ============================================================
    # 回测性能剖析（GRID_PERF_PROFILE=1）：分段计时 + 路径计数
    # ============================================================
    def _perf_bump(self, name: str) -> None:
        """计数器（无耗时），供 AST 测试 stub 安全缺失的场景用 getattr 保护调用。"""
        calls = getattr(self, "_perf_calls", None)
        if calls is not None:
            calls[name] = calls.get(name, 0) + 1

    @contextmanager
    def _prof(self, name: str):
        """分段计时上下文；_perf 未启用时直接穿透。"""
        p = getattr(self, "_perf", None)
        if p is None:
            yield
            return
        t0 = _time.perf_counter()
        try:
            yield
        finally:
            p[name] = p.get(name, 0.0) + (_time.perf_counter() - t0)
            self._perf_calls[name] = self._perf_calls.get(name, 0) + 1

    def _log_perf_summary(self) -> None:
        """回测结束输出各引擎（对冲双腿）分段耗时与路径计数，单位秒。"""
        engines = [self]
        legs = getattr(self, "_hedge_legs", None)
        if isinstance(legs, dict):
            engines.extend(
                e for e in legs.values()
                if e is not self and getattr(e, "_perf", None)
            )
        for eng in engines:
            p = getattr(eng, "_perf", None)
            if not p:
                continue
            calls = getattr(eng, "_perf_calls", {}) or {}
            side = getattr(eng, "_side_str", "?")
            names = sorted(set(p) | set(calls), key=lambda k: -(p.get(k, 0.0)))
            parts = ", ".join(
                f"{k}={p.get(k, 0.0):.1f}s/n{calls.get(k, 0)}" for k in names
            )
            logger.info(f"[PERF] side={side} | {parts}")

    def _maybe_log_perf_summary(self, current_time) -> None:
        """回测收尾（current_time 越过最后一根K）时输出一次性能汇总。"""
        if getattr(self, "_perf", None) is None or not self._is_backtesting():
            return
        if getattr(self, "_bt_perf_logged", False):
            return
        last_ts = getattr(self, "_bt_last_candle_time", None)
        if last_ts is None:
            return
        try:
            if pd.Timestamp(current_time) >= pd.Timestamp(last_ts):
                self._bt_perf_logged = True
                self._log_perf_summary()
        except Exception:
            pass

    # ============================================================
    # 定时刷新动态白名单（bot_loop_start 每轮循环检查一次）
    # ============================================================
    def bot_loop_start(self, current_time: datetime, **kwargs) -> None:
        with self._prof("cb_bot_loop_start"):
            if self._is_backtesting() and self._historical_scanner_enabled():
                with self._prof("hist_universe"):
                    self._update_historical_universe(current_time)
            else:
                self._maybe_periodic_whitelist_scan()
            self._maybe_log_perf_summary(current_time)

    def _is_backtesting(self) -> bool:
        runmode = (self.config or {}).get("runmode")
        return getattr(runmode, "value", runmode) in ("backtest", "hyperopt")

    def _historical_scanner_config(self) -> dict:
        config = self.get_runtime_config() or {}
        strategy_type = str(
            (self.config or {}).get("custom_params", {}).get("strategyType", "")
        ).lower()
        if strategy_type == "grid" or isinstance(config.get("grid"), dict):
            grid = config.get("grid") if isinstance(config.get("grid"), dict) else config
            return grid if isinstance(grid, dict) else {}
        pair_switch = config.get("pair_switch", {})
        return pair_switch if isinstance(pair_switch, dict) else {}

    def _historical_scanner_enabled(self) -> bool:
        if not self._is_backtesting():
            return False
        config = self.get_runtime_config() or {}
        custom = (self.config or {}).get("custom_params", {}) or {}
        strategy_type = str(custom.get("strategyType") or "").lower()
        if strategy_type == "grid" or isinstance(config.get("grid"), dict):
            grid = config.get("grid") if isinstance(config.get("grid"), dict) else config
            try:
                lower = float(grid.get("lower_price", 0) or 0)
                upper = float(grid.get("upper_price", 0) or 0)
            except (TypeError, ValueError):
                lower = upper = 0
            scanner_enabled = (
                bool(grid.get("scanner_enabled"))
                if "scanner_enabled" in grid
                else bool(grid.get("smart_range_mode") and (lower <= 0 or upper <= 0))
            )
            return bool(
                isinstance(grid, dict)
                and (
                    scanner_enabled
                    or grid.get("dynamic_whitelist")
                    or grid.get("hedge_mode")
                )
            )
        pair_switch = config.get("pair_switch", {})
        return (
            isinstance(pair_switch, dict)
            and str(pair_switch.get("mode", "")).lower() == "scanner"
        )

    def _historical_universe_settings(self) -> tuple[int, int, bool]:
        config = self._historical_scanner_config()
        try:
            volume_top_n = int(config.get("scanner_volume_top_n", 200))
            mcap_top_n = int(config.get("scanner_mcap_top_n", 200))
        except (TypeError, ValueError) as exc:
            raise OperationalException("Scanner TopN settings must be integers.") from exc
        if volume_top_n < 0 or volume_top_n > 2000 or mcap_top_n < 0 or mcap_top_n > 2000:
            raise OperationalException("Scanner TopN settings must be between 0 and 2000.")
        return volume_top_n, mcap_top_n, bool(config.get("hedge_mode"))

    def _historical_mcap_supplies(self) -> dict:
        """回测注入的流通供应量映射 {pair: supply}，用于 proxy 市值排名。

        由后端 _prepare_backtest_config 写入 custom_params.historical_mcap_supplies；
        实盘路径不读此键（实盘走 CoinGecko 实时榜）。
        """
        custom = (self.config or {}).get("custom_params", {}) or {}
        supplies = custom.get("historical_mcap_supplies")
        if not isinstance(supplies, dict):
            return {}
        result = {}
        for pair, value in supplies.items():
            try:
                result[str(pair)] = float(value)
            except (TypeError, ValueError):
                continue
        return result

    def _hedge_max_pairs(self) -> int:
        """对冲模式同时持有的交易对数（= max_open_trades，两腿共享上限）。"""
        try:
            return max(1, int((self.config or {}).get("max_open_trades", 1) or 1))
        except (TypeError, ValueError):
            return 1

    def _historical_target_count(self) -> int:
        config = self._historical_scanner_config()
        # 对冲/最优筛选模式：每轮只处理 1 个（hedge 两腿共享单 active_pair）
        try:
            if bool(config.get("hedge_mode")) or bool(config.get("scanner_accumulate")):
                return 1
        except Exception:
            pass
        # 每轮新增/替换数量：0 表示自动（普通 min(3, max_open_trades)）
        try:
            per_round = int(config.get("scanner_per_round_batch", 0) or 0)
        except (TypeError, ValueError):
            per_round = 0
        if per_round > 0:
            return per_round
        try:
            max_open = max(1, int((self.config or {}).get("max_open_trades", 1) or 1))
        except (TypeError, ValueError):
            max_open = 1
        return min(3, max_open)

    def _historical_accumulate_enabled(self) -> bool:
        """「最优筛选」模式：每轮全池分数表取最高且达标的 1 个逐步累积，
        持仓币钉住，白名单容量 = maxOpenTrades。对冲与多因子同口径。"""
        if not self._is_backtesting() or not self._historical_scanner_enabled():
            return False
        config = self._historical_scanner_config()
        return bool(config.get("scanner_accumulate"))

    def _historical_optimal_min_score(self) -> float:
        return pure_historical_optimal_min_score(self._historical_scanner_config())

    def _hedge_swap_min_score_gain(self) -> float:
        """对冲换币成本门：新对评分相对被换对的最小增益（仅对冲模式生效）。"""
        config = self._historical_scanner_config()
        if not bool(config.get("hedge_mode")):
            return 0.0
        try:
            value = float(config.get("hedge_swap_min_score_gain", 0.0) or 0.0)
        except (TypeError, ValueError):
            value = 0.0
        return value if value > 0 else 0.0

    def _scanner_swap_min_score_gain(self) -> float:
        """换币最小增益门（实盘/回测同口径）：对冲读 hedge_swap_min_score_gain，
        多因子读 scanner_swap_min_score_gain，缺省 5.0；<=0 表示关闭。"""
        config = self._historical_scanner_config()
        is_hedge = bool(config.get("hedge_mode"))
        key = "hedge_swap_min_score_gain" if is_hedge else "scanner_swap_min_score_gain"
        raw = config.get(key)
        if raw is None:
            raw = 5.0
        try:
            value = float(raw)
        except (TypeError, ValueError):
            value = 5.0
        return value if value > 0 else 0.0

    def _scanner_evict_stale_rounds(self) -> int:
        """未持仓成员滞回淘汰轮数（实盘/回测同口径），缺省 2；0=关闭。"""
        config = self._historical_scanner_config()
        raw = config.get("scanner_evict_stale_rounds")
        if raw is None:
            raw = 2
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = 2
        return max(0, value)

    def _scanner_evict_hysteresis(self) -> float:
        """未持仓成员滞回容差（实盘/回测同口径），缺省 5.0；0=不留容差。"""
        config = self._historical_scanner_config()
        raw = config.get("scanner_evict_hysteresis")
        if raw is None:
            raw = 5.0
        try:
            value = float(raw)
        except (TypeError, ValueError):
            value = 5.0
        return max(0.0, value)

    def _hot_log_once(self, key, message, warn: bool = False, error: bool = False) -> bool:
        """热路径日志节流：同一状态 key 只输出一次，状态恢复后调用 _hot_log_reset
        重新武装。仅影响日志输出，不参与任何交易决策。"""
        logged = getattr(self, "_hot_path_logged", None)
        if logged is None:
            logged = self._hot_path_logged = set()
        if key in logged:
            return False
        logged.add(key)
        if error:
            logger.error(message)
        elif warn:
            logger.warning(message)
        else:
            logger.info(message)
        return True

    def _hot_log_reset(self, key) -> None:
        logged = getattr(self, "_hot_path_logged", None)
        if logged:
            logged.discard(key)

    def _historical_pinned_pairs(self) -> list:
        """回测侧手选常驻白名单（非对冲多因子，按方向取字段）。"""
        try:
            config = self._historical_scanner_config() or {}
        except Exception:
            return []
        if bool(config.get("hedge_mode")):
            return []
        key = "pinned_pairs_short" if getattr(self, "_is_short", False) else "pinned_pairs"
        pairs = []
        for item in (config.get(key) or []):
            name = item.get("name") if isinstance(item, dict) else item
            if isinstance(name, str) and name and name not in pairs:
                pairs.append(name)
        return pairs

    def _historical_whitelist_cap(self) -> int:
        """白名单容量统一为最大持仓数（对冲=交易对数，弹性仓位取基础最大持仓数）。

        信号驱动换币：多因子模式扫描候选池 = 剩余扫描槽位 × 3（内部常量），与实盘
        bots.py 同口径；手选常驻白名单占用槽位从扫描容量中扣除并恒保留。"""
        config = self._historical_scanner_config()
        base_cap = self._historical_whitelist_base_cap(config)
        try:
            is_mf = (
                not bool(config.get("hedge_mode"))
                and bool(config.get("dynamic_whitelist") or config.get("scanner_enabled"))
            )
            if is_mf:
                mult = int(float(config.get("signal_candidate_pool_mult", 3) or 3))
                mult = max(1, min(10, mult))
                pinned_count = len(self._historical_pinned_pairs())
                scan_slots = max(0, base_cap - pinned_count)
                return pinned_count + scan_slots * mult
        except (TypeError, ValueError):
            pass
        return base_cap

    def _historical_whitelist_base_cap(self, config) -> int:
        if bool(config.get("hedge_mode")):
            return self._hedge_max_pairs()
        elastic = config.get("elastic_slots")
        if isinstance(elastic, dict) and bool(elastic.get("enable")):
            try:
                base = int(float(elastic.get("base_max_open", 0) or 0))
                if base > 0:
                    return base
            except (TypeError, ValueError):
                pass
        try:
            return max(1, int((self.config or {}).get("max_open_trades", 1) or 1))
        except (TypeError, ValueError):
            return 1

    def _max_open_cap_effective(self, current_time=None) -> int:
        """有效最大持仓数：默认等于配置的 max_open_trades。
        GridBotBase 覆盖为「基础上限(max_open_trades) + 僵尸仓位派生扩張」。"""
        try:
            return max(1, int((self.config or {}).get("max_open_trades", 1) or 1))
        except Exception:
            return 1

    def _is_full_slots(self, current_time=None) -> bool:
        """当前是否已满仓（持仓数 >= 有效最大持仓数），用于满仓降频。"""
        try:
            open_count = len(Trade.get_open_trades())
        except Exception:
            open_count = 0
        try:
            cap = max(1, int(self._max_open_cap_effective(current_time) or 1))
        except Exception:
            cap = 1
        return open_count >= cap

    def _evolve_historical_whitelist(self, score_map: dict, current_time=None,
                                    closed_pairs=None) -> list:
        """与实盘 evolve_whitelist 同口径逐步演化历史白名单：
        - 持仓币钉住；未持仓成员保留，仅在更优达标候选出现时替换（受最小增益门约束）；
        - 未持仓成员滞回淘汰（连续 N 轮掉出全池/低于门槛-滞回带则移出）；
        - 普通模式每轮最多新增 target_count 个；
        - 最优筛选模式每轮最多新增 min(3, target_count) 个且需 >= 最优门槛（对冲仍为 1）；
        - 容量 = maxOpenTrades × 3（多因子，对冲固定 1）。"""
        baseline = list(self._historical_universe_whitelist or [])
        override = getattr(self, "_historical_open_pairs_override", None)
        if callable(override):
            try:
                open_pairs = set(override() or [])
            except Exception:
                open_pairs = set()
        elif override is not None:
            open_pairs = set(override)
        else:
            try:
                open_pairs = {
                    str(t.pair)
                    for t in Trade.get_open_trades()
                    if getattr(t, "pair", None)
                }
            except Exception:
                open_pairs = set()
        try:
            is_hedge = bool(self._historical_scanner_config().get("hedge_mode"))
        except Exception:
            is_hedge = False
        target_n = int(self._historical_target_count() or 1)
        accum_batch = None if is_hedge else max(1, min(3, target_n))
        stale_counts = getattr(self, "_historical_whitelist_stale_counts", None)
        if not isinstance(stale_counts, dict):
            stale_counts = {}
            self._historical_whitelist_stale_counts = stale_counts
        min_gain = self._scanner_swap_min_score_gain()
        whitelist, added = evolve_whitelist(
            baseline,
            score_map or {},
            open_pairs,
            cap=self._historical_whitelist_cap(),
            mode="accumulate" if self._historical_accumulate_enabled() else "normal",
            target_count=self._historical_target_count(),
            closed_pairs=closed_pairs or set(),
            optimal_min_score=self._historical_optimal_min_score(),
            accumulate_batch=accum_batch,
            min_gain=min_gain,
            evict_hysteresis=self._scanner_evict_hysteresis(),
            evict_stale_rounds=self._scanner_evict_stale_rounds(),
            stale_counts=stale_counts,
            pinned=self._historical_pinned_pairs(),
        )
        if min_gain > 0 and added:
            whitelist, added = apply_swap_cost_gate(
                baseline,
                whitelist,
                added,
                score_map or {},
                closed_pairs=closed_pairs or set(),
                min_gain=min_gain,
            )
        return whitelist

    def _accumulate_whitelist(self, scores: dict, current_time=None) -> list:
        """兼容旧调用：委托统一的白名单演化逻辑。"""
        return self._evolve_historical_whitelist(scores, current_time)

    def _historical_frames(self) -> dict:
        if self._historical_universe_frames is None:
            frames = {}
            unavailable = []
            custom = (self.config or {}).get("custom_params", {}) or {}
            configured_universe = custom.get("historical_scanner_universe")
            universe = (
                configured_universe
                if isinstance(configured_universe, list)
                else self.dp.current_whitelist()
            )
            for pair in dict.fromkeys(
                item for item in universe if isinstance(item, str) and item
            ):
                try:
                    frame = self.dp.historic_ohlcv(pair=pair, timeframe="4h")
                    if frame is not None and not frame.empty:
                        frames[pair] = frame
                    else:
                        unavailable.append(pair)
                except Exception as exc:
                    unavailable.append(pair)
                    logger.debug(f"[HistoricalScanner] 4h history unavailable for {pair}: {exc}")
            if not frames:
                raise OperationalException(
                    "Historical scanner has no local 4h OHLCV data. "
                    "Download the scanner candidate-universe data before backtesting."
                )
            if unavailable:
                logger.warning(
                    f"[HistoricalScanner] {len(unavailable)} candidate pairs lack 4h data "
                    "and will be excluded from historical selection."
                )
            self._historical_universe_frames = frames
            self._initialize_historical_snapshot_cache(frames)
        return self._historical_universe_frames

    def _historical_daily_frames(self) -> dict:
        cached = getattr(self, "_historical_universe_daily_frames", None)
        if cached is not None:
            return cached
        frames = {}
        for pair in list(self._historical_frames().keys()):
            try:
                frame = self.dp.historic_ohlcv(pair=pair, timeframe="1d")
                if frame is not None and not frame.empty:
                    frames[pair] = frame
            except Exception as exc:
                logger.debug(f"[HistoricalScanner] 1d history unavailable for {pair}: {exc}")
        self._historical_universe_daily_frames = frames
        return frames

    def _initialize_historical_snapshot_cache(self, frames: dict) -> None:
        if self._historical_snapshot_cache:
            return
        config = self.config or {}
        custom = config.get("custom_params") or {}
        precomputed_path = custom.get("historical_scanner_snapshots")
        if isinstance(precomputed_path, str) and Path(precomputed_path).is_file():
            self._historical_snapshot_cache = load_snapshot_cache(
                Path(precomputed_path)
            )
            self._historical_snapshot_cache_path = None
            logger.info(
                "[HistoricalScanner] loaded %s precomputed whitelist snapshots",
                len(self._historical_snapshot_cache),
            )
            return
        user_data_dir = Path(config.get("user_data_dir") or USER_DATA_DIR)
        exchange_name = str((config.get("exchange") or {}).get("name", "binance"))
        trading_mode = str(config.get("trading_mode", "futures"))
        data_dir = Path(
            config.get("datadir")
            or user_data_dir / "data" / exchange_name / trading_mode
        )

        data_signature = []
        for pair in sorted(frames):
            stem = pair_to_filename(pair)
            for timeframe, candle_type in (("4h", trading_mode), ("1d", trading_mode), ("1h", "funding_rate")):
                pattern = f"{stem}-{timeframe}-{candle_type}.*"
                files = sorted(data_dir.glob(pattern))
                if not files:
                    data_signature.append((pattern, None))
                    continue
                for data_file in files:
                    stat = data_file.stat()
                    data_signature.append(
                        (data_file.name, stat.st_mtime_ns, stat.st_size)
                    )

        custom = (config.get("custom_params") or {})
        bot_id = custom.get("bot_id", config.get("bot_id", "unknown"))
        hedge = bool(self._historical_scanner_config().get("hedge_mode"))
        side_key = "hedge" if hedge else self._side_str
        scanner_settings = dict(self._historical_scanner_config())
        if hedge:
            scanner_settings.pop("hedge_side", None)
            scanner_settings.pop("hedge_peer_id", None)
        cache_settings = {
            "version": 2,
            "bot_id": None if hedge else bot_id,
            "hedge_group": scanner_settings.get("hedge_group") if hedge else None,
            "side": side_key,
            "settings": scanner_settings,
            "timeframe": self.timeframe,
            "timerange": str(config.get("timerange") or ""),
            "pairs": sorted(frames),
            "data": data_signature,
        }
        cache_key = hashlib.sha256(
            json.dumps(cache_settings, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()[:24]
        cache_path = user_data_dir / "backtest_results" / "historical_scanner" / f"{cache_key}.jsonl"
        self._historical_snapshot_cache_path = cache_path
        try:
            self._historical_snapshot_cache = load_snapshot_cache(cache_path)
        except OSError as exc:
            logger.warning(f"[HistoricalScanner] 快照缓存读取失败，将重新计算: {exc}")
            self._historical_snapshot_cache_path = None

    def _historical_funding(self) -> tuple[dict, int]:
        if self._historical_funding_frames is None:
            exchange = getattr(self.dp, "exchange", None)
            try:
                timeframe = exchange.get_option("funding_fee_timeframe") if exchange else "8h"
                seconds = int(pd.Timedelta(timeframe).total_seconds())
            except (TypeError, ValueError):
                timeframe, seconds = "8h", 8 * 60 * 60
            frames = {}
            if str((self.config or {}).get("trading_mode", "futures")).lower() == "futures":
                custom = (self.config or {}).get("custom_params", {}) or {}
                configured_universe = custom.get("historical_scanner_universe")
                universe = (
                    configured_universe
                    if isinstance(configured_universe, list)
                    else self.dp.current_whitelist()
                )
                for pair in dict.fromkeys(
                    item for item in universe if isinstance(item, str) and item
                ):
                    try:
                        frame = self.dp.historic_ohlcv(
                            pair=pair,
                            timeframe=timeframe,
                            candle_type="funding_rate",
                        )
                        if frame is not None and not frame.empty:
                            frames[pair] = frame
                    except Exception as exc:
                        logger.debug(f"[HistoricalScanner] funding history unavailable for {pair}: {exc}")
            self._historical_funding_frames = (frames, seconds)
        return self._historical_funding_frames

    def _hist_cfg_cache_enabled(self) -> bool:
        """仅普通回测启用扫描配置缓存；hyperopt 同进程多轮参数不复用。"""
        runmode = (self.config or {}).get("runmode")
        return getattr(runmode, "value", runmode) == "backtest"

    def _update_historical_universe(self, current_time: datetime) -> None:
        now = pd.Timestamp(current_time)
        now = now.tz_localize("UTC") if now.tzinfo is None else now.tz_convert("UTC")
        last = self._historical_universe_last_scan
        pending_at = self._historical_universe_pending_at
        close_refresh_due = pending_at is not None and now >= pending_at
        _pb = getattr(self, "_perf_bump", None)  # AST 测试 stub 无此方法时跳过
        # 前置早退：未到定时刷新且无平仓待刷新时，直接返回，避免每根 5m K
        # 都解析配置、重建 mcap 供应量字典、扫描持仓等。满仓降频只会放大间隔，
        # 因此先用基础间隔判断，到点后再检查是否满仓，到期判定与原先完全一致。
        if last is not None and not close_refresh_due:
            base_interval = max(0.0, float(self._dynamic_whitelist_interval_hours()))
            if base_interval <= 0:
                if _pb:
                    _pb("hist_early")
                return
            elapsed = (now - last).total_seconds()
            if elapsed < base_interval * 3600:
                if _pb:
                    _pb("hist_early")
                return
            interval = pure_effective_refresh_interval(
                base_interval, self._is_full_slots(current_time)
            )
            if interval <= 0 or elapsed < interval * 3600:
                if _pb:
                    _pb("hist_early")
                return

        cache_enabled = self._hist_cfg_cache_enabled()
        settings = (
            getattr(self, "_hist_universe_cfg_cache", None)
            if cache_enabled else None
        )
        if settings is None:
            volume_top_n, mcap_top_n, hedge = self._historical_universe_settings()
            scanner_cfg = self._historical_scanner_config()
            try:
                min_atr_pct = float(scanner_cfg.get("scanner_min_atr_pct", 3.0))
            except (TypeError, ValueError):
                min_atr_pct = 3.0
            try:
                max_hurst = float(scanner_cfg.get("scanner_max_hurst", 0.65))
            except (TypeError, ValueError):
                max_hurst = 0.65
            try:
                max_adx = float(scanner_cfg.get("scanner_max_adx", 0.0))
            except (TypeError, ValueError):
                max_adx = 0.0
            daily_trend_enable = (
                bool(scanner_cfg.get("scanner_daily_trend_enable", False))
                and not hedge
            )
            try:
                daily_ema_fast = max(
                    2, int(scanner_cfg.get("scanner_daily_ema_fast", 20) or 20)
                )
            except (TypeError, ValueError):
                daily_ema_fast = 20
            try:
                daily_ema_mid = max(
                    daily_ema_fast + 1,
                    int(scanner_cfg.get("scanner_daily_ema_mid", 50) or 50),
                )
            except (TypeError, ValueError):
                daily_ema_mid = max(daily_ema_fast + 1, 50)
            try:
                daily_ema_slow = max(
                    daily_ema_mid + 1,
                    int(scanner_cfg.get("scanner_daily_ema_slow", 200) or 200),
                )
            except (TypeError, ValueError):
                daily_ema_slow = max(daily_ema_mid + 1, 200)
            settings = (
                volume_top_n,
                mcap_top_n,
                hedge,
                min_atr_pct,
                max_hurst,
                max_adx,
                daily_trend_enable,
                daily_ema_fast,
                daily_ema_mid,
                daily_ema_slow,
            )
            if cache_enabled:
                self._hist_universe_cfg_cache = settings
        (
            volume_top_n,
            mcap_top_n,
            hedge,
            min_atr_pct,
            max_hurst,
            max_adx,
            daily_trend_enable,
            daily_ema_fast,
            daily_ema_mid,
            daily_ema_slow,
        ) = settings
        daily_frames = self._historical_daily_frames() if daily_trend_enable else {}
        if mcap_top_n > 0:
            mcap_supplies = (
                getattr(self, "_hist_mcap_supplies_cache", None)
                if cache_enabled else None
            )
            if mcap_supplies is None:
                mcap_supplies = self._historical_mcap_supplies()
                if cache_enabled:
                    self._hist_mcap_supplies_cache = mcap_supplies
        else:
            mcap_supplies = {}
        if mcap_top_n > 0 and not mcap_supplies:
            raise OperationalException(
                "Scanner backtests with market-cap TopN require circulating-supply "
                "data (custom_params.historical_mcap_supplies). Re-run data download "
                "or set scanner_mcap_top_n=0 to use volume-only filtering."
            )

        custom = (self.config or {}).get("custom_params", {}) or {}
        precomputed_path = custom.get("historical_scanner_snapshots")
        has_precomputed = (
            isinstance(precomputed_path, str) and Path(precomputed_path).is_file()
        )
        if has_precomputed and not self._historical_snapshot_cache:
            self._historical_snapshot_cache = load_snapshot_cache(
                Path(precomputed_path)
            )
        snapshot_time = now.floor("4h") if has_precomputed else now
        snapshot_timestamp = snapshot_time.isoformat()
        accumulate = self._historical_accumulate_enabled()
        # 对冲模式与实盘对齐：同样保存全池对冲评分表，由 evolve_whitelist 做多对轮换
        use_scores = True
        cached = self._historical_snapshot_cache.get(snapshot_timestamp)
        # 新缓存为全池 scores dict；兼容旧对冲 pairs list 缓存
        if cached is not None and (
            (use_scores and isinstance(cached, dict))
            or (hedge and isinstance(cached, list))
        ):
            if _pb:
                _pb("hist_cached")
            if use_scores and isinstance(cached, dict):
                score_map = {
                    str(sym): float(score)
                    for sym, score in cached.items()
                    if isinstance(score, (int, float)) and not isinstance(score, bool)
                }
                closed_pairs = set(self._historical_universe_pending_closed or set())
                self._historical_universe_scores = score_map
                self._historical_universe_whitelist = set(
                    self._evolve_historical_whitelist(score_map, now, closed_pairs)
                )
                self._historical_universe_ranked = list(score_map)
            else:
                # 旧版对冲快照只含单个当值候选（pairs list），不能直接当白名单：
                # 否则任一时刻只有 1 个交易对可开仓，已持仓对的一腿平仓后
                # 永远无法补腿，裸腿会一直持有到回测结束。
                # 按 evolve_whitelist 同口径合成：两腿并集持仓钉住 +
                # 当值候选补充空位，容量 = max_pairs；刚整体平仓的对不补位。
                try:
                    override = getattr(self, "_historical_open_pairs_override", None)
                    if callable(override):
                        open_pairs = set(override() or [])
                    elif override is not None:
                        open_pairs = set(override)
                    else:
                        open_pairs = {
                            str(t.pair)
                            for t in Trade.get_trades_proxy(is_open=True)
                            if getattr(t, "pair", None)
                        }
                except Exception:
                    open_pairs = set()
                closed_now = set(self._historical_universe_pending_closed or set())
                cap = self._historical_whitelist_cap()
                wl = []
                for p in sorted(open_pairs):
                    if p not in wl:
                        wl.append(p)
                for item in cached or []:
                    if len(wl) >= cap:
                        break
                    name = str(item)
                    if name and name not in wl and name not in closed_now:
                        wl.append(name)
                self._historical_universe_scores = None
                self._historical_universe_whitelist = set(wl)
                self._historical_universe_ranked = list(cached)
            self._historical_universe_last_scan = now
            self._historical_universe_pending_at = None
            self._historical_universe_pending_closed = set()
            return

        frames = self._historical_frames()
        direction = "SHORT" if self._is_short else "LONG"
        funding_frames, funding_seconds = self._historical_funding()
        # 阶段3：预计算 numpy 时间序列视图，逐 cutoff 走 searchsorted 快速路径，
        # 与逐币 pandas 过滤路径（_closed_history / historical_funding_rates）结果一致，
        # 避免回测每个快照对全量 4h/1d/资金费率 DataFrame 反复做布尔过滤。
        prepared_views = self._historical_prepared_views
        if prepared_views is None:
            prepared_views = prepare_scan_views(frames)
            self._historical_prepared_views = prepared_views
        daily_prepared = self._historical_daily_prepared_views
        if daily_prepared is None:
            daily_prepared = (
                prepare_scan_views(
                    daily_frames,
                    timeframe_seconds=DAILY_TIMEFRAME_SECONDS,
                    need_volume=False,
                )
                if daily_frames else {}
            )
            self._historical_daily_prepared_views = daily_prepared
        indicator_views = self._historical_indicator_views
        if indicator_views is None:
            indicator_views = prepare_indicator_views(prepared_views)
            self._historical_indicator_views = indicator_views
        daily_trend_views = self._historical_daily_trend_views
        if daily_trend_views is None:
            daily_trend_views = (
                prepare_daily_trend_views(
                    daily_prepared, daily_ema_fast, daily_ema_mid, daily_ema_slow
                )
                if daily_trend_enable and daily_prepared else {}
            )
            self._historical_daily_trend_views = daily_trend_views
        funding_prepared = self._historical_funding_prepared
        if funding_prepared is None:
            funding_prepared = prepare_scan_views(
                funding_frames,
                timeframe_seconds=funding_seconds,
                need_volume=False,
            )
            self._historical_funding_prepared = funding_prepared
        rates = historical_funding_rates_prepared(
            funding_prepared, now, timeframe_seconds=funding_seconds
        )
        if use_scores:
            # 非对冲：普通/最优筛选都保存全池分数表，白名单由策略侧按
            # 实盘同口径逐轮逐步累积演化（持仓钉住、每轮限量新增/替换）
            keep = max(8, self._historical_whitelist_cap() * 2)
            if hedge:
                scores = historical_hedge_scores(
                    frames,
                    now,
                    volume_top_n=volume_top_n,
                    funding_rates=rates,
                    mcap_top_n=mcap_top_n,
                    mcap_supplies=mcap_supplies or None,
                    prepared=prepared_views,
                    keep=keep,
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
            else:
                scores = historical_direction_scores(
                    frames,
                    now,
                    volume_top_n=volume_top_n,
                    direction=direction,
                    funding_rates=rates,
                    mcap_top_n=mcap_top_n,
                    mcap_supplies=mcap_supplies or None,
                    prepared=prepared_views,
                    keep=keep,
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
            if _pb:
                _pb("hist_full_scores")
            self._historical_universe_scores = scores
            closed_pairs = set(self._historical_universe_pending_closed or set())
            self._historical_universe_whitelist = set(
                self._evolve_historical_whitelist(scores, now, closed_pairs)
            )
            self._historical_universe_ranked = list(scores)
            self._historical_snapshot_cache[snapshot_timestamp] = scores
            if self._historical_snapshot_cache_path is not None:
                try:
                    append_snapshot(
                        self._historical_snapshot_cache_path,
                        snapshot_timestamp,
                        scores,
                    )
                except OSError as exc:
                    logger.warning(f"[HistoricalScanner] 快照缓存写入失败: {exc}")
            self._historical_universe_last_scan = now
            self._historical_universe_pending_at = None
            self._historical_universe_pending_closed = set()
            logger.info(
                f"[HistoricalScanner] {'accumulate' if accumulate else 'normal'} "
                f"snapshot={now.isoformat()} "
                f"whitelist={len(self._historical_universe_whitelist)}"
            )
            return

    def _schedule_historical_whitelist_refresh(self, current_time, closed_pair: str = "") -> None:
        _pb = getattr(self, "_perf_bump", None)
        if _pb:
            _pb("hist_refresh_sched")
        if not self._historical_scanner_enabled() or current_time is None:
            return
        timestamp = pd.Timestamp(current_time)
        timestamp = timestamp.tz_localize("UTC") if timestamp.tzinfo is None else timestamp.tz_convert("UTC")
        self._historical_universe_pending_at = timestamp + pd.Timedelta(
            seconds=self._timeframe_seconds()
        )
        if closed_pair:
            self._historical_universe_pending_closed.add(str(closed_pair))

    def _timeframe_seconds(self) -> int:
        try:
            return int(pd.Timedelta(self.timeframe).total_seconds())
        except (TypeError, ValueError):
            return 60

    def _historical_pair_allowed(self, pair: str, current_time) -> bool:
        # 对冲模式：只允许共享 active_pair（若由 HedgeGridBacktest 同步），
        # 不再对已持仓交易对自动豁免，避免白名单刷新后多币并存。
        try:
            hedge = bool(self._historical_scanner_config().get("hedge_mode"))
        except Exception:
            hedge = False
        if hedge:
            active = getattr(self, "_historical_active_pair", None)
            if active:
                return str(pair) == str(active)
            if self._historical_universe_whitelist is None:
                with self._prof("hist_universe"):
                    self._update_historical_universe(current_time)
            return pair in (self._historical_universe_whitelist or set())
        if pair in (self._historical_pinned_pairs() or []):
            return True
        try:
            if list(Trade.get_trades_proxy(pair=pair, is_open=True)):
                return True
        except Exception:
            pass
        if self._historical_universe_whitelist is None:
            with self._prof("hist_universe"):
                self._update_historical_universe(current_time)
        return pair in (self._historical_universe_whitelist or set())

    def _whitelist_last_scan_ts(self) -> float:
        """最近一次白名单扫描成功的时间戳（KV 持久化，进程重启后仍可用作计时基准）。

        只认成功标记（applied_at / completed_at）：扫描失败时锁 KV 也会写
        updated_at，不能把失败尝试当成“上次成功扫描”而阻塞后续重试。"""
        latest = 0.0
        try:
            from core.config_manager import ConfigManager
            for key in (self._whitelist_state_key(), self._whitelist_lock_key()):
                data = ConfigManager.get_bot_kv(key)
                if isinstance(data, dict):
                    for k in ("applied_at", "completed_at"):
                        try:
                            latest = max(latest, float(data.get(k) or 0))
                        except Exception:
                            pass
        except Exception:
            pass
        return latest

    def _hedge_group(self) -> str:
        """对冲组名（仅网格对冲模式非空），用于联合止盈换币协调；DCA 恒为空"""
        return ""

    def _is_hedge_switch_pending(self, pair=None) -> bool:
        """
        对冲换币挂起：后端写入 hedge_pending_switch_{group}_{pair}（单对止盈）
        或 hedge_pending_switch_{group}（组合止盈）。期间禁止在旧币上重新开仓，
        等换币扫描完成或后端显式释放后解除。
        pair 非空时同时检查该对与组级挂起；pair 为空时仅检查组级。
        """
        grp = self._hedge_group()
        if not grp or self._is_backtesting():
            # hedge_pending_switch_ 为组级键（无 bot_id），回测不读实盘挂起状态
            return False
        try:
            from core.config_manager import ConfigManager
            keys = [f"hedge_pending_switch_{grp}"]
            if pair:
                keys.append(f"hedge_pending_switch_{grp}_{pair}")
            now = _time.time()
            for key in keys:
                p = ConfigManager.get_bot_kv(key)
                if not isinstance(p, dict) or not p.get("pending"):
                    continue
                expire_at = float(p.get("expire_at") or 0.0)
                if expire_at <= 0 or now < expire_at:
                    return True
            return False
        except Exception:
            return False

    def _maybe_periodic_whitelist_scan(self) -> None:
        try:
            if self._bot_id is None or not self._dynamic_whitelist_enabled():
                return
            # 对冲模式定时换币仅由主腿(long)单边发起，避免两腿同时重复发请求；
            # 事件驱动换币（单对/组合止盈）仍由后端 HedgeRiskService 统一触发。
            if not pure_hedge_should_timed_scan(self._hedge_group(), self._is_short):
                return
            interval_h = self._dynamic_whitelist_interval_hours()
            if interval_h <= 0:
                return

            now = _time.time()
            empty_wl = not self._get_effective_whitelist()
            failed = bool(getattr(self, "_whitelist_scan_failed", False))
            full_slots = self._is_full_slots()
            effective_interval_h = pure_effective_refresh_interval(interval_h, full_slots)
            interval_s = effective_interval_h * 3600.0
            if empty_wl or failed:
                # 空白名单或上次扫描失败：按短间隔重试，不等待完整周期
                interval_s = min(interval_s, self._WHITELIST_RETRY_MIN_SECONDS)

            last = getattr(self, "_last_whitelist_scan_ts", 0.0)
            if empty_wl:
                # 空白名单视为到期：忽略上次成功时间，仅受下方 attempt 节流
                last = 0.0
                self._last_whitelist_scan_ts = 0.0
            elif not last:
                # 已有白名单则避免重启后立刻重扫
                last = self._whitelist_last_scan_ts()
                if not last:
                    last = 0.0 if not self._get_effective_whitelist() else now
                self._last_whitelist_scan_ts = last
            if now - last < interval_s:
                return

            # 最小尝试间隔节流（空白名单/失败重试也不会每个循环都打后端）
            attempt_last = float(getattr(self, "_last_whitelist_scan_attempt_ts", 0.0) or 0.0)
            if now - attempt_last < self._WHITELIST_RETRY_MIN_SECONDS:
                return

            if self._is_whitelist_scanning():
                # 有扫描进行中（通常是平仓触发）：跳过本轮，等其结束。
                # 但上一轮失败残留的过期/陈旧锁不能卡死后续重试：仅在确实没有
                # 进程内活跃扫描时清掉它，然后继续本轮重试。
                if not getattr(self, "_local_whitelist_scanning", False):
                    self._set_whitelist_scanning_lock(False)
                else:
                    return

            logger.info(
                f"{PAIR_SWITCH_TAG} 定时刷新动态白名单 | "
                f"间隔={interval_h}h"
                f"{f'→满仓降频={effective_interval_h:g}h' if full_slots else ''} | "
                f"距上次扫描 {((now - last) / 3600.0):.1f}h"
                f"{' | 空白名单立即补扫' if empty_wl else (' | 上次失败重试' if failed else '')}"
            )
            # closed_pair 传空串：不移除任何币，纯粹把最优币轮换进白名单
            self._fire_dynamic_whitelist_scan("")
        except Exception as e:
            logger.warning(f"{PAIR_SWITCH_TAG} 定时刷新白名单检查异常: {e}")

    def _get_bot_id(self):
        """从 freqtrade config 读 bot_id（优先顶层，其次 custom_params）"""
        try:
            v = (self.config or {}).get("bot_id")
            if v is not None:
                return int(v)
        except Exception:
            pass
        try:
            custom = (self.config or {}).get("custom_params", {}) or {}
            v = custom.get("bot_id")
            if v is not None:
                return int(v)
        except Exception:
            pass
        return None

    # ============================================================
    # 配置读取
    # ============================================================
    def get_runtime_config(self):
        """DCA 类型读取：优先 custom_params[side]，其次 custom_params.longConfig / shortConfig"""
        custom = (self.config or {}).get("custom_params", {}) or {}
        side_key = self._side_str  # "long" / "short"

        # 1) 优先 custom_params[side]（config_service 走 inject_mode="side" 时写入）
        if side_key in custom and custom[side_key]:
            return custom[side_key]

        # 2) 兼容：custom_params.longConfig / custom_params.shortConfig
        cfg_key = f"{side_key}Config"  # "longConfig" / "shortConfig"
        if cfg_key in custom and custom[cfg_key]:
            return custom[cfg_key]

        # 3) 兜底 ConfigManager 的 side 键（仅实盘；回测禁止读实盘 DB，
        #    避免手工构造的回测配置静默混入实盘参数）
        if self.config.get('runmode') == 'backtest':
            return {}
        try:
            from core.config_manager import ConfigManager
            return ConfigManager.get(side_key) or {}
        except Exception:
            return {}

    def _cfg(self, cfg: dict, *keys, default=None):
        cur = cfg
        for key in keys:
            if not isinstance(cur, dict):
                return default
            if key not in cur:
                return default
            cur = cur[key]
        return default if cur is None else cur

    def _roi_target(self, cfg: dict, elapsed: float):
        # 纯逻辑见模块级 pure_roi_target（与策略/后端同口径）；此处仅做配置解析后转发。
        levels = self._cfg(cfg, "tp", "roi_levels", default=[]) or []
        return pure_roi_target(levels, elapsed)

    def leverage(self, pair, current_time=None, current_rate=None, proposed_leverage=1.0, max_leverage=1.0, **kwargs):
        try:
            # 优先从子类的 runtime config 或顶层 config 读取
            cfg = self.get_runtime_config() if hasattr(self, "get_runtime_config") else {}
            ft_cfg = self.config or {}

            target = float(
                cfg.get("leverage") or
                ft_cfg.get("leverage") or
                1.0
            )

            # 模拟盘或交易所返回最大杠杆<=1时，直接信任前端目标杠杆
            if ft_cfg.get("dry_run", False) or max_leverage <= 1.0:
                actual = target
            else:
                actual = min(target, max_leverage)

            return actual
        except Exception:
            return 1.0

    def _available_stake(self):
        try:
            free = self.wallets.get_free("USDT")
            if free is None:
                return 0.0
            return float(free)
        except Exception:
            return 0.0

    def _get_direction_state(self, ttl: int = 5):
        now = _time.time()
        if _direction_cache["data"] and now - _direction_cache["ts"] < ttl:
            return _direction_cache["data"]
        try:
            # 服务间密钥：策略进程无用户登录态，带 X-Service-Token 走双通道鉴权
            import os as _os
            _svc = _os.environ.get("DCATP_SERVICE_TOKEN", "")
            _headers = {"X-Service-Token": _svc} if _svc else {}
            r = requests.get(RISK_API_URL, headers=_headers, timeout=2)
            if r.status_code == 200:
                data = r.json()
                _direction_cache["data"] = data
                _direction_cache["ts"] = now
                return data
        except Exception as e:
            logger.warning(f"获取多空失衡状态失败: {e}")
        return None

    # ============================================================
    # 动态白名单 / 多因子换币（DCA 与 GridBotBase 共用）
    # ============================================================
    @property
    def _bot_id(self):
        return self._get_bot_id()

    def _pair_switch_cfg(self) -> dict:
        """DCA 侧配置中的选币/换币配置（pair_switch 段）"""
        cfg = self.get_runtime_config() or {}
        ps = cfg.get("pair_switch")
        return ps if isinstance(ps, dict) else {}

    def _pair_switch_mode(self) -> str:
        return str(self._pair_switch_cfg().get("mode", "manual")).lower()

    def _dynamic_whitelist_enabled(self) -> bool:
        """是否启用「平仓后多因子扫描换币」。
        GridBotBase 会覆盖并额外检查 grid.dynamic_whitelist。"""
        if self._is_backtesting():
            return False
        ps = self._pair_switch_cfg()
        return (
            self._pair_switch_mode() == "scanner"
            and bool(ps.get("dynamic_whitelist", False))
        )

    def _whitelist_refresh_on_close_enabled(self) -> bool:
        if self._is_backtesting():
            return self._historical_scanner_enabled()
        return self._dynamic_whitelist_enabled()

    def _dynamic_whitelist_interval_hours(self) -> float:
        """定时刷新白名单间隔（小时）。<=0 表示关闭定时刷新（仅平仓触发），缺省 4h。
        GridBotBase 覆盖为读取 grid.dynamic_whitelist_interval_hours。"""
        try:
            v = float(self._pair_switch_cfg().get("dynamic_whitelist_interval_hours", 2.0))
        except Exception:
            v = 4.0
        return max(0.0, v)

    def _whitelist_lock_key(self) -> str:
        grp = self._hedge_group()
        if grp:
            return f"hedge_group_scan_lock_{grp}"
        return f"grid_whitelist_scan_lock_{self._bot_id}_{self._side_str}"

    def _whitelist_state_key(self) -> str:
        return f"grid_whitelist_state_{self._bot_id}_{self._side_str}"

    def _set_whitelist_scanning_lock(self, scanning: bool, closed_pair: str = "", ttl_sec: int = 240):
        now_ts = _time.time()
        self._local_whitelist_scanning = bool(scanning)
        self._local_whitelist_lock_until = (now_ts + ttl_sec) if scanning else 0.0
        if self._is_backtesting():
            # 对冲组锁键 hedge_group_scan_lock_{grp} 无 bot_id 命名空间，
            # 回测不写实盘组锁（本进程 local 标志仍生效）
            return
        try:
            from core.config_manager import ConfigManager
            ConfigManager.set_bot_kv(self._whitelist_lock_key(), {
                "scanning": bool(scanning),
                "updated_at": now_ts,
                "expire_at": (now_ts + ttl_sec) if scanning else 0.0,
                "closed_pair": closed_pair,
            })
        except Exception as e:
            logger.warning(f"{PAIR_SWITCH_TAG} 写入动态白名单锁失败: {e}")

    def _is_whitelist_scanning(self) -> bool:
        now_ts = _time.time()
        if getattr(self, "_local_whitelist_scanning", False):
            if now_ts < getattr(self, "_local_whitelist_lock_until", 0.0):
                return True
            self._local_whitelist_scanning = False

        if self._is_backtesting():
            # 回测不读实盘扫描锁 KV（hedge_group_scan_lock_ 为组级键）
            return False

        try:
            from core.config_manager import ConfigManager
            lock_info = ConfigManager.get_bot_kv(self._whitelist_lock_key())
            if isinstance(lock_info, dict) and lock_info.get("scanning"):
                expire_at = float(lock_info.get("expire_at") or 0.0)
                if expire_at <= 0 or now_ts < expire_at:
                    return True
        except Exception:
            pass
        return False

    def _pinned_pairs(self) -> list:
        """多因子手选常驻白名单（子类 GridBotBase 覆盖；基类默认空）。"""
        return []

    def _get_effective_whitelist(self) -> list:
        pinned = list(self._pinned_pairs() or [])
        try:
            from core.config_manager import ConfigManager
            # 对冲组白名单快照为实盘协调状态（键不含 bot_id）：
            # 回测跳过，避免实盘组白名单泄漏进回测决策
            grp = self._hedge_group()
            if grp and not self._is_backtesting():
                snap = ConfigManager.get_bot_kv(f"hedge_group_whitelist_{grp}")
                if isinstance(snap, dict) and isinstance(snap.get("whitelist"), list):
                    return [str(p) for p in snap["whitelist"] if p]
            # 回测不读实盘白名单 KV：grid_whitelist_state_* 属 skip-cache 键，
            # 每次调用都是 sqlite3.connect + CREATE TABLE + commit，回测热路径
            # （每根K数十个入场信号）会造成数十万次 DB 往返；实盘状态也不应泄漏进回测。
            if not self._is_backtesting():
                state = ConfigManager.get_bot_kv(self._whitelist_state_key())
                if isinstance(state, dict) and isinstance(state.get("whitelist"), list):
                    wl = [str(p) for p in state["whitelist"] if p]
                    return list(dict.fromkeys(pinned + wl)) if pinned else wl
        except Exception:
            pass
        cfg_wl = ((self.config or {}).get("exchange") or {}).get("pair_whitelist") or []
        wl = [str(p) for p in cfg_wl if p]
        return list(dict.fromkeys(pinned + wl)) if pinned else wl

    def _get_replacing_pair(self) -> str:
        if self._is_backtesting():
            return ""
        try:
            from core.config_manager import ConfigManager
            lock_info = ConfigManager.get_bot_kv(self._whitelist_lock_key())
            if isinstance(lock_info, dict) and lock_info.get("scanning"):
                expire_at = float(lock_info.get("expire_at") or 0.0)
                if expire_at <= 0 or _time.time() < expire_at:
                    return str(lock_info.get("closed_pair") or "")
        except Exception:
            pass
        return ""

    def _is_pair_in_whitelist(self, pair: str) -> bool:
        # 手选常驻白名单恒视为白名单成员（不依赖扫描/换币）
        if pair in (self._pinned_pairs() or []):
            return True
        # 扫描锁期间由门禁 1 统一拦截；扫描结束后完全以最新有效白名单为准（允许重新选中刚平仓的币）
        wl = self._get_effective_whitelist()
        if not wl:
            return not self._dynamic_whitelist_enabled()
        return pair in wl

    # 待扫描队列：扫描进行中又发生平仓时，把平仓对挂起，
    # 等当前扫描结束后串行补扫，避免并发读写 bot.pair 造成白名单丢失更新
    _PENDING_SCAN_TTL = 600   # 队列项最长保留 10 分钟，防止陈旧请求迟到触发
    _PENDING_SCAN_MAX = 5     # 队列上限，超出丢弃最旧的

    def _whitelist_pending_key(self) -> str:
        return f"grid_whitelist_pending_{self._bot_id}_{self._side_str}"

    def _read_pending_scans(self) -> list:
        try:
            from core.config_manager import ConfigManager
            data = ConfigManager.get_bot_kv(self._whitelist_pending_key())
            if isinstance(data, dict) and isinstance(data.get("items"), list):
                now_ts = _time.time()
                return [
                    it for it in data["items"]
                    if isinstance(it, dict)
                    and it.get("closed_pair")
                    and now_ts - float(it.get("enqueued_at") or 0) < self._PENDING_SCAN_TTL
                ]
        except Exception:
            pass
        return []

    def _write_pending_scans(self, items: list) -> None:
        try:
            from core.config_manager import ConfigManager
            ConfigManager.set_bot_kv(self._whitelist_pending_key(), {
                "items": items[-self._PENDING_SCAN_MAX:],
                "updated_at": _time.time(),
            })
        except Exception as e:
            logger.warning(f"{PAIR_SWITCH_TAG} 写入待扫描队列失败: {e}")

    def _enqueue_pending_scan(self, closed_pair: str) -> None:
        items = self._read_pending_scans()
        items.append({"closed_pair": closed_pair, "enqueued_at": _time.time()})
        self._write_pending_scans(items)

    def _pop_pending_scan(self):
        items = self._read_pending_scans()
        if not items:
            return None
        item = items.pop(0)
        self._write_pending_scans(items)
        return item

    def _drain_pending_whitelist_scans(self) -> None:
        """每次只补发一个待扫描请求，保证扫描始终串行执行"""
        try:
            item = self._pop_pending_scan()
            if not item:
                return
            closed_pair = str(item.get("closed_pair") or "")
            if not closed_pair:
                return
            logger.info(f"{PAIR_SWITCH_TAG} 发现待扫描交易对 {closed_pair}，开始补扫")
            self._fire_dynamic_whitelist_scan(closed_pair)
        except Exception as e:
            logger.warning(f"{PAIR_SWITCH_TAG} 处理待扫描队列异常: {e}")

    def _trigger_dynamic_whitelist_scan(self, trade, current_time=None):
        """
        动态白名单模式：平仓后先上锁阻止开仓，再触发扫描 -> 写配置 -> 生效 -> 解锁
        """
        try:
            if self._is_backtesting():
                self._schedule_historical_whitelist_refresh(
                    current_time,
                    closed_pair=getattr(trade, "pair", "") or "",
                )
                return
            if self._hedge_group():
                logger.info(
                    f"{PAIR_SWITCH_TAG} 对冲模式由定时换币与对冲止盈事件触发换币扫描，忽略普通平仓"
                )
                return
            if not self._dynamic_whitelist_enabled():
                logger.info(f"{PAIR_SWITCH_TAG} 动态白名单未启用，跳过扫描")
                return

            closed_pair = getattr(trade, "pair", "") or ""

            # ★ 已有扫描进行中：挂入待扫描队列，等当前扫描结束后补扫，
            #   避免两个扫描并发各自读 bot.pair 基线，互相覆盖造成白名单丢失更新
            if self._is_whitelist_scanning():
                self._enqueue_pending_scan(closed_pair)
                logger.info(
                    f"{PAIR_SWITCH_TAG} [{closed_pair}] 已有动态白名单扫描进行中，"
                    f"已加入待扫描队列（当前扫描完成后自动补扫）"
                )
                return

            self._fire_dynamic_whitelist_scan(closed_pair)

        except Exception as e:
            self._set_whitelist_scanning_lock(False, closed_pair=getattr(trade, "pair", ""))
            logger.exception(f"{PAIR_SWITCH_TAG} _trigger_dynamic_whitelist_scan 异常")

    def _fire_dynamic_whitelist_scan(self, closed_pair: str):
        """实际发起一次动态白名单扫描（锁 -> 后台线程调后端 -> 结束后补扫队列）

        失败不计入成功计时：_last_whitelist_scan_ts 仅在扫描成功后更新，
        失败时置 _whitelist_scan_failed，由周期检查按短间隔重试。"""
        try:
            # 记录尝试时间（节流用，不冒充成功时间）
            self._last_whitelist_scan_attempt_ts = _time.time()

            # ★ 第一步：立即上锁，阻断扫描与配置生效期间的新开仓
            self._set_whitelist_scanning_lock(True, closed_pair=closed_pair, ttl_sec=300)

            logger.info(f"{PAIR_SWITCH_TAG} ========== 触发动态白名单扫描 ==========")
            logger.info(f"{PAIR_SWITCH_TAG} bot_id={self._bot_id} | side={self._side_str} | pair={closed_pair}")

            open_trades = Trade.get_open_trades()
            existing_pairs = set(t.pair for t in open_trades if t.pair != closed_pair)
            logger.info(f"{PAIR_SWITCH_TAG} 当前持仓交易对: {list(existing_pairs)}")

            import threading

            api_base = _os.environ.get('DCATP_API_URL', 'http://localhost:9000')
            direction = 'SHORT' if self._is_short else 'LONG'
            payload = {
                'bot_id': self._bot_id,
                'side': self._side_str,
                'direction': direction,
                'exclude_pairs': list(existing_pairs),
                'closed_pair': closed_pair
            }

            logger.info(f"{PAIR_SWITCH_TAG} 调用后端 API: {api_base}/bots/{self._bot_id}/dynamic-whitelist-scan")
            logger.info(f"{PAIR_SWITCH_TAG} 请求参数: {payload}")

            def async_scan():
                try:
                    # 服务间密钥：策略进程无用户登录态，带 X-Service-Token 走双通道鉴权
                    _svc = _os.environ.get('DCATP_SERVICE_TOKEN', '')
                    _headers = {"X-Service-Token": _svc} if _svc else {}
                    response = requests.post(
                        f"{api_base}/bots/{self._bot_id}/dynamic-whitelist-scan",
                        json=payload,
                        headers=_headers,
                        timeout=240
                    )

                    if response.status_code == 200:
                        result = response.json()
                        if result.get('success'):
                            self._last_whitelist_scan_ts = _time.time()
                            self._whitelist_scan_failed = False
                            # ★ 成功也必须释放扫描锁，否则 ttl_sec=300 的残留锁会持续
                            #   拦截 confirm_trade_entry（scan_lock 门禁）直到 TTL 过期
                            self._set_whitelist_scanning_lock(False, closed_pair=closed_pair)
                            logger.info(
                                f"{PAIR_SWITCH_TAG} ✅ 动态白名单扫描并生效 | "
                                f"新币={result.get('new_pair')} | "
                                f"新白名单={result.get('new_whitelist')}"
                            )
                        else:
                            self._whitelist_scan_failed = True
                            logger.warning(f"{PAIR_SWITCH_TAG} ❌ 动态白名单扫描失败: {result.get('error')}")
                            self._set_whitelist_scanning_lock(False, closed_pair=closed_pair)
                    else:
                        self._whitelist_scan_failed = True
                        logger.warning(f"{PAIR_SWITCH_TAG} ❌ 动态白名单扫描请求失败: {response.status_code} | {response.text}")
                        self._set_whitelist_scanning_lock(False, closed_pair=closed_pair)
                except Exception as e:
                    self._whitelist_scan_failed = True
                    logger.warning(f"{PAIR_SWITCH_TAG} ❌ 动态白名单扫描异常: {e}")
                    self._set_whitelist_scanning_lock(False, closed_pair=closed_pair)
                finally:
                    # ★ 当前扫描结束（无论成败）：补扫队列中挂起的平仓对，保持串行
                    self._drain_pending_whitelist_scans()

            thread = threading.Thread(target=async_scan, daemon=True)
            thread.start()
            logger.info(f"{PAIR_SWITCH_TAG} 后台扫描线程已启动（已开启开仓门禁锁）")

        except Exception as e:
            self._set_whitelist_scanning_lock(False, closed_pair=closed_pair)
            self._whitelist_scan_failed = True
            logger.exception(f"{PAIR_SWITCH_TAG} _fire_dynamic_whitelist_scan 异常")

    # ============================================================
    # 时间止损：realized + unrealized 统一算法（多空通用）
    # ============================================================
    def _time_stop_triggered(self, trade, current_time, current_rate) -> bool:
        cfg = self.get_runtime_config()
        sl_cfg = self._cfg(cfg, "sl", default={}) or {}
        ts_cfg = sl_cfg.get("time_stop", {}) or {}

        if not bool(ts_cfg.get("enable", False)):
            return False

        try:
            hours = float(ts_cfg.get("hours", 24.0) or 24.0)
        except Exception:
            hours = 24.0
        if hours <= 0:
            return False

        try:
            threshold = float(ts_cfg.get("profit_threshold", -5.0) or -5.0)
        except Exception:
            threshold = -5.0

        mode = str(ts_cfg.get("mode", "percent")).lower()
        if mode not in ("percent", "amount"):
            mode = "percent"

        last_fill = self._get_int(trade, 'last_fill_time', 0)
        if last_fill <= 0:
            try:
                base_ts = int(trade.open_date_utc.timestamp())
            except Exception:
                base_ts = 0
            if base_ts <= 0:
                return False
            last_fill = base_ts

        now_ts = int(current_time.timestamp())
        elapsed_hours = (now_ts - last_fill) / 3600.0
        if elapsed_hours < hours:
            return False

        try:
            realized = float(getattr(trade, "realized_profit", 0) or 0)
        except Exception:
            realized = 0.0

        try:
            rate = float(current_rate or 0.0)
        except Exception:
            rate = 0.0

        if rate > 0:
            try:
                unrealized = float(trade.calc_profit(rate))
            except Exception:
                unrealized = 0.0
        else:
            unrealized = 0.0

        total_profit = realized + unrealized

        if mode == "percent":
            try:
                stake = float(trade.stake_amount or 0.0)
            except Exception:
                stake = 0.0
            if stake <= 0:
                return False
            profit_ratio = total_profit / stake
            triggered = profit_ratio < (threshold / 100.0)
            profit_display = f"{profit_ratio * 100:.2f}%"
            threshold_display = f"{threshold}%"
        else:
            triggered = total_profit < threshold
            profit_display = f"{total_profit:.2f} USDT"
            threshold_display = f"{threshold} USDT"

        if triggered:
            if trade.id not in self._stop_loss_logged:
                self._stop_loss_logged.add(trade.id)
                logger.info(
                    f"[STRATEGY] [SL] [{trade.pair}] {RED}触发时间止损{RESET} "
                    f"未成交时长={elapsed_hours:.2f}h (阈值={hours}h), "
                    f"累计收益={profit_display} (阈值<{threshold_display}), "
                    f"当前价={rate:.4f} {RESET}"
                )
                self._record_chart_marker(
                    event_type="time_stop",
                    pair=trade.pair,
                    trade_id=trade.id,
                    side=self._side_str,        # ★
                    price=rate,
                    amount=abs(float(trade.amount or 0)),
                    current_time=current_time,
                    message=f"时间止损 {elapsed_hours:.1f}h",
                    candle_time=self._index_candle_key(current_time)
                )
            return True
        return False

    # ============================================================
    # 图表标记
    # ============================================================
    def _record_chart_marker(self, *, event_type, pair, trade_id, side,
                             price, amount, current_time, message, candle_time=None):
        if self.config.get('runmode') == 'backtest':
            return
        if current_time is None or price is None:
            return
        try:
            price = float(price)
            amount = float(amount)
        except Exception:
            return

        record_event(
            strategy=self.__class__.__name__,
            pair=pair,
            trade_id=trade_id,
            event_type=event_type,
            side=side,
            price=price,
            amount=amount,
            message=message,
            current_time=current_time,
            candle_time=candle_time,
            bot_id=self._get_bot_id(),
        )

    # ============================================================
    # order_filled：方向相关全部走 _entry_order_side / _exit_order_side
    # ============================================================
    def order_filled(self, pair, trade, order, current_time, **kwargs):
        entry_price = float(order.average or trade.open_rate)

        reason = str(
            getattr(order, "ft_order_reason", None)
            or getattr(order, "ft_order_tag", None)
            or ""
        ).lower()

        candle_ts = self._index_candle_key(current_time)

        # 订单成交确认：按 tag 匹配 pending 并落库目标状态（失败/未匹配时由
        # adjust_trade_position 的对账兜底清理，不会把未成交动作写进状态）
        try:
            self._confirm_pending_from_order(trade, reason, order)
        except Exception as e:
            logger.warning(f"[{pair}] DCA pending 成交确认失败: {e}")

        try:
            self._set(trade, 'last_fill_time', self._safe_int(current_time.timestamp()))
        except Exception as e:
            logger.warning(f"[{pair}] 记录 last_fill_time 失败: {e}")

        side_text = self._side_str  # ★ 统一方向文本
        record_base_marker = not self.__class__.__name__.startswith("GridBot")
        is_manual_entry = reason.startswith("force_entry") or reason.startswith("forceenter")
        is_manual_exit = reason.startswith("force_exit") or reason.startswith("forceexit")

        if record_base_marker and order.ft_order_side == self._entry_order_side:
            # ---- 开仓 / 加仓 方向成交 ----
            if is_manual_entry:
                successful_entries = int(getattr(trade, "nr_of_successful_entries", 1) or 1)
                is_existing_trade = (
                    self._get_bool(trade, "initialized", False)
                    or successful_entries > 1
                )
                self._record_chart_marker(
                    event_type="manual_add" if is_existing_trade else "manual_entry",
                    pair=pair, trade_id=trade.id,
                    side=side_text, price=entry_price, amount=order.amount,
                    current_time=current_time,
                    message="手动加仓" if is_existing_trade else "手动开仓",
                    candle_time=candle_ts
                )
            elif reason.startswith("trend_add"):
                self._record_chart_marker(
                    event_type="trend_add", pair=pair, trade_id=trade.id,
                    side=side_text, price=entry_price, amount=order.amount,
                    current_time=current_time, message="趋势加仓",
                    candle_time=candle_ts
                )
            elif reason.startswith("grid_add"):
                self._record_chart_marker(
                    event_type="grid_add", pair=pair, trade_id=trade.id,
                    side=side_text, price=entry_price, amount=order.amount,
                    current_time=current_time, message="网格加仓",
                    candle_time=candle_ts
                )
            elif reason.startswith("dca"):
                self._record_chart_marker(
                    event_type="dca", pair=pair, trade_id=trade.id,
                    side=side_text, price=entry_price, amount=order.amount,
                    current_time=current_time, message="DCA加仓",
                    candle_time=candle_ts
                )

        elif record_base_marker and order.ft_order_side == self._exit_order_side:
            # ---- 减仓 / 止盈 方向成交 ----
            if is_manual_exit:
                trade_amount = float(getattr(trade, "amount", 0) or 0)
                is_full_exit = trade_amount > 0 and float(order.amount or 0) >= trade_amount * 0.99
                self._record_chart_marker(
                    event_type="manual_exit" if is_full_exit else "manual_reduce",
                    pair=pair, trade_id=trade.id,
                    side=side_text, price=entry_price, amount=order.amount,
                    current_time=current_time,
                    message="手动平仓" if is_full_exit else "手动减仓",
                    candle_time=candle_ts
                )
            elif reason == "kdj_reduce_by_trend_added":
                self._record_chart_marker(
                    event_type="kdj_reduce", pair=pair, trade_id=trade.id,
                    side=side_text, price=entry_price, amount=order.amount,
                    current_time=current_time, message="KDJ减仓",
                    candle_time=candle_ts
                )
            elif reason.startswith("tp_afterDCA"):
                self._record_chart_marker(
                    event_type="tp", pair=pair, trade_id=trade.id,
                    side=side_text, price=entry_price, amount=order.amount,
                    current_time=current_time, message="DCA止盈",
                    candle_time=candle_ts
                )
            elif reason.startswith("tp_"):
                self._record_chart_marker(
                    event_type="tp", pair=pair, trade_id=trade.id,
                    side=side_text, price=entry_price, amount=order.amount,
                    current_time=current_time, message="普通止盈",
                    candle_time=candle_ts
                )
            elif reason.startswith("grid_sell"):
                self._record_chart_marker(
                    event_type="grid_sell", pair=pair, trade_id=trade.id,
                    side=side_text, price=entry_price, amount=order.amount,
                    current_time=current_time, message="网格减仓",
                    candle_time=candle_ts
                )

        # ★ 动态白名单换币：退出侧成交且确认仓位已 flat 时触发扫描（部分减仓不触发）
        # GridBotBase 有自己的触发时机（record_base_marker=False 时跳过，避免重复扫描）
        if (
            record_base_marker
            and order.ft_order_side == self._exit_order_side
            and self._whitelist_refresh_on_close_enabled()
        ):
            try:
                remaining_qty = abs(float(getattr(trade, "amount", 0) or 0))
                trade_open = bool(getattr(trade, "is_open", True))
                if (not trade_open) or remaining_qty <= 1e-8:
                    self._trigger_dynamic_whitelist_scan(trade, current_time=current_time)
            except Exception as e:
                logger.warning(f"[{pair}] 动态白名单 flat 检测失败: {e}")

        # =========================
        # 初始化（一次）
        # =========================
        if self._get_bool(trade, "initialized", False):
            return

        cfg = self.get_runtime_config()
        grid_cfg = self._cfg(cfg, "grid", default={})

        upper_pct = self._cfg_float(grid_cfg, "init_upper",
                                    self._cfg_float(grid_cfg, "grid_upper", 2.0))
        lower_pct = self._cfg_float(grid_cfg, "init_lower",
                                    self._cfg_float(grid_cfg, "grid_lower", -2.0))

        flags = {
            'dca_count': 0,
            'tp_count': 0,
            'dca_done': False,
            'last_dca_candle': None,
            'last_dca_time': None,
            'need_rebuy': False,
            'last_tp_time': None,
            'trend_level': 0,
            'last_trend_candle': None,
            'reset_needed': False,
            'grid_anchor_price': 0.0,
            'grid_w': 0,
        }
        for k, v in flags.items():
            self._set(trade, k, v)

        entry_price = float(getattr(order, "average", None) or trade.open_rate or 0)

        # ★ 做多：上沿=止盈、下沿=加仓
        # ★ 做空：上沿=加仓、下沿=止盈
        # 这里 grid_upper / grid_lower 只是记两个价位，具体谁加谁减在 grid_single 里按方向分
        self._set(trade, "grid_upper", entry_price * (1 + upper_pct / 100))
        self._set(trade, "grid_lower", entry_price * (1 + lower_pct / 100))

        self._set(trade, "grid_count", 0)
        self._set(trade, "grid_added_total_usdt", 0.0)
        self._set(trade, "grid_added_total_qty", 0.0)
        self._set(trade, "grid_reduced_total_usdt", 0.0)
        self._set(trade, "initialized", True)

    # ============================================================
    # 序列化辅助
    # ============================================================
    def _serial(self, v):
        if v is None:
            return None
        if isinstance(v, (pd.Timestamp, Timestamp, datetime)):
            return int(pd.Timestamp(v).timestamp())
        try:
            import numpy as np
            if isinstance(v, (np.floating, np.integer)):
                return float(v)
            if isinstance(v, np.bool_):
                return bool(v)
        except ImportError:
            pass
        if isinstance(v, bool):
            return bool(v)
        if isinstance(v, (int, float)):
            return v
        if isinstance(v, str):
            s = v.strip()
            if s.lower() in ("", "null", "none", "nan", "na", "n/a"):
                return None
            try:
                f = float(s)
                if f.is_integer():
                    return int(f)
                return f
            except ValueError:
                return s
        return str(v)

    # ============================================================
    # 指标
    # ============================================================
    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        if self._is_backtesting() and "date" in dataframe and len(dataframe) > 0:
            try:
                self._bt_last_candle_time = dataframe["date"].iloc[-1]
            except Exception:
                pass
        cfg = self.get_runtime_config()
        indicator_cfg = self._cfg(cfg, "indicator", default={}) or {}

        rsi_cfg  = self._cfg(indicator_cfg, "rsi",  default={}) or {}
        bb_cfg   = self._cfg(indicator_cfg, "bb",   default={}) or {}
        macd_cfg = self._cfg(indicator_cfg, "macd", default={}) or {}
        kdj_cfg  = self._cfg(indicator_cfg, "kdj",  default={}) or {}
        ema_cfg  = self._cfg(indicator_cfg, "ema",  default={}) or {}

        rsi_period = self._cfg_int(rsi_cfg, "period", 14)
        bb_period  = self._cfg_int(bb_cfg, "period", 20)
        bb_std     = float(bb_cfg.get("std", 2))

        upper, mid, lower = ta.BBANDS(
            dataframe['close'],
            timeperiod=bb_period, nbdevup=bb_std, nbdevdn=bb_std
        )
        dataframe['bb_upperband'] = upper
        dataframe['bb_midband']   = mid
        dataframe['bb_lowerband'] = lower
        dataframe['rsi'] = ta.RSI(dataframe['close'], timeperiod=rsi_period)

        vol_sma20 = ta.SMA(dataframe['volume'], timeperiod=20)
        dataframe['vol_sma20'] = vol_sma20
        dataframe['vol_ratio'] = dataframe['volume'] / vol_sma20
        dataframe['ret_3'] = (dataframe['close'] / dataframe['close'].shift(3) - 1.0)

        if not dataframe.empty:
            macd, macdsignal, macdhist = ta.MACD(
                dataframe['close'],
                fastperiod=self._cfg_int(macd_cfg, "fast", 12),
                slowperiod=self._cfg_int(macd_cfg, "slow", 26),
                signalperiod=self._cfg_int(macd_cfg, "signal", 9)
            )

            k, d = ta.STOCH(
                dataframe['high'], dataframe['low'], dataframe['close'],
                fastk_period=self._cfg_int(kdj_cfg, "fastk", 5),
                slowk_period=self._cfg_int(kdj_cfg, "slowk", 3),
                slowd_period=self._cfg_int(kdj_cfg, "slowd", 3)
            )
            j = 3 * k - 2 * d

            ema_fast = self._cfg_int(ema_cfg, "fast", 9)
            ema_mid  = self._cfg_int(ema_cfg, "mid", 21)
            ema_slow = self._cfg_int(ema_cfg, "slow", 99)

            series_map = {
                'macd_tf':    macd,
                'macdsig_tf': macdsignal,
                'macdhist_tf': macdhist,
                'k_tf': k, 'd_tf': d, 'j_tf': j,
                f'ema{ema_fast}_tf': ta.EMA(dataframe['close'], timeperiod=ema_fast),
                f'ema{ema_mid}_tf':  ta.EMA(dataframe['close'], timeperiod=ema_mid),
                f'ema{ema_slow}_tf': ta.EMA(dataframe['close'], timeperiod=ema_slow),
            }
            for name, series in series_map.items():
                dataframe[name] = pd.Series(series, index=dataframe.index)

        htf_tf = self._get_htf_timeframe()
        try:
            informative_df = self.dp.get_pair_dataframe(
                pair=metadata['pair'],
                timeframe=htf_tf
            )
            htf_columns = (
                f'ema_fast_{htf_tf}',
                f'ema_mid_{htf_tf}',
                f'ema_slow_{htf_tf}',
            )
            if informative_df is not None and not informative_df.empty:
                if not all(col in dataframe.columns for col in htf_columns):
                    partial = [col for col in htf_columns if col in dataframe.columns]
                    if partial:
                        dataframe = dataframe.drop(columns=partial)
                    informative_df = self._calc_htf_ema(informative_df)
                    dataframe = merge_informative_pair(
                        dataframe,
                        informative_df,
                        self.timeframe,
                        htf_tf,
                        ffill=True
                    )
            else:
                logger.warning(
                    f"[{metadata['pair']}] HTF {htf_tf} 数据为空，跳过合并"
                )
        except Exception as e:
            logger.error(f"[{metadata['pair']}] HTF {htf_tf} 合并失败: {e}")

        return dataframe

    # ============================================================
    # 入场信号：核心方向分支
    # ============================================================
    def populate_entry_trend(self, dataframe, metadata):
        cfg = self.get_runtime_config()
        entry_cfg = self._cfg(cfg, "entry", default={}) or {}

        # ★ 立即开仓（仅多因子模式）：跳过 RSI/MACD/BB 信号，选中即进场
        if (
            self._pair_switch_mode() == "scanner"
            and bool(entry_cfg.get("immediate", False))
        ):
            col = "enter_short" if self._is_short else "enter_long"
            dataframe[col] = 1
            dataframe["enter_tag"] = "immediate_entry"
            return dataframe

        rsi_cfg  = self._cfg(entry_cfg, "rsi",  default={}) or {}
        bb_cfg   = self._cfg(entry_cfg, "bb",   default={}) or {}
        macd_cfg = self._cfg(entry_cfg, "macd", default={}) or {}

        rsi_enable  = bool(rsi_cfg.get("enable", True))
        bb_enable   = bool(bb_cfg.get("enable", True))
        macd_enable = bool(macd_cfg.get("enable", True))

        # ★ 默认阈值按方向分：多 35 / 空 65
        default_rsi = 65 if self._is_short else 35
        rsi_value = float(rsi_cfg.get("value", default_rsi) or default_rsi)

        is_short = self._is_short
        cond_map = {}

        if bb_enable:
            cond_map["BB"] = (dataframe['close'] > dataframe['bb_upperband']) if is_short \
                             else (dataframe['close'] < dataframe['bb_lowerband'])
        if rsi_enable:
            cond_map["RSI"] = (dataframe['rsi'] > rsi_value) if is_short \
                              else (dataframe['rsi'] < rsi_value)
        if macd_enable:
            cond_map["MACD"] = (dataframe['macd_tf'] < dataframe['macdsig_tf']) if is_short \
                               else (dataframe['macd_tf'] > dataframe['macdsig_tf'])

        condition_mode = str(entry_cfg.get("condition", "and")).lower()

        if cond_map:
            if condition_mode == "or":
                cond = None
                for c in cond_map.values():
                    cond = c if cond is None else (cond | c)
            else:
                cond = None
                for c in cond_map.values():
                    cond = c if cond is None else (cond & c)
        else:
            cond = pd.Series(False, index=dataframe.index)

        names = list(cond_map.keys())
        tag_matrix = np.column_stack([
            c.values.astype(bool) for c in cond_map.values()
        ]) if cond_map else np.zeros((len(dataframe), 0), dtype=bool)

        enter_tags = [
            "_".join([names[i] for i, v in enumerate(row) if v]) or "NONE"
            for row in tag_matrix
        ]
        tag_prefix = "AND" if condition_mode == "and" else "OR"
        enter_tags = [
            f"{tag_prefix}_{t}" if t != "NONE" else "NONE" for t in enter_tags
        ]
        enter_tags = pd.Series(enter_tags, index=dataframe.index)

        # ★ 写 enter_long / enter_short
        col = "enter_short" if is_short else "enter_long"
        dataframe[col] = cond.astype(int)
        dataframe.loc[cond, "enter_tag"] = enter_tags[cond]

        return dataframe

    def confirm_trade_entry(self, pair, order_type, amount, rate, time_in_force,
                            current_time, entry_tag, side, **kwargs):
        if self._is_backtesting() and self._historical_scanner_enabled():
            with self._prof("hist_pair_allowed"):
                _hist_allowed = self._historical_pair_allowed(pair, current_time)
            if not _hist_allowed:
                return False

        # ★ 门禁 1：动态白名单扫描/生效期间，或对冲联合止盈挂起期间，禁止新开仓
        if not self._is_backtesting() and self._dynamic_whitelist_enabled() and (
            self._is_whitelist_scanning()
            or self._is_hedge_switch_pending(pair)
        ):
            self._hot_log_once(
                ("confirm_scan_lock", pair),
                f"[{pair}] 动态白名单扫描/生效中或对冲换币挂起，暂缓新开仓",
            )
            return False

        # ★ 门禁 2：开仓前校验交易对是否在最新有效白名单内
        if not self._is_backtesting() and self._dynamic_whitelist_enabled() and not self._is_pair_in_whitelist(pair):
            self._hot_log_once(
                ("confirm_not_in_whitelist", pair),
                f"[{pair}] 不在当前有效白名单 {self._get_effective_whitelist()} 中，拒绝开仓",
            )
            return False
        self._hot_log_reset(("confirm_scan_lock", pair))
        self._hot_log_reset(("confirm_not_in_whitelist", pair))

        entry_tag_str = str(entry_tag or "").lower()
        is_manual = (
            entry_tag_str.startswith("force_entry")
            or entry_tag_str in ("manual", "manual_entry")
        )

        if not is_manual:
            # Pump 保护
            try:
                cfg = self.get_runtime_config()
                entry_cfg = self._cfg(cfg, "entry", default={}) or {}
                pump_cfg = entry_cfg.get("pump_protect", {}) or {}
                if bool(pump_cfg.get("enable", False)):
                    df, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
                    if df is not None and not df.empty:
                        last = df.iloc[-1]
                        if self._pump_protect_blocks(pair, last):
                            return False
            except Exception as e:
                logger.warning(f"[{pair}] Pump 保护检测失败: {e}")

            # HTF 趋势
            try:
                cfg = self.get_runtime_config()
                htf_cfg = self._cfg(cfg, "htf_trend_filter", default={}) or {}
                if bool(htf_cfg.get("enable", False)) and bool(htf_cfg.get("protect_entry", False)):
                    df, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
                    if df is not None and not df.empty:
                        last = df.iloc[-1]
                        if self._htf_trend_blocks(trade=None, last=last, htf_cfg=htf_cfg):
                            return False
            except Exception as e:
                logger.warning(f"[{pair}] HTF 趋势过滤检测失败: {e}")

            # ★ 失衡闸门：按方向读 key。
            #   回测跳过：该闸门统计跨 bot 实盘持仓差（后端风控 API），
            #   回测进程无法等价模拟，读实盘状态会导致结果不可复现。
            if self._is_short:
                imbalance_enable = self.config.get("imbalance_short_enable", False)
                imbalance_count  = self.config.get("imbalance_short_count", 2)
                dir_cn = "空"
            else:
                imbalance_enable = self.config.get("imbalance_long_enable", False)
                imbalance_count  = self.config.get("imbalance_long_count", 2)
                dir_cn = "多"

            if imbalance_enable and not self._is_backtesting():
                state = self._get_direction_state()
                if state:
                    long_count  = int(state.get("long_count", 0) or 0)
                    short_count = int(state.get("short_count", 0) or 0)
                    diff = (short_count - long_count) if self._is_short \
                           else (long_count - short_count)

                    if diff >= imbalance_count:
                        self._hot_log_once(
                            ("confirm_imbalance", pair),
                            f"[{pair}] {YELLOW}持仓差超限，暂停开{dir_cn}{RESET} "
                            f"(多={long_count}, 空={short_count}, "
                            f"差={diff}, 上限={imbalance_count})",
                        )
                        return False

        try:
            lev = float(self.leverage(pair) or 1.0)
        except Exception:
            lev = 1.0
        try:
            notional = float(amount) * float(rate)
        except Exception:
            notional = 0.0
        try:
            stake_amount = notional / lev
        except Exception:
            stake_amount = 0.0

        rsi_value = None
        try:
            df, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
            if df is not None and not df.empty:
                last = df.iloc[-1]
                rsi_value = float(last.get("rsi")) if last.get("rsi") is not None else None
        except Exception as e:
            logger.warning(f"[{pair}] confirm_trade_entry 读取指标失败: {e}")

        logger.info(
            f"[STRATEGY] [SIGNAL] [{pair}] {GREEN} 开仓信号触发 {RESET}"
            f"entry_tag={entry_tag} 当前价={rate:.4f} "
            f"保证金={stake_amount:.4f} USDT RSI={rsi_value} is_manual={is_manual}"
        )

        if not is_manual:
            candle_ts = self._index_candle_key(current_time)
            if candle_ts is not None:
                self._record_chart_marker(
                    event_type="signal", pair=pair, trade_id=0,
                    side=self._side_str, price=rate, amount=stake_amount,
                    current_time=current_time,
                    message=f"入场信号 {entry_tag}",
                    candle_time=candle_ts
                )

        return True

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        # ★ 多空分别写不同列，互不干扰
        if self._is_short:
            dataframe['exit_short'] = 0
        else:
            dataframe['exit_long'] = 0
        return dataframe

    # ============================================================
    # 通用读写辅助
    # ============================================================
    def _clean_val(self, v):
        if v is None:
            return None
        if isinstance(v, str):
            s = v.strip()
            if not s or s.lower() in ("null", "none", "nan", "na", "n/a"):
                return None
            # ★ 新增：自动尝试解析 JSON 字符串
            if (s.startswith("[") and s.endswith("]")) or (s.startswith("{") and s.endswith("}")):
                try:
                    return json.loads(s)
                except Exception:
                    pass
            return s
        try:
            import numpy as np
            if isinstance(v, (np.floating, np.integer)):
                return float(v)
            if isinstance(v, np.bool_):
                return bool(v)
        except ImportError:
            pass
        if isinstance(v, (int, float, bool)):
            return v
        return str(v)

    def _get(self, trade, key, default=None):
        if self._is_backtesting():
            cache = getattr(self, "_bt_custom_cache", None)
            if cache is None:
                cache = self._bt_custom_cache = {}
            trade_cache = cache.get(trade.id)
            if trade_cache is not None and key in trade_cache:
                val = trade_cache[key]
                return default if val is None else val
            try:
                raw = trade.get_custom_data(key)
            except Exception:
                logger.error(f"_get 失败 key={key}\n{traceback.format_exc()}")
                raw = None
            val = self._clean_val(raw)
            if trade_cache is None:
                trade_cache = cache[trade.id] = {}
            trade_cache[key] = val
            return default if val is None else val
        try:
            raw = trade.get_custom_data(key)
        except Exception:
            logger.error(f"_get 失败 key={key}\n{traceback.format_exc()}")
            raw = None
        val = self._clean_val(raw)
        return default if val is None else val

    def _get_float(self, trade, key, default=0.0):
        v = self._get(trade, key, None)
        if v is None:
            return default
        if isinstance(v, bool):
            return 1.0 if v else 0.0
        try:
            f = float(v)
            if not (float('-inf') < f < float('inf')) or pd.isna(f):
                return default
            return f
        except Exception:
            return default

    def _get_int(self, trade, key, default=0):
        value = self._get(trade, key, default)
        if value is None:
            return default
        try:
            f = float(value)
            if pd.isna(f) or not (float('-inf') < f < float('inf')):
                return default
            return int(f)
        except (TypeError, ValueError):
            return default

    def _cfg_int(self, cfg, key, default):
        v = cfg.get(key, default)
        if isinstance(v, bool):
            return int(v)
        try:
            return int(float(v))
        except Exception:
            return default

    def _cfg_float(self, cfg, key, default):
        v = cfg.get(key, default)
        if isinstance(v, bool):
            return 1.0 if v else 0.0
        try:
            f = float(v)
            if not (float('-inf') < f < float('inf')) or pd.isna(f):
                return default
            return f
        except Exception:
            return default

    def _safe_int(self, value, default=0):
        if value is None:
            return default
        try:
            f = float(value)
            if pd.isna(f) or not (float('-inf') < f < float('inf')):
                return default
            return int(f)
        except (TypeError, ValueError):
            return default

    def _index_candle_key(self, value):
        if value is None:
            return None
        try:
            ts = pd.Timestamp(value)
        except Exception:
            try:
                ts = pd.Timestamp(float(value), unit='s')
            except Exception:
                return None
        if ts.tzinfo is None:
            ts = ts.tz_localize('UTC')
        else:
            ts = ts.tz_convert('UTC')
        try:
            ts = ts.floor('min')
        except Exception:
            pass
        try:
            return int(ts.timestamp())
        except Exception:
            return None

    def _get_bool(self, trade, key, default=False):
        v = self._get(trade, key, None)
        if v is None:
            return default
        if isinstance(v, bool):
            return v
        if isinstance(v, (int, float)):
            return bool(v)
        s = str(v).strip().lower()
        if s in ("1", "true", "t", "yes", "y"):
            return True
        if s in ("0", "false", "f", "no", "n"):
            return False
        try:
            return bool(float(s))
        except Exception:
            return default

    def _set(self, trade, key, value):
        if key == "grid_positions":
            pos_cache = getattr(self, "_grid_positions_cache", None)
            if pos_cache is not None:
                pos_cache.pop(trade.id, None)
        value = self._serial(value)
        old = self._get(trade, key, None)
        if isinstance(value, float) and isinstance(old, float):
            if abs(value - old) < 1e-8:
                return
        if old == value:
            return
        if key in ('grid_anchor_price', 'grid_upper', 'grid_lower'):
            try:
                value = float(value)
            except (TypeError, ValueError):
                logger.error(f"_set 价格转换失败 key={key} value={value!r}")
                return
        try:
            trade.set_custom_data(key, value)
            if self._is_backtesting():
                cache = getattr(self, "_bt_custom_cache", None)
                if cache is None:
                    cache = self._bt_custom_cache = {}
                cache.setdefault(trade.id, {})[key] = self._clean_val(value)
        except Exception:
            logger.error(
                f"_set 失败 key={key} value={value!r} type={type(value).__name__}\n"
                f"{traceback.format_exc()}"
            )

    # ============================================================
    # DCA/TP 状态与订单原子化：pending 机制
    # - 下单前只记录 pending（含目标状态 changes 与下单前数量 prev_amount），
    #   不直接推进 trade 状态；
    # - order_filled 确认成交（tag 匹配）后才把 changes 写入 trade custom_data；
    # - 无在途订单且持仓数量未变化（拒单/撤单/进程中断）时丢弃 pending 回滚，
    #   状态保持下单前值，并加短退避避免高频重复拒单。
    # ============================================================
    _DCA_PENDING_KEY = "dca_pending_action"
    _DCA_RETRY_AFTER_KEY = "dca_action_retry_after"
    _DCA_RETRY_BACKOFF_SECONDS = 30.0

    def _load_pending_action(self, trade):
        raw = self._get(trade, self._DCA_PENDING_KEY, None)
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str):
            try:
                data = json.loads(raw)
                return data if isinstance(data, dict) else None
            except Exception:
                return None
        return None

    def _queue_pending_action(self, trade, action: str, tag: str, changes: dict, current_time=None):
        clean_changes = {
            str(k): self._serial(v) for k, v in (changes or {}).items()
        }
        try:
            prev_amount = float(getattr(trade, "amount", 0) or 0)
        except Exception:
            prev_amount = 0.0
        try:
            created_at = float(current_time.timestamp()) if current_time is not None else _time.time()
        except Exception:
            created_at = _time.time()
        pending = {
            "action": str(action),
            "tag": str(tag),
            "changes": clean_changes,
            "prev_amount": prev_amount,
            "created_at": created_at,
        }
        try:
            raw = json.dumps(pending, ensure_ascii=False, allow_nan=False)
        except Exception:
            logger.exception(f"[{trade.pair}] 序列化 DCA pending 失败，降级为空 changes")
            pending["changes"] = {}
            raw = json.dumps(pending, ensure_ascii=False, allow_nan=True)
        self._set(trade, self._DCA_PENDING_KEY, raw)
        logger.info(
            f"[{trade.pair}] DCA pending 已记录 action={action} tag={tag} "
            f"changes={sorted(clean_changes.keys())} prev_amount={prev_amount}"
        )

    def _apply_pending_action(self, trade, source: str = ""):
        pending = self._load_pending_action(trade)
        if not pending:
            return False
        changes = pending.get("changes") or {}
        if isinstance(changes, dict):
            for key, value in changes.items():
                self._set(trade, key, value)
        self._set(trade, self._DCA_PENDING_KEY, None)
        logger.info(
            f"[{trade.pair}] DCA 状态确认（{source or 'confirm'}）action={pending.get('action')} "
            f"tag={pending.get('tag')} changes={sorted(changes.keys()) if isinstance(changes, dict) else []}"
        )
        return True

    def _discard_pending_action(self, trade, reason: str = "", failed: bool = False, current_time=None):
        pending = self._load_pending_action(trade)
        if not pending:
            return False
        self._set(trade, self._DCA_PENDING_KEY, None)
        if failed:
            try:
                ts = float(current_time.timestamp()) if current_time is not None else _time.time()
            except Exception:
                ts = _time.time()
            self._set(trade, self._DCA_RETRY_AFTER_KEY, ts + self._DCA_RETRY_BACKOFF_SECONDS)
            logger.warning(
                f"[{trade.pair}] DCA 下单未成交，回滚状态并退避 "
                f"{self._DCA_RETRY_BACKOFF_SECONDS:.0f}s action={pending.get('action')} "
                f"tag={pending.get('tag')} reason={reason}"
            )
        else:
            logger.info(
                f"[{trade.pair}] DCA pending 已清理 action={pending.get('action')} "
                f"tag={pending.get('tag')} reason={reason}"
            )
        return True

    def _confirm_pending_from_order(self, trade, reason: str, order=None) -> bool:
        pending = self._load_pending_action(trade)
        if not pending:
            return False
        status = str(getattr(order, "status", "") or "").strip().lower()
        if status and status not in ("closed", "filled"):
            return False
        tag = str(pending.get("tag") or "").strip().lower()
        reason_l = str(reason or "").strip().lower()
        order_tag = str(getattr(order, "ft_order_tag", "") or "").strip().lower()
        candidates = [reason_l]
        if order_tag and order_tag not in candidates:
            candidates.append(order_tag)
        for cand in candidates:
            if tag and cand and (cand == tag or cand.startswith(tag)):
                return self._apply_pending_action(trade, source=f"order_filled:{cand}")
        return False

    def _reconcile_pending_action(self, trade, current_time, current_rate=None) -> bool:
        """无在途订单时对账 pending：数量变化→补确认；数量未变→回滚并退避。

        返回 True 表示本轮应跳过新动作（pending 仍在途或刚补确认）。
        """
        pending = self._load_pending_action(trade)
        if not pending:
            return False
        if getattr(trade, "has_open_orders", False):
            return True
        try:
            cur_amount = float(getattr(trade, "amount", 0) or 0)
        except Exception:
            cur_amount = 0.0
        try:
            prev_amount = float(pending.get("prev_amount", cur_amount))
        except Exception:
            prev_amount = cur_amount
        tol = max(1e-12, abs(prev_amount) * 1e-9)
        if abs(cur_amount - prev_amount) > tol:
            self._apply_pending_action(trade, source="amount-reconcile")
            return True
        self._discard_pending_action(
            trade,
            reason="no open orders and position amount unchanged",
            failed=True,
            current_time=current_time,
        )
        return False

    def _get_candle_ts(self, obj):
        candle_key = None
        if isinstance(obj, pd.DataFrame):
            if 'date' in obj.columns:
                candle_key = self._index_candle_key(obj['date'].iloc[-1])
            if candle_key in (None, 0):
                candle_key = self._index_candle_key(obj.index[-1])
        elif isinstance(obj, pd.Series):
            if 'date' in obj.index:
                candle_key = self._index_candle_key(obj.get('date'))
            if candle_key in (None, 0):
                candle_key = self._index_candle_key(obj.name)
        else:
            return None
        if candle_key in (None, 0):
            return None
        return candle_key

    def _collateral_total(self) -> float:
        try:
            return float(self.wallets.get_total('USDT'))
        except Exception:
            return 0.0

    def _pair_position_exceeded(self, trade, current_rate=None) -> bool:
        cfg = self.get_runtime_config()
        pm_cfg = self._cfg(cfg, "pair_max_position", default={}) or {}
        if not bool(pm_cfg.get("enable", False)):
            return False
        try:
            limit_percent = float(pm_cfg.get("percent", 30) or 30)
        except Exception:
            limit_percent = 30.0
        if limit_percent <= 0:
            return False

        collateral = self._collateral_total()
        if collateral <= 0:
            return False

        try:
            qty = abs(float(trade.amount or 0.0))
        except Exception:
            qty = 0.0

        if current_rate and float(current_rate) > 0:
            eval_price = float(current_rate)
        else:
            try:
                eval_price = float(trade.open_rate or 0.0)
            except Exception:
                eval_price = 0.0

        try:
            lev = float(self.leverage(trade.pair) or 1.0)
        except Exception:
            lev = 1.0
        if lev <= 0:
            lev = 1.0

        margin = (qty * eval_price) / lev if eval_price > 0 else 0.0
        used_percent = margin / collateral * 100.0

        if used_percent >= limit_percent:
            if trade.id not in self._pair_limit_logged:
                self._pair_limit_logged.add(trade.id)
                logger.info(
                    f"[{trade.pair}] {YELLOW}单交易对持仓超限 "
                    f"保证金={margin:.2f}, 总资金={collateral:.2f}, "
                    f"占比={used_percent:.2f}% >= 上限={limit_percent:.2f}%{RESET}"
                )
            return True
        self._pair_limit_logged.discard(trade.id)
        return False

    def _htf_trend_blocks(self, trade, last, htf_cfg=None) -> bool:
        if htf_cfg is None:
            cfg = self.get_runtime_config()
            htf_cfg = self._cfg(cfg, "htf_trend_filter", default={}) or {}

        if not bool(htf_cfg.get("enable", False)):
            return False

        htf_tf = str(htf_cfg.get("timeframe", "4h")).lower()
        if htf_tf not in ("4h", "12h", "1d"):
            htf_tf = "4h"

        try:
            ema_f = float(last.get(f'ema_fast_{htf_tf}'))
            ema_m = float(last.get(f'ema_mid_{htf_tf}'))
            ema_s = float(last.get(f'ema_slow_{htf_tf}'))
        except Exception:
            return False

        if pd.isna(ema_f) or pd.isna(ema_m) or pd.isna(ema_s):
            return False

        # ★ 方向判定：多空相反
        if self._is_short:
            adverse = (ema_f > ema_m) and (ema_m > ema_s)
            trend_text = "多头排列"
        else:
            adverse = (ema_f < ema_m) and (ema_m < ema_s)
            trend_text = "空头排列"

        if adverse:
            pair_name = getattr(trade, "pair", None) or "(entry)"
            key = (pair_name, htf_tf)
            if key not in self._htf_block_logged:
                self._htf_block_logged.add(key)
                logger.info(
                    f"[{pair_name}] {YELLOW} [HTF 过滤] {htf_tf} {trend_text} "
                    f"fast={ema_f:.4f}, mid={ema_m:.4f}, slow={ema_s:.4f}，暂停买入 {RESET}"
                )
            return True

        pair_name = getattr(trade, "pair", None) or "(entry)"
        self._htf_block_logged.discard((pair_name, htf_tf))
        return False

    def _pump_protect_blocks(self, pair, last) -> bool:
        try:
            ret_3 = float(last.get('ret_3'))
            vol_ratio = float(last.get('vol_ratio'))
            rsi = float(last.get('rsi'))
        except Exception:
            return False
        if pd.isna(ret_3) or pd.isna(vol_ratio) or pd.isna(rsi):
            return False

        if self._is_short:
            # 空头：防暴跌后追空 → 3 根累计跌幅 ≥10% + 放量 + RSI 超卖
            triggered = (ret_3 <= -0.10) and (vol_ratio >= 3.0) and (rsi <= 25.0)
            desc = (
                f"3根累计跌幅={ret_3 * 100:.2f}%, "
                f"量比={vol_ratio:.2f}, RSI={rsi:.2f}"
            )
        else:
            # 多头：防暴涨后追多 → 3 根累计涨幅 ≥10% + 放量 + RSI 超买
            triggered = (ret_3 >= 0.10) and (vol_ratio >= 3.0) and (rsi >= 75.0)
            desc = (
                f"3根累计涨幅={ret_3 * 100:.2f}%, "
                f"量比={vol_ratio:.2f}, RSI={rsi:.2f}"
            )

        if not triggered:
            self._pump_block_logged.discard(pair)
            return False
        if pair not in self._pump_block_logged:
            self._pump_block_logged.add(pair)
            logger.info(
                f"[{pair}] {YELLOW} [Pump 保护] {desc}，暂停开仓 {RESET}"
            )
        return True

    def _amount_mode(self):
        try:
            cfg = self.get_runtime_config()
            mode = str(cfg.get("amount_mode", "percent")).lower()
            if mode not in ("percent", "amount"):
                return "percent"
            return mode
        except Exception:
            return "percent"

    def _qty_from_usdt(self, usdt, price, lev=None):
        if lev and lev > 0:
            return usdt * lev / price
        return usdt / price

    def _record_add_usdt(self, trade, key, usdt):
        prev = self._get_float(trade, key, 0.0)
        try:
            add = float(usdt)
            if pd.isna(add) or not (float('-inf') < add < float('inf')):
                add = 0.0
        except Exception:
            add = 0.0
        self._set(trade, key, prev + add)

    def _record_add_qty(self, trade, key, qty):
        prev = self._get_float(trade, key, 0.0)
        try:
            add = float(qty)
            if pd.isna(add) or not (float('-inf') < add < float('inf')):
                add = 0.0
        except Exception:
            add = 0.0
        self._set(trade, key, prev + add)

    # ============================================================
    # 趋势加仓：方向分支
    # ============================================================
    def trend_add(self, trade, last, margin, collateral, current_time, current_profit, candle=None):
        cfg = self.get_runtime_config()
        trend_cfg = self._cfg(cfg, "trend_add", default={}) or {}

        trend_enable = bool(trend_cfg.get("enable", True))
        kdj_reduce_cfg = trend_cfg.get("kdj_reduce", {}) or {}
        kdj_reduce_enable = bool(kdj_reduce_cfg.get("enable", True))

        indicator_cfg = self._cfg(cfg, "indicator", default={}) or {}
        ema_cfg = self._cfg(indicator_cfg, "ema", default={}) or {}
        condition_mode = trend_cfg.get("condition", "and")

        if candle in (None, 0):
            candle = self._get_candle_ts(last)
            if candle in (None, 0):
                logger.warning(f"[{trade.pair}] trend_add: candle 无效")
                return None

        last_trend = self._get_int(trade, 'last_trend_candle', 0)
        if candle == last_trend:
            return None
        if not trend_enable:
            return None

        level = self._get_int(trade, 'trend_level', 0)
        reset_needed = self._get_bool(trade, 'reset_needed', False)
        ema_fast = self._cfg_int(ema_cfg, "fast", 9)
        ema_mid  = self._cfg_int(ema_cfg, "mid", 21)
        ema_slow = self._cfg_int(ema_cfg, "slow", 99)
        amount_mode = self._amount_mode()

        try:
            amount_pct = float(trend_cfg.get("amount_percent", 0.5)) / 100
        except Exception:
            amount_pct = 0.005
        try:
            amount_amount = float(trend_cfg.get("amount_amount", 10.0))
        except Exception:
            amount_amount = 10.0

        is_short = self._is_short
        trend_conditions = []

        if bool(trend_cfg.get("macd_enable", True)):
            if is_short:
                trend_conditions.append(last.get('macd_tf', 0) < last.get('macdsig_tf', 0))
            else:
                trend_conditions.append(last.get('macd_tf', 0) > last.get('macdsig_tf', 0))

        if bool(trend_cfg.get("kdj_enable", True)):
            if is_short:
                trend_conditions.append(last.get('k_tf', 0) < last.get('d_tf', 0))
            else:
                trend_conditions.append(last.get('k_tf', 0) > last.get('d_tf', 0))

        if bool(trend_cfg.get("ema_enable", True)):
            if is_short:
                trend_conditions.append(
                    last.get(f'ema{ema_fast}_tf', 0)
                    < last.get(f'ema{ema_mid}_tf', 0)
                    < last.get(f'ema{ema_slow}_tf', 0)
                )
            else:
                trend_conditions.append(
                    last.get(f'ema{ema_fast}_tf', 0)
                    > last.get(f'ema{ema_mid}_tf', 0)
                    > last.get(f'ema{ema_slow}_tf', 0)
                )

        if not trend_conditions:
            is_trend_ok = False
        elif condition_mode == "or":
            is_trend_ok = any(trend_conditions)
        else:
            is_trend_ok = all(trend_conditions)

        price = last.get('close', None)

        if level == 0 and not reset_needed and price is not None and is_trend_ok:
            if amount_mode == "amount":
                amt = min(amount_amount, self._available_stake() * 0.8)
            else:
                amt = min(collateral * amount_pct, self._available_stake() * 0.8)

            tag = 'trend_add20_bear' if is_short else 'trend_add20_bull'
            prev_trend_total = self._get_float(trade, 'trend_total_added_usdt', 0.0)
            self._queue_pending_action(
                trade,
                "trend_add",
                tag,
                {
                    'kdj_reduced': False,
                    'trend_total_added_usdt': prev_trend_total + abs(float(amt)),
                    'trend_level': level + 1,
                    'last_trend_candle': candle,
                },
                current_time,
            )

            avg_price = float(trade.open_rate)
            old_qty = abs(float(trade.amount))
            lev = float(self.leverage(trade.pair))
            add_qty = self._qty_from_usdt(amt, price, lev)

            new_avg = avg_price
            if old_qty + add_qty > 0:
                new_avg = (old_qty * avg_price + add_qty * price) / (old_qty + add_qty)

            dir_cn = "空头" if is_short else "多头"
            if amount_mode == "amount":
                logger.info(
                    f"[{trade.pair}] {GREEN}[{dir_cn}趋势加仓 {amt:.2f} USDT]{RESET}, "
                    f"{YELLOW}保证金={margin:.2f}{RESET}, 当前价={price:.4f}, "
                    f"加仓={abs(amt):.4f} USDT, 新均价={new_avg:.4f}"
                )
            else:
                logger.info(
                    f"[{trade.pair}] {GREEN}[{dir_cn}趋势加仓 {amount_pct * 100:.1f}%]{RESET}, "
                    f"{YELLOW}保证金={margin:.2f}{RESET}, 当前价={price:.4f}, "
                    f"加仓={abs(amt):.4f} USDT, 新均价={new_avg:.4f}"
                )

            return float(amt), tag

        # KDJ 减仓
        if trend_enable and level > 0 and kdj_reduce_enable:
            kdj_reduced = self._get_bool(trade, 'kdj_reduced', False)

            # ★ 多空反向
            if is_short:
                kdj_trigger = last.get('k_tf', 0) > last.get('d_tf', 0)
            else:
                kdj_trigger = last.get('k_tf', 0) < last.get('d_tf', 0)

            if not kdj_reduced and kdj_trigger:
                if amount_mode == "amount":
                    try:
                        reduce_amount = float(kdj_reduce_cfg.get("reduce_amount", 10.0) or 10.0)
                    except Exception:
                        reduce_amount = 10.0
                    sell_usdt = min(reduce_amount, margin)
                    reduce_text = f"{sell_usdt:.2f} USDT"
                else:
                    reduce_percent = float(kdj_reduce_cfg.get("reduce_percent", 50))
                    sell_usdt = min(collateral * (reduce_percent / 100), margin)
                    reduce_text = f"{reduce_percent:.1f}%"

                amt = -float(sell_usdt)
                self._queue_pending_action(
                    trade,
                    "trend_reduce",
                    'kdj_reduce_by_trend_added',
                    {'trend_level': 0, 'kdj_reduced': True},
                    current_time,
                )

                logger.info(
                    f"[{trade.pair}] {RED}[KDJ 减仓 {reduce_text}]{RESET}, "
                    f"{YELLOW}保证金={margin:.2f}{RESET}, 当前价={last.get('close'):.4f}, "
                    f"减仓={abs(amt):.4f} USDT"
                )
                return float(amt), 'kdj_reduce_by_trend_added'

    # ============================================================
    # DCA：方向分支
    # ============================================================
    def dca_add(self, trade, df, last, current_time, current_rate):
        cfg = self.get_runtime_config()
        dca_cfg = self._cfg(cfg, "dca", default={}) or {}
        if not bool(dca_cfg.get("enable", True)):
            return None
        if self._pair_position_exceeded(trade, current_rate):
            return None

        candle_key = self._get_candle_ts(df)
        if candle_key is None:
            return None
        candle_ts = pd.Timestamp(candle_key, unit='s').tz_localize(None).floor('min')

        last_rsi = df['rsi'].iat[-1] if 'rsi' in df.columns else None
        last_j   = df['j_tf'].iat[-1] if 'j_tf' in df.columns else None

        u = self._get_int(trade, 'dca_count', 0)
        levels = dca_cfg.get("levels") or []
        level_cfg = levels[min(u, len(levels) - 1)] if levels else {}
        max_dca = self._cfg_int(dca_cfg, "max_count", 7)
        cooldown_minutes = self._cfg_int(dca_cfg, "cooldown_minutes", 60)

        last_dca = self._get_int(trade, 'last_dca_candle', 0)
        last_dca_ts = Timestamp(self._safe_int(last_dca), unit='s') if last_dca else None
        # 跨 K 线时仅本地视作未完成，不提前改写持久化状态（成交确认时再落库）
        if last_dca_ts is None or last_dca_ts != candle_ts:
            dca_done = False
        else:
            dca_done = self._get_bool(trade, 'dca_done', False)

        within_dca_cooldown = False
        last_dca_time = self._get_int(trade, 'last_dca_time', 0)
        if last_dca_time:
            try:
                last_dca_dt = datetime.fromtimestamp(self._safe_int(last_dca_time))
                if (current_time - last_dca_dt).total_seconds() < 60 * cooldown_minutes:
                    within_dca_cooldown = True
            except Exception:
                pass

        if u >= max_dca:
            return None

        avg_entry = float(trade.open_rate)

        base_offset = float(dca_cfg.get("price_offset", 1.0))
        price_multiplier = float(dca_cfg.get("price_multiplier", 1.0))
        effective_percent = base_offset * (price_multiplier ** u)

        # ★ 阈值方向
        if self._is_short:
            threshold = avg_entry * (1 + effective_percent / 100)
        else:
            threshold = avg_entry * (1 - effective_percent / 100)

        # ★ 默认 RSI/J 阈值方向
        if self._is_short:
            default_rsi_limit = 80
            default_j_limit = 100
        else:
            default_rsi_limit = 20
            default_j_limit = 0

        try:
            rsi_limit = float(level_cfg.get("rsi_limit", default_rsi_limit) or default_rsi_limit)
        except Exception:
            rsi_limit = float(default_rsi_limit)
        try:
            j_limit = float(level_cfg.get("j_limit", default_j_limit) or default_j_limit)
        except Exception:
            j_limit = float(default_j_limit)

        cond_mode = str(dca_cfg.get("condition", "or")).lower()

        # ★ 条件方向
        if self._is_short:
            cond_j   = (last_j   is not None and last_j   > j_limit)
            cond_rsi = (last_rsi is not None and last_rsi > rsi_limit)
            label_op = ">"
        else:
            cond_j   = (last_j   is not None and last_j   < j_limit)
            cond_rsi = (last_rsi is not None and last_rsi < rsi_limit)
            label_op = "<"

        if cond_mode == "rsi":
            triggered_cond = cond_rsi
            triggered_label = f"RSI{label_op}{rsi_limit:g}"
        elif cond_mode == "j":
            triggered_cond = cond_j
            triggered_label = f"J{label_op}{j_limit:g}"
        elif cond_mode == "and":
            triggered_cond = cond_j and cond_rsi
            triggered_label = f"J{label_op}{j_limit:g} & RSI{label_op}{rsi_limit:g}"
        else:
            triggered_cond = cond_j or cond_rsi
            triggered_label = f"J{label_op}{j_limit:g} 或 RSI{label_op}{rsi_limit:g}"

        # ★ 优先用实时价；实时价拿不到时回退到 K 线收盘价
        try:
            trigger_price = float(current_rate) if current_rate is not None else None
        except Exception:
            trigger_price = None

        if trigger_price is None or trigger_price <= 0:
            try:
                trigger_price = float(last.get('close')) if last.get('close') is not None else None
            except Exception:
                trigger_price = None

        if within_dca_cooldown or dca_done:
            return None

        # ★ 价格触发方向
        if trigger_price is None:
            return None
        price_hit = (trigger_price >= threshold) if self._is_short else (trigger_price <= threshold)

        if not (triggered_cond and price_hit):
            return None

        available = self._available_stake()
        if available <= 0:
            return None

        try:
            margin = float(trade.stake_amount)
        except Exception:
            margin = 0.0

        dca_mode = str(dca_cfg.get("amount_mode", "auto")).lower()
        global_mode = self._amount_mode()
        collateral = self._collateral_total()

        if dca_mode == "auto":
            amount_multiplier = float(dca_cfg.get("amount_multiplier", 1.0) or 1.0)
            if global_mode == "amount":
                base_amt = float(dca_cfg.get("base_amount", 10.0) or 10.0)
                buy_amt = base_amt * (amount_multiplier ** u)
                amount_text = "模式：自动, 固定金额"
                amount_label = f"{buy_amt:.2f} USDT"
            else:
                base_percent = float(dca_cfg.get("base_percent", 2) or 2)
                base_amt = collateral * (base_percent / 100.0)
                buy_amt = base_amt * (amount_multiplier ** u)
                amount_text = "模式：自动, 百分比"
                amount_label = f"{(base_percent * (amount_multiplier ** u)):.2f}%"
        else:
            amount_multiplier = 1.0
            if global_mode == "amount":
                base_amt = float(level_cfg.get("amount", 100) or 100)
                buy_amt = base_amt
                amount_text = f"模式：手动, 本层金额={base_amt}"
                amount_label = f"{buy_amt:.2f} USDT"
            else:
                base_percent = float(level_cfg.get("percent", 2.0) or 2.0)
                buy_amt = collateral * (base_percent / 100.0)
                amount_text = f"模式：手动, 本层百分比={base_percent}"
                amount_label = f"{base_percent:.2f}%"

        try:
            prev_qty = abs(trade.amount)
        except Exception:
            prev_qty = 0.0

        lev = float(self.leverage(trade.pair))
        added_qty = self._qty_from_usdt(buy_amt, trigger_price, lev)

        prev_value = prev_qty * avg_entry
        added_value = added_qty * trigger_price
        new_avg_entry = (prev_value + added_value) / (prev_qty + added_qty)

        tag = f"dca_u={u + 1}"
        self._queue_pending_action(
            trade,
            "dca",
            tag,
            {
                'dca_count': u + 1,
                'dca_done': True,
                'last_dca_candle': self._safe_int(candle_ts.timestamp()),
                'last_dca_time': self._safe_int(current_time.timestamp()),
                'tp_count': 0,
            },
            current_time,
        )

        try:
            rsi_val_text = f"{float(last_rsi):.2f}" if last_rsi is not None else "None"
        except Exception:
            rsi_val_text = "None"
        try:
            j_val_text = f"{float(last_j):.2f}" if last_j is not None else "None"
        except Exception:
            j_val_text = "None"

        logger.info(
            f"[{trade.pair}] {RED}[浮亏 DCA 加仓 {amount_label} {RESET}"
            f"订单规模倍率：{amount_multiplier ** u:.2f})], u=({u}->{u + 1}), "
            f"{amount_text}, 触发条件={triggered_label}, "
            f"RSI={rsi_val_text}, J={j_val_text}, "
            f"触发价={threshold:.4f}, 实时价={trigger_price:.4f}, "
            f"{YELLOW}保证金={margin:.4f}{RESET}, 加仓={buy_amt:.4f} USDT, 新均价={new_avg_entry:.4f}"
        )
        return float(buy_amt), tag

    # ============================================================
    # 浮盈加仓（多空逻辑相同，不需要分支）
    # ============================================================
    def profit_rebuy(self, trade, last, collateral):
        cfg = self.get_runtime_config()
        tp_cfg = self._cfg(cfg, "tp", default={}) or {}
        need_rebuy = self._get_bool(trade, 'need_rebuy', False)
        if not need_rebuy or not bool(tp_cfg.get("rebuy_enable", True)):
            return None

        price = last.get('close', None)
        if price is None:
            return None

        try:
            lev = float(self.leverage(trade.pair) or 1.0)
        except Exception:
            lev = 1.0

        try:
            current_qty = abs(float(trade.amount))
        except Exception:
            current_qty = 0.0

        current_value = (current_qty * price / lev) if price else 0.0
        amount_mode = self._amount_mode()

        if amount_mode == "amount":
            try:
                target_value = float(tp_cfg.get("target_wallet_amount", 50.0) or 50.0)
            except Exception:
                target_value = 50.0
            target_text = f"{target_value:.2f} USDT"
        else:
            try:
                target_wallet_percent = float(tp_cfg.get("target_wallet_percent", 5) or 5)
            except Exception:
                target_wallet_percent = 5.0
            target_value = collateral * (target_wallet_percent / 100.0)
            target_text = f"{target_wallet_percent:.0f}%"

        buy_amt = target_value - current_value
        if buy_amt <= 0:
            return None

        n = self._get_int(trade, 'tp_count', 0)
        if amount_mode == "amount":
            tag = "rebuy_to_amount"
        else:
            tag = f"rebuy_to_{target_wallet_percent:.0f}pct"
        self._queue_pending_action(
            trade,
            "rebuy",
            tag,
            {
                'need_rebuy': False,
                'dca_done': False,
                'tp_count': n + 1,
            },
        )

        avg_price = float(trade.open_rate or 0.0)
        added_qty = (buy_amt / price) if price else 0
        if current_qty <= 0:
            new_avg = price
        else:
            new_avg = (current_qty * avg_price + added_qty * price) / (current_qty + added_qty)

        logger.info(
            f"[{trade.pair}] {GREEN}[浮盈加仓至 {target_text}]{RESET}, n=({n}->{n + 1}), 当前价={price:.4f}, "
            f"{YELLOW}保证金={current_value:.4f}{RESET}, 加仓={buy_amt:.4f} USDT, 新均价={new_avg:.4f}"
        )
        return float(buy_amt), tag

    # ============================================================
    # TP 止盈（多空逻辑相同，不需要方向分支）
    # ============================================================
    def tp_reduce(self, trade, last, current_profit, margin, current_rate, current_time):
        cfg = self.get_runtime_config()
        tp_cfg = self._cfg(cfg, "tp", default={}) or {}
        dca_tp_cfg = self._cfg(cfg, "loss_tp", default={}) or {}

        # ★ 多因子选币模式：止盈统一全平，保证仓位清零后才能换币
        force_full_close = self._pair_switch_mode() == "scanner"

        if not bool(tp_cfg.get("enable", True)):
            return None

        amount_mode = self._amount_mode()
        account_profit = float(current_profit)

        last_tp = self._get_int(trade, 'last_tp_time', None)
        if last_tp is not None:
            base_time = datetime.fromtimestamp(self._safe_int(last_tp))
        else:
            base_time = trade.open_date_utc
            if getattr(base_time, 'tzinfo', None):
                base_time = base_time.replace(tzinfo=None)

        elapsed = (current_time - base_time).total_seconds() / 60
        roi_target, roi_minutes = self._roi_target(cfg, elapsed)
        roi_text = (
            f"{roi_target * 100:.2f}%({roi_minutes}min)"
            if roi_target is not None else "None"
        )

        u = self._get_int(trade, 'dca_count', 0)

        try:
            dca_tp_profit = float(dca_tp_cfg.get("dca_tp_profit", 3)) / 100
        except Exception:
            dca_tp_profit = 0.008

        dca_tp_ready = (u > 0) and (account_profit >= dca_tp_profit)

        if u > 0:
            if not dca_tp_ready:
                return None
        else:
            if roi_target is None:
                return None
            if account_profit < roi_target:
                return None

        # ---- 浮亏 DCA 止盈 ----
        if u > 0:
            try:
                current_qty = float(trade.amount)
            except Exception:
                current_qty = 0.0
            current_qty_abs = abs(current_qty)

            try:
                price = float(current_rate) if current_rate is not None else None
            except Exception:
                price = None
            try:
                lev = float(self.leverage(trade.pair) or 1.0)
            except Exception:
                lev = 1.0

            if price is None or price <= 0 or lev <= 0:
                return None

            margin_val = margin
            collateral_total = self._collateral_total()

            # ★ 读取新字段，默认 False（全平）；多因子模式强制全平
            is_partial = bool(dca_tp_cfg.get("is_partial", False)) and not force_full_close

            # ★ 语义：is_partial = False → 全平；True → 部分减仓
            if not is_partial:
                # 全平分支
                tag = "tp_afterDCA_close_all"
                self._queue_pending_action(
                    trade,
                    "tp_dca_close",
                    tag,
                    {
                        'dca_count': 0,
                        'dca_done': False,
                        'last_tp_time': self._safe_int(current_time.timestamp()),
                    },
                    current_time,
                )
                logger.info(
                    f"[STRATEGY] [TP] [{trade.pair}] {GREEN}[DCA止盈全平]{RESET}, "
                    f"DCA次数={u}, 当前收益={account_profit * 100:.2f}%, "
                    f"{YELLOW}保证金={margin_val:.2f}{RESET}, 当前价={price:.4f}"
                )
                return float(-margin_val), tag

            # 部分减仓：按目标仓位减仓
            if amount_mode == "amount":
                try:
                    target_usdt = float(dca_tp_cfg.get("target_wallet_amount", 50.0) or 50.0)
                except Exception:
                    target_usdt = 50.0
            else:
                try:
                    target_wallet_percent = float(dca_tp_cfg.get("target_wallet_percent", 5) or 5)
                except Exception:
                    target_wallet_percent = 5.0
                target_usdt = float(collateral_total) * (target_wallet_percent / 100.0)

            target_qty = (target_usdt * lev) / price
            sell_qty = max(0.0, current_qty_abs - target_qty)

            if sell_qty <= 0:
                need_add_usdt = max(0.0, target_usdt - margin_val)
                if need_add_usdt > 0:
                    tag = "tp_afterDCA_rebuy_to_target"
                    self._queue_pending_action(
                        trade,
                        "tp_dca_rebuy",
                        tag,
                        {
                            'dca_count': 0,
                            'dca_done': False,
                            'last_tp_time': self._safe_int(current_time.timestamp()),
                        },
                        current_time,
                    )
                    logger.info(
                        f"[{trade.pair}] {GREEN}[当前仓位过小，浮亏DCA止盈加仓至 "
                        f"{target_usdt:.2f} USDT]{RESET}, "
                        f"保证金={margin_val:.4f}, 加仓={need_add_usdt:.4f} USDT"
                    )
                    return float(need_add_usdt), tag
                return None

            try:
                sell_usdt = (sell_qty * price) / lev if lev and price else 0.0
            except Exception:
                sell_usdt = 0.0
            sell_usdt_capped = min(sell_usdt, max(0.0, margin_val))
            if sell_usdt_capped <= 0:
                return None

            tag = "tp_afterDCA_sell_keep_target"
            self._queue_pending_action(
                trade,
                "tp_dca_partial",
                tag,
                {
                    'dca_count': 0,
                    'dca_done': False,
                    'last_tp_time': self._safe_int(current_time.timestamp()),
                },
                current_time,
            )

            if amount_mode == "amount":
                target_text = f"{target_usdt:.2f} USDT"
            else:
                target_text = f"{target_wallet_percent:.0f}%"

            logger.info(
                f"[{trade.pair}] {GREEN}[DCA止盈减仓至 {target_text}]{RESET}, "
                f"DCA次数={u}, DCA止盈目标收益率={dca_tp_profit * 100:.2f}%, "
                f"当前收益={account_profit * 100:.2f}%, "
                f"{YELLOW}保证金={margin:.2f}{RESET}, 当前价={last.get('close'):.4f}, "
                f"减仓={sell_usdt_capped:.4f} USDT"
            )
            return float(-sell_usdt_capped), tag

        # ---- 浮盈 TP 减仓 ----
        rebuy_enable = bool(tp_cfg.get("rebuy_enable", True)) and not force_full_close
        reduce_percent = 100.0

        if not rebuy_enable:
            sell_amt = -margin
            reduce_text = f"全平 {margin:.2f} USDT"
        else:
            if amount_mode == "amount":
                try:
                    reduce_amount = float(tp_cfg.get("reduce_amount", 10.0) or 10.0)
                except Exception:
                    reduce_amount = 10.0
                sell_amt = -min(reduce_amount, margin)
                reduce_text = f"{abs(sell_amt):.2f} USDT"
            else:
                try:
                    reduce_percent = float(tp_cfg.get("reduce_percent", 30))
                except Exception:
                    reduce_percent = 30
                sell_amt = -(reduce_percent / 100.0) * margin
                reduce_text = f"{reduce_percent:.0f}%"

        tp_tag = f"tp_{'amount' if amount_mode == 'amount' else reduce_percent}"
        self._queue_pending_action(
            trade,
            "tp",
            tp_tag,
            {
                'dca_done': False,
                'last_tp_time': self._safe_int(current_time.timestamp()),
                'last_tp_margin': float(margin),
                'need_rebuy': rebuy_enable,
            },
            current_time,
        )

        logger.info(
            f"[STRATEGY] [TP] [{trade.pair}] {GREEN}[浮盈减仓 {reduce_text}]{RESET}, "
            f"持仓时间={elapsed:.0f}min, ROI目标={roi_text}, "
            f"当前收益率={account_profit * 100:.2f}%, "
            f"{YELLOW}保证金={margin:.2f}{RESET}, 当前价={last.get('close'):.4f}, "
            f"减仓={abs(sell_amt):.4f}"
        )
        return float(sell_amt), tp_tag

    # ============================================================
    # 网格：方向分支
    # ============================================================
    def grid_single(self, trade, last, current_time, current_rate, margin=None,
                    htf_blocks=False, htf_cfg=None):
        cfg = self.get_runtime_config()
        grid_cfg = self._cfg(cfg, "grid", default={}) or {}
        if not bool(grid_cfg.get("enable", True)):
            return None

        try:
            price = float(current_rate) if current_rate is not None else None
        except Exception:
            price = None
        if price is None:
            price = last.get('close', None)
        if price is None:
            return None

        if getattr(current_time, 'tzinfo', None):
            current_time = current_time.replace(tzinfo=None)

        anchor = self._get_float(trade, 'grid_anchor_price', None)
        if anchor is None or anchor <= 0:
            try:
                anchor = float(trade.open_rate or 0.0)
            except Exception:
                anchor = None
        if anchor is None or anchor <= 0:
            return None

        grid_lower_pct = self._cfg_float(grid_cfg, "init_lower",
                                          self._cfg_float(grid_cfg, "grid_lower", -2.0))
        grid_upper_pct = self._cfg_float(grid_cfg, "init_upper",
                                          self._cfg_float(grid_cfg, "grid_upper", 2.0))
        grid_lower = anchor * (1 + grid_lower_pct / 100.0)
        grid_upper = anchor * (1 + grid_upper_pct / 100.0)

        collateral = self._collateral_total()
        try:
            cur_margin = float(trade.stake_amount) if margin is None else float(margin)
        except Exception:
            cur_margin = 0.0
        if collateral <= 0 and cur_margin <= 0:
            return None

        last_grid_ts = self._get_int(trade, 'last_grid_action_time', None)
        if last_grid_ts is not None:
            try:
                last_dt = datetime.fromtimestamp(self._safe_int(last_grid_ts))
                cooldown_minutes = self._cfg_int(grid_cfg, "cooldown_minutes", 30)
                if (current_time - last_dt).total_seconds() < 60 * cooldown_minutes:
                    return None
            except Exception:
                pass

        w = self._get_int(trade, 'grid_w', 0)
        max_w = self._cfg_int(grid_cfg, "max_count", 5)
        amount_mode = self._amount_mode()

        try:
            lev = float(self.leverage(trade.pair) or 1.0)
            if not (lev > 0):
                lev = 1.0
        except Exception:
            lev = 1.0

        price_source = "market" if current_rate is not None else "candle_close"
        is_short = self._is_short

        # ★ 加仓触发：多头价跌到 grid_lower，空头价涨到 grid_upper
        add_triggered = (price >= grid_upper) if is_short else (price <= grid_lower)
        # ★ 减仓触发：多头价涨到 grid_upper，空头价跌到 grid_lower
        reduce_triggered = (price <= grid_lower) if is_short else (price >= grid_upper)

        # ---------- 加仓 ----------
        if add_triggered:
            if self._pair_position_exceeded(trade, price):
                return None
            if htf_blocks and htf_cfg and bool(htf_cfg.get("protect_grid", True)):
                return None
            if max_w > 0 and w >= max_w:
                return None

            buy_percent = self._cfg_float(grid_cfg, "buy_percent", 2.0)
            buy_amount  = self._cfg_float(grid_cfg, "buy_amount", 10.0)
            order_scale = self._cfg_float(grid_cfg, "order_scale", 1.0)
            if order_scale <= 0:
                order_scale = 1.0
            scale_factor = order_scale ** w

            if amount_mode == "amount":
                buy_usdt = min(buy_amount * scale_factor, self._available_stake() * 0.8)
                grid_frac = 0.0
            else:
                grid_frac = max(0.01, (buy_percent / 100.0) * scale_factor)
                buy_usdt = min(collateral * grid_frac, self._available_stake() * 0.8)

            if buy_usdt <= 0:
                return None

            added_qty = self._qty_from_usdt(buy_usdt, price, lev)
            if added_qty <= 0:
                return None

            try:
                prev_qty = abs(trade.amount)
            except Exception:
                prev_qty = 0.0
            prev_avg = float(trade.open_rate or 0.0)
            prev_cost = prev_qty * prev_avg

            new_avg = prev_avg
            if (prev_qty + added_qty) > 0:
                new_avg = (prev_cost + buy_usdt * lev) / (prev_qty + added_qty)

            new_w = min(w + 1, max_w) if max_w > 0 else w + 1
            new_anchor = float(price)
            next_add    = new_anchor * (1 + grid_upper_pct / 100.0)
            next_reduce = new_anchor * (1 + grid_lower_pct / 100.0)

            tag = f"grid_add_{grid_frac:.3f}"
            self._queue_pending_action(
                trade,
                "grid_add",
                tag,
                {
                    'grid_anchor_price': float(new_anchor),
                    'grid_upper': float(next_add),
                    'grid_lower': float(next_reduce),
                    'last_grid_action_time': self._safe_int(current_time.timestamp()),
                    'grid_added_total_usdt': self._get_float(trade, 'grid_added_total_usdt', 0.0) + float(buy_usdt),
                    'grid_added_total_qty': self._get_float(trade, 'grid_added_total_qty', 0.0) + float(added_qty),
                    'grid_count': self._safe_int(self._get_int(trade, 'grid_count', 0) + 1),
                    'grid_w': self._safe_int(new_w),
                },
                current_time,
            )

            if amount_mode == "amount":
                logger.info(
                    f"[{trade.pair}] {RED}[网格加仓 {buy_usdt:.2f} USDT {RESET}"
                    f"(订单规模倍率：{scale_factor:.2f})], 当前价={price:.4f}, "
                    f"触发价={(grid_upper if is_short else grid_lower):.4f}, "
                    f"{YELLOW}保证金={cur_margin:.2f}{RESET}, 加仓={buy_usdt:.4f} USDT, "
                    f"新均价={new_avg:.4f}, w={new_w}, "
                    f"下次 加仓价={next_add:.4f}, 减仓价={next_reduce:.4f}"
                )
            else:
                logger.info(
                    f"[{trade.pair}] {RED}[网格加仓 {grid_frac * 100:.2f}% {RESET}"
                    f"(订单规模倍率：{scale_factor:.2f})], 当前价={price:.4f}, "
                    f"触发价={(grid_upper if is_short else grid_lower):.4f}, "
                    f"{YELLOW}保证金={cur_margin:.2f}{RESET}, 加仓={buy_usdt:.4f} USDT, "
                    f"新均价={new_avg:.4f}, w={new_w}, "
                    f"下次 加仓价={next_add:.4f}, 减仓价={next_reduce:.4f}"
                )
            return float(buy_usdt), tag

        # ---------- 减仓 ----------
        if reduce_triggered:
            sell_percent = self._cfg_float(grid_cfg, "sell_percent", 2.0)
            sell_amount  = self._cfg_float(grid_cfg, "sell_amount", 10.0)

            if amount_mode == "amount":
                sell_usdt = min(sell_amount, cur_margin)
                grid_sell_frac = 0.0
            else:
                grid_sell_frac = max(0.01, sell_percent / 100.0)
                sell_usdt = min(collateral * grid_sell_frac, cur_margin)

            if sell_usdt <= 0:
                return None

            new_w = max(0, w - 1)
            new_anchor = float(price)
            next_add    = new_anchor * (1 + grid_upper_pct / 100.0)
            next_reduce = new_anchor * (1 + grid_lower_pct / 100.0)

            tag = "grid_sell_20pct"
            self._queue_pending_action(
                trade,
                "grid_reduce",
                tag,
                {
                    'grid_reduced_total_usdt': self._get_float(trade, 'grid_reduced_total_usdt', 0.0) + float(sell_usdt),
                    'grid_anchor_price': float(new_anchor),
                    'grid_upper': float(next_add),
                    'grid_lower': float(next_reduce),
                    'last_grid_action_time': self._safe_int(current_time.timestamp()),
                    'grid_count': self._safe_int(self._get_int(trade, 'grid_count', 0) + 1),
                    'grid_w': self._safe_int(new_w),
                },
                current_time,
            )

            if amount_mode == "amount":
                logger.info(
                    f"[{trade.pair}] {GREEN}[网格减仓 {sell_usdt:.2f} USDT]{RESET} "
                    f"(triggered by {price_source}), 当前价={price:.4f}, "
                    f"触发价={(grid_lower if is_short else grid_upper):.4f}, "
                    f"{YELLOW}保证金={cur_margin:.2f}{RESET}, 减仓={sell_usdt:.4f}, "
                    f"w={new_w}{RESET}, 下次 加仓价={next_add:.4f}, 减仓价={next_reduce:.4f}"
                )
            else:
                logger.info(
                    f"[{trade.pair}] {GREEN}[网格减仓 {grid_sell_frac * 100:.1f}%]{RESET} "
                    f"(triggered by {price_source}), 当前价={price:.4f}, "
                    f"触发价={(grid_lower if is_short else grid_upper):.4f}, "
                    f"{YELLOW}保证金={cur_margin:.2f}{RESET}, 减仓={sell_usdt:.4f}, "
                    f"w={new_w}{RESET}, 下次 加仓价={next_add:.4f}, 减仓价={next_reduce:.4f}"
                )
            return float(-sell_usdt), tag
        return None

    # ============================================================
    # 调度
    # ============================================================
    def adjust_trade_position(self, trade, current_time, current_rate, current_profit, **kwargs):
        try:
            return self._adjust_trade_position_impl(
                trade, current_time, current_rate, current_profit, **kwargs
            )
        except Exception:
            logger.exception(f"[{trade.pair}] adjust_trade_position 异常")
            return None

    def _adjust_trade_position_impl(self, trade, current_time, current_rate, current_profit, **kwargs):
        if trade.has_open_orders:
            return None

        if current_time.tzinfo:
            current_time = current_time.replace(tzinfo=None)

        # 先对账上一笔 pending：在途则等待；已成交（回调丢失）补确认；
        # 无在途订单且数量未变则回滚并进入短退避，避免未成交状态被推进。
        if self._reconcile_pending_action(trade, current_time, current_rate):
            return None
        retry_after = self._get_float(trade, self._DCA_RETRY_AFTER_KEY, 0.0)
        if retry_after > 0:
            if current_time.timestamp() < retry_after:
                return None
            self._set(trade, self._DCA_RETRY_AFTER_KEY, 0.0)

        df, _ = self.dp.get_analyzed_dataframe(trade.pair, self.timeframe)
        if df.empty:
            return None
        last = df.iloc[-1]

        try:
            margin = float(trade.stake_amount)
        except Exception:
            margin = 0.0

        collateral = self._collateral_total()
        if collateral <= 0:
            return None

        candle_ts = self._get_candle_ts(df)
        if candle_ts is None:
            logger.warning(f"[{trade.pair}] 无法获取有效 candle_ts，跳过")
            return None

        cfg = self.get_runtime_config()
        htf_cfg = self._cfg(cfg, "htf_trend_filter", default={}) or {}
        htf_blocks = self._htf_trend_blocks(trade=trade, last=last, htf_cfg=htf_cfg)

        if not (htf_blocks and bool(htf_cfg.get("protect_trend", False))):
            res = self.trend_add(trade, last, margin, collateral, current_time, current_profit, candle_ts)
            if res:
                return res

        if not (htf_blocks and bool(htf_cfg.get("protect_dca", True))):
            res = self.dca_add(trade, df, last, current_time, current_rate)
            if res:
                return res

        if not (htf_blocks and bool(htf_cfg.get("protect_rebuy", True))):
            res = self.profit_rebuy(trade, last, collateral)
            if res:
                return res

        res = self.tp_reduce(trade, last, current_profit, margin, current_rate, current_time)
        if res:
            return res

        res = self.grid_single(
            trade, last, current_time, current_rate, margin,
            htf_blocks=htf_blocks, htf_cfg=htf_cfg
        )
        if res:
            return res

        return None

    # ============================================================
    # custom_exit：多空逻辑相同
    # ============================================================
    def custom_exit(self, pair, trade, current_time, current_rate, current_profit, **kwargs):
        cfg = self.get_runtime_config()
        sl_cfg = self._cfg(cfg, "sl", default={}) or {}

        if not bool(sl_cfg.get("enable", True)):
            return None

        try:
            stoploss_roi = float(sl_cfg.get("stoploss", -50) or -50) / 100.0
        except Exception:
            stoploss_roi = -0.5

        if current_profit <= stoploss_roi:
            if trade.id not in self._stop_loss_logged:
                self._stop_loss_logged.add(trade.id)
                logger.info(
                    f"[STRATEGY] [SL] [{pair}] {RED}触发ROI止损{RESET} "
                    f"收益率={current_profit * 100:.2f}% "
                    f"持仓价={trade.open_rate:.4f} "
                    f"开仓价={current_rate:.4f}"
                )
                self._record_chart_marker(
                    event_type="stop_loss", pair=pair, trade_id=trade.id,
                    side=self._side_str, price=current_rate,
                    amount=abs(float(trade.amount or 0)),
                    current_time=current_time, message="ROI止损",
                    candle_time=self._index_candle_key(current_time)
                )
            return "stop_loss"

        if self._time_stop_triggered(trade, current_time, current_rate):
            return "time_stop"

        return None

    def custom_stoploss(self, *args, **kwargs) -> float | None:
        return None