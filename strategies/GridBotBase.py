# freqtrade/user_data/strategies/GridBotBase.py
"""
网格机器人基类（动态锚点版 - 彻底修复滑点重启导致的网格脱节）
"""

import sys
import json
import time
import bisect
import math
from pathlib import Path
from datetime import datetime
import numpy as np
import pandas as pd
from pandas import DataFrame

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

from freqtrade.persistence import Trade
from freqtrade.persistence.trade_model import LocalTrade
from freqtrade.strategy import merge_informative_pair
from DcaTpBotBase import DcaTpBotBase

import logging

logger = logging.getLogger(__name__)

# ══════════════════════════════════════════════════════════════
# 模块级纯函数（P1-3 下沉，与 position_grid / gridMath.js 三方同口径）
# 公式口径同步于 tests/golden/grid_math_cases.json，改口径必须三端同改。
# ══════════════════════════════════════════════════════════════
def pure_grid_levels(lower, upper, count, algo):
    """区间等分参考线（含上下边界）：等差 step=(upper-lower)/count，等比 ratio=(upper/lower)**(1/count)。
    非法输入（count<=0 或 upper<=lower 或 lower<=0）返回 []。"""
    try:
        lo, hi, n = float(lower), float(upper), int(count)
    except (TypeError, ValueError):
        return []
    if n <= 0 or hi <= lo or lo <= 0:
        return []
    if str(algo or "arithmetic").lower() == "geometric":
        try:
            ratio = (hi / lo) ** (1.0 / n)
            return [lo * (ratio ** i) for i in range(n + 1)]
        except Exception:
            return []
    step = (hi - lo) / n
    return [lo + step * i for i in range(n + 1)]


def pure_grid_step(lower, upper, count, algo):
    """第一格间距：等差 (upper-lower)/count；等比 lower*((upper/lower)**(1/count)-1)。
    非法输入返回 0.0。与 position_grid._grid_step、gridMath.gridStepAtPrice 同口径。"""
    try:
        lo, hi, n = float(lower), float(upper), int(count)
    except (TypeError, ValueError):
        return 0.0
    if n <= 0 or hi <= lo or lo <= 0:
        return 0.0
    if str(algo or "arithmetic").lower() == "geometric":
        try:
            ratio = (hi / lo) ** (1.0 / n)
            return lo * (ratio - 1.0)
        except Exception:
            return 0.0
    return (hi - lo) / n


def pure_grid_step_at_price(lower, upper, count, algo, price):
    """该格价格处的步长：等差同 pure_grid_step；等比 price*((upper/lower)**(1/count)-1)。
    非等比或非法返回基础步长/0.0（与 gridMath.gridStepAtPrice 同口径）。"""
    step = pure_grid_step(lower, upper, count, algo)
    if step <= 0 or str(algo or "arithmetic").lower() != "geometric":
        return step
    try:
        n, p = int(count), float(price)
    except (TypeError, ValueError):
        return 0.0
    if n <= 0 or p <= 0:
        return 0.0
    try:
        ratio = (float(upper) / float(lower)) ** (1.0 / n)
        return p * (ratio - 1.0) if ratio > 1 and np.isfinite(ratio) else 0.0
    except Exception:
        return step


def pure_effective_tp_pct(mode, tp_pct):
    """经典网格强制 0；其余模式用配置百分比（缺失/非正默认 0.5）。"""
    if str(mode or "").lower() == "classic":
        return 0.0
    try:
        p = float(tp_pct)
    except (TypeError, ValueError):
        p = 0.0
    if not np.isfinite(p) or p <= 0:
        return 0.5
    return p


def pure_grid_reduce_distance(anchor_price, step, tp_pct):
    """统一止盈距离：tp_pct>0 用锚点百分比 anchor*tp_pct/100，否则用步长 step。
    与 position_grid._grid_reduce_distance、gridMath.gridReduceDistance 同口径。"""
    try:
        anchor = float(anchor_price)
    except (TypeError, ValueError):
        return 0.0
    if anchor <= 0 or not np.isfinite(anchor):
        return 0.0
    try:
        p = float(tp_pct)
    except (TypeError, ValueError):
        p = 0.0
    if p > 0:
        d = anchor * p / 100.0
        return float(d) if np.isfinite(d) and d > 0 else 0.0
    try:
        s = float(step)
    except (TypeError, ValueError):
        return 0.0
    return s if s > 0 and np.isfinite(s) else 0.0


def pure_grid_next_reduce(anchor_price, step, tp_pct, is_short):
    """减仓触发价 = 锚点 ∓ 统一止盈距离（空头向下、多头向上）；距离无效返回 0.0。"""
    distance = pure_grid_reduce_distance(anchor_price, step, tp_pct)
    if distance <= 0:
        return 0.0
    try:
        anchor = float(anchor_price)
    except (TypeError, ValueError):
        return 0.0
    return anchor - distance if is_short else anchor + distance


def pure_grid_add_step_mult(streak, factor, vol_factor, enabled):
    """加仓步长系数 = (1 + factor*streak**1.5) × vol_factor；未启用/异常退回 1.0。"""
    mult = 1.0
    if enabled:
        try:
            s = int(streak or 0)
        except Exception:
            s = 0
        if s > 0:
            try:
                f = float(factor or 0.0)
            except Exception:
                f = 0.2
            if f > 0:
                m = 1.0 + f * (float(s) ** 1.5)
                mult = m if np.isfinite(m) else 1.0
    try:
        vol = float(vol_factor)
    except (TypeError, ValueError):
        vol = 1.0
    if not np.isfinite(vol) or vol <= 0:
        vol = 1.0
    out = mult * vol
    return out if np.isfinite(out) and out > 0 else 1.0


def pure_grid_add_size_mult(streak, factor, enabled):
    """加仓金额衰减 = factor**streak；未启用/异常退回 1.0。"""
    if not enabled:
        return 1.0
    try:
        s = int(streak or 0)
    except Exception:
        s = 0
    if s <= 0:
        return 1.0
    try:
        f = float(factor or 0.0)
    except Exception:
        f = 0.9
    if f <= 0 or not np.isfinite(f):
        return 1.0
    m = f ** s
    return m if np.isfinite(m) and m > 0 else 1.0


def pure_roi_target(levels, elapsed):
    """ROI 阶梯：取已达到阈值的最高档（elapsed>=minutes 中 minutes 最大者）。
    返回 (roi_fraction, minutes)；无达标档返回 (None, 0)。
    与 position_grid._current_roi、DcaTpBotBase._roi_target 同口径（此处返回分数制）。"""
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


def pure_unrealized_usdt(positions, rate, is_short, fee_open=0.0005, fee_close=0.0005):
    """分格浮动盈亏（USDT）：Σ (rate-entry)*qty方向化 - 预估手续费 (entry+rate)*qty*fee/2。
    与 position_profit 轮次口径一致（gross - est_fee）。"""
    try:
        r = float(rate)
    except (TypeError, ValueError):
        return 0.0
    if r <= 0 or not positions:
        return 0.0
    fee_rate = (float(fee_close) if fee_close else 0.0005) + (float(fee_open) if fee_open else 0.0005)
    total = 0.0
    for slot in positions.values():
        if not isinstance(slot, dict):
            continue
        try:
            entry = float(slot.get("entry", 0.0) or 0.0)
            qty = float(slot.get("qty", 0.0) or 0.0)
        except (TypeError, ValueError):
            continue
        if entry <= 0 or qty <= 0 or not np.isfinite(entry) or not np.isfinite(qty):
            continue
        gross = (entry - r) * qty if is_short else (r - entry) * qty
        est_fee = (entry + r) * qty * (fee_rate / 2.0)
        total += gross - est_fee
    return total


def pure_hedge_leg_guard_cfg(grid):
    """解析对冲单腿护栏配置（纯函数）：仅 hedge_mode 生效，0/非法视为关闭。"""
    if not isinstance(grid, dict) or not bool(grid.get("hedge_mode")):
        return {}

    def _num(key):
        try:
            value = float(grid.get(key, 0.0) or 0.0)
        except (TypeError, ValueError):
            value = 0.0
        if not np.isfinite(value) or value <= 0:
            return 0.0
        return value

    return {
        "max_float_loss_ratio": _num("hedge_leg_max_float_loss_ratio"),
        "max_margin_ratio": _num("hedge_leg_max_margin_ratio"),
        "adverse_max_hold_hours": _num("hedge_adverse_max_hold_hours"),
    }


def pure_hedge_immediate_reentry_enabled(grid):
    """对冲一腿 grid_reduce_full 完全平仓后是否立即重开（纯函数）。"""
    if not isinstance(grid, dict) or not bool(grid.get("hedge_mode")):
        return False
    return bool(grid.get("restart_after_all_tp", False))


def pure_grid_time_stop_cfg(grid, guard):
    """时间止损配置解析（纯函数）：输出独立 source 标签便于报告区分。"""
    ts = grid.get("time_stop", {}) if isinstance(grid, dict) else {}
    if isinstance(ts, dict) and bool(ts.get("enable", False)):
        try:
            hours = float(ts.get("timeout_hours", 0.0) or 0.0)
        except (TypeError, ValueError):
            hours = 0.0
        if hours > 0 and np.isfinite(hours):
            rule = str(ts.get("slot_rule", "oldest") or "oldest").strip().lower()
            if rule not in ("max_loss", "oldest"):
                rule = "oldest"
            return {
                "timeout_hours": hours,
                "slot_rule": rule,
                "source": "grid_time_stop",
            }
    if guard and guard.get("adverse_max_hold_hours", 0) > 0:
        return {
            "timeout_hours": guard["adverse_max_hold_hours"],
            "slot_rule": "max_loss",
            "source": "hedge_adverse_timeout",
        }
    return {}


def pure_hedge_adjust_bounds_for_price(
    lower,
    upper,
    price,
    *,
    step=0.0,
    trailing_up=False,
    trailing_down=False,
    geometric=False,
    ratio=0.0,
    allow_reanchor=False,
):
    """对冲共享区间按现价做追踪平移/补腿重锚（纯函数）。

    返回 (new_lower, new_upper, action)；action ∈ {"", "trailing_up",
    "trailing_down", "repair_reanchor"}。
    """
    try:
        lo = float(lower or 0.0)
        hi = float(upper or 0.0)
        px = float(price or 0.0)
        step = float(step or 0.0)
        ratio = float(ratio or 0.0)
    except (TypeError, ValueError):
        return lower, upper, ""
    if not (
        np.isfinite(lo) and np.isfinite(hi) and np.isfinite(px)
        and px > 0 and lo > 0 and hi > lo
    ):
        return lower, upper, ""

    action = ""
    if geometric and np.isfinite(ratio) and ratio > 1:
        if trailing_up and px > hi + hi * (ratio - 1) * 0.5:
            n = max(1, math.ceil(math.log(px / hi) / math.log(ratio) - 1e-12))
            factor = ratio ** n
            lo *= factor
            hi *= factor
            action = "trailing_up"
        elif trailing_down and px < lo - lo * (1 - 1 / ratio) * 0.5:
            n = max(1, math.ceil(math.log(lo / px) / math.log(ratio) - 1e-12))
            factor = ratio ** n
            lo /= factor
            hi /= factor
            action = "trailing_down"
    elif step > 0:
        if trailing_up and px > hi + step * 0.5:
            n = int((px - hi) / step) + 1
            lo += n * step
            hi += n * step
            action = "trailing_up"
        elif trailing_down and px < lo - step * 0.5:
            n = int((lo - px) / step) + 1
            lo -= n * step
            hi -= n * step
            action = "trailing_down"

    if not action and (px < lo or px > hi) and allow_reanchor:
        width = hi - lo
        if width > 0:
            lo = px - width * 0.5
            hi = px + width * 0.5
            action = "repair_reanchor"

    if lo <= 0 or hi <= lo:
        return lower, upper, ""
    return lo, hi, action


def pure_hedge_entry_filter_bypass(grid):
    """对冲成对开仓模式：跳过腿方向性入场过滤（纯函数）。"""
    if not isinstance(grid, dict) or not bool(grid.get("hedge_mode")):
        return False
    return True


def pure_hedge_paired_entry_allowed(require, counterpart_open, counterpart_ok):
    """成对开仓门禁（纯函数）：要求成对时，对侧已持仓或对侧此刻可入场才允许。"""
    if not require:
        return True
    return bool(counterpart_open) or bool(counterpart_ok)


def pure_hedge_peer_ready_decision(record, candle_str, now, max_age_secs):
    """解析对侧就绪记录 → (counterpart_open, counterpart_ok, known)。

    - 记录 open=True → 对侧已持仓；
    - 同 K 线或未过期 → 使用对侧 ready 值；
    - 缺失/过期 → known=False（调用方按未就绪处理）。
    """
    if not isinstance(record, dict):
        return False, False, False
    if bool(record.get("open")):
        return True, True, True
    same_candle = str(record.get("candle") or "") == str(candle_str or "")
    try:
        age = float(now) - float(record.get("ts") or 0.0)
    except (TypeError, ValueError):
        age = float("inf")
    fresh = age >= 0 and age <= float(max_age_secs or 0.0)
    if same_candle or fresh:
        return False, bool(record.get("ready")), True
    return False, False, False


def pure_hedge_entry_range_ok(hedge_reentry, lower, upper, rate):
    """对冲入场区间门禁（纯函数）：立即重开标记可绕过网格区间限制。"""
    if hedge_reentry:
        return True
    try:
        lo = float(lower or 0.0)
        hi = float(upper or 0.0)
        px = float(rate or 0.0)
    except (TypeError, ValueError):
        return False
    if lo <= 0 or hi <= 0 or hi < lo:
        return False
    return lo <= px <= hi


def pure_hedge_exposure_blocks_add(band, side, info):
    """净敞口带门禁（纯函数）：ratio > band 且本腿为超重侧 → 禁止继续加仓。"""
    try:
        band = float(band or 0.0)
    except (TypeError, ValueError):
        band = 0.0
    if band <= 0 or not isinstance(info, dict):
        return False
    try:
        ratio = float(info.get("ratio") or 0.0)
    except (TypeError, ValueError):
        ratio = 0.0
    dominant = str(info.get("dominant") or "")
    return ratio > band and dominant == str(side or "")


def pure_full_close_adjust_allowed(actual_amount, price, min_exit_stake,
                                    executable_qty, min_qty, min_cost):
    """负仓位调整整笔平仓是否会被 freqtrade 精度/最小退出金额护栏拒绝。"""
    try:
        actual = float(actual_amount or 0.0)
        px = float(price or 0.0)
        min_exit = float(min_exit_stake or 0.0)
        exec_qty = float(executable_qty or 0.0)
        min_q = float(min_qty or 0.0)
        min_c = float(min_cost or 0.0)
    except (TypeError, ValueError):
        return False
    if actual <= 0 or px <= 0:
        return False
    if not np.isfinite(actual) or not np.isfinite(px) or not np.isfinite(exec_qty):
        return False
    if exec_qty <= 0:
        return False
    remaining_stake = (actual - exec_qty) * px
    if min_exit > 0 and remaining_stake != 0 and remaining_stake < min_exit:
        return False
    if min_q > 0 and exec_qty + 1e-12 < min_q:
        return False
    if min_c > 0 and exec_qty * px + 1e-12 < min_c:
        return False
    return True


# ══════════════════════════════════════════════════════════════
# 信号驱动换币（Signal-driven entry）纯函数
# 语义：开仓信号出现即查评分缓存准入，不再等待定时刷新；
# 定时扫描降级为后台评分维护（兜底），平仓后优先用新鲜信号。
# 实盘/回测同口径：评分来源实盘=白名单状态 KV(scores+applied_at)，
# 回测=_historical_universe_scores+_historical_universe_last_scan。
# ══════════════════════════════════════════════════════════════
def pure_signal_driven_cfg(grid):
    """解析信号驱动配置（纯函数）：非法值回退默认值；enabled 需显式开启。"""
    if not isinstance(grid, dict):
        grid = {}

    def _f(key, default):
        try:
            v = float(grid.get(key, default) or default)
            return v if np.isfinite(v) else default
        except (TypeError, ValueError):
            return default

    def _i(key, default):
        try:
            return int(round(_f(key, default)))
        except Exception:
            return default

    return {
        "enable": bool(grid.get("signal_driven_entry_enable", False)),
        "pool_mult": max(1, min(10, _i("signal_candidate_pool_mult", 3))),
        "min_score": max(0.0, min(100.0, _f("signal_min_score", 60.0))),
        "score_ttl_hours": max(0.1, min(72.0, _f("signal_score_ttl_hours", 6.0))),
        "score_grace_hours": max(0.0, min(72.0, _f("signal_score_grace_hours", 18.0))),
        "stale_score_penalty": max(0.0, min(100.0, _f("signal_stale_score_penalty", 10.0))),
        "fresh_bars": max(0, min(10, _i("signal_fresh_bars", 2))),
        "max_drift_steps": max(0.0, min(5.0, _f("signal_max_drift_steps", 0.5))),
        "pair_cooldown_hours": max(0.0, min(72.0, _f("signal_pair_cooldown_hours", 2.0))),
        "close_pick_fresh_first": bool(grid.get("signal_close_pick_fresh_first", True)),
    }


def pure_signal_admission(score, score_age_hours, cfg):
    """评分准入判定（纯函数）→ (ok, reason)。

    - score=None（最新快照无该对评分/被硬过滤淘汰）→ ("no_score",) 拒绝并补扫；
    - age <= TTL：正常门槛 min_score，通过 ("ok",)；
    - TTL < age <= TTL+宽限期：允许用旧快照但提高门槛 min_score+penalty，
      通过 ("ok_stale",)，不足 ("score_low_stale",)；
    - age > TTL+宽限期：硬拒 ("score_stale",) 并补扫。
    """
    if score is None:
        return False, "no_score"
    try:
        age = float(score_age_hours)
    except (TypeError, ValueError):
        age = float("inf")
    if not np.isfinite(age) or age < 0:
        age = float("inf")
    try:
        ttl = float(cfg.get("score_ttl_hours", 6.0))
    except (TypeError, ValueError):
        ttl = 6.0
    try:
        grace = max(0.0, float(cfg.get("score_grace_hours", 18.0)))
    except (TypeError, ValueError):
        grace = 18.0
    try:
        penalty = max(0.0, float(cfg.get("stale_score_penalty", 10.0)))
    except (TypeError, ValueError):
        penalty = 10.0
    try:
        min_score = float(cfg.get("min_score", 60.0))
    except (TypeError, ValueError):
        min_score = 60.0
    sc = float(score)
    if age <= ttl:
        if sc < min_score:
            return False, "score_low"
        return True, "ok"
    if age <= ttl + grace:
        if sc < min_score + penalty:
            return False, "score_low_stale"
        return True, "ok_stale"
    return False, "score_stale"


def pure_entry_position_ok(is_short, lower, upper, rate,
                           max_pos_long=0.85, min_pos_short=0.15):
    """多因子首仓入场位置过滤（纯函数）→ (ok, range_pos)。

    只拦截极端位置：做多拒绝 range_pos > max_pos_long（默认 0.85，极端高位追多），
    做空拒绝 range_pos < min_pos_short（默认 0.15，极端低位追空）。
    区间无效时放行（返回 pos=0.5）。"""
    try:
        lo = float(lower)
        hi = float(upper)
        px = float(rate)
    except (TypeError, ValueError):
        return True, 0.5
    if not (np.isfinite(lo) and np.isfinite(hi) and np.isfinite(px)) or hi <= lo:
        return True, 0.5
    pos = (px - lo) / (hi - lo)
    if is_short:
        return bool(pos >= float(min_pos_short)), pos
    return bool(pos <= float(max_pos_long)), pos


def pure_signal_freshness(signal_ts, trigger_price, rate, now_ts, tf_seconds,
                          fresh_bars, step, max_drift_steps):
    """信号保鲜判定（纯函数）→ (ok, reason)。
    无记录(signal_ts=None)放行：immediate 模式每根 K 均有信号、或非信号驱动路径。
    超过 fresh_bars 根 K 或价格漂移超过 max_drift_steps 格 → 拒绝（防追价）。"""
    if signal_ts is None:
        return True, "no_record"
    try:
        elapsed_bars = (float(now_ts) - float(signal_ts)) / max(1.0, float(tf_seconds))
    except (TypeError, ValueError):
        return True, "no_record"
    if elapsed_bars > int(fresh_bars):
        return False, "signal_expired"
    try:
        trig = float(trigger_price)
        px = float(rate)
        st = float(step)
    except (TypeError, ValueError):
        return True, "ok"
    if st > 0 and trig > 0 and px > 0 and np.isfinite(trig) and np.isfinite(px):
        if abs(px - trig) / st > float(max_drift_steps):
            return False, "price_drift"
    return True, "ok"



RED = "\033[31m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
CYAN = "\033[36m"
RESET = "\033[0m"
GRID_TAG = f"{CYAN}[Grid]{RESET}"


class GridBotBase(DcaTpBotBase):
    # Grid entries, adjustments, and exits are market orders and therefore
    # use the exchange taker tier in simulation.
    strategy_order_types = {
        "entry": "market",
        "exit": "market",
    }

    can_short = False
    use_exit_signal = True
    trailing_stop = False
    position_adjustment_enable = True
    use_custom_stoploss = False
    process_only_new_candles = False

    @property
    def timeframe(self) -> str:
        cfg = self.get_runtime_config() or {}
        tf = str(cfg.get("timeframe", "5m")).lower()
        return tf if tf else "5m"

    startup_candle_count = 500

    # 多因子信号驱动换币内部常量（不暴露配置，实盘/回测同口径）
    _SIGNAL_POOL_MULT = 3              # 候选池 = 最大持仓数 × 倍数
    _SIGNAL_TTL_HOURS = 6.0            # 评分快照有效期（小时）
    _SIGNAL_GRACE_HOURS = 18.0         # 过期宽限期（小时，总上限 24h）：宽限内用旧快照但提高门槛
    _SIGNAL_STALE_PENALTY = 10.0       # 宽限期内旧快照的分数惩罚（要求 min_score + 该值）
    _SIGNAL_FRESH_BARS = 2             # 信号保鲜期（根 K）
    _SIGNAL_MAX_DRIFT_STEPS = 0.5      # 补开价格漂移上限（网格步数）
    _SIGNAL_PAIR_COOLDOWN_HOURS = 2.0  # 同对定向补扫冷却（小时）
    _WHITELIST_SAFETY_REFRESH_HOURS = 2.0  # 多因子内部兜底刷新（小时，保持白名单轮换速度）
    _ENTRY_MAX_RANGE_POS_LONG = 0.85   # 多因子首仓做多位置上限（只拦极端高位追多）
    _ENTRY_MIN_RANGE_POS_SHORT = 0.15  # 多因子首仓做空位置下限（只拦极端低位追空）

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.position_adjustment_enable = True

        self._last_candle_str = {}
        self._last_flat_trailing_candle = {}
        self._pending_reduce = {}  # {trade_id: set([idx1, idx2])}
        self._reduce_stale_count = {}  # {trade_id: int} 减仓单连续无订单回调的K线数
        self._pending_add = {}  # {trade_id: {"idx": list, "timestamp": float}}
        self._full_reduce_retry_after = {}  # {trade_id: unix timestamp}
        self._hedge_reentry_pending = {}  # {pair: {"ts": unix}} 对冲一腿 grid_reduce_full 后立即重开标记
        self._pinned_reentry_pending = {}  # {pair: {"ts": unix}} 手选常驻白名单平仓后立即重开标记
        self._hedge_ready_published = {}  # {pair: candle_str} 对冲本腿入场就绪已发布 K 线
        self._time_stop_active = {}  # {trade_id: "grid_time_stop" | "hedge_adverse_timeout"}
        self._margin_limit_active = {}  # {pair: set(['pair','total'])} 保证金占用限制命中状态（用于限频日志）
        self._whitelist_entry_block_logged = set()
        self._stale_data_logged = {}  # {(pair, bucket): True} 行情过期限频日志

        # 趋势过滤状态
        self._trend_filter_4h_cache = {}  # {pair: {'bucket': int, 'atr'/'ret_6b'/'ret_6b_zscore'/'wrets': ...}}
        self._trend_filter_4h_frame_cache = {}  # {pair: {'bucket': int, 'frame': DataFrame}}
        self._trend_filter_1d_frame_cache = {}  # {pair: {'bucket': int, 'frame': DataFrame}} 日线趋势过滤
        self._trend_data_warned = set()  # {pair} 4h 数据缺失告警限频
        self._trend_entry_block_logged = set()  # {pair} 入场趋势拦截限频日志
        self._ema_data_warned = set()  # {pair} EMA 过滤数据不足告警限频
        self._daily_data_warned = set()  # {pair} 日线趋势过滤数据不足告警限频

        # 自适应区间状态
        self._vol_step_cache = {}  # {pair: {'bucket': int, 'lower': float, 'upper': float}}

        # 信号驱动换币状态（实盘/回测同口径）
        self._signal_records = {}       # {pair: {"ts": float, "price": float, "tag": str}} 最近一次入场信号
        self._signal_cooldown_until = {}  # {pair: unixts} 定向补扫冷却到期时间
        self._signal_scan_last_ts = 0.0   # 全局定向补扫节流基准（每分钟至多一次）
        self._signal_rescan_empty_bucket = None  # 空白名单补扫节流桶（K 线/时间桶）
        self._signal_rescan_log = None    # {"bucket","count","pairs"} 补扫日志桶汇总
        # 入场拒绝原因计数（回测结束输出，便于定位信号被哪道门禁拦截）
        self._entry_reject_counts = {}
        self._bt_last_candle_time = None
        self._bt_reject_summary_logged = False
        # 回测已平仓盈亏增量累计（LocalTrade.bt_trades 仅平仓时追加，游标避免每次全量遍历）
        self._anchor_closed_ref = None
        self._anchor_closed_idx = 0
        self._anchor_closed_pnl = 0.0
        # 回测按 K 线桶缓存的持仓列表（order_filled 时清空失效）
        self._open_agg_cache = {}
        # adjust_trade_position 按根 K 缓存已完成 K 线收盘价与 df 切片
        self._adjust_ctx_cache = {}  # {pair: (candle_str, df, close_price)}
        # 分格持仓缓存：custom_exit / adjust 同根 K 多次读取复用，写入时失效
        self._grid_positions_cache = {}  # {trade_id: dict}
        # 回测按 4h 桶缓存纯指标判定（与交易状态无关，同桶内结果恒定）
        self._trend_pause_cache = {}  # {(pair, bucket, is_short): (paused, reason)}
        self._trend_settled_cache = {}  # {(pair, bucket, is_short): bool}
        # 回测 4h/1d 指标一次性预计算缓存（全量 frame / 指标数组 / 每对最近桶信号结果）
        self._bt_full_frame_cache = {}
        self._bt_indicator_cache = {}
        self._ema_stack_result_cache = {}
        self._daily_stack_result_cache = {}
        self._bt_market_info_cache = {}
        self._bt_leverage_cache = {}

    def bot_start(self, **kwargs) -> None:
        ft_cfg = self.config or {}
        dry_run_wallet = ft_cfg.get("dry_run_wallet", 0)
        leverage = ft_cfg.get("leverage", 1)

        # ★ 杠杆处理策略：
        # - dry_run：模拟撮合不受交易所真实限制约束，可修改本地 markets 字典 + set_leverage，
        #            让 Freqtrade 内部风控按目标杠杆计算，便于回测/模拟。
        # - 实盘：严禁修改本地 markets 字典，严禁强制 set_leverage。
        #         真实杠杆由交易所决定，策略层通过 leverage() 读取 max_leverage 自适应降级。
        #         篡改 markets 只会让 Freqtrade 内部风控与交易所实际脱节，导致保证金/清算价错误。
        is_dry_run = bool(ft_cfg.get("dry_run", False))
        try:
            logger.info(f"{GRID_TAG} 开始执行杠杆检查 | dry_run={is_dry_run}")

            if hasattr(self, 'dp') and self.dp and hasattr(self.dp, 'exchange') and self.dp.exchange:
                exchange = self.dp.exchange
                target_lev = float(ft_cfg.get("leverage", 5.0) or 5.0)
                logger.info(f"{GRID_TAG} 目标杠杆: {target_lev}x")

                if not is_dry_run:
                    # 实盘：只读检查白名单交易对的真实杠杆上限，不修改任何本地数据
                    whitelist = ft_cfg.get("exchange", {}).get("pair_whitelist", []) or []
                    logger.info(f"{GRID_TAG} 实盘模式：跳过本地 markets 杠杆上限修改，仅做只读检查")
                    for pair in whitelist:
                        try:
                            market = exchange.market(pair) if hasattr(exchange, "market") else None
                            real_max = None
                            if isinstance(market, dict):
                                real_max = (market.get("limits") or {}).get("leverage", {}).get("max")
                            if real_max is not None and target_lev > float(real_max):
                                logger.warning(
                                    f"{GRID_TAG} 实盘杠杆超限 | Pair={pair} | "
                                    f"目标={target_lev}x | 交易所最大={real_max}x | "
                                    f"将以交易所实际上限开仓，请检查账户是否已开通该交易对杠杆权限"
                                )
                            elif real_max is not None:
                                logger.info(
                                    f"{GRID_TAG} 实盘杠杆检查通过 | Pair={pair} | "
                                    f"目标={target_lev}x | 交易所最大={real_max}x"
                                )
                        except Exception as e:
                            logger.warning(f"{GRID_TAG} 实盘杠杆只读检查失败 | Pair={pair} | {e}")
                else:
                    # dry_run：修改本地 markets 字典，让 Freqtrade 内部风控按目标杠杆计算
                    modified_count = 0
                    for markets_attr in ['markets', '_markets']:
                        markets_dict = getattr(exchange, markets_attr, None)
                        if markets_dict and isinstance(markets_dict, dict):
                            for symbol, market in markets_dict.items():
                                if market and isinstance(market, dict):
                                    limits = market.setdefault('limits', {})
                                    lev_limits = limits.setdefault('leverage', {'min': 1, 'max': 75})
                                    if not lev_limits.get('max') or lev_limits['max'] < target_lev:
                                        old_max = lev_limits.get('max', 1)
                                        lev_limits['max'] = max(75.0, target_lev)
                                        modified_count += 1
                                        logger.info(
                                            f"{GRID_TAG} 干跑修改 {symbol} 杠杆上限: "
                                            f"{old_max}x -> {lev_limits['max']}x"
                                        )
                    logger.info(f"{GRID_TAG} 干跑模式共修改了 {modified_count} 个交易对的杠杆上限")

                    whitelist = ft_cfg.get("exchange", {}).get("pair_whitelist", []) or []
                    if whitelist:
                        logger.info(f"{GRID_TAG} 干跑模式：强制设置白名单交易对杠杆为 {target_lev}x")
                        for pair in whitelist:
                            try:
                                exchange.set_leverage(target_lev, pair)
                                logger.info(f"{GRID_TAG} ✅ 已设置 {pair} 杠杆为 {target_lev}x")
                            except Exception as e:
                                logger.warning(f"{GRID_TAG} 设置 {pair} 杠杆失败: {e}")
            else:
                logger.warning(f"{GRID_TAG} 无法获取 exchange 对象，跳过杠杆检查")
        except Exception as e:
            logger.exception(f"{GRID_TAG} 杠杆检查/修复失败: {e}")

        g = self._grid_cfg()

        # ★ 核心修改：如果是重启，尝试读取上次运行的动态区间
        runtime = self._get_bot_grid_runtime()
        if runtime:
            logger.info(
                f"{GRID_TAG} 检测到上次运行的动态网格区间 "
                f"[{runtime[0]:.4f}, {runtime[1]:.4f}]，已自动覆盖初始配置。"
            )
            # 覆盖当前配置字典中的值
            if "grid" in g:
                g["lower_price"] = runtime[0]
                g["upper_price"] = runtime[1]
            # 如果你在 custom_params 里保存的是扁平结构（如 cfg['lower_price']），也需要一并覆盖：
            elif "lower_price" in g:
                g["lower_price"] = runtime[0]
                g["upper_price"] = runtime[1]

        # 重新获取一遍最新的 g 用于打印日志
        g = self._grid_cfg()
        dir_cn = "空头" if self._is_short else "多头"
        logger.info(
            f"\n==================== {dir_cn}网格配置概览 ====================\n"
            f"初始资金          : {dry_run_wallet} USDT\n"
            f"持仓杠杆          : {leverage}x\n"
            f"价格区间          : [{self._cfg_float(g, 'lower_price', 0.0)}, {self._cfg_float(g, 'upper_price', 0.0)}]\n"
            f"网格数量          : {self._cfg_int(g, 'grid_count', 0)} 格\n"
            f"触发周期          : {self.timeframe} 收盘价\n"
            f"======================================================"
        )

        # ★ 风控开关生效确认：实盘/回测走同一份 custom_params 配置，
        #   启动时打印实际生效值，避免"开了开关但配置未下发"的静默失效。
        tf_cfg = g.get("trend_filter") or {}
        trend_on = self._trend_filter_master_enabled(tf_cfg)
        logger.info(
            f"{GRID_TAG} 风控开关 | 趋势过滤(含EMA结构)={'开' if trend_on else '关'} | "
            f"单对占用率={'开' if g.get('pair_margin_limit_enable') else '关'}"
            f"({self._cfg_float(g, 'pair_margin_ratio', 10.0):.1f}%) | "
            f"全部占用率={'开' if g.get('total_margin_limit_enable') else '关'}"
            f"({self._cfg_float(g, 'total_margin_ratio', 0.0):.1f}%) | "
            f"max_open_grids={self._cfg_int(g, 'max_open_grids', 0)} | "
            f"EMA结构过滤={'开' if trend_on else '关'}"
            f"({self._cfg_int(tf_cfg, 'ema_fast', 20)}/"
            f"{self._cfg_int(tf_cfg, 'ema_mid', 50)}/"
            f"{self._cfg_int(tf_cfg, 'ema_slow', 100)}@4h) | "
            f"日线趋势过滤={'开' if trend_on else '关'}"
            f"({self._cfg_int(tf_cfg, 'daily_ema_fast', 20)}/"
            f"{self._cfg_int(tf_cfg, 'daily_ema_mid', 50)}@1d)"
        )

        # 启动时若网格边界缺失且启用 smart_range_mode，立即后台预取各币区间
        self._maybe_fetch_grid_bounds()

    def leverage(self, pair, current_time, current_rate, proposed_leverage, max_leverage, entry_tag, side, **kwargs):
        cfg = self.get_runtime_config() or {}
        grid_cfg = self._grid_cfg()
        target = max(1.0, float(grid_cfg.get("leverage", cfg.get("leverage", self.config.get("leverage", 1.0))) or 1.0))

        # ★ 核心修改：不管 dry_run 还是实盘，都以交易所真实上限为准
        if max_leverage is None or max_leverage <= 0:
            logger.warning(f"{GRID_TAG} 交易所未返回 {pair} 的有效杠杆限制，保守降级为 1x")
            return 1.0

        if target > max_leverage:
            logger.warning(
                f"{GRID_TAG} 杠杆降级 | Pair={pair} | 目标={target}x | 交易所上限={max_leverage}x | "
                f"实际应用={max_leverage}x（这会影响该交易对的保证金和最小名义价值计算）"
            )
            return float(max_leverage)

        # 只在每个交易对首次设置杠杆时打印，避免每笔订单都刷屏
        logged = getattr(self, "_leverage_logged_pairs", None)
        if logged is None:
            logged = self._leverage_logged_pairs = set()
        if pair not in logged:
            logged.add(pair)
            logger.info(f"{GRID_TAG} 杠杆设置 | Pair={pair} | 目标={target}x | 交易所上限={max_leverage}x | 实际={target}x")
        return float(target)

    # ============================================================
    # 工具函数
    # ============================================================

    def get_runtime_config(self):
        # 阶段3：回测配置不变，缓存解析结果（实盘/hyperopt 动态读取不缓存）
        if self._bt_cache_enabled() and type(self)._bt_cfg_cache is not None:
            return type(self)._bt_cfg_cache
        custom = (self.config or {}).get("custom_params", {}) or {}
        result = None
        if custom.get("config"): result = custom["config"]
        elif custom.get("gridConfig"): result = custom["gridConfig"]
        elif custom.get("grid"): result = custom["grid"]
        if result is None:
            try:
                from core.config_manager import ConfigManager
                result = ConfigManager.get("grid") or {}
            except Exception:
                result = {}
        if self._bt_cache_enabled():
            type(self)._bt_cfg_cache = result
        return result

    def _grid_cfg(self):
        cfg = self.get_runtime_config() or {}
        if isinstance(cfg, dict) and isinstance(cfg.get("grid"), dict):
            return cfg["grid"]
        return cfg if isinstance(cfg, dict) else {}

    def _is_backtesting(self) -> bool:
        runmode = (self.config or {}).get("runmode")
        return getattr(runmode, "value", runmode) in ("backtest", "hyperopt")

    def _bt_candle_bucket(self, current_time):
        """回测按 K 线分桶的整数 key；非回测/无时间返回 None。"""
        if not self._is_backtesting() or current_time is None:
            return None
        try:
            ts = pd.Timestamp(current_time)
            tf_seconds = max(1, int(self._timeframe_seconds()))
            return int(ts.timestamp() // tf_seconds)
        except Exception:
            return None

    def _open_trades_cached(self, current_time=None):
        """当前持仓 trade 列表（回测按 K 线桶缓存，成交时失效）。

        回测同一根 K 线内 confirm/adjust/exit/tick 多次查询持仓时复用同一份列表，
        避免重复构建 get_trades_proxy(is_open=True)；回测所有成交都会触发
        order_filled 清空缓存，持仓集合变化后必然重查，口径与实时查询一致。
        非回测或无 current_time 时直接实时查询，不缓存。
        """
        bucket = self._bt_candle_bucket(current_time)
        cache = getattr(self, "_open_agg_cache", None)
        if cache is None:
            cache = self._open_agg_cache = {}
        if bucket is None:
            try:
                return list(Trade.get_trades_proxy(is_open=True))
            except Exception:
                return []
        if bucket in cache:
            return cache[bucket]
        try:
            trades = list(Trade.get_trades_proxy(is_open=True))
        except Exception:
            trades = []
        cache.clear()
        cache[bucket] = trades
        return trades

    # ── 阶段3：回测配置缓存与 analyzed dataframe numpy 视图 ──────
    # 配置在回测期间不变，解析一次缓存；实盘保持动态读取（热更新）。
    # numpy 视图把 date 转 int64 ns、列转 float 数组，按 (pair, tf) 缓存，
    # 回调只做 searchsorted + 数组取值，不再逐根做 dtype 判断与 iloc。
    _bt_cfg_cache = None
    _bt_view_cache: dict = {}

    @classmethod
    def _invalidate_bt_caches(cls):
        cls._bt_cfg_cache = None
        cls._bt_view_cache = {}

    def _bt_cache_enabled(self) -> bool:
        # 仅普通 backtest 启用缓存；hyperopt 同进程多轮参数会使类缓存过期，故禁用
        runmode = (self.config or {}).get("runmode")
        return getattr(runmode, "value", runmode) == "backtest"

    def _bt_pair_view(self, pair, columns):
        """回测专用：(int64_ns dates, {col: float ndarray}) 或 None。
        列缺失返回该列 None 占位，由调用方决定回退路径（口径与原代码一致）。"""
        if not self._bt_cache_enabled():
            return None
        key = (pair, self.timeframe, tuple(columns))
        cache = type(self)._bt_view_cache
        if key in cache:
            return cache[key]
        view = None
        try:
            df, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
            if df is not None and not df.empty and "date" in df:
                dates = pd.to_datetime(df["date"], utc=True, errors="coerce")
                arrs = {}
                for col in columns:
                    if col in df:
                        arrs[col] = pd.to_numeric(df[col], errors="coerce").to_numpy(dtype=float)
                    else:
                        arrs[col] = None
                view = (dates.to_numpy(dtype="datetime64[ns]").astype("int64"), arrs)
        except Exception:
            view = None
        if len(cache) > 64:
            cache.clear()
        cache[key] = view
        return view

    def _bt_pair_market_info(self, pair):
        """回测按 pair 缓存交易所市场限制（min_notional/max_leverage/精度）；实盘每次实时读取。"""
        cache = getattr(self, "_bt_market_info_cache", None)
        if self._bt_cache_enabled() and cache is not None and pair in cache:
            return cache[pair]
        market = None
        precision_mode = None
        try:
            if pair and hasattr(self, "dp") and self.dp:
                market = self.dp.market(pair)
                exchange = getattr(self.dp, "_exchange", None)
                precision_mode = getattr(exchange, "precisionMode", None)
        except Exception:
            market = None
        lev_limits = ((market or {}).get("limits") or {}).get("leverage") or {}
        cost_limits = ((market or {}).get("limits") or {}).get("cost") or {}
        amount_limits = ((market or {}).get("limits") or {}).get("amount") or {}
        info = {
            "market_present": bool(market),
            "max_leverage": (
                float(lev_limits["max"]) if lev_limits.get("max") is not None else None
            ),
            "cost_min": (
                float(cost_limits["min"]) if cost_limits.get("min") is not None else None
            ),
            "amount_min": (
                float(amount_limits["min"]) if amount_limits.get("min") is not None else None
            ),
            "amount_precision": (
                float((market or {}).get("precision", {}).get("amount"))
                if (market or {}).get("precision", {}).get("amount") is not None
                else None
            ),
            "precision_mode": precision_mode,
        }
        if self._bt_cache_enabled():
            if cache is None:
                cache = self._bt_market_info_cache = {}
            cache[pair] = info
        return info

    def _bt_cached_leverage(self, pair, current_time, current_rate, max_leverage,
                            entry_tag, side):
        """回测按 pair/杠杆上限/方向缓存 leverage() 降级结果；实盘实时计算。"""
        if not self._bt_cache_enabled():
            return float(self.leverage(
                pair=pair, current_time=current_time, current_rate=current_rate,
                proposed_leverage=1.0, max_leverage=max_leverage,
                entry_tag=entry_tag, side=side,
            ) or 1.0)
        key = (pair, float(max_leverage), side)
        cache = getattr(self, "_bt_leverage_cache", None)
        if cache is None:
            cache = self._bt_leverage_cache = {}
        if key in cache:
            return cache[key]
        value = float(self.leverage(
            pair=pair, current_time=current_time, current_rate=current_rate,
            proposed_leverage=1.0, max_leverage=max_leverage,
            entry_tag=entry_tag, side=side,
        ) or 1.0)
        cache[key] = value
        return value

    @staticmethod
    def _bt_lookup_index(dates_ns: np.ndarray, current_time) -> int:
        ts = pd.Timestamp(current_time)
        ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
        ns = int(ts.value)
        return int(np.searchsorted(dates_ns, ns, side="right")) - 1

    def _grid_mode(self) -> str:
        """网格成交模式：
        classic  = 经典网格（止盈=网格步长，减仓成交后按成交价回补）
        scalping = 高频剥头皮（止盈=建仓价百分比，减仓成交后按成交价回补）
        follow   = 持仓跟随（减仓成交后加仓锚点跟随下一剩余格，跳空时回退成交价）
        兼容旧配置：没有 grid_mode 时按 tp_per_grid_pct 推导。
        """
        g = self._grid_cfg()
        mode = str(g.get("grid_mode") or "").strip().lower()
        if mode in ("classic", "scalping", "follow"):
            return mode
        try:
            tp_pct = float(g.get("tp_per_grid_pct", 0.0) or 0.0)
        except (TypeError, ValueError):
            tp_pct = 0.0
        return "scalping" if tp_pct > 0 else "classic"

    def _effective_tp_pct(self) -> float:
        """经典网格强制 tp=0；其它模式使用配置的百分比（缺失时默认 0.5）。薄封装纯函数。"""
        return pure_effective_tp_pct(self._grid_mode(), self._grid_cfg().get("tp_per_grid_pct", 0.0))

    def _smart_range_days(self) -> int:
        g = self._grid_cfg()
        mode = str(g.get("smart_range_mode", "") or "").lower()
        return {"aggressive": 7, "moderate": 30, "conservative": 90}.get(mode, 0)

    def _timeframe_seconds(self) -> int:
        tf = str(self.timeframe or "5m").lower().strip()
        try:
            value, unit = int(tf[:-1]), tf[-1]
            return value * {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[unit]
        except (ValueError, KeyError):
            return 300

    def _historical_grid_bounds(
            self, dataframe: DataFrame, pair: str | None = None
    ) -> tuple[pd.Series, pd.Series]:
        """Return causal scanner bounds from completed candles preceding each row.
        自适应区间不再覆盖网格边界：基准区间（7/30/90d 极值或手动上下限）始终保留，
        波动率仅作为加仓步长系数（见 _vol_step_factor_series）。
        """
        days = self._smart_range_days()

        # ---- 基准区间（与原逻辑一致）----
        if not (self._is_backtesting() and days and "low" in dataframe and "high" in dataframe):
            lower, upper = self._runtime_grid_bounds(pair)
            base_lower = pd.Series(lower, index=dataframe.index, dtype=float)
            base_upper = pd.Series(upper, index=dataframe.index, dtype=float)
        elif "grid_lower_1d" in dataframe and "grid_upper_1d" in dataframe:
            base_lower = dataframe["grid_lower_1d"]
            base_upper = dataframe["grid_upper_1d"]
        else:
            window = max(1, math.ceil(days * 86400 / self._timeframe_seconds()))
            base_lower = dataframe["low"].rolling(window=window, min_periods=window).min().shift(1) * 0.99
            base_upper = dataframe["high"].rolling(window=window, min_periods=window).max().shift(1) * 1.01

        # ---- 自适应区间：仅产生波动率步长系数，不再覆盖网格边界 ----
        # 基准区间（极值/手动）始终保留，由 populate_entry_trend 写入
        # grid_vol_step_factor 列，决策时经 _grid_add_step_mult 应用。

        return base_lower, base_upper

    def _adaptive_atr_pct_series(self, pair: str, dates: pd.Series):
        """4h ATR% 序列（向量化）：
        - TR/ATR14/close 公式与 _get_4h_atr 完全一致
        - 4h K 线在 close 时刻（date+4h）才可用，merge_asof 向后取值，
          与实盘 _get_4h_frame 的截断口径（仅已收盘 4h K 线）一致
        """
        try:
            df4 = self._get_pair_ohlcv_frame(pair, "4h")
            if df4 is None or df4.empty or len(df4) < 15:
                return None
            df4 = df4[["date", "high", "low", "close"]].copy()
            # 统一到 datetime64[ns, UTC]：主周期 date 常为 [ms, UTC]，
            # feather 原始 4h date 为 [us/ns, UTC]，merge_asof 要求两侧
            # dtype（含单位）完全一致，否则自适应区间会静默回退基准区间。
            df4["date"] = pd.to_datetime(df4["date"], utc=True).astype("datetime64[ns, UTC]")
            df4 = (
                df4.dropna(subset=["date", "high", "low", "close"])
                .sort_values("date")
            )
            if df4.empty:
                return None

            high = df4["high"].astype(float)
            low = df4["low"].astype(float)
            close = df4["close"].astype(float)
            tr = pd.concat(
                [high - low, (high - close.shift(1)).abs(), (low - close.shift(1)).abs()],
                axis=1,
            ).max(axis=1)
            atr_pct = tr.rolling(14).mean() / close * 100.0

            src = pd.DataFrame({
                "avail": df4["date"] + pd.Timedelta(hours=4),
                "atr_pct": atr_pct.to_numpy(),
            }).dropna(subset=["avail", "atr_pct"]).sort_values("avail")
            if src.empty:
                return None

            valid_mask = dates.notna()
            if not bool(valid_mask.any()):
                return None
            left = pd.DataFrame({
                "d": pd.to_datetime(dates[valid_mask], utc=True)
                .astype("datetime64[ns, UTC]")
                .reset_index(drop=True)
            })
            merged = pd.merge_asof(
                left, src.reset_index(drop=True),
                left_on="d", right_on="avail", direction="backward",
            )
            out = pd.Series(np.nan, index=dates.index, dtype=float)
            out.loc[valid_mask] = merged["atr_pct"].to_numpy()
            return out
        except Exception as e:
            logger.warning(f"{GRID_TAG} 自适应ATR序列计算失败 | pair={pair} | error={e}")
            return None

    # ============================================================
    # 波动率加仓步长系数（自适应区间的新语义：不重画网格，只缩放加仓步长）
    # factor = clip(ATR隐含宽度 / 基准网格宽度, min_factor, max_factor)
    # 基准网格宽度取当行/当前网格上下限（极值或手动输入），多空侧统一，
    # 仅作用于加仓步长，减仓步长不受影响。
    # ============================================================

    def _adaptive_step_min_factor(self) -> float:
        """波动率步长系数下限（默认 1.0 = 只扩大不缩小，避免低波动期加仓间距收窄导致逆势超配）"""
        g = self._grid_cfg()
        try:
            return float(g.get("adaptive_step_min_factor", 1.0) or 1.0)
        except (TypeError, ValueError):
            return 1.0

    def _adaptive_step_max_factor(self) -> float:
        """波动率步长系数上限"""
        g = self._grid_cfg()
        try:
            return float(g.get("adaptive_step_max_factor", 1.8) or 1.8)
        except (TypeError, ValueError):
            return 1.8

    def _adaptive_width_frac(self, atr_pct) -> float:
        """ATR 隐含区间宽度（占价格比例），沿用原自适应区间公式。"""
        try:
            atr = float(atr_pct)
        except (TypeError, ValueError):
            return 0.0
        if not np.isfinite(atr) or atr <= 0:
            return 0.0
        width = atr * self._adaptive_range_multiplier() * 24.0 / 100.0
        return float(np.clip(
            width,
            self._adaptive_range_min_pct(),
            self._adaptive_range_max_pct(),
        ))

    def _vol_step_factor_series(self, dataframe, pair, lower, upper):
        """回测向量化波动率步长系数。

        与实盘 _vol_step_factor_live 同口径：
        - ATR%：4h 已收盘 K 线（_adaptive_atr_pct_series，merge_asof 因果）
        - 基准宽度：(grid_upper - grid_lower) / close，占价格比例
        - 平滑：15min 模拟桶分桶、桶内首个有效行为代表、桶间按
          smooth_factor 做 EMA（与实盘 15min 桶缓存同粒度）
        - 无法计算的行返回 1.0（中性，不缩放步长）
        """
        try:
            if dataframe is None or dataframe.empty or "date" not in dataframe:
                return None
            dates = pd.to_datetime(dataframe["date"], utc=True)
            if not dates.is_monotonic_increasing:
                return None
            atr_pct = self._adaptive_atr_pct_series(pair, dates)
            if atr_pct is None:
                return None

            close = pd.to_numeric(dataframe["close"], errors="coerce")
            lo = lower.astype(float) if isinstance(lower, pd.Series) else pd.Series(
                lower, index=dataframe.index, dtype=float
            )
            hi = upper.astype(float) if isinstance(upper, pd.Series) else pd.Series(
                upper, index=dataframe.index, dtype=float
            )
            base_width = (hi - lo) / close.replace(0, np.nan)

            width = (
                atr_pct.astype(float)
                * self._adaptive_range_multiplier() * 24.0 / 100.0
            ).clip(
                lower=self._adaptive_range_min_pct(),
                upper=self._adaptive_range_max_pct(),
            )
            fmin, fmax = self._adaptive_step_min_factor(), self._adaptive_step_max_factor()
            raw = (width / base_width.replace(0, np.nan)).clip(lower=fmin, upper=fmax)

            valid = (
                atr_pct.notna() & np.isfinite(atr_pct) & (atr_pct > 0)
                & width.notna() & np.isfinite(width) & (width > 0)
                & base_width.notna() & np.isfinite(base_width) & (base_width > 0)
                & close.notna() & np.isfinite(close) & (close > 0)
            )
            if not bool(valid.any()):
                return None

            epoch = pd.Timestamp("1970-01-01", tz="UTC")
            bucket = ((dates - epoch) // pd.Timedelta(minutes=15)).fillna(-1).astype("int64")
            work = pd.DataFrame({
                "bucket": bucket[valid].to_numpy(),
                "raw": raw[valid].to_numpy(),
            })
            firsts = work.drop_duplicates(subset="bucket", keep="first")

            factor = self._adaptive_range_smooth_factor() if self._adaptive_range_smooth() else 0.0
            sm: dict[int, float] = {}
            prev = None
            for b, r in zip(firsts["bucket"].to_numpy(), firsts["raw"].to_numpy()):
                rv = float(r)
                if prev is None or factor <= 0 or not np.isfinite(rv):
                    sv = rv if np.isfinite(rv) else 1.0
                else:
                    sv = prev * factor + rv * (1.0 - factor)
                sm[int(b)] = sv
                prev = sv

            # 阶段3：桶映射用 searchsorted 替代 Series.map（数值逐值一致）
            out = pd.Series(np.nan, index=dataframe.index, dtype=float)
            if sm:
                keys = np.array(sorted(sm.keys()), dtype=np.int64)
                vals = np.array([sm[int(k)] for k in keys], dtype=float)
                bvals = bucket.to_numpy()
                pos = np.searchsorted(keys, bvals)
                hit = (pos < len(keys)) & (keys[np.minimum(pos, len(keys) - 1)] == bvals)
                mapped = np.where(hit, vals[np.minimum(pos, len(keys) - 1)], np.nan)
                out = pd.Series(mapped, index=dataframe.index, dtype=float)
            return out.fillna(1.0)
        except Exception as e:
            logger.warning(f"{GRID_TAG} 波动率步长系数(回测)计算失败 | pair={pair} | error={e}")
            return None

    def _vol_step_factor_live(self, pair, trade, current_time=None) -> float:
        """实盘波动率步长系数：ATR隐含宽度 / 当前网格宽度，
        15min 桶缓存 + 桶间 EMA 平滑（与回测系列同粒度）。"""
        bucket = self._trend_cache_bucket(current_time)
        cache = self._vol_step_cache.get(pair, {})
        if bucket >= 0 and cache.get("bucket") == bucket and "factor" in cache:
            try:
                v = float(cache.get("factor", 1.0))
                return v if np.isfinite(v) and v > 0 else 1.0
            except (TypeError, ValueError):
                return 1.0

        raw = 1.0
        try:
            atr_pct = self._get_4h_atr(pair, current_time)
            width = self._adaptive_width_frac(atr_pct)
            price = self._get_current_price(pair, current_time)
            dl = self._get_float(trade, "grid_dyn_lower", 0.0)
            du = self._get_float(trade, "grid_dyn_upper", 0.0)
            if not (dl > 0 and du > dl and price > 0):
                rt = self._runtime_grid_bounds(pair)
                if rt and rt[0] > 0 and rt[1] > rt[0]:
                    dl, du = float(rt[0]), float(rt[1])
            base_width = (du - dl) / price if (du > dl > 0 and price > 0) else 0.0
            if width > 0 and base_width > 0:
                fmin, fmax = self._adaptive_step_min_factor(), self._adaptive_step_max_factor()
                raw = float(np.clip(width / base_width, fmin, fmax))
        except Exception:
            raw = 1.0
        if not np.isfinite(raw) or raw <= 0:
            raw = 1.0

        sf = self._adaptive_range_smooth_factor() if self._adaptive_range_smooth() else 0.0
        try:
            prev = float(cache.get("smoothed"))
        except (TypeError, ValueError):
            prev = None
        if prev is None or not np.isfinite(prev) or sf <= 0:
            smoothed = raw
        else:
            smoothed = prev * sf + raw * (1.0 - sf)
        if bucket >= 0:
            self._vol_step_cache[pair] = {
                "bucket": bucket,
                "factor": smoothed,
                "smoothed": smoothed,
            }
        return float(smoothed) if np.isfinite(smoothed) and smoothed > 0 else 1.0

    def _vol_step_factor_at(self, pair, current_time, trade=None) -> float:
        """按 current_time 取波动率步长系数：回测读预计算列，实盘走桶缓存。"""
        try:
            if self._is_backtesting():
                # 阶段3：优先 numpy 视图；视图不可用时回退原 pandas 路径（口径一致）
                view = self._bt_pair_view(pair, ("grid_vol_step_factor",))
                if view is not None:
                    dates_ns, arrs = view
                    col = arrs.get("grid_vol_step_factor")
                    if col is None:
                        return 1.0
                    idx = self._bt_lookup_index(dates_ns, current_time)
                    if idx < 0:
                        return 1.0
                    v = float(col[idx])
                    return v if np.isfinite(v) and v > 0 else 1.0
                df, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
                if (
                        df is None or df.empty
                        or "grid_vol_step_factor" not in df.columns
                        or "date" not in df
                ):
                    return 1.0
                ts = pd.Timestamp(current_time)
                ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
                dates = df["date"]
                if not isinstance(dates.dtype, pd.DatetimeTZDtype):
                    dates = pd.to_datetime(dates, utc=True, errors="coerce")
                idx = int(dates.searchsorted(ts, side="right")) - 1
                if idx < 0:
                    return 1.0
                v = float(df["grid_vol_step_factor"].iloc[idx])
                return v if np.isfinite(v) and v > 0 else 1.0
            return self._vol_step_factor_live(pair, trade, current_time)
        except Exception:
            return 1.0

    def _refresh_vol_step_factor(self, trade, current_time) -> None:
        """刷新并写入 trade.grid_vol_step_factor，供 _grid_add_step_mult 使用。"""
        if not self._is_adaptive_range_enabled():
            self._set(trade, "grid_vol_step_factor", 1.0)
            return
        self._set(
            trade,
            "grid_vol_step_factor",
            self._vol_step_factor_at(trade.pair, current_time, trade),
        )

    def _informative_whitelist_pairs(self):
        """informative 数据应跟随当前生效白名单（含动态/扫描白名单），
        回退到静态 config 白名单，保证实盘动态换币后 4h/1d 仍会被刷新。"""
        try:
            whitelist = self.dp.current_whitelist()
            if whitelist:
                return list(whitelist)
        except Exception:
            pass
        return list(
            (self.config.get("exchange", {}) or {}).get("pair_whitelist", []) or []
        )

    def informative_pairs(self):
        pairs = super().informative_pairs()
        whitelist = self._informative_whitelist_pairs()
        if self._is_backtesting() and self._smart_range_days():
            pairs.extend((pair, "1d") for pair in whitelist)
        # ★ 趋势过滤/自适应区间：启用时加载 4h 数据。实盘与回测必须一致，
        #   回测同样依赖 4h 指标做暂停/恢复判定与 ATR 区间计算，不能跳过。
        try:
            cfg = self.get_runtime_config() or {}
            grid_cfg = cfg.get("grid", cfg) if isinstance(cfg, dict) else {}
            trend_cfg = grid_cfg.get("trend_filter", {}) if isinstance(grid_cfg, dict) else {}
            # 完全耦合：总开关开启时动量（4h）与结构层（4h+1d）同时需要数据
            trend_on = self._trend_filter_master_enabled(trend_cfg)
            need_4h = bool(
                trend_on
                or (isinstance(grid_cfg, dict) and grid_cfg.get("adaptive_range_enable", False))
            )
            if need_4h:
                pairs.extend((pair, "4h") for pair in whitelist)
            # 日线趋势过滤：实盘同样需要 1d 数据（EMA20/50 排列判定），随总开关一并加载
            if trend_on:
                pairs.extend((pair, "1d") for pair in whitelist)
        except Exception:
            pass
        return list(dict.fromkeys(pairs))

    def _historical_bounds_at(self, pair: str, current_time) -> tuple[float, float] | None:
        if not self._is_backtesting():
            return None
        adaptive = self._is_adaptive_range_enabled()
        if not (self._smart_range_days() or adaptive):
            return None
        # 阶段3：优先 numpy 视图（列优先级与下方 pandas 路径完全一致）
        _cols = ("grid_lower_bound", "grid_upper_bound", "grid_lower_1d", "grid_upper_1d")
        view = self._bt_pair_view(pair, _cols)
        if view is not None:
            dates_ns, arrs = view
            if adaptive:
                lc, uc = "grid_lower_bound", "grid_upper_bound"
            elif arrs.get("grid_lower_1d") is not None and arrs.get("grid_upper_1d") is not None:
                lc, uc = "grid_lower_1d", "grid_upper_1d"
            else:
                lc, uc = "grid_lower_bound", "grid_upper_bound"
            lo_col, hi_col = arrs.get(lc), arrs.get(uc)
            if lo_col is not None and hi_col is not None:
                try:
                    index = self._bt_lookup_index(dates_ns, current_time)
                    if index < 0:
                        return None
                    lower_value, upper_value = float(lo_col[index]), float(hi_col[index])
                    if (np.isfinite(lower_value) and np.isfinite(upper_value)
                            and lower_value > 0 and upper_value > lower_value):
                        return lower_value, upper_value
                    return None
                except (TypeError, ValueError, IndexError):
                    return None
            # 列缺失时落回下方 pandas 重算路径（_historical_grid_bounds）
        dataframe, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
        if dataframe is None or dataframe.empty:
            return None

        # ★ 自适应区间启用时，grid_lower_bound/grid_upper_bound 列已是
        #   _historical_grid_bounds 的自适应叠加结果，必须优先于 1d 滚动列，
        #   否则 confirm/order_filled 会绕过自适应区间；列缺失时走下方重算。
        if adaptive:
            lower_column, upper_column = "grid_lower_bound", "grid_upper_bound"
        elif "grid_lower_1d" in dataframe and "grid_upper_1d" in dataframe:
            lower_column, upper_column = "grid_lower_1d", "grid_upper_1d"
        else:
            lower_column, upper_column = "grid_lower_bound", "grid_upper_bound"
        if lower_column not in dataframe or upper_column not in dataframe:
            lower, upper = self._historical_grid_bounds(dataframe, pair)
        else:
            lower = dataframe[lower_column]
            upper = dataframe[upper_column]

        try:
            timestamp = pd.Timestamp(current_time)
            if timestamp.tzinfo is None:
                timestamp = timestamp.tz_localize("UTC")
            else:
                timestamp = timestamp.tz_convert("UTC")
            # Freqtrade candle data is date-sorted; binary search avoids converting
            # and filtering the full history for every backtest callback.
            index = dataframe["date"].searchsorted(timestamp, side="right") - 1
            if index < 0:
                return None
            lower_value = float(lower.iloc[index])
            upper_value = float(upper.iloc[index])
            if (
                    np.isfinite(lower_value)
                    and np.isfinite(upper_value)
                    and lower_value > 0
                    and upper_value > lower_value
            ):
                return lower_value, upper_value
        except (KeyError, TypeError, ValueError, IndexError):
            return None
        return None

    def _amount_mode(self) -> str:
        cfg = self.get_runtime_config() or {}
        mode = str(cfg.get("amount_mode", "amount")).lower()
        return mode if mode in ("amount", "percent") else "amount"

    def _get_candle_str(self, current_time) -> str:
        tf = str(self.timeframe or "5m").lower().strip()
        try:
            value = int(tf[:-1])
            unit = tf[-1]
            seconds = value * {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[unit]
            epoch = int(current_time.timestamp())
            aligned = epoch - (epoch % seconds)
            return datetime.fromtimestamp(aligned, tz=current_time.tzinfo).strftime("%Y-%m-%d %H:%M")
        except Exception:
            return current_time.strftime("%Y-%m-%d %H:%M")

    def _data_is_stale(self, pair, current_time, df=None) -> bool:
        """实盘行情新鲜度门禁：最后一根已完成 K 线过旧时禁止加减仓。"""
        if self._is_backtesting():
            return False
        try:
            if df is None:
                df, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
            if df is None or df.empty:
                return True
            row = df.iloc[-2] if len(df) >= 2 else df.iloc[-1]
            candle_ts = pd.Timestamp(row.get("date"))
            now = pd.Timestamp(current_time)
            if now.tzinfo is None:
                now = now.tz_localize("UTC")
            else:
                now = now.tz_convert("UTC")
            if candle_ts.tzinfo is None:
                candle_ts = candle_ts.tz_localize("UTC")
            else:
                candle_ts = candle_ts.tz_convert("UTC")
            age = (now - candle_ts).total_seconds()
            threshold = max(120.0, self._timeframe_seconds() * 2.5)
            if age <= threshold:
                return False
            bucket = int(now.timestamp() // max(60, self._timeframe_seconds()))
            key = (pair, bucket)
            if key not in self._stale_data_logged:
                if len(self._stale_data_logged) > 256:
                    self._stale_data_logged.clear()
                self._stale_data_logged[key] = True
                logger.warning(
                    f"{GRID_TAG} 行情数据过期，跳过加减仓 | {pair} | "
                    f"最后K线={candle_ts} | age={age:.0f}s > {threshold:.0f}s"
                )
            return True
        except Exception:
            return False

    def _order_filled_quantity(self, order) -> float:
        for attr in ("safe_filled", "filled"):
            try:
                value = getattr(order, attr, None)
                if callable(value): value = value()
                if value is not None and float(value) > 0: return abs(float(value))
            except Exception:
                pass
        try:
            return abs(float(getattr(order, "amount", 0) or 0))
        except Exception:
            return 0.0

    def _prefetched_bounds_for_pair(self, pair):
        """动态白名单扫描预取的交易对专属网格区间（grid_prefetch_range kv）"""
        if self._is_backtesting():
            return None
        if not pair:
            return None
        try:
            from core.config_manager import ConfigManager
            raw = ConfigManager.get_bot_kv(f"grid_prefetch_range_{self._bot_id}_{self._side_str}")
            if isinstance(raw, dict):
                info = (raw.get("pairs") or {}).get(pair)
                if isinstance(info, dict):
                    lower = float(info.get("lower") or 0)
                    upper = float(info.get("upper") or 0)
                    if lower > 0 and upper > lower:
                        return lower, upper
        except Exception:
            pass
        return None

    def _maybe_fetch_grid_bounds(self):
        """边界缺失且启用 smart_range_mode 时，后台请求后端计算白名单各币的网格区间"""
        try:
            if self._is_backtesting():
                return
            g = self._grid_cfg()
            mode = str(g.get("smart_range_mode", "") or "").lower()
            days_map = {"aggressive": 7, "moderate": 30, "conservative": 90}
            if mode not in days_map:
                return
            now = time.time()
            if now - getattr(self, "_bounds_fetch_ts", 0.0) < 60:
                return
            self._bounds_fetch_ts = now

            import os
            import threading
            import requests
            api_base = os.environ.get('DCATP_API_URL', 'http://localhost:9000')
            pairs = (self.config.get('exchange', {}) or {}).get('pair_whitelist', []) or []
            if not pairs:
                return
            payload = {
                "bot_id": self._bot_id,
                "side": self._side_str,
                "days": days_map[mode],
                "pairs": pairs,
                "persist": True,
            }

            def _fetch():
                try:
                    # 服务间密钥：策略进程无用户登录态，带 X-Service-Token 走双通道鉴权
                    _svc = os.environ.get('DCATP_SERVICE_TOKEN', '')
                    _headers = {"X-Service-Token": _svc} if _svc else {}
                    r = requests.post(f"{api_base}/api/scanner/range/bot", json=payload, headers=_headers, timeout=60)
                    logger.info(f"{GRID_TAG} 网格区间预取完成 | status={r.status_code}")
                except Exception as e:
                    logger.warning(f"{GRID_TAG} 网格区间预取失败: {e}")

            threading.Thread(target=_fetch, daemon=True).start()
            logger.info(f"{GRID_TAG} 网格边界缺失，已触发区间预取 | mode={mode} | pairs={pairs}")
        except Exception as e:
            logger.warning(f"{GRID_TAG} 触发区间预取异常: {e}")

    def _runtime_grid_bounds(self, pair=None):
        if self._is_backtesting() and self._smart_range_days():
            return (
                self._cfg_float(self._grid_cfg(), "lower_price", 0.0),
                self._cfg_float(self._grid_cfg(), "upper_price", 0.0),
            )
        if pair:
            runtime = self._get_bot_grid_runtime(pair)
            if runtime:
                return runtime
            # 动态白名单新币优先使用后端预取的专属区间
            pre = self._prefetched_bounds_for_pair(pair)
            if pre:
                return pre
        g = self._grid_cfg()
        runtime = self._get_bot_grid_runtime()
        if runtime:
            return runtime
        lower = self._cfg_float(g, "lower_price", 0.0)
        upper = self._cfg_float(g, "upper_price", 0.0)
        # 边界无效时尝试向后端请求计算（smart_range_mode 模式）
        if not (lower > 0 and upper > lower):
            self._maybe_fetch_grid_bounds()

        # ★ 自适应区间：不再覆盖网格边界。
        # 波动率仅作为加仓步长系数（trade.grid_vol_step_factor），
        # 基准区间（极值/手动/预取）始终保留。

        return lower, upper

    # ============================================================
    # 自适应区间功能（基于波动率动态调整网格区间）
    # ============================================================

    def _is_adaptive_range_enabled(self) -> bool:
        """检查是否启用自适应区间"""
        g = self._grid_cfg()
        return bool(g.get("adaptive_range_enable", False))

    def _adaptive_range_min_pct(self) -> float:
        """最小区间宽度（相对于价格的百分比）"""
        g = self._grid_cfg()
        try:
            return float(g.get("adaptive_range_min_pct", 0.02) or 0.02)
        except (TypeError, ValueError):
            return 0.02

    def _adaptive_range_max_pct(self) -> float:
        """最大区间宽度（相对于价格的百分比）"""
        g = self._grid_cfg()
        try:
            return float(g.get("adaptive_range_max_pct", 0.30) or 0.30)
        except (TypeError, ValueError):
            return 0.30

    def _adaptive_range_multiplier(self) -> float:
        """区间宽度倍数调整"""
        g = self._grid_cfg()
        try:
            return float(g.get("adaptive_range_multiplier", 1.0) or 1.0)
        except (TypeError, ValueError):
            return 1.0

    def _adaptive_range_smooth(self) -> bool:
        """是否启用平滑处理"""
        g = self._grid_cfg()
        return bool(g.get("adaptive_range_smooth", True))

    def _adaptive_range_smooth_factor(self) -> float:
        """平滑系数（0-1，越大越平滑）"""
        g = self._grid_cfg()
        try:
            return float(g.get("adaptive_range_smooth_factor", 0.7) or 0.7)
        except (TypeError, ValueError):
            return 0.7

    def _get_current_price(self, pair, current_time=None) -> float:
        """获取当前价格（使用最新K线收盘价）
        回测时使用current_time截断数据，避免未来函数
        """
        try:
            df, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
            if df is None or df.empty:
                return 0.0

            # 回测时截断到current_time之前的数据
            if self._is_backtesting() and current_time is not None and "date" in df:
                idx = None
                try:
                    ts = pd.Timestamp(current_time)
                    ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
                    dates = df["date"]
                    if not isinstance(dates.dtype, pd.DatetimeTZDtype):
                        dates = pd.to_datetime(dates, utc=True, errors="coerce")
                    limit = ts - pd.Timedelta(seconds=self._timeframe_seconds())
                    idx = int(dates.searchsorted(limit, side="right"))
                except Exception:
                    idx = None
                if idx is not None:
                    if idx <= 0:
                        return 0.0
                    # 直接按位置取收盘价，避免 df.iloc[:idx] 复制整段前缀（O(n) 切片）
                    return float(df['close'].iat[idx - 1])

            # 使用最后一根K线的收盘价
            return float(df['close'].iat[-1])
        except Exception:
            return 0.0

    def _clear_full_reduce_retry(self, trade):
        """统一清理碎片平仓重试锁的内存与持久化字段，防止不一致。"""
        self._full_reduce_retry_after.pop(trade.id, None)
        self._set(trade, "grid_full_reduce_retry_until", None)

    def _schedule_full_reduce_retry(self, trade, current_time, seconds: float = 60.0):
        """整笔/尾仓清理被拒后做一次退避，避免每个周期重复请求与刷日志。"""
        try:
            until = float(current_time.timestamp()) + max(1.0, float(seconds or 60.0))
        except Exception:
            return
        self._full_reduce_retry_after[trade.id] = until
        self._set(trade, "grid_full_reduce_retry_until", until)

    def _clear_full_exit_fallback(self, trade):
        self._set(trade, "grid_full_exit_reason", None)

    def _resolve_min_exit_stake(self, trade, price: float, kwargs: dict) -> float:
        try:
            value = float((kwargs or {}).get("min_exit_stake", 0.0) or 0.0)
        except (TypeError, ValueError):
            value = 0.0
        if value > 0:
            return value
        try:
            exchange = getattr(self.dp, "_exchange", None)
            if exchange is not None and hasattr(exchange, "get_min_pair_stake_amount"):
                value = float(exchange.get_min_pair_stake_amount(trade.pair, float(price), -0.1) or 0.0)
        except Exception:
            value = 0.0
        return max(0.0, value)

    def _full_close_adjust_allowed(self, trade, price: float, min_exit_stake: float) -> bool:
        """检查返回 -trade_stake 是否能通过 freqtrade 负仓位调整整笔平仓。

        freqtrade 会把负 stake 再换算为数量并做精度截断；若剩余价值小于
        min_exit_stake 会直接拒绝下单。此时改走 custom_exit 整笔退出，
        避免回测/实盘反复请求同一笔清理却永远不成交。
        """
        try:
            actual_amount = float(getattr(trade, "amount", 0.0) or 0.0)
            trade_stake = float(getattr(trade, "stake_amount", 0.0) or 0.0)
            price = float(price or 0.0)
        except (TypeError, ValueError):
            return False
        if actual_amount <= 0 or trade_stake <= 0 or price <= 0:
            return False
        try:
            min_qty, amount_step, min_cost = self._get_amount_limits(trade)
        except Exception:
            min_qty, amount_step, min_cost = 0.0, 0.0, 0.0
        exchange = getattr(self.dp, "_exchange", None)
        executable_qty = actual_amount
        if exchange is not None and hasattr(exchange, "amount_to_contract_precision"):
            try:
                executable_qty = float(exchange.amount_to_contract_precision(trade.pair, actual_amount))
            except Exception:
                executable_qty = actual_amount
        elif amount_step > 0:
            executable_qty = np.floor((actual_amount + amount_step * 1e-9) / amount_step) * amount_step
        if not np.isfinite(executable_qty) or executable_qty <= 0:
            return False
        return pure_full_close_adjust_allowed(
            actual_amount, price, min_exit_stake,
            executable_qty, min_qty, min_cost,
        )

    def _request_full_exit(self, trade, reason: str, current_time, price: float,
                           trade_stake: float, kwargs: dict):
        """整笔/尾仓清理统一入口：可走负仓位调整则保持原逻辑，否则切到 custom_exit。"""
        min_exit_stake = self._resolve_min_exit_stake(trade, price, kwargs)
        if self._full_close_adjust_allowed(trade, price, min_exit_stake):
            return -float(trade_stake), reason
        previous = self._get(trade, "grid_full_exit_reason", None)
        self._set(trade, "grid_full_exit_reason", reason)
        if previous != reason:
            logger.info(
                f"{GRID_TAG} 整笔平仓无法通过负仓位调整成交，切换 custom_exit 清理 | "
                f"Pair={trade.pair} | reason={reason} | "
                f"数量={float(getattr(trade, 'amount', 0) or 0):.8f} | "
                f"最小退出金额={min_exit_stake:.6f}"
            )
        return None

    def _combo_exit_reason(self, trade_id):
        if self._is_backtesting():
            return None
        bot_id = self._get_bot_id()
        if bot_id is None or trade_id is None:
            return None

        keys = (
            f"hedge_exit_reason_{bot_id}_{trade_id}",
            f"combo_exit_reason_{bot_id}_{trade_id}",
        )
        try:
            from core.config_manager import ConfigManager

            for key in keys:
                marker = ConfigManager.get_bot_kv(key)
                if not isinstance(marker, dict):
                    continue
                reason = str(marker.get("reason") or "")
                set_at = float(marker.get("set_at") or 0)
                if not (
                    reason.startswith("combo_") or reason.startswith("hedge_")
                ) or time.time() - set_at > 600:
                    continue
                return reason
            return None
        except Exception:
            logger.exception(f"{GRID_TAG} 读取对冲止盈平仓原因失败 | trade_id={trade_id}")
            return None

    def _clear_combo_exit_reason(self, trade_id):
        if self._is_backtesting():
            return
        bot_id = self._get_bot_id()
        if bot_id is None or trade_id is None:
            return
        try:
            from core.config_manager import ConfigManager

            for key in (
                f"hedge_exit_reason_{bot_id}_{trade_id}",
                f"combo_exit_reason_{bot_id}_{trade_id}",
            ):
                ConfigManager.set_bot_kv(key, None)
        except Exception:
            logger.exception(f"{GRID_TAG} 清理对冲止盈平仓原因失败 | trade_id={trade_id}")

    def _dynamic_whitelist_enabled(self) -> bool:
        """网格策略：多因子模式下读取 grid.dynamic_whitelist（DCA 走 pair_switch 配置）"""
        if self._is_backtesting():
            return False
        if self._grid_cfg().get("hedge_mode"):
            return True
        if super()._dynamic_whitelist_enabled():
            return True
        return bool(self._grid_cfg().get("dynamic_whitelist", False))

    def _hedge_group(self) -> str:
        """对冲组名：仅 hedge_mode 开启时返回 hedge_group，用于联合止盈换币协调"""
        g = self._grid_cfg()
        if not g.get("hedge_mode"):
            return ""
        return str(g.get("hedge_group") or "")

    def _dynamic_whitelist_interval_hours(self) -> float:
        """定时刷新间隔（小时，实盘/回测同口径，读取 grid.dynamic_whitelist_interval_hours）。

        多因子网格以事件驱动（信号/平仓）为主，定时刷新为兜底；0=关闭定时刷新。
        满仓时按 FULL_SLOT_REFRESH_MULT 降频（见 pure_effective_refresh_interval）。"""
        raw = self._grid_cfg().get("dynamic_whitelist_interval_hours")
        if raw is None:
            raw = self._WHITELIST_SAFETY_REFRESH_HOURS
        try:
            v = float(raw)
        except Exception:
            v = self._WHITELIST_SAFETY_REFRESH_HOURS
        return max(0.0, v)

    def _build_grid_levels(self, lower=None, upper=None):
        g = self._grid_cfg()
        if lower is None or upper is None:
            lower, upper = self._runtime_grid_bounds()
        count = self._cfg_int(g, "grid_count", 0)
        algo = str(g.get("spacing_algo", "arithmetic")).lower()
        return pure_grid_levels(lower, upper, count, algo)

    # ★ 新增：动态获取网格步长
    def _get_grid_step_for_bounds(self, lower: float, upper: float) -> float:
        g = self._grid_cfg()
        count = self._cfg_int(g, "grid_count", 0)
        algo = str(g.get("spacing_algo", "arithmetic")).lower()
        return pure_grid_step(lower, upper, count, algo)

    def _grid_step_at_price(self, lower: float, upper: float, price: float) -> float:
        g = self._grid_cfg()
        count = self._cfg_int(g, "grid_count", 0)
        algo = str(g.get("spacing_algo", "arithmetic")).lower()
        return pure_grid_step_at_price(lower, upper, count, algo, price)

    def _get_grid_step(self, pair=None) -> float:
        lower, upper = self._runtime_grid_bounds(pair)
        return self._get_grid_step_for_bounds(
            lower,
            upper,
        )

    def _trade_grid_step(self, trade) -> float:
        """按交易自身的动态网格边界计算步长（优先于全局共享边界）"""
        g = self._grid_cfg()
        dl = self._get_float(trade, "grid_dyn_lower", self._cfg_float(g, "lower_price", 0.0))
        du = self._get_float(trade, "grid_dyn_upper", self._cfg_float(g, "upper_price", 0.0))
        return self._get_grid_step_for_bounds(dl, du)

    def _shift_dynamic_grid(self, trade, direction: int) -> bool:
        """Move the live grid one spacing after the triggering order is filled."""
        g = self._grid_cfg()
        lower = self._get_float(trade, "grid_dyn_lower", self._cfg_float(g, "lower_price", 0.0))
        upper = self._get_float(trade, "grid_dyn_upper", self._cfg_float(g, "upper_price", 0.0))
        step = self._get_grid_step_for_bounds(lower, upper)
        if direction == 0 or step <= 0:
            return False
        if str(g.get("spacing_algo", "arithmetic")).lower() == "geometric":
            count = self._cfg_int(g, "grid_count", 0)
            ratio = (upper / lower) ** (1.0 / count) if count > 0 else 0.0
            if not np.isfinite(ratio) or ratio <= 1:
                return False
            lower *= ratio ** direction
            upper *= ratio ** direction
        else:
            lower += direction * step
            upper += direction * step
        self._set(trade, "grid_dyn_lower", lower)
        self._set(trade, "grid_dyn_upper", upper)
        self._set_bot_grid_runtime(lower, upper, pair=trade.pair)
        logger.info(
            f"{GRID_TAG} 动态网格移动 | 方向={'上移' if direction > 0 else '下移'}"
            f" | 新区间=[{lower:.4f}, {upper:.4f}]"
        )
        return True

    def _check_and_apply_trailing(self, trade, close_price: float, pair=None) -> bool:
        """
        检查收盘价是否越界，如果越界且开启了追踪，则主动平移网格。
        返回 True 表示发生了平移。
        """
        g = self._grid_cfg()
        trailing_up = bool(g.get("trailing_up", False))
        trailing_down = bool(g.get("trailing_down", False))

        if not trailing_up and not trailing_down:
            return False

        if trade is not None:
            pair = trade.pair
            dyn_lower = self._get_float(
                trade, "grid_dyn_lower", self._cfg_float(g, "lower_price", 0.0)
            )
            dyn_upper = self._get_float(
                trade, "grid_dyn_upper", self._cfg_float(g, "upper_price", 0.0)
            )
        else:
            runtime = self._runtime_grid_bounds(pair)
            dyn_lower, dyn_upper = runtime
        # 对冲模式：以两腿共享动态区间为基准，避免两腿各自追踪错位
        if self._hedge_shared_bounds_enabled() and pair:
            shared = self._get_hedge_shared_bounds(pair)
            if shared:
                dyn_lower, dyn_upper = shared
        step = self._get_grid_step_for_bounds(dyn_lower, dyn_upper)

        if step <= 0:
            return False

        geometric = str(g.get("spacing_algo", "arithmetic")).lower() == "geometric"
        count = self._cfg_int(g, "grid_count", 0)
        ratio = (dyn_upper / dyn_lower) ** (1.0 / count) if geometric and count > 0 else 0.0
        if geometric and (not np.isfinite(ratio) or ratio <= 1):
            return False

        shifted = False
        # 向上追踪
        upper_step = dyn_upper * (ratio - 1) if geometric else step
        if trailing_up and close_price > (dyn_upper + upper_step * 0.5):
            shift_count = (
                max(
                    1,
                    math.ceil(
                        np.log(close_price / dyn_upper) / np.log(ratio) - 1e-12
                    ),
                )
                if geometric
                else int((close_price - dyn_upper) / step) + 1
            )
            if geometric:
                shift_factor = ratio ** shift_count
                dyn_upper *= shift_factor
                dyn_lower *= shift_factor
            else:
                shift_distance = shift_count * step
                dyn_upper += shift_distance
                dyn_lower += shift_distance
            shifted = True
            logger.info(
                f"{GRID_TAG} {CYAN}▲ 主动触发向上追踪{RESET} | 收盘价={close_price:.4f} | "
                f"突破缓冲带 | 平移{shift_count}格 | 新区间=[{dyn_lower:.4f}, {dyn_upper:.4f}]"
            )

        # 向下追踪
        lower_step = dyn_lower * (1 - 1 / ratio) if geometric else step
        if not shifted and trailing_down and close_price < (dyn_lower - lower_step * 0.5):
            shift_count = (
                max(
                    1,
                    math.ceil(
                        np.log(dyn_lower / close_price) / np.log(ratio) - 1e-12
                    ),
                )
                if geometric
                else int((dyn_lower - close_price) / step) + 1
            )
            if geometric:
                shift_factor = ratio ** shift_count
                dyn_upper /= shift_factor
                dyn_lower /= shift_factor
            else:
                shift_distance = shift_count * step
                dyn_upper -= shift_distance
                dyn_lower -= shift_distance
            shifted = True
            logger.info(
                f"{GRID_TAG} {CYAN}▼ 主动触发向下追踪{RESET} | 收盘价={close_price:.4f} | "
                f"突破缓冲带 | 平移{shift_count}格 | 新区间=[{dyn_lower:.4f}, {dyn_upper:.4f}]"
            )

        if shifted:
            runtime_state = {
                "pair": pair,
                "fill_token": f"trail_{int(close_price * 10000)}",
            }
            if trade is not None:
                self._set(trade, "grid_dyn_lower", dyn_lower)
                self._set(trade, "grid_dyn_upper", dyn_upper)

                # 锚定跟踪网格：平移后加/减仓价位统一由最近成交价 ± step 推导
                anchor_levels = self._grid_anchor_levels(trade, dyn_lower, dyn_upper)
                if anchor_levels:
                    _, _, next_add_p, next_reduce_p = anchor_levels
                    self._set(trade, "grid_next_add_price", next_add_p)
                    self._set(trade, "grid_next_reduce_price", next_reduce_p)

                runtime_state.update({
                    "last_fill_price": self._get_float(trade, "grid_last_fill_price", 0.0),
                    "next_add_price": self._get_float(trade, "grid_next_add_price", 0.0),
                    **self._runtime_action_levels(trade, dyn_lower, dyn_upper),
                })

            self._set_bot_grid_runtime(dyn_lower, dyn_upper, **runtime_state)
            if self._hedge_shared_bounds_enabled() and pair:
                self._set_hedge_shared_bounds(
                    pair, dyn_lower, dyn_upper, source="trailing", trade=trade
                )
            return True
        return False

    def _grid_runtime_signature(self) -> str:
        g = self._grid_cfg()
        # ★ 核心修改：截取字符串的前半部分（比如网格数量和算法）作为唯一标识，
        # 不再把上下限价格包含在签名里，这样即使重启，也能认出是同一个机器人！
        return "|".join(
            str(g.get(key, ""))
            for key in ("grid_count", "spacing_algo")
        )

    def _grid_pair_runtime_key(self, pair, suffix: str) -> str:
        return self._grid_kv_key(f"runtime_{suffix}_{pair}")

    def _get_bot_grid_runtime(self, pair=None):
        if self._is_backtesting():
            return None
        try:
            from core.config_manager import ConfigManager
            if ConfigManager.get_bot_kv(self._grid_kv_key("runtime_signature")) != self._grid_runtime_signature():
                return None
            if pair:
                state = ConfigManager.get_bot_kv(self._grid_pair_runtime_key(pair, "state"))
                if isinstance(state, dict) and state.get("pair") == pair:
                    lower = float(ConfigManager.get_bot_kv(
                        self._grid_pair_runtime_key(pair, "lower")
                    ) or 0)
                    upper = float(ConfigManager.get_bot_kv(
                        self._grid_pair_runtime_key(pair, "upper")
                    ) or 0)
                    if lower > 0 and upper > lower:
                        return lower, upper

                # Read pair-tagged runtime state written before per-pair storage was added.
                state = ConfigManager.get_bot_kv(self._grid_kv_key("runtime_state"))
                if not isinstance(state, dict) or state.get("pair") != pair:
                    return None
            lower = float(ConfigManager.get_bot_kv(self._grid_kv_key("runtime_lower")) or 0)
            upper = float(ConfigManager.get_bot_kv(self._grid_kv_key("runtime_upper")) or 0)
            if lower > 0 and upper > lower:
                return lower, upper
        except (TypeError, ValueError):
            pass
        return None

    def _set_bot_grid_runtime(self, lower: float, upper: float, **state):
        if self._is_backtesting():
            return
        try:
            from core.config_manager import ConfigManager
            ConfigManager.set_bot_kv(self._grid_kv_key("runtime_signature"), self._grid_runtime_signature())
            ConfigManager.set_bot_kv(self._grid_kv_key("runtime_lower"), float(lower))
            ConfigManager.set_bot_kv(self._grid_kv_key("runtime_upper"), float(upper))
            runtime = {
                "lower": float(lower),
                "upper": float(upper),
                "step": self._get_grid_step_for_bounds(lower, upper),
                "side": self._side_str,
                "signature": self._grid_runtime_signature(),
                "levels": self._build_grid_levels(lower, upper),
                **state,
            }
            ConfigManager.set_bot_kv(self._grid_kv_key("runtime_state"), runtime)
            pair = state.get("pair")
            if pair:
                ConfigManager.set_bot_kv(
                    self._grid_pair_runtime_key(pair, "lower"), float(lower)
                )
                ConfigManager.set_bot_kv(
                    self._grid_pair_runtime_key(pair, "upper"), float(upper)
                )
                ConfigManager.set_bot_kv(
                    self._grid_pair_runtime_key(pair, "state"), runtime
                )
        except Exception:
            logger.exception(f"{GRID_TAG} 保存动态网格状态失败")

    def _newest_grid_slot(self, positions):
        """返回最新建仓格 (idx, entry)；无持仓格时返回 (None, 0.0)。"""
        best_idx = None
        best_entry = 0.0
        for k, v in (positions or {}).items():
            if not isinstance(v, dict):
                continue
            try:
                idx = int(k)
                entry = float(v.get("entry", 0.0) or 0.0)
                qty = float(v.get("qty", 0.0) or 0.0)
            except (TypeError, ValueError):
                continue
            if entry > 0 and qty > 0 and np.isfinite(entry) and (
                    best_idx is None or idx > best_idx
            ):
                best_idx = idx
                best_entry = entry
        return best_idx, best_entry

    def _grid_anchor_price(self, trade, positions=None) -> float:
        """减仓锚点 = 下一剩余格 entry（LIFO 最新一格），不再跟随平仓成交价。

        减仓只针对最新一格止盈；该格完全平掉后，锚点自动回退到下一个剩余格，
        避免价格停留在旧减仓线外侧时连续减掉更早、更低的格位（空头会变成亏损平仓）。
        无剩余格时才回退 grid_last_fill_price / open_rate。
        """
        if positions is None:
            positions = self._get_grid_positions(trade)
        _, next_entry = self._newest_grid_slot(positions)
        if next_entry > 0:
            stored = self._get_float(trade, "grid_reduce_anchor_price", 0.0)
            if stored <= 0 or abs(stored - next_entry) > max(1e-8, next_entry * 1e-9):
                self._set(trade, "grid_reduce_anchor_price", next_entry)
            return float(next_entry)
        last_fill = self._get_float(trade, "grid_last_fill_price", 0.0)
        if last_fill > 0 and np.isfinite(last_fill):
            return float(last_fill)
        try:
            return float(getattr(trade, "open_rate", 0.0) or 0.0)
        except Exception:
            return 0.0

    def _grid_anchor_levels(self, trade, lower=None, upper=None, positions=None):
        """返回当前加仓线/减仓线。

        减仓侧锚点 = 下一剩余格 entry（逐格独立止盈）；加仓侧锚点 =
        grid_add_anchor_price（最近一次真实加仓成交价，或由本次真实减仓按
        classic/scalping/follow 模式更新后的回补锚点）。
        """
        g = self._grid_cfg()
        if lower is None or upper is None:
            lower = self._get_float(trade, "grid_dyn_lower", self._cfg_float(g, "lower_price", 0.0))
            upper = self._get_float(trade, "grid_dyn_upper", self._cfg_float(g, "upper_price", 0.0))
        if positions is None:
            positions = self._get_grid_positions(trade)
        anchor = self._grid_anchor_price(trade, positions)
        if anchor <= 0 or not np.isfinite(anchor):
            return None
        add_anchor = self._get_float(trade, "grid_add_anchor_price", 0.0)
        if add_anchor <= 0 or not np.isfinite(add_anchor):
            add_anchor = anchor
        step = self._grid_step_at_price(lower, upper, anchor)
        if step <= 0:
            return None
        add_base_step = self._grid_step_at_price(lower, upper, add_anchor)
        if add_base_step <= 0:
            add_base_step = step
        add_step = add_base_step * self._grid_add_step_mult(trade)
        next_reduce = self._grid_next_reduce_price(trade, anchor, step)
        next_add = add_anchor + add_step if self._is_short else add_anchor - add_step
        return anchor, step, next_add, next_reduce

    def _grid_add_step_mult(self, trade) -> float:
        """加仓步长系数 = 动态加仓系数 × 波动率系数。薄封装纯函数 pure_grid_add_step_mult。"""
        g = self._grid_cfg()
        enabled = bool(g.get("dynamic_step_enable", False))
        factor = g.get("dynamic_step_factor", 0.2)
        try:
            streak = int(self._get_int(trade, "grid_add_streak", 0) or 0)
        except Exception:
            streak = 0
        vol = self._get_float(trade, "grid_vol_step_factor", 1.0)
        return pure_grid_add_step_mult(streak, factor, vol, enabled)

    def _grid_next_add_price(self, trade, anchor_price: float, step: float) -> float:
        """加仓触发价 = 锚点 ∓ 动态步长（空头向上、多头向下）；step<=0 时返回锚点。"""
        if step <= 0 or anchor_price <= 0 or not np.isfinite(anchor_price):
            return anchor_price
        add_step = step * self._grid_add_step_mult(trade)
        return anchor_price + add_step if self._is_short else anchor_price - add_step

    def _grid_add_size_mult(self, trade) -> float:
        """加仓金额衰减系数（倒金字塔 Anti-Martingale）：mult = factor ^ grid_add_streak。薄封装纯函数。"""
        g = self._grid_cfg()
        enabled = bool(g.get("add_size_decay_enable", False))
        try:
            streak = int(self._get_int(trade, "grid_add_streak", 0) or 0)
        except Exception:
            streak = 0
        return pure_grid_add_size_mult(streak, g.get("add_size_decay_factor", 0.9), enabled)

    def _calc_grid_add_amount(self, trade, price: float) -> float:
        """加仓保证金 = 基础单格保证金 × 衰减系数（decay 在最小保证金钳制前应用）。"""
        return self._calc_grid_amount(trade, price, decay=True)

    def _grid_unrealized_usdt(self, trade, rate: float, positions=None) -> float:
        """分格口径浮动盈亏（USDT）：Σ (rate-entry)*qty - 预估手续费。薄封装纯函数。"""
        if positions is None:
            positions = self._get_grid_positions(trade)
        return pure_unrealized_usdt(
            positions, rate, self._is_short,
            fee_open=float(getattr(trade, "fee_open", 0.0005) or 0.0005),
            fee_close=float(getattr(trade, "fee_close", 0.0005) or 0.0005),
        )

    # ============================================================
    # 趋势过滤功能（防逼空/防暴跌）
    # ============================================================

    def _trend_filter_master_enabled(self, trend_cfg=None) -> bool:
        """趋势过滤完全耦合总开关：前端只有一个按钮。

        enabled 显式存在时以它为准；旧配置缺 enabled 时任一子层
        （fast/slow/ema/daily）开启即视为总开关开启。动量层与 EMA
        结构层（4h + 日线）统一由该总开关派生，启用即同时启用两层；
        后端落库/配置生成时还会把五个子 key 归一化为同值，双保险。
        """
        if trend_cfg is None:
            trend_cfg = self._grid_cfg().get("trend_filter") or {}
        if not isinstance(trend_cfg, dict):
            return False
        if "enabled" in trend_cfg and trend_cfg.get("enabled") is not None:
            return bool(trend_cfg.get("enabled"))
        return any(
            bool(trend_cfg.get(key, False))
            for key in ("fast_window_enable", "slow_window_enable", "ema_enable", "daily_enable")
        )

    def _is_trend_filter_enabled(self, trade) -> bool:
        """检查是否启用趋势过滤（完全耦合总开关）"""
        return self._trend_filter_master_enabled()

    def _get_trend_filter_config(self, trade) -> dict:
        """获取趋势过滤配置"""
        return {}  # 无需配置参数

    def _get_pair_ohlcv_frame(self, pair, timeframe):
        """返回 pair/timeframe 的原始 OHLCV dataframe。

        必须用 get_pair_dataframe（实盘读交易所缓存、回测读本地历史并按
        _set_dataframe_max_date 截断），不能用 get_analyzed_dataframe——
        后者只缓存主周期 5m 的 analyzed dataframe，4h/1d 永远为空，
        会导致趋势/EMA/日线过滤静默失效。
        """
        try:
            df = self.dp.get_pair_dataframe(pair=pair, timeframe=timeframe)
        except Exception as e:
            logger.debug(f"{GRID_TAG} [{pair}] {timeframe} K线获取失败: {e}")
            return None
        if df is None or df.empty:
            return None
        return df

    def _get_4h_frame(self, pair, current_time=None):
        """返回 4h OHLCV dataframe（仅已收盘 K 线），按缓存桶缓存正/负结果。
        回测时 get_pair_dataframe 已按 current_time 截断历史，这里再按
        current_time-4h 只保留已收盘 4h；实盘剔除末根形成中 K 线——
        两侧口径一致，保证趋势过滤/自适应区间指标可用。
        """
        bucket = self._trend_cache_bucket(current_time)
        cached = self._trend_filter_4h_frame_cache.get(pair)
        if cached is not None and cached.get("bucket") == bucket:
            return cached.get("frame")
        try:
            df = self._get_pair_ohlcv_frame(pair, "4h")
            if df is None:
                self._trend_filter_4h_frame_cache[pair] = {"bucket": bucket, "frame": None}
                return None
            if "date" not in df:
                self._trend_filter_4h_frame_cache[pair] = {"bucket": bucket, "frame": df}
                return df
            if self._is_backtesting() and current_time is None:
                closed = df
            else:
                ts = pd.Timestamp(current_time) if current_time is not None else pd.Timestamp.now(tz="UTC")
                ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
                dates = df["date"]
                if not isinstance(dates.dtype, pd.DatetimeTZDtype):
                    dates = pd.to_datetime(dates, utc=True, errors="coerce")
                limit = ts - pd.Timedelta(hours=4)
                idx = int(dates.searchsorted(limit, side="right"))
                closed = df.iloc[:idx] if idx > 0 else None
            self._trend_filter_4h_frame_cache[pair] = {
                "bucket": bucket,
                "frame": closed,
            }
            return closed
        except Exception:
            self._trend_filter_4h_frame_cache[pair] = {"bucket": bucket, "frame": None}
            return None

    def _get_1d_frame(self, pair, current_time=None):
        """返回 1d OHLCV dataframe（仅已收盘日 K 线），口径与 _get_4h_frame 一致：
        回测按 current_time 截断、实盘剔除末根形成中 K 线，两侧只用已收盘日线。"""
        bucket = self._trend_cache_bucket(current_time)
        cached = self._trend_filter_1d_frame_cache.get(pair)
        if cached is not None and cached.get("bucket") == bucket:
            return cached.get("frame")
        try:
            df = self._get_pair_ohlcv_frame(pair, "1d")
            if df is None:
                self._trend_filter_1d_frame_cache[pair] = {"bucket": bucket, "frame": None}
                return None
            if "date" not in df:
                self._trend_filter_1d_frame_cache[pair] = {"bucket": bucket, "frame": df}
                return df
            if self._is_backtesting() and current_time is None:
                closed = df
            else:
                ts = pd.Timestamp(current_time) if current_time is not None else pd.Timestamp.now(tz="UTC")
                ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
                dates = df["date"]
                if not isinstance(dates.dtype, pd.DatetimeTZDtype):
                    dates = pd.to_datetime(dates, utc=True, errors="coerce")
                limit = ts - pd.Timedelta(days=1)
                idx = int(dates.searchsorted(limit, side="right"))
                closed = df.iloc[:idx] if idx > 0 else None
            self._trend_filter_1d_frame_cache[pair] = {
                "bucket": bucket,
                "frame": closed,
            }
            return closed
        except Exception:
            self._trend_filter_1d_frame_cache[pair] = {"bucket": bucket, "frame": None}
            return None

    def _trend_cache_bucket(self, current_time=None) -> int:
        """指标缓存桶：实盘按 15 分钟真实时间；回测按当前 4h K 线分桶，
        避免回测在同一真实时间内跨越多个模拟时点复用旧指标。"""
        if self._is_backtesting():
            try:
                ts = pd.Timestamp(current_time)
                return int(ts.timestamp() // 14400)
            except Exception:
                return -1
        return int(time.time() // 900)

    # ── 阶段6：回测 4h/1d 指标一次性向量化预计算 ──────────────────
    # 4h/1d 指标会被每根主 K 线/每笔持仓反复查询；原实现每个 4h 桶都对整段历史
    # 重算 EWM/ATR（O(桶数×历史长度)）。这里在回测首次需要时对全量历史一次性计算
    # 并缓存，查询只做 searchsorted + 数组切片。EWM(adjust=False) 与 rolling 均为
    # 因果计算，预计算序列在每个时点的值与逐桶前缀重算逐值一致。
    # 是否启用按数据跨度决定：全量 bar 数不足指标预热所需（min_bars）时跳过预计算，
    # 回退原逐桶路径（该情况下指标本就因数据不足返回 None）。
    def _indicator_cache_bucket(self, current_time, tf_seconds):
        """指标结果缓存桶：回测按对应周期分桶（4h→4h、1d→1d），实盘按 15min。"""
        if self._is_backtesting():
            if current_time is None:
                return None
            try:
                ts = pd.Timestamp(current_time)
                return int(ts.timestamp() // max(1, int(tf_seconds)))
            except Exception:
                return None
        bucket = self._trend_cache_bucket(current_time)
        return bucket if bucket >= 0 else None

    def _bt_ohlcv_full(self, pair, timeframe):
        """回测：取全量历史 OHLCV（不按 current_time 截断），按 (pair, timeframe) 缓存。"""
        cache = self._bt_full_frame_cache
        key = (pair, timeframe)
        if key in cache:
            return cache[key]
        df = None
        try:
            df = self.dp.historic_ohlcv(pair=pair, timeframe=timeframe)
        except Exception:
            df = None
        if df is not None and getattr(df, "empty", True):
            df = None
        cache[key] = df
        return df

    def _bt_ema_stack_arrays(self, pair, timeframe, spans, min_bars):
        """回测预计算 EMA 排列所需数组（EMA 快/中/慢 + ATR14 + close/date）。

        spans=(fast, mid, slow)；1d 只需快/中，可传 slow==mid 复用。
        全量数据跨度不足 min_bars（指标预热所需）时返回 None，回退逐桶路径。
        """
        cache = self._bt_indicator_cache
        key = (pair, timeframe, tuple(spans))
        if key in cache:
            return cache[key]
        result = None
        try:
            df = self._bt_ohlcv_full(pair, timeframe)
            if (
                df is not None
                and not df.empty
                and len(df) >= int(min_bars)
                and {"date", "close", "high", "low"} <= set(df.columns)
            ):
                close = df["close"].astype(float)
                high = df["high"].astype(float)
                low = df["low"].astype(float)
                fast, mid, slow = spans
                ema_f = close.ewm(span=fast, adjust=False).mean().to_numpy(dtype=float)
                ema_m = close.ewm(span=mid, adjust=False).mean().to_numpy(dtype=float)
                if slow == mid:
                    ema_s = ema_m
                else:
                    ema_s = close.ewm(span=slow, adjust=False).mean().to_numpy(dtype=float)
                tr = pd.concat(
                    [high - low, (high - close.shift()).abs(), (low - close.shift()).abs()],
                    axis=1,
                ).max(axis=1)
                atr = tr.rolling(14).mean().to_numpy(dtype=float)
                result = {
                    "dates": df["date"].reset_index(drop=True),
                    "close": close.to_numpy(dtype=float),
                    "ema_f": ema_f,
                    "ema_m": ema_m,
                    "ema_s": ema_s,
                    "atr": atr,
                }
        except Exception:
            result = None
        cache[key] = result
        return result

    def _bt_ema_signal_lookup(self, arrays, current_time, tf_seconds,
                              enter_bars, exit_bars, buffer, k, min_bars,
                              *, daily=False):
        """从预计算数组按 current_time 取最后一根已收盘 K 线前 k 根信号。

        返回 (handled, result)：handled=False 表示预计算路径不可用/异常，调用方回退
        原逐桶路径；handled=True 时 result 为信号 dict 或 None（数据不足）。
        """
        try:
            ts = pd.Timestamp(current_time)
            ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
            raw_dates = arrays["dates"]
            dates = raw_dates
            if not isinstance(dates.dtype, pd.DatetimeTZDtype):
                dates = pd.to_datetime(dates, utc=True, errors="coerce")
            limit = ts - pd.Timedelta(seconds=tf_seconds)
            idx = int(dates.searchsorted(limit, side="right"))
            if idx < min_bars:
                return True, None
            lo = idx - k
            f_t = arrays["ema_f"][lo:idx]
            m_t = arrays["ema_m"][lo:idx]
            c_t = arrays["close"][lo:idx]
            a_t = arrays["atr"][lo:idx]
            if daily:
                bull_rows = (f_t > m_t) & (c_t > f_t)
                bear_rows = (f_t < m_t) & (c_t < f_t)
            else:
                s_t = arrays["ema_s"][lo:idx]
                bull_rows = (f_t > m_t) & (m_t > s_t) & (c_t > f_t)
                bear_rows = (f_t < m_t) & (m_t < s_t) & (c_t < f_t)
            adverse_rows = bull_rows if self._is_short else bear_rows
            if self._is_short:
                exit_rows = c_t < (m_t - buffer * a_t)
            else:
                exit_rows = c_t > (m_t + buffer * a_t)

            def _all_last(rows, n):
                seg = rows[-n:]
                return bool(seg.size >= n and seg.all())

            last_bull = bool(bull_rows[-1]) if bull_rows.size else False
            last_bear = bool(bear_rows[-1]) if bear_rows.size else False
            return True, {
                "stack": "bull" if last_bull else ("bear" if last_bear else "mixed"),
                "adverse_enter": _all_last(adverse_rows, enter_bars),
                "exit_ready": _all_last(exit_rows, exit_bars),
                "enter_bars": enter_bars,
                "candle_ts": str(raw_dates.iloc[idx - 1]),
            }
        except Exception:
            return False, None

    def _trend_4h_metrics_cache(self, pair, bucket) -> dict:
        """4h 指标共享缓存的桶校验：桶不一致时返回空 dict。

        mode/atr/ret_6b/ret_6b_zscore/wrets 共用 _trend_filter_4h_cache[pair]，
        各写入方用 {**existing_cache} 保留其它键；若读侧只按顶层 "bucket"
        命中，新桶内第一个写入方会刷新 bucket 却把旧桶的指标键原样带过来，
        导致其余指标被永久按旧值命中（实测 ret_6b/wrets 冻结在首个桶的值，
        多窗口逆向波动对单方向恒成立 → 该方向永远无法开仓）。
        桶不一致时读写两侧都以空缓存为准，保证同桶内才复用指标。
        """
        cache = self._trend_filter_4h_cache.get(pair)
        if not isinstance(cache, dict):
            return {}
        if bucket >= 0 and cache.get("bucket") != bucket:
            return {}
        return cache

    def _auto_select_trend_mode(self, pair, current_time=None) -> str:
        """自动选择趋势判断模式（基于币种波动特性）"""
        bucket = self._trend_cache_bucket(current_time)
        cache = self._trend_4h_metrics_cache(pair, bucket)
        if bucket >= 0 and cache.get("bucket") == bucket and "mode" in cache:
            return cache.get("mode", "fixed")
        mode = self._compute_trend_mode(pair, current_time)
        if bucket >= 0:
            self._trend_filter_4h_cache[pair] = {
                **cache,
                "bucket": bucket,
                "mode": mode,
            }
        return mode

    def _compute_trend_mode(self, pair, current_time=None) -> str:
        try:
            df = self._get_4h_frame(pair, current_time)
            if df is None or len(df) < 30:
                return "fixed"  # 数据不足，回退到固定阈值

            closes = df['close'].astype(float)

            # 计算近 30 根的涨跌幅
            rets = []
            for i in range(1, min(31, len(closes))):
                if closes[i - 1] > 0:
                    ret = (float(closes[i]) / float(closes[i - 1]) - 1.0) * 100.0
                    rets.append(ret)

            if len(rets) < 10:
                return "fixed"

            rets = np.array(rets)
            std_ret = np.std(rets)
            mean_abs_ret = np.mean(np.abs(rets))

            # 根据波动性选择模式
            # 低波动（平均涨跌幅 < 3%）：固定阈值
            # 中波动（3% - 8%）：ATR 倍数
            # 高波动（> 8%）：Z-Score
            if mean_abs_ret < 3.0:
                return "fixed"
            elif mean_abs_ret < 8.0:
                return "atr"
            else:
                return "zscore"
        except Exception:
            return "fixed"  # 异常时回退到固定阈值

    def _get_4h_atr(self, pair, current_time=None) -> float:
        """获取 4h 周期 ATR（平均真实波幅），实盘缓存 15 分钟 / 回测按 4h K 线缓存"""
        bucket = self._trend_cache_bucket(current_time)
        cache = self._trend_4h_metrics_cache(pair, bucket)

        # 同桶且该指标已算过才命中；缺键时继续计算并合并写回，避免互相覆盖
        if bucket >= 0 and cache.get("bucket") == bucket and "atr" in cache:
            return cache.get("atr", 0.0)

        try:
            df = self._get_4h_frame(pair, current_time)
            if df is None or len(df) < 15:
                return 0.0

            high = df['high'].astype(float)
            low = df['low'].astype(float)
            close = df['close'].astype(float)

            # 计算 TR（真实波幅）
            tr1 = high - low
            tr2 = abs(high - close.shift(1))
            tr3 = abs(low - close.shift(1))
            tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)

            # 14周期 ATR
            atr = tr.rolling(14).mean().iloc[-1]
            last_close = float(close.iloc[-1])

            # ATR 转换为百分比
            atr_pct = (float(atr) / last_close * 100.0) if last_close > 0 else 0.0

            self._trend_filter_4h_cache[pair] = {
                **cache,
                "bucket": bucket,
                "atr": atr_pct
            }
            return atr_pct
        except Exception:
            return 0.0

    def _get_4h_ret_6b(self, pair, current_time=None) -> float:
        """获取 4h 周期近 6 根（24h）涨跌幅，实盘缓存 15 分钟 / 回测按 4h K 线缓存"""
        bucket = self._trend_cache_bucket(current_time)
        cache = self._trend_4h_metrics_cache(pair, bucket)

        if bucket >= 0 and cache.get("bucket") == bucket and "ret_6b" in cache:
            return cache.get("ret_6b", 0.0)

        try:
            df = self._get_4h_frame(pair, current_time)
            if df is None or len(df) < 7:
                return 0.0

            closes = df['close'].astype(float)
            ret_6b = (float(closes[-1]) / float(closes[-7]) - 1.0) * 100.0

            # 同时更新缓存（与 ATR 共享缓存桶）
            self._trend_filter_4h_cache[pair] = {
                **cache,
                "bucket": bucket,
                "ret_6b": ret_6b,
            }
            return ret_6b
        except Exception:
            return 0.0

    def _get_4h_ret_6b_zscore(self, pair, current_time=None) -> float:
        """获取 4h 涨跌幅的 Z-Score（标准化值），实盘缓存 15 分钟 / 回测按 4h K 线缓存"""
        bucket = self._trend_cache_bucket(current_time)
        cache = self._trend_4h_metrics_cache(pair, bucket)

        if bucket >= 0 and cache.get("bucket") == bucket and "ret_6b_zscore" in cache:
            return cache.get("ret_6b_zscore", 0.0)

        try:
            df = self._get_4h_frame(pair, current_time)
            if df is None or len(df) < 30:
                return 0.0

            closes = df['close'].astype(float)

            # 计算近 30 根的涨跌幅
            rets = []
            for i in range(1, min(31, len(closes))):
                if closes[i - 1] > 0:
                    ret = (float(closes[i]) / float(closes[i - 1]) - 1.0) * 100.0
                    rets.append(ret)

            if len(rets) < 10:
                return 0.0

            rets = np.array(rets)
            mean_ret = np.mean(rets)
            std_ret = np.std(rets)

            # 当前 6 根涨跌幅
            current_ret = (float(closes[-1]) / float(closes[-7]) - 1.0) * 100.0 if len(closes) >= 7 else 0.0

            # Z-Score
            zscore = (current_ret - mean_ret) / std_ret if std_ret > 0 else 0.0

            # 更新缓存
            self._trend_filter_4h_cache[pair] = {
                **cache,
                "bucket": bucket,
                "ret_6b_zscore": zscore,
            }
            return zscore
        except Exception:
            return 0.0

    def _get_4h_window_rets(self, pair, current_time=None) -> dict:
        """4h 收益率多窗口 {bars: pct}，实盘缓存 15 分钟 / 回测按 4h K 线缓存。

        bars 为回看根数：1=4h、3=12h、6=24h、30=5天、42=7天。
        数据不足的窗口直接缺省（调用方按未命中处理）。
        """
        bucket = self._trend_cache_bucket(current_time)
        cache = self._trend_4h_metrics_cache(pair, bucket)

        if bucket >= 0 and cache.get("bucket") == bucket and "wrets" in cache:
            return cache.get("wrets", {})

        try:
            df = self._get_4h_frame(pair, current_time)
            if df is None or df.empty:
                return {}

            closes = df['close'].astype(float).values
            wrets = {}
            for bars in (1, 3, 6, 30, 42):
                if len(closes) > bars and float(closes[-bars - 1]) > 0:
                    wrets[bars] = (float(closes[-1]) / float(closes[-bars - 1]) - 1.0) * 100.0

            self._trend_filter_4h_cache[pair] = {
                **cache,
                "bucket": bucket,
                "wrets": wrets,
            }
            return wrets
        except Exception:
            return {}

    def _multi_window_params(self) -> dict:
        """多窗口动量阈值配置（暂停阈值%，复位阈值=暂停阈值一半）"""
        tf = (self._grid_cfg().get("trend_filter") or {})
        master = self._trend_filter_master_enabled(tf)
        return {
            # 完全耦合：快/慢窗口随趋势过滤总开关一并启用
            "fast": master,
            "fast_bar": float(tf.get("fast_bar_pct", 6.0)),
            "fast_3b": float(tf.get("fast_3b_pct", 12.0)),
            "slow": master,
            "slow_30b": float(tf.get("slow_30b_pct", 12.0)),
            "slow_42b": float(tf.get("slow_42b_pct", 15.0)),
        }

    @staticmethod
    def _mw_checks(mw: dict):
        """返回 [(bars, pause_thresh, label)]，按启用的窗口层展开"""
        checks = []
        if mw.get("fast"):
            checks += [(1, mw["fast_bar"], "4h单根"), (3, mw["fast_3b"], "12h")]
        if mw.get("slow"):
            checks += [(30, mw["slow_30b"], "5日"), (42, mw["slow_42b"], "7日")]
        return checks

    def _get_dynamic_threshold(self, pair, current_time=None) -> tuple[float, float, str]:
        """根据模式计算动态阈值（暂停阈值，复位阈值，模式名称）"""
        mode = self._auto_select_trend_mode(pair, current_time)

        if mode == "fixed":
            # 固定阈值模式（主流币，波动稳定）
            pause_thresh = 15.0  # 15%
            resume_thresh = 8.0  # 8%
        elif mode == "atr":
            # ATR 倍数模式（中等波动币种）
            atr = self._get_4h_atr(pair, current_time)
            multiplier = 3.0
            pause_thresh = atr * multiplier
            resume_thresh = atr * (multiplier * 0.5)  # 复位阈值为暂停阈值的 50%
        elif mode == "zscore":
            # Z-Score 模式（高波动币种，如 MEME）
            pause_thresh = 2.5
            resume_thresh = 1.25  # 复位阈值为暂停阈值的 50%
        else:
            # 默认固定阈值
            pause_thresh = 15.0
            resume_thresh = 8.0

        return pause_thresh, resume_thresh, mode

    def _check_trend_pause(self, pair, current_time=None) -> tuple[bool, str]:
        """检查是否应暂停加仓/开新仓（做空遇暴涨/做多遇暴跌）。

        入参直接传 pair 字符串：持仓侧（adjust_trade_position）与
        入场侧（confirm_trade_entry）共用同一判定，保证两侧口径一致。
        """
        if not self._is_trend_filter_enabled(None):
            return False, ""
        # 纯指标判定只依赖 pair + 4h 已收盘桶 + 方向，回测同桶内复用结果
        cache_key = None
        if self._bt_cache_enabled() and current_time is not None:
            bucket = self._indicator_cache_bucket(current_time, 4 * 3600)
            if bucket is not None:
                cache_key = (pair, bucket, bool(self._is_short))
                cached = self._trend_pause_cache.get(cache_key)
                if cached is not None:
                    return cached
        result = self._check_trend_pause_compute(pair, current_time)
        if cache_key is not None:
            self._trend_pause_cache[cache_key] = result
        return result

    def _check_trend_pause_compute(self, pair, current_time=None) -> tuple[bool, str]:
        # 4h 数据缺失时指标恒为 0，过滤会静默失效——限频告警一次
        df4 = self._get_4h_frame(pair, current_time)
        if df4 is None or df4.empty:
            if pair not in self._trend_data_warned:
                self._trend_data_warned.add(pair)
                logger.warning(
                    f"{GRID_TAG} [{pair}] 趋势过滤已启用但 4h K 线数据不可用，"
                    f"该交易对趋势过滤不生效，请检查数据下载与 informative_pairs 配置"
                )
            return False, ""

        pause_thresh, resume_thresh, mode = self._get_dynamic_threshold(pair, current_time)

        if mode == "zscore":
            # Z-Score 模式（高波动币种）
            zscore = self._get_4h_ret_6b_zscore(pair, current_time)

            if self._is_short and zscore >= pause_thresh:
                return True, f"4h涨跌幅Z-Score{zscore:.2f}超阈值{pause_thresh:.2f}（模式：{mode}），暂停加空"
            if not self._is_short and zscore <= -pause_thresh:
                return True, f"4h涨跌幅Z-Score{zscore:.2f}超阈值-{pause_thresh:.2f}（模式：{mode}），暂停加多"
        else:
            # 固定阈值或 ATR 模式
            ret_6b = self._get_4h_ret_6b(pair, current_time)

            if self._is_short and ret_6b >= pause_thresh:
                return True, f"4h涨幅{ret_6b:.1f}%超阈值{pause_thresh:.1f}%（模式：{mode}），暂停加空"
            if not self._is_short and ret_6b <= -pause_thresh:
                return True, f"4h跌幅{ret_6b:.1f}%超阈值{pause_thresh:.1f}%（模式：{mode}），暂停加多"

        # 多窗口动量（Tier1 快拉 / Tier2 慢阴涨）：与主模式 OR 取严，
        # 覆盖 24h 动量的两个盲区——数小时逼空与日均个位数阴涨。
        mw = self._multi_window_params()
        checks = self._mw_checks(mw)
        if checks:
            wrets = self._get_4h_window_rets(pair, current_time)
            for bars, thresh, label in checks:
                ret = wrets.get(bars)
                if ret is None:
                    continue
                adverse = ret if self._is_short else -ret
                if adverse >= thresh:
                    side = "加空" if self._is_short else "加多"
                    return True, (
                        f"{label}逆向波动{adverse:.1f}%超多窗口阈值{thresh:.1f}%，"
                        f"暂停{side}（多窗口）"
                    )

        return False, ""

    def _is_trend_settled(self, pair, current_time=None) -> bool:
        """检查趋势是否和缓（所有启用指标均回落到复位阈值以下）"""
        cache_key = None
        if self._bt_cache_enabled() and current_time is not None:
            bucket = self._indicator_cache_bucket(current_time, 4 * 3600)
            if bucket is not None:
                cache_key = (pair, bucket, bool(self._is_short))
                cached = self._trend_settled_cache.get(cache_key)
                if cached is not None:
                    return cached
        result = self._is_trend_settled_compute(pair, current_time)
        if cache_key is not None:
            self._trend_settled_cache[cache_key] = result
        return result

    def _is_trend_settled_compute(self, pair, current_time=None) -> bool:
        pause_thresh, resume_thresh, mode = self._get_dynamic_threshold(pair, current_time)

        if mode == "zscore":
            # Z-Score 模式
            zscore = self._get_4h_ret_6b_zscore(pair, current_time)

            if self._is_short:
                settled = zscore < resume_thresh
            else:
                settled = zscore > -resume_thresh
        else:
            # 固定阈值或 ATR 模式
            ret_6b = self._get_4h_ret_6b(pair, current_time)

            if self._is_short:
                settled = ret_6b < resume_thresh
            else:
                settled = ret_6b > -resume_thresh

        if not settled:
            return False

        # 多窗口复位：所有启用窗口都须低于各自复位阈值（暂停阈值一半），
        # 否则任一窗口仍处逆向高位时不得解除暂停。
        mw = self._multi_window_params()
        checks = self._mw_checks(mw)
        if checks:
            wrets = self._get_4h_window_rets(pair, current_time)
            for bars, thresh, _label in checks:
                ret = wrets.get(bars)
                if ret is None:
                    continue
                adverse = ret if self._is_short else -ret
                if adverse >= thresh * 0.5:
                    return False
        return True

    # ============================================================
    # EMA 小/中/大周期排列结构过滤（4h 已收盘 K 线，实盘回测同口径）
    # ============================================================
    def _ema_filter_enabled(self) -> bool:
        # 完全耦合：结构层随趋势过滤总开关一并启用，不再单独看 ema_enable
        return self._trend_filter_master_enabled()

    def _ema_filter_params(self):
        """返回 (fast, mid, slow, enter_bars, exit_bars, atr_buffer, max_block_hours)"""
        g = self._grid_cfg()
        tf = g.get("trend_filter") or {}
        fast = max(2, self._cfg_int(tf, "ema_fast", 20))
        mid = max(fast + 1, self._cfg_int(tf, "ema_mid", 50))
        slow = max(mid + 1, self._cfg_int(tf, "ema_slow", 100))
        enter = max(1, self._cfg_int(tf, "ema_enter_bars", 2))
        exit_bars = max(1, self._cfg_int(tf, "ema_exit_bars", 2))
        buffer = max(0.0, self._cfg_float(tf, "ema_exit_atr_buffer", 0.5))
        max_hours = max(0.0, self._cfg_float(tf, "ema_max_block_hours", 72.0))
        return fast, mid, slow, enter, exit_bars, buffer, max_hours

    def _ema_stack_signal(self, pair, current_time=None):
        """EMA 多周期排列信号。返回 dict 或 None（未启用/数据不足，fail-open）。

        字段：
          stack         最后一根已收盘 4h 的排列 'bull'/'bear'/'mixed'
          adverse_enter 最近 enter_bars 根连续满足逆向排列（做空=bull / 做多=bear）
          exit_ready    最近 exit_bars 根连续满足复位条件
                        （做空：收盘 < EMA中轨 - buffer×ATR；做多镜像）
          enter_bars    进入确认所需连续根数（日志用）
          candle_ts     最后一根已收盘 4h 时间戳（状态迁移按 K 线绑定）
        """
        if not self._ema_filter_enabled():
            return None
        fast, mid, slow, enter_bars, exit_bars, buffer, _ = self._ema_filter_params()
        k = max(enter_bars, exit_bars, 3)
        min_bars = slow + k + 2
        bucket = None
        if self._is_backtesting():
            # 回测按 4h 桶缓存结果（同桶内已收盘 4h 集合不变）；实盘不缓存以支持配置热更新
            bucket = self._indicator_cache_bucket(current_time, 4 * 3600)
            if bucket is not None:
                cached = self._ema_stack_result_cache.get(pair)
                if cached is not None and cached[0] == bucket:
                    return cached[1]
        result = self._ema_stack_signal_compute(
            pair, current_time, fast, mid, slow, enter_bars, exit_bars,
            buffer, k, min_bars,
        )
        if bucket is not None:
            self._ema_stack_result_cache[pair] = (bucket, result)
        return result

    def _ema_stack_signal_compute(self, pair, current_time, fast, mid, slow,
                                  enter_bars, exit_bars, buffer, k, min_bars):
        # 阶段6：回测优先走一次性预计算数组（数据跨度不足时回退逐桶路径）
        if self._is_backtesting() and current_time is not None:
            arrays = self._bt_ema_stack_arrays(pair, "4h", (fast, mid, slow), min_bars)
            if arrays is not None:
                handled, sig = self._bt_ema_signal_lookup(
                    arrays, current_time, 4 * 3600, enter_bars, exit_bars,
                    buffer, k, min_bars, daily=False,
                )
                if handled:
                    if sig is None and pair not in self._ema_data_warned:
                        self._ema_data_warned.add(pair)
                        logger.warning(
                            f"{GRID_TAG} [{pair}] EMA结构过滤已启用但 4h 数据不足"
                            f"（需>{min_bars} 根已收盘K线），该过滤暂不生效"
                        )
                    return sig
        df = self._get_4h_frame(pair, current_time)
        if df is None or len(df) < min_bars or "close" not in df:
            if pair not in self._ema_data_warned:
                self._ema_data_warned.add(pair)
                logger.warning(
                    f"{GRID_TAG} [{pair}] EMA结构过滤已启用但 4h 数据不足"
                    f"（需>{min_bars} 根已收盘K线），该过滤暂不生效"
                )
            return None
        try:
            close = df["close"].astype(float)
            ema_f = close.ewm(span=fast, adjust=False).mean()
            ema_m = close.ewm(span=mid, adjust=False).mean()
            ema_s = close.ewm(span=slow, adjust=False).mean()
            high = df["high"].astype(float)
            low = df["low"].astype(float)
            tr = pd.concat(
                [high - low, (high - close.shift()).abs(), (low - close.shift()).abs()],
                axis=1,
            ).max(axis=1)
            atr = tr.rolling(14).mean()

            f_t = ema_f.iloc[-k:]
            m_t = ema_m.iloc[-k:]
            s_t = ema_s.iloc[-k:]
            c_t = close.iloc[-k:]
            a_t = atr.iloc[-k:]

            bull_rows = (f_t > m_t) & (m_t > s_t) & (c_t > f_t)
            bear_rows = (f_t < m_t) & (m_t < s_t) & (c_t < f_t)
            adverse_rows = bull_rows if self._is_short else bear_rows
            if self._is_short:
                exit_rows = c_t < (m_t - buffer * a_t)
            else:
                exit_rows = c_t > (m_t + buffer * a_t)

            def _all_last(rows, n):
                seg = rows.iloc[-n:]
                return bool(seg.notna().all() and seg.all())

            last_bull = bool(bull_rows.iloc[-1]) if len(bull_rows) else False
            last_bear = bool(bear_rows.iloc[-1]) if len(bear_rows) else False
            return {
                "stack": "bull" if last_bull else ("bear" if last_bear else "mixed"),
                "adverse_enter": _all_last(adverse_rows, enter_bars),
                "exit_ready": _all_last(exit_rows, exit_bars),
                "enter_bars": enter_bars,
                "candle_ts": str(df["date"].iloc[-1]),
            }
        except Exception:
            return None

    def _update_ema_block(self, trade, current_time=None, current_rate=0.0) -> bool:
        """EMA 结构过滤状态机，返回 True 表示当前应阻断加仓/重启。

        - 进入：最近 enter_bars 根已收盘 4h 连续逆向排列 → 置位 ema_blocked
        - 解除：最近 exit_bars 根连续收盘价越过 EMA中轨±ATR缓冲，
                或阻断超过 ema_max_block_hours 强制复核；
                解除瞬间按现价重锚加仓线（与趋势恢复同口径）
        - 状态迁移按 candle_ts（最后一根已收盘 4h）绑定，同 K 线内不重复迁移；
          解除后需先见到一根非逆向 K 线（ema_rearm）才允许再次阻断，防缠绕抖动；
          减仓成交不复位本标志。
        """
        sig = self._ema_stack_signal(trade.pair, current_time)
        if sig is None:
            return self._get_bool(trade, "ema_blocked", False)
        _, _, _, _, _, _, max_hours = self._ema_filter_params()
        now_ts = current_time.timestamp() if current_time is not None else time.time()
        blocked = self._get_bool(trade, "ema_blocked", False)

        # 超时兜底：阻断超上限强制复核（同 K 线内也生效）
        if blocked and max_hours > 0:
            since = self._get_float(trade, "ema_blocked_since", 0.0)
            if since > 0 and (now_ts - since) >= max_hours * 3600.0:
                logger.info(
                    f"{GRID_TAG} [{trade.pair}] EMA结构阻断超时{max_hours:.0f}h，强制复核"
                )
                self._set(trade, "ema_blocked", False)
                self._set(trade, "ema_blocked_since", 0.0)
                self._set(trade, "ema_rearm", False)
                self._reanchor_add_lines_on_filter_release(trade, current_rate)
                blocked = False

        candle_key = str(sig.get("candle_ts") or "")
        if candle_key and str(self._get(trade, "ema_last_candle", "")) == candle_key:
            return blocked
        self._set(trade, "ema_last_candle", candle_key)

        if blocked:
            if sig.get("exit_ready"):
                logger.info(
                    f"{GRID_TAG} [{trade.pair}] EMA结构过滤解除 | "
                    f"收盘价连续{self._ema_filter_params()[4]}根收复EMA中轨±ATR缓冲"
                )
                self._set(trade, "ema_blocked", False)
                self._set(trade, "ema_blocked_since", 0.0)
                self._set(trade, "ema_rearm", False)
                self._reanchor_add_lines_on_filter_release(trade, current_rate)
                blocked = False
        else:
            adverse = bool(sig.get("adverse_enter"))
            if not adverse:
                self._set(trade, "ema_rearm", True)
            elif self._get_bool(trade, "ema_rearm", True):
                self._set(trade, "ema_blocked", True)
                self._set(trade, "ema_blocked_since", now_ts)
                stack_cn = "多头" if self._is_short else "空头"
                side_cn = "空仓加仓/开仓" if self._is_short else "多仓加仓/开仓"
                logger.warning(
                    f"{GRID_TAG} [{trade.pair}] 4h EMA小中大周期呈{stack_cn}排列"
                    f"（连续{sig.get('enter_bars')}根已收盘K线确认），阻断{side_cn}"
                )
                blocked = True
        return blocked

    # ============================================================
    # 日线级趋势过滤（1d 已收盘 K 线，实盘回测同口径）
    #   定位：EMA20/50 两线排列，捕捉数周级慢趋势（阴涨/阴跌），
    #   与 4h 动量/EMA 排列互补——4h 层管"正在拉盘"，日线层管"趋势已确立"。
    # ============================================================
    def _daily_filter_enabled(self) -> bool:
        # 完全耦合：日线结构层随趋势过滤总开关一并启用，不再单独看 daily_enable
        return self._trend_filter_master_enabled()

    def _daily_filter_params(self):
        """返回 (fast, mid, enter_bars, exit_bars, atr_buffer, max_block_hours)"""
        g = self._grid_cfg()
        tf = g.get("trend_filter") or {}
        fast = max(2, self._cfg_int(tf, "daily_ema_fast", 20))
        mid = max(fast + 1, self._cfg_int(tf, "daily_ema_mid", 50))
        enter = max(1, self._cfg_int(tf, "daily_enter_bars", 2))
        exit_bars = max(1, self._cfg_int(tf, "daily_exit_bars", 2))
        buffer = max(0.0, self._cfg_float(tf, "daily_exit_atr_buffer", 0.5))
        max_hours = max(0.0, self._cfg_float(tf, "daily_max_block_hours", 0.0))
        return fast, mid, enter, exit_bars, buffer, max_hours

    def _daily_stack_signal(self, pair, current_time=None):
        """日线 EMA 排列信号。返回 dict 或 None（未启用/数据不足，fail-open）。

        字段与 _ema_stack_signal 同构：
          stack         最后一根已收盘 1d 的排列 'bull'/'bear'/'mixed'
                        （bull: EMA快>EMA中 且 close>EMA快；bear 镜像）
          adverse_enter 最近 enter_bars 根连续满足逆向排列
          exit_ready    最近 exit_bars 根连续满足复位条件
                        （做空：收盘 < EMA中轨 - buffer×ATR；做多镜像）
          enter_bars    进入确认所需连续根数（日志用）
          candle_ts     最后一根已收盘 1d 时间戳（状态迁移按 K 线绑定）
        """
        if not self._daily_filter_enabled():
            return None
        fast, mid, enter_bars, exit_bars, buffer, _ = self._daily_filter_params()
        k = max(enter_bars, exit_bars, 3)
        min_bars = mid + k + 2
        bucket = None
        if self._is_backtesting():
            # 回测按 1d 桶缓存结果（同日内已收盘 1d 集合不变）；实盘不缓存
            bucket = self._indicator_cache_bucket(current_time, 86400)
            if bucket is not None:
                cached = self._daily_stack_result_cache.get(pair)
                if cached is not None and cached[0] == bucket:
                    return cached[1]
        result = self._daily_stack_signal_compute(
            pair, current_time, fast, mid, enter_bars, exit_bars,
            buffer, k, min_bars,
        )
        if bucket is not None:
            self._daily_stack_result_cache[pair] = (bucket, result)
        return result

    def _daily_stack_signal_compute(self, pair, current_time, fast, mid,
                                    enter_bars, exit_bars, buffer, k, min_bars):
        # 阶段6：回测优先走一次性预计算数组（数据跨度不足时回退逐桶路径）
        if self._is_backtesting() and current_time is not None:
            arrays = self._bt_ema_stack_arrays(pair, "1d", (fast, mid, mid), min_bars)
            if arrays is not None:
                handled, sig = self._bt_ema_signal_lookup(
                    arrays, current_time, 86400, enter_bars, exit_bars,
                    buffer, k, min_bars, daily=True,
                )
                if handled:
                    if sig is None and pair not in self._daily_data_warned:
                        self._daily_data_warned.add(pair)
                        logger.warning(
                            f"{GRID_TAG} [{pair}] 日线趋势过滤已启用但 1d 数据不足"
                            f"（需>{min_bars} 根已收盘K线），该过滤暂不生效"
                        )
                    return sig
        df = self._get_1d_frame(pair, current_time)
        if df is None or len(df) < min_bars or "close" not in df:
            if pair not in self._daily_data_warned:
                self._daily_data_warned.add(pair)
                logger.warning(
                    f"{GRID_TAG} [{pair}] 日线趋势过滤已启用但 1d 数据不足"
                    f"（需>{min_bars} 根已收盘K线），该过滤暂不生效"
                )
            return None
        try:
            close = df["close"].astype(float)
            ema_f = close.ewm(span=fast, adjust=False).mean()
            ema_m = close.ewm(span=mid, adjust=False).mean()
            high = df["high"].astype(float)
            low = df["low"].astype(float)
            tr = pd.concat(
                [high - low, (high - close.shift()).abs(), (low - close.shift()).abs()],
                axis=1,
            ).max(axis=1)
            atr = tr.rolling(14).mean()

            f_t = ema_f.iloc[-k:]
            m_t = ema_m.iloc[-k:]
            c_t = close.iloc[-k:]
            a_t = atr.iloc[-k:]

            bull_rows = (f_t > m_t) & (c_t > f_t)
            bear_rows = (f_t < m_t) & (c_t < f_t)
            adverse_rows = bull_rows if self._is_short else bear_rows
            if self._is_short:
                exit_rows = c_t < (m_t - buffer * a_t)
            else:
                exit_rows = c_t > (m_t + buffer * a_t)

            def _all_last(rows, n):
                seg = rows.iloc[-n:]
                return bool(seg.notna().all() and seg.all())

            last_bull = bool(bull_rows.iloc[-1]) if len(bull_rows) else False
            last_bear = bool(bear_rows.iloc[-1]) if len(bear_rows) else False
            return {
                "stack": "bull" if last_bull else ("bear" if last_bear else "mixed"),
                "adverse_enter": _all_last(adverse_rows, enter_bars),
                "exit_ready": _all_last(exit_rows, exit_bars),
                "enter_bars": enter_bars,
                "candle_ts": str(df["date"].iloc[-1]),
            }
        except Exception:
            return None

    def _update_daily_block(self, trade, current_time=None, current_rate=0.0) -> bool:
        """日线趋势过滤状态机，返回 True 表示当前应阻断加仓/重启。

        与 _update_ema_block 同一模式，状态键独立（daily_*）：
        - 进入：最近 enter_bars 根已收盘 1d 连续逆向排列 → 置位 daily_blocked
        - 解除：最近 exit_bars 根连续收盘价越过 EMA中轨±ATR缓冲，
                或阻断超过 daily_max_block_hours（0=不超时）强制复核；
                解除瞬间按现价重锚加仓线（与趋势恢复同口径）
        - 状态迁移按 candle_ts（最后一根已收盘 1d）绑定，同 K 线内不重复迁移；
          解除后需先见到一根非逆向日 K（daily_rearm）才允许再次阻断；
          减仓成交不复位本标志。
        """
        sig = self._daily_stack_signal(trade.pair, current_time)
        if sig is None:
            return self._get_bool(trade, "daily_blocked", False)
        _, _, _, _, _, max_hours = self._daily_filter_params()
        now_ts = current_time.timestamp() if current_time is not None else time.time()
        blocked = self._get_bool(trade, "daily_blocked", False)

        # 超时兜底：阻断超上限强制复核（同 K 线内也生效；0=不超时）
        if blocked and max_hours > 0:
            since = self._get_float(trade, "daily_blocked_since", 0.0)
            if since > 0 and (now_ts - since) >= max_hours * 3600.0:
                logger.info(
                    f"{GRID_TAG} [{trade.pair}] 日线趋势阻断超时{max_hours:.0f}h，强制复核"
                )
                self._set(trade, "daily_blocked", False)
                self._set(trade, "daily_blocked_since", 0.0)
                self._set(trade, "daily_rearm", False)
                self._reanchor_add_lines_on_filter_release(trade, current_rate)
                blocked = False

        candle_key = str(sig.get("candle_ts") or "")
        if candle_key and str(self._get(trade, "daily_last_candle", "")) == candle_key:
            return blocked
        self._set(trade, "daily_last_candle", candle_key)

        if blocked:
            if sig.get("exit_ready"):
                logger.info(
                    f"{GRID_TAG} [{trade.pair}] 日线趋势过滤解除 | "
                    f"收盘价连续{self._daily_filter_params()[3]}根收复EMA中轨±ATR缓冲"
                )
                self._set(trade, "daily_blocked", False)
                self._set(trade, "daily_blocked_since", 0.0)
                self._set(trade, "daily_rearm", False)
                self._reanchor_add_lines_on_filter_release(trade, current_rate)
                blocked = False
        else:
            adverse = bool(sig.get("adverse_enter"))
            if not adverse:
                self._set(trade, "daily_rearm", True)
            elif self._get_bool(trade, "daily_rearm", True):
                self._set(trade, "daily_blocked", True)
                self._set(trade, "daily_blocked_since", now_ts)
                stack_cn = "多头" if self._is_short else "空头"
                side_cn = "空仓加仓/开仓" if self._is_short else "多仓加仓/开仓"
                logger.warning(
                    f"{GRID_TAG} [{trade.pair}] 日线EMA快中周期呈{stack_cn}排列"
                    f"（连续{sig.get('enter_bars')}根已收盘日K确认），阻断{side_cn}"
                )
                blocked = True
        return blocked

    def _check_trend_resume_and_recalc(self, trade, current_rate, current_time=None) -> bool:
        """检查趋势是否和缓，如果是则智能重算网格"""
        if not self._is_trend_settled(trade.pair, current_time):
            return False

        # 检查价格是否明显偏离原区间
        dyn_lower = self._get_float(trade, "grid_dyn_lower", 0.0)
        dyn_upper = self._get_float(trade, "grid_dyn_upper", 0.0)

        if dyn_lower > 0 and dyn_upper > 0:
            # 如果价格仍在原区间内（5% 容差），仅更新加仓线，减仓线保持原位
            if dyn_lower * 0.95 <= current_rate <= dyn_upper * 1.05:
                logger.info(
                    f"{GRID_TAG} 趋势和缓且价格仍在原区间内，仅更新加仓线 | "
                    f"Pair={trade.pair} | Price={current_rate:.4f} | Range=[{dyn_lower:.4f}, {dyn_upper:.4f}]"
                )
                self._update_add_price_only(trade, current_rate)
                return True

        # 价格已偏离原区间，重算整个网格（加仓线 + 减仓线 + 区间）
        logger.info(
            f"{GRID_TAG} 趋势和缓且价格偏离原区间，重算整个网格 | "
            f"Pair={trade.pair} | Price={current_rate:.4f} | OldRange=[{dyn_lower:.4f}, {dyn_upper:.4f}]"
        )
        self._recalc_grid_from_price(trade, current_rate)
        return True

    def _reanchor_add_lines_on_filter_release(self, trade, current_rate) -> None:
        """EMA/日线过滤解除时重锚加仓线，与 _check_trend_resume_and_recalc 同口径。

        价格仍在原区间（5% 容差）内仅平移加仓线；已偏离则整体重算网格。
        防止阻断期间锚点陈旧导致解除瞬间按旧线立即追价加仓。
        """
        try:
            rate = float(current_rate)
        except (TypeError, ValueError):
            return
        if rate <= 0 or not np.isfinite(rate):
            return
        dyn_lower = self._get_float(trade, "grid_dyn_lower", 0.0)
        dyn_upper = self._get_float(trade, "grid_dyn_upper", 0.0)
        if (
            dyn_lower > 0
            and dyn_upper > 0
            and dyn_lower * 0.95 <= rate <= dyn_upper * 1.05
        ):
            self._update_add_price_only(trade, rate)
        else:
            self._recalc_grid_from_price(trade, rate)

    def _check_trend_resume(self, trade, current_rate, current_time=None) -> tuple[bool, str]:
        """检查是否应恢复加仓（减仓优先 + 趋势和缓兜底）。

        ★ 修复：恢复必须以「指标回落到复位阈值以下」为前提。
        减仓成交只置 reduced_since_pause 标记，不再无条件复位——
        否则上涨途中的正常回调减仓会不断拆掉暂停状态，过滤形同虚设。
        """
        if not self._is_trend_settled(trade.pair, current_time):
            return False, ""

        # 1. 减仓触发复位（趋势已和缓时最高优先级）
        if self._get_bool(trade, "reduced_since_pause", False):
            self._clear_trend_pause(trade)
            return True, "减仓触发复位（趋势已和缓）"

        # 2. 趋势和缓复位（需同时重算网格）
        if self._check_trend_resume_and_recalc(trade, current_rate, current_time):
            self._clear_trend_pause(trade)
            return True, "趋势和缓复位并重算网格"

        return False, ""

    def _update_add_price_only(self, trade, current_rate):
        """仅平移加仓线，保持减仓线/成交锚点不变。

        这里不能写 grid_last_fill_price：它同时是减仓线的锚点，若在未成交时
        把它改成当前价，止盈线会跟着价格一起移动，价格到线也永远不触发。
        """
        step = self._trade_grid_step(trade)
        if step <= 0:
            return

        add_anchor = float(current_rate)
        next_add = self._grid_next_add_price(trade, add_anchor, step)

        self._set(trade, "grid_add_anchor_price", add_anchor)
        self._set(trade, "grid_next_add_price", next_add)
        logger.info(f"{GRID_TAG} 仅更新加仓线 | NextAdd={next_add:.4f}")

    def _recalc_grid_from_price(self, trade, current_rate):
        """趋势恢复后重算网格区间；不得伪造成交锚点或覆盖逐格止盈锚点。"""
        g = self._grid_cfg()
        step = self._trade_grid_step(trade)
        if step <= 0:
            return

        # 基于当前价格重新计算区间（向两侧扩展）
        count = self._cfg_int(g, "grid_count", 20)
        new_lower = current_rate - step * (count // 2)
        new_upper = current_rate + step * (count // 2)
        self._set(trade, "grid_dyn_lower", new_lower)
        self._set(trade, "grid_dyn_upper", new_upper)

        positions = self._get_grid_positions(trade)
        self._grid_anchor_price(trade, positions)
        # 趋势恢复后加仓线允许围绕当前价重新起算（仅加仓侧），但绝不能
        # 写入 grid_last_fill_price，也不能覆盖逐格减仓锚点。
        add_anchor = float(current_rate) if current_rate > 0 else 0.0
        if add_anchor > 0:
            self._set(trade, "grid_add_anchor_price", add_anchor)

        next_add = 0.0
        if add_anchor > 0:
            next_add = self._grid_next_add_price(trade, add_anchor, step)
        next_reduce = self._next_slot_reduce_price(
            trade, positions, step, lower=new_lower, upper=new_upper
        )
        if next_add > 0:
            self._set(trade, "grid_next_add_price", next_add)
        self._set(trade, "grid_next_reduce_price", next_reduce)

        logger.info(
            f"{GRID_TAG} 网格重算完成 | NewRange=[{new_lower:.4f}, {new_upper:.4f}] | "
            f"NextAdd={next_add:.4f} | NextReduce={next_reduce:.4f}"
        )

    def _clear_trend_pause(self, trade):
        """清除趋势暂停状态"""
        self._set(trade, "trend_paused", False)
        self._set(trade, "trend_paused_since", 0.0)
        self._set(trade, "reduced_since_pause", False)

    def _anchor_level_chains(self, anchor, step, lower, upper, add_step=None, reduce_anchor=None, reduce_pct=0.0):
        """从锚点向两侧生成预期加/减仓价位链（限制在动态区间内，最多 count+2 条）。
        add_step 为加仓侧动态步长，缺省回退 step。
        reduce_anchor 为减仓侧独立锚点；缺省与加仓锚点相同。
        reduce_pct > 0 时减仓链按锚点百分比复利展开，否则按 step 展开。"""
        if add_step is None or add_step <= 0 or not np.isfinite(add_step):
            add_step = step
        if reduce_anchor is None or reduce_anchor <= 0 or not np.isfinite(reduce_anchor):
            reduce_anchor = anchor
        try:
            reduce_pct = float(reduce_pct or 0.0)
        except (TypeError, ValueError):
            reduce_pct = 0.0
        count = self._cfg_int(self._grid_cfg(), "grid_count", 20)
        lo = lower if lower and lower > 0 else 0.0
        hi = upper if upper and upper > 0 else float("inf")
        add_levels, reduce_levels = [], []
        if self._is_short:
            p = anchor + add_step
            while p <= hi and len(add_levels) < count + 2:
                add_levels.append(p)
                p += add_step
        else:
            p = anchor - add_step
            while p >= lo and len(add_levels) < count + 2:
                add_levels.append(p)
                p -= add_step

        if reduce_pct > 0:
            p = reduce_anchor
            while len(reduce_levels) < count + 2:
                distance = p * reduce_pct / 100.0
                if distance <= 0 or not np.isfinite(distance):
                    break
                p = p - distance if self._is_short else p + distance
                if self._is_short and p < lo:
                    break
                if not self._is_short and p > hi:
                    break
                reduce_levels.append(p)
        elif self._is_short:
            p = reduce_anchor - step
            while p >= lo and len(reduce_levels) < count + 2:
                reduce_levels.append(p)
                p -= step
        else:
            p = reduce_anchor + step
            while p <= hi and len(reduce_levels) < count + 2:
                reduce_levels.append(p)
                p += step
        return (
            sorted(round(v, 8) for v in add_levels),
            sorted(round(v, 8) for v in reduce_levels),
        )

    def _select_lifo_reduce_slots(self, positions):
        """只返回最近加仓格，并按该格的全部剩余数量减仓。"""
        items = []
        for k, v in (positions or {}).items():
            if not isinstance(v, dict):
                continue
            try:
                idx = int(k)
            except (TypeError, ValueError):
                continue
            try:
                entry = float(v.get("entry", 0.0) or 0.0)
                qty = float(v.get("qty", 0.0) or 0.0)
            except (TypeError, ValueError):
                continue
            if entry > 0 and qty > 0 and np.isfinite(entry) and np.isfinite(qty):
                items.append((idx, entry, v, qty))
        items.sort(key=lambda x: x[0], reverse=True)
        if not items:
            return []
        idx, entry, slot, _ = items[0]
        return [(idx, entry, slot)]

    def _runtime_action_levels(self, trade, lower: float, upper: float) -> dict:
        levels = self._grid_anchor_levels(trade, lower, upper)
        if not levels:
            return {"add_levels": [], "reduce_levels": []}
        anchor, step, _, _ = levels
        add_anchor = self._get_float(trade, "grid_add_anchor_price", 0.0)
        if add_anchor <= 0 or not np.isfinite(add_anchor):
            add_anchor = anchor
        add_base_step = self._grid_step_at_price(lower, upper, add_anchor)
        if add_base_step <= 0:
            add_base_step = step
        add_step = add_base_step * self._grid_add_step_mult(trade)
        lo = lower if lower > 0 else 0.0
        hi = upper if upper > 0 else float("inf")
        add_levels, fallback_reduce_levels = self._anchor_level_chains(
            add_anchor, step, lower, upper, add_step=add_step,
        )
        positions = self._get_grid_positions(trade)
        slot_targets = self._grid_slot_reduce_targets(
            trade, positions, step, lower=lower, upper=upper
        )
        reduce_levels = sorted({round(v, 8) for v in slot_targets.values()})
        if not reduce_levels:
            reduce_levels = fallback_reduce_levels
        return {
            "add_levels": add_levels,
            "reduce_levels": reduce_levels,
        }

    def _apply_reduce_anchor_update(self, trade, filled_price, positions_after,
                                    lower, upper):
        """真实减仓成交后统一更新加仓/减仓锚点。

        - 减仓锚点始终 = 下一剩余格 entry（逐格止盈，不能改成成交价）；
        - classic/scalping：加仓锚点 = 减仓成交价（交易所式回补，防真空带）；
        - follow：加仓锚点 = 下一剩余格 entry；若会立即触发补加，则回退到成交价。
        模式切换时的存量持仓迁移由 _sync_grid_mode_anchor 在下一次策略调整处理。
        """
        positions_after = positions_after or {}
        _, reduce_anchor = self._newest_grid_slot(positions_after)
        mode = self._grid_mode()
        step_rt = self._get_grid_step_for_bounds(lower, upper)
        add_anchor = 0.0

        if positions_after and reduce_anchor > 0 and filled_price > 0:
            if mode == "follow":
                add_base = self._grid_step_at_price(lower, upper, reduce_anchor) or step_rt
                candidate = self._grid_next_add_price(trade, reduce_anchor, add_base)
                would_immediate_add = (
                        (not self._is_short and candidate >= filled_price)
                        or (self._is_short and candidate <= filled_price)
                )
                add_anchor = filled_price if would_immediate_add else reduce_anchor
            else:
                # classic / scalping：卖后按成交价回补，等价于“下一格在成交价外一格”
                add_anchor = filled_price

        self._set(trade, "grid_last_fill_price", filled_price)
        self._set(trade, "grid_reduce_anchor_price", reduce_anchor)
        self._set(trade, "grid_add_anchor_price", add_anchor)

        next_add_rt = 0.0
        next_reduce_rt = 0.0
        if add_anchor > 0 and step_rt > 0:
            add_base = self._grid_step_at_price(lower, upper, add_anchor) or step_rt
            next_add_rt = self._grid_next_add_price(trade, add_anchor, add_base)
        if reduce_anchor > 0:
            reduce_base = self._grid_step_at_price(lower, upper, reduce_anchor) or step_rt
            next_reduce_rt = self._grid_next_reduce_price(
                trade, reduce_anchor, reduce_base
            )
        self._set(trade, "grid_next_add_price", next_add_rt)
        self._set(trade, "grid_next_reduce_price", next_reduce_rt)
        self._set(trade, "grid_mode_applied", mode)
        self._set_bot_grid_runtime(
            lower,
            upper,
            pair=trade.pair,
            last_fill_price=filled_price,
            add_anchor_price=add_anchor,
            reduce_anchor_price=reduce_anchor,
            fill_token=f"{int(time.time())}:{getattr(trade, 'id', '')}",
            next_add_price=next_add_rt,
            next_reduce_price=next_reduce_rt,
            **self._runtime_action_levels(trade, lower, upper),
        )
        logger.info(
            f"{GRID_TAG} 减仓后锚点更新 | mode={mode} | filled={filled_price:.4f} | "
            f"add_anchor={add_anchor:.4f} | reduce_anchor={reduce_anchor:.4f}"
        )
        return add_anchor, reduce_anchor, next_add_rt, next_reduce_rt

    def _sync_grid_mode_anchor(self, trade, positions, executable_price,
                               lower, upper, step=None):
        """现有持仓的模式迁移：仅在新模式首次生效时调整加仓锚点。

        - classic/scalping：优先用最近真实成交价作为回补锚点；
        - follow：优先用最新剩余格 entry；
        - 若新加仓线已经越过当前价（会立即补加），回退到当前价重新起算，
          避免模式切换瞬间产生补加订单；
        - 减仓锚点始终是下一剩余格 entry；不改止盈口径。
        """
        mode = self._grid_mode()
        applied = str(self._get(trade, "grid_mode_applied", "") or "")
        if applied == mode:
            return
        if not positions:
            self._set(trade, "grid_mode_applied", mode)
            return

        step_rt = step or self._get_grid_step_for_bounds(lower, upper)
        _, reduce_anchor = self._newest_grid_slot(positions)
        if reduce_anchor <= 0:
            self._set(trade, "grid_mode_applied", mode)
            return

        if mode == "follow":
            add_anchor = reduce_anchor
        else:
            add_anchor = self._get_float(trade, "grid_last_fill_price", 0.0)
            if add_anchor <= 0 or not np.isfinite(add_anchor):
                add_anchor = reduce_anchor
            else:
                # 旧版本的 last_fill 可能被趋势重算写成过虚构成交价；
                # 只在它仍落在当前持仓价格带附近时才作为迁移锚点。
                entries = []
                for slot in positions.values():
                    if not isinstance(slot, dict):
                        continue
                    try:
                        entry = float(slot.get("entry", 0.0) or 0.0)
                    except (TypeError, ValueError):
                        continue
                    if entry > 0 and np.isfinite(entry):
                        entries.append(entry)
                if entries:
                    lo, hi = min(entries), max(entries)
                    tolerance = max((step_rt or 0.0) * 2.0, hi * 0.01)
                    if add_anchor < lo - tolerance or add_anchor > hi + tolerance:
                        add_anchor = reduce_anchor

        add_base = self._grid_step_at_price(lower, upper, add_anchor) or step_rt
        candidate_add = self._grid_next_add_price(trade, add_anchor, add_base)
        if executable_price > 0:
            would_immediate_add = (
                    (not self._is_short and candidate_add >= executable_price)
                    or (self._is_short and candidate_add <= executable_price)
            )
            if would_immediate_add:
                add_anchor = float(executable_price)
                add_base = self._grid_step_at_price(lower, upper, add_anchor) or step_rt

        next_add = 0.0
        if add_anchor > 0 and step_rt > 0:
            next_add = self._grid_next_add_price(trade, add_anchor, add_base)
        reduce_base = self._grid_step_at_price(lower, upper, reduce_anchor) or step_rt
        next_reduce = self._grid_next_reduce_price(trade, reduce_anchor, reduce_base)

        self._set(trade, "grid_add_anchor_price", add_anchor)
        self._set(trade, "grid_reduce_anchor_price", reduce_anchor)
        self._set(trade, "grid_next_add_price", next_add)
        self._set(trade, "grid_next_reduce_price", next_reduce)
        self._set(trade, "grid_mode_applied", mode)
        self._set_bot_grid_runtime(
            lower,
            upper,
            pair=trade.pair,
            last_fill_price=self._get_float(trade, "grid_last_fill_price", 0.0),
            add_anchor_price=add_anchor,
            reduce_anchor_price=reduce_anchor,
            fill_token=f"mode_{mode}_{int(time.time())}",
            next_add_price=next_add,
            next_reduce_price=next_reduce,
            **self._runtime_action_levels(trade, lower, upper),
        )
        logger.info(
            f"{GRID_TAG} 现有持仓模式迁移 | mode={mode} | add_anchor={add_anchor:.4f} | "
            f"reduce_anchor={reduce_anchor:.4f} | next_add={next_add:.4f} | next_reduce={next_reduce:.4f}"
        )

    # ============================================================
    # 保证金占用风控（单交易对 / 全部持仓）
    # ============================================================

    def _grid_pair_allocated_capital(self, trade=None) -> float:
        """单交易对固定分配资金（不受当前可用余额影响）。

        用途：单币比例止盈的分母。必须与实盘/回测、多空两侧保持一致，
        因此只读取静态配置，不调用 _calc_grid_amount（该函数会被可用余额压缩）。
        优先级：
        1) amount_per_grid > 0 且按金额模式：amount_per_grid × grid_count
        2) 配置中的固定每格 stake_amount × grid_count（scanner 已在上游按
           capital / max_open_trades 拆分）
        3) dry_run_wallet / max_open_trades（同一份配置，实盘回测一致）
        """
        g = self._grid_cfg()
        grid_count = max(1, self._cfg_int(g, "grid_count", 20))
        try:
            amount_per_grid = float(g.get("amount_per_grid", 0.0) or 0.0)
        except (TypeError, ValueError):
            amount_per_grid = 0.0
        if amount_per_grid > 0 and self._amount_mode() == "amount":
            return amount_per_grid * grid_count

        try:
            stake = float((self.config or {}).get("stake_amount", 0.0) or 0.0)
        except (TypeError, ValueError):
            stake = 0.0
        if stake > 0 and np.isfinite(stake):
            return stake * grid_count

        try:
            wallet = float((self.config or {}).get("dry_run_wallet", 0.0) or 0.0)
        except (TypeError, ValueError):
            wallet = 0.0
        try:
            max_open = int((self.config or {}).get("max_open_trades", 1) or 1)
        except (TypeError, ValueError):
            max_open = 1
        if wallet > 0 and np.isfinite(wallet):
            return wallet / max(1, max_open)
        return 0.0

    def _grid_allocated_funds(self) -> float:
        """占用率分母：机器人可用资金，取「配置分配资金 dry_run_wallet」与
        「当前钱包净值」的较小值——
        - 亏损后净值下降 → 上限随净值收紧，防止按初始资金虚高额度继续加仓；
        - 盈利或多 bot 共用交易所账户时不超过配置的分配资金，避免分母被账户总额撑大；
        - 钱包数据不可用（启动初期/异常）时回退配置资金。
        实盘读真实钱包、回测读模拟钱包，同一函数同一口径。"""
        try:
            v = float((self.config or {}).get("dry_run_wallet", 0) or 0)
            if not np.isfinite(v) or v <= 0:
                v = 0.0
        except Exception:
            v = 0.0
        try:
            equity = self._collateral_total()
        except Exception:
            equity = 0.0
        if equity > 0 and np.isfinite(equity):
            return min(v, equity) if v > 0 else equity
        return v

    # ============================================================
    # 弹性仓位（僵尸仓位派生扩张槽位）
    #   有效最大持仓 = 基础上限 + min(僵尸数, 扩张上限)
    #   硬上限 = 基础上限 + 扩张上限（由后端写入 config.max_open_trades）
    #   扩张仅放宽新开仓闸门，不强平既有持仓；平仓后有效上限自然回落
    # ============================================================

    # 弹性仓位扫描分数门槛：扩张槽位仅对扫描分数 >= 该值的候选开放（固定值，前端不暴露）
    _ELASTIC_SCORE_MIN = 60.0

    def _elastic_slots_cfg(self) -> dict | None:
        g = self._grid_cfg()
        es = g.get("elastic_slots") if isinstance(g, dict) else None
        if not isinstance(es, dict) or not bool(es.get("enable", False)):
            return None

        def _f(key, default):
            try:
                v = float(es.get(key, default))
                return v if np.isfinite(v) else default
            except (TypeError, ValueError):
                return default

        base = 0
        try:
            base = int(float(es.get("base_max_open", 0) or 0))
        except (TypeError, ValueError):
            base = 0
        if base <= 0:
            try:
                hard = int((self.config or {}).get("max_open_trades", 1) or 1)
            except Exception:
                hard = 1
            base = max(1, hard - int(_f("max_expand", 2)))

        return {
            "base": int(base),
            "max_expand": max(0, int(_f("max_expand", 2))),
            "zombie_idle_hours": max(1.0, _f("zombie_idle_hours", 168.0)),
        }

    def _elastic_pair_price(self, pair, current_time=None) -> float:
        try:
            p = self._get_current_price(pair, current_time)
            p = float(p)
            return p if np.isfinite(p) and p > 0 else 0.0
        except Exception:
            return 0.0

    def _elastic_zombie_count(self, current_time=None) -> int:
        """统计僵尸仓位数：距 last_fill_time > zombie_idle_hours，
        且（浮亏中 或 处于 趋势/EMA 阻断状态）。"""
        cfg = self._elastic_slots_cfg()
        if not cfg:
            return 0
        trades = self._open_trades_cached(current_time)
        try:
            now_ts = (
                float(pd.Timestamp(current_time).timestamp())
                if current_time is not None
                else time.time()
            )
        except Exception:
            now_ts = time.time()
        idle_s = cfg["zombie_idle_hours"] * 3600.0
        count = 0
        for trade in trades:
            try:
                opened = getattr(trade, "open_date_utc", None) or getattr(trade, "open_date", None)
                if opened is None:
                    continue
                open_ts = float(pd.Timestamp(opened).timestamp())
            except Exception:
                continue
            last_fill = self._get_int(trade, "last_fill_time", 0)
            if not last_fill or last_fill <= 0:
                last_fill = int(open_ts)
            if now_ts - float(last_fill) < idle_s:
                continue
            blocked = (
                self._get_bool(trade, "trend_paused", False)
                or self._get_bool(trade, "ema_blocked", False)
                or self._get_bool(trade, "daily_blocked", False)
            )
            is_zombie = bool(blocked)
            if not is_zombie:
                price = self._elastic_pair_price(getattr(trade, "pair", ""), current_time)
                if price > 0:
                    try:
                        is_zombie = self._grid_unrealized_usdt(trade, price) < 0
                    except Exception:
                        is_zombie = False
            if is_zombie:
                count += 1
        return count

    def _max_open_cap_effective(self, current_time=None) -> int:
        """有效最大持仓数 = 基础上限 + min(僵尸数, 扩张上限)，并受硬上限钳制。"""
        cfg = self._elastic_slots_cfg()
        if not cfg:
            return super()._max_open_cap_effective(current_time)
        zombies = self._elastic_zombie_count(current_time)
        hard = cfg["base"] + cfg["max_expand"]
        return max(1, min(hard, cfg["base"] + min(zombies, cfg["max_expand"])))

    def _elastic_candidate_score(self, pair: str):
        """候选扫描分数；无分数返回 None（放行，由白名单/趋势闸门把关）。

        回测：取历史扫描分数表 _historical_universe_scores；
        实盘：读取最近一轮扫描写入白名单状态 KV 的 scores（与回测同口径）。
        """
        scores = getattr(self, "_historical_universe_scores", None)
        if not isinstance(scores, dict) and not self._is_backtesting():
            try:
                from core.config_manager import ConfigManager
                state = ConfigManager.get_bot_kv(self._whitelist_state_key())
                if isinstance(state, dict) and isinstance(state.get("scores"), dict):
                    scores = state["scores"]
            except Exception:
                scores = None
        if not isinstance(scores, dict):
            return None
        v = scores.get(pair)
        try:
            if v is None:
                return None
            f = float(v)
            return f if np.isfinite(f) else None
        except (TypeError, ValueError):
            return None

    # ── 信号驱动换币（Signal-driven entry）──
    def _is_multifactor_grid(self) -> bool:
        """多因子网格模式（非对冲、启用动态白名单）：信号驱动换币仅作用于该模式。"""
        g = self._grid_cfg()
        if g.get("hedge_mode"):
            return False
        if g.get("dynamic_whitelist"):
            return True
        if self._is_backtesting() and g.get("scanner_enabled"):
            return True
        return False

    def _pinned_pairs(self) -> list:
        """多因子手选常驻白名单（非对冲多因子网格，按方向取字段）。"""
        g = self._grid_cfg() or {}
        if bool(g.get("hedge_mode")):
            return []
        if not (g.get("dynamic_whitelist") or g.get("scanner_enabled") or g.get("smart_range_mode")):
            return []
        key = "pinned_pairs_short" if bool(getattr(self, "_is_short", False)) else "pinned_pairs"
        pairs = []
        for item in (g.get(key) or []):
            name = item.get("name") if isinstance(item, dict) else item
            if isinstance(name, str) and name and name not in pairs:
                pairs.append(name)
        return pairs

    def _is_pinned_pair(self, pair) -> bool:
        return bool(pair) and str(pair) in (self._pinned_pairs() or [])

    def _restart_reentry_allowed(self, pair) -> bool:
        """网格全平后「平仓后入场」重启是否允许：

        - 非多因子模式（手动网格等）：沿用开关；
        - 对冲模式：由 pure_hedge_immediate_reentry_enabled 单独驱动该分支（这里也放行）；
        - 多因子模式：仅手选常驻（pinned）对允许 restart；非 pinned 对
          由「平仓移出白名单 → 扫描换币 → 新信号再进」的信号驱动链路负责，
          不在此处抢跑。
        """
        if not bool((self._grid_cfg() or {}).get("restart_after_all_tp", False)):
            return False
        if not self._is_multifactor_grid():
            return True
        return bool(getattr(self, "_is_pinned_pair", lambda _p: False)(pair))

    def _pinned_reentry_enabled(self) -> bool:
        return bool((self._grid_cfg() or {}).get("restart_after_all_tp", False))

    def _mark_pinned_reentry(self, pair, current_time=None):
        if not self._pinned_reentry_enabled() or not pair:
            return
        try:
            ts = current_time.timestamp() if hasattr(current_time, "timestamp") else time.time()
        except Exception:
            ts = time.time()
        self._pinned_reentry_pending[str(pair)] = {"ts": float(ts)}

    def _pinned_reentry_pending_for(self, pair, current_time=None) -> bool:
        pair_key = str(pair or "")
        info = self._pinned_reentry_pending.get(pair_key)
        if not info:
            return False
        try:
            now = (
                current_time.timestamp() if hasattr(current_time, "timestamp")
                else time.time()
            )
        except Exception:
            now = time.time()
        ts = float((info or {}).get("ts") or 0.0)
        if ts <= 0 or now - ts > 1800:
            self._pinned_reentry_pending.pop(pair_key, None)
            return False
        return True

    def _clear_pinned_reentry(self, pair):
        self._pinned_reentry_pending.pop(str(pair or ""), None)

    def _close_swap_enabled(self) -> bool:
        """平仓换币开关：平仓 flat 后是否立即全池扫描补位（默认开启）。"""
        return bool((self._grid_cfg() or {}).get("close_swap_enabled", True))

    def _entry_position_limits(self):
        """多因子首仓位置过滤阈值（默认只拦极端高位/低位；支持配置覆盖便于参数扫描）。"""
        g = self._grid_cfg() or {}
        try:
            max_long = float(g.get("entry_max_range_pos_long", self._ENTRY_MAX_RANGE_POS_LONG))
        except (TypeError, ValueError):
            max_long = self._ENTRY_MAX_RANGE_POS_LONG
        try:
            min_short = float(g.get("entry_min_range_pos_short", self._ENTRY_MIN_RANGE_POS_SHORT))
        except (TypeError, ValueError):
            min_short = self._ENTRY_MIN_RANGE_POS_SHORT
        if not np.isfinite(max_long):
            max_long = self._ENTRY_MAX_RANGE_POS_LONG
        if not np.isfinite(min_short):
            min_short = self._ENTRY_MIN_RANGE_POS_SHORT
        return max(0.0, min(1.0, max_long)), max(0.0, min(1.0, min_short))

    def _signal_driven_cfg(self) -> dict:
        """信号驱动配置解析：多因子模式参数全部内化（不再暴露配置），
        最低评分复用多因子「最优入选分」scanner_optimal_min_score。"""
        cfg = pure_signal_driven_cfg(self._grid_cfg())
        if self._is_multifactor_grid():
            g = self._grid_cfg() or {}
            try:
                min_score = float(g.get("scanner_optimal_min_score", 55.0) or 55.0)
            except (TypeError, ValueError):
                min_score = 55.0
            cfg.update({
                "enable": True,
                "pool_mult": self._SIGNAL_POOL_MULT,
                "min_score": max(0.0, min(100.0, min_score)),
                "score_ttl_hours": self._SIGNAL_TTL_HOURS,
                "score_grace_hours": self._SIGNAL_GRACE_HOURS,
                "stale_score_penalty": self._SIGNAL_STALE_PENALTY,
                "fresh_bars": self._SIGNAL_FRESH_BARS,
                "max_drift_steps": self._SIGNAL_MAX_DRIFT_STEPS,
                "pair_cooldown_hours": self._SIGNAL_PAIR_COOLDOWN_HOURS,
                "close_pick_fresh_first": False,
            })
        return cfg

    def _signal_driven_enabled(self) -> bool:
        """信号驱动：多因子网格默认开启；其他模式（对冲等）仍按旧开关。"""
        if self._is_multifactor_grid():
            return True
        cfg = self._signal_driven_cfg()
        if not cfg["enable"]:
            return False
        g = self._grid_cfg()
        if g.get("hedge_mode"):
            return True
        return bool(g.get("dynamic_whitelist") or g.get("scanner_enabled"))

    def _signal_score_age_hours(self, current_time) -> float:
        """评分缓存年龄（小时）：实盘=KV applied_at；回测=最近扫描时刻。无数据返回 inf。"""
        try:
            now_ts = pd.Timestamp(current_time).timestamp()
        except Exception:
            now_ts = time.time()
        if self._is_backtesting():
            last = getattr(self, "_historical_universe_last_scan", None)
            if last is None:
                return float("inf")
            try:
                last_ts = pd.Timestamp(last).timestamp()
            except Exception:
                return float("inf")
            return max(0.0, (now_ts - last_ts) / 3600.0)
        try:
            from core.config_manager import ConfigManager
            state = ConfigManager.get_bot_kv(self._whitelist_state_key())
            if isinstance(state, dict):
                applied = float(state.get("applied_at") or 0.0)
                if applied > 0:
                    return max(0.0, (now_ts - applied) / 3600.0)
        except Exception:
            pass
        return float("inf")

    def _record_entry_reject(self, reason: str, pair=None) -> None:
        """记录一次入场拒绝原因（回测结束汇总输出；开销极小，实盘同样计数）。
        pair 非空时同步记录该交易对最近一次未开仓原因（实盘节流写 KV 供后端/UI 展示）。"""
        key = str(reason or "unknown")
        try:
            counts = getattr(self, "_entry_reject_counts", None)
            if counts is None:
                counts = {}
                self._entry_reject_counts = counts
            counts[key] = counts.get(key, 0) + 1
        except Exception:
            pass
        if pair:
            try:
                self._record_pair_entry_status(str(pair), key)
            except Exception:
                pass

    def _pair_status_key(self) -> str:
        return f"grid_whitelist_pair_status_{self._bot_id}_{self._side_str}"

    def _record_pair_entry_status(self, pair: str, reason: str) -> None:
        """记录交易对最近一次未开仓原因；实盘节流写入 KV 供 whitelist-status 展示。"""
        state = getattr(self, "_pair_reject_state", None)
        if not isinstance(state, dict):
            state = {}
            self._pair_reject_state = state
        prev = state.get(pair)
        now = _time.time()
        changed = (not isinstance(prev, dict)) or prev.get("reason") != reason
        state[pair] = {"reason": reason, "at": now}
        if self._is_backtesting():
            return
        last_flush = float(getattr(self, "_pair_reject_flush_ts", 0.0) or 0.0)
        if not changed and now - last_flush < 30.0:
            return
        try:
            from core.config_manager import ConfigManager
            ConfigManager.set_bot_kv(
                self._pair_status_key(),
                {"pairs": dict(state), "updated_at": now},
            )
            self._pair_reject_flush_ts = now
        except Exception:
            pass

    def _clear_pair_entry_status(self, pair: str) -> None:
        """开仓成功后清除该对未开仓原因。"""
        state = getattr(self, "_pair_reject_state", None)
        if not isinstance(state, dict) or pair not in state:
            return
        state.pop(pair, None)
        if self._is_backtesting():
            return
        try:
            from core.config_manager import ConfigManager
            ConfigManager.set_bot_kv(
                self._pair_status_key(),
                {"pairs": dict(state), "updated_at": _time.time()},
            )
        except Exception:
            pass

    def _log_entry_reject_summary(self, tag: str = "回测结束") -> None:
        """输出入场拒绝原因计数汇总（按次数降序）。"""
        try:
            counts = getattr(self, "_entry_reject_counts", None) or {}
            if not counts:
                logger.info(f"{GRID_TAG} [{tag}] 入场拒绝统计: 无拒绝记录")
                return
            total = sum(counts.values())
            parts = ", ".join(
                f"{k}={v}" for k, v in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
            )
            logger.info(f"{GRID_TAG} [{tag}] 入场拒绝统计(共{total}次): {parts}")
        except Exception:
            pass

    def _record_entry_signal(self, pair, current_time, rate, entry_tag=""):
        """记录最近一次入场信号（供保鲜判定与平仓后优先选信号用）。

        回测不记录：回测中 populate_entry_trend 一次性跑完整区间、confirm 逐根 K 调用，
        记录时间戳与价格无法代表“当前 K 的信号”；回测保鲜门已跳过，无需此记录。"""
        if self._is_backtesting():
            return
        try:
            ts = pd.Timestamp(current_time).timestamp()
        except Exception:
            ts = time.time()
        self._signal_records[str(pair)] = {
            "ts": float(ts),
            "price": float(rate or 0.0),
            "tag": str(entry_tag or ""),
        }

    def _log_signal_rescan_bucket(self, pair, current_time, reason, empty_wl, cooldown_h):
        """信号驱动补扫日志降噪：按 4h 快照桶汇总。

        每个桶仅在首次触发时打一条 info（桶切换时顺带汇总上一桶次数/对数），
        单对明细降为 debug，避免回测中逐对刷屏挤占成交日志。"""
        try:
            bucket = pd.Timestamp(current_time).floor("4h")
        except Exception:
            bucket = None
        state = getattr(self, "_signal_rescan_log", None)
        if not isinstance(state, dict) or state.get("bucket") != bucket:
            prev = state if isinstance(state, dict) else {}
            prev_count = int(prev.get("count") or 0)
            if prev_count:
                logger.info(
                    f"{GRID_TAG} 信号驱动定向补扫桶汇总 | bucket={prev.get('bucket')} | "
                    f"触发{prev_count}次 | 涉及{len(prev.get('pairs') or ())}个交易对"
                )
            state = {"bucket": bucket, "count": 0, "pairs": set()}
            self._signal_rescan_log = state
        state["count"] = int(state.get("count") or 0) + 1
        try:
            state["pairs"].add(str(pair))
        except Exception:
            pass
        cooldown_desc = "空白名单放宽冷却" if empty_wl else f"同对冷却={cooldown_h:g}h"
        if state["count"] == 1:
            logger.info(
                f"{GRID_TAG} 本桶信号驱动定向补扫已触发 | bucket={bucket} | "
                f"首个信号对={pair} | reason={reason} | {cooldown_desc}"
            )
        else:
            logger.debug(
                f"{GRID_TAG} [{pair}] 信号驱动定向补扫 | reason={reason} | {cooldown_desc}"
            )

    def _maybe_trigger_signal_rescan(self, pair, current_time, reason=""):
        """评分过期/缺失时触发定向补扫：同对冷却 + 全局节流；扫描进行中入待扫队列。

        实盘走现有 _trigger_dynamic_whitelist_scan（串行队列+锁）；
        回测走 _schedule_historical_whitelist_refresh（下一根 K 生效）。

        降噪：空白名单节流改为按 K 线/时间桶（每桶至多一次，且不短于
        _EMPTY_WL_SIGNAL_RESCAN_SECONDS）；回测中本根 K 已调度下一根
        刷新（_historical_universe_pending_at == current_time + timeframe）
        时重复触发静默返回；日志按 4h 快照桶汇总，单对明细走 debug。"""
        cfg = self._signal_driven_cfg()
        cooldown_h = float(cfg.get("pair_cooldown_hours", 2.0))
        try:
            now_ts = pd.Timestamp(current_time).timestamp()
        except Exception:
            now_ts = time.time()
        try:
            tf_secs = float(self._timeframe_seconds())
        except Exception:
            tf_secs = 300.0
        if not np.isfinite(tf_secs) or tf_secs <= 0:
            tf_secs = 300.0
        empty_wl = not self._get_effective_whitelist()
        if empty_wl:
            # 空白名单：不受对级冷却限制，按 K 线/时间桶节流
            # （桶宽 = max(K线周期, _EMPTY_WL_SIGNAL_RESCAN_SECONDS)，每桶至多补扫一次）
            min_gap = float(getattr(self, "_EMPTY_WL_SIGNAL_RESCAN_SECONDS", 120.0) or 0.0)
            bucket_step = max(tf_secs, min_gap if min_gap > 0 else tf_secs)
            empty_bucket = int(now_ts // bucket_step)
            if getattr(self, "_signal_rescan_empty_bucket", None) == empty_bucket:
                return
        else:
            until = float(self._signal_cooldown_until.get(str(pair), 0.0) or 0.0)
            if until > now_ts:
                return
            if now_ts - float(getattr(self, "_signal_scan_last_ts", 0.0) or 0.0) < 60.0:
                return
        try:
            hist = self._is_backtesting() and self._historical_scanner_enabled()
        except Exception:
            hist = False
        if hist:
            # 本根 K 已调度下一根刷新：重复触发静默返回
            # （调度幂等，无需重复记录冷却/节流，也不再打印）
            try:
                ts = pd.Timestamp(current_time)
                ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
                expected_pending = ts + pd.Timedelta(seconds=tf_secs)
                pending = getattr(self, "_historical_universe_pending_at", None)
                if pending is not None and pd.Timestamp(pending) == expected_pending:
                    logger.debug(
                        f"{GRID_TAG} [{pair}] 信号驱动定向补扫已在本根 K 调度，跳过重复触发"
                    )
                    return
            except Exception:
                pass
        self._signal_scan_last_ts = now_ts
        if empty_wl:
            self._signal_rescan_empty_bucket = empty_bucket
        else:
            self._signal_cooldown_until[str(pair)] = now_ts + cooldown_h * 3600.0
        _pb = getattr(self, "_perf_bump", None)
        if _pb:
            _pb("signal_rescan_accepted")
        self._log_signal_rescan_bucket(pair, current_time, reason, empty_wl, cooldown_h)
        if hist:
            self._schedule_historical_whitelist_refresh(current_time, closed_pair="")
            return
        if self._is_whitelist_scanning():
            self._enqueue_pending_scan(str(pair))
            return
        self._fire_dynamic_whitelist_scan("")

    def _check_signal_admission(self, pair, rate, current_time, step=0.0):
        """信号准入判定 → (ok, reason)。未开启信号驱动时恒 (True, 'disabled')。

        - 评分门禁：复用 _elastic_candidate_score（实盘 KV / 回测分数表同口径）+ TTL；
        - 保鲜门禁：最近信号记录的时效与价格漂移；
        - 评分过期时顺带触发定向补扫（节流后）。"""
        if not self._signal_driven_enabled():
            return True, "disabled"
        cfg = self._signal_driven_cfg()
        score = self._elastic_candidate_score(pair)
        age_h = self._signal_score_age_hours(current_time)
        ok, reason = pure_signal_admission(score, age_h, cfg)
        if not ok:
            if reason in ("score_stale", "no_score", "score_low_stale"):
                self._maybe_trigger_signal_rescan(pair, current_time, reason=reason)
            return False, reason
        if reason == "ok_stale":
            # 宽限期旧快照仍达标：放行本笔，同时异步补扫刷新评分
            self._maybe_trigger_signal_rescan(pair, current_time, reason="score_grace")
        # 继承对冲换币成本门（滞回）：新对评分须高出现有最差持仓对至少 gain
        gain = 0.0
        try:
            gain = float((self._grid_cfg() or {}).get("hedge_swap_min_score_gain", 0.0) or 0.0)
            if not np.isfinite(gain) or gain < 0:
                gain = 0.0
        except (TypeError, ValueError):
            gain = 0.0
        if gain > 0 and score is not None and self._grid_cfg().get("hedge_mode"):
            worst = None
            try:
                for t in Trade.get_trades_proxy(is_open=True):
                    s = self._elastic_candidate_score(getattr(t, "pair", "") or "")
                    if s is not None and (worst is None or s < worst):
                        worst = s
            except Exception:
                worst = None
            if worst is not None and float(score) < worst + gain:
                return False, "swap_gain_low"
        rec = self._signal_records.get(str(pair)) if hasattr(self, "_signal_records") else None
        # 回测跳过保鲜门：freqtrade 回测中 populate_entry_trend 只对完整区间调用一次，
        # 无法按当前 K 刷新信号记录；且多因子强制 immediate 每根 K 都有信号，
        # 保鲜（时效/漂移）在回测无意义，仅在实盘用于防止延迟追价。
        if rec and not self._is_backtesting():
            try:
                now_ts = pd.Timestamp(current_time).timestamp()
            except Exception:
                now_ts = time.time()
            ok2, reason2 = pure_signal_freshness(
                rec.get("ts"), rec.get("price"), rate, now_ts,
                self._timeframe_seconds(), cfg.get("fresh_bars", 2),
                step, cfg.get("max_drift_steps", 0.5),
            )
            if not ok2:
                return False, reason2
        return True, "ok"

    def _remove_pair_from_whitelist(self, pair) -> bool:
        """平仓即移出白名单成员（无条件，多因子模式）：不等扫描，旧对不再占候选池。

        - 实盘：改写白名单状态 KV 的 whitelist 列表（_get_effective_whitelist 立即生效，
          后续扫描基线也读该 KV，不会再保留该对）；
        - 回测：直接从 _historical_universe_whitelist 移除并记入 pending_closed。"""
        pair = str(pair or "")
        if not pair:
            return False
        # 手选常驻白名单平仓后不移出
        if getattr(self, "_is_pinned_pair", lambda _p: False)(pair):
            return False
        if self._is_backtesting():
            removed = False
            wl = getattr(self, "_historical_universe_whitelist", None)
            if isinstance(wl, set) and pair in wl:
                wl.discard(pair)
                removed = True
            try:
                pending = getattr(self, "_historical_universe_pending_closed", None)
                if pending is not None:
                    pending.add(pair)
            except Exception:
                pass
            if removed:
                logger.info(f"{GRID_TAG} [{pair}] 平仓即移出历史白名单成员（回测）")
            return removed
        try:
            from core.config_manager import ConfigManager
            key = self._whitelist_state_key()
            state = ConfigManager.get_bot_kv(key)
            if not isinstance(state, dict):
                return False
            wl = state.get("whitelist")
            if not isinstance(wl, list) or pair not in [str(p) for p in wl]:
                return False
            new_state = dict(state)
            new_state["whitelist"] = [str(p) for p in wl if str(p) != pair]
            new_state["removed_pair"] = pair
            new_state["removed_at"] = time.time()
            ConfigManager.set_bot_kv(key, new_state)
            logger.info(
                f"{GRID_TAG} [{pair}] 平仓即移出白名单成员 | 剩余白名单={new_state['whitelist']}"
            )
            return True
        except Exception as e:
            logger.warning(f"{GRID_TAG} [{pair}] 平仓移出白名单成员失败: {e}")
            return False

    def _fresh_signal_exists(self, current_time, pair=None) -> bool:
        """是否存在保鲜期内的新鲜入场信号（pair 非空时仅检查该对）。"""
        if not self._signal_driven_enabled():
            return False
        cfg = self._signal_driven_cfg()
        try:
            now_ts = pd.Timestamp(current_time).timestamp()
        except Exception:
            now_ts = time.time()
        tf_sec = max(1.0, float(self._timeframe_seconds()))
        fresh_bars = int(cfg.get("fresh_bars", 2))
        records = getattr(self, "_signal_records", {}) or {}
        if pair:
            rec = records.get(str(pair))
            if not isinstance(rec, dict):
                return False
            ts = float(rec.get("ts") or 0.0)
            return ts > 0 and (now_ts - ts) / tf_sec <= fresh_bars
        for rec in records.values():
            if not isinstance(rec, dict):
                continue
            ts = float(rec.get("ts") or 0.0)
            if ts > 0 and (now_ts - ts) / tf_sec <= fresh_bars:
                return True
        return False

    def _on_flat_maybe_scan(self, trade, current_time=None, time_stop_exit: bool = False):
        """平仓完全 flat 后的统一入口（实盘/回测同口径）。

        多因子网格模式：
        1) 无条件把 closed_pair 移出白名单成员（不等扫描）；
        2) 「平仓换币」开启 → 立即全池扫描补位；关闭 → 只移出不补位，
           等待后续开仓信号/定向补扫自然补位。
        手选常驻白名单（pinned）：平仓后保留白名单、不触发换币；启用
        restart_after_all_tp 时打立即重开标记（时间止损/整体止损除外）。
        其他模式（对冲/非多因子）沿用原 _trigger_dynamic_whitelist_scan 行为。"""
        pair = getattr(trade, "pair", "") or ""
        if self._is_multifactor_grid():
            if getattr(self, "_is_pinned_pair", lambda _p: False)(pair):
                logger.info(
                    f"{GRID_TAG} [{pair}] 手选常驻白名单平仓：保留白名单、不触发换币"
                )
                if (
                    getattr(self, "_pinned_reentry_enabled", lambda: False)()
                    and not time_stop_exit
                    and not self._get_bool(trade, "grid_stopped", False)
                ):
                    getattr(self, "_mark_pinned_reentry", lambda *a, **k: None)(
                        pair, current_time
                    )
                return
            self._remove_pair_from_whitelist(pair)
            if self._close_swap_enabled():
                self._trigger_dynamic_whitelist_scan(trade, current_time=current_time)
            else:
                logger.info(
                    f"{GRID_TAG} [{pair}] 平仓换币已关闭：仅移出白名单成员，"
                    f"等待开仓信号/定向补扫自然补位"
                )
            return
        try:
            if self._signal_driven_enabled():
                cfg = self._signal_driven_cfg()
                if cfg.get("close_pick_fresh_first") and self._fresh_signal_exists(current_time):
                    logger.info(
                        f"{GRID_TAG} [{pair}] 平仓后存在新鲜入场信号，"
                        f"跳过全量扫描，等待信号直接开仓"
                    )
                    return
        except Exception:
            pass
        self._trigger_dynamic_whitelist_scan(trade, current_time=current_time)

    def _elastic_slot_state(self, pair, current_time) -> str:
        """返回 'normal' | 'expand' | 'blocked'。

        - normal ：未占满基础上限，走基础名额（不受扩张约束）
        - expand ：已占满基础上限，但满足扩张条件（扫描分数 ≥ 阈值），可占用扩张槽位
        - blocked：已占满有效上限，或扫描分数不满足
        """
        cfg = self._elastic_slots_cfg()
        if not cfg:
            return "normal"
        open_count = len(self._open_trades_cached(current_time))
        if open_count < cfg["base"]:
            self._hot_log_reset(("elastic_effective", pair))
            self._hot_log_reset(("elastic_score", pair))
            self._hot_log_reset(("elastic_expand", pair))
            return "normal"

        zombies = self._elastic_zombie_count(current_time)
        effective = cfg["base"] + min(zombies, cfg["max_expand"])
        if open_count >= effective:
            self._hot_log_once(
                ("elastic_effective", pair),
                f"{GRID_TAG} [{pair}] 弹性仓位拦截：open={open_count} >= 有效上限 {effective}"
                f"（基础 {cfg['base']} + 僵尸 {zombies}/{cfg['max_expand']}）",
            )
            return "blocked"

        # 全部持仓占用率由 confirm_trade_entry 前置的 _grid_margin_limit_block 兜底：
        # 占用超过「全部持仓占用率」上限时，新开仓（含扩张槽位）会在前置闸门被拦截。

        # 扫描模式：候选分数门槛（分数不可得时不拦截，交给白名单/趋势闸门）
        score = self._elastic_candidate_score(pair)
        if score is not None and score < self._ELASTIC_SCORE_MIN:
            self._hot_log_once(
                ("elastic_score", pair),
                f"{GRID_TAG} [{pair}] 弹性槽位扩张被分数拦截：score={score:.1f} < {self._ELASTIC_SCORE_MIN:.1f}",
            )
            return "blocked"
        self._hot_log_reset(("elastic_score", pair))

        self._hot_log_once(
            ("elastic_expand", pair),
            f"{GRID_TAG} [{pair}] 弹性槽位扩张通过：open={open_count} 僵尸={zombies} "
            f"有效上限={cfg['base'] + min(zombies, cfg['max_expand'])} score={score if score is not None else 'n/a'}",
        )
        return "expand"

    def _trade_margin_usdt(self, trade, price=None) -> float:
        """单个交易的保证金占用（USDT）。优先用 freqtrade 维护的 stake_amount，
        缺失时按 名义价值/杠杆 估算。"""
        try:
            stake = float(getattr(trade, "stake_amount", 0) or 0)
            if stake > 0 and np.isfinite(stake):
                return stake
        except Exception:
            pass
        try:
            qty = abs(float(getattr(trade, "amount", 0) or 0))
            lev = float(getattr(trade, "leverage", 1.0) or 1.0)
            if lev <= 0 or not np.isfinite(lev):
                lev = 1.0
            p = float(price or getattr(trade, "open_rate", 0.0) or 0.0)
            if qty > 0 and p > 0:
                return (qty * p) / lev
        except Exception:
            pass
        return 0.0

    def _own_side_trades(self, trades):
        """过滤出本方向交易：对冲联合回测中两腿共享 freqtrade Trade 表，
        实盘各 bot 独立进程/DB 只含本方向持仓，按 is_short 对齐实盘口径。
        单方向 bot 中该过滤为恒等操作。"""
        want_short = bool(self._is_short)
        return [
            t for t in (trades or [])
            if bool(getattr(t, "is_short", False)) == want_short
        ]

    def _grid_margin_usage(self, trade=None, price=0.0):
        """返回 (pair_margin, total_margin)：本交易对与本进程全部持仓的保证金占用（USDT）。"""
        pair_margin = 0.0
        total_margin = 0.0
        try:
            open_trades = list(Trade.get_trades_proxy(is_open=True))
        except Exception:
            open_trades = []
        # 对冲回测两腿共享 Trade 表：total_margin 只统计本方向持仓，
        # 对齐实盘「本进程全部持仓」口径（对腿保证金由对侧引擎自行计量）。
        open_trades = self._own_side_trades(open_trades)
        seen = False
        for t in open_trades:
            is_target = trade is not None and getattr(t, "id", None) == getattr(trade, "id", None)
            m = self._trade_margin_usdt(t, float(price) if is_target else None)
            total_margin += m
            if is_target:
                pair_margin = m
                seen = True
        if trade is not None and not seen:
            pair_margin = self._trade_margin_usdt(trade, price)
            total_margin += pair_margin
        return pair_margin, total_margin

    def _grid_margin_limit_block(self, pair, trade=None, price=0.0, additional_margin=0.0) -> bool:
        """保证金占用风控：单交易对 / 全部持仓占用率超限时返回 True（禁止加仓/开新仓）。
        所有数据均来自本地账本与钱包缓存，不产生交易所请求（避免限频压力）；
        日志仅在命中集合变化时输出，防止每根 K 线刷屏。"""
        g = self._grid_cfg()
        pair_en = bool(g.get("pair_margin_limit_enable", False))
        # 全部持仓占用率以显式开关为准，不再隐式依赖 smart_range_mode/hedge_mode：
        # 实盘每个 bot 是独立进程，只能统计本进程持仓（对冲两腿各自计量）；
        # 手动单币模式下与单对限制口径重叠但无害。
        total_en = bool(g.get("total_margin_limit_enable", False))
        key = pair or (getattr(trade, "pair", "") or "")
        if not (pair_en or total_en):
            self._margin_limit_active.pop(key, None)
            return False

        allocated = self._grid_allocated_funds()
        if allocated <= 0:
            return False

        try:
            pair_ratio = float(g.get("pair_margin_ratio", 10.0) or 0.0)
        except Exception:
            pair_ratio = 10.0
        pair_ratio = max(0.0, pair_ratio)

        try:
            total_ratio = float(g.get("total_margin_ratio", 0.0) or 0.0)
        except Exception:
            total_ratio = 0.0
        if total_ratio <= 0:
            # 兜底自动值 = 单交易对占用率 × 最大持仓数（并发持仓/交易对数）
            try:
                max_pos = int((self.config or {}).get("max_open_trades", 0) or 0)
            except Exception:
                max_pos = 0
            if max_pos <= 0:
                max_pos = self._cfg_int(g, "max_open_grids", 0)
            if max_pos <= 0:
                max_pos = self._cfg_int(g, "grid_count", 20)
            total_ratio = pair_ratio * max(1, max_pos)

        pair_margin, total_margin = self._grid_margin_usage(trade, price)

        hits = []
        pair_limit = allocated * pair_ratio / 100.0
        total_limit = allocated * total_ratio / 100.0
        if pair_en and pair_ratio > 0 and pair_margin + additional_margin >= pair_limit:
            hits.append("pair")
        if total_en and total_ratio > 0 and total_margin + additional_margin >= total_limit:
            hits.append("total")

        # 限频日志：仅在命中集合变化时输出
        prev = self._margin_limit_active.get(key, set())
        cur = set(hits)
        for kind in sorted(prev - cur):
            logger.info(f"{GRID_TAG} [{key}] 保证金占用{kind}限制已恢复 | 可继续加仓")
        for kind in sorted(cur - prev):
            if kind == "pair":
                logger.warning(
                    f"{GRID_TAG} [{key}] 单交易对保证金占用超限，停止加仓 | "
                    f"占用={pair_margin:.2f} USDT >= 上限={pair_limit:.2f} "
                    f"(可用资金={allocated:.2f} × {pair_ratio:.1f}%)"
                )
            else:
                logger.warning(
                    f"{GRID_TAG} [{key}] 全部持仓保证金占用超限，停止加仓 | "
                    f"占用={total_margin:.2f} USDT >= 上限={total_limit:.2f} "
                    f"(可用资金={allocated:.2f} × {total_ratio:.1f}%)"
                )
        if cur:
            self._margin_limit_active[key] = cur
        else:
            self._margin_limit_active.pop(key, None)
        return bool(cur)

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe = super().populate_indicators(dataframe, metadata)
        if self._is_backtesting() and self._smart_range_days():
            if (
                    "grid_lower_1d" in dataframe.columns
                    and "grid_upper_1d" in dataframe.columns
            ):
                return dataframe
            partial = [
                col for col in ("grid_lower_1d", "grid_upper_1d")
                if col in dataframe.columns
            ]
            if partial:
                dataframe = dataframe.drop(columns=partial)
        pair = metadata.get("pair")
        if self._is_backtesting() and "date" in dataframe and len(dataframe) > 0:
            try:
                self._bt_last_candle_time = dataframe["date"].iloc[-1]
            except Exception:
                pass
            daily = self.dp.get_pair_dataframe(pair=pair, timeframe="1d")
            days = self._smart_range_days()
            if daily is not None and not daily.empty:
                daily = daily[["date", "low", "high"]].copy()
                # shift(1)：日线 rolling 含当日 K 线，merge_informative_pair
                # 会把当日值 ffill 到当日全部分钟K → 无 shift 存在未来函数；
                # 与下方 _historical_grid_bounds 兜底分支的 shift(1) 口径一致。
                daily["grid_lower"] = daily["low"].rolling(
                    window=days, min_periods=days
                ).min().shift(1) * 0.99
                daily["grid_upper"] = daily["high"].rolling(
                    window=days, min_periods=days
                ).max().shift(1) * 1.01
                dataframe = merge_informative_pair(
                    dataframe,
                    daily[["date", "grid_lower", "grid_upper"]],
                    self.timeframe,
                    "1d",
                    ffill=True,
                )
        return dataframe

    # ★ 统一止盈口径：tp_per_grid_pct > 0 用锚点百分比，否则用网格步长
    def _grid_reduce_distance(self, trade, anchor_price: float, step: float | None = None) -> float:
        """返回下一次减仓距离（价格差）。薄封装纯函数 pure_grid_reduce_distance。

        唯一口径：tp_pct>0 时 = 该格 entry × 百分比，否则 = 网格步长。
        step 未给时按 trade/全局网格步长回退（类侧解析后传入纯函数）。
        """
        try:
            anchor = float(anchor_price)
        except (TypeError, ValueError):
            return 0.0
        if anchor <= 0 or not np.isfinite(anchor):
            return 0.0
        tp_pct = self._effective_tp_pct()
        if tp_pct > 0:
            return pure_grid_reduce_distance(anchor, step, tp_pct)
        if step is None or step <= 0 or not np.isfinite(step):
            step = self._trade_grid_step(trade) if trade is not None else self._get_grid_step()
        return pure_grid_reduce_distance(anchor, step, tp_pct)

    def _grid_next_reduce_price(self, trade, anchor_price: float, step: float | None = None) -> float:
        """减仓触发价 = 锚点 ∓ 统一止盈距离（空头向下、多头向上）。
        薄封装：步长回退由 _grid_reduce_distance 解析，方向化由纯函数完成。"""
        distance = self._grid_reduce_distance(trade, anchor_price, step)
        if distance <= 0:
            return 0.0
        if self._is_short:
            return float(anchor_price) - distance
        return float(anchor_price) + distance

    def _grid_slot_reduce_targets(self, trade, positions, step: float | None = None,
                                  lower=None, upper=None) -> dict:
        """每个持仓格独立止盈价：{idx: target_price}，与多空/回测口径统一。
        等比网格按该格 entry 计算动态步长，避免用最低格步长近似所有格位。"""
        targets = {}
        for k, v in (positions or {}).items():
            if not isinstance(v, dict):
                continue
            try:
                idx = int(k)
                entry = float(v.get("entry", 0.0) or 0.0)
                qty = float(v.get("qty", 0.0) or 0.0)
            except (TypeError, ValueError):
                continue
            if entry <= 0 or qty <= 0 or not np.isfinite(entry):
                continue
            slot_step = step
            if lower is not None and upper is not None and lower > 0 and upper > lower:
                dynamic_step = self._grid_step_at_price(lower, upper, entry)
                if dynamic_step > 0:
                    slot_step = dynamic_step
            target = self._grid_next_reduce_price(trade, entry, slot_step)
            if target > 0 and np.isfinite(target):
                targets[idx] = target
        return targets

    def _next_slot_reduce_price(self, trade, positions, step: float | None = None,
                                lower=None, upper=None) -> float:
        """下次减仓价 = 最新剩余格自己的止盈价（无持仓格时返回 0）。"""
        targets = self._grid_slot_reduce_targets(
            trade, positions, step, lower=lower, upper=upper
        )
        if not targets:
            return 0.0
        return float(targets[max(targets.keys())])

    # ============================================================
    # 超时释放一格（grid.time_stop）：长时间无成交时，按排序规则
    # 选出一格浮亏格，注入常规减仓链路（grid_reduce_multi），
    # 复用 pending_reduce / 可成交性校验 / 分格已实现盈亏记账。
    # 释放成交会刷新 last_fill_time，天然实现"再超时再释放一格"。
    # ============================================================

    def _hedge_leg_guard_cfg(self) -> dict:
        """解析对冲单腿护栏配置（仅 hedge_mode 生效；0 表示关闭）。"""
        return pure_hedge_leg_guard_cfg(self._grid_cfg())

    def _hedge_entry_filter_bypass(self) -> bool:
        """对冲成对开仓模式：跳过腿方向性入场过滤（趋势/EMA/日线），避免一侧被过滤导致裸腿。

        仅影响入场确认；加仓/重启的 trend_paused/EMA/日线闸门仍保留。
        """
        return pure_hedge_entry_filter_bypass(self._grid_cfg())

    def _hedge_immediate_reentry_enabled(self) -> bool:
        """对冲一腿 grid_reduce_full 完全平仓后是否立即重开（依赖网格平仓后入场开关）。"""
        return pure_hedge_immediate_reentry_enabled(self._grid_cfg())

    def _mark_hedge_reentry(self, pair, current_time=None):
        if not self._hedge_immediate_reentry_enabled() or not pair:
            return
        try:
            ts = current_time.timestamp() if hasattr(current_time, "timestamp") else time.time()
        except Exception:
            ts = time.time()
        self._hedge_reentry_pending[str(pair)] = {"ts": float(ts)}

    def _hedge_reentry_pending_for(self, pair, current_time=None) -> bool:
        pair_key = str(pair or "")
        info = self._hedge_reentry_pending.get(pair_key)
        if not info:
            return False
        try:
            now = (
                current_time.timestamp()
                if (current_time is not None and hasattr(current_time, "timestamp"))
                else time.time()
            )
        except Exception:
            now = time.time()
        ts = float((info or {}).get("ts") or 0.0)
        if ts <= 0 or now - ts > 1800:
            self._hedge_reentry_pending.pop(pair_key, None)
            return False
        return True

    def _clear_hedge_reentry(self, pair):
        self._hedge_reentry_pending.pop(str(pair or ""), None)

    # ── 对冲共享动态区间（两腿共享 bounds；仅 hedge_mode 生效）──────────
    def _hedge_shared_bounds_enabled(self) -> bool:
        g = self._grid_cfg()
        return bool(isinstance(g, dict) and g.get("hedge_mode"))

    def _hedge_pair_bounds_kv_key(self, pair) -> str:
        grp = str(self._hedge_group() or "")
        return f"hedge_pair_bounds_{grp}_{pair}"

    def _get_hedge_shared_bounds(self, pair):
        if not self._hedge_shared_bounds_enabled() or not pair:
            return None
        pair_key = str(pair)
        store = getattr(self, "_hedge_shared_bounds", None)
        if isinstance(store, dict):
            value = store.get(pair_key)
            if isinstance(value, dict):
                try:
                    lo = float(value.get("lower") or 0.0)
                    hi = float(value.get("upper") or 0.0)
                    if lo > 0 and hi > lo:
                        return lo, hi
                except (TypeError, ValueError):
                    pass
            return None
        if self._is_backtesting():
            # 回测不读实盘共享区间 KV（对冲组级键无 bot_id 命名空间，
            # 实盘区间会随实盘运行漂移，污染回测结果）
            return None
        try:
            from core.config_manager import ConfigManager
            data = ConfigManager.get_bot_kv(self._hedge_pair_bounds_kv_key(pair_key))
            if isinstance(data, dict):
                lo = float(data.get("lower") or 0.0)
                hi = float(data.get("upper") or 0.0)
                if lo > 0 and hi > lo:
                    return lo, hi
        except Exception:
            pass
        return None

    def _set_hedge_shared_bounds(self, pair, lower, upper, source="", trade=None):
        if not self._hedge_shared_bounds_enabled() or not pair:
            return
        try:
            lo = float(lower)
            hi = float(upper)
        except (TypeError, ValueError):
            return
        if not (np.isfinite(lo) and np.isfinite(hi) and lo > 0 and hi > lo):
            return
        pair_key = str(pair)
        payload = {
            "lower": lo,
            "upper": hi,
            "source": str(source or ""),
            "pair": pair_key,
            "updated_at": time.time(),
        }
        store = getattr(self, "_hedge_shared_bounds", None)
        if isinstance(store, dict):
            # 回测：两腿引擎共享同一内存字典，不写全局 KV，避免跨回测污染
            store[pair_key] = payload
        elif self._is_backtesting():
            # 单腿回测无共享 store：跳过 KV 写入，避免覆盖实盘对冲组区间
            return
        else:
            try:
                from core.config_manager import ConfigManager
                ConfigManager.set_bot_kv(
                    self._hedge_pair_bounds_kv_key(pair_key), payload
                )
            except Exception:
                pass
    def _sync_trade_bounds_from_hedge_shared(self, trade):
        """实盘跨进程：对侧腿更新共享区间后，本腿持仓在下一根 K 线对齐。"""
        if not self._hedge_shared_bounds_enabled():
            return False
        pair = str(getattr(trade, "pair", "") or "")
        shared = self._get_hedge_shared_bounds(pair)
        if not shared:
            return False
        lo, hi = shared
        cur_lo = self._get_float(trade, "grid_dyn_lower", 0.0)
        cur_hi = self._get_float(trade, "grid_dyn_upper", 0.0)
        if cur_lo > 0 and cur_hi > cur_lo and abs(cur_lo - lo) < 1e-9 and abs(cur_hi - hi) < 1e-9:
            return False
        self._set(trade, "grid_dyn_lower", lo)
        self._set(trade, "grid_dyn_upper", hi)
        anchor_levels = self._grid_anchor_levels(trade, lo, hi)
        if anchor_levels:
            _, _, next_add_p, next_reduce_p = anchor_levels
            self._set(trade, "grid_next_add_price", next_add_p)
            self._set(trade, "grid_next_reduce_price", next_reduce_p)
        logger.info(
            f"{GRID_TAG} 对齐对冲共享区间 | pair={pair} | 区间=[{lo:.4f}, {hi:.4f}]"
        )
        return True

    def _hedge_prepare_entry_bounds(self, pair, price, repair: bool, current_time=None):
        """对冲入场前：取共享区间；追踪平移/补腿重锚使其包含现价。"""
        shared = self._get_hedge_shared_bounds(pair)
        if shared is None:
            historical = self._historical_bounds_at(pair, current_time)
            base = historical or self._runtime_grid_bounds(pair)
            if not (base and base[0] > 0 and base[1] > base[0]):
                return None
            shared = (float(base[0]), float(base[1]))
            self._set_hedge_shared_bounds(pair, shared[0], shared[1], source="init")
        lo, hi = shared
        g = self._grid_cfg()
        trailing_up = bool(g.get("trailing_up", False))
        trailing_down = bool(g.get("trailing_down", False))
        step = self._get_grid_step_for_bounds(lo, hi)
        geometric = str(g.get("spacing_algo", "arithmetic")).lower() == "geometric"
        count = self._cfg_int(g, "grid_count", 0)
        ratio = (hi / lo) ** (1.0 / count) if geometric and count > 0 and lo > 0 else 0.0
        new_lo, new_hi, action = pure_hedge_adjust_bounds_for_price(
            lo, hi, price,
            step=step, trailing_up=trailing_up, trailing_down=trailing_down,
            geometric=geometric, ratio=ratio, allow_reanchor=repair,
        )
        if action:
            self._set_hedge_shared_bounds(pair, new_lo, new_hi, source=action)
            logger.info(
                f"{GRID_TAG} 对冲共享区间调整 | pair={pair} | action={action} | "
                f"现价={price:.4f} | 新区间=[{new_lo:.4f}, {new_hi:.4f}]"
            )
        return new_lo, new_hi

    # ── 对冲成对开仓：实盘跨 bot 就绪探测（KV 共享，对齐回测对侧 probe）──────

    def bot_loop_start(self, current_time, **kwargs) -> None:
        super().bot_loop_start(current_time, **kwargs)
        self._maybe_publish_hedge_entry_readiness(current_time)
        if self._is_backtesting() and not getattr(self, "_bt_reject_summary_logged", False):
            last_ts = getattr(self, "_bt_last_candle_time", None)
            if last_ts is not None:
                try:
                    if pd.Timestamp(current_time) >= pd.Timestamp(last_ts):
                        self._bt_reject_summary_logged = True
                        self._log_entry_reject_summary("回测结束")
                except Exception:
                    pass

    def _hedge_peer_side(self) -> str:
        return "short" if not self._is_short else "long"

    def _hedge_entry_ready_kv_key(self, pair, side=None) -> str:
        grp = str(self._hedge_group() or "")
        sd = str(side or self._side_str or ("short" if self._is_short else "long"))
        return f"hedge_entry_ready_{grp}_{sd}_{pair}"

    def _hedge_ready_max_age(self) -> float:
        try:
            tf_secs = float(self._timeframe_seconds())
        except Exception:
            tf_secs = 300.0
        return max(600.0, tf_secs * 3.0)

    def _publish_hedge_entry_readiness(self, pair, candle_str, ready, open_flag):
        if self._is_backtesting() or not self._hedge_shared_bounds_enabled():
            return
        if not self._hedge_group() or not pair:
            return
        from core.config_manager import ConfigManager
        try:
            ConfigManager.set_bot_kv(
                self._hedge_entry_ready_kv_key(pair),
                {
                    "pair": str(pair),
                    "side": "short" if self._is_short else "long",
                    "candle": str(candle_str or ""),
                    "ts": time.time(),
                    "ready": bool(ready),
                    "open": bool(open_flag),
                },
            )
        except Exception as e:
            now = time.time()
            last = getattr(self, "_hedge_ready_kv_err_ts", 0.0)
            if now - last > 60.0:
                self._hedge_ready_kv_err_ts = now
                logger.warning(
                    f"{GRID_TAG} [{pair}] side={self._side_str} "
                    f"hedge_ready KV 写入失败（对侧将视为不可入场）: {e}"
                )

    def _hedge_entry_ready_snapshot(self, pair, rate, current_time):
        """本腿此刻是否可入场（轻量门禁，无区间平移等副作用）→ (ready, open)。"""
        why = ""
        try:
            if self._is_whitelist_scanning() or self._is_hedge_switch_pending(pair):
                why = "whitelist_scanning_or_switch_pending"
            elif not self._is_pair_in_whitelist(pair):
                why = "not_in_whitelist"
            elif self._data_is_stale(pair, current_time):
                why = "stale_data"
            else:
                try:
                    open_trades = list(Trade.get_trades_proxy(pair=pair, is_open=True))
                except Exception:
                    open_trades = []
                same_side_open = any(
                    bool(getattr(t, "is_short", False)) == bool(self._is_short)
                    for t in open_trades
                )
                if same_side_open:
                    return False, True
                shared = self._get_hedge_shared_bounds(pair)
                if shared:
                    lo, hi = shared
                    if not pure_hedge_entry_range_ok(False, lo, hi, rate):
                        why = f"shared_bounds_out_of_range rate={rate} bounds=[{lo},{hi}]"
                if not why:
                    planned_stake = self._calc_grid_amount(trade=None, price=rate)
                    if self._grid_margin_limit_block(pair, None, rate, planned_stake):
                        why = "margin_limit"
                    elif self._elastic_slot_state(pair, current_time) == "blocked":
                        why = "elastic_slot_blocked"
                    else:
                        return True, False
            try:
                if _os.environ.get("GRID_CONFIRM_DEBUG") == "1":
                    logger.info(
                        f"{GRID_TAG} [{pair}] side={self._side_str} "
                        f"hedge_ready=False reason={why or 'unknown'}"
                    )
            except Exception:
                pass
            return False, False
        except Exception as e:
            try:
                if _os.environ.get("GRID_CONFIRM_DEBUG") == "1":
                    logger.info(
                        f"{GRID_TAG} [{pair}] side={self._side_str} "
                        f"hedge_ready=False reason=exception:{e}"
                    )
            except Exception:
                pass
            return False, False

    def _maybe_publish_hedge_entry_readiness(self, current_time):
        if self._is_backtesting():
            return
        if not self._hedge_shared_bounds_enabled() or not self._hedge_group():
            now_ts = time.time()
            if now_ts - getattr(self, "_hedge_ready_gate_off_ts", 0.0) > 300.0:
                self._hedge_ready_gate_off_ts = now_ts
                logger.info(
                    f"{GRID_TAG} side={self._side_str} hedge_ready publish 跳过: "
                    f"hedge_mode={self._grid_cfg().get('hedge_mode') if isinstance(self._grid_cfg(), dict) else '?'} "
                    f"hedge_group={self._hedge_group()!r}"
                )
            return
        candle_str = self._get_candle_str(current_time)
        try:
            _dbg = _os.environ.get("GRID_CONFIRM_DEBUG") == "1"
        except Exception:
            _dbg = False
        try:
            pairs = list(self._get_effective_whitelist() or [])
        except Exception:
            pairs = []
        if not pairs:
            try:
                pairs = list(
                    (self.config.get("exchange", {}) or {}).get("pair_whitelist", []) or []
                )
            except Exception:
                pairs = []
        if not pairs:
            now_ts = time.time()
            if now_ts - getattr(self, "_hedge_ready_empty_wl_ts", 0.0) > 300.0:
                self._hedge_ready_empty_wl_ts = now_ts
                logger.info(
                    f"{GRID_TAG} side={self._side_str} hedge_ready publish: "
                    f"白名单为空，本腿不发布任何就绪记录"
                )
        skip_logged = getattr(self, "_hedge_ready_skip_logged", None)
        if skip_logged is None:
            skip_logged = self._hedge_ready_skip_logged = {}
        for pair in pairs:
            if self._hedge_ready_published.get(pair) == candle_str:
                continue
            try:
                df, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
                if df is None or df.empty:
                    if skip_logged.get(pair) != candle_str:
                        skip_logged[pair] = candle_str
                        logger.info(
                            f"{GRID_TAG} [{pair}] side={self._side_str} "
                            f"hedge_ready publish skip: dp 无数据"
                            f"（检查 freqtrade config pair_whitelist 是否覆盖该 pair）"
                        )
                    continue
                rate = float(df.iloc[-1].get("close") or 0.0)
                if rate <= 0:
                    continue
            except Exception as e:
                if skip_logged.get(pair) != candle_str:
                    skip_logged[pair] = candle_str
                    logger.info(
                        f"{GRID_TAG} [{pair}] side={self._side_str} "
                        f"hedge_ready publish skip: dp 异常 {e}"
                    )
                continue
            ready, open_flag = self._hedge_entry_ready_snapshot(pair, rate, current_time)
            self._publish_hedge_entry_readiness(pair, candle_str, ready, open_flag)
            self._hedge_ready_published[pair] = candle_str

    def _hedge_peer_paired_entry_ok(self, pair, current_time, candle_str) -> bool:
        if not self._hedge_shared_bounds_enabled() or not self._hedge_group():
            return True
        peer_side = self._hedge_peer_side()
        record = None
        try:
            _cm = globals().get("ConfigManager")
            if _cm is None:
                from core.config_manager import ConfigManager as _cm
            record = _cm.get_bot_kv(
                self._hedge_entry_ready_kv_key(pair, side=peer_side)
            )
        except Exception:
            record = None
        counterpart_open, counterpart_ok, known = pure_hedge_peer_ready_decision(
            record, candle_str, time.time(), self._hedge_ready_max_age()
        )
        if counterpart_open:
            return True
        if not known:
            try:
                if _os.environ.get("GRID_CONFIRM_DEBUG") == "1":
                    logger.info(
                        f"{GRID_TAG} [{pair}] side={self._side_str} peer_probe: "
                        f"对侧({peer_side})无就绪记录/已过期 record={record} "
                        f"candle={candle_str} → 拒绝"
                    )
            except Exception:
                pass
            return False
        ok = pure_hedge_paired_entry_allowed(True, False, counterpart_ok)
        try:
            if not ok and _os.environ.get("GRID_CONFIRM_DEBUG") == "1":
                logger.info(
                    f"{GRID_TAG} [{pair}] side={self._side_str} peer_probe: "
                    f"对侧({peer_side})ready=False record={record} → 拒绝"
                )
        except Exception:
            pass
        return ok

    def _current_full_reduce_reason(self, trade) -> str:
        """整笔平仓原因：时间止损/对冲逆势护栏输出独立标签，便于报告区分。"""
        source = self._time_stop_active.get(getattr(trade, "id", None))
        if source in ("grid_time_stop", "hedge_adverse_timeout"):
            return source
        return "grid_reduce_full"

    def _hedge_exposure_blocks_add(self, trade) -> bool:
        """对冲净敞口带门禁：单对超重侧（含单腿裸仓）禁止继续加仓。

        敞口快照由后端 HedgeRiskService 写入 hedge_group_exposure_{group} KV；
        允许对侧开仓/减仓，仅拦截超重侧加仓。
        """
        if self._is_backtesting():
            # 回测由 HedgeGridBacktest._pair_exposure_state 自行模拟敞口，
            # 不读实盘组敞口快照（hedge_group_exposure_ 无 bot_id 命名空间）
            return False
        g = self._grid_cfg()
        if not isinstance(g, dict) or not bool(g.get("hedge_mode")):
            return False
        try:
            band = float(g.get("hedge_net_exposure_band", 0.0) or 0.0)
        except (TypeError, ValueError):
            band = 0.0
        if band <= 0:
            return False
        grp = self._hedge_group()
        if not grp:
            return False
        try:
            from core.config_manager import ConfigManager
            data = ConfigManager.get_bot_kv(f"hedge_group_exposure_{grp}")
        except Exception:
            return False
        if not isinstance(data, dict):
            return False
        pair = str(getattr(trade, "pair", "") or "")
        info = (data.get("pairs") or {}).get(pair)
        if not isinstance(info, dict):
            return False
        side = "short" if self._is_short else "long"
        if pure_hedge_exposure_blocks_add(band, side, info):
            self._hot_log_once(
                ("hedge_exposure_add", pair, side),
                f"{GRID_TAG} 🛡 对冲净敞口带拦截加仓 | {pair} | side={side} "
                f"ratio={float(info.get('ratio') or 0.0):.2f} > band={band:.2f}",
            )
            return True
        self._hot_log_reset(("hedge_exposure_add", pair, side))
        return False

    def _grid_time_stop_cfg(self) -> dict:
        """解析 grid.time_stop 配置；未启用时对冲逆势时长护栏可作为兜底。"""
        return pure_grid_time_stop_cfg(self._grid_cfg(), self._hedge_leg_guard_cfg())

    def _grid_timeout_release_slot(self, trade, positions, rate: float, current_time):
        """长时间无成交时选出一格释放；返回 (idx, entry, slot) 或 None。

        触发：距 last_fill_time（缺失回退 open_date_utc）>= timeout_hours。
        候选：仅浮亏格（分格口径 unrealized<0，公式同 _grid_unrealized_usdt），
        且排除已 deferred 的格位（单格不可成交时反复选中只会空转）。
        排序：max_loss = 浮亏额最大优先、同额取最老(idx 最小=最早成交)；
              oldest  = 最老优先。
        """
        if rate <= 0 or not np.isfinite(rate) or not positions or current_time is None:
            return None
        ts_cfg = self._grid_time_stop_cfg()
        if not ts_cfg:
            return None
        last_fill = self._get_int(trade, "last_fill_time", 0)
        if last_fill <= 0:
            try:
                last_fill = int(trade.open_date_utc.timestamp())
            except Exception:
                last_fill = 0
        if last_fill <= 0:
            return None
        elapsed_hours = (current_time.timestamp() - last_fill) / 3600.0
        if elapsed_hours < ts_cfg["timeout_hours"]:
            return None

        deferred_idxs = set()
        raw_deferred = self._get(trade, "grid_deferred_reduce", [])
        if isinstance(raw_deferred, str):
            try:
                raw_deferred = json.loads(raw_deferred)
            except (TypeError, ValueError):
                raw_deferred = []
        try:
            deferred_idxs = {int(x) for x in (raw_deferred or [])}
        except (TypeError, ValueError):
            deferred_idxs = set()

        fee_rate = float(getattr(trade, "fee_close", 0.0005) or 0.0005) + float(
            getattr(trade, "fee_open", 0.0005) or 0.0005
        )
        half_fee = fee_rate / 2.0
        candidates = []
        for k, v in positions.items():
            if not isinstance(v, dict):
                continue
            try:
                idx = int(k)
                entry = float(v.get("entry", 0.0) or 0.0)
                qty = float(v.get("qty", 0.0) or 0.0)
            except (TypeError, ValueError):
                continue
            if entry <= 0 or qty <= 0 or not np.isfinite(entry) or not np.isfinite(qty):
                continue
            if idx in deferred_idxs:
                continue
            gross = (entry - rate) * qty if self._is_short else (rate - entry) * qty
            est_fee = (entry + rate) * qty * half_fee
            pnl = gross - est_fee
            if pnl >= 0 or not np.isfinite(pnl):
                continue
            candidates.append((idx, entry, v, pnl))
        if not candidates:
            return None
        if ts_cfg["slot_rule"] == "oldest":
            candidates.sort(key=lambda x: (x[0], x[3]))
        else:
            candidates.sort(key=lambda x: (x[3], x[0]))
        idx, entry, v, pnl = candidates[0]
        logger.info(
            f"{GRID_TAG} 超时释放格位 | Pair={trade.pair} | "
            f"idx={idx} | entry={entry:.6f} | 浮动盈亏={pnl:.4f} | "
            f"空闲={elapsed_hours:.1f}h | rule={ts_cfg['slot_rule']}"
        )
        return (idx, entry, v)

    def _resolve_reduce_slots(self, trade, positions, executable_price, step,
                              current_time, lower=None, upper=None, targets=None):
        """止盈命中格位优先；无命中时回退到超时释放一格（grid.time_stop）。"""
        to_close = self._select_eligible_reduce_slots(
            trade, positions, executable_price, step, lower=lower, upper=upper,
            targets=targets,
        )
        if to_close:
            self._time_stop_active.pop(getattr(trade, "id", None), None)
            if self._get(trade, "grid_time_stop_slots", None):
                self._set(trade, "grid_time_stop_slots", [])
            return to_close
        ts_slot = self._grid_timeout_release_slot(
            trade, positions, executable_price, current_time
        )
        if ts_slot is not None:
            ts_cfg = self._grid_time_stop_cfg() or {}
            self._time_stop_active[getattr(trade, "id", None)] = str(
                ts_cfg.get("source") or "grid_time_stop"
            )
            # 记录本次超时释放的格位，供 order_filled 给成交打独立标注（时间止损箭）
            self._set(trade, "grid_time_stop_slots", [int(ts_slot[0])])
            return [ts_slot]
        self._time_stop_active.pop(getattr(trade, "id", None), None)
        return []

    def _select_eligible_reduce_slots(self, trade, positions, executable_price: float,
                                      step: float | None = None,
                                      lower=None, upper=None, targets=None):
        """返回所有已到达各自止盈价的格位（LIFO 排序），不再共用一个锚点减仓线。"""
        if executable_price <= 0 or not np.isfinite(executable_price):
            return []
        if targets is None:
            targets = self._grid_slot_reduce_targets(
                trade, positions, step, lower=lower, upper=upper
            )
        selected = []
        for k, v in (positions or {}).items():
            if not isinstance(v, dict):
                continue
            try:
                idx = int(k)
                entry = float(v.get("entry", 0.0) or 0.0)
            except (TypeError, ValueError):
                continue
            target = targets.get(idx)
            if target is None:
                continue
            hit = executable_price <= target if self._is_short else executable_price >= target
            if hit:
                selected.append((idx, entry, v))
        selected.sort(key=lambda x: x[0], reverse=True)
        return selected

    # ★ 兼容旧调用：基于动态开仓价计算止盈价
    def _grid_tp_price(self, entry_price: float, trade=None) -> float:
        return self._grid_next_reduce_price(trade, entry_price)

    @property
    def _is_short(self) -> bool:
        return bool(self.can_short)

    @property
    def _entry_order_side(self) -> str:
        return "sell" if self._is_short else "buy"

    @property
    def _exit_order_side(self) -> str:
        return "buy" if self._is_short else "sell"

    # ============================================================
    # 入场信号
    # ============================================================
    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        col_long = "enter_long"
        col_short = "enter_short"
        if col_long not in dataframe.columns: dataframe[col_long] = 0
        if col_short not in dataframe.columns: dataframe[col_short] = 0

        dataframe[col_long] = 0
        dataframe[col_short] = 0

        pair = metadata.get("pair")
        if (
                not self._is_backtesting()
                and pair
                and len(dataframe) > 1
                and not self._data_is_stale(pair, dataframe.iloc[-1]["date"], dataframe)
        ):
            self._update_flat_grid_trailing(dataframe, pair)

        if pair and not self._is_backtesting() and self._dynamic_whitelist_enabled():
            if self._is_pair_in_whitelist(pair):
                self._whitelist_entry_block_logged.discard(pair)
            else:
                # 信号驱动：候选池外的对仍生成信号，confirm 阶段准入/补扫处理；
                # 普通路径维持原行为（不在白名单不生成信号）。
                # 注意：此处不能无条件 discard，否则 confirm 的拒绝日志会每根 K 重复刷屏
                if not self._signal_driven_enabled():
                    if pair not in self._whitelist_entry_block_logged:
                        logger.info(
                            f"{GRID_TAG} [{pair}] 不在当前有效白名单 "
                            f"{self._get_effective_whitelist()} 中，暂停生成入场信号"
                        )
                        self._whitelist_entry_block_logged.add(pair)
                    return dataframe

        g = self._grid_cfg()
        lower, upper = self._historical_grid_bounds(dataframe, pair)
        try:
            dataframe["grid_lower_bound"] = lower
            dataframe["grid_upper_bound"] = upper
        except Exception:
            pass
        if (
                self._is_backtesting()
                and self._is_adaptive_range_enabled()
                and pair
                and "date" in dataframe
        ):
            try:
                vol_series = self._vol_step_factor_series(dataframe, pair, lower, upper)
                if vol_series is not None:
                    dataframe["grid_vol_step_factor"] = vol_series
            except Exception:
                pass
        start_mode = str(g.get("start_mode", "grid")).lower()
        trigger_price = self._cfg_float(g, "trigger_price", 0.0)
        # 多因子/对冲为多币种场景，单一绝对触发价无法适配各币种价位，
        # 「触发价启动」仅手动单币模式有意义；兼容旧配置回退为网格触发
        if start_mode == "trigger" and (
                g.get("scanner_enabled") or g.get("hedge_mode") or g.get("dynamic_whitelist")
        ):
            start_mode = "grid"
        # 多因子网格定位「选对即开」：start_mode 字段保留，但固定按立即启动处理
        # （实盘/回测同口径：区间内每根 K 均发信号，由信号驱动评分准入把关）
        if self._is_multifactor_grid():
            start_mode = "immediate"

        valid_bounds = (
                lower.notna()
                & upper.notna()
                & (lower > 0)
                & (upper > lower)
        )
        if not valid_bounds.any():
            return dataframe

        if start_mode == "trigger" and trigger_price > 0:
            prev_close = dataframe['close'].shift(1)
            if self._is_short:
                cross_up = (prev_close < trigger_price) & (dataframe['close'] >= trigger_price)
                dataframe.loc[cross_up, col_short] = 1
                dataframe.loc[cross_up, "enter_tag"] = "grid_trigger"
            else:
                cross_down = (prev_close > trigger_price) & (dataframe['close'] <= trigger_price)
                dataframe.loc[cross_down, col_long] = 1
                dataframe.loc[cross_down, "enter_tag"] = "grid_trigger"
            return dataframe

        if start_mode == "immediate":
            in_range = (
                    valid_bounds
                    & (dataframe['close'] >= lower)
                    & (dataframe['close'] <= upper)
            )
            signal_mask = in_range
            if self._hedge_shared_bounds_enabled():
                # 对冲：所有有效区间K线都发信号，由 confirm_trade_entry 统一做
                # 共享动态区间/追踪平移/补腿重锚门禁（实盘/回测一致）。
                signal_mask = valid_bounds
            elif (
                getattr(self, "_is_pinned_pair", lambda _p: False)(pair)
                and bool((self._grid_cfg() or {}).get("restart_after_all_tp", False))
            ):
                # 手选常驻白名单 + 平仓后入场：全区间发信号，由 confirm 校验 reentry 标记
                # （实盘/回测同口径：平仓后立即重开可绕过区间与首仓位置过滤）。
                signal_mask = valid_bounds
            elif self._is_backtesting() and self._hedge_immediate_reentry_enabled():
                # 回测向量化：区间内多空都发信号（由 confirm 校验区间/立即重开标记）；
                # 区间外只发顺势一侧（下破只发空、上破只发多），保证平仓腿在区间外
                # 重开时不会因同根双方向调度被顺延，能在下一根 K 线立即入场。
                below = valid_bounds & (dataframe['close'] < lower)
                above = valid_bounds & (dataframe['close'] > upper)
                if self._is_short:
                    signal_mask = in_range | below
                else:
                    signal_mask = in_range | above
            if self._is_short:
                dataframe.loc[signal_mask, col_short] = 1
                dataframe.loc[signal_mask, "enter_tag"] = "grid_immediate"
            else:
                dataframe.loc[signal_mask, col_long] = 1
                dataframe.loc[signal_mask, "enter_tag"] = "grid_immediate"
            self._record_last_row_signal(dataframe, pair, "grid_immediate")
            # 实盘：对冲一腿 grid_reduce_full 完全平仓后，若启用网格平仓后入场则下一根K线立即重开
            if pair and not self._is_backtesting() and self._hedge_immediate_reentry_enabled():
                last_date = dataframe.iloc[-1].get("date") if len(dataframe) else None
                if self._hedge_reentry_pending_for(pair, last_date):
                    last_idx = dataframe.index[-1]
                    if self._is_short:
                        dataframe.loc[last_idx, col_short] = 1
                    else:
                        dataframe.loc[last_idx, col_long] = 1
                    dataframe.loc[last_idx, "enter_tag"] = "grid_hedge_reentry"
            # 实盘：手选常驻白名单平仓后，若启用网格平仓后入场则下一根K线立即重开
            if (
                pair
                and not self._is_backtesting()
                and getattr(self, "_is_pinned_pair", lambda _p: False)(pair)
                and getattr(self, "_pinned_reentry_enabled", lambda: False)()
            ):
                last_date = dataframe.iloc[-1].get("date") if len(dataframe) else None
                if getattr(self, "_pinned_reentry_pending_for", lambda *a, **k: False)(pair, last_date):
                    last_idx = dataframe.index[-1]
                    if self._is_short:
                        dataframe.loc[last_idx, col_short] = 1
                    else:
                        dataframe.loc[last_idx, col_long] = 1
                    dataframe.loc[last_idx, "enter_tag"] = "grid_pinned_reentry"
            return dataframe

        count = self._cfg_int(g, "grid_count", 0)
        if count <= 0:
            return dataframe

        close = dataframe["close"].astype(float)
        prev_close = close.shift(1)
        prev_lower = lower.shift(1)
        prev_upper = upper.shift(1)
        algo = str(g.get("spacing_algo", "arithmetic")).lower()
        if algo == "geometric":
            denom = np.log(upper / lower)
            idx_now = np.floor(np.log(close / lower) / denom * count)
            prev_denom = np.log(prev_upper / prev_lower)
            idx_prev = np.floor(np.log(prev_close / prev_lower) / prev_denom * count)
        else:
            idx_now = np.floor((close - lower) / (upper - lower) * count)
            idx_prev = np.floor((prev_close - prev_lower) / (prev_upper - prev_lower) * count)
        idx_now = idx_now.clip(0, count - 1)
        idx_prev = idx_prev.clip(0, count - 1)
        valid_previous = (
                prev_lower.notna()
                & prev_upper.notna()
                & (prev_lower > 0)
                & (prev_upper > prev_lower)
                & prev_close.notna()
        )

        if self._is_short:
            trigger_mask = valid_bounds & valid_previous & (idx_now > idx_prev)
            dataframe.loc[trigger_mask, col_short] = 1
            dataframe.loc[trigger_mask, "enter_tag"] = "grid_line"
        else:
            trigger_mask = valid_bounds & valid_previous & (idx_now < idx_prev)
            dataframe.loc[trigger_mask, col_long] = 1
            dataframe.loc[trigger_mask, "enter_tag"] = "grid_line"
        self._record_last_row_signal(dataframe, pair, "grid_line")
        return dataframe

    def _record_last_row_signal(self, dataframe, pair, tag):
        """信号驱动：记录最后一根 K 的入场信号（保鲜判定/平仓优先选信号）。

        仅实盘有效：回测中 freqtrade 对完整区间一次性调用 populate_entry_trend，
        dataframe.iloc[-1] 是回测区间最后一根 K（未来数据），会污染信号记录。"""
        if not pair or self._is_backtesting() or not self._signal_driven_enabled():
            return
        try:
            if dataframe is None or len(dataframe) == 0:
                return
            last = dataframe.iloc[-1]
            flag = 1 if (
                int(last.get("enter_short", 0) or 0) == 1
                if self._is_short else int(last.get("enter_long", 0) or 0) == 1
            ) else 0
            if flag:
                self._record_entry_signal(
                    pair, last.get("date"), last.get("close"), tag
                )
        except Exception:
            pass

    def _update_flat_grid_trailing(self, dataframe: DataFrame, pair: str) -> None:
        """Continue moving this pair's grid on completed candles while it is flat."""
        completed_candle = dataframe.iloc[-2]
        close_price = float(completed_candle["close"])
        if close_price <= 0 or not np.isfinite(close_price):
            return

        candle_key = str(completed_candle.get("date", ""))
        if not candle_key or self._last_flat_trailing_candle.get(pair) == candle_key:
            return

        try:
            open_trades = self._own_side_trades(
                Trade.get_trades_proxy(pair=pair, is_open=True)
            )
            if open_trades:
                return
        except Exception:
            logger.exception(f"{GRID_TAG} [{pair}] 检查空仓状态失败，跳过空仓网格追踪")
            return

        self._last_flat_trailing_candle[pair] = candle_key
        self._check_and_apply_trailing(None, close_price, pair=pair)

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        if self._is_short:
            dataframe['exit_short'] = 0
        else:
            dataframe['exit_long'] = 0
        return dataframe

    def confirm_trade_entry(self, pair, order_type, amount, rate, time_in_force, current_time, entry_tag, side,
                            **kwargs):
        try:
            g = self._grid_cfg()
            _dbg = _os.environ.get("GRID_CONFIRM_DEBUG") == "1"
            is_pinned = bool(getattr(self, "_is_pinned_pair", lambda _p: False)(pair))
            if self._is_backtesting() and self._historical_scanner_enabled():
                with self._prof("hist_pair_allowed"):
                    _hist_allowed = self._historical_pair_allowed(pair, current_time)
                if not _hist_allowed:
                    # 回测与实盘同口径：候选池外信号触发定向补扫（下一根 K 生成新快照）
                    if self._is_multifactor_grid() and self._signal_driven_enabled():
                        try:
                            self._maybe_trigger_signal_rescan(
                                pair, current_time, reason="not_in_pool"
                            )
                        except Exception:
                            pass
                    self._record_entry_reject("whitelist", pair)
                    if _dbg:
                        logger.info(f"{GRID_TAG} [DBG] {pair} side={side} 拒绝: historical_pair_allowed=False t={current_time}")
                    return False
            # ★ 门禁 1：动态白名单扫描/配置生效期间，或对冲换币挂起期间，禁止新开仓
            # 手选常驻白名单不参与换币，豁免扫描锁（仍受风控门禁约束）
            if not self._is_backtesting() and self._dynamic_whitelist_enabled() and (
                    (not is_pinned and self._is_whitelist_scanning())
                    or self._is_hedge_switch_pending(pair)
            ):
                self._record_entry_reject("scan_lock", pair)
                self._hot_log_once(
                    ("confirm_scan_lock", pair),
                    f"{GRID_TAG} [{pair}] 动态白名单扫描/生效中或对冲换币挂起，暂缓新开仓",
                )
                return False
            self._hot_log_reset(("confirm_scan_lock", pair))

            # ★ 门禁 2：开仓前校验交易对是否在最新白名单内
            if not self._is_backtesting() and not self._is_pair_in_whitelist(pair):
                self._record_entry_reject("whitelist", pair)
                if pair not in self._whitelist_entry_block_logged:
                    logger.info(
                        f"{GRID_TAG} [{pair}] 不在当前有效白名单 "
                        f"{self._get_effective_whitelist()} 中，拒绝开仓"
                    )
                    self._whitelist_entry_block_logged.add(pair)
                # 信号驱动：白名单外信号不直接丢弃，节流触发定向补扫补齐候选池
                if self._signal_driven_enabled():
                    self._maybe_trigger_signal_rescan(pair, current_time, reason="not_in_pool")
                return False
            self._whitelist_entry_block_logged.discard(pair)

            # ★ 门禁 2.5：信号驱动换币准入（评分 TTL/分数门槛/保鲜/换币增益）
            # 未开启时恒放行；开启时信号出现即时判定，不再等待定时刷新。
            # 手选常驻白名单豁免评分/信号准入（不依赖扫描信号）。
            if self._signal_driven_enabled() and not is_pinned:
                _step = 0.0
                try:
                    _lb, _ub = self._runtime_grid_bounds(pair)
                    _step = self._get_grid_step_for_bounds(float(_lb), float(_ub))
                except Exception:
                    _step = 0.0
                _sig_ok, _sig_reason = self._check_signal_admission(
                    pair, rate, current_time, step=_step
                )
                if not _sig_ok:
                    self._record_entry_reject(_sig_reason, pair)
                    if _dbg:
                        logger.info(f"{GRID_TAG} [DBG] {pair} side={side} 拒绝: signal_admission={_sig_reason} t={current_time}")
                    return False
                self._record_entry_signal(pair, current_time, rate, entry_tag)

            # 杠杆设置：dry_run 尝试设置，实盘以交易所真实限制为准
            try:
                if not self._is_backtesting() and hasattr(self, 'dp') and self.dp and hasattr(self.dp,
                                                                                              'exchange') and self.dp.exchange:
                    exchange = self.dp.exchange
                    target_lev = float(self.config.get('leverage', 5.0) or 5.0)
                    is_dry_run = bool(self.config.get("dry_run", False))

                    if is_dry_run:
                        # dry_run 下尝试设置杠杆，失败不影响模拟撮合
                        try:
                            exchange.set_leverage(target_lev, pair)
                            logger.info(f"{GRID_TAG} confirm_trade_entry: 干跑设置 {pair} 杠杆 {target_lev}x")
                        except Exception as e:
                            logger.warning(f"{GRID_TAG} confirm_trade_entry: 干跑设置杠杆失败: {e}")

                        try:
                            for markets_attr in ['markets', '_markets']:
                                markets_dict = getattr(exchange, markets_attr, None)
                                if markets_dict and isinstance(markets_dict, dict):
                                    market = markets_dict.get(pair)
                                    if market and isinstance(market, dict):
                                        limits = market.setdefault('limits', {})
                                        lev_limits = limits.setdefault('leverage', {'min': 1, 'max': 75})
                                        old_max = lev_limits.get('max', 1)
                                        if old_max < target_lev:
                                            lev_limits['max'] = max(75.0, target_lev)
                                            logger.info(
                                                f"{GRID_TAG} confirm_trade_entry: 干跑修改 {pair} 杠杆上限 "
                                                f"{old_max}x -> {lev_limits['max']}x"
                                            )
                        except Exception as e:
                            logger.warning(f"{GRID_TAG} confirm_trade_entry: 干跑修改市场数据失败: {e}")
                    else:
                        # 实盘：不修改本地市场数据，不强制 set_leverage
                        # 真实杠杆由交易所决定，策略层通过 leverage() 读取 max_leverage 自适应
                        try:
                            market = exchange.market(pair) if hasattr(exchange, "market") else None
                            real_max = None
                            if isinstance(market, dict):
                                real_max = (market.get("limits") or {}).get("leverage", {}).get("max")
                            if real_max is not None and target_lev > float(real_max):
                                self._hot_log_once(
                                    ("live_leverage_exceed", pair),
                                    f"{GRID_TAG} confirm_trade_entry: 实盘目标杠杆 {target_lev}x "
                                    f"超过交易所上限 {real_max}x | Pair={pair} | 将以实际上限开仓",
                                    warn=True,
                                )
                        except Exception:
                            pass
            except Exception as e:
                logger.warning(f"{GRID_TAG} confirm_trade_entry: 杠杆检查失败: {e}")

            candle_str = self._get_candle_str(current_time)
            if self._last_candle_str.get(pair) == candle_str:
                self._record_entry_reject("duplicate_candle", pair)
                if _dbg:
                    logger.info(f"{GRID_TAG} [DBG] {pair} side={side} 拒绝: duplicate candle {candle_str}")
                return False
            if self._data_is_stale(pair, current_time):
                self._record_entry_reject("stale_data", pair)
                if _dbg:
                    logger.info(f"{GRID_TAG} [DBG] {pair} side={side} 拒绝: stale data t={current_time}")
                return False

            hedge_immediate = self._hedge_immediate_reentry_enabled()
            hedge_reentry = bool(
                hedge_immediate and self._hedge_reentry_pending_for(pair, current_time)
            )
            pinned_reentry = bool(
                is_pinned
                and getattr(self, "_pinned_reentry_enabled", lambda: False)()
                and getattr(self, "_pinned_reentry_pending_for", lambda *a, **k: False)(
                    pair, current_time
                )
            )

            open_trades = [
                t for t in self._open_trades_cached(current_time)
                if getattr(t, "pair", None) == pair
            ]
            same_side_open = any(
                bool(getattr(t, "is_short", False)) == bool(self._is_short)
                for t in open_trades
            )
            if same_side_open:
                self._record_entry_reject("same_side_open", pair)
                if _dbg:
                    logger.info(f"{GRID_TAG} [DBG] {pair} side={side} 拒绝: same_side_open t={current_time}")
                return False
            hedge_repair = bool(
                self._hedge_shared_bounds_enabled()
                and any(
                    bool(getattr(t, "is_short", False)) != bool(self._is_short)
                    for t in open_trades
                )
            )

            if self._hedge_shared_bounds_enabled():
                # 对冲共享动态区间：追踪平移/补腿重锚使区间包含现价
                prepared_bounds = self._hedge_prepare_entry_bounds(
                    pair, rate, repair=hedge_repair, current_time=current_time
                )
                if prepared_bounds is None:
                    if _dbg:
                        logger.info(f"{GRID_TAG} [DBG] {pair} side={side} 拒绝: prepare_bounds=None repair={hedge_repair} t={current_time}")
                    return False
                lower, upper = prepared_bounds
            else:
                historical_bounds = self._historical_bounds_at(pair, current_time)
                lower, upper = historical_bounds or self._runtime_grid_bounds(pair)

            # 一腿 grid_reduce_full 后的立即重开标记/补腿：允许在网格区间外直接重开
            # （补腿已先由共享区间 trailing/重锚把现价纳入区间）
            if not pure_hedge_entry_range_ok(
                hedge_reentry or hedge_repair or pinned_reentry, lower, upper, rate
            ):
                self._record_entry_reject("range", pair)
                if _dbg:
                    logger.info(f"{GRID_TAG} [DBG] {pair} side={side} 拒绝: range fail rate={rate} bounds=[{lower},{upper}] reentry={hedge_reentry} repair={hedge_repair} t={current_time}")
                return False

            # ★ 多因子首仓入场位置过滤：做多只在区间中下部、做空只在区间中上部，
            # 避免 immediate「选对即开」在高位接刀/低位追空（实盘/回测同口径）
            if self._is_multifactor_grid() and not (hedge_reentry or hedge_repair or pinned_reentry):
                _max_long, _min_short = self._entry_position_limits()
                _pos_ok, _pos = pure_entry_position_ok(
                    bool(self._is_short), lower, upper, rate,
                    _max_long, _min_short,
                )
                if not _pos_ok:
                    self._record_entry_reject("entry_position", pair)
                    if _dbg:
                        logger.info(
                            f"{GRID_TAG} [DBG] {pair} side={side} 拒绝: entry_position "
                            f"pos={_pos:.3f} rate={rate} bounds=[{lower},{upper}] t={current_time}"
                        )
                    return False

            # ★★★ 新增：最小名义价值预校验
            planned_stake = 0.0
            try:
                info = self._bt_pair_market_info(pair)

                # 1. 获取交易所对该交易对的真实杠杆上限（和 Freqtrade 内部调用 leverage() 时传的值一致）
                real_max_leverage = 100.0  # 默认兜底
                min_notional = 5.0
                if info.get("market_present"):
                    if info.get("max_leverage") is not None:
                        real_max_leverage = float(info["max_leverage"])
                    if info.get("cost_min") is not None:
                        min_notional = float(info["cost_min"])

                # 2. 用真实上限调用 leverage()，拿到真正会应用的杠杆（降级后的值）
                lev = self._bt_cached_leverage(
                    pair, current_time, rate, real_max_leverage, entry_tag, side,
                )

                # 3. 计算单格保证金 × 真实杠杆 = 名义价值
                planned_stake = self._calc_grid_amount(trade=None, price=rate)
                planned_notional = planned_stake * lev

                # 4. 名义价值不足 → 直接拒绝开仓，避免污染全局 Wallets
                if planned_notional < min_notional:
                    self._hot_log_once(
                        ("min_notional", pair),
                        f"{GRID_TAG} [安全拦截] {pair} 计划保证金 {planned_stake:.2f} USDT "
                        f"× 真实杠杆 {lev:.2f}x（交易所上限 {real_max_leverage:.0f}x）"
                        f"= {planned_notional:.2f} 名义价值，低于交易所最低要求 {min_notional:.2f} USDT。"
                        f"已阻止该交易对开仓，避免污染全局资金账本。",
                        warn=True,
                    )
                    self._record_entry_reject("min_notional", pair)
                    return False

                # 5. 杠杆被降级时，额外打一条 info，方便用户看到"为什么这个币的止盈/仓位跟预期不一样"
                target_lev = float(self.config.get("leverage", 1.0) or 1.0)
                if lev < target_lev - 0.01:
                    self._hot_log_once(
                        ("leverage_downgrade", pair),
                        f"{GRID_TAG} [杠杆降级提示] {pair} 配置杠杆 {target_lev}x，"
                        f"但交易所实际最大 {real_max_leverage:.0f}x，将使用 {lev:.2f}x 开仓。"
                        f"该交易对的保证金、止盈价、强平价都会按 {lev:.2f}x 重新计算。",
                        warn=True,
                    )

            except Exception as e:
                logger.exception(f"{GRID_TAG} [安全拦截] 名义价值校验异常: {e}，强制拒绝开仓以防崩坏")
                return False

            # ★ 保证金占用风控：全部持仓占用超限时禁止新开仓
            if planned_stake <= 0:
                planned_stake = self._calc_grid_amount(trade=None, price=rate)
            if self._grid_margin_limit_block(pair, None, rate, planned_stake):
                self._record_entry_reject("margin_limit", pair)
                if _dbg:
                    logger.info(f"{GRID_TAG} [DBG] {pair} side={side} 拒绝: margin_limit_block t={current_time}")
                return False

            # 对冲成对开仓模式：跳过腿方向性入场过滤，避免一侧被过滤导致长期裸腿
            # 手选常驻白名单：豁免趋势/EMA/日线入场 veto（加仓趋势闸门仍保留）
            if not self._hedge_entry_filter_bypass() and not is_pinned:
                # ★ 趋势过滤（入场侧）：与加仓暂停共用同一 4h 动量判定与动态阈值，
                #   做空遇暴涨/做多遇暴跌时拒绝开新仓；限频日志防刷屏。
                entry_paused, entry_reason = self._check_trend_pause(pair, current_time)
                if entry_paused:
                    self._record_entry_reject("trend", pair)
                    log_key = f"trend_entry_{pair}"
                    if log_key not in self._trend_entry_block_logged:
                        logger.warning(f"{GRID_TAG} [{pair}] {entry_reason}，拒绝开仓")
                        self._trend_entry_block_logged.add(log_key)
                    return False
                self._trend_entry_block_logged.discard(f"trend_entry_{pair}")

                # ★ EMA 结构过滤（入场侧）：与加仓共用同一 4h 排列判定，
                #   最近 enter_bars 根已收盘 4h 连续逆向排列时拒绝开新仓。
                if self._ema_filter_enabled():
                    ema_sig = self._ema_stack_signal(pair, current_time)
                    if ema_sig and ema_sig.get("adverse_enter"):
                        self._record_entry_reject("ema_filter", pair)
                        ema_log_key = f"ema_entry_{pair}"
                        if ema_log_key not in self._trend_entry_block_logged:
                            stack_cn = "多头" if self._is_short else "空头"
                            logger.warning(
                                f"{GRID_TAG} [{pair}] 4h EMA小中大周期呈{stack_cn}排列，拒绝开仓"
                            )
                            self._trend_entry_block_logged.add(ema_log_key)
                        return False
                    self._trend_entry_block_logged.discard(f"ema_entry_{pair}")

                # ★ 日线趋势过滤（入场侧）：与加仓共用同一 1d 排列判定，
                #   最近 enter_bars 根已收盘日 K 连续逆向排列时拒绝开新仓。
                if self._daily_filter_enabled():
                    daily_sig = self._daily_stack_signal(pair, current_time)
                    if daily_sig and daily_sig.get("adverse_enter"):
                        self._record_entry_reject("daily_filter", pair)
                        daily_log_key = f"daily_entry_{pair}"
                        if daily_log_key not in self._trend_entry_block_logged:
                            stack_cn = "多头" if self._is_short else "空头"
                            logger.warning(
                                f"{GRID_TAG} [{pair}] 日线EMA快中周期呈{stack_cn}排列，拒绝开仓"
                            )
                            self._trend_entry_block_logged.add(daily_log_key)
                        return False
                    self._trend_entry_block_logged.discard(f"daily_entry_{pair}")

            # ★ 弹性槽位闸门（僵尸仓位派生扩张）：已占满基础上限时，
            #   仅当扩张条件满足（扫描分数 ≥ 阈值）才允许新开仓；
            #   全部持仓占用率由上方 _grid_margin_limit_block 前置拦截。
            elastic_state = self._elastic_slot_state(pair, current_time)
            if elastic_state == "blocked":
                self._record_entry_reject("elastic", pair)
                elastic_log_key = f"elastic_block_{pair}"
                if elastic_log_key not in self._trend_entry_block_logged:
                    logger.warning(
                        f"{GRID_TAG} [{pair}] 弹性槽位未放行（基础上限占满且扩张条件未满足），拒绝开仓"
                    )
                    self._trend_entry_block_logged.add(elastic_log_key)
                return False
            self._trend_entry_block_logged.discard(f"elastic_block_{pair}")

            # 对冲成对开仓（实盘跨 bot probe）：对侧未持仓时要求对侧此刻可入场
            if (
                not self._is_backtesting()
                and not kwargs.get("_hedge_probe")
                and self._hedge_shared_bounds_enabled()
            ):
                if not self._hedge_peer_paired_entry_ok(pair, current_time, candle_str):
                    self._hot_log_once(
                        ("confirm_paired_entry", pair, side),
                        f"{GRID_TAG} [{pair}] side={side} 拒绝: 对侧不可入场（成对开仓）t={current_time}",
                    )
                    return False
                self._hot_log_reset(("confirm_paired_entry", pair, side))
                self._publish_hedge_entry_readiness(pair, candle_str, True, False)

            if not kwargs.get("_hedge_probe"):
                self._last_candle_str[pair] = candle_str
            self._clear_pair_entry_status(str(pair))
            if is_pinned:
                getattr(self, "_clear_pinned_reentry", lambda *a, **k: None)(pair)
            return True
        except Exception:
            if _os.environ.get("GRID_CONFIRM_DEBUG") == "1":
                logger.exception(f"{GRID_TAG} [DBG] {pair} side={side} confirm exception t={current_time}")
            return False

    # ============================================================
    # 核心：加仓 / 减仓（基于动态锚点）
    # ============================================================
    def adjust_trade_position(self, trade, current_time, current_rate, current_profit, **kwargs):
        try:
            g = self._grid_cfg()
            if not self._get_bool(trade, "grid_n_initialized", False): return None

            if getattr(trade, "has_open_orders", False): return None

            candle_str = self._get_candle_str(current_time)
            if self._last_candle_str.get(trade.pair) == candle_str: return None

            # A full fragment close can be rejected before an order exists
            # when the exchange rounds the exit quantity to zero. Back off
            # before trying again instead of requesting the same exit every
            # position-adjustment cycle.
            retry_until = self._full_reduce_retry_after.get(trade.id)
            if retry_until is None:
                retry_until = self._get_float(trade, "grid_full_reduce_retry_until", 0.0)
            try:
                if retry_until > 0 and float(getattr(trade, "amount", 0) or 0) <= 0:
                    logger.info(f"{GRID_TAG} 仓位已 flat，清理遗留碎片重试锁 | trade_id={trade.id}")
                    self._clear_full_reduce_retry(trade)
                    retry_until = 0.0
            except (TypeError, ValueError):
                pass
            if retry_until > current_time.timestamp():
                return None
            if retry_until > 0:
                self._clear_full_reduce_retry(trade)

            # 已切换 custom_exit 整笔清理时，adjust 不再重复发起请求
            if self._get(trade, "grid_full_exit_reason", None):
                try:
                    if float(getattr(trade, "amount", 0) or 0) <= 0:
                        self._clear_full_exit_fallback(trade)
                    else:
                        return None
                except (TypeError, ValueError):
                    self._clear_full_exit_fallback(trade)

            ctx = self._adjust_ctx_cache.get(trade.pair)
            if ctx is not None and ctx[0] == candle_str:
                df, close_price = ctx[1], ctx[2]
            else:
                df, _ = self.dp.get_analyzed_dataframe(trade.pair, self.timeframe)
                if df is None or df.empty: return None
                # The last dataframe row is the still-forming candle in live mode.
                # Tracking must react to the latest completed candle only.
                close_price = float(df.iloc[-2]['close'] if len(df) > 1 else df.iloc[-1]['close'])
                self._adjust_ctx_cache[trade.pair] = (candle_str, df, close_price)
            if close_price <= 0 or pd.isna(close_price) or np.isinf(close_price): return None
            try:
                executable_price = float(current_rate)
            except (TypeError, ValueError):
                executable_price = close_price
            if executable_price <= 0 or not np.isfinite(executable_price):
                executable_price = close_price
            action_price = max(close_price, executable_price) if not self._is_short else min(
                close_price, executable_price
            )
            if self._data_is_stale(trade.pair, current_time, df):
                return None

            entry_candle = self._get(trade, "grid_entry_candle", None)
            if entry_candle == candle_str:
                return None
            guard_until = self._get_int(trade, "grid_entry_guard_until", 0)
            if guard_until > 0 and current_time.timestamp() < guard_until:
                return None

            positions = self._get_grid_positions(trade)
            self._refresh_vol_step_factor(trade, current_time)
            if self._hedge_shared_bounds_enabled():
                self._sync_trade_bounds_from_hedge_shared(trade)
            self._check_and_apply_trailing(trade, close_price)

            # ★ 趋势过滤：暂停/恢复均为持久化状态机（trend_paused 存于 trade）
            #   - 暂停：当前 4h 动量越过暂停阈值 → 置位（跨 K 线/重启保留）
            #   - 恢复：仅当指标回落到复位阈值以下（滞回带真正生效）；
            #     减仓成交只打 reduced_since_pause 标记，不再无条件复位
            #   - 加仓/重启闸门只看 trend_paused 标志，不看瞬时阈值
            trend_blocked = False
            if self._is_trend_filter_enabled(trade):
                if self._get_bool(trade, "trend_paused", False):
                    should_resume, reason = self._check_trend_resume(trade, action_price, current_time)
                    if should_resume:
                        logger.info(f"{GRID_TAG} 趋势过滤已恢复 | {reason} | Pair={trade.pair}")

                paused_now, reason = self._check_trend_pause(trade.pair, current_time)
                if paused_now:
                    if not self._get_bool(trade, "trend_paused", False):
                        self._set(trade, "trend_paused", True)
                        self._set(trade, "trend_paused_since", time.time())
                        self._set(trade, "reduced_since_pause", False)
                        logger.warning(f"{GRID_TAG} {reason} | Pair={trade.pair}")
                # 暂停只限制加仓/重启，不能 return，否则止盈减仓也会被一起冻结。
                trend_blocked = self._get_bool(trade, "trend_paused", False)

            # ★ EMA 多周期排列结构过滤：独立于动量暂停的持久化闸门，
            #   做空遇 4h 多头排列 / 做多遇空头排列时阻断加仓与重启；
            #   减仓分支不受影响（本标志只在下方加仓/重启处生效）。
            if self._ema_filter_enabled() and self._update_ema_block(trade, current_time, action_price):
                trend_blocked = True

            # ★ 日线级趋势过滤：独立于 4h 动量/EMA 排列的持久化闸门，
            #   做空遇日线多头排列 / 做多遇日线空头排列时阻断加仓与重启；
            #   捕捉数周级慢趋势，减仓分支不受影响。
            if self._daily_filter_enabled() and self._update_daily_block(trade, current_time, action_price):
                trend_blocked = True

            g = self._grid_cfg()

            # The live boundaries are the source of truth after the first fill.
            dyn_lower = self._get_float(trade, "grid_dyn_lower", self._cfg_float(g, "lower_price", 0.0))
            dyn_upper = self._get_float(trade, "grid_dyn_upper", self._cfg_float(g, "upper_price", 0.0))
            step = self._get_grid_step_for_bounds(dyn_lower, dyn_upper)
            self._sync_grid_mode_anchor(
                trade, positions, executable_price,
                dyn_lower, dyn_upper, step,
            )

            try:
                actual_amount = float(getattr(trade, "amount", 0) or 0)
                if actual_amount <= 0:
                    self._set_grid_positions(trade, {})
                    self._pending_reduce.pop(trade.id, None)
            except (TypeError, ValueError):
                return None

            try:
                lev = float(getattr(trade, "leverage", 1.0) or 1.0)
            except (TypeError, ValueError):
                lev = 1.0
            if lev <= 0 or not np.isfinite(lev):
                try:
                    info = self._bt_pair_market_info(trade.pair)
                    real_max = 100.0
                    if info.get("market_present") and info.get("max_leverage") is not None:
                        real_max = float(info["max_leverage"])
                    lev = self._bt_cached_leverage(
                        trade.pair, current_time, current_rate, real_max,
                        None, self._side_str,
                    )
                except Exception:
                    lev = 1.0

            # ★ 自愈兜底：账本中低于可成交下限的"尘埃格"会让 deferred 批次合并
            #   覆盖全部持仓，触发"最近格覆盖全部实际持仓"护栏造成死锁。
            #   这里主动把尘埃格并入相邻格（仅改账本，不提前卖出），
            #   保证后续每次减仓批次数量都小于实际持仓。
            if len(positions) > 1:
                try:
                    heal_min_qty, _, _ = self._get_amount_limits(trade)
                    heal_min_qty = float(heal_min_qty or 0.0)
                except Exception:
                    heal_min_qty = 0.0
                heal_total = 0.0
                for _v in positions.values():
                    try:
                        heal_total += float((_v or {}).get("qty", 0.0) or 0.0)
                    except (TypeError, ValueError):
                        pass
                heal_guard = 0
                while len(positions) > 1 and heal_guard < 16:
                    heal_guard += 1
                    dust_key = None
                    dust_qty = 0.0
                    dust_entry = 0.0
                    for k, v in positions.items():
                        if not isinstance(v, dict):
                            continue
                        try:
                            q = float(v.get("qty", 0.0) or 0.0)
                            e = float(v.get("entry", 0.0) or 0.0)
                        except (TypeError, ValueError):
                            continue
                        if q <= 0 or not np.isfinite(q):
                            continue
                        slot_margin = (q * e) / lev if lev > 0 and e > 0 else q * e
                        is_dust = (
                                (heal_min_qty > 0 and q < heal_min_qty)
                                or (heal_total > 0 and q <= heal_total * 0.002)
                                or (0 < slot_margin < 0.5)
                        )
                        if is_dust and (dust_key is None or q < dust_qty):
                            dust_key, dust_qty, dust_entry = k, q, e
                    if dust_key is None:
                        break
                    try:
                        didx = int(dust_key)
                    except (TypeError, ValueError):
                        break
                    slot = positions.get(dust_key)
                    merged_idx = self._merge_smallest_reduce_slot(
                        trade, positions, [(didx, dust_entry, slot or {})]
                    )
                    if merged_idx is None:
                        break
                    positions = self._get_grid_positions(trade)
                    heal_total = 0.0
                    for _v in positions.values():
                        try:
                            heal_total += float((_v or {}).get("qty", 0.0) or 0.0)
                        except (TypeError, ValueError):
                            pass
                    logger.info(
                        f"{GRID_TAG} 自愈合并尘埃格 | {trade.pair} | "
                        f"格位={dust_key} 建仓={dust_entry:.4f} 数量={dust_qty:.6f} | "
                        f"剩余格位={len(positions)}"
                    )

            if not positions:
                trade_stake = float(getattr(trade, "stake_amount", 0) or 0)
                if actual_amount > 0 and trade_stake > 0 and np.isfinite(trade_stake):
                    self._last_candle_str[trade.pair] = candle_str
                    self._set(trade, "grid_pending_reduce", [])
                    self._set(trade, "grid_cleanup_pending", True)
                    return self._request_full_exit(
                        trade, "grid_reduce_cleanup", current_time,
                        executable_price, trade_stake, kwargs,
                    )

                restart = (
                    not trend_blocked
                    and getattr(self, "_restart_reentry_allowed", lambda _p: False)(
                        trade.pair
                    )
                )
                if restart:
                    if self._get_bool(trade, "grid_stopped", False):
                        return None

                    # ★ 回测：历史白名单门禁（对齐实盘 _is_pair_in_whitelist 校验）。
                    #   _historical_pair_allowed 对已开仓 pair 恒真（开仓豁免），
                    #   重启决策需直接查历史白名单集合。
                    if self._is_backtesting() and self._historical_scanner_enabled():
                        try:
                            with self._prof("hist_universe"):
                                self._update_historical_universe(current_time)
                            _allowed_pairs = self._historical_universe_whitelist or set()
                            _hedge_active = getattr(self, "_historical_active_pair", None)
                            _is_hedge = bool((self._grid_cfg() or {}).get("hedge_mode"))
                            if trade.pair not in _allowed_pairs and not (
                                _is_hedge and _hedge_active and trade.pair == _hedge_active
                            ):
                                self._hot_log_once(
                                    ("restart_not_in_wl", trade.pair),
                                    f"{GRID_TAG} [{trade.pair}] 已不在历史白名单中，跳过重启",
                                )
                                return None
                            self._hot_log_reset(("restart_not_in_wl", trade.pair))
                        except Exception:
                            pass

                    # ★ 修复：动态白名单扫描/生效期间禁止同 pair 重启，
                    # 否则会绕过 _trigger_dynamic_whitelist_scan 的门禁锁，
                    # 导致"平了又开"永远不换币。
                    if self._dynamic_whitelist_enabled() and (
                            self._is_whitelist_scanning() or self._is_hedge_switch_pending(trade.pair)
                    ):
                        self._hot_log_once(
                            ("restart_scan_lock", trade.pair),
                            f"{GRID_TAG} [{trade.pair}] 动态白名单扫描/生效中或对冲换币挂起，暂缓网格重启",
                        )
                        return None

                    if actual_amount <= 0:
                        self._set(trade, "grid_allow_restart", True)

                    if not self._get_bool(trade, "grid_allow_restart", False):
                        return None

                    # ★ 修复：即使扫描锁已释放，也要校验当前 pair 是否仍在有效白名单内
                    # 信号驱动：本对有新鲜信号且评分准入通过时，不因白名单成员资格放弃重启
                    if self._dynamic_whitelist_enabled() and not self._is_pair_in_whitelist(trade.pair):
                        _sd_ok = False
                        try:
                            if self._signal_driven_enabled():
                                _adm_ok, _ = self._check_signal_admission(
                                    trade.pair, action_price, current_time
                                )
                                _sd_ok = bool(_adm_ok) and self._fresh_signal_exists(
                                    current_time, pair=trade.pair
                                )
                        except Exception:
                            _sd_ok = False
                        if not _sd_ok:
                            self._hot_log_once(
                                ("restart_not_in_wl_effective", trade.pair),
                                f"{GRID_TAG} [{trade.pair}] 已不在有效白名单 "
                                f"{self._get_effective_whitelist()} 中，跳过重启",
                            )
                            return None
                        self._hot_log_reset(("restart_not_in_wl_effective", trade.pair))

                    if self._last_candle_str.get(trade.pair) == candle_str:
                        return None
                    if getattr(trade, "has_open_orders", False):
                        return None

                    restart_price = action_price
                    buy_usdt = self._calc_grid_add_amount(trade, restart_price)
                    if buy_usdt <= 0 or pd.isna(buy_usdt) or np.isinf(buy_usdt):
                        return None

                    # ★ 保证金占用风控：超限时禁止重启首仓
                    if self._grid_margin_limit_block(
                            trade.pair, trade, restart_price, buy_usdt
                    ):
                        return None

                    logger.info(
                        f"{GRID_TAG} {RED}▲ 触发全部平仓后重启(立即开首仓){RESET} | "
                        f"{trade.pair} | 价格={close_price:.4f} | 保证金={buy_usdt:.2f}"
                    )

                    self._last_candle_str[trade.pair] = candle_str
                    self._pending_add = getattr(self, "_pending_add", {})

                    # 用时间戳作为新首仓的唯一 ID
                    new_idx = int(current_time.timestamp())
                    self._pending_add[trade.id] = {
                        "idx": [new_idx],
                        "timestamp": current_time.timestamp(),
                    }
                    self._set(
                        trade,
                        "grid_pending_add",
                        json.dumps(self._pending_add[trade.id], allow_nan=False),
                    )
                    self._set(trade, "grid_allow_restart", False)

                    return float(buy_usdt), f"grid_add_multi_{new_idx}"

                return None

            # ---- 1) 检查止盈（动态计算）----
            to_close = []
            pending_reduce_set = self._pending_reduce.get(trade.id)
            if pending_reduce_set is None:
                raw_pending = self._get(trade, "grid_pending_reduce", [])
                if isinstance(raw_pending, str):
                    try:
                        raw_pending = json.loads(raw_pending)
                    except (TypeError, ValueError):
                        raw_pending = []
                try:
                    pending_reduce_set = {int(x) for x in (raw_pending or [])}
                except (TypeError, ValueError):
                    pending_reduce_set = set()

            # Freqtrade can reject a partial exit before creating an order when
            # exchange precision leaves a remainder below the minimum stake.
            # There is then no cancellation callback to clear this in-memory/
            # persisted marker, so recover it on the next adjustment cycle.
            if pending_reduce_set:
                stale_cnt = self._reduce_stale_count.get(trade.id, 0) + 1
                self._reduce_stale_count[trade.id] = stale_cnt
                logger.warning(
                    f"{GRID_TAG} 清理无订单的遗留减仓状态 | pending={sorted(pending_reduce_set)} | "
                    f"连续无订单={stale_cnt}"
                )
                deferred_reduce = self._get(trade, "grid_deferred_reduce", [])
                if isinstance(deferred_reduce, str):
                    try:
                        deferred_reduce = json.loads(deferred_reduce)
                    except (TypeError, ValueError):
                        deferred_reduce = []
                try:
                    deferred_reduce_set = {
                        int(idx) for idx in (deferred_reduce or [])
                        if str(int(idx)) in positions
                    }
                except (TypeError, ValueError):
                    deferred_reduce_set = set()
                deferred_reduce_set.update(
                    idx for idx in pending_reduce_set if str(idx) in positions
                )
                self._set(
                    trade,
                    "grid_deferred_reduce",
                    sorted(deferred_reduce_set),
                )
                pending_reduce_set.clear()
                self._pending_reduce.pop(trade.id, None)
                self._set(trade, "grid_pending_reduce", [])

            # 每格独立止盈：用可执行价（current_rate）复核，只有该格自己的
            # entry±tp 目标被当前价触及时才减仓；信号收盘价仅用于趋势判断。
            # 多空两腿看到同一个 current_rate，对冲两侧天然对称。
            anchor_levels = self._grid_anchor_levels(
                trade, dyn_lower, dyn_upper, positions=positions
            )
            if anchor_levels:
                _, _, next_add_p, _ = anchor_levels
                self._set(trade, "grid_next_add_price", next_add_p)
            slot_targets = self._grid_slot_reduce_targets(
                trade, positions, step, lower=dyn_lower, upper=dyn_upper
            )
            next_reduce_p = (
                float(slot_targets[max(slot_targets.keys())]) if slot_targets else 0.0
            )
            if next_reduce_p > 0:
                self._set(trade, "grid_next_reduce_price", next_reduce_p)
            to_close = self._resolve_reduce_slots(
                trade, positions, executable_price, step, current_time,
                lower=dyn_lower, upper=dyn_upper, targets=slot_targets,
            )

            if to_close:
                # 减仓分支同样按 K 线节流：一根 K 线最多触发一批减仓，
                # 防止触发条件在整根 K 线内持续成立时每次迭代都砍一格。
                self._last_candle_str[trade.pair] = candle_str
                deferred_reduce = self._get(trade, "grid_deferred_reduce", [])
                if isinstance(deferred_reduce, str):
                    try:
                        deferred_reduce = json.loads(deferred_reduce)
                    except (TypeError, ValueError):
                        deferred_reduce = []
                try:
                    deferred_reduce_set = {
                        int(idx) for idx in (deferred_reduce or [])
                        if str(int(idx)) in positions
                    }
                except (TypeError, ValueError):
                    deferred_reduce_set = set()

                current_reduce_set = {int(item[0]) for item in to_close}
                eligible_now = {
                    int(item[0]) for item in self._select_eligible_reduce_slots(
                        trade, positions, executable_price, step,
                        lower=dyn_lower, upper=dyn_upper, targets=slot_targets,
                    )
                }
                # 只有当前仍满足各自止盈价的 deferred 格位才允许继续合并，
                # 价格回撤后不再把旧格位当作止盈单提交。
                deferred_reduce_set &= eligible_now
                if deferred_reduce_set and current_reduce_set.issubset(deferred_reduce_set):
                    # Advance to the next eligible, un-deferred slot so small
                    # fragments can accumulate into an executable batch.
                    available_positions = {
                        key: value for key, value in positions.items()
                        if int(key) not in deferred_reduce_set
                    }
                    next_to_close = self._select_eligible_reduce_slots(
                        trade, available_positions, executable_price, step,
                        lower=dyn_lower, upper=dyn_upper, targets=slot_targets,
                    )
                    if next_to_close:
                        to_close = next_to_close
                        current_reduce_set = {int(item[0]) for item in to_close}
                    elif deferred_reduce_set:
                        to_close = [
                            (idx, float(positions[str(idx)]["entry"]), positions[str(idx)])
                            for idx in sorted(deferred_reduce_set, reverse=True)
                            if str(idx) in positions
                        ]
                        current_reduce_set = {int(item[0]) for item in to_close}
                    else:
                        to_close = []
                        current_reduce_set = set()
                reduce_batch_set = deferred_reduce_set | current_reduce_set
                if reduce_batch_set != current_reduce_set and reduce_batch_set:
                    to_close = [
                        (int(idx), float(positions[str(idx)]["entry"]), positions[str(idx)])
                        for idx in sorted(reduce_batch_set, reverse=True)
                        if str(idx) in positions
                    ]
                if not to_close:
                    # 已无可减仓格位（价格已回撤到各自止盈线之外），清空旧批次。
                    self._set(trade, "grid_deferred_reduce", [])
                    self._reduce_stale_count.pop(trade.id, None)
                    self._hot_log_reset(("reduce_untradeable", trade.id))
                    return None

                try:
                    actual_amount_chk = float(getattr(trade, "amount", 0) or 0)
                except (TypeError, ValueError):
                    actual_amount_chk = 0.0

                total_pos_qty = 0.0
                for _, v_all in positions.items():
                    try:
                        q_all = float(v_all.get("qty", 0.0) or 0.0)
                        if q_all > 0 and np.isfinite(q_all):
                            total_pos_qty += q_all
                    except (TypeError, ValueError):
                        pass

                if actual_amount_chk > 0 and total_pos_qty > actual_amount_chk * 1.015:
                    scale = actual_amount_chk / total_pos_qty
                    logger.warning(
                        f"{GRID_TAG} 检测到网格账本数量({total_pos_qty:.6f})大于实际持仓({actual_amount_chk:.6f})，"
                        f"按比例 {scale:.4f} 对齐各格数量（保留原建仓价与止盈价）"
                    )
                    scaled_positions = {}
                    for k_all, v_all in positions.items():
                        try:
                            e_all = float(v_all.get("entry", 0.0) or 0.0)
                            q_all = float(v_all.get("qty", 0.0) or 0.0)
                            if e_all > 0 and q_all > 0 and np.isfinite(e_all) and np.isfinite(q_all):
                                nv = dict(v_all)
                                nv["qty"] = q_all * scale
                                scaled_positions[k_all] = nv
                        except (TypeError, ValueError):
                            continue

                    if scaled_positions:
                        positions = scaled_positions
                        self._set_grid_positions(trade, positions)
                        to_close = self._resolve_reduce_slots(
                            trade, positions, executable_price, step, current_time,
                            lower=dyn_lower, upper=dyn_upper, targets=slot_targets,
                        )
                        if not to_close:
                            return None

                try:
                    actual_amount = float(getattr(trade, "amount", 0) or 0)
                    trade_stake = float(getattr(trade, "stake_amount", 0) or 0)
                except (TypeError, ValueError):
                    actual_amount = 0.0
                    trade_stake = 0.0

                # 减仓批次只包含各自止盈价已触发的格位；不可成交时保留持仓，避免兜底整仓平仓。
                total_margin = 0.0
                total_pnl = 0.0
                closed = []
                exec_info = None
                return_stake = 0.0
                total_margin, total_pnl, closed = self._build_grid_reduce_closed(
                    to_close, lev, executable_price
                )
                if total_margin <= 0 or not np.isfinite(total_margin):
                    return None

                requested_qty = sum(item[2] for item in closed)
                batch_idxs = {int(item[0]) for item in to_close}
                position_idxs = {int(k) for k in positions.keys()}
                covers_all_slots = bool(position_idxs) and batch_idxs == position_idxs

                # ★ 兜底：减仓单连续多根 K 线"返回了 stake 但无任何订单回调"
                #   （freqtrade 精度/最小剩余额护栏会静默丢弃负调整，不下单
                #   也不触发 cancelled/rejected），deferred 机制无法自愈，
                #   超过阈值直接升级整笔平仓，避免仓位永久死锁。
                stale_after = self._cfg_int(g, "reduce_stale_escalate_candles", 3)
                if (
                        stale_after > 0
                        and self._reduce_stale_count.get(trade.id, 0) >= stale_after
                        and actual_amount > 0
                        and trade_stake > 0
                ):
                    logger.warning(
                        f"{GRID_TAG} 减仓单连续 {self._reduce_stale_count[trade.id]} 根K线"
                        f"未生成订单，升级为整笔平仓 | Pair={trade.pair} | "
                        f"批次数量={requested_qty:.6f} | 实际持仓={actual_amount:.6f} | "
                        f"格位数={len(positions)}"
                    )
                    self._pending_reduce.pop(trade.id, None)
                    self._set(trade, "grid_pending_reduce", [])
                    self._set(trade, "grid_deferred_reduce", [])
                    self._set(trade, "grid_cleanup_pending", True)
                    return self._request_full_exit(
                        trade, "grid_reduce_full_stale", current_time,
                        executable_price, trade_stake, kwargs,
                    )

                # 真·账本虚增护栏：仅当"单个格位"的账本数量就覆盖全部实际持仓、
                # 且账本里还残留其它格位时才跳过（说明账本数量不可信）。
                # 不能用批次总量判断——deferred 合并后批次=全部格位是正常情形，
                # 用批次总量判断会把正常全平误判成账本错乱，造成永久死锁。
                if (
                        len(to_close) == 1
                        and actual_amount > 0
                        and requested_qty >= actual_amount - 1e-9
                        and len(positions) > 1
                ):
                    self._hot_log_once(
                        ("reduce_ledger_guard", trade.id),
                        f"{GRID_TAG} 最近格账本数量覆盖了全部实际持仓，但仍有多个格位，"
                        f"为防止误平整笔仓位而跳过 | Pair={trade.pair} | "
                        f"最近格数量={requested_qty:.6f} | 实际持仓={actual_amount:.6f} | "
                        f"格位数={len(positions)}",
                        error=True,
                    )
                    return None

                # 减仓批次覆盖全部网格格位且数量≈实际持仓：经济上等价于整笔平仓，
                # 走 grid_reduce_full 而不是死锁跳过（同时清理 deferred，防止死循环）。
                if (
                        covers_all_slots
                        and actual_amount > 0
                        and trade_stake > 0
                        and requested_qty >= actual_amount - 1e-9
                ):
                    self._pending_reduce.pop(trade.id, None)
                    self._set(trade, "grid_pending_reduce", [])
                    self._set(trade, "grid_deferred_reduce", [])
                    self._set(trade, "grid_cleanup_pending", True)
                    logger.warning(
                        f"{GRID_TAG} 减仓批次覆盖全部网格格位且数量≈实际持仓，"
                        f"按整笔平仓处理 | Pair={trade.pair} | "
                        f"批次数量={requested_qty:.6f} | 实际持仓={actual_amount:.6f} | "
                        f"格位数={len(positions)}"
                    )
                    return self._request_full_exit(
                        trade, self._current_full_reduce_reason(trade), current_time,
                        executable_price, trade_stake, kwargs,
                    )

                # Only a final grid whose quantity covers the whole position may close the trade.
                if (
                        actual_amount > 0
                        and trade_stake > 0
                        and len(positions) == 1
                        and requested_qty >= actual_amount - 1e-9
                ):
                    self._pending_reduce.pop(trade.id, None)
                    self._set(trade, "grid_pending_reduce", [])
                    self._set(trade, "grid_deferred_reduce", [])
                    self._set(trade, "grid_cleanup_pending", True)
                    return self._request_full_exit(
                        trade, self._current_full_reduce_reason(trade), current_time,
                        executable_price, trade_stake, kwargs,
                    )

                # Freqtrade converts a negative adjustment stake back into quantity.
                # Reverse that conversion so the order matches the selected grid quantity.
                if actual_amount > 0:
                    target_qty = min(requested_qty, actual_amount)
                else:
                    target_qty = requested_qty
                if trade_stake > 0 and actual_amount > 0:
                    return_stake = target_qty * trade_stake / actual_amount
                else:
                    return_stake = total_margin
                exec_info = self._eval_grid_reduce_executability(
                    trade,
                    return_stake,
                    closed,
                    lev,
                    executable_price,
                    kwargs.get("min_exit_stake", 0.0),
                )

                if not exec_info["ok"]:
                    leaves_untradeable_tail = (
                            exec_info["remaining_qty"] > 0
                            and (
                                    exec_info["would_leave_unexitable_remainder"]
                                    or exec_info["would_leave_precision_remainder"]
                                    or exec_info["freqtrade_would_reject"]
                            )
                    )
                    if len(positions) == 1 and leaves_untradeable_tail and trade_stake > 0:
                        self._pending_reduce.pop(trade.id, None)
                        self._set(trade, "grid_pending_reduce", [])
                        self._set(trade, "grid_deferred_reduce", [])
                        self._set(trade, "grid_cleanup_pending", True)
                        logger.warning(
                            f"{GRID_TAG} 仅剩最后一格，单格减仓会留下低于交易所下限的尾仓，"
                            f"改为整笔尾仓清理 | Pair={trade.pair} | "
                            f"剩余数量={exec_info['remaining_qty']:.6f} | "
                            f"剩余保证金={exec_info['remaining_stake_after_precision']:.6f}"
                        )
                        return self._request_full_exit(
                            trade, "grid_reduce_tail_cleanup", current_time,
                            executable_price, trade_stake, kwargs,
                        )

                    # 批次已覆盖全部格位却仍不可成交：deferred 无法再合并新格位，
                    # 只会把同一批格位无限重试，直接升级整笔平仓。
                    if covers_all_slots and trade_stake > 0:
                        self._pending_reduce.pop(trade.id, None)
                        self._set(trade, "grid_pending_reduce", [])
                        self._set(trade, "grid_deferred_reduce", [])
                        self._set(trade, "grid_cleanup_pending", True)
                        logger.warning(
                            f"{GRID_TAG} 减仓批次覆盖全部格位但无法形成可成交数量，"
                            f"按整笔平仓处理 | Pair={trade.pair} | "
                            f"可成交数量={exec_info['executable_qty']:.6f} | "
                            f"最小数量={exec_info['min_qty']:.6f} | "
                            f"剩余名义价值={exec_info['remaining_qty'] * executable_price:.6f} | "
                            f"freqtrade静默拒绝={exec_info['freqtrade_would_reject']} | "
                            f"格位数={len(positions)}"
                        )
                        return self._request_full_exit(
                            trade, self._current_full_reduce_reason(trade), current_time,
                            executable_price, trade_stake, kwargs,
                        )

                    deferred_reduce_set.update(
                        int(item[0]) for item in to_close
                    )
                    self._set(
                        trade,
                        "grid_deferred_reduce",
                        sorted(deferred_reduce_set),
                    )
                    self._hot_log_once(
                        ("reduce_untradeable", trade.id),
                        f"{GRID_TAG} 减仓无法形成可成交数量 | "
                        f"网格数量={exec_info['requested_qty']:.6f} | 换算数量={exec_info['converted_qty']:.6f} | "
                        f"可成交数量={exec_info['executable_qty']:.6f} | 最小数量={exec_info['min_qty']:.6f} | "
                        f"订单名义价值={exec_info['order_cost']:.6f} | 最小名义价值={exec_info['min_cost']:.6f} | "
                        f"精度后剩余数量={exec_info['remaining_qty']:.6f} | "
                        f"精度后剩余保证金={exec_info['remaining_stake_after_precision']:.6f} | "
                        f"剩余保证金={exec_info['remaining_stake']:.6f}，"
                        f"本轮不下单，待后续减仓格位合并后重新校验。",
                        warn=True,
                    )
                    return None

                # 正常流程
                self._hot_log_reset(("reduce_untradeable", trade.id))
                self._hot_log_reset(("reduce_ledger_guard", trade.id))
                pending_reduce_set.update([idx for idx, _, _, _, _ in closed])
                self._pending_reduce[trade.id] = pending_reduce_set
                self._set(trade, "grid_pending_reduce", sorted(pending_reduce_set))
                self._set(trade, "grid_deferred_reduce", [])
                self._log_reduce(trade, executable_price, closed, total_margin, total_pnl)
                self._log_state_detail(trade, executable_price)

                return -float(return_stake), f"grid_reduce_multi_{len(closed)}"

            # ---- 2) 检查加仓（动态运行网格）----
            pending_add = getattr(self, "_pending_add", {}).get(trade.id)
            if pending_add is None:
                raw_pending_add = self._get(trade, "grid_pending_add", None)
                if isinstance(raw_pending_add, str):
                    try:
                        raw_pending_add = json.loads(raw_pending_add)
                    except (TypeError, ValueError):
                        raw_pending_add = None
                pending_add = raw_pending_add

            if pending_add:
                # 提取时间戳（兼容字典和直接传递时间戳的情况）
                try:
                    if isinstance(pending_add, dict):
                        pending_ts = float(pending_add.get("timestamp", 0))
                    else:
                        pending_ts = float(pending_add)
                except (TypeError, ValueError):
                    pending_ts = 0.0

                elapsed = current_time.timestamp() - pending_ts if pending_ts > 0 else float("inf")

                # ★ 修复：不能仅凭时间超时释放 pending_add，否则在途订单成交后
                # 会与新一轮加仓叠加，导致同根 K 线双倍下单。
                # 释放条件收紧为：
                #   1) 时间戳无效（数据损坏）→ 直接释放，但记 error
                #   2) 超过硬上限（默认 300s）且交易所确认无在途订单 / 无持仓增量
                # 其余情况一律 return None 跳过本轮，继续等待。
                hard_timeout = max(120, self._cfg_int(g, "pending_add_hard_timeout_seconds", 300))

                if pending_ts <= 0:
                    # 时间戳损坏，无法判断，保守释放并打 error 便于排查
                    logger.error(
                        f"{GRID_TAG} pending_add 时间戳无效，强制释放 | trade_id={trade.id}"
                    )
                    self._pending_add.pop(trade.id, None)
                    self._set(trade, "grid_pending_add", None)
                    self._hot_log_reset(("pending_add_wait_open", trade.id))
                    # 不 return，允许本轮继续走后续逻辑（但下面 should_add 可能再次触发，
                    # 这是极端异常路径，可接受）
                elif elapsed <= hard_timeout:
                    # 未到硬上限：无条件跳过，防止重复下单
                    return None
                else:
                    # 到达硬上限：先确认交易所侧是否还有在途订单
                    has_open = bool(getattr(trade, "has_open_orders", False))
                    if not has_open:
                        # 再尝试通过 trade.amount 与 positions 总和做一次对账，
                        # 若持仓数量明显大于本地记录，说明订单其实成交了但回调丢失，
                        # 此时释放 pending 会再次下单，必须放弃本轮并保留 pending 让
                        # order_filled 补记（或等下一轮 order_filled 补记后自然清理）。
                        positions_now = self._get_grid_positions(trade)
                        local_qty = sum(float(v.get("qty", 0) or 0) for v in positions_now.values())
                        try:
                            actual_qty = float(getattr(trade, "amount", 0) or 0)
                        except (TypeError, ValueError):
                            actual_qty = 0.0
                        # 允许 1% 误差（手续费/精度）
                        if actual_qty > local_qty * 1.01 + 1e-9:
                            logger.warning(
                                f"{GRID_TAG} pending_add 超时但持仓数量大于本地记录，"
                                f"疑似回调丢失，保留 pending 等待对账 | "
                                f"trade_id={trade.id} | actual_qty={actual_qty:.8f} | "
                                f"local_qty={local_qty:.8f}"
                            )
                            return None

                        logger.warning(
                            f"{GRID_TAG} pending_add 超时且交易所无在途订单、无持仓增量，释放 | "
                            f"trade_id={trade.id} | elapsed={elapsed:.1f}s"
                        )
                        self._pending_add.pop(trade.id, None)
                        self._set(trade, "grid_pending_add", None)
                        self._hot_log_reset(("pending_add_wait_open", trade.id))
                        # 释放后不 return，允许本轮继续判断是否加仓
                    else:
                        # 仍有在途订单，继续等待
                        self._hot_log_once(
                            ("pending_add_wait_open", trade.id),
                            f"{GRID_TAG} pending_add 超时但仍有在途订单，继续等待 | "
                            f"trade_id={trade.id} | elapsed={elapsed:.1f}s",
                        )
                        return None

            grid_count = self._cfg_int(g, "grid_count", 20)

            # max_open_grids 是独立的持仓格数上限，不再被 grid_count 钳制。
            # 原因：trailing 平移后网格区间仍是 grid_count 格宽，但趋势行情中
            # 价格会走出原区间，若持仓上限锁死在 grid_count，会在下跌/上涨
            # 途中提前冻结加仓，网格退化为"固定 N 格后躺平"。
            max_grids = self._cfg_int(g, "max_open_grids", 0)
            if max_grids <= 0:
                # 未显式配置时才回落到 grid_count，保持旧默认行为
                max_grids = grid_count if grid_count > 0 else 20
            # 兜底：至少 1 格；不设上限钳制，允许用户配置大于 grid_count
            max_grids = max(1, max_grids)

            if len(positions) >= max_grids:
                return None

            # ★ 对冲单腿保证金占用护栏：占用率超限暂停加仓（不影响减仓）
            guard_cfg = self._hedge_leg_guard_cfg()
            if guard_cfg and guard_cfg.get("max_margin_ratio", 0) > 0:
                try:
                    pair_margin, _ = self._grid_margin_usage(trade, executable_price)
                    allocated = self._grid_pair_allocated_capital(trade)
                    if allocated > 0:
                        margin_ratio = pair_margin / allocated * 100.0
                        if margin_ratio >= guard_cfg["max_margin_ratio"]:
                            self._hot_log_once(
                                ("hedge_margin_guard", getattr(trade, "pair", "")),
                                f"{GRID_TAG} 🛡 对冲单腿保证金护栏触发(暂停加仓) | "
                                f"{getattr(trade, 'pair', '')} | 占用={margin_ratio:.2f}% "
                                f">= {guard_cfg['max_margin_ratio']:.2f}%",
                            )
                            return None
                        self._hot_log_reset(("hedge_margin_guard", getattr(trade, "pair", "")))
                except Exception:
                    logger.exception(f"{GRID_TAG} 对冲单腿保证金护栏检查异常")

            # ★ 对冲净敞口带门禁：单腿/超重侧禁止继续加仓（对侧仍可开仓/减仓）
            if self._hedge_exposure_blocks_add(trade):
                return None

            # 趋势暂停期间禁止新增仓位/重启首仓（看持久化标志，含滞回带），
            # 但上面的减仓分支已经执行完毕。
            if trend_blocked:
                return None

            # 锚定跟踪网格：加仓触发价 = 加仓锚点 ∓ 一个步长；减仓线仍以真实成交锚点计算。
            # 加仓始终按加仓线执行，不受 trailing_up/trailing_down 控制；
            # trailing 只决定价格越界时是否平移整个网格区间。
            # anchor_levels 已在本根 K 上方按同一 dyn 区间/持仓计算过，且减仓分支
            # 未触发时不会改动这些输入，直接复用避免重复计算。
            if not anchor_levels:
                return None
            _, step, next_add_price, _ = anchor_levels

            # 找出最边缘的 entry
            all_entries = [float(v.get("entry", 0)) for v in positions.values() if "entry" in v]
            if not all_entries: return None

            # 加仓同样用可执行价复核：上一根收盘只作为信号参考，当前价必须
            # 仍越过加仓线才下单，避免陈旧行情在偏离加仓线的位置成交。
            add_price = executable_price
            should_add = (
                    (not self._is_short and add_price <= next_add_price)
                    or (self._is_short and add_price >= next_add_price)
            )
            if not should_add:
                self._hot_log_reset(("add_available_insufficient", trade.id))
                return None

            # ★ 加仓冷却：击穿加仓线但距上一次建仓/加仓成交不足冷却时间时忽略本次信号。
            #   只 return 不更新 grid_last_fill_price / grid_next_add_price，
            #   锚点保持上一次真实成交价；冷却结束后价格仍在线下则立刻补加，
            #   冷却只是"暂缓"而非"跳过"。减仓不受冷却影响。
            cooldown_min = self._cfg_float(g, "add_cooldown_minutes", 0.0)
            if cooldown_min > 0:
                last_fill_ts = self._get_float(trade, "grid_last_add_time", 0.0)
                if last_fill_ts > 0:
                    elapsed_min = (current_time.timestamp() - last_fill_ts) / 60.0
                    if 0 <= elapsed_min < cooldown_min:
                        return None

            # ---- 极端行情防穿仓机制（仅记录跳空格数，不放大金额）----
            # 计算当前价格距离最边缘建仓价跨了多少格，仅用于日志/风控提示
            if not self._is_short:
                lowest_entry = min(all_entries)
                gap_count = max(0, int((lowest_entry - add_price) / step))
            else:
                highest_entry = max(all_entries)
                gap_count = max(0, int((add_price - highest_entry) / step))

            # 跳空时本根 K 线只加 1 格，金额固定 1 格，绝不放大
            # 成交后由 order_filled 以实际成交价重新锚定基准
            base_buy_usdt = self._calc_grid_add_amount(trade, add_price)
            if base_buy_usdt <= 0 or pd.isna(base_buy_usdt):
                return None

            buy_usdt_per = base_buy_usdt
            # Include the proposed order in the cap so one grid cannot overshoot it.
            if self._grid_margin_limit_block(
                    trade.pair, trade, add_price, buy_usdt_per
            ):
                return None

            if gap_count > 1:
                logger.info(
                    f"{GRID_TAG} 检测到跳空 {gap_count} 格 | 本根K线仅加1格，"
                    f"金额={buy_usdt_per:.2f}，成交后按实际价重新锚定"
                )

            # 可用余额保护：绝不允许单次加仓超过总资金的 80%，防止爆仓
            available = self._available_stake()
            if available > 0 and buy_usdt_per > available * 0.5:
                logger.warning(
                    f"{GRID_TAG} 极端行情！加仓金额过大，强制缩水 | 需要={buy_usdt_per:.2f} | 可用={available:.2f}")
                buy_usdt_per = available * 0.5  # 强行砍半，保命要紧
            if buy_usdt_per <= 0 or pd.isna(buy_usdt_per) or np.isinf(buy_usdt_per):
                return None

            # 可用余额保护
            available = self._available_stake()
            if available > 0 and buy_usdt_per > available * 0.8:
                self._hot_log_once(
                    ("add_available_insufficient", trade.id),
                    f"{GRID_TAG} 可用余额不足补格 | 需要={buy_usdt_per:.2f} | 可用={available:.2f}",
                    warn=True,
                )
                return None

            add_qty = (buy_usdt_per * lev) / add_price if add_price > 0 else 0
            if add_qty <= 0 or not np.isfinite(add_qty):
                return None

            # ★ 用时间戳作为新加仓的唯一 ID
            new_idx = int(current_time.timestamp())
            logger.info(
                f"{GRID_TAG} {RED}▲ 触发线加仓{RESET} | "
                f"{trade.pair} | 价格={add_price:.4f} | 保证金={buy_usdt_per:.2f}"
            )

            self._hot_log_reset(("add_available_insufficient", trade.id))
            self._hot_log_reset(("pending_add_wait_open", trade.id))
            self._last_candle_str[trade.pair] = candle_str
            self._pending_add = getattr(self, "_pending_add", {})
            self._pending_add[trade.id] = {
                "idx": [new_idx],
                "timestamp": current_time.timestamp(),
            }
            self._set(
                trade,
                "grid_pending_add",
                json.dumps(self._pending_add[trade.id], allow_nan=False),
            )
            return float(buy_usdt_per), f"grid_add_multi_{new_idx}"

        except Exception as e:
            logger.error(
                f"{GRID_TAG} [交易对异常隔离] {trade.pair} 加减仓发生底层异常: {e} | "
                f"已自动清理挂起状态，不影响其他交易对。"
            )
            # 清理挂起的减仓状态（避免下一根 K 线进入 pending 死循环）
            if trade.id in self._pending_reduce:
                self._pending_reduce.pop(trade.id, None)
            self._reduce_stale_count.pop(trade.id, None)
            self._set(trade, "grid_pending_reduce", [])
            # 清理挂起的加仓状态
            if trade.id in self._pending_add:
                self._pending_add.pop(trade.id, None)
            self._set(trade, "grid_pending_add", None)
            # 清理碎片全平重试锁
            self._clear_full_reduce_retry(trade)
            return None

    # ============================================================
    # 订单成交回调
    # ============================================================
    def order_filled(self, pair, trade, order, current_time, **kwargs):
        # 成交会改变持仓集合/数量，清空本 K 线持仓缓存，后续查询重新取实时持仓
        self._open_agg_cache.clear()
        self._grid_positions_cache.pop(trade.id, None)
        try:
            super().order_filled(pair, trade, order, current_time, **kwargs)
        except Exception:
            pass

        try:
            if order.ft_order_side not in (self._entry_order_side, self._exit_order_side):
                return
            raw_reason = (
                    getattr(order, "ft_order_reason", None)
                    or getattr(order, "ft_order_tag", None)
                    or ""
            )
            reason = str(raw_reason).strip().lower()
            self._reduce_stale_count.pop(trade.id, None)
            entry_price = float(getattr(order, "average", None) or trade.open_rate or 0.0)
            qty = self._order_filled_quantity(order)

            try:
                lev = float(getattr(trade, 'leverage', 1.0) or 1.0)
                if not np.isfinite(lev) or lev <= 0:
                    lev = 1.0
            except (TypeError, ValueError):
                lev = 1.0

            margin = (entry_price * qty) / lev

            logger.info(
                f"{GRID_TAG} 成交杠杆校验 | "
                f"Pair={trade.pair} | "
                f"实际杠杆={lev:.2f}x | "
                f"成交价={entry_price:.4f} | "
                f"成交数量={qty:.6f} | "
                f"保证金={margin:.4f} USDT"
            )
            candle_str = self._get_candle_str(current_time)
            is_manual_entry = reason.startswith("force_entry") or reason.startswith("forceenter")
            is_manual_exit = reason.startswith("force_exit") or reason.startswith("forceexit")
            combo_exit_reason = (
                self._combo_exit_reason(trade.id)
                if is_manual_exit and order.ft_order_side == self._exit_order_side
                else None
            )

            # ---- A. 首仓成交 ----
            if not self._get_bool(trade, "grid_n_initialized", False) and order.ft_order_side == self._entry_order_side:
                target_leverage = float(self.config.get("leverage", 5.0) or 5.0)
                actual_leverage = float(getattr(trade, "leverage", 1.0) or 1.0)
                is_dry_run = bool(self.config.get("dry_run", False))

                if is_dry_run and abs(actual_leverage - target_leverage) > 0.01:
                    # dry_run 下模拟撮合不受交易所限制，强制对齐到目标杠杆
                    logger.warning(
                        f"{GRID_TAG} ⚠️ 干跑模式杠杆不一致，强制对齐 | "
                        f"Pair={trade.pair} | 目标={target_leverage}x | 原始={actual_leverage}x"
                    )
                    trade.leverage = target_leverage
                    try:
                        trade.save()
                    except Exception:
                        pass
                    lev = target_leverage
                elif not is_dry_run and abs(actual_leverage - target_leverage) > 0.01:
                    # 实盘：以交易所真实杠杆为准，不篡改 trade.leverage
                    logger.warning(
                        f"{GRID_TAG} ⚠️ 实盘杠杆与配置不一致，以交易所实际为准 | "
                        f"Pair={trade.pair} | 配置={target_leverage}x | 实际={actual_leverage}x | "
                        f"所有保证金/清算价计算将基于实际杠杆"
                    )
                    lev = actual_leverage
                else:
                    lev = actual_leverage
                    logger.info(
                        f"{GRID_TAG} ✅ 首仓杠杆正常 | {trade.pair} | {actual_leverage}x"
                    )

                margin = (entry_price * qty) / lev

                # 由于是动态网格，用时间戳作为首仓 ID
                idx = int(current_time.timestamp())

                positions = self._get_grid_positions(trade)
                positions[str(int(idx))] = {"entry": entry_price, "qty": qty}
                self._set_grid_positions(trade, positions)
                self._set(trade, "grid_n_initialized", True)
                self._clear_bot_grid_pending_level(trade.pair)
                self._set(trade, "grid_entry_candle", candle_str)
                self._set(
                    trade,
                    "grid_entry_guard_until",
                    self._safe_int(current_time.timestamp()) + max(
                        self._cfg_int(self._grid_cfg(), "cooldown_seconds", 60),
                        60,
                    ),
                )
                self._set(trade, "grid_pending_add", None)
                self._set(trade, "grid_pending_reduce", [])
                self._set(trade, "grid_allow_restart", False)
                self._set(trade, "grid_trailing_candle", None)
                self._set(trade, "grid_realized_profit", 0.0)
                self._clear_full_exit_fallback(trade)
                # ★ 动态加仓步长：首仓计为 1 格持仓风险
                self._set(trade, "grid_add_streak", 1)
                # ★ 加仓冷却：记录最近一次建仓/加仓成交时间
                self._set(trade, "grid_last_add_time", current_time.timestamp())
                self._refresh_vol_step_factor(trade, current_time)
                g = self._grid_cfg()
                if self._hedge_shared_bounds_enabled():
                    # 对冲：首仓按两腿共享动态区间初始化（补腿/追踪后的区间）
                    shared_bounds = self._get_hedge_shared_bounds(pair)
                    if shared_bounds:
                        runtime_lower, runtime_upper = shared_bounds
                    else:
                        historical_bounds = self._historical_bounds_at(pair, current_time)
                        runtime_lower, runtime_upper = (
                            historical_bounds or self._runtime_grid_bounds(trade.pair)
                        )
                        if runtime_lower > 0 and runtime_upper > runtime_lower:
                            self._set_hedge_shared_bounds(
                                pair, runtime_lower, runtime_upper, source="first_fill"
                            )
                    self._clear_hedge_reentry(pair)
                else:
                    # 动态白名单新币优先使用后端预取的专属区间
                    historical_bounds = self._historical_bounds_at(pair, current_time)
                    runtime_lower, runtime_upper = (
                            historical_bounds or self._runtime_grid_bounds(trade.pair)
                    )
                self._set(trade, "grid_dyn_lower", runtime_lower)
                self._set(trade, "grid_dyn_upper", runtime_upper)
                step = self._get_grid_step_for_bounds(runtime_lower, runtime_upper)
                next_add = self._grid_next_add_price(trade, entry_price, step)
                self._set(trade, "grid_last_fill_price", entry_price)
                self._set(trade, "grid_add_anchor_price", entry_price)
                self._set(trade, "grid_reduce_anchor_price", entry_price)
                self._set(trade, "grid_next_add_price", next_add)
                self._set(
                    trade,
                    "grid_next_reduce_price",
                    self._grid_tp_price(entry_price, trade) if step > 0 else entry_price,
                )
                self._set_bot_grid_runtime(
                    runtime_lower,
                    runtime_upper,
                    pair=trade.pair,
                    last_fill_price=entry_price,
                    add_anchor_price=entry_price,
                    reduce_anchor_price=entry_price,
                    fill_token=f"{int(current_time.timestamp())}:{getattr(order, 'order_id', '')}",
                    next_add_price=next_add,
                    next_reduce_price=(
                        self._grid_tp_price(entry_price, trade)
                    ),
                    **self._runtime_action_levels(trade, runtime_lower, runtime_upper),
                )

                self._record_chart_marker(
                    event_type="manual_entry" if is_manual_entry else "grid_entry",
                    pair=pair, trade_id=trade.id,
                    side=self._side_str, price=entry_price, amount=margin,
                    current_time=current_time,
                    message=("手动开仓" if is_manual_entry else f"网格首仓 价格{entry_price:.4f}"),
                    candle_time=current_time
                )
                logger.info(f"[STRATEGY] [ENTRY] {GRID_TAG} ▶ 首仓成交 | 价格={entry_price:.4f} | 杠杆={lev}x")
                return

            # ---- B. 加仓成交 ----
            if reason.startswith("grid_add_lv") or reason.startswith("grid_add_multi_"):
                try:
                    if reason.startswith("grid_add_lv"):
                        idx_list = [int(reason[len("grid_add_lv"):])]
                    else:
                        tail = reason[len("grid_add_multi_"):]
                        idx_list = [int(x) for x in tail.split(",") if x != ""]
                except Exception:
                    logger.error(f"{GRID_TAG} 无法解析加仓 reason={reason}")
                    return
                if not idx_list: return
                if qty <= 0 or entry_price <= 0 or not np.isfinite(qty) or not np.isfinite(entry_price):
                    return

                per_qty = qty / len(idx_list)
                for i in idx_list:
                    self._add_grid_position(trade, i, entry_price, per_qty)

                # ★ 动态加仓步长：每格加仓 +1，供步长系数使用
                streak = self._get_int(trade, "grid_add_streak", 0) + len(idx_list)
                self._set(trade, "grid_add_streak", streak)
                # ★ 加仓冷却：记录最近一次加仓成交时间
                self._set(trade, "grid_last_add_time", current_time.timestamp())
                self._refresh_vol_step_factor(trade, current_time)

                self._pending_add.pop(trade.id, None)
                self._set(trade, "grid_pending_add", None)

                # ★ 必须先读取，再计算
                runtime_lower = self._get_float(
                    trade, "grid_dyn_lower",
                    self._cfg_float(self._grid_cfg(), "lower_price", 0.0),
                )
                runtime_upper = self._get_float(
                    trade, "grid_dyn_upper",
                    self._cfg_float(self._grid_cfg(), "upper_price", 0.0),
                )
                step = self._get_grid_step_for_bounds(runtime_lower, runtime_upper)

                if step > 0:
                    next_add = self._grid_next_add_price(trade, entry_price, step)
                else:
                    next_add = entry_price
                self._set(trade, "grid_last_fill_price", entry_price)
                self._set(trade, "grid_add_anchor_price", entry_price)
                self._set(trade, "grid_reduce_anchor_price", entry_price)
                self._set(trade, "grid_next_add_price", next_add)
                self._set(
                    trade,
                    "grid_next_reduce_price",
                    self._grid_tp_price(entry_price, trade) if step > 0 else entry_price,
                )

                self._set_bot_grid_runtime(
                    runtime_lower,
                    runtime_upper,
                    pair=trade.pair,
                    last_fill_price=entry_price,
                    add_anchor_price=entry_price,
                    reduce_anchor_price=entry_price,
                    fill_token=f"{int(current_time.timestamp())}:{getattr(order, 'order_id', '')}",
                    next_add_price=next_add,
                    next_reduce_price=self._grid_tp_price(entry_price, trade),
                    **self._runtime_action_levels(trade, runtime_lower, runtime_upper),
                )

                grid_str = ",".join([str(i) for i in idx_list])
                self._record_chart_marker(
                    event_type="grid_add",  # ✅ 改回加仓
                    pair=pair,
                    trade_id=trade.id,
                    side=self._side_str,
                    price=entry_price,  # ✅ 加仓用 entry_price
                    amount=margin,
                    current_time=current_time,
                    message=f"网格加仓 价格{entry_price:.2f}",  # ✅ 文案改回加仓
                    candle_time=current_time
                )
                logger.info(
                    f"[STRATEGY] [ADD] {GRID_TAG} ▲ 真实加仓成交 | 价格={entry_price:.4f} | "
                    f"金额={margin:.2f} | ID={idx_list} | 每格qty={per_qty:.6f}"
                )

            # ---- C. 减仓成交 ----
            elif (
                    reason.startswith("grid_reduce_full")
                    or reason.startswith("grid_reduce_tail_cleanup")
                    or reason.startswith("grid_time_stop")
                    or reason.startswith("hedge_adverse_timeout")
            ):
                filled_price = entry_price
                is_tail_cleanup = reason.startswith("grid_reduce_tail_cleanup")
                is_time_stop_exit = reason.startswith("grid_time_stop") or reason.startswith("hedge_adverse_timeout")
                self._time_stop_active.pop(getattr(trade, "id", None), None)
                self._clear_full_reduce_retry(trade)
                self._clear_full_exit_fallback(trade)
                self._set(trade, "grid_pending_reduce", [])
                self._set(trade, "grid_deferred_reduce", [])
                if self._get(trade, "grid_time_stop_slots", None):
                    self._set(trade, "grid_time_stop_slots", [])

                # ★ 趋势过滤：减仓成交后标记（触发复位）
                if self._get_bool(trade, "trend_paused", False):
                    self._set(trade, "reduced_since_pause", True)
                    logger.info(f"{GRID_TAG} 减仓触发，标记趋势过滤恢复 | Pair={trade.pair}")

                # ★ 尾仓整笔平仓前先按分格口径累加已实现盈亏，避免单币止盈少算
                _rp = self._get_grid_positions(trade)
                if _rp:
                    _fee_rate = float(getattr(trade, "fee_close", 0.0005) or 0.0005) + float(
                        getattr(trade, "fee_open", 0.0005) or 0.0005
                    )
                    _realized = 0.0
                    for _slot in _rp.values():
                        if not isinstance(_slot, dict):
                            continue
                        _e = float(_slot.get("entry", 0.0) or 0.0)
                        _q = float(_slot.get("qty", 0.0) or 0.0)
                        if _e <= 0 or _q <= 0:
                            continue
                        _gross = (filled_price - _e) * _q if not self._is_short else (_e - filled_price) * _q
                        _realized += _gross - (_e + filled_price) * _q * (_fee_rate / 2.0)
                    if np.isfinite(_realized):
                        self._set(
                            trade, "grid_realized_profit",
                            self._get_float(trade, "grid_realized_profit", 0.0) + _realized,
                        )
                self._set_grid_positions(trade, {})
                # ★ 动态加仓步长：尾仓全平后完全复位
                self._set(trade, "grid_add_streak", 0)
                # ★ 趋势过滤：尾仓全平后清除暂停状态
                self._clear_trend_pause(trade)

                actual_amount = float(getattr(trade, "amount", 0) or 0)
                remaining_after = max(0.0, actual_amount - float(qty))
                flat_tol = max(1e-8, abs(actual_amount) * 1e-9)
                is_trade_closed = not bool(getattr(trade, "is_open", True))
                order_status = str(getattr(order, "status", "") or "").lower()
                is_order_closed = order_status in ("closed", "filled") and remaining_after <= flat_tol

                is_flat = (
                        actual_amount <= 1e-12
                        or remaining_after <= flat_tol
                        or is_trade_closed
                        or is_order_closed
                )

                self._set(trade, "grid_allow_restart", is_flat)
                self._set(trade, "grid_cleanup_pending", not is_flat)

                if is_flat:
                    _g = self._grid_cfg()
                    # 对冲：一腿 grid_reduce_full 完全平仓后，若启用网格平仓后入场则立即重开该腿；
                    # 未启用则等待网格触发。时间止损/护栏退出不触发立即重开。
                    if not is_time_stop_exit and self._hedge_immediate_reentry_enabled():
                        self._mark_hedge_reentry(trade.pair, current_time)
                    if self._whitelist_refresh_on_close_enabled():
                        logger.info(
                            f"{GRID_TAG} 🏁 {'尾仓清理' if is_tail_cleanup else '碎片尾仓整笔平仓'}后已 flat，"
                            f"触发动态白名单扫描 | "
                            f"closed_pair={trade.pair}"
                        )
                        self._on_flat_maybe_scan(
                            trade, current_time=current_time,
                            time_stop_exit=is_time_stop_exit,
                        )
                else:
                    logger.warning(
                        f"{GRID_TAG} 碎片尾仓整笔平仓已提交，但暂未确认完全 flat | "
                        f"pair={trade.pair} | actual_amount={actual_amount:.8f} | "
                        f"qty={qty:.8f} | remaining_after={remaining_after:.8f} | "
                        f"is_open={getattr(trade, 'is_open', True)} | status={order_status}"
                    )

                if is_time_stop_exit:
                    ts_source = (
                        "hedge_adverse_timeout"
                        if reason.startswith("hedge_adverse_timeout")
                        else "grid_time_stop"
                    )
                    self._record_chart_marker(
                        event_type="time_stop_release", pair=pair, trade_id=trade.id,
                        side=self._side_str, price=entry_price, amount=margin,
                        current_time=current_time,
                        message=(
                            "超时释放 " + (
                                "逆势护栏平仓" if ts_source == "hedge_adverse_timeout"
                                else "时间止损平仓"
                            ) + f" 价格{entry_price:.2f}"
                        ),
                        candle_time=current_time
                    )
                else:
                    self._record_chart_marker(
                        event_type="exit_fill", pair=pair, trade_id=trade.id,
                        side=self._side_str, price=entry_price, amount=margin,
                        current_time=current_time,
                        message="网格尾仓清理" if is_tail_cleanup else "尾仓全平",
                        candle_time=current_time
                    )
                cleanup_desc = (
                    "逆势时间止损平仓" if is_time_stop_exit
                    else ("最后一格尾仓清理" if is_tail_cleanup else "碎片尾仓整笔平仓")
                )
                logger.info(
                    f"{GRID_TAG} ✖ {cleanup_desc}成交 | 价格={entry_price:.4f} | reason={reason}"
                )

            elif reason.startswith("grid_reduce_multi"):
                self._clear_full_reduce_retry(trade)
                pending_reduce_set = self._pending_reduce.pop(trade.id, set())
                filled_price = entry_price

                # ★ 趋势过滤：减仓成交后标记（触发复位）
                if self._get_bool(trade, "trend_paused", False):
                    self._set(trade, "reduced_since_pause", True)
                    logger.info(f"{GRID_TAG} 减仓触发，标记趋势过滤恢复 | Pair={trade.pair}")

                positions = self._get_grid_positions(trade)
                # 在 grid_reduce_multi 分支中，遍历 pending_reduce_set 移除格位时同步累计已实现利润：
                batch_realized_pnl = 0.0
                fee_rate = float(getattr(trade, "fee_close", 0.0005) or 0.0005) + float(
                    getattr(trade, "fee_open", 0.0005) or 0.0005
                )

                # ★ 按实际成交数量占待平格子总数量的比例扣减。
                # 减仓数量由 stake→qty 换算并经交易所精度截断，通常与格子记账数量
                # 不完全一致；整格移除会造成账本数量漂移，比例扣减可保留残差格位。
                pending_slots = {}
                total_slot_qty = 0.0
                for idx in pending_reduce_set:
                    slot = positions.get(str(int(idx)))
                    if isinstance(slot, dict):
                        s_qty = float(slot.get("qty", 0.0) or 0.0)
                        if s_qty > 0 and np.isfinite(s_qty):
                            pending_slots[int(idx)] = slot
                            total_slot_qty += s_qty
                try:
                    filled_qty = float(qty)
                except (TypeError, ValueError):
                    filled_qty = 0.0
                if total_slot_qty > 0 and filled_qty > 0:
                    scale = min(filled_qty / total_slot_qty, 1.0)
                else:
                    scale = 1.0
                if not np.isfinite(scale) or scale <= 0:
                    scale = 1.0

                try:
                    _rd_min_qty, _, _ = self._get_amount_limits(trade)
                    _rd_min_qty = float(_rd_min_qty or 0.0)
                except Exception:
                    _rd_min_qty = 0.0

                for idx, slot in pending_slots.items():
                    s_entry = float(slot.get("entry", 0.0) or 0.0)
                    s_qty = float(slot.get("qty", 0.0) or 0.0)
                    if s_entry <= 0 or s_qty <= 0:
                        positions.pop(str(idx), None)
                        continue
                    closed_qty = s_qty * scale
                    remaining_qty = s_qty - closed_qty
                    gross = (s_entry - filled_price) * closed_qty if self._is_short else (
                                                                                                 filled_price - s_entry) * closed_qty
                    est_fee = (s_entry + filled_price) * closed_qty * (fee_rate / 2.0)
                    batch_realized_pnl += (gross - est_fee)
                    # 尘埃残量（低于交易所最小数量、或不足原格 0.5%）不再留账：
                    # 残渣格会被 deferred 机制反复并入减仓批次，最终触发
                    # "最近格覆盖全部持仓"护栏造成死锁。
                    is_dust = (
                            remaining_qty <= 1e-12
                            or (_rd_min_qty > 0 and remaining_qty < _rd_min_qty)
                            or remaining_qty <= s_qty * 0.005
                    )
                    if is_dust:
                        positions.pop(str(idx), None)
                    else:
                        new_slot = dict(slot)
                        new_slot["qty"] = remaining_qty
                        positions[str(idx)] = new_slot

                prev_realized = self._get_float(trade, "grid_realized_profit", 0.0)
                self._set(trade, "grid_realized_profit", prev_realized + batch_realized_pnl)

                self._set_grid_positions(trade, positions)
                self._set(trade, "grid_pending_reduce", [])
                self._pending_reduce.pop(trade.id, None)
                self._set(
                    trade,
                    "grid_deferred_reduce",
                    sorted(
                        idx
                        for idx in pending_reduce_set
                        if str(int(idx)) in positions
                        and float(
                            (positions.get(str(int(idx))) or {}).get("qty", 0.0) or 0.0
                        )
                        > max(1e-12, _rd_min_qty)
                    ),
                )

                removed_grid_count = sum(
                    1 for idx in pending_slots if str(idx) not in positions
                )
                # Only decrement the add streak when a grid slot was fully closed.
                if positions:
                    streak = max(
                        0,
                        self._get_int(trade, "grid_add_streak", 0) - removed_grid_count,
                    )
                    self._set(trade, "grid_add_streak", streak)
                else:
                    self._set(trade, "grid_add_streak", 0)

                if not positions:
                    actual_amount = float(getattr(trade, "amount", 0) or 0)
                    remaining_after = max(0.0, actual_amount - float(qty))
                    is_trade_closed = not bool(getattr(trade, "is_open", True))
                    order_status = str(getattr(order, "status", "") or "").lower()
                    is_order_closed = order_status in ("closed", "filled") and remaining_after <= 1e-8

                    if actual_amount <= 1e-12 or remaining_after <= 1e-8 or is_trade_closed or is_order_closed:
                        logger.info(f"{GRID_TAG} 🏁 当前所有网格已平仓，等待后续 K 线继续操作。")
                        self._set(trade, "grid_allow_restart", True)
                        self._set(trade, "grid_cleanup_pending", False)

                        _g = self._grid_cfg()
                        if self._whitelist_refresh_on_close_enabled():
                            logger.info(
                                f"{GRID_TAG} 🏁 网格自动全平完成，触发动态白名单扫描 | "
                                f"closed_pair={trade.pair}"
                            )
                            self._on_flat_maybe_scan(trade, current_time=current_time)
                        else:
                            logger.info(f"{GRID_TAG} 动态白名单未启用，网格全平后允许同 pair 重启")
                    else:
                        logger.warning(
                            f"{GRID_TAG} 网格记录已空，但交易实际剩余数量="
                            f"{actual_amount:.8f}，等待清理实际仓位。"
                        )
                        self._set(trade, "grid_allow_restart", False)
                        self._set(trade, "grid_cleanup_pending", True)
                else:
                    self._set(trade, "grid_allow_restart", False)

                runtime_lower = self._get_float(
                    trade, "grid_dyn_lower",
                    self._cfg_float(self._grid_cfg(), "lower_price", 0.0),
                )
                runtime_upper = self._get_float(
                    trade, "grid_dyn_upper",
                    self._cfg_float(self._grid_cfg(), "upper_price", 0.0),
                )
                # 真实减仓成交：按 grid_mode 统一更新加仓/减仓锚点。
                # 减仓锚点始终是下一剩余格 entry，避免亏损止盈。
                self._apply_reduce_anchor_update(
                    trade, filled_price, positions, runtime_lower, runtime_upper
                )

                logger.info(
                    f"[STRATEGY] [REDUCE] {GRID_TAG} ▼ 真实减仓成交 | 价格={filled_price:.4f} | "
                    f"金额={margin:.2f} | 格位={sorted(pending_reduce_set)} | "
                    f"扣减比例={scale:.4f} | 已实现(分格口径)={batch_realized_pnl:+.4f} USDT"
                )

                # ★ 新增：记录网格减仓的图表标记
                # 若本批减仓格位命中「超时释放」（grid.time_stop），单独标注为时间止损箭
                ts_slots_raw = self._get(trade, "grid_time_stop_slots", []) or []
                try:
                    ts_slots_set = {int(x) for x in ts_slots_raw}
                except (TypeError, ValueError):
                    ts_slots_set = set()
                is_time_stop_hit = bool(ts_slots_set & pending_reduce_set)
                if is_time_stop_hit:
                    ts_cfg = self._grid_time_stop_cfg() or {}
                    self._set(trade, "grid_time_stop_slots", [])
                    self._record_chart_marker(
                        event_type="time_stop_release",
                        pair=pair,
                        trade_id=trade.id,
                        side=self._side_str,
                        price=filled_price,
                        amount=margin,
                        current_time=current_time,
                        message=(
                            f"超时释放 {'逆势护栏' if ts_cfg.get('source') == 'hedge_adverse_timeout' else '一格'}"
                            f" 价格{filled_price:.2f}"
                        ),
                        candle_time=current_time
                    )
                else:
                    # 非超时释放成交：清掉残留标记，避免下次误判
                    if ts_slots_set:
                        self._set(trade, "grid_time_stop_slots", [])
                    self._record_chart_marker(
                        event_type="grid_reduce",  # 我们新增一种事件类型
                        pair=pair,
                        trade_id=trade.id,
                        side=self._side_str,
                        price=filled_price,
                        amount=margin,
                        current_time=current_time,
                        message=f"网格减仓 价格{filled_price:.2f}",
                        candle_time=current_time
                    )

            # ---- D. 网格状态已清空后的实际数量清理 ----
            elif reason.startswith("grid_reduce_cleanup"):
                self._clear_full_reduce_retry(trade)
                self._clear_full_exit_fallback(trade)
                self._pending_reduce.pop(trade.id, None)
                self._pending_add.pop(trade.id, None)
                self._set(trade, "grid_positions", "{}")
                self._set(trade, "grid_pending_reduce", [])
                self._set(trade, "grid_deferred_reduce", [])
                self._set(trade, "grid_pending_add", None)
                # ★ 动态加仓步长：残余仓位清理后复位
                self._set(trade, "grid_add_streak", 0)
                actual_amount = float(getattr(trade, "amount", 0) or 0)
                remaining_after = max(0.0, actual_amount - float(qty))
                flat_tol = max(1e-8, abs(actual_amount) * 1e-9)
                is_trade_closed = not bool(getattr(trade, "is_open", True))
                order_status = str(getattr(order, "status", "") or "").lower()
                is_order_closed = order_status in ("closed", "filled") and remaining_after <= flat_tol
                is_flat = (
                        actual_amount <= 1e-12
                        or remaining_after <= flat_tol
                        or is_trade_closed
                        or is_order_closed
                )
                self._set(trade, "grid_allow_restart", is_flat)
                self._set(trade, "grid_cleanup_pending", not is_flat)
                # ★ 新增：清理残余仓位后若已 flat，触发扫描
                if is_flat:
                    _g = self._grid_cfg()
                    if self._whitelist_refresh_on_close_enabled():
                        logger.info(
                            f"{GRID_TAG} 🏁 清理残余仓位完成并已 flat，触发动态白名单扫描 | "
                            f"closed_pair={trade.pair}"
                        )
                        self._on_flat_maybe_scan(trade, current_time=current_time)
                logger.info(
                    f"[STRATEGY] [REDUCE] {GRID_TAG} ▼ 清理残余实际仓位成交 | "
                    f"价格={entry_price:.4f} | 剩余数量={actual_amount:.8f}"
                )
                self._record_chart_marker(
                    event_type="exit_fill", pair=pair, trade_id=trade.id,
                    side=self._side_str, price=entry_price, amount=margin,
                    current_time=current_time, message="网格平仓",
                    candle_time=current_time
                )

                # ---- E1. 单交易对整体止盈全平 ----
            elif reason == "grid_pair_tp":
                self._clear_full_reduce_retry(trade)
                self._pending_reduce.pop(trade.id, None)
                self._pending_add.pop(trade.id, None)
                self._set(trade, "grid_pending_reduce", [])
                self._set(trade, "grid_deferred_reduce", [])
                self._set(trade, "grid_pending_add", None)

                actual_amount = float(getattr(trade, "amount", 0) or 0)
                remaining_after = max(0.0, actual_amount - float(qty))
                is_trade_closed = not bool(getattr(trade, "is_open", True))
                order_status = str(getattr(order, "status", "") or "").lower()
                is_order_closed = order_status in ("closed", "filled") and remaining_after <= 1e-8
                is_flat = (
                        actual_amount <= 1e-12
                        or remaining_after <= 1e-8
                        or is_trade_closed
                        or is_order_closed
                )

                if is_flat:
                    self._set_grid_positions(trade, {})
                    self._set(trade, "grid_realized_profit", 0.0)
                    # ★ 动态加仓步长：单币止盈全平后完全复位
                    self._set(trade, "grid_add_streak", 0)
                    self._set(trade, "grid_allow_restart", True)
                    self._set(trade, "grid_cleanup_pending", False)
                else:
                    # 仅部分成交/未完全 flat 时：保留清理标记，不提前丢掉已实现利润统计
                    self._set(trade, "grid_allow_restart", False)
                    self._set(trade, "grid_cleanup_pending", True)

                self._record_chart_marker(
                    event_type="exit_fill",
                    pair=pair,
                    trade_id=trade.id,
                    side=self._side_str,
                    price=entry_price,
                    amount=margin,
                    current_time=current_time,
                    message=f"单币止盈全平 价格{entry_price:.4f}",
                    candle_time=current_time,
                )
                logger.info(
                    f"[STRATEGY] [PAIR_TP] {GRID_TAG} 🎯 单交易对止盈全平成交 | "
                    f"{trade.pair} | 价格={entry_price:.4f} | flat={is_flat} | status={order_status}"
                )

                if is_flat:
                    _g = self._grid_cfg()
                    if self._whitelist_refresh_on_close_enabled():
                        logger.info(
                            f"{GRID_TAG} 🎯 单币止盈全平完成，触发动态白名单扫描 | closed_pair={trade.pair}"
                        )
                        self._on_flat_maybe_scan(trade, current_time=current_time)

            # ---- E. 整体止损 ----
            elif reason.startswith("grid_stop"):
                self._record_chart_marker(
                    event_type="stop_loss", pair=pair, trade_id=trade.id,
                    side=self._side_str, price=entry_price, amount=margin,
                    current_time=current_time, message="网格整体止损", candle_time=candle_str
                )
                logger.info(f"{GRID_TAG} ✖ 整体止损成交 | 价格={entry_price:.4f}")
                self._set(trade, "grid_positions", "{}")
                self._set(trade, "grid_deferred_reduce", [])
                self._set(trade, "grid_stopped", True)
                # ★ 动态加仓步长：整体止损后完全复位
                self._set(trade, "grid_add_streak", 0)
                self._set(trade, "grid_allow_restart", False)
                self._pending_add.pop(trade.id, None)
                self._pending_reduce.pop(trade.id, None)

            elif is_manual_entry and order.ft_order_side == self._entry_order_side:
                self._record_chart_marker(
                    event_type="manual_add", pair=pair, trade_id=trade.id,
                    side=self._side_str, price=entry_price, amount=margin,
                    current_time=current_time, message="手动加仓",
                    candle_time=current_time
                )
            elif (is_manual_exit or combo_exit_reason) and order.ft_order_side == self._exit_order_side:
                self._set(trade, "grid_deferred_reduce", [])
                trade_amount = float(getattr(trade, "amount", 0) or 0)
                positions_before = self._get_grid_positions(trade)
                grid_qty_before = sum(
                    float(v.get("qty", 0) or 0) for v in positions_before.values()
                )
                order_status = str(getattr(order, "status", "") or "").lower()
                is_trade_closed = not bool(getattr(trade, "is_open", True))

                # 全平判定：交易已关闭、剩余持仓接近 0，或本次成交量覆盖了原网格总数量
                remaining_after_fill = max(0.0, trade_amount - float(qty))
                is_full_exit = (
                        is_trade_closed
                        or trade_amount <= 1e-12
                        or (order_status in ("closed", "filled") and remaining_after_fill <= 1e-8)
                        or (grid_qty_before > 0 and qty >= grid_qty_before * 0.99)
                )

                self._record_chart_marker(
                    event_type="manual_exit" if is_full_exit else "manual_reduce",
                    pair=pair,
                    trade_id=trade.id,
                    side=self._side_str,
                    price=entry_price,
                    amount=margin,
                    current_time=current_time,
                    message="手动平仓" if is_full_exit else "手动减仓",
                    candle_time=current_time,
                )

                if is_full_exit and combo_exit_reason:
                    logger.info(
                        f"{GRID_TAG} 🏁 联合止盈全仓平仓完成 | reason={combo_exit_reason} | "
                        "等待后端确认对冲两侧平仓并统一换币"
                    )
                elif is_full_exit:
                    logger.info(f"{GRID_TAG} 🏁 检测到手动全仓平仓完成，触发重启和动态白名单扫描")
                if is_full_exit:
                    self._set(trade, "grid_allow_restart", True)
                    self._set(trade, "grid_cleanup_pending", False)
                    self._clear_full_exit_fallback(trade)
                    self._set_grid_positions(trade, {})
                    # ★ 动态加仓步长：手动全平后完全复位
                    self._set(trade, "grid_add_streak", 0)
                    self._set(trade, "grid_pending_reduce", [])
                    self._set(trade, "grid_deferred_reduce", [])
                    self._set(trade, "grid_pending_add", None)
                    self._pending_reduce.pop(trade.id, None)
                    self._pending_add.pop(trade.id, None)
                    self._clear_full_reduce_retry(trade)
                    if combo_exit_reason:
                        self._clear_combo_exit_reason(trade.id)

                    if not combo_exit_reason:
                        if self._whitelist_refresh_on_close_enabled():
                            self._on_flat_maybe_scan(trade, current_time=current_time)
                        else:
                            logger.info(f"{GRID_TAG} 动态白名单未启用，手动平仓后等待下次信号")
                else:
                    # ★ 手动部分减仓：按 FIFO 扣减 grid_positions，保留剩余格位原 entry 以维持原网格止盈价
                    rem_to_deduct = max(0.0, float(qty))
                    positions = self._get_grid_positions(trade)
                    if positions and rem_to_deduct > 0:
                        sorted_keys = sorted(positions.keys(), key=lambda x: int(x))
                        updated_positions = {}
                        for k in sorted_keys:
                            v = positions[k]
                            try:
                                p_entry = float(v.get("entry", 0.0))
                                p_qty = float(v.get("qty", 0.0))
                            except (TypeError, ValueError):
                                continue
                            if p_entry <= 0 or p_qty <= 0:
                                continue

                            if rem_to_deduct <= 0:
                                new_v = dict(v)
                                new_v["entry"] = p_entry
                                new_v["qty"] = p_qty
                                updated_positions[k] = new_v
                            elif rem_to_deduct >= p_qty - 1e-12:
                                rem_to_deduct = max(0.0, rem_to_deduct - p_qty)
                                # 该格已扣完，移除
                            else:
                                left_qty = max(0.0, p_qty - rem_to_deduct)
                                rem_to_deduct = 0.0
                                if left_qty > 1e-12:
                                    new_v = dict(v)
                                    new_v["entry"] = p_entry
                                    new_v["qty"] = left_qty
                                    updated_positions[k] = new_v

                        # 若扣完后交易所实际持仓仍大于 0 但格位字典变空，兜底挂一个以当前均价/首格为锚点的格位，避免后续走进 empty positions 分支
                        # 如果 trade.amount 还没减掉本次成交的 qty（即 trade_amount 仍约等于扣减前总量），则剩余量应为 trade_amount - qty
                        raw_after = float(getattr(trade, "amount", 0) or 0)
                        total_before_deduct = sum(float(v.get("qty", 0) or 0) for v in positions.values())
                        if raw_after > 0 and total_before_deduct > 0 and abs(
                                raw_after - total_before_deduct) <= total_before_deduct * 0.02:
                            actual_after = max(0.0, raw_after - float(qty))
                        else:
                            actual_after = raw_after

                        if not updated_positions and actual_after > 0:
                            fallback_entry = (
                                entry_price
                                if entry_price > 0
                                else float(getattr(trade, "open_rate", 0.0) or 0.0)
                            )
                            if fallback_entry > 0:
                                updated_positions[str(int(current_time.timestamp()))] = {
                                    "entry": fallback_entry,
                                    "qty": actual_after,
                                }
                        self._set_grid_positions(trade, updated_positions)

                        # ★ 动态加仓步长：手动部分减仓同样回退一阶加仓计数
                        streak = max(0, self._get_int(trade, "grid_add_streak", 0) - 1)
                        self._set(trade, "grid_add_streak", streak)

                        # 清理可能残留的待减仓状态，让下一根 K 线按最新 positions 重新评估止盈
                        self._pending_reduce.pop(trade.id, None)
                        self._set(trade, "grid_pending_reduce", [])
                        self._clear_full_reduce_retry(trade)

                        runtime_lower = self._get_float(
                            trade,
                            "grid_dyn_lower",
                            self._cfg_float(self._grid_cfg(), "lower_price", 0.0),
                        )
                        runtime_upper = self._get_float(
                            trade,
                            "grid_dyn_upper",
                            self._cfg_float(self._grid_cfg(), "upper_price", 0.0),
                        )
                        # 真实减仓成交：按 grid_mode 统一更新加仓/减仓锚点。
                        self._apply_reduce_anchor_update(
                            trade, entry_price, updated_positions,
                            runtime_lower, runtime_upper,
                        )
                        logger.info(
                            f"{GRID_TAG} 手动部分减仓已同步网格账本 | 减仓数量={qty:.6f} | "
                            f"剩余格位数={len(updated_positions)} | 实际持仓={actual_after:.6f}"
                        )
        except Exception:
            logger.exception(f"{GRID_TAG} order_filled 网格记录失败")

    # ============================================================
    # 订单撤销 / 拒绝（失败直接释放 Pending，无锁仓）
    # ============================================================
    def order_cancelled(self, pair, trade, order, current_time, **kwargs):
        try:
            super().order_cancelled(pair, trade, order, current_time, **kwargs)
        except Exception:
            pass
        self._reduce_stale_count.pop(trade.id, None)
        if trade.id in self._pending_reduce:
            self._pending_reduce.pop(trade.id, None)
            self._set(trade, "grid_pending_reduce", [])
            self._set(trade, "grid_deferred_reduce", [])
        self._clear_full_exit_fallback(trade)
        reason = str(getattr(order, "ft_order_tag", None) or "").strip().lower()
        if reason.startswith((
            "grid_reduce_full", "grid_reduce_tail_cleanup", "grid_reduce_cleanup",
            "grid_time_stop", "hedge_adverse_timeout",
        )):
            self._schedule_full_reduce_retry(trade, current_time, 60)
        else:
            self._clear_full_reduce_retry(trade)
        if trade.id in self._pending_add:
            self._pending_add.pop(trade.id, None)
            self._set(trade, "grid_pending_add", None)

    def order_rejected(self, pair, trade, order, current_time, **kwargs):
        try:
            super().order_rejected(pair, trade, order, current_time, **kwargs)
        except Exception:
            pass
        self._reduce_stale_count.pop(trade.id, None)
        if trade.id in self._pending_reduce:
            self._pending_reduce.pop(trade.id, None)
            self._set(trade, "grid_pending_reduce", [])
            self._set(trade, "grid_deferred_reduce", [])
        self._clear_full_exit_fallback(trade)
        reason = str(getattr(order, "ft_order_tag", None) or "").strip().lower()
        if reason.startswith((
            "grid_reduce_full", "grid_reduce_tail_cleanup", "grid_reduce_cleanup",
            "grid_time_stop", "hedge_adverse_timeout",
        )):
            self._schedule_full_reduce_retry(trade, current_time, 60)
        else:
            self._clear_full_reduce_retry(trade)
        if trade.id in self._pending_add:
            self._pending_add.pop(trade.id, None)
            self._set(trade, "grid_pending_add", None)

    # ============================================================
    # 自定义止损
    # ============================================================
    def custom_exit(self, pair, trade, current_time, current_rate, current_profit, **kwargs):
        try:
            g = self._grid_cfg()
            rate = float(current_rate or 0.0)
            if rate <= 0:
                return None

            # 0) 整笔/尾仓清理已切换 custom_exit：直接返回整笔退出原因
            fallback_reason = self._get(trade, "grid_full_exit_reason", None)
            if fallback_reason:
                try:
                    actual_amount = float(getattr(trade, "amount", 0.0) or 0.0)
                except (TypeError, ValueError):
                    actual_amount = 0.0
                if actual_amount > 0:
                    return str(fallback_reason)
                self._clear_full_exit_fallback(trade)

            # 1) 单交易对整体止盈检测（优先于区间止损）
            # 单币止盈仅多因子筛选模式可用：手动模式下 BotConfig.buildPayload
            # 会移除 smart_range_mode 字段，此处以此作为 scanner 模式判据，
            # 手动模式统一由机器人风控止盈兜底，避免两套止盈重复触发。
            is_scanner_mode = bool(g.get("smart_range_mode"))
            pair_tp_active = (
                is_scanner_mode
                and not bool(g.get("hedge_mode"))
                and bool(g.get("pair_tp_enabled", False))
                and self._get_bool(trade, "grid_n_initialized", False)
            )
            guard_cfg = self._hedge_leg_guard_cfg()
            guard_active = bool(
                guard_cfg and guard_cfg.get("max_float_loss_ratio", 0) > 0
            )
            stop_below = bool(g.get("stop_below_lower", True)) and not bool(
                g.get("trailing_down", False)
            )
            stop_above = bool(g.get("stop_above_upper", False)) and not bool(
                g.get("trailing_up", False)
            )
            # 快速返回：三种退出机制都未启用时无需读持仓/计算浮盈
            if not pair_tp_active and not guard_active and not (stop_below or stop_above):
                return None
            if pair_tp_active:
                positions = self._get_grid_positions(trade)
                actual_amount = float(getattr(trade, "amount", 0) or 0)
                if positions and actual_amount > 0:
                    # ★ 分格口径总盈亏 = grid_realized_profit（已实现，按每格 entry 记账）
                    #   + 分格浮盈。不能用 freqtrade trade 级 realized_profit：网格减仓价常低于
                    #   加权均价，trade 级会把每次减仓记成亏损
                    #   导致阈值被显著低估、止盈严重滞后。
                    try:
                        realized_usdt = self._get_float(trade, "grid_realized_profit", 0.0)
                        unrealized_usdt = self._grid_unrealized_usdt(
                            trade, rate, positions=positions
                        )
                        if not np.isfinite(unrealized_usdt):
                            raise ValueError("unrealized not finite")
                        total_pair_profit_usdt = realized_usdt + unrealized_usdt
                    except Exception:
                        # 兜底：freqtrade 加权均价口径
                        realized_usdt = float(getattr(trade, "realized_profit", 0.0) or 0.0)
                        try:
                            prof = trade.calculate_profit(rate)
                            unrealized_usdt = float(prof.profit_abs or 0.0)
                            total_pair_profit_usdt = float(prof.total_profit or 0.0)
                        except Exception:
                            unrealized_usdt = 0.0
                            total_pair_profit_usdt = realized_usdt + float(
                                trade.calc_profit(rate) or 0.0
                            )

                    tp_mode = str(g.get("pair_tp_mode", "ratio")).lower()
                    if tp_mode == "amount":
                        target_usdt = self._cfg_float(g, "pair_tp_amount", 0.0)
                        if target_usdt > 0 and total_pair_profit_usdt >= target_usdt:
                            logger.info(
                                f"{GRID_TAG} 🎯 触发单币金额止盈 | {pair} | "
                                f"累计净利={total_pair_profit_usdt:.2f} USDT (已实现={realized_usdt:.2f}, "
                                f"浮盈={unrealized_usdt:.2f}) >= 目标={target_usdt:.2f} USDT"
                            )
                            return "grid_pair_tp"
                    else:
                        target_pct = self._cfg_float(g, "pair_tp_ratio", 0.0)
                        if target_pct > 0:
                            # ★ 固定分配资金口径：只读静态配置，不使用受可用余额
                            #   压缩的 _calc_grid_amount，保证多空/实盘/回测一致。
                            allocated_capital = self._grid_pair_allocated_capital(trade)
                            if allocated_capital <= 0:
                                allocated_capital = float(getattr(trade, "stake_amount", 0) or 0)

                            if allocated_capital > 0:
                                total_pair_profit_pct = (total_pair_profit_usdt / allocated_capital) * 100.0
                                if total_pair_profit_pct >= target_pct:
                                    logger.info(
                                        f"{GRID_TAG} 🎯 触发单币比例止盈 | {pair} | "
                                        f"累计收益率={total_pair_profit_pct:.2f}% "
                                        f"({total_pair_profit_usdt:.2f}/{allocated_capital:.2f} USDT) "
                                        f">= 目标={target_pct:.2f}%"
                                    )
                                    return "grid_pair_tp"

            # 1.5) 对冲单腿浮亏硬护栏（止损）：浮亏达到该对腿预算的一定比例时整笔退出
            if guard_active:
                try:
                    unrealized_usdt = self._grid_unrealized_usdt(trade, rate)
                    allocated_capital = self._grid_pair_allocated_capital(trade)
                    if allocated_capital <= 0:
                        allocated_capital = float(getattr(trade, "stake_amount", 0) or 0)
                    if allocated_capital > 0 and np.isfinite(unrealized_usdt):
                        loss_ratio = max(0.0, -unrealized_usdt) / allocated_capital * 100.0
                        if loss_ratio >= guard_cfg["max_float_loss_ratio"]:
                            logger.info(
                                f"{GRID_TAG} 🛡 对冲单腿浮亏护栏触发(止损) | {pair} | "
                                f"浮亏={unrealized_usdt:.2f} USDT ({loss_ratio:.2f}%) "
                                f">= {guard_cfg['max_float_loss_ratio']:.2f}%"
                            )
                            return "hedge_leg_guard_loss"
                except Exception:
                    logger.exception(f"{GRID_TAG} 对冲单腿浮亏护栏检查异常 | pair={pair}")

            # 2) 原有上下沿区间止损逻辑（优先读取动态区间，兜底配置区间）
            lower = self._get_float(trade, "grid_dyn_lower", self._cfg_float(g, "lower_price", 0.0))
            upper = self._get_float(trade, "grid_dyn_upper", self._cfg_float(g, "upper_price", 0.0))

            # 如果开启了追踪，默认禁用上下沿止损（stop_below/stop_above 已在入口计算）
            if not self._is_short:
                if stop_below and lower > 0 and rate <= lower:
                    return "grid_stop_lower"
            else:
                if stop_above and upper > 0 and rate >= upper:
                    return "grid_stop_upper"
            return None
        except Exception:
            logger.exception(f"{GRID_TAG} custom_exit 异常 | pair={pair}")
            return None

    # ============================================================
    # 工具函数
    # ============================================================

    def _total_grid_realized_profit(self) -> float:
        """本方向全部 trade 的 grid_realized_profit 之和（分格口径已实现盈亏）。

        回测（无 DB）：已平仓 trade 在 LocalTrade.bt_trades 仅平仓时追加（追加前
        order_filled 已完成尾仓结算，故读到的值为终值），用游标增量累计、每笔只读
        一次；持仓部分实时读取（数量受 max_open_trades 约束）。避免每次调用全量
        遍历，消除动态金额锚点在高成交数回测下的二次方开销，求和顺序与原全量
        遍历一致（已平仓在前、持仓在后）。
        实盘（DB）：保持原全量遍历，口径不变。
        """
        want_short = bool(self._is_short)
        if not getattr(Trade, "use_db", True):
            try:
                closed = LocalTrade.bt_trades
            except Exception:
                closed = []
            if getattr(self, "_anchor_closed_ref", None) is not closed:
                # bt_trades 被重置（新一轮回测会话）→ 游标归零
                self._anchor_closed_ref = closed
                self._anchor_closed_idx = 0
                self._anchor_closed_pnl = 0.0
            idx = self._anchor_closed_idx
            total = self._anchor_closed_pnl
            if len(closed) < idx:
                idx, total = 0, 0.0
            while idx < len(closed):
                t = closed[idx]
                idx += 1
                if bool(getattr(t, "is_short", False)) != want_short:
                    continue
                try:
                    total += self._get_float(t, "grid_realized_profit", 0.0)
                except Exception:
                    pass
            self._anchor_closed_idx = idx
            self._anchor_closed_pnl = total
            try:
                open_trades = Trade.get_trades_proxy(is_open=True)
            except Exception:
                open_trades = []
            for t in self._own_side_trades(open_trades):
                try:
                    total += self._get_float(t, "grid_realized_profit", 0.0)
                except Exception:
                    pass
            return total
        total = 0.0
        for t in self._own_side_trades(Trade.get_trades_proxy()):
            try:
                total += self._get_float(t, "grid_realized_profit", 0.0)
            except Exception:
                pass
        return total

    def _calc_bot_anchor_equity(self, price: float) -> float:
        """动态金额锚点：初始资金(dry_run_wallet) + 本机器人累计盈亏(分格口径已实现 + 浮动)。

        只统计本进程 trades（单方向进程一份 DB），不读账户总权益：
        - trading：Trade.get_trades_proxy 读真实 DB；
        - backtest：同名代理读回测内存 trades，同一分格口径公式，与实盘一致。
        已实现沿用 grid_realized_profit 累计记账（开仓 trade 的分格减仓 +
        已关闭 trade 的尾仓平仓结算），浮动沿用 _grid_unrealized_usdt，
        与单币止盈 (5203) 同口径，不用 trade 级 realized_profit（加权均价偏差）。
        注意：已关闭 trade 的中间减仓已累计在 grid_realized_profit，尾仓全平
        时 (4658) 又把剩余格位盈亏累加进去，故关闭后读到的值即其全部累计实现损益。
        """
        try:
            initial = float((self.config or {}).get("dry_run_wallet", 0) or 0)
        except (TypeError, ValueError):
            initial = 0.0
        if not np.isfinite(initial) or initial <= 0:
            return 0.0
        try:
            # 对冲回测两腿共享 Trade 表：只统计本方向交易，
            # 对齐实盘「本进程 trades（单方向）」口径；同时保证
            # _grid_unrealized_usdt 使用的 self._is_short 与持仓方向一致。
            total_pnl = self._total_grid_realized_profit()
            open_trades = self._own_side_trades(
                Trade.get_trades_proxy(is_open=True)
            )
        except Exception:
            return initial
        for t in open_trades or []:
            # rate 优先用本进程当前价（trade 自带），缺失时用入参 price
            rate = float(getattr(t, "open_rate", 0) or 0) or float(price or 0)
            try:
                dp_rate = self.dp.current_rate(t.pair) if self.dp else 0
            except Exception:
                dp_rate = 0
            if dp_rate and float(dp_rate) > 0:
                rate = float(dp_rate)
            try:
                u = self._grid_unrealized_usdt(t, rate)
                if np.isfinite(u):
                    total_pnl += u
            except Exception:
                pass
        anchor = initial + total_pnl
        return anchor if np.isfinite(anchor) else initial

    def _calc_grid_amount(self, trade, price: float, decay: bool = False) -> float:
        g = self._grid_cfg()
        amount_per_grid = self._cfg_float(g, "amount_per_grid", 0.0)
        mode = self._amount_mode()

        if amount_per_grid > 0:
            if mode == "amount":
                per_grid = amount_per_grid
            else:
                per_grid = self._collateral_total() * (amount_per_grid / 100.0)
        elif bool(g.get("dynamic_amount_enable", False)):
            # 动态金额（机器人锚点，非账户总权益）：
            #   每格 = (dry_run_wallet + 本机累计盈亏) / (网格数 × 最大持仓数)
            # 他机盈亏不影响本机；本机盈利放大、亏损缩小。例：初始 1000、20 格、单币
            #   无盈亏 → 50；本机累计 +500 → 75；本机累计 -200 → 40。
            # 锚点不可用（dry_run_wallet<=0）或 <=0 时回退静态 stake_amount。
            anchor = self._calc_bot_anchor_equity(price)
            grid_count = max(1, self._cfg_int(g, "grid_count", 20))
            try:
                max_open = int((self.config or {}).get("max_open_trades", 1) or 1)
            except (TypeError, ValueError):
                max_open = 1
            divisor = grid_count * max(1, max_open)
            if anchor > 0 and np.isfinite(anchor):
                per_grid = anchor / divisor
            else:
                per_grid = float((self.config or {}).get("stake_amount", 0) or 0)
        else:
            per_grid = float((self.config or {}).get("stake_amount", 0) or 0)
            if per_grid <= 0 or pd.isna(per_grid):
                wallet = float((self.config or {}).get("dry_run_wallet", 0) or 0)
                grid_count = max(1, self._cfg_int(g, "grid_count", 20))
                try:
                    max_open = max(1, int((self.config or {}).get("max_open_trades", 1) or 1))
                except (TypeError, ValueError):
                    max_open = 1
                # 对冲多对：每腿钱包按交易对上限 N 均摊，每格 = 腿预算 / (网格数 × N)
                per_grid = wallet / (grid_count * max_open)

        # ★ 修改：传交易所真实杠杆上限，避免 min_margin_needed 被低估
        pair = trade.pair if trade is not None else (
            (self.config.get("exchange", {}).get("pair_whitelist") or [""])[0]
        )
        info = self._bt_pair_market_info(pair)
        real_max_leverage = 100.0
        if info.get("market_present") and info.get("max_leverage") is not None:
            real_max_leverage = float(info["max_leverage"])

        leverage = self._bt_cached_leverage(
            pair, None, price, real_max_leverage, None, self._side_str,
        )

        if info.get("market_present") and info.get("cost_min") is not None:
            exchange_min_notional = float(info["cost_min"] or 5.0)
        else:
            exchange_min_notional = 5.0
        configured_min_notional = self._cfg_float(g, "min_notional_value", 0.0)
        min_notional = max(exchange_min_notional, configured_min_notional)

        min_margin_needed = min_notional / leverage

        # ★ 倒金字塔衰减：在最小保证金钳制之前应用，保证不低于交易所下限
        if decay:
            per_grid *= self._grid_add_size_mult(trade)

        if per_grid < min_margin_needed:
            per_grid = min_margin_needed

        available = self._available_stake()
        if available > 0 and per_grid > available * 0.8:
            per_grid = available * 0.8

        if pd.isna(per_grid) or np.isinf(per_grid) or per_grid <= 0:
            return 0.0
        return float(per_grid)

    def _get_grid_positions(self, trade) -> dict:
        cache = getattr(self, "_grid_positions_cache", None)
        if cache is not None:
            cached = cache.get(trade.id)
            if cached is not None:
                return cached
        raw = self._get(trade, "grid_positions", None)
        if not raw:
            positions = {}
        elif isinstance(raw, dict):
            positions = raw
        else:
            try:
                positions = json.loads(raw)
            except Exception:
                positions = {}
        if cache is not None:
            cache[trade.id] = positions
        return positions

    def _set_grid_positions(self, trade, positions: dict):
        clean = {}
        for key, value in positions.items():
            try:
                idx = str(int(key))
                entry = float(value.get("entry", 0))
                qty = float(value.get("qty", 0))
                if entry > 0 and qty > 0 and np.isfinite(entry) and np.isfinite(qty):
                    # ★ 核心修改：保留 entry 和 qty，并把其他自定义字段原样保留
                    new_val = {"entry": entry, "qty": qty}
                    for k, v in value.items():
                        if k not in ("entry", "qty"):
                            # 确保额外字段可以被 JSON 序列化
                            if isinstance(v, (int, float, str, bool, type(None))):
                                new_val[k] = v
                            elif isinstance(v, dict):
                                new_val[k] = v
                    clean[idx] = new_val
            except (AttributeError, TypeError, ValueError):
                continue
        self._set(trade, "grid_positions", json.dumps(clean, allow_nan=False))
        cache = getattr(self, "_grid_positions_cache", None)
        if cache is not None:
            cache[trade.id] = clean

    def _add_grid_position(self, trade, idx: int, entry: float, qty: float):
        positions = self._get_grid_positions(trade)
        positions[str(int(idx))] = {"entry": float(entry), "qty": float(qty)}
        self._set_grid_positions(trade, positions)

    def _get_amount_limits(self, trade):
        """Return (min_qty, amount_step, min_cost) for the pair's market limits."""
        min_qty = 0.001
        amount_step = min_qty
        min_cost = 0.0
        try:
            info = self._bt_pair_market_info(trade.pair)
            if info.get("market_present"):
                if info.get("amount_min"):
                    min_qty = float(info["amount_min"])
                if info.get("cost_min"):
                    min_cost = float(info["cost_min"])
                precision = info.get("amount_precision")
                if precision is not None:
                    precision = float(precision)
                    precision_mode = info.get("precision_mode")
                    if precision_mode is not None:
                        from ccxt import DECIMAL_PLACES, SIGNIFICANT_DIGITS, TICK_SIZE
                        if precision_mode == TICK_SIZE:
                            amount_step = precision
                        elif precision_mode == DECIMAL_PLACES:
                            amount_step = 10.0 ** (-precision)
                        elif precision_mode == SIGNIFICANT_DIGITS:
                            position_amount = abs(float(getattr(trade, "amount", 0) or 0))
                            if position_amount > 0:
                                amount_step = 10.0 ** (
                                        math.floor(math.log10(position_amount)) - precision + 1
                                )
                    else:
                        amount_step = 10.0 ** (-precision) if precision >= 0 else min_qty
        except Exception:
            pass
        if not np.isfinite(amount_step) or amount_step <= 0:
            amount_step = min_qty
        if not np.isfinite(min_cost) or min_cost < 0:
            min_cost = 0.0
        return min_qty, amount_step, min_cost

    def _build_grid_reduce_closed(self, to_close, lev, close_price):
        total_margin = 0.0
        total_pnl = 0.0
        closed = []
        for idx, entry, v in to_close:
            qty = float(v.get("qty", 0.0))
            margin = (entry * qty) / lev if lev > 0 else 0.0
            pnl = (entry - close_price) * qty if self._is_short else (close_price - entry) * qty
            if pd.isna(margin) or np.isinf(margin):
                margin = 0.0
            if pd.isna(pnl) or np.isinf(pnl):
                pnl = 0.0
            total_margin += margin
            total_pnl += pnl
            closed.append((idx, entry, qty, margin, pnl))
        return total_margin, total_pnl, closed

    def _eval_grid_reduce_executability(self, trade, close_stake, closed, lev, close_price, min_exit_stake):
        # Freqtrade converts the returned stake amount back to a position
        # quantity before applying exchange precision. Check that result,
        # not only the quantity stored in each grid slot.
        requested_qty = sum(item[2] for item in closed)
        min_qty, amount_step, min_cost = self._get_amount_limits(trade)
        try:
            actual_amount = float(getattr(trade, "amount", 0) or 0)
            trade_stake = float(getattr(trade, "stake_amount", 0) or 0)
        except (TypeError, ValueError):
            actual_amount = 0.0
            trade_stake = 0.0

        # This is the same conversion used by Freqtrade when it handles
        # a negative adjustment. A tiny grid leg can otherwise become 0
        # after precision conversion and never create an exit order.
        converted_qty = (
            close_stake * actual_amount / trade_stake
            if trade_stake > 0 else 0.0
        )
        exchange = getattr(self.dp, "_exchange", None)
        if exchange is not None and hasattr(exchange, "amount_to_contract_precision"):
            executable_qty = float(
                exchange.amount_to_contract_precision(trade.pair, converted_qty)
            )
        else:
            executable_qty = (
                    np.floor((converted_qty + amount_step * 1e-9) / amount_step)
                    * amount_step
            )
        try:
            min_exit_stake = float(min_exit_stake or 0.0)
        except (TypeError, ValueError):
            min_exit_stake = 0.0
        remaining_stake = max(trade_stake - close_stake, 0.0)
        would_leave_unexitable_remainder = (
                remaining_stake > 0
                and min_exit_stake > 0
                and remaining_stake < min_exit_stake
        )
        remaining_qty = max(actual_amount - executable_qty, 0.0)
        remaining_stake_after_precision = (
            remaining_qty * close_price / lev if lev > 0 else 0.0
        )
        would_leave_precision_remainder = (
                remaining_qty > 0
                and (
                        remaining_qty < min_qty
                        or (
                                min_exit_stake > 0
                                and remaining_stake_after_precision < min_exit_stake
                        )
                )
        )
        order_cost = executable_qty * close_price
        below_min_cost = min_cost > 0 and order_cost + 1e-12 < min_cost

        # ★ freqtrade 对负仓位调整有一道静默护栏（实盘 freqtradebot.py /
        #   回测 backtesting.py 同逻辑）：减仓后剩余名义价值低于交易对
        #   最小 stake 时直接 return trade，不下单也无任何回调。
        #   回测不向 adjust_trade_position 透传 min_exit_stake，这里按
        #   freqtrade 同款参数自行推导，避免策略判定可成交而 freqtrade
        #   静默丢弃，造成"每根K线重复触发却永不成交"的死锁。
        freqtrade_min_stake = min_exit_stake
        if freqtrade_min_stake <= 0:
            try:
                if exchange is not None and hasattr(exchange, "get_min_pair_stake_amount"):
                    freqtrade_min_stake = float(
                        exchange.get_min_pair_stake_amount(trade.pair, close_price, -0.1) or 0.0
                    )
            except Exception:
                freqtrade_min_stake = 0.0
        remaining_notional = remaining_qty * close_price
        freqtrade_would_reject = (
                freqtrade_min_stake > 0
                and remaining_notional != 0
                and remaining_notional < freqtrade_min_stake
        )

        ok = not (
                requested_qty < min_qty
                or executable_qty < min_qty
                or executable_qty > actual_amount + amount_step
                or below_min_cost
                or would_leave_unexitable_remainder
                or would_leave_precision_remainder
                or freqtrade_would_reject
        )
        return {
            "ok": ok,
            "freqtrade_would_reject": freqtrade_would_reject,
            "requested_qty": requested_qty,
            "min_qty": min_qty,
            "min_cost": min_cost,
            "order_cost": order_cost,
            "below_min_cost": below_min_cost,
            "amount_step": amount_step,
            "converted_qty": converted_qty,
            "executable_qty": executable_qty,
            "actual_amount": actual_amount,
            "trade_stake": trade_stake,
            "remaining_stake": remaining_stake,
            "remaining_qty": remaining_qty,
            "remaining_stake_after_precision": remaining_stake_after_precision,
            "would_leave_unexitable_remainder": would_leave_unexitable_remainder,
            "would_leave_precision_remainder": would_leave_precision_remainder,
        }

    def _merge_smallest_reduce_slot(self, trade, positions, to_close):
        """Merge the smallest-margin slot in the reduce batch into its nearest
        non-batch neighbor. Ledger-only: the neighbor is NOT sold early."""
        try:
            to_close_idxs = {int(item[0]) for item in to_close}

            def _slot_margin(item):
                _, entry, v = item
                try:
                    q = float(v.get("qty", 0.0) or 0.0)
                except (TypeError, ValueError):
                    q = 0.0
                return abs(float(entry)) * max(q, 0.0)

            idx, _, _ = min(to_close, key=_slot_margin)
            idx = int(idx)
            src_key = str(idx)
            src = positions.get(src_key)
            if not isinstance(src, dict):
                return None
            try:
                src_entry = float(src.get("entry", 0.0) or 0.0)
                src_qty = float(src.get("qty", 0.0) or 0.0)
            except (TypeError, ValueError):
                return None
            if src_entry <= 0 or src_qty <= 0:
                return None

            best_key = None
            best_diff = None
            for k, v in positions.items():
                try:
                    n_idx = int(k)
                except (TypeError, ValueError):
                    continue
                if n_idx == idx or n_idx in to_close_idxs:
                    continue
                if not isinstance(v, dict):
                    continue
                try:
                    n_entry = float(v.get("entry", 0.0) or 0.0)
                    n_qty = float(v.get("qty", 0.0) or 0.0)
                except (TypeError, ValueError):
                    continue
                if n_entry <= 0 or n_qty <= 0:
                    continue
                diff = abs(n_entry - src_entry)
                if best_diff is None or diff < best_diff:
                    best_diff = diff
                    best_key = k
            if best_key is None:
                return None

            dst = positions[best_key]
            d_entry = float(dst.get("entry", 0.0) or 0.0)
            d_qty = float(dst.get("qty", 0.0) or 0.0)
            total_qty = src_qty + d_qty
            if total_qty <= 0 or not np.isfinite(total_qty):
                return None
            new_entry = (src_entry * src_qty + d_entry * d_qty) / total_qty
            if new_entry <= 0 or not np.isfinite(new_entry):
                return None
            new_dst = dict(dst)
            new_dst["entry"] = float(new_entry)
            new_dst["qty"] = float(total_qty)
            positions[best_key] = new_dst
            positions.pop(src_key, None)
            self._set_grid_positions(trade, positions)
            logger.info(
                f"{GRID_TAG} 碎片格并入相邻格 | {trade.pair} | "
                f"并入建仓={src_entry:.4f} 数量={src_qty:.6f} -> "
                f"邻格={best_key} 新建仓={new_entry:.4f} 新数量={total_qty:.6f}"
            )
            return idx
        except Exception as e:
            logger.warning(f"{GRID_TAG} 碎片格并入失败 | {trade.pair} | {e}")
            return None

    def _log_reduce(self, trade, price, closed, total_margin, total_pnl):
        try:
            if len(closed) == 1:
                idx, entry, qty, margin, pnl = closed[0]
                if entry > 0:
                    pnl_pct = (
                        (entry - price) / entry * 100
                        if self._is_short else (price - entry) / entry * 100
                    )
                else:
                    pnl_pct = 0.0
                g = self._grid_cfg()
                dyn_lower = self._get_float(trade, "grid_dyn_lower", self._cfg_float(g, "lower_price", 0.0))
                dyn_upper = self._get_float(trade, "grid_dyn_upper", self._cfg_float(g, "upper_price", 0.0))
                step = (
                    self._grid_step_at_price(dyn_lower, dyn_upper, entry)
                    if dyn_lower > 0 and dyn_upper > dyn_lower
                    else self._trade_grid_step(trade)
                )
                tp_price = self._grid_next_reduce_price(trade, entry, step)
                if tp_price <= 0:
                    tp_price = self._grid_tp_price(entry, trade)
                logger.info(
                    f"[STRATEGY] [REDUCE] {GRID_TAG} {GREEN}▼ 减仓{RESET} | {trade.pair} | {entry:.4f} → {price:.4f}(本格止盈={tp_price:.4f}) | pnl={pnl_pct:+.2f}% | pnl={pnl:+.2f} USDT | 数量={qty:.6f} | 释放={margin:.2f}"
                )
            else:
                logger.info(f"{GRID_TAG} {GREEN}▼ 减仓多格{RESET} | 释放={total_margin:.2f} | pnl={total_pnl:+.2f}")
        except Exception:
            pass

    def _log_state_detail(self, trade, price: float):
        try:
            positions = self._get_grid_positions(trade)
            if getattr(trade, "amount", 0) == 0 and positions:
                positions = {}
                self._set_grid_positions(trade, positions)
            al = self._grid_anchor_levels(trade)
            anchor_desc = ""
            if al:
                anchor, _, na, nr = al
                anchor_desc = f" | 锚点={anchor:.4f} 下次加仓={na:.4f} 下次减仓={nr:.4f}"
            if positions:
                parts = []
                for k in sorted(positions.keys(), key=lambda x: int(x)):
                    v = positions[k]
                    entry = float(v.get("entry", 0.0))
                    parts.append(f"建仓={entry:.4f}")
                logger.info(f"{GRID_TAG}    └ 持仓: {' '.join(parts)} | 共{len(positions)}单{anchor_desc}")
            else:
                logger.info(f"{GRID_TAG}    └ 持仓: 无 | 共0单{anchor_desc}")
        except Exception:
            pass

    def _grid_kv_key(self, suffix: str) -> str:
        return f"grid_{suffix}_{self._bot_id}_{self._side_str}"

    def _set_bot_grid_pending_level(self, pair, idx: int):
        if self._is_backtesting():
            return
        try:
            from core.config_manager import ConfigManager
            ConfigManager.set_bot_kv(self._grid_kv_key("pending_level"), int(idx))
        except Exception:
            pass

    def _get_bot_grid_pending_level(self, pair):
        if self._is_backtesting():
            return None
        try:
            from core.config_manager import ConfigManager
            raw = ConfigManager.get_bot_kv(self._grid_kv_key("pending_level"))
            if raw is None or raw == "": return None
            return int(raw)
        except Exception:
            return None

    def _clear_bot_grid_pending_level(self, pair):
        if self._is_backtesting():
            return
        try:
            from core.config_manager import ConfigManager
            ConfigManager.set_bot_kv(self._grid_kv_key("pending_level"), None)
        except Exception:
            pass


class GridBotLong(GridBotBase):
    can_short = False


class GridBotShort(GridBotBase):
    can_short = True
