# freqtrade/user_data/strategies/HedgeGridBacktest.py
"""
对冲联合止盈回测策略（方案A：单策略实例同时管理多空两条腿）。

实盘模型不变：线上仍是「名称-多」「名称-空」两个独立 bot + 后端 combo 风控。
本策略仅用于 joint 回测：内部持有 GridBotLong / GridBotShort 两个引擎实例，
把 freqtrade 的单策略回调按 trade.is_short 路由到对应引擎，从而在一次
backtest 中真实模拟：
  - 组合利润（两腿浮盈+已实现）达到 target_profit → combo_tp 强平全部持仓
  - 双腿共享同一个 active_pair（对冲强制单币）；combo 全平后立即刷新历史
    扫描快照并同步切换两腿，刚平仓的交易对若仍排名靠前也可入选
  - 触发事件写入 custom_params.hedge_combo.report_path 供后端合并展示

已知近似：
  - freqtrade 在同一根K线 enter_long/enter_short 同时为1时返回 None（两个方向都不开），
    因此本策略在一根K线只发出一个方向，另一方向顺延到下一根K线补开（最小延迟 1 根）。
  - 强平以 custom_exit 市价单模拟，成交价为下一可成交K线。
"""

import copy
import json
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

        custom = (self.config or {}).get("custom_params", {}) or {}
        combo = custom.get("hedge_combo") or {}
        try:
            self._combo_target = float(combo.get("target_profit") or 0.0)
        except (TypeError, ValueError):
            self._combo_target = 0.0
        self._combo_report_path = combo.get("report_path") or ""
        self._combo_group_name = combo.get("group_name") or ""
        self._combo_close_enabled = bool(
            combo.get("combo_close_enabled", self._combo_target > 0)
        )
        self._combo_switch_enabled = bool(
            combo.get("switch_enabled", self._combo_target > 0)
        )
        if not self._combo_close_enabled:
            self._combo_target = 0.0

        # 组合权益状态机：IDLE -> FLUSH(强平中) -> 已重置基线
        self._combo_baseline = 0.0
        self._combo_force_exit = False
        self._combo_trigger_time = None
        self._combo_trigger_equity = 0.0
        self._combo_pending_pairs = set()
        self._combo_banned_pairs = set()
        self._combo_ban_snapshot = None
        self._combo_active_pair = None
        self._combo_events = []
        self._last_rate = {}
        # 已平仓盈亏增量累计（LocalTrade.bt_trades 只在平仓时追加，避免每根K线全量遍历）
        self._combo_closed_profit = 0.0
        self._combo_closed_idx = 0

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
                    leg_config["max_open_trades"] = 1
            else:
                leg_config["max_open_trades"] = 1
            engine = cls(config=leg_config)
            engine.dp = getattr(self, "dp", None)
            engine.wallets = _HedgeLegWallets(engine, getattr(self, "wallets", None))
            engine._historical_active_pair = getattr(self, "_combo_active_pair", None)
            self._hedge_legs[side] = engine
        if "long" not in self._hedge_legs:
            raise RuntimeError("HedgeGridBacktest 缺少 long 腿配置")
        if "short" not in self._hedge_legs:
            raise RuntimeError("HedgeGridBacktest 缺少 short 腿配置")
        self._hedge_legs_ready = True
        logger.info(
            f"[HedgeGrid] 腿引擎就绪 | legs={sorted(self._hedge_legs)} "
            f"identical_params={self._legs_identical} target={self._combo_target}"
        )

    def _leg_for_side(self, side) -> GridBotBase:
        self._ensure_legs()
        key = "short" if str(side).lower() == "short" else "long"
        return self._hedge_legs[key]

    def _leg_for_trade(self, trade) -> GridBotBase:
        return self._leg_for_side("short" if getattr(trade, "is_short", False) else "long")

    # ============================================================
    # 组合权益（对齐实盘 PositionService：浮盈 + 本轮已实现）
    # ============================================================
    def _combo_equity(self) -> float:
        # 已平仓部分：增量累计 realized_profit（含全部分批减仓）
        try:
            closed_trades = LocalTrade.bt_trades
        except Exception:
            closed_trades = []
        idx = self._combo_closed_idx
        while idx < len(closed_trades):
            trade = closed_trades[idx]
            idx += 1
            try:
                realized = getattr(trade, "realized_profit", 0.0) or 0.0
                if not realized:
                    realized = getattr(trade, "close_profit_abs", 0.0) or 0.0
                self._combo_closed_profit += realized
            except Exception:
                continue
        self._combo_closed_idx = idx

        # 持仓部分：浮盈 + 已实现（calculate_profit.total_profit 口径）
        float_total = 0.0
        try:
            open_trades = Trade.get_trades_proxy(is_open=True)
        except Exception:
            open_trades = []
        for trade in open_trades or []:
            try:
                rate = self._last_rate.get(trade.pair) or getattr(trade, "open_rate", 0.0) or 0.0
                if rate:
                    float_total += trade.calculate_profit(rate).total_profit
            except Exception:
                continue
        return self._combo_closed_profit + float_total

    def _combo_open_trades(self):
        try:
            return Trade.get_trades_proxy(is_open=True)
        except Exception:
            return []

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
        ):
            if hasattr(long_engine, attr):
                setattr(short_engine, attr, getattr(long_engine, attr))

    def _sync_active_pair_to_legs(self):
        if not getattr(self, "_hedge_legs_ready", False):
            return
        for engine in self._hedge_legs.values():
            engine._historical_active_pair = self._combo_active_pair

    def _combo_active_candidate_from_snapshot(self):
        ranked = self._combo_ranked_pairs()
        if ranked:
            return str(ranked[0])
        whitelist = self._combo_current_whitelist()
        if whitelist:
            return str(sorted(whitelist)[0])
        return None

    def _combo_fixed_pair_from_config(self):
        exchange = (self.config or {}).get("exchange") or {}
        whitelist = exchange.get("pair_whitelist") if isinstance(exchange, dict) else []
        if isinstance(whitelist, list) and whitelist:
            first = whitelist[0]
            return str(first.get("name") if isinstance(first, dict) else first) or None
        return None

    def _combo_refresh_active_pair(self, current_time, force: bool = False):
        """换币模式下立即刷新一帧历史扫描快照并更新共同 active_pair。

        刷新不等待定时周期：通过 pending_at=now + last_scan=None 强制
        _update_historical_universe 在当前K线重算/读取当前 4h 快照。
        刚平仓的交易对若仍排名第一，也可继续被选为 active_pair。
        """
        if not self._combo_switch_enabled:
            return self._combo_active_pair
        self._ensure_legs()
        long_engine = self._hedge_legs["long"]
        try:
            if long_engine._historical_scanner_enabled():
                if force:
                    try:
                        ts = pd.Timestamp(current_time)
                        if ts.tzinfo is None:
                            ts = ts.tz_localize("UTC")
                        else:
                            ts = ts.tz_convert("UTC")
                        long_engine._historical_universe_pending_at = ts
                        long_engine._historical_universe_last_scan = None
                    except Exception:
                        pass
                long_engine._update_historical_universe(current_time)
        except Exception as exc:
            logger.warning(f"[HedgeGrid] combo 后立即刷新历史快照失败: {exc}")
        self._mirror_long_universe_to_short()
        candidate = self._combo_active_candidate_from_snapshot()
        if candidate:
            self._combo_active_pair = candidate
        self._sync_active_pair_to_legs()
        return self._combo_active_pair

    def _combo_write_report(self):
        if not self._combo_report_path or self._combo_target <= 0:
            return
        payload = {
            "target_profit": self._combo_target,
            "group_name": self._combo_group_name,
            "baseline": round(self._combo_baseline, 4),
            "trigger_count": len(self._combo_events),
            "events": self._combo_events,
            "combo_close_enabled": self._combo_close_enabled,
            "switch_enabled": self._combo_switch_enabled,
            "live_semantics": [
                "仿真口径：组合权益=已平仓已实现+持仓浮盈，触发后重置基线可反复触发；",
                "实盘 combo_tp 为一次性触发（组启用标志触发后自动关闭，需手动重开）；",
                "实盘利润口径为 PositionService 浮盈+已实现汇总，手续费/资金费计入方式不同；",
                "回测强平以 custom_exit 市价单近似，实盘为真实市价单；",
                "回测换币使用历史扫描快照排名，实盘为实时扫描+机器人重启。",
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

    def _combo_tick(self, current_time):
        """每根主K线检查一次联合止盈状态机。"""
        if self._combo_target <= 0:
            return
        self._ensure_legs()

        equity = self._combo_equity()

        if self._combo_force_exit:
            open_trades = self._combo_open_trades()
            if not open_trades:
                # 双腿 flat：换币开启时立即刷新快照并切换共同 active_pair；
                # 刚平仓交易对若仍排名第一也可继续入选，不再封禁。
                if self._combo_switch_enabled:
                    new_pair = self._combo_refresh_active_pair(current_time, force=True)
                    banned = set()
                else:
                    banned = set()
                    new_pair = self._combo_active_pair
                event = {
                    **(self._combo_events[-1] if self._combo_events else {}),
                    "flat_at": str(current_time),
                    "flat_equity": round(equity, 4),
                    "both_flat": True,
                    "switch_pair": new_pair,
                    "switch_enabled": self._combo_switch_enabled,
                    "banned_pairs": sorted(banned),
                    "simulated": True,
                }
                if self._combo_events:
                    self._combo_events[-1] = event
                self._combo_baseline = equity
                self._combo_banned_pairs = set()
                self._combo_ban_snapshot = None
                self._combo_pending_pairs = set()
                self._combo_force_exit = False
                logger.info(
                    f"[HedgeGrid] 联合止盈平仓完成 | 组合权益={equity:.2f} "
                    f"换币={'开启' if self._combo_switch_enabled else '关闭'} "
                    f"共同交易对={new_pair}"
                )
                self._combo_write_report()
            return

        if equity - self._combo_baseline >= self._combo_target:
            open_trades = self._combo_open_trades()
            self._combo_pending_pairs = {t.pair for t in open_trades}
            per_leg = {}
            for t in open_trades:
                side = "short" if getattr(t, "is_short", False) else "long"
                per_leg.setdefault(side, []).append(t.pair)
            event = {
                "index": len(self._combo_events) + 1,
                "timestamp": int(current_time.timestamp() * 1000)
                if hasattr(current_time, "timestamp")
                else int(current_time),
                "time": str(current_time),
                "round_profit": round(equity - self._combo_baseline, 4),
                "equity": round(equity, 4),
                "target_profit": self._combo_target,
                "both_flat": not open_trades,
                "force_close_count": len(open_trades),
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
                "simulated": True,
            }
            self._combo_events.append(event)
            if open_trades:
                self._combo_force_exit = True
                self._combo_trigger_time = current_time
                self._combo_trigger_equity = equity
                logger.warning(
                    f"[HedgeGrid] 🎯 联合止盈触发 | 组合本轮利润="
                    f"{equity - self._combo_baseline:.2f} >= {self._combo_target} "
                    f"强平 {len(open_trades)} 笔"
                )
            else:
                # 恰好双腿已空仓：换币开启时立即刷新并切换，关闭时只重置基线
                self._combo_baseline = equity
                if self._combo_switch_enabled:
                    self._combo_banned_pairs = set()
                    self._combo_ban_snapshot = None
                    new_pair = self._combo_refresh_active_pair(current_time, force=True)
                else:
                    self._combo_banned_pairs = set()
                    self._combo_ban_snapshot = None
                    new_pair = self._combo_active_pair
                self._combo_events[-1].update(
                    {
                        "flat_at": str(current_time),
                        "switch_pair": new_pair,
                        "switch_enabled": self._combo_switch_enabled,
                        "simulated": True,
                    }
                )
                logger.info(
                    f"[HedgeGrid] 联合止盈触发且双腿已空仓，"
                    f"换币={'开启' if self._combo_switch_enabled else '关闭'} "
                    f"-> {new_pair}"
                )
            self._combo_write_report()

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
        # 维护两腿共同 active_pair：持仓期间钉住旧币，双腿空仓时跟随
        # 历史快照首位切换；固定模式则钉住配置中的固定交易对。
        if self._combo_switch_enabled:
            if self._combo_active_pair is None:
                self._combo_active_pair = self._combo_active_candidate_from_snapshot()
            elif not self._combo_open_trades():
                candidate = self._combo_active_candidate_from_snapshot()
                if candidate:
                    self._combo_active_pair = candidate
        elif self._combo_active_pair is None:
            self._combo_active_pair = self._combo_fixed_pair_from_config()
        self._sync_active_pair_to_legs()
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
        if self._combo_force_exit:
            return False
        if self._combo_active_pair and str(pair) != str(self._combo_active_pair):
            return False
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
        if self._combo_force_exit:
            return None
        return self._leg_for_trade(trade).adjust_trade_position(
            trade, current_time, current_rate, current_profit, **kwargs
        )

    def custom_exit(self, pair, trade, current_time, current_rate, current_profit, **kwargs):
        self._ensure_legs()
        try:
            self._last_rate[pair] = float(current_rate)
        except (TypeError, ValueError):
            pass
        if self._combo_force_exit:
            return "combo_tp"
        return self._leg_for_trade(trade).custom_exit(
            pair, trade, current_time, current_rate, current_profit, **kwargs
        )

    def order_filled(self, pair, trade, order, current_time, **kwargs):
        self._ensure_legs()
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
