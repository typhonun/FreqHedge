# backend/app/services/hedge_risk_service.py
"""对冲专用止盈服务（Phase 0）。

与外部 combo_profit 联合风控解耦：只处理 grid hedge_mode 的对冲组，
按「本轮增量」口径计算（修复外部 combo 用生命周期累计已实现的缺陷）：

  - 单币对冲止盈（per-pair）：同一交易对多空两腿合并的本轮净利达标
    → 市价平该对双腿，可选换币；
  - 对冲组合止盈（per-portfolio）：整组所有交易对合并的本轮净利达标
    → 市价平全组双腿，可选换币。

兼容：旧的外部 combo 组（combo_profit.json）若同时包含某对冲组两腿且
enabled + target_profit>0，则作为组合止盈的兜底目标（source=legacy_combo），
保证升级后单对（N=1）旧配置仍可触发；止盈换币开关统一读取 hedge_tp_switch
（兼容旧 hedge_pair_tp_switch / hedge_portfolio_tp_switch / hedge_joint_switch）。
"""
import json
import logging
import threading
import time
from pathlib import Path

from app.core.config_manager import ConfigManager
from app.services.bot_manager import BotManager
from app.services.position_service import PositionService

logger = logging.getLogger(__name__)

COMBO_CONFIG_PATH = Path("config/combo_profit.json")


