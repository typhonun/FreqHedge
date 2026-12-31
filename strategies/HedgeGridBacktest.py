# freqtrade/user_data/strategies/HedgeGridBacktest.py
"""
对冲两级止盈回测策略（方案A：单策略实例同时管理多空两条腿，支持多交易对）。

实盘模型不变：线上仍是「名称-多」「名称-空」两个独立 bot + 后端 HedgeRiskService。
本策略仅用于回测：内部持有 GridBotLong / GridBotShort 两个引擎实例，
把 freqtrade 的单策略回调按 trade.is_short 路由到对应引擎，从而在一次
backtest 中真实模拟（与实盘 Phase 0-2 对齐）：
  - 本轮增量口径：按交易对聚合「已平仓累计已实现 + 持仓浮盈」，与轮次基线相减
  - 单币对冲止盈（per-pair）：该对多空合并本轮净利达标 → 强平该对，可选换币
  - 对冲组合止盈（per-portfolio）：全部交易对合并本轮净利达标 → 强平全组，可选换币
  - 多对并行：历史对冲评分表经 evolve_whitelist 演化（持仓钉住、空位替换），
    容量 = max_pairs（= 每腿 max_open_trades）
  - 触发事件写入 custom_params.hedge_combo.report_path 供后端合并展示

已知近似：
  - freqtrade 在同一根K线 enter_long/enter_short 同时为1时返回 None（两个方向都不开），
    因此本策略在一根K线只发出一个方向，另一方向顺延到下一根K线补开（最小延迟 1 根）。
  - 强平以 custom_exit 市价单模拟，成交价为下一可成交K线。
"""

import copy
import json
import os as _os
from pathlib import Path

import pandas as pd

from freqtrade.persistence import Trade
from freqtrade.persistence.trade_model import LocalTrade
from GridBotBase import GridBotBase
from GridBotLong import GridBotLong
from GridBotShort import GridBotShort

import logging

logger = logging.getLogger(__name__)


def _schedule_same_bar_signals(long_want, short_want):
    """同根双方向信号的最小延迟调度。

    返回 (out_long, out_short)：每根最多一个方向为 1；同一根同时想要
    多空时，当根发一个方向，另一方向顺延到下一根；下一根若也有双信号，
    优先发上一根顺延的方向。纯函数，便于单测。
    """
    n = len(long_want)
    out_long = [0] * n
    out_short = [0] * n
    pending = None
    for idx in range(n):
        want_long = bool(long_want[idx]) or pending == "long"
        want_short = bool(short_want[idx]) or pending == "short"
        pending_prev = pending
        pending = None
        if want_long and want_short:
            if pending_prev == "short":
                out_short[idx] = 1
                pending = "long"
            elif pending_prev == "long":
                out_long[idx] = 1
                pending = "short"
            elif idx % 2 == 0:
                out_long[idx] = 1
                pending = "short"
            else:
                out_short[idx] = 1
                pending = "long"
        elif want_long:
            out_long[idx] = 1
        elif want_short:
            out_short[idx] = 1
    return out_long, out_short


def pure_hedge_threshold_hit(mode, threshold, profit, budget=0.0):
    """止盈阈值判定（纯函数）：amount 直接比净利；ratio 相对预算百分比。"""
    try:
        threshold = float(threshold or 0.0)
    except (TypeError, ValueError):
        threshold = 0.0
    if threshold <= 0:
        return False
    try:
        profit = float(profit or 0.0)
    except (TypeError, ValueError):
        return False
    if str(mode or "amount").lower() == "ratio":
        try:
            budget = float(budget or 0.0)
        except (TypeError, ValueError):
            budget = 0.0
        return budget > 0 and (profit / budget * 100.0) >= threshold
    return profit >= threshold


def pure_hedge_pair_round_profit(equity, baseline):
    """本轮净利 = 当前累计权益 - 本轮基线（纯函数）。"""
    try:
        return float(equity or 0.0) - float(baseline or 0.0)
    except (TypeError, ValueError):
        return 0.0


def pure_hedge_portfolio_sl_hit(mode, threshold, round_profit, budget=0.0):
    """组合止损判定（纯函数）：本轮亏损达到阈值（ratio 相对组合总资金%）。"""
    try:
        threshold = float(threshold or 0.0)
    except (TypeError, ValueError):
        threshold = 0.0
    if threshold <= 0:
        return False
    try:
        profit = float(round_profit or 0.0)
    except (TypeError, ValueError):
        return False
    if str(mode or "ratio").lower() == "ratio":
        try:
            budget = float(budget or 0.0)
        except (TypeError, ValueError):
            budget = 0.0
        return budget > 0 and (-profit / budget * 100.0) >= threshold
    return profit <= -threshold


def pure_hedge_paired_entry_allowed(require, counterpart_open, counterpart_ok):
    """成对开仓判定（纯函数）：要求对侧已持仓或对侧此刻也满足入场条件。"""
    if not require:
        return True
    if counterpart_open:
        return True
    return bool(counterpart_ok)


def pure_hedge_union_cap_blocked(open_pairs, pair, max_pairs):
    """两腿并集交易对数上限门禁（纯函数）：新交易对超过 max_pairs 时拒绝。"""
    try:
        max_pairs = max(1, int(max_pairs or 1))
    except (TypeError, ValueError):
        max_pairs = 1
    pairs = {str(p) for p in (open_pairs or []) if p}
    return str(pair) not in pairs and len(pairs) >= max_pairs


class _HedgeLegWallets:
    """对冲回测腿引擎的钱包视图（按腿隔离口径）。

    实盘每条腿是独立 freqtrade 进程：dry-run 各自维护一份模拟钱包，
    实盘共享交易所账户。回测腿引擎共用父级模拟钱包会让
    _available_stake / _collateral_total 失真（可用余额保护失效、
    保证金上限不随本腿净值亏损收紧）。本视图按腿模拟单 bot 口径：

      - get_total：腿 dry_run_wallet + 本腿已实现盈亏（grid_realized_profit
        分格口径），对齐 freqtrade Wallets.get_total 只含已实现、不含浮动；
        trade 按 is_short 过滤，避免共享 Trade 表把对腿持仓计入本腿；
      - get_free ：min(父钱包可用余额, 腿钱包总额 - 本腿保证金占用)，
        父钱包不可用时退化为腿口径自由余额。
    """

    def __init__(self, engine, parent_wallets=None):
        self._engine = engine
        self.parent = parent_wallets

    def _own_trades(self, open_only=False):
        engine = self._engine
        want_short = bool(getattr(engine, "_is_short", False))
        try:
            trades = list(Trade.get_trades_proxy())
        except Exception:
            return []
        result = []
        for t in trades or []:
            if bool(getattr(t, "is_short", False)) != want_short:
                continue
            if open_only and not bool(getattr(t, "is_open", True)):
                continue
            result.append(t)
        return result

    def _leg_wallet_total(self) -> float:
        """腿钱包总额 = dry_run_wallet + 本腿已实现盈亏（分格口径）。"""
        engine = self._engine
        try:
            total = float((engine.config or {}).get("dry_run_wallet", 0) or 0)
        except (TypeError, ValueError):
            total = 0.0
        # 回测下走引擎增量累计（已平仓游标 + 持仓实时），避免每次全量遍历；
        # 引擎方法不可用/异常时回退原全量遍历，口径不变。
        try:
            pnl = engine._total_grid_realized_profit()
        except Exception:
            pnl = 0.0
            for t in self._own_trades():
                try:
                    pnl += engine._get_float(t, "grid_realized_profit", 0.0)
                except Exception:
                    pass
        return total + pnl

    def _leg_used_margin(self) -> float:
        engine = self._engine
        used = 0.0
        for t in self._own_trades(open_only=True):
            try:
                used += engine._trade_margin_usdt(t)
            except Exception:
                pass
        return used

    def get_total(self, currency="USDT"):
        if str(currency).upper() != "USDT":
            return 0.0
        return self._leg_wallet_total()

    def get_free(self, currency="USDT"):
        if str(currency).upper() != "USDT":
            return 0.0
        leg_free = self._leg_wallet_total() - self._leg_used_margin()
        parent = self.parent
        if parent is None:
            return max(0.0, leg_free)
        try:
            parent_free = parent.get_free(currency)
            if parent_free is None:
                return max(0.0, leg_free)
            return max(0.0, min(float(parent_free), leg_free))
        except Exception:
            return max(0.0, leg_free)


class HedgeGridBacktest(GridBotBase):
    can_short = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._hedge_legs = {}
        self._hedge_legs_ready = False
        self._legs_identical = False
        # 对冲两腿共享动态区间（回测内存版，等价实盘 hedge_pair_bounds KV）
        self._hedge_shared_bounds = {}

        custom = (self.config or {}).get("custom_params", {}) or {}
        combo = custom.get("hedge_combo") or {}
        try:
            self._combo_target = float(combo.get("target_profit") or 0.0)
        except (TypeError, ValueError):
            self._combo_target = 0.0
        self._combo_report_path = combo.get("report_path") or ""
        self._combo_group_name = combo.get("group_name") or ""
        try:
            self._max_pairs = max(1, int(combo.get("max_pairs") or 1))
        except (TypeError, ValueError):
            self._max_pairs = 1

        # 单币对冲止盈（per-pair）
        self._pair_tp_enabled = bool(combo.get("pair_tp_enabled", False))
        self._pair_tp_mode = str(combo.get("pair_tp_mode") or "ratio").lower()
        self._pair_tp_ratio = self._safe_float(combo.get("pair_tp_ratio"))
        self._pair_tp_amount = self._safe_float(combo.get("pair_tp_amount"))
        self._pair_tp_switch = bool(
            combo.get("tp_switch", combo.get("pair_tp_switch", False))
        )

        # 对冲组合止盈（per-portfolio；兼容旧 target_profit 作为金额目标）
        legacy_target = self._combo_target
        self._portfolio_tp_enabled = bool(
            combo.get("portfolio_tp_enabled", legacy_target > 0)
        )
        if self._portfolio_tp_enabled:
            if legacy_target > 0 and not combo.get("portfolio_tp_enabled"):
                self._portfolio_tp_mode = "amount"
                self._portfolio_tp_amount = legacy_target
            else:
                self._portfolio_tp_mode = str(
                    combo.get("portfolio_tp_mode") or "amount"
                ).lower()
                self._portfolio_tp_amount = self._safe_float(
                    combo.get("portfolio_tp_amount")
                )
            self._portfolio_tp_ratio = self._safe_float(combo.get("portfolio_tp_ratio"))
        else:
            self._portfolio_tp_mode = "amount"
            self._portfolio_tp_amount = 0.0
            self._portfolio_tp_ratio = 0.0
        self._portfolio_tp_switch = bool(
            combo.get(
                "tp_switch",
                combo.get(
                    "portfolio_tp_switch",
                    combo.get("switch_enabled", legacy_target > 0),
                ),
            )
        )
        self._combo_close_enabled = bool(
            self._portfolio_tp_enabled
            or self._pair_tp_enabled
            or combo.get("combo_close_enabled", legacy_target > 0)
        )
        self._combo_switch_enabled = bool(
            self._portfolio_tp_switch or self._pair_tp_switch
        )
        grid_fallback = self._first_leg_grid()

        def _combo_or_grid(key, default):
            if key in combo and combo.get(key) is not None:
                return combo.get(key)
            return grid_fallback.get(key, default)

        self._naked_leg_max_minutes = self._safe_float(
            _combo_or_grid("hedge_naked_leg_max_minutes", 0.0)
        )
        self._require_paired_entry = True
        self._naked_remove_on_timeout = True
        self._net_exposure_band = self._safe_float(
            _combo_or_grid("hedge_net_exposure_band", 0.0)
        )
        self._portfolio_sl_enabled = bool(
            _combo_or_grid("hedge_portfolio_sl_enabled", False)
        )
        self._portfolio_sl_mode = str(
            _combo_or_grid("hedge_portfolio_sl_mode", "ratio") or "ratio"
        ).lower()
        self._portfolio_sl_ratio = self._safe_float(
            _combo_or_grid("hedge_portfolio_sl_ratio", 0.0)
        )
        self._portfolio_sl_amount = self._safe_float(
            _combo_or_grid("hedge_portfolio_sl_amount", 0.0)
        )

        # 状态机：IDLE -> FLUSH(强平中) -> 已重置基线
        self._portfolio_baseline = 0.0
        self._portfolio_force_exit = False
        self._portfolio_exit_kind = "tp"
        self._combo_baseline = 0.0  # 兼容旧字段
        self._combo_force_exit = False  # 兼容旧字段
        self._pair_force_exit = set()
        self._pair_pending_events = {}
        self._pair_baseline = {}
        self._pair_closed_profit = {}
        self._pair_naked_since = {}
        self._pair_exit_reason = {}
        self._combo_active_pair = None
        self._combo_events = []
        self._last_rate = {}
        # 回测按 K 线桶缓存的持仓聚合（order_filled 时清空失效）
        self._open_pair_set_cache = {}
        self._pair_exposure_cache = {}
        # 已平仓盈亏增量累计（LocalTrade.bt_trades 只在平仓时追加，避免每根K线全量遍历）
        self._combo_closed_profit = 0.0
        self._combo_closed_idx = 0

    def _first_leg_grid(self) -> dict:
        custom = (self.config or {}).get("custom_params", {}) or {}
        legs = custom.get("hedge_legs") or []
        if legs:
            leg_custom = legs[0].get("custom_params") or {}
            cfg = leg_custom.get("config") if isinstance(leg_custom.get("config"), dict) else {}
            grid = cfg.get("grid") if isinstance(cfg.get("grid"), dict) else leg_custom.get("grid")
            if isinstance(grid, dict):
                return grid
        return {}

    @staticmethod
    def _safe_float(value):
        try:
            return float(value or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def _total_wallet(self) -> float:
        try:
            return float((self.config or {}).get("dry_run_wallet", 0.0) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def _pair_budget(self) -> float:
        return self._total_wallet() / max(1, self._max_pairs)

    def _portfolio_budget(self) -> float:
        return self._total_wallet()

    # ============================================================
    # 腿引擎管理
    # ============================================================
    def _ensure_legs(self):
        if self._hedge_legs_ready:
            dp = getattr(self, "dp", None)
            wallets = getattr(self, "wallets", None)
            for engine in self._hedge_legs.values():
                if getattr(engine, "dp", None) is not dp:
                    engine.dp = dp
                leg_wallets = getattr(engine, "wallets", None)
                if isinstance(leg_wallets, _HedgeLegWallets):
                    leg_wallets.parent = wallets
            return
        custom = (self.config or {}).get("custom_params", {}) or {}
        legs_cfg = custom.get("hedge_legs") or []
        leg_params = [
            json.dumps(leg.get("custom_params") or {}, sort_keys=True, default=str)
            for leg in legs_cfg
        ]
        self._legs_identical = len(set(leg_params)) <= 1

        for leg in legs_cfg:
            side = str(leg.get("side") or "").lower()
            if side not in ("long", "short") or side in self._hedge_legs:
                continue
            cls = GridBotShort if side == "short" else GridBotLong
            leg_config = copy.deepcopy(self.config)
            leg_config.setdefault("runmode", "backtest")
            leg_config["custom_params"] = copy.deepcopy(leg.get("custom_params") or {})
            # 按腿保留顶层参数（stake_amount/leverage/max_open_trades 等），
            # 不再让两条腿都继承合并后的顶层配置。
            overrides = leg.get("config") or leg.get("top_level") or {}
            if isinstance(overrides, dict):
                for _key, _value in overrides.items():
                    leg_config[_key] = copy.deepcopy(_value)
                if "max_open_trades" not in overrides:
                    leg_config["max_open_trades"] = max(1, self._max_pairs)
            else:
                leg_config["max_open_trades"] = max(1, self._max_pairs)
            engine = cls(config=leg_config)
            engine.dp = getattr(self, "dp", None)
            engine.wallets = _HedgeLegWallets(engine, getattr(self, "wallets", None))
            # 多对模式：入场由组白名单/固定交易对集合约束，不再钉住单一 active_pair
            engine._historical_active_pair = None
            # 历史白名单演化时用两腿并集持仓对钉住，避免单腿视角导致白名单/持仓对膨胀
            engine._historical_open_pairs_override = self._combo_open_pair_set
            engine._hedge_shared_bounds = self._hedge_shared_bounds
            self._hedge_legs[side] = engine
        if "long" not in self._hedge_legs:
            raise RuntimeError("HedgeGridBacktest 缺少 long 腿配置")
        if "short" not in self._hedge_legs:
            raise RuntimeError("HedgeGridBacktest 缺少 short 腿配置")
        self._hedge_legs_ready = True
        logger.info(
            f"[HedgeGrid] 腿引擎就绪 | legs={sorted(self._hedge_legs)} "
            f"identical_params={self._legs_identical} max_pairs={self._max_pairs} "
            f"pair_tp={self._pair_tp_enabled} portfolio_tp={self._portfolio_tp_enabled}"
        )

    def _leg_for_side(self, side) -> GridBotBase:
        self._ensure_legs()
        key = "short" if str(side).lower() == "short" else "long"
        return self._hedge_legs[key]

    def _leg_for_trade(self, trade) -> GridBotBase:
        return self._leg_for_side("short" if getattr(trade, "is_short", False) else "long")

    # ============================================================
    # 权益聚合（对齐实盘 HedgeRiskService：本轮增量 + per-pair / portfolio）
    # ============================================================
    def _scan_closed_trades(self):
        """增量累计已平仓盈亏，按交易对分别记账。"""
        try:
            closed_trades = LocalTrade.bt_trades
        except Exception:
            closed_trades = []
        idx = self._combo_closed_idx
        while idx < len(closed_trades):
            trade = closed_trades[idx]
            idx += 1
            try:
                pair = str(getattr(trade, "pair", "") or "")
                realized = getattr(trade, "realized_profit", 0.0) or 0.0
                if not realized:
                    realized = getattr(trade, "close_profit_abs", 0.0) or 0.0
                if pair:
                    self._pair_closed_profit[pair] = (
                        self._pair_closed_profit.get(pair, 0.0) + float(realized or 0.0)
                    )
                    self._combo_closed_profit += float(realized or 0.0)
            except Exception:
                continue
        self._combo_closed_idx = idx

    def _hedge_accounting(self, current_time=None):
        """返回 (equity_by_pair, open_pairs, open_counts, open_sides, exposure)。

        equity_by_pair = 该对已平仓累计已实现 + 该对持仓 total_profit（浮盈+持仓已实现），
        open_sides = {'long': set, 'short': set} 用于强制配对判定；
        exposure[pair] = {long, short, ratio, dominant} 用于净敞口带门禁。
        """
        self._scan_closed_trades()
        open_map = {}
        open_counts = {}
        open_sides = {"long": set(), "short": set()}
        exposure = {}
        open_trades = self._open_trades_cached(current_time)
        for trade in open_trades or []:
            try:
                pair = str(getattr(trade, "pair", "") or "")
                if not pair:
                    continue
                side = "short" if getattr(trade, "is_short", False) else "long"
                open_counts[pair] = open_counts.get(pair, 0) + 1
                open_sides[side].add(pair)
                rate = self._last_rate.get(pair) or getattr(trade, "open_rate", 0.0) or 0.0
                value = trade.calculate_profit(rate).total_profit if rate else 0.0
                open_map[pair] = open_map.get(pair, 0.0) + float(value or 0.0)
                try:
                    stake = abs(float(getattr(trade, "stake_amount", 0.0) or 0.0))
                except (TypeError, ValueError):
                    stake = 0.0
                entry = exposure.setdefault(pair, {"long": 0.0, "short": 0.0})
                entry[side] += stake
            except Exception:
                continue
        for entry in exposure.values():
            lv, sv = entry["long"], entry["short"]
            mx = max(lv, sv)
            entry["ratio"] = abs(lv - sv) / mx if mx > 0 else 0.0
            entry["dominant"] = "long" if lv > sv else ("short" if sv > lv else "")
        pairs = set(self._pair_closed_profit) | set(open_map) | set(self._pair_baseline)
        equity_map = {
            pair: self._pair_closed_profit.get(pair, 0.0) + open_map.get(pair, 0.0)
            for pair in pairs
        }
        return equity_map, set(open_counts.keys()), open_counts, open_sides, exposure

    def _combo_equity(self) -> float:
        """兼容旧接口：组合总权益（所有交易对合计）。"""
        equity_map, _, _, _, _ = self._hedge_accounting()
        return sum(equity_map.values())

    def _combo_open_pair_set(self, current_time=None) -> set:
        bucket = self._bt_candle_bucket(current_time)
        cache = getattr(self, "_open_pair_set_cache", None)
        if cache is None:
            cache = self._open_pair_set_cache = {}
        if bucket is not None and bucket in cache:
            return set(cache[bucket])
        try:
            pairs = {
                str(t.pair)
                for t in self._open_trades_cached(current_time)
                if getattr(t, "pair", None)
            }
        except Exception:
            pairs = set()
        if bucket is not None:
            cache.clear()
            cache[bucket] = pairs
        return set(pairs)

    def _pair_exposure_state(self, pair: str, current_time=None) -> tuple[bool, bool, float, str]:
        """当前交易对多空腿是否在仓、净敞口比与超重侧（用于加仓门禁/配对判定）。"""
        bucket = self._bt_candle_bucket(current_time)
        cache = getattr(self, "_pair_exposure_cache", None)
        if cache is None:
            cache = self._pair_exposure_cache = {}
        key = (bucket, str(pair))
        if bucket is not None and key in cache:
            return cache[key]
        has_long = False
        has_short = False
        long_notional = 0.0
        short_notional = 0.0
        for trade in self._combo_open_trades(current_time) or []:
            if str(getattr(trade, "pair", "") or "") != str(pair):
                continue
            side = "short" if getattr(trade, "is_short", False) else "long"
            try:
                stake = abs(float(getattr(trade, "stake_amount", 0.0) or 0.0))
            except (TypeError, ValueError):
                stake = 0.0
            if side == "long":
                has_long = True
                long_notional += stake
            else:
                has_short = True
                short_notional += stake
        mx = max(long_notional, short_notional)
        ratio = abs(long_notional - short_notional) / mx if mx > 0 else 0.0
        dominant = (
            "long" if long_notional > short_notional
            else ("short" if short_notional > long_notional else "")
        )
        result = (has_long, has_short, ratio, dominant)
        if bucket is not None:
            if cache and next(iter(cache))[0] != bucket:
                cache.clear()
            cache[key] = result
        return result

    def _combo_open_trades(self, current_time=None):
        return self._open_trades_cached(current_time)

    def _combo_long_engine(self):
        self._ensure_legs()
        return self._hedge_legs["long"]

    def _combo_current_whitelist(self):
        engine = self._combo_long_engine()
        wl = getattr(engine, "_historical_universe_whitelist", None)
        return wl if isinstance(wl, (set, list)) else set()

    def _combo_ranked_pairs(self):
        engine = self._combo_long_engine()
        ranked = getattr(engine, "_historical_universe_ranked", None)
        return list(ranked) if isinstance(ranked, list) else []

    def _mirror_long_universe_to_short(self):
        self._ensure_legs()
        long_engine = self._hedge_legs["long"]
        short_engine = self._hedge_legs["short"]
        for attr in (
            "_historical_universe_whitelist",
            "_historical_universe_ranked",
            "_historical_universe_last_scan",
            "_historical_universe_pending_at",
            "_historical_snapshot_cache",
            "_historical_universe_scores",
        ):
            if hasattr(long_engine, attr):
                setattr(short_engine, attr, getattr(long_engine, attr))

    def _combo_active_candidate_from_snapshot(self):
        ranked = self._combo_ranked_pairs()
        if ranked:
            return str(ranked[0])
        whitelist = self._combo_current_whitelist()
        if whitelist:
            return str(sorted(whitelist)[0])
        return None

    def _combo_fixed_pairs_from_config(self):
        exchange = (self.config or {}).get("exchange") or {}
        whitelist = exchange.get("pair_whitelist") if isinstance(exchange, dict) else []
        pairs = []
        for item in whitelist or []:
            name = item.get("name") if isinstance(item, dict) else item
            if name:
                pairs.append(str(name))
        return pairs

    def _combo_fixed_pair_from_config(self):
        pairs = self._combo_fixed_pairs_from_config()
        return pairs[0] if pairs else None

    def _pair_allowed(self, pair) -> bool:
        """多对入场约束：白名单（或固定交易对集合）内均允许，不再钉住单对。"""
        whitelist = self._combo_current_whitelist()
        if whitelist:
            return str(pair) in {str(p) for p in whitelist}
        fixed = set(self._combo_fixed_pairs_from_config())
        return not fixed or str(pair) in fixed

    def _refresh_universe(self, current_time, closed_pairs=None):
        """立即刷新一帧历史扫描快照（持仓钉住、closed_pairs 被替换/移除）。"""
        self._ensure_legs()
        long_engine = self._hedge_legs["long"]
        try:
            if long_engine._historical_scanner_enabled():
                try:
                    ts = pd.Timestamp(current_time)
                    if ts.tzinfo is None:
                        ts = ts.tz_localize("UTC")
                    else:
                        ts = ts.tz_convert("UTC")
                    long_engine._historical_universe_pending_at = ts
                    long_engine._historical_universe_last_scan = None
                    long_engine._historical_universe_pending_closed = set(closed_pairs or set())
                except Exception:
                    pass
                with long_engine._prof("hist_universe"):
                    long_engine._update_historical_universe(current_time)
        except Exception as exc:
            logger.warning(f"[HedgeGrid] 刷新历史扫描快照失败: {exc}")
        self._mirror_long_universe_to_short()
        candidate = self._combo_active_candidate_from_snapshot()
        if candidate:
            self._combo_active_pair = candidate
        return candidate

    def _combo_write_report(self):
        if not self._combo_report_path:
            return
        pair_events = [e for e in self._combo_events if e.get("level") == "pair"]
        portfolio_events = [e for e in self._combo_events if e.get("level") == "portfolio"]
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
        payload = {
            "target_profit": self._combo_target,
            "group_name": self._combo_group_name,
            "baseline": round(self._portfolio_baseline, 4),
            "trigger_count": len(self._combo_events),
            "pair_trigger_count": len(pair_tp_events),
            "naked_timeout_count": len(naked_events),
            "portfolio_trigger_count": len(portfolio_tp_events),
            "portfolio_sl_count": len(portfolio_sl_events),
            "events": self._combo_events,
            "combo_close_enabled": self._combo_close_enabled,
            "switch_enabled": self._combo_switch_enabled,
            "max_pairs": self._max_pairs,
            "pair_tp_enabled": self._pair_tp_enabled,
            "pair_tp_mode": self._pair_tp_mode,
            "pair_tp_ratio": self._pair_tp_ratio,
            "pair_tp_amount": self._pair_tp_amount,
            "tp_switch": self._pair_tp_switch,
            "pair_tp_switch": self._pair_tp_switch,
            "portfolio_tp_enabled": self._portfolio_tp_enabled,
            "portfolio_tp_mode": self._portfolio_tp_mode,
            "portfolio_tp_ratio": self._portfolio_tp_ratio,
            "portfolio_tp_amount": self._portfolio_tp_amount,
            "portfolio_tp_switch": self._portfolio_tp_switch,
            "portfolio_sl_enabled": self._portfolio_sl_enabled,
            "portfolio_sl_mode": self._portfolio_sl_mode,
            "portfolio_sl_ratio": self._portfolio_sl_ratio,
            "portfolio_sl_amount": self._portfolio_sl_amount,
            "naked_leg_max_minutes": self._naked_leg_max_minutes,
            "require_paired_entry": self._require_paired_entry,
            "naked_remove_on_timeout": self._naked_remove_on_timeout,
            "net_exposure_band": self._net_exposure_band,
            "live_semantics": [
                "回测与实盘对齐：本轮增量口径（当前累计权益-本轮基线），触发后重置基线可循环触发；",
                "强制配对：单币对冲止盈仅在双腿同时持仓时触发；单腿状态禁止加仓，裸腿超时强制平仓；",
                "两级止盈+兜底：单币对冲止盈(per-pair)、对冲组合止盈(portfolio)与组合止损(portfolio_sl)；",
                "多对并行：白名单由历史对冲评分表 evolve_whitelist 演化，两腿并集持仓钉住、空位替换，并集上限=max_pairs；",
                "回测强平以 custom_exit 市价单近似，实盘为真实市价单；",
                "回测换币使用历史扫描快照排名，实盘为热更新白名单（软轮换，失败回退重启）。",
            ],
        }
        try:
            path = Path(self._combo_report_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(payload, ensure_ascii=False, default=str), encoding="utf-8"
            )
        except Exception as exc:
            logger.warning(f"[HedgeGrid] combo 报告写入失败: {exc}")

    def _reset_all_baselines(self, equity_map):
        self._portfolio_baseline = sum(equity_map.values())
        self._combo_baseline = self._portfolio_baseline
        for pair in set(self._pair_baseline) | set(self._pair_closed_profit):
            self._pair_baseline[pair] = self._pair_closed_profit.get(pair, 0.0)

    def _pair_round_profit(self, pair, equity_map):
        if pair not in self._pair_baseline:
            self._pair_baseline[pair] = self._pair_closed_profit.get(pair, 0.0)
        return pure_hedge_pair_round_profit(
            equity_map.get(pair, 0.0), self._pair_baseline[pair]
        )

    def _event_timestamp(self, current_time):
        return (
            int(current_time.timestamp() * 1000)
            if hasattr(current_time, "timestamp")
            else int(current_time)
        )

    def _trigger_pair_tp(self, pair, current_time, equity_map, open_counts, round_profit):
        open_count = open_counts.get(pair, 0)
        event = {
            "index": len(self._combo_events) + 1,
            "level": "pair",
            "subtype": "take_profit",
            "pair": pair,
            "timestamp": self._event_timestamp(current_time),
            "time": str(current_time),
            "round_profit": round(round_profit, 4),
            "equity": round(equity_map.get(pair, 0.0), 4),
            "target": (
                self._pair_tp_ratio if self._pair_tp_mode == "ratio"
                else self._pair_tp_amount
            ),
            "mode": self._pair_tp_mode,
            "both_flat": open_count == 0,
            "force_close_count": open_count,
            "switch_enabled": self._pair_tp_switch,
            "simulated": True,
        }
        self._combo_events.append(event)
        if open_count > 0:
            self._pair_force_exit.add(pair)
            self._pair_pending_events[pair] = event
            self._pair_exit_reason[pair] = "hedge_pair_tp"
            logger.warning(
                f"[HedgeGrid] 🎯 单币对冲止盈触发 | pair={pair} "
                f"本轮利润={round_profit:.2f} 强平 {open_count} 笔"
            )
        else:
            self._pair_baseline[pair] = self._pair_closed_profit.get(pair, 0.0)
            switch_pair = (
                self._refresh_universe(current_time, closed_pairs={pair})
                if self._pair_tp_switch else None
            )
            event.update({
                "flat_at": str(current_time),
                "flat_equity": round(equity_map.get(pair, 0.0), 4),
                "both_flat": True,
                "switch_pair": switch_pair,
            })
        self._combo_write_report()

    def _trigger_naked_timeout(self, pair, current_time, equity_map, open_counts):
        """裸腿超时：单腿持仓超过 hedge_naked_leg_max_minutes 强制平仓（不换币）。"""
        # 立即清除裸腿计时，避免平仓后重开被旧时间戳再次判超时
        self._pair_naked_since.pop(pair, None)
        open_count = open_counts.get(pair, 0)
        event = {
            "index": len(self._combo_events) + 1,
            "level": "pair",
            "subtype": "naked_timeout",
            "pair": pair,
            "timestamp": self._event_timestamp(current_time),
            "time": str(current_time),
            "round_profit": 0.0,
            "equity": round(equity_map.get(pair, 0.0), 4),
            "target": self._naked_leg_max_minutes,
            "mode": "naked_timeout",
            "both_flat": open_count == 0,
            "force_close_count": open_count,
            "switch_enabled": False,
            "simulated": True,
        }
        self._combo_events.append(event)
        if open_count > 0:
            self._pair_force_exit.add(pair)
            self._pair_pending_events[pair] = event
            self._pair_exit_reason[pair] = "hedge_naked_timeout"
            logger.warning(
                f"[HedgeGrid] 🛡 裸腿超时强平 | pair={pair} "
                f"timeout={self._naked_leg_max_minutes:.0f}min 强平 {open_count} 笔"
            )
        else:
            self._pair_baseline[pair] = self._pair_closed_profit.get(pair, 0.0)
            event.update({
                "flat_at": str(current_time),
                "flat_equity": round(equity_map.get(pair, 0.0), 4),
                "both_flat": True,
            })
        self._combo_write_report()

    def _finalize_pair_exit(self, pair, current_time, equity_map):
        self._pair_naked_since.pop(pair, None)
        self._pair_baseline[pair] = self._pair_closed_profit.get(pair, 0.0)
        event = self._pair_pending_events.pop(pair, None)
        reason = self._pair_exit_reason.pop(pair, "hedge_pair_tp")
        do_switch = bool(self._pair_tp_switch) and reason == "hedge_pair_tp"
        remove_on_naked = (
            reason == "hedge_naked_timeout"
            and self._naked_remove_on_timeout
            and bool(self._combo_current_whitelist())
        )
        switch_pair = None
        if do_switch or remove_on_naked:
            switch_pair = self._refresh_universe(current_time, closed_pairs={pair})
        if event is not None:
            event.update({
                "flat_at": str(current_time),
                "flat_equity": round(equity_map.get(pair, 0.0), 4),
                "both_flat": True,
                "reason": reason,
                "switch_pair": switch_pair,
                "simulated": True,
            })
        logger.info(
            f"[HedgeGrid] 单对强平平仓完成 | pair={pair} reason={reason} "
            f"换币={'开启' if do_switch else '关闭'} "
            f"裸腿换出={'是' if remove_on_naked else '否'} -> {switch_pair}"
        )
        self._combo_write_report()

    def _portfolio_event_base(self, current_time, equity_map, open_pairs,
                              open_counts, round_profit, *, subtype, mode,
                              target, switch_enabled):
        open_trades = self._combo_open_trades(current_time)
        per_leg = {}
        for trade in open_trades or []:
            side = "short" if getattr(trade, "is_short", False) else "long"
            per_leg.setdefault(side, []).append(trade.pair)
        return {
            "index": len(self._combo_events) + 1,
            "level": "portfolio",
            "subtype": subtype,
            "timestamp": self._event_timestamp(current_time),
            "time": str(current_time),
            "round_profit": round(round_profit, 4),
            "equity": round(sum(equity_map.values()), 4),
            "target_profit": target,
            "mode": mode,
            "both_flat": not open_pairs,
            "force_close_count": sum(open_counts.values()),
            "legs": {
                side: {
                    "flat": side not in per_leg,
                    "open_count": len(pairs),
                    "open_pairs": pairs,
                    "current_pair": pairs[0] if pairs else None,
                }
                for side, pairs in (
                    ("long", per_leg.get("long", [])),
                    ("short", per_leg.get("short", [])),
                )
            },
            "round_pairs": {
                "long": sorted(set(per_leg.get("long", []))),
                "short": sorted(set(per_leg.get("short", []))),
            },
            "switch_enabled": switch_enabled,
            "simulated": True,
        }

    def _trigger_portfolio_tp(self, current_time, equity_map, open_pairs,
                              open_counts, round_profit):
        event = self._portfolio_event_base(
            current_time, equity_map, open_pairs, open_counts, round_profit,
            subtype="take_profit", mode=self._portfolio_tp_mode,
            target=(self._portfolio_tp_amount
                    if self._portfolio_tp_mode != "ratio"
                    else self._portfolio_tp_ratio),
            switch_enabled=self._portfolio_tp_switch,
        )
        self._combo_events.append(event)
        if open_pairs:
            self._portfolio_force_exit = True
            self._portfolio_exit_kind = "tp"
            self._combo_force_exit = True
            # 组合级平仓优先：清空进行中的单对强平标记
            self._pair_force_exit.clear()
            self._pair_pending_events.clear()
            self._pair_exit_reason.clear()
            logger.warning(
                f"[HedgeGrid] 🎯 对冲组合止盈触发 | 本轮利润={round_profit:.2f} "
                f"强平 {sum(open_counts.values())} 笔"
            )
        else:
            self._reset_all_baselines(equity_map)
            switch_pair = (
                self._refresh_universe(current_time, closed_pairs=set())
                if self._portfolio_tp_switch else None
            )
            event.update({
                "flat_at": str(current_time),
                "flat_equity": round(sum(equity_map.values()), 4),
                "both_flat": True,
                "switch_pair": switch_pair,
            })
        self._combo_write_report()

    def _trigger_portfolio_sl(self, current_time, equity_map, open_pairs,
                              open_counts, round_profit):
        event = self._portfolio_event_base(
            current_time, equity_map, open_pairs, open_counts, round_profit,
            subtype="stop_loss", mode=self._portfolio_sl_mode,
            target=(self._portfolio_sl_amount
                    if self._portfolio_sl_mode != "ratio"
                    else self._portfolio_sl_ratio),
            switch_enabled=False,
        )
        self._combo_events.append(event)
        if open_pairs:
            self._portfolio_force_exit = True
            self._portfolio_exit_kind = "sl"
            self._combo_force_exit = True
            self._pair_force_exit.clear()
            self._pair_pending_events.clear()
            self._pair_exit_reason.clear()
            logger.warning(
                f"[HedgeGrid] 🛡 对冲组合止损触发 | 本轮利润={round_profit:.2f} "
                f"强平 {sum(open_counts.values())} 笔"
            )
        else:
            self._reset_all_baselines(equity_map)
            event.update({
                "flat_at": str(current_time),
                "flat_equity": round(sum(equity_map.values()), 4),
                "both_flat": True,
            })
        self._combo_write_report()

    def _finalize_portfolio_exit(self, current_time, equity_map):
        self._reset_all_baselines(equity_map)
        kind = self._portfolio_exit_kind
        do_switch = kind == "tp" and self._portfolio_tp_switch
        switch_pair = None
        if do_switch:
            switch_pair = self._refresh_universe(current_time, closed_pairs=set())
        reason = "hedge_portfolio_tp" if kind == "tp" else "hedge_portfolio_sl"
        if self._combo_events:
            self._combo_events[-1].update({
                "flat_at": str(current_time),
                "flat_equity": round(sum(equity_map.values()), 4),
                "both_flat": True,
                "reason": reason,
                "switch_pair": switch_pair,
                "simulated": True,
            })
        self._portfolio_force_exit = False
        self._portfolio_exit_kind = "tp"
        self._combo_force_exit = False
        self._pair_force_exit.clear()
        self._pair_pending_events.clear()
        self._pair_exit_reason.clear()
        logger.info(
            f"[HedgeGrid] 对冲组合{'止盈' if kind == 'tp' else '止损'}平仓完成 | "
            f"组合权益={sum(equity_map.values()):.2f} "
            f"换币={'开启' if do_switch else '关闭'} -> {switch_pair}"
        )
        self._combo_write_report()

    def _portfolio_sl_hit(self, round_profit: float) -> bool:
        if not self._portfolio_sl_enabled:
            return False
        threshold = (
            self._portfolio_sl_ratio if self._portfolio_sl_mode == "ratio"
            else self._portfolio_sl_amount
        )
        return pure_hedge_portfolio_sl_hit(
            self._portfolio_sl_mode, threshold, round_profit, self._portfolio_budget()
        )

    def _combo_tick(self, current_time):
        """每根主K线检查止盈/止损/裸腿/配对状态机（portfolio 优先于 per-pair）。"""
        if not (
            self._portfolio_tp_enabled
            or self._pair_tp_enabled
            or self._combo_target > 0
            or self._portfolio_sl_enabled
            or self._naked_leg_max_minutes > 0
        ):
            return
        self._ensure_legs()
        equity_map, open_pairs, open_counts, open_sides, _exposure = self._hedge_accounting(current_time)

        # 0) 组合强平确认
        if self._portfolio_force_exit:
            if not open_pairs:
                self._finalize_portfolio_exit(current_time, equity_map)
            return

        # 1) 单对强平确认（可能多对并发）
        finalized_any = False
        if self._pair_force_exit:
            for pair in list(self._pair_force_exit):
                if pair not in open_pairs:
                    self._finalize_pair_exit(pair, current_time, equity_map)
                    self._pair_force_exit.discard(pair)
                    finalized_any = True
        if finalized_any:
            # 本根刚完成单对平仓：先清理已平仓交易对的裸腿计时，避免下一根重开误判超时
            for pair in list(self._pair_naked_since):
                if pair not in open_pairs:
                    self._pair_naked_since.pop(pair, None)
            # 下一根再评估，避免使用过期 open_pairs
            return

        # 自然平仓 / 已平仓交易对：重置该对基线
        for pair in list(self._pair_baseline):
            if pair not in open_pairs and pair not in self._pair_force_exit:
                self._pair_baseline[pair] = self._pair_closed_profit.get(pair, 0.0)

        total_equity = sum(equity_map.values())
        portfolio_round = pure_hedge_pair_round_profit(
            total_equity, self._portfolio_baseline
        )

        # 2) 组合止损优先（尾部兜底）
        if self._portfolio_sl_hit(portfolio_round):
            self._trigger_portfolio_sl(
                current_time, equity_map, open_pairs, open_counts, portfolio_round
            )
            return

        # 3) 组合止盈
        if self._portfolio_tp_enabled and pure_hedge_threshold_hit(
            self._portfolio_tp_mode,
            self._portfolio_tp_ratio if self._portfolio_tp_mode == "ratio"
            else self._portfolio_tp_amount,
            portfolio_round,
            self._portfolio_budget(),
        ):
            self._trigger_portfolio_tp(
                current_time, equity_map, open_pairs, open_counts, portfolio_round
            )
            return

        # 4) 裸腿状态维护 + 超时平仓（强制配对）
        now_sec = self._event_timestamp(current_time) / 1000.0
        for pair in sorted(open_pairs):
            if pair in self._pair_force_exit:
                continue
            paired = pair in open_sides["long"] and pair in open_sides["short"]
            if paired:
                self._pair_naked_since.pop(pair, None)
                continue
            since = self._pair_naked_since.get(pair)
            if since is None:
                self._pair_naked_since[pair] = now_sec
                continue
            if (
                self._naked_leg_max_minutes > 0
                and (now_sec - since) >= self._naked_leg_max_minutes * 60.0
            ):
                self._trigger_naked_timeout(pair, current_time, equity_map, open_counts)
                return
        for pair in list(self._pair_naked_since):
            if pair not in open_pairs:
                self._pair_naked_since.pop(pair, None)

        # 5) 单币对冲止盈：仅双腿同时在仓时触发（每根最多触发一个）
        if self._pair_tp_enabled:
            pair_budget = self._pair_budget()
            pair_threshold = (
                self._pair_tp_ratio if self._pair_tp_mode == "ratio"
                else self._pair_tp_amount
            )
            for pair in sorted(open_pairs):
                if pair in self._pair_force_exit:
                    continue
                if not (pair in open_sides["long"] and pair in open_sides["short"]):
                    continue
                round_profit = self._pair_round_profit(pair, equity_map)
                if pure_hedge_threshold_hit(
                    self._pair_tp_mode, pair_threshold, round_profit, pair_budget
                ):
                    self._trigger_pair_tp(
                        pair, current_time, equity_map, open_counts, round_profit
                    )
                    break

    # ============================================================
    # freqtrade 回调：初始化与委托
    # ============================================================
    def bot_start(self, **kwargs) -> None:
        self._ensure_legs()
        for engine in self._hedge_legs.values():
            try:
                engine.bot_start(**kwargs)
            except Exception as exc:
                logger.warning(f"[HedgeGrid] 腿引擎 bot_start 异常: {exc}")
        self._combo_write_report()

    def bot_loop_start(self, current_time, **kwargs) -> None:
        self._ensure_legs()
        # 只驱动 long 引擎刷新历史白名单（hedge 排名方向中性，两腿结果一致），
        # 再把状态镜像给 short 引擎，避免重复计算。
        long_engine = self._hedge_legs["long"]
        try:
            long_engine.bot_loop_start(current_time=current_time, **kwargs)
        except Exception as exc:
            logger.warning(f"[HedgeGrid] long 引擎 bot_loop_start 异常: {exc}")
        self._mirror_long_universe_to_short()
        # 多对模式：入场由组白名单/固定交易对集合约束，不再钉住单一 active_pair。
        # 仅保留 _combo_active_pair 作为报告兼容字段（快照首位）。
        if self._combo_active_pair is None:
            if self._combo_switch_enabled or self._combo_target > 0:
                self._combo_active_pair = self._combo_active_candidate_from_snapshot()
            else:
                self._combo_active_pair = self._combo_fixed_pair_from_config()
        self._combo_tick(current_time)

    def informative_pairs(self):
        self._ensure_legs()
        pairs = []
        for engine in self._hedge_legs.values():
            try:
                pairs.extend(engine.informative_pairs() or [])
            except Exception:
                continue
        return list(dict.fromkeys(pairs))

    def populate_indicators(self, dataframe, metadata):
        self._ensure_legs()
        long_engine = self._hedge_legs["long"]
        try:
            dataframe = long_engine.populate_indicators(dataframe, metadata)
        except Exception as exc:
            logger.warning(f"[HedgeGrid] long populate_indicators 异常: {exc}")
        if not self._legs_identical:
            short_engine = self._hedge_legs["short"]
            try:
                dataframe = short_engine.populate_indicators(dataframe, metadata)
            except Exception as exc:
                logger.warning(f"[HedgeGrid] short populate_indicators 异常: {exc}")
        return dataframe

    def populate_entry_trend(self, dataframe, metadata):
        self._ensure_legs()
        long_engine = self._hedge_legs["long"]
        short_engine = self._hedge_legs["short"]
        # 双腿信号帧须隔离写入：浅拷贝后对信号/派生列做列级独立复制，其余列共享只读引用。
        # 两条腿不改数值列（只读比较并写信号列），列级隔离与整帧深拷贝等价（原深拷贝在
        # 长区间×细周期下峰值达帧内存 3–4 倍，曾实测 ArrayMemoryError）。
        _signal_cols = (
            "enter_long", "enter_short", "enter_tag",
            "grid_lower_bound", "grid_upper_bound", "grid_vol_step_factor",
        )

        def _leg_frame(src):
            df = src.copy(deep=False)
            for _c in _signal_cols:
                if _c in df.columns:
                    df[_c] = df[_c].copy()
            return df

        df_long = long_engine.populate_entry_trend(_leg_frame(dataframe), metadata)
        df_short = short_engine.populate_entry_trend(_leg_frame(dataframe), metadata)

        result = df_long
        result["enter_short"] = df_short.get(
            "enter_short", pd.Series(0, index=result.index)
        )
        if "enter_tag" not in result.columns:
            result["enter_tag"] = ""
        if "enter_tag" in df_short.columns:
            long_sig = result.get(
                "enter_long", pd.Series(0, index=result.index)
            ) == 1
            short_only = (~long_sig) & (
                result.get("enter_short", pd.Series(0, index=result.index)) == 1
            )
            result.loc[short_only, "enter_tag"] = df_short.loc[short_only, "enter_tag"]

        long_sig = result.get(
            "enter_long", pd.Series(0, index=result.index)
        ) == 1
        short_sig = result.get(
            "enter_short", pd.Series(0, index=result.index)
        ) == 1
        both = long_sig & short_sig
        if both.any():
            # freqtrade 同根双方向返回 None，改为一根发一个方向、另一方向
            # 顺延到下一根补开（最小延迟 1 根）。若下一根本身也有双信号，
            # 优先发出上一根顺延的方向，再把本根未发方向继续顺延。
            long_want = long_sig.to_numpy(dtype=bool)
            short_want = short_sig.to_numpy(dtype=bool)
            out_long, out_short = _schedule_same_bar_signals(long_want, short_want)
            result["enter_long"] = out_long
            result["enter_short"] = out_short
            if "enter_tag" in result.columns:
                tag_col = result.columns.get_loc("enter_tag")
                if "enter_tag" in df_long.columns:
                    rows = [i for i, value in enumerate(out_long) if value]
                    if rows:
                        result.iloc[rows, tag_col] = df_long["enter_tag"].to_numpy()[rows]
                if "enter_tag" in df_short.columns:
                    rows = [i for i, value in enumerate(out_short) if value]
                    if rows:
                        result.iloc[rows, tag_col] = df_short["enter_tag"].to_numpy()[rows]
        if _os.environ.get("GRID_CONFIRM_DEBUG") == "1":
            try:
                _el = int((result.get("enter_long", 0) == 1).sum())
                _es = int((result.get("enter_short", 0) == 1).sum())
                _xl = int((result.get("exit_long", 0) == 1).sum())
                _xs = int((result.get("exit_short", 0) == 1).sum())
                logger.info(
                    f"[DBG-SIG] {metadata.get('pair')} rows={len(result)} "
                    f"enter_long={_el} enter_short={_es} exit_long={_xl} exit_short={_xs}"
                )
            except Exception:
                pass
        return result

    def populate_exit_trend(self, dataframe, metadata):
        self._ensure_legs()
        long_engine = self._hedge_legs["long"]
        short_engine = self._hedge_legs["short"]

        def _exit_frame(src):
            df = src.copy(deep=False)
            for _c in ("exit_long", "exit_short", "exit_tag"):
                if _c in df.columns:
                    df[_c] = df[_c].copy()
            return df

        df_long = long_engine.populate_exit_trend(_exit_frame(dataframe), metadata)
        df_short = short_engine.populate_exit_trend(_exit_frame(dataframe), metadata)
        result = df_long
        result["exit_short"] = df_short.get("exit_short", 0)
        if "exit_tag" not in result.columns:
            result["exit_tag"] = ""
        if "exit_tag" in df_short.columns:
            long_exit = df_long.get("exit_long", 0) == 1
            short_only = (~long_exit) & (df_short.get("exit_short", 0) == 1)
            result.loc[short_only, "exit_tag"] = df_short.loc[short_only, "exit_tag"]
        return result

    def confirm_trade_entry(self, pair, order_type, amount, rate, time_in_force,
                            current_time, entry_tag, side, **kwargs):
        self._ensure_legs()
        if self._portfolio_force_exit or self._combo_force_exit:
            return False
        if str(pair) in self._pair_force_exit:
            return False
        if not self._pair_allowed(pair):
            if _os.environ.get("GRID_CONFIRM_DEBUG") == "1":
                logger.info(f"[HedgeGrid] [DBG] {pair} side={side} 拒绝: pair_allowed=False wl={sorted(self._combo_current_whitelist() or [])} t={current_time}")
            return False
        # max_pairs 语义 = 两腿并集同时持有的对冲交易对数上限
        open_pairs = self._combo_open_pair_set(current_time)
        if pure_hedge_union_cap_blocked(open_pairs, pair, self._max_pairs):
            self._hot_log_once(
                ("hedge_cap", pair, side),
                f"[HedgeGrid] 两腿并集持仓已达上限 {self._max_pairs}，拒绝新交易对 {pair}",
            )
            return False
        self._hot_log_reset(("hedge_cap", pair, side))
        # 成对开仓：对侧未持仓时，要求对侧此刻也满足入场条件，避免单腿裸奔
        if self._require_paired_entry:
            pair_key = str(pair)
            has_long, has_short, _, _ = self._pair_exposure_state(pair_key, current_time)
            side_key = str(side or "").lower()
            counterpart = "long" if side_key == "short" else "short"
            counterpart_open = has_short if counterpart == "short" else has_long
            counterpart_ok = True
            if not counterpart_open:
                probe_kwargs = dict(kwargs)
                probe_kwargs["_hedge_probe"] = True
                counterpart_ok = self._leg_for_side(counterpart).confirm_trade_entry(
                    pair, order_type, amount, rate, time_in_force, current_time,
                    entry_tag, counterpart, **probe_kwargs,
                )
            if not pure_hedge_paired_entry_allowed(
                True, counterpart_open, counterpart_ok
            ):
                self._hot_log_once(
                    ("hedge_paired", pair, side_key),
                    f"[HedgeGrid] 成对开仓：对侧 {counterpart} 未满足入场条件，"
                    f"拒绝单腿 {pair} {side_key}",
                )
                return False
            self._hot_log_reset(("hedge_paired", pair, side_key))
        return self._leg_for_side(side).confirm_trade_entry(
            pair, order_type, amount, rate, time_in_force, current_time,
            entry_tag, side, **kwargs,
        )

    def confirm_trade_exit(self, pair, trade, order_type, amount, rate, time_in_force,
                           exit_reason, current_time, **kwargs):
        self._ensure_legs()
        engine = self._leg_for_trade(trade)
        fn = getattr(engine, "confirm_trade_exit", None)
        if fn is None:
            return True
        return fn(
            pair, trade, order_type, amount, rate, time_in_force,
            exit_reason, current_time, **kwargs,
        )

    def adjust_trade_position(self, trade, current_time, current_rate, current_profit, **kwargs):
        self._ensure_legs()
        try:
            self._last_rate[trade.pair] = float(current_rate)
        except (TypeError, ValueError):
            pass
        if self._portfolio_force_exit or self._combo_force_exit:
            return None
        if str(getattr(trade, "pair", "")) in self._pair_force_exit:
            return None
        # 强制配对/净敞口带：单腿状态或超重侧禁止继续加仓（对侧仍可开仓/减仓）
        if self._net_exposure_band > 0:
            pair_key = str(getattr(trade, "pair", ""))
            has_long, has_short, ratio, dominant = self._pair_exposure_state(pair_key, current_time)
            side = "short" if getattr(trade, "is_short", False) else "long"
            if not (has_long and has_short):
                self._hot_log_once(
                    ("hedge_single_leg", pair_key, side),
                    f"[HedgeGrid] 🛡 单腿状态禁止加仓 | {pair_key} side={side}",
                )
                return None
            self._hot_log_reset(("hedge_single_leg", pair_key, side))
            if ratio > self._net_exposure_band and dominant == side:
                self._hot_log_once(
                    ("hedge_exposure", pair_key, side),
                    f"[HedgeGrid] 🛡 净敞口带拦截加仓 | {pair_key} side={side} "
                    f"ratio={ratio:.2f} > {self._net_exposure_band:.2f}",
                )
                return None
            self._hot_log_reset(("hedge_exposure", pair_key, side))
        return self._leg_for_trade(trade).adjust_trade_position(
            trade, current_time, current_rate, current_profit, **kwargs
        )

    def custom_exit(self, pair, trade, current_time, current_rate, current_profit, **kwargs):
        self._ensure_legs()
        try:
            self._last_rate[pair] = float(current_rate)
        except (TypeError, ValueError):
            pass
        if self._portfolio_force_exit or self._combo_force_exit:
            return (
                "hedge_portfolio_sl"
                if self._portfolio_exit_kind == "sl"
                else "combo_tp"
            )
        pair_key = str(pair)
        if pair_key in self._pair_force_exit:
            return self._pair_exit_reason.get(pair_key, "hedge_pair_tp")
        return self._leg_for_trade(trade).custom_exit(
            pair, trade, current_time, current_rate, current_profit, **kwargs
        )

    def order_filled(self, pair, trade, order, current_time, **kwargs):
        self._ensure_legs()
        # 成交改变两腿共享 Trade 表的持仓集合：清空父/双腿本 K 线持仓聚合缓存
        self._open_agg_cache.clear()
        self._open_pair_set_cache.clear()
        self._pair_exposure_cache.clear()
        for engine in self._hedge_legs.values():
            leg_cache = getattr(engine, "_open_agg_cache", None)
            if leg_cache is not None:
                leg_cache.clear()
        try:
            price = getattr(order, "safe_price", None) or getattr(order, "average", None)
            if price:
                self._last_rate[pair] = float(price)
        except (TypeError, ValueError):
            pass
        return self._leg_for_trade(trade).order_filled(
            pair, trade, order, current_time, **kwargs
        )

    def order_cancelled(self, pair, trade, order, current_time, **kwargs):
        self._ensure_legs()
        return self._leg_for_trade(trade).order_cancelled(
            pair, trade, order, current_time, **kwargs
        )

    def order_rejected(self, pair, trade, order, current_time, **kwargs):
        self._ensure_legs()
        return self._leg_for_trade(trade).order_rejected(
            pair, trade, order, current_time, **kwargs
        )

    def leverage(self, pair, current_time, current_rate, proposed_leverage,
                 max_leverage, entry_tag, side, **kwargs):
        self._ensure_legs()
        return self._leg_for_side(side).leverage(
            pair, current_time, current_rate, proposed_leverage,
            max_leverage, entry_tag, side, **kwargs
        )