class HedgeRiskService:
    PAIR_ROUND_PREFIX = "hedge_pair_round_"
    PORTFOLIO_ROUND_PREFIX = "hedge_portfolio_round_"
    PAIR_LOCK_PREFIX = "hedge_pair_lock_"
    GROUP_LOCK_PREFIX = "hedge_group_lock_"
    EXIT_REASON_PREFIX = "hedge_exit_reason_"
    TRIGGER_COOLDOWN_SEC = 60.0

    # ============================================================
    # 对冲组发现与配置解析
    # ============================================================
    @classmethod
    def _group_key(cls, grid: dict, bot_id) -> str:
        return str((grid or {}).get("hedge_group") or f"bot_{bot_id}")

    @staticmethod
    def _leg_grid(bot: dict) -> dict:
        return ((bot or {}).get("gridConfig") or {}).get("grid") or {}

    @classmethod
    def discover_groups(cls) -> dict:
        """发现所有对冲组：{group: {'long': bot, 'short': bot}}，仅保留两腿齐全的组。"""
        groups = {}
        try:
            bots = BotManager.list_all()
        except Exception:
            logger.exception("[HedgeRisk] 读取机器人列表失败")
            return {}
        for bot in bots or []:
            grid = cls._leg_grid(bot)
            if not grid.get("hedge_mode"):
                continue
            side = str(grid.get("hedge_side") or "").lower()
            if side not in ("long", "short"):
                enable_long = bool(bot.get("enableLong"))
                enable_short = bool(bot.get("enableShort"))
                if enable_long and not enable_short:
                    side = "long"
                elif enable_short and not enable_long:
                    side = "short"
                else:
                    continue
            group = cls._group_key(grid, bot.get("id"))
            groups.setdefault(group, {})[side] = bot
        return {
            group: legs for group, legs in groups.items()
            if "long" in legs and "short" in legs
        }

    @classmethod
    def _flag(cls, legs: dict, key: str, legacy: str | None = None) -> bool:
        """两腿同时开启才为 True（与旧 hedge_joint_switch 双开语义一致）。"""
        values = []
        for side in ("long", "short"):
            grid = cls._leg_grid(legs.get(side) or {})
            if grid.get(key) is not None:
                values.append(bool(grid.get(key)))
            elif legacy and grid.get(legacy) is not None:
                values.append(bool(grid.get(legacy)))
            else:
                values.append(False)
        return len(values) == 2 and all(values)

    @classmethod
    def _tp_switch(cls, legs: dict) -> bool:
        """止盈换币开关：hedge_tp_switch 优先，兼容旧键。"""
        values = []
        for side in ("long", "short"):
            grid = cls._leg_grid(legs.get(side) or {})
            val = None
            for key in (
                "hedge_tp_switch",
                "hedge_pair_tp_switch",
                "hedge_portfolio_tp_switch",
                "hedge_joint_switch",
            ):
                if grid.get(key) is not None:
                    val = bool(grid.get(key))
                    break
            values.append(bool(val) if val is not None else False)
        return len(values) == 2 and all(values)

    @classmethod
    def _cfg_value(cls, legs: dict, key: str, default=None):
        for side in ("long", "short"):
            grid = cls._leg_grid(legs.get(side) or {})
            if grid.get(key) is not None:
                return grid.get(key)
        return default

    @classmethod
    def _pair_cfg(cls, legs: dict) -> dict:
        mode = str(cls._cfg_value(legs, "hedge_pair_tp_mode", "ratio") or "ratio").lower()
        if mode == "ratio":
            threshold = float(cls._cfg_value(legs, "hedge_pair_tp_ratio", 0) or 0)
        else:
            threshold = float(cls._cfg_value(legs, "hedge_pair_tp_amount", 0) or 0)
        enabled = cls._flag(legs, "hedge_pair_tp_enabled") and threshold > 0
        return {
            "enabled": enabled,
            "mode": mode,
            "threshold": threshold,
            "switch": cls._tp_switch(legs),
            "source": "config",
        }

    @classmethod
    def _legacy_combo_group(cls, legs: dict):
        """兼容旧配置：查找同时包含两腿且 enabled、target_profit>0 的外部 combo 组。"""
        if not COMBO_CONFIG_PATH.exists():
            return None
        try:
            data = json.loads(COMBO_CONFIG_PATH.read_text())
        except Exception:
            return None
        ids = set()
        for side in ("long", "short"):
            bot = legs.get(side) or {}
            if bot.get("id") is not None:
                try:
                    ids.add(int(bot["id"]))
                except (TypeError, ValueError):
                    pass
        if not ids:
            return None
        for group in data.get("groups", []) or []:
            if not group.get("enabled"):
                continue
            gids = set()
            for bid in group.get("bot_ids") or []:
                try:
                    gids.add(int(bid))
                except (TypeError, ValueError):
                    continue
            if not ids.issubset(gids):
                continue
            try:
                target = float(group.get("target_profit", 0) or 0)
            except (TypeError, ValueError):
                target = 0.0
            if target > 0:
                return group
        return None

    @classmethod
    def _portfolio_sl_cfg(cls, legs: dict) -> dict:
        mode = str(cls._cfg_value(legs, "hedge_portfolio_sl_mode", "ratio") or "ratio").lower()
        if mode == "ratio":
            threshold = float(cls._cfg_value(legs, "hedge_portfolio_sl_ratio", 0) or 0)
        else:
            threshold = float(cls._cfg_value(legs, "hedge_portfolio_sl_amount", 0) or 0)
        enabled = cls._flag(legs, "hedge_portfolio_sl_enabled") and threshold > 0
        return {
            "enabled": enabled,
            "mode": mode,
            "threshold": threshold,
            "switch": False,
            "reason_prefix": "hedge_portfolio_sl",
            "source": "config",
        }

    @classmethod
    def _naked_timeout_minutes(cls, legs: dict) -> float:
        try:
            value = float(cls._cfg_value(legs, "hedge_naked_leg_max_minutes", 0) or 0)
        except (TypeError, ValueError):
            value = 0.0
        return value if value > 0 else 0.0

    @classmethod
    def _group_leg_state(cls, legs: dict) -> tuple[set, set, dict]:
        """返回 (long_open_pairs, short_open_pairs, exposure_by_pair)。

        exposure_by_pair[pair] = {long, short, ratio, dominant}，
        用于净敞口带门禁（写入 KV 供策略侧加仓门禁读取）与裸腿判定。
        """
        long_pairs: set = set()
        short_pairs: set = set()
        notional: dict = {}
        for side in ("long", "short"):
            bot = legs.get(side)
            if not bot:
                continue
            try:
                snapshot = PositionService.get_snapshot(bot_id=bot.get("id"))
            except Exception:
                continue
            positions = PositionService._extract_trades(snapshot.get(f"{side}_status"))
            for t in positions:
                pair = str(t.get("pair") or "")
                if not pair:
                    continue
                (long_pairs if side == "long" else short_pairs).add(pair)
                try:
                    stake = float(t.get("stake_amount") or 0 or 0)
                except (TypeError, ValueError):
                    stake = 0.0
                if stake <= 0:
                    try:
                        stake = abs(
                            float(t.get("amount") or 0)
                            * float(t.get("current_rate") or t.get("open_rate") or 0)
                        )
                    except (TypeError, ValueError):
                        stake = 0.0
                entry = notional.setdefault(pair, {"long": 0.0, "short": 0.0})
                entry[side] += stake
        for entry in notional.values():
            lv, sv = entry["long"], entry["short"]
            mx = max(lv, sv)
            entry["ratio"] = abs(lv - sv) / mx if mx > 0 else 0.0
            entry["dominant"] = "long" if lv > sv else ("short" if sv > lv else "")
        return long_pairs, short_pairs, notional

    @classmethod
    def _portfolio_cfg(cls, group: str, legs: dict) -> dict:
        switch = cls._tp_switch(legs)
        enabled = cls._flag(legs, "hedge_portfolio_tp_enabled")
        mode = str(cls._cfg_value(legs, "hedge_portfolio_tp_mode", "amount") or "amount").lower()
        if enabled:
            if mode == "ratio":
                threshold = float(cls._cfg_value(legs, "hedge_portfolio_tp_ratio", 0) or 0)
            else:
                threshold = float(cls._cfg_value(legs, "hedge_portfolio_tp_amount", 0) or 0)
            if threshold > 0:
                return {
                    "enabled": True,
                    "mode": mode,
                    "threshold": threshold,
                    "switch": switch,
                    "source": "config",
                }
        legacy = cls._legacy_combo_group(legs)
        if legacy:
            try:
                target = float(legacy.get("target_profit", 0) or 0)
            except (TypeError, ValueError):
                target = 0.0
            if target > 0:
                return {
                    "enabled": True,
                    "mode": "amount",
                    "threshold": target,
                    "switch": switch,
                    "source": "legacy_combo",
                    "group_name": legacy.get("name"),
                }
        return {
            "enabled": False,
            "mode": mode,
            "threshold": 0.0,
            "switch": switch,
            "source": "disabled",
        }

    @classmethod
    def _group_pair_count(cls, legs: dict) -> int:
        """对冲组交易对上限 N（= 每腿 maxOpenTrades，至少 1）。"""
        for side in ("long", "short"):
            bot = legs.get(side) or {}
            try:
                n = int(bot.get("maxOpenTrades") or 0)
            except (TypeError, ValueError):
                n = 0
            if n > 0:
                return n
            grid = cls._leg_grid(bot)
            try:
                n = int(grid.get("hedge_max_pairs") or 0)
            except (TypeError, ValueError):
                n = 0
            if n > 0:
                return n
        return 1

    @classmethod
    def _portfolio_budget(cls, legs: dict) -> float:
        """对冲组合总资金 = 两腿 capital 之和（组合 ratio 阈值基准）。"""
        total = 0.0
        for side in ("long", "short"):
            bot = legs.get(side) or {}
            try:
                total += float(bot.get("capital", 0) or 0)
            except (TypeError, ValueError):
                pass
        return total

    @classmethod
    def _pair_budget(cls, legs: dict) -> float:
        """单个交易对分配资金 = 组合总资金 / 交易对上限 N（两腿合并口径）。"""
        return cls._portfolio_budget(legs) / max(1, cls._group_pair_count(legs))

    @classmethod
    def _threshold_hit(cls, cfg: dict, round_profit: float, budget: float) -> bool:
        if not cfg or not cfg.get("enabled"):
            return False
        threshold = float(cfg.get("threshold", 0) or 0)
        if threshold <= 0:
            return False
        if str(cfg.get("mode") or "amount").lower() == "ratio":
            if budget <= 0:
                return False
            return (round_profit / budget) * 100.0 >= threshold
        return round_profit >= threshold

    # ============================================================
    # 本轮增量口径聚合（per-pair / per-portfolio）
    # ============================================================
    @classmethod
    def _leg_accounting(cls, bot_id, cache_seconds=None) -> tuple[dict, dict, set]:
        """返回 (realized_by_pair, float_by_pair, open_pairs)。

        口径与 PositionService.get_closed_profit_summary/get_floating_profit 一致：
        - 已实现 = 持仓 status 的 realized_profit + 已平仓 trades 的 close_profit_abs；
        - 浮盈 = 持仓 status 的 profit_abs；
        区别是按 pair 分组，便于后续与本轮基线相减得到本轮增量。
        """
        realized: dict = {}
        floating: dict = {}
        open_pairs: set = set()
        try:
            if cache_seconds is None:
                snapshot = PositionService.get_snapshot(bot_id=bot_id)
            else:
                snapshot = PositionService.get_snapshot(
                    bot_id=bot_id, cache_seconds=cache_seconds
                )
        except Exception:
            logger.exception(f"[HedgeRisk] 读取快照失败 bot={bot_id}")
            return realized, floating, open_pairs
        for side in ("long", "short"):
            positions = PositionService._extract_trades(snapshot.get(f"{side}_status"))
            trades = PositionService._extract_trades(snapshot.get(f"{side}_trades"))
            for t in positions:
                pair = str(t.get("pair") or "")
                if not pair:
                    continue
                open_pairs.add(pair)
                try:
                    floating[pair] = floating.get(pair, 0.0) + float(t.get("profit_abs", 0) or 0)
                except (TypeError, ValueError):
                    pass
                try:
                    realized[pair] = realized.get(pair, 0.0) + float(t.get("realized_profit", 0) or 0)
                except (TypeError, ValueError):
                    pass
            for t in trades:
                if t.get("is_open", True):
                    continue
                pair = str(t.get("pair") or "")
                if not pair:
                    continue
                try:
                    realized[pair] = realized.get(pair, 0.0) + float(t.get("close_profit_abs", 0) or 0)
                except (TypeError, ValueError):
                    pass
        return realized, floating, open_pairs

    @classmethod
    def _group_accounting(cls, legs: dict, cache_seconds=None) -> tuple[dict, dict, set]:
        realized: dict = {}
        floating: dict = {}
        open_pairs: set = set()
        for side in ("long", "short"):
            bot = legs.get(side)
            if not bot:
                continue
            r, f, op = cls._leg_accounting(bot.get("id"), cache_seconds=cache_seconds)
            for pair, value in r.items():
                realized[pair] = realized.get(pair, 0.0) + value
            for pair, value in f.items():
                floating[pair] = floating.get(pair, 0.0) + value
            open_pairs |= op
        return realized, floating, open_pairs

    @classmethod
    def _candidate_pairs(cls, realized, floating, open_pairs, legs: dict) -> list:
        pairs = set(open_pairs) | set(realized) | set(floating)
        for side in ("long", "short"):
            bot = legs.get(side) or {}
            for item in (bot.get("pair") or []):
                name = item.get("name") if isinstance(item, dict) else item
                if name:
                    pairs.add(str(name))
        return sorted(pairs)

    # ============================================================
    # 轮次基线持久化
    # ============================================================
    @classmethod
    def _load_round(cls, key: str):
        try:
            data = ConfigManager.get_bot_kv(key)
            if isinstance(data, dict):
                return dict(data)
        except Exception:
            pass
        return None

    @classmethod
    def _save_round(cls, key: str, data: dict):
        try:
            ConfigManager.set_bot_kv(key, data)
        except Exception as e:
            logger.warning(f"[HedgeRisk] 保存轮次状态失败 key={key}: {e}")

    @classmethod
    def _new_round(cls, start_realized: float) -> dict:
        return {
            "start_realized": start_realized,
            "round_profit": 0.0,
            "peak_profit": 0.0,
            "trough_profit": 0.0,
            "last_trigger_at": 0.0,
            "exiting": False,
        }

    # ============================================================
    # 锁
    # ============================================================
    @classmethod
    def _acquire_lock(cls, key: str, ttl: float = 120.0) -> bool:
        now = time.time()
        try:
            cur = ConfigManager.get_bot_kv(key)
            if isinstance(cur, dict) and cur.get("busy"):
                until = float(cur.get("until") or 0.0)
                if until <= 0 or now < until:
                    return False
        except Exception:
            pass
        try:
            ConfigManager.set_bot_kv(key, {"busy": True, "until": now + ttl, "set_at": now})
        except Exception:
            return False
        return True

    @classmethod
    def _release_lock(cls, key: str):
        try:
            ConfigManager.set_bot_kv(key, {"busy": False, "until": 0.0, "set_at": time.time()})
        except Exception:
            pass

    # ============================================================
    # 平仓 / 换币动作
    # ============================================================
    @classmethod
    def _set_exit_reason(cls, bot_id, tid, reason: str):
        payload = {"reason": reason, "set_at": time.time()}
        for key in (
            f"{cls.EXIT_REASON_PREFIX}{bot_id}_{tid}",
            f"combo_exit_reason_{bot_id}_{tid}",  # 兼容旧策略进程读取
        ):
            try:
                ConfigManager.set_bot_kv(key, payload)
            except Exception:
                pass

    @classmethod
    def _force_exit_pair(cls, bot_id, pair: str, reason: str) -> list:
        failed = []
        try:
            positions = PositionService.get_all_positions(bot_id=bot_id)
        except Exception as e:
            logger.error(f"[HedgeRisk] 读取持仓失败 bot={bot_id}: {e}")
            return ["read_error"]
        for pos in positions or []:
            if str(pos.get("pair") or "") != str(pair):
                continue
            tid = pos.get("trade_id")
            side = pos.get("side")
            if tid is None:
                continue
            cls._set_exit_reason(bot_id, tid, reason)
            ok = False
            for _ in range(3):
                try:
                    PositionService.force_exit(tid, side, bot_id=bot_id)
                    ok = True
                    break
                except Exception as e:
                    logger.error(f"[HedgeRisk] force_exit 失败 bot={bot_id} tid={tid}: {e}")
                    time.sleep(1)
            if not ok:
                failed.append(tid)
        return failed

    @classmethod
    def _force_exit_all(cls, bot_id, reason: str) -> list:
        failed = []
        try:
            positions = PositionService.get_all_positions(bot_id=bot_id)
        except Exception as e:
            logger.error(f"[HedgeRisk] 读取持仓失败 bot={bot_id}: {e}")
            return ["read_error"]
        for pos in positions or []:
            tid = pos.get("trade_id")
            side = pos.get("side")
            if tid is None:
                continue
            cls._set_exit_reason(bot_id, tid, reason)
            ok = False
            for _ in range(3):
                try:
                    PositionService.force_exit(tid, side, bot_id=bot_id)
                    ok = True
                    break
                except Exception as e:
                    logger.error(f"[HedgeRisk] force_exit 失败 bot={bot_id} tid={tid}: {e}")
                    time.sleep(1)
            if not ok:
                failed.append(tid)
        return failed

    @classmethod
    def _bot_open_pairs(cls, bot_id) -> set:
        pairs = set()
        try:
            snapshot = PositionService.get_snapshot(bot_id=bot_id, cache_seconds=1)
        except Exception:
            return pairs
        for side in ("long", "short"):
            for t in PositionService._extract_trades(snapshot.get(f"{side}_status")):
                pair = str(t.get("pair") or "")
                if pair:
                    pairs.add(pair)
        return pairs

    @classmethod
    def _wait_pair_closed(cls, bot_id, pair: str, timeout: float = 30.0,
                          stable_count: int = 3, interval: float = 2.0) -> bool:
        start = time.time()
        empty = 0
        while time.time() - start < timeout:
            if pair not in cls._bot_open_pairs(bot_id):
                empty += 1
                if empty >= stable_count:
                    return True
            else:
                empty = 0
            time.sleep(interval)
        return False

    @classmethod
    def _wait_bot_closed(cls, bot_id, timeout: float = 30.0,
                         stable_count: int = 3, interval: float = 2.0) -> bool:
        start = time.time()
        empty = 0
        while time.time() - start < timeout:
            try:
                snapshot = PositionService.get_snapshot(bot_id=bot_id, cache_seconds=1)
                long_pos = PositionService._extract_trades(snapshot.get("long_status"))
                short_pos = PositionService._extract_trades(snapshot.get("short_status"))
                is_empty = len(long_pos) == 0 and len(short_pos) == 0
            except Exception:
                is_empty = False
            if is_empty:
                empty += 1
                if empty >= stable_count:
                    return True
            else:
                empty = 0
            time.sleep(interval)
        return False

    @classmethod
    def _trigger_switch(cls, group: str, legs: dict, closed_pair: str):
        """复用既有对冲换币链路（dynamic_whitelist_scan 同步两腿）。"""
        from app.services.risk_service import RiskService

        long_bot = legs.get("long") or {}
        short_bot = legs.get("short") or {}
        bot_id = long_bot.get("id") or short_bot.get("id")
        if not bot_id:
            return
        switch = {
            "bot_id": bot_id,
            "side": "long" if long_bot else "short",
            "closed_pair": closed_pair or "",
        }
        try:
            threading.Thread(
                target=RiskService._run_hedge_combo_switch,
                args=(group, switch),
                daemon=True,
                name=f"hedge-tp-switch-{group}",
            ).start()
        except Exception:
            logger.exception(f"[HedgeRisk] 启动换币任务失败 group={group}")
            try:
                RiskService._clear_hedge_switch_pending(group, "thread_start_failed")
            except Exception:
                pass

    @classmethod
    def _set_switch_pending(cls, group: str, pair: str | None = None):
        try:
            from app.services.risk_service import RiskService
            RiskService._set_hedge_switch_pending(group, pair=pair)
        except Exception:
            logger.warning(f"[HedgeRisk] 写换币挂起标记失败 group={group} pair={pair}")

    @classmethod
    def _clear_switch_pending(cls, group: str, reason: str, pair: str | None = None):
        try:
            from app.services.risk_service import RiskService
            RiskService._clear_hedge_switch_pending(group, reason, pair=pair)
        except Exception:
            pass

    # ============================================================
    # 巡检入口
    # ============================================================
    @classmethod
    def check_all(cls):
        for group, legs in cls.discover_groups().items():
            try:
                cls.check_group(group, legs)
            except Exception:
                logger.exception(f"[HedgeRisk] 组巡检异常 group={group}")

    @classmethod
    def _clear_naked(cls, group: str, pair: str):
        try:
            ConfigManager.set_bot_kv(f"hedge_pair_naked_{group}_{pair}", None)
        except Exception:
            pass

    @classmethod
    def _check_naked_timeout(cls, group: str, legs: dict, pair: str,
                             open_side: str, timeout_min: float) -> bool:
        key = f"hedge_pair_naked_{group}_{pair}"
        now = time.time()
        state = cls._load_round(key) or {}
        if state.get("side") != open_side or not state.get("since"):
            cls._save_round(key, {"side": open_side, "since": now})
            return False
        if now - float(state.get("since") or now) < timeout_min * 60.0:
            return False
        bot = legs.get(open_side)
        if not bot:
            return False
        logger.info(
            f"[HedgeRisk] 🛡 裸腿超时平仓 group={group} pair={pair} "
            f"side={open_side} timeout={timeout_min:.0f}min"
        )
        cls._force_exit_pair(bot.get("id"), pair, f"hedge_naked_timeout_{group}")
        cls._wait_pair_closed(bot.get("id"), pair)
        cls._clear_naked(group, pair)
        # 裸腿超时后把该对从白名单移除/轮换，避免反复单腿循环
        try:
            cls._trigger_switch(group, legs, pair)
        except Exception:
            logger.warning(
                f"[HedgeRisk] 裸腿超时后触发换币扫描失败 group={group} pair={pair}"
            )
        realized, _, _ = cls._group_accounting(legs, cache_seconds=1)
        cls._save_round(
            f"{cls.PAIR_ROUND_PREFIX}{group}_{pair}",
            cls._new_round(realized.get(pair, 0.0)),
        )
        return True

    @classmethod
    def _clear_group_naked(cls, group: str, legs: dict):
        """清理组内所有裸腿计时残留，避免平仓后重开立即被判超时。"""
        try:
            pairs = set()
            for side in ("long", "short"):
                bot = legs.get(side) or {}
                for item in (bot.get("pair") or []):
                    name = item.get("name") if isinstance(item, dict) else item
                    if name:
                        pairs.add(str(name))
            # 清掉候选对（含已平仓）的裸腿计时
            for pair in pairs:
                cls._clear_naked(group, pair)
        except Exception:
            pass

    @classmethod
    def check_group(cls, group: str, legs: dict):
        realized, floating, open_pairs = cls._group_accounting(legs)
        long_pairs, short_pairs, exposure = cls._group_leg_state(legs)
        try:
            ConfigManager.set_bot_kv(
                f"hedge_group_exposure_{group}",
                {"pairs": exposure, "updated_at": time.time()},
            )
        except Exception:
            pass
        portfolio_cfg = cls._portfolio_cfg(group, legs)
        portfolio_sl_cfg = cls._portfolio_sl_cfg(legs)
        pair_cfg = cls._pair_cfg(legs)

        # 0) 清理已平仓交易对的裸腿计时残留（否则重开会被旧 since 立即判超时）
        for pair in cls._candidate_pairs(realized, floating, open_pairs, legs):
            if pair not in open_pairs:
                cls._clear_naked(group, pair)

        # 1) 组合止损优先（尾部兜底）
        if portfolio_sl_cfg.get("enabled"):
            if cls._eval_portfolio(
                group, legs, portfolio_sl_cfg, realized, floating, kind="sl"
            ):
                return

        # 2) 组合止盈（触发即全平，避免先平单对再平全组）
        if portfolio_cfg.get("enabled"):
            if cls._eval_portfolio(
                group, legs, portfolio_cfg, realized, floating, kind="tp"
            ):
                return

        # 3) 裸腿超时：单腿状态禁止加仓（策略净敞口门禁）+ 超时平掉裸腿
        naked_timeout = cls._naked_timeout_minutes(legs)
        for pair in sorted(open_pairs):
            in_long = pair in long_pairs
            in_short = pair in short_pairs
            if (in_long and in_short) or not (in_long or in_short):
                cls._clear_naked(group, pair)
                continue
            if naked_timeout <= 0:
                continue
            open_side = "long" if in_long else "short"
            if cls._check_naked_timeout(group, legs, pair, open_side, naked_timeout):
                return

        # 4) 单币对冲止盈（per pair）：仅双腿同时在仓时触发
        if not pair_cfg.get("enabled"):
            return
        budget = cls._pair_budget(legs)
        for pair in cls._candidate_pairs(realized, floating, open_pairs, legs):
            if pair not in open_pairs:
                cls._reset_pair_baseline(group, pair, realized.get(pair, 0.0))
                continue
            if not (pair in long_pairs and pair in short_pairs):
                # 单腿状态不触发 pair TP（由裸腿超时/单腿护栏处理）
                continue
            if cls._eval_pair(group, legs, pair, pair_cfg, budget, realized, floating):
                break

    @classmethod
    def _reset_pair_baseline(cls, group: str, pair: str, cum_realized: float):
        key = f"{cls.PAIR_ROUND_PREFIX}{group}_{pair}"
        cur = cls._load_round(key)
        if cur is None or cur.get("exiting"):
            return
        try:
            prev = float(cur.get("start_realized", 0.0) or 0.0)
        except (TypeError, ValueError):
            prev = 0.0
        if abs(prev - cum_realized) <= 1e-12:
            return
        cur["start_realized"] = cum_realized
        cur["round_profit"] = 0.0
        cur["peak_profit"] = 0.0
        cur["trough_profit"] = 0.0
        cls._save_round(key, cur)

    @classmethod
    def _eval_pair(cls, group: str, legs: dict, pair: str, cfg: dict,
                   budget: float, realized: dict, floating: dict) -> bool:
        key = f"{cls.PAIR_ROUND_PREFIX}{group}_{pair}"
        state = cls._load_round(key)
        cum_realized = realized.get(pair, 0.0)
        if state is None:
            state = cls._new_round(cum_realized)
            cls._save_round(key, state)
        if state.get("exiting"):
            return False
        last_trigger = float(state.get("last_trigger_at", 0.0) or 0.0)
        if last_trigger and time.time() - last_trigger < cls.TRIGGER_COOLDOWN_SEC:
            return False
        try:
            start_realized = float(state.get("start_realized", cum_realized) or 0.0)
        except (TypeError, ValueError):
            start_realized = cum_realized
        round_realized = cum_realized - start_realized
        round_profit = round_realized + floating.get(pair, 0.0)
        state["round_profit"] = round_profit
        state["peak_profit"] = max(float(state.get("peak_profit", 0.0) or 0.0), round_profit)
        state["trough_profit"] = min(float(state.get("trough_profit", 0.0) or 0.0), round_profit)
        cls._save_round(key, state)
        if not cls._threshold_hit(cfg, round_profit, budget):
            return False
        logger.info(
            f"[HedgeRisk] 🎯 单币对冲止盈触发 group={group} pair={pair} "
            f"本轮净利={round_profit:.4f} mode={cfg.get('mode')} 阈值={cfg.get('threshold')}"
        )
        return cls._execute_pair_exit(group, legs, pair, cfg, state, key)

    @classmethod
    def _execute_pair_exit(cls, group: str, legs: dict, pair: str, cfg: dict,
                           state: dict, round_key: str) -> bool:
        lock_key = f"{cls.PAIR_LOCK_PREFIX}{group}_{pair}"
        if not cls._acquire_lock(lock_key):
            return False
        switch = bool(cfg.get("switch"))
        try:
            state["exiting"] = True
            state["last_trigger_at"] = time.time()
            cls._save_round(round_key, state)
            if switch:
                cls._set_switch_pending(group, pair=pair)

            reason = f"hedge_pair_tp_{group}"
            failed = []
            for side in ("long", "short"):
                bot = legs.get(side)
                if not bot:
                    continue
                failed.extend(cls._force_exit_pair(bot.get("id"), pair, reason))
            if failed:
                logger.error(f"[HedgeRisk] 单币止盈部分平仓失败 group={group} pair={pair} failed={failed}")

            closed = True
            for side in ("long", "short"):
                bot = legs.get(side)
                if not bot:
                    continue
                if not cls._wait_pair_closed(bot.get("id"), pair):
                    closed = False
            if not closed:
                logger.error(f"[HedgeRisk] 单币止盈等待平仓超时 group={group} pair={pair}")

            if switch:
                if closed:
                    cls._trigger_switch(group, legs, pair)
                else:
                    cls._clear_switch_pending(
                        group, "pair_positions_not_closed", pair=pair
                    )

            cls._clear_naked(group, pair)
            # 重置该对基线（用平仓后的累计已实现；平仓后下一轮 flat 兜底会再次校准）
            realized, _, _ = cls._group_accounting(legs, cache_seconds=1)
            new_state = cls._new_round(realized.get(pair, 0.0))
            if not closed:
                # 平仓未确认：保留触发时间以进入冷却，避免 15s 巡检反复重试
                new_state["last_trigger_at"] = state.get("last_trigger_at", 0.0)
            cls._save_round(round_key, new_state)
            return True
        finally:
            cls._release_lock(lock_key)

    @classmethod
    def _eval_portfolio(cls, group: str, legs: dict, cfg: dict,
                        realized: dict, floating: dict, kind: str = "tp") -> bool:
        key = f"{cls.PORTFOLIO_ROUND_PREFIX}{group}"
        state = cls._load_round(key)
        cum_realized = sum(realized.values())
        if state is None:
            state = cls._new_round(cum_realized)
            cls._save_round(key, state)
        if state.get("exiting"):
            return False
        last_trigger = float(state.get("last_trigger_at", 0.0) or 0.0)
        if last_trigger and time.time() - last_trigger < cls.TRIGGER_COOLDOWN_SEC:
            return False
        try:
            start_realized = float(state.get("start_realized", cum_realized) or 0.0)
        except (TypeError, ValueError):
            start_realized = cum_realized
        round_realized = cum_realized - start_realized
        round_profit = round_realized + sum(floating.values())
        state["round_profit"] = round_profit
        state["peak_profit"] = max(float(state.get("peak_profit", 0.0) or 0.0), round_profit)
        state["trough_profit"] = min(float(state.get("trough_profit", 0.0) or 0.0), round_profit)
        cls._save_round(key, state)
        budget = cls._portfolio_budget(legs)
        if kind == "sl":
            threshold = float(cfg.get("threshold", 0) or 0)
            if threshold <= 0:
                return False
            if str(cfg.get("mode") or "ratio").lower() == "ratio":
                hit = budget > 0 and (-round_profit / budget * 100.0) >= threshold
            else:
                hit = round_profit <= -threshold
        else:
            hit = cls._threshold_hit(cfg, round_profit, budget)
        if not hit:
            return False
        label = "对冲组合止损" if kind == "sl" else "对冲组合止盈"
        logger.info(
            f"[HedgeRisk] {'🛡' if kind == 'sl' else '🎯'} {label}触发 group={group} "
            f"本轮净利={round_profit:.4f} mode={cfg.get('mode')} 阈值={cfg.get('threshold')} "
            f"source={cfg.get('source')}"
        )
        return cls._execute_portfolio_exit(group, legs, cfg, state, key)

    @classmethod
    def _execute_portfolio_exit(cls, group: str, legs: dict, cfg: dict,
                                state: dict, round_key: str) -> bool:
        lock_key = f"{cls.GROUP_LOCK_PREFIX}{group}"
        if not cls._acquire_lock(lock_key):
            return False
        switch = bool(cfg.get("switch"))
        try:
            state["exiting"] = True
            state["last_trigger_at"] = time.time()
            cls._save_round(round_key, state)
            if switch:
                cls._set_switch_pending(group)

            reason_prefix = cfg.get("reason_prefix") or "hedge_portfolio_tp"
            reason = f"{reason_prefix}_{group}"
            failed = []
            for side in ("long", "short"):
                bot = legs.get(side)
                if not bot:
                    continue
                failed.extend(cls._force_exit_all(bot.get("id"), reason))
            if failed:
                logger.error(f"[HedgeRisk] 组合止盈部分平仓失败 group={group} failed={failed}")

            closed = True
            for side in ("long", "short"):
                bot = legs.get(side)
                if not bot:
                    continue
                if not cls._wait_bot_closed(bot.get("id")):
                    closed = False
            if not closed:
                logger.error(f"[HedgeRisk] 组合止盈等待平仓超时 group={group}")

            if switch:
                if closed:
                    cls._trigger_switch(group, legs, "")
                else:
                    cls._clear_switch_pending(group, "portfolio_positions_not_closed")

            cls._clear_group_naked(group, legs)
            # 重置组合与所有单对基线
            realized, _, _ = cls._group_accounting(legs, cache_seconds=1)
            for pair in cls._candidate_pairs(realized, {}, set(), legs):
                pair_state = cls._new_round(realized.get(pair, 0.0))
                if not closed:
                    pair_state["last_trigger_at"] = state.get("last_trigger_at", 0.0)
                cls._save_round(
                    f"{cls.PAIR_ROUND_PREFIX}{group}_{pair}",
                    pair_state,
                )
            portfolio_state = cls._new_round(sum(realized.values()))
            if not closed:
                portfolio_state["last_trigger_at"] = state.get("last_trigger_at", 0.0)
            cls._save_round(round_key, portfolio_state)
            return True
        finally:
            cls._release_lock(lock_key)
