# backend/app/services/position_service.py
from app.services.freqtrade_client import FreqtradeClient
import time
import sqlite3
import json
from pathlib import Path
from app.database import SessionLocal
from app.models.equity_history import EquityHistory
from app.models.profit_history import ProfitHistory
from app.models.archived_profit import ArchivedProfit
from app.models.archived_bot import ArchivedBot
from app.models.archived_trade import ArchivedTrade
from app.core import runtime
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from app.services.bot_manager import BotManager
from app.core.crypto import decrypt_account
import threading  # ★ 新增：用于并发锁

from app.services.bot_runtime import (
    get_bot_url,
    get_bot_db_path,
    get_enabled_sides,
    list_running_bots,
    list_all_bots,
)
from app.services.exchange_service import ExchangeService
from app.services.config_service import ConfigService

# =========================================================
# 缓存与锁
# =========================================================

_snapshot_cache = {}  # {(bot_id, dry_run): {"time": ts, "data": snapshot}}
_snapshot_all_cache = {}  # {dry_run: {"time": ts, "data": snapshot}}

_last_good_data = {}  # {(bot_id, side, kind): data}
_custom_data_cache = {}  # {(bot_id, side): {"time": ts, "data": {}}}

CUSTOM_DATA_CACHE_SECONDS = 3
SNAPSHOT_CACHE_SECONDS = 5
MAX_CURVE_POINTS = 500
_offline_bots_cache = {}
_price_decimals_cache = {}  # {(exchange, trading_mode, pair): decimals|None}

# ★ 新增：线程锁与正在执行的字典（防止并发击穿）
_snapshot_locks = {}  # {(bot_id, dry_run): threading.Lock()}
_snapshot_all_locks = {}  # {dry_run: threading.Lock()}


def _empty_snapshot():
    return {
        "long_balance": {},
        "short_balance": {},
        "long_status": [],
        "short_status": [],
        "long_trades": [],
        "short_trades": [],
    }


def _default_for(kind):
    if kind == "balance":
        return {}
    return []


class PositionService:

    @staticmethod
    def archive_bot_trades(bot: dict):
        """Persist closed trades and settle open positions before bot data is removed."""
        bot_id = int(bot["id"])
        closed = PositionService.get_closed_positions(bot_id=bot_id)
        open_positions = PositionService.get_open_positions(bot_id=bot_id)
        now = datetime.now(timezone.utc)
        now_ms = int(now.timestamp() * 1000)
        close_date = now.strftime("%Y-%m-%d %H:%M:%S")
        for side in ("long", "short"):
            api_trades = {
                int(trade["trade_id"]): trade
                for trade in open_positions[side]
                if trade.get("trade_id") is not None
            }
            database_trades = {
                int(trade["trade_id"]): trade
                for trade in PositionService._open_trades_from_db(bot_id, side)
            }
            database_trades.update(api_trades)
            for trade in database_trades.values():
                realized = float(trade.get("realized_profit") or 0)
                floating = float(trade.get("profit_abs") or 0)
                settled_profit = realized + floating
                trade.update({
                    "is_open": False,
                    "close_date": close_date,
                    "close_timestamp": now_ms,
                    "close_rate": trade.get("current_rate") or trade.get("close_rate"),
                    "close_profit_abs": settled_profit,
                    "profit_abs": settled_profit,
                    "realized_profit": settled_profit,
                    "exit_reason": "bot_deleted",
                })
                closed[side].append(trade)

        db = SessionLocal()
        try:
            existing = {
                (row.side, row.trade_id)
                for row in db.query(ArchivedTrade)
                .filter(ArchivedTrade.bot_id == bot_id)
                .all()
            }
            for side in ("long", "short"):
                for trade in closed[side]:
                    trade_id = trade.get("trade_id")
                    if trade_id is None or (side, int(trade_id)) in existing:
                        continue
                    db.add(ArchivedTrade(
                        bot_id=bot_id,
                        side=side,
                        trade_id=int(trade_id),
                        dry_run=bool(bot.get("dryRun")),
                        trade_data=json.dumps(trade, ensure_ascii=False),
                    ))
                    existing.add((side, int(trade_id)))
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _archived_closed_positions(bot_id: int | None = None,
                                   dry_run: bool | None = None):
        db = SessionLocal()
        try:
            query = db.query(ArchivedTrade)
            if bot_id is not None:
                query = query.filter(ArchivedTrade.bot_id == bot_id)
            if dry_run is not None:
                query = query.filter(ArchivedTrade.dry_run == dry_run)
            result = {"long": [], "short": []}
            for row in query.all():
                trade = json.loads(row.trade_data)
                trade.setdefault("bot_id", row.bot_id)
                trade.setdefault("side", row.side.upper())
                result[row.side].append(trade)
            return result
        finally:
            db.close()

    @staticmethod
    def archive_bot_profit(bot: dict):
        """Persist a bot's final cumulative profit before its trade database is removed."""
        bot_id = int(bot["id"])
        db = SessionLocal()
        try:
            archived = db.query(ArchivedProfit).filter(
                ArchivedProfit.bot_id == bot_id
            ).first()
            snapshot = PositionService.get_snapshot(bot_id=bot_id, cache_seconds=1)
            if archived:
                values = {
                    "total_profit": archived.total_profit,
                    "long_profit": archived.long_profit,
                    "short_profit": archived.short_profit,
                }
            elif PositionService._has_balance_data(snapshot):
                summary = PositionService.get_total_profit_summary(
                    snapshot=snapshot, bot_id=bot_id, dry_run=bool(bot.get("dryRun"))
                )
                values = {
                    "total_profit": summary["total_profit"],
                    "long_profit": summary["long_total_profit"],
                    "short_profit": summary["short_total_profit"],
                }
            else:
                latest = (
                    db.query(ProfitHistory)
                    .filter(ProfitHistory.bot_id == bot_id)
                    .order_by(ProfitHistory.timestamp.desc())
                    .first()
                )
                values = {
                    "total_profit": float(latest.total_profit) if latest else 0.0,
                    "long_profit": float(latest.long_profit) if latest else 0.0,
                    "short_profit": float(latest.short_profit) if latest else 0.0,
                }

            archive_time = archived.timestamp if archived else int(time.time())
            if not archived:
                archived = ArchivedProfit(
                    bot_id=bot_id,
                    account_id=bot.get("exchangeAccountId"),
                    dry_run=bool(bot.get("dryRun")),
                    timestamp=archive_time,
                    **values,
                )
                db.add(archived)

            archived_bot = db.get(ArchivedBot, bot_id)
            if not archived_bot:
                db.add(ArchivedBot(
                    bot_id=bot_id,
                    name=str(bot.get("name") or f"机器人 #{bot_id}"),
                    dry_run=bool(bot.get("dryRun")),
                ))

            final_profit_point = db.query(ProfitHistory).filter(
                ProfitHistory.bot_id == bot_id,
                ProfitHistory.timestamp == archive_time,
            ).order_by(ProfitHistory.id.desc()).first()
            if final_profit_point:
                final_profit_point.total_profit = values["total_profit"]
                final_profit_point.long_profit = values["long_profit"]
                final_profit_point.short_profit = values["short_profit"]
            else:
                db.add(ProfitHistory(
                    bot_id=bot_id,
                    timestamp=archive_time,
                    total_profit=values["total_profit"],
                    long_profit=values["long_profit"],
                    short_profit=values["short_profit"],
                ))

            final_equity_point = db.query(EquityHistory).filter(
                EquityHistory.bot_id == bot_id,
                EquityHistory.timestamp == archive_time,
            ).order_by(EquityHistory.id.desc()).first()
            if PositionService._has_balance_data(snapshot):
                summary = PositionService.get_account_summary(snapshot)
                floating = PositionService.get_floating_profit(snapshot)
                settled_wallet = summary["total_balance"] + floating["total_float"]
            else:
                latest_equity = (
                    db.query(EquityHistory)
                    .filter(EquityHistory.bot_id == bot_id)
                    .order_by(EquityHistory.timestamp.desc(), EquityHistory.id.desc())
                    .first()
                )
                settled_wallet = (
                    latest_equity.wallet + latest_equity.profit
                    if latest_equity else 0.0
                )
            if final_equity_point:
                final_equity_point.equity = round(settled_wallet, 2)
                final_equity_point.wallet = round(settled_wallet, 2)
                final_equity_point.profit = 0
            else:
                db.add(EquityHistory(
                    bot_id=bot_id,
                    timestamp=archive_time,
                    equity=round(settled_wallet, 2),
                    wallet=round(settled_wallet, 2),
                    profit=0,
                ))

            total_snapshot = PositionService.get_snapshot(cache_seconds=1)
            if PositionService._has_balance_data(total_snapshot):
                total_summary = PositionService.get_account_summary(total_snapshot)
                total_floating = PositionService.get_floating_profit(total_snapshot)
                total_values = {
                    "equity": round(
                        total_summary["total_balance"] + total_floating["total_float"], 2
                    ),
                    "wallet": total_summary["total_balance"],
                    "profit": total_floating["total_float"],
                }
            else:
                latest_total_equity = (
                    db.query(EquityHistory)
                    .filter(EquityHistory.bot_id.is_(None))
                    .order_by(EquityHistory.timestamp.desc(), EquityHistory.id.desc())
                    .first()
                )
                total_values = {
                    "equity": latest_total_equity.equity if latest_total_equity else 0.0,
                    "wallet": latest_total_equity.wallet if latest_total_equity else 0.0,
                    "profit": latest_total_equity.profit if latest_total_equity else 0.0,
                }
            total_point = db.query(EquityHistory).filter(
                EquityHistory.bot_id.is_(None),
                EquityHistory.timestamp == archive_time,
            ).order_by(EquityHistory.id.desc()).first()
            if total_point:
                total_point.equity = total_values["equity"]
                total_point.wallet = total_values["wallet"]
                total_point.profit = total_values["profit"]
            else:
                db.add(EquityHistory(
                    bot_id=None,
                    timestamp=archive_time,
                    **total_values,
                ))
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _archived_profit_summary(dry_run: bool | None = None, account_id: str | None = None):
        db = SessionLocal()
        try:
            query = db.query(ArchivedProfit)
            if dry_run is not None:
                query = query.filter(ArchivedProfit.dry_run == dry_run)
            if account_id is not None:
                query = query.filter(ArchivedProfit.account_id == str(account_id))
            rows = query.all()
            return {
                "long_closed_profit": sum(float(row.long_profit or 0) for row in rows),
                "short_closed_profit": sum(float(row.short_profit or 0) for row in rows),
                "total_closed_profit": sum(float(row.total_profit or 0) for row in rows),
            }
        finally:
            db.close()

    @staticmethod
    def _account_bot_ids(account_id, dry_run=None):
        if not account_id:
            return None
        ids = [
            bot["id"] for bot in list_all_bots(dry_run=dry_run)
            if str(bot.get("exchangeAccountId") or "") == str(account_id)
        ]
        db = SessionLocal()
        try:
            query = db.query(ArchivedProfit.bot_id).filter(
                ArchivedProfit.account_id == str(account_id)
            )
            if dry_run is not None:
                query = query.filter(ArchivedProfit.dry_run == dry_run)
            ids.extend(row[0] for row in query.all())
        finally:
            db.close()
        return list(dict.fromkeys(ids))

    @staticmethod
    def _archived_curve_points(db, bot_ids=None, dry_run=None):
        query = db.query(ArchivedProfit)
        if bot_ids is not None:
            query = query.filter(ArchivedProfit.bot_id.in_(bot_ids)) if bot_ids else query.filter(False)
        if dry_run is not None:
            query = query.filter(ArchivedProfit.dry_run == dry_run)

        points = []
        for archived in query.all():
            exists = db.query(ProfitHistory.id).filter(
                ProfitHistory.bot_id == archived.bot_id,
                ProfitHistory.timestamp == archived.timestamp,
            ).first()
            if not exists:
                points.append(ProfitHistory(
                    id=0,
                    bot_id=archived.bot_id,
                    timestamp=archived.timestamp,
                    total_profit=archived.total_profit,
                    long_profit=archived.long_profit,
                    short_profit=archived.short_profit,
                ))
        return points

    # =========================================================
    # 底层：单 bot 拉数据（带缓存 + 兜底）
    # =========================================================

    @staticmethod
    def _extract_trades(data):
        if isinstance(data, list):
            return [dict(t) for t in data]
        if isinstance(data, dict):
            trades = data.get("trades")
            if isinstance(trades, list):
                return [dict(t) for t in trades]
        return []

    @staticmethod
    def _closed_trades_from_db(bot_id: int, bot: dict, side: str):
        db_path = get_bot_db_path(bot_id, side)
        if not db_path.exists():
            return []

        rows = PositionService._read_trade_rows(db_path, is_open=False)

        result = []
        for row in rows:
            trade = dict(row)
            open_date = trade.get("open_date")
            close_date = trade.get("close_date")
            close_profit = float(trade.get("close_profit") or 0)
            result.append({
                **trade,
                "trade_id": trade["id"],
                "bot_id": bot_id,
                "side": "SHORT" if trade.get("is_short") else "LONG",
                "open_timestamp": PositionService._date_timestamp(open_date),
                "close_timestamp": PositionService._date_timestamp(close_date),
                "profit_pct": round(close_profit * 100, 2),
                "profit_abs": trade.get("close_profit_abs"),
                "price_decimals": PositionService._price_decimals(
                    bot, trade.get("pair"), side
                ),
            })
        return result

    @staticmethod
    def _date_timestamp(value):
        if not value:
            return None
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return int(parsed.timestamp() * 1000)

    @staticmethod
    def _open_trades_from_db(bot_id: int, side: str):
        db_path = get_bot_db_path(bot_id, side)
        if not db_path.exists():
            return []

        rows = PositionService._read_trade_rows(db_path, is_open=True)
        return [
            {
                **dict(row),
                "trade_id": row["id"],
                "bot_id": bot_id,
                "side": side.upper(),
                "is_open": True,
            }
            for row in rows
        ]

    @staticmethod
    def _read_trade_rows(db_path: Path, is_open: bool):
        conn = sqlite3.connect(str(db_path))
        try:
            conn.row_factory = sqlite3.Row
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='trades'"
            ).fetchone()
            if not exists:
                return []
            return conn.execute(
                "SELECT * FROM trades WHERE is_open = ?",
                (int(is_open),),
            ).fetchall()
        finally:
            conn.close()

    @staticmethod
    def _fetch_one(bot_id: int, side: str, kind: str):
        key = (bot_id, side, kind)
        now = time.time()

        # ★ 修改点：判断过期逻辑更清晰
        if bot_id in _offline_bots_cache:
            # 如果超过 30 秒，清除缓存，允许重试
            if now - _offline_bots_cache[bot_id] > 30:
                _offline_bots_cache.pop(bot_id, None)
            else:
                # 未超过 30 秒，直接返回缓存
                return _last_good_data.get(key, _default_for(kind))

        try:
            url = get_bot_url(bot_id, side)
            if not FreqtradeClient.is_freqtrade_alive(url):
                _offline_bots_cache[bot_id] = now
                raise Exception("bot offline")

            # 如果检测成功，清除 offline 标记
            _offline_bots_cache.pop(bot_id, None)

            if kind == "balance":
                data = FreqtradeClient.get_balance(url)
            elif kind == "status":
                data = FreqtradeClient.get_status(url)
            elif kind == "trades":
                data = FreqtradeClient.get_trades(url)
            else:
                raise ValueError(f"unknown kind {kind}")

            if data:
                _last_good_data[key] = data
            return data

        except Exception as e:
            print(f"[position] fetch error bot={bot_id} side={side} kind={kind}: {e}")
            return _last_good_data.get(key, _default_for(kind))

    @staticmethod
    def _build_snapshot_single(bot_id: int) -> dict:
        bot = BotManager.get(bot_id)
        if not bot:
            return _empty_snapshot()

        snap = _empty_snapshot()
        sides = get_enabled_sides(bot)

        tasks = []
        with ThreadPoolExecutor(max_workers=6) as executor:
            for side in sides:
                for kind in ("balance", "status", "trades"):
                    tasks.append(
                        (side, kind, executor.submit(PositionService._fetch_one, bot_id, side, kind))
                    )

            for side, kind, future in tasks:
                snap[f"{side}_{kind}"] = future.result()

        return snap

    # =========================================================
    # 对外：snapshot（带防击穿锁优化）
    # =========================================================

    @staticmethod
    def get_snapshot(bot_id: int | None = None, cache_seconds: int = SNAPSHOT_CACHE_SECONDS,
                     dry_run: bool | None = None, account_id: str | None = None):
        now = time.time()

        # 强制最低 1 秒微缓存，防止高频轮询
        cache_seconds = max(cache_seconds, 1)

        if bot_id is not None:
            cache_key = (bot_id, dry_run)
            # 1. 快速路径：检查缓存
            cached = _snapshot_cache.get(cache_key)
            if cached and now - cached["time"] < cache_seconds:
                return cached["data"]

            # 2. 慢速路径：加锁获取
            if cache_key not in _snapshot_locks:
                _snapshot_locks[cache_key] = threading.Lock()

            with _snapshot_locks[cache_key]:
                # 双重检查（Double-Check）：等锁的期间可能别人已经拉取完了
                cached = _snapshot_cache.get(cache_key)
                now = time.time()
                if cached and now - cached["time"] < cache_seconds:
                    return cached["data"]

                # 真正去请求 Freqtrade
                snap = PositionService._build_snapshot_single(bot_id)
                _snapshot_cache[cache_key] = {"time": now, "data": snap}
                return snap

        # 聚合模式
        cache_key = (dry_run, account_id)
        cached_all = _snapshot_all_cache.get(cache_key)
        if cached_all and now - cached_all["time"] < cache_seconds:
            return cached_all["data"]

        if cache_key not in _snapshot_all_locks:
            _snapshot_all_locks[cache_key] = threading.Lock()
        with _snapshot_all_locks[cache_key]:
            cached_all = _snapshot_all_cache.get(cache_key)
            now = time.time()
            if cached_all and now - cached_all["time"] < cache_seconds:
                return cached_all["data"]

            agg = _empty_snapshot()
            bots = list_running_bots(dry_run=dry_run)
            if account_id:
                bots = [
                    bot for bot in bots
                    if str(bot.get("exchangeAccountId") or "") == str(account_id)
                ]
            for bot in bots:
                snap = PositionService.get_snapshot(
                    bot_id=bot["id"], cache_seconds=cache_seconds, dry_run=dry_run
                )

                for side in ("long", "short"):
                    status_list = PositionService._extract_trades(snap.get(f"{side}_status"))
                    trades_list = PositionService._extract_trades(snap.get(f"{side}_trades"))

                    for t in status_list:
                        t.setdefault("bot_id", bot["id"])
                    for t in trades_list:
                        t.setdefault("bot_id", bot["id"])

                    agg[f"{side}_balance"] = PositionService._merge_balance(
                        agg[f"{side}_balance"],
                        snap.get(f"{side}_balance") or {},
                    )
                    agg[f"{side}_status"].extend(status_list)
                    agg[f"{side}_trades"].extend(trades_list)

            _snapshot_all_cache[cache_key] = {"time": now, "data": agg}
            return agg


    @staticmethod
    def _merge_balance(acc: dict, incoming: dict) -> dict:
        if not incoming:
            return acc
        if not acc:
            return json.loads(json.dumps(incoming))

        acc_cur = {c["currency"]: c for c in acc.get("currencies", [])}
        for c in incoming.get("currencies", []):
            code = c["currency"]
            if code in acc_cur:
                acc_cur[code]["free"] = float(acc_cur[code].get("free", 0) or 0) + float(c.get("free", 0) or 0)
                acc_cur[code]["balance"] = float(acc_cur[code].get("balance", 0) or 0) + float(c.get("balance", 0) or 0)
                acc_cur[code]["used"] = float(acc_cur[code].get("used", 0) or 0) + float(c.get("used", 0) or 0)
            else:
                acc_cur[code] = json.loads(json.dumps(c))

        acc["currencies"] = list(acc_cur.values())
        return acc

    # =========================================================
    # ROI levels：从 bots 表读
    # =========================================================

    @staticmethod
    def _get_roi_levels(bot_id: int, side: str):

        bot = BotManager.get(bot_id)
        if not bot:
            return []

        # DCA 前端只提交 longConfig（shortConfig 恒为空），空侧回退到 longConfig
        cfg = bot.get(f"{side}Config") or bot.get("longConfig") or {}
        if not isinstance(cfg, dict):
            return []

        return (cfg.get("tp", {}) or {}).get("roi_levels", []) or []

    @staticmethod
    def _current_roi(holding_minutes, roi_levels):
        """根据持仓分钟数，从 roi_levels 里挑出当前档位对应的 roi(%)"""
        roi = 0
        for level in sorted(roi_levels, key=lambda x: x.get("minutes", 0)):
            if holding_minutes >= level.get("minutes", 0):
                roi = level.get("roi", 0)
        return roi

    # =========================================================
    # 网格机器人：目标止盈 = 预计下次减仓价对应的收益率
    # =========================================================

    @staticmethod
    def _f(value, default=0.0):
        try:
            f = float(value)
        except (TypeError, ValueError):
            return default
        if f != f or f in (float("inf"), float("-inf")):
            return default
        return f

    @staticmethod
    def _stored_json(value):
        """trade_custom_data 里的值可能是 JSON 字符串、Python repr 或已解析对象"""
        if isinstance(value, str):
            s = value.strip()
            if s.startswith("[") or s.startswith("{"):
                try:
                    return json.loads(s)
                except Exception:
                    return s
            return s
        return value

    @staticmethod
    def _bot_exchange_ctx(bot, side=None):
        """解析 bot 的交易所名与交易模式（futures/spot），供精度查询使用。"""
        exchange = None
        trading_mode = None
        acct = (bot or {}).get("exchangeAccountJson") or {}
        if isinstance(acct, dict):
            exchange = acct.get("exchange")
        bot_id = (bot or {}).get("id")
        if bot_id:
            try:
                cfg_path = ConfigService.config_path(int(bot_id), side or "long")
                if cfg_path.exists():
                    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                    if not exchange:
                        exchange = (cfg.get("exchange") or {}).get("name")
                    trading_mode = cfg.get("trading_mode") or trading_mode
            except Exception:
                pass
        return exchange or "binance", (trading_mode or "futures")

    @staticmethod
    def _price_decimals(bot, pair, side=None):
        """交易对 tick 精度对应的小数位数；无法解析返回 None。"""
        if not pair:
            return None
        exchange, mode = PositionService._bot_exchange_ctx(bot, side)
        key = (exchange, mode, pair)
        if key not in _price_decimals_cache:
            try:
                _price_decimals_cache[key] = ExchangeService.get_price_decimals(
                    pair, trading_mode=mode, exchange=exchange
                )
            except Exception:
                _price_decimals_cache[key] = None
        return _price_decimals_cache[key]

    @staticmethod
    def get_price_decimals(bot_id: int, pair: str, side: str | None = None):
        """公开接口：按 bot 解析交易对价格小数位（tick 精度）。"""
        bot = BotManager.get(bot_id)
        if not bot:
            return None
        return PositionService._price_decimals(bot, pair, side)

    @staticmethod
    def _round_price(value, decimals):
        """按 tick 精度舍入；decimals 为 None 时退回 8 位。"""
        try:
            v = float(value)
        except (TypeError, ValueError):
            return value
        if decimals is None:
            return round(v, 8)
        return round(v, int(decimals))

    @staticmethod
    def _grid_cfg(bot):
        cfg = (bot or {}).get("gridConfig") or {}
        if not isinstance(cfg, dict):
            return {}
        inner = cfg.get("grid")
        return inner if isinstance(inner, dict) else cfg

    @staticmethod
    def _grid_levels_list(lower, upper, count, algo):
        """与 GridBotBase._build_grid_levels 保持一致：区间等分参考线（含上下边界）"""
        if count <= 0 or upper <= lower or lower <= 0:
            return []
        if algo == "geometric":
            try:
                ratio = (upper / lower) ** (1.0 / count)
                return [lower * (ratio ** i) for i in range(count + 1)]
            except Exception:
                return []
        step = (upper - lower) / count
        return [lower + step * i for i in range(count + 1)]

    @staticmethod
    def _grid_step(lower, upper, count, algo):
        """与 GridBotBase._get_grid_step_for_bounds 保持一致"""
        if count <= 0 or upper <= lower or lower <= 0:
            return 0.0
        if algo == "geometric":
            try:
                ratio = (upper / lower) ** (1.0 / count)
                return lower * (ratio - 1.0)
            except Exception:
                return 0.0
        return (upper - lower) / count

    @staticmethod
    def _grid_step_at_price(lower, upper, count, algo, price):
        """与 GridBotBase._grid_step_at_price 一致：等比网格按该格价格取步长。"""
        step = PositionService._grid_step(lower, upper, count, algo)
        if step <= 0 or str(algo).lower() != "geometric" or count <= 0 or price <= 0:
            return step
        try:
            ratio = (upper / lower) ** (1.0 / count)
            return price * (ratio - 1.0) if ratio > 1 else 0.0
        except Exception:
            return step

    @staticmethod
    def _grid_mode(g: dict) -> str:
        """classic / scalping / follow；旧配置没有 grid_mode 时按 tp 推导。"""
        mode = str((g or {}).get("grid_mode") or "").strip().lower()
        if mode in ("classic", "scalping", "follow"):
            return mode
        return "scalping" if PositionService._f((g or {}).get("tp_per_grid_pct")) > 0 else "classic"

    @staticmethod
    def _effective_tp_pct(g: dict) -> float:
        """经典网格强制 0；其余模式使用配置的百分比（缺失时默认 0.5）。"""
        if PositionService._grid_mode(g) == "classic":
            return 0.0
        tp_pct = PositionService._f((g or {}).get("tp_per_grid_pct"))
        return tp_pct if tp_pct > 0 else 0.5

    @staticmethod
    def _grid_reduce_distance(anchor, step, tp_pct) -> float:
        """统一止盈距离：tp_per_grid_pct > 0 用锚点百分比，否则用网格步长。
        与 GridBotBase._grid_reduce_distance 保持完全一致。"""
        try:
            a = float(anchor)
        except (TypeError, ValueError):
            return 0.0
        try:
            p = float(tp_pct)
        except (TypeError, ValueError):
            p = 0.0
        if a > 0 and p > 0:
            return a * p / 100.0
        try:
            s = float(step)
        except (TypeError, ValueError):
            return 0.0
        return s if s > 0 else 0.0

    @staticmethod
    def _grid_next_reduce(anchor, step, tp_pct, is_short: bool) -> float:
        """减仓触发价 = 锚点 ∓ 统一止盈距离（空头向下、多头向上）。"""
        distance = PositionService._grid_reduce_distance(anchor, step, tp_pct)
        if distance <= 0:
            return 0.0
        try:
            a = float(anchor)
        except (TypeError, ValueError):
            return 0.0
        return a - distance if is_short else a + distance

    @staticmethod
    def _grid_reduce_chain(anchor, step, tp_pct, is_short: bool, count: int, lo: float, hi: float):
        """按统一止盈口径展开减仓链：百分比模式逐格复利，步长模式等距。"""
        levels = []
        try:
            p = float(anchor)
            pct = float(tp_pct)
        except (TypeError, ValueError):
            return levels
        limit = max(0, int(count)) + 2
        if pct > 0:
            while len(levels) < limit:
                d = PositionService._grid_reduce_distance(p, step, pct)
                if d <= 0:
                    break
                p = p - d if is_short else p + d
                if is_short and p < lo:
                    break
                if not is_short and p > hi:
                    break
                levels.append(p)
        else:
            try:
                s = float(step)
            except (TypeError, ValueError):
                return levels
            p = p - s if is_short else p + s
            while len(levels) < limit:
                if is_short and p < lo:
                    break
                if not is_short and p > hi:
                    break
                levels.append(p)
                p = p - s if is_short else p + s
        return levels

    @staticmethod
    def _grid_slot_reduce_levels(positions, step, tp_pct, is_short: bool, lo: float, hi: float,
                                 lower=0.0, upper=0.0, count=0, algo="arithmetic"):
        """每个持仓格自己的止盈价（与 GridBotBase._grid_slot_reduce_targets 同口径）。
        lo/hi 仅保留参数兼容，不再过滤：策略实际触发不按网格边界裁剪。"""
        levels = []
        for val in (positions or {}).values():
            if not isinstance(val, dict):
                continue
            entry = PositionService._f(val.get("entry"))
            qty = PositionService._f(val.get("qty"))
            if entry <= 0 or qty <= 0:
                continue
            slot_step = PositionService._grid_step_at_price(
                lower, upper, count, algo, entry
            ) if lower > 0 and upper > lower else step
            target = PositionService._grid_next_reduce(
                entry, slot_step, tp_pct, is_short
            )
            if target <= 0:
                continue
            levels.append(target)
        return sorted({round(v, 10) for v in levels})

    @staticmethod
    def _grid_newest_slot_reduce(positions, step, tp_pct, is_short: bool,
                                 lower=0.0, upper=0.0, count=0, algo="arithmetic") -> float:
        """最新剩余格自己的止盈价；无持仓格时返回 0。"""
        best_idx = None
        best_entry = 0.0
        for key, val in (positions or {}).items():
            if not isinstance(val, dict):
                continue
            try:
                idx = int(key)
                entry = PositionService._f(val.get("entry"))
                qty = PositionService._f(val.get("qty"))
            except (TypeError, ValueError):
                continue
            if entry > 0 and qty > 0 and (best_idx is None or idx > best_idx):
                best_idx = idx
                best_entry = entry
        if best_entry <= 0:
            return 0.0
        slot_step = PositionService._grid_step_at_price(
            lower, upper, count, algo, best_entry
        ) if lower > 0 and upper > lower else step
        return PositionService._grid_next_reduce(
            best_entry, slot_step, tp_pct, is_short
        )

    @staticmethod
    def _grid_tp_roi(trade: dict, custom: dict, bot: dict, side: str):
        """网格持仓的下次减仓价 = 锚点 ∓ 统一止盈距离。
        收益率按 freqtrade profit_pct 口径估算：(减仓价/open_rate - 1) * 杠杆。"""
        try:
            positions = PositionService._stored_json(custom.get("grid_positions"))
            if not isinstance(positions, dict) or not positions:
                return None

            g = PositionService._grid_cfg(bot)
            lower = PositionService._f(custom.get("grid_dyn_lower"))
            upper = PositionService._f(custom.get("grid_dyn_upper"))
            if not (lower > 0 and upper > lower):
                lower = PositionService._f(g.get("lower_price"))
                upper = PositionService._f(g.get("upper_price"))
            count = int(PositionService._f(g.get("grid_count"), 0))
            step = PositionService._grid_step(
                lower, upper, count, str(g.get("spacing_algo", "arithmetic"))
            )
            if step <= 0:
                return None

            is_short = side == "short"
            anchor = PositionService._grid_anchor_price(custom, positions, trade)
            if anchor <= 0:
                return None
            anchor_step = PositionService._grid_step_at_price(
                lower, upper, count, str(g.get("spacing_algo", "arithmetic")), anchor
            )
            next_reduce = PositionService._grid_next_reduce(
                anchor, anchor_step, PositionService._effective_tp_pct(g), is_short
            )
            if next_reduce <= 0:
                return None
            open_rate = PositionService._f(trade.get("open_rate"))
            if open_rate <= 0:
                return None
            leverage = PositionService._f(trade.get("leverage"), 1.0) or 1.0
            if is_short:
                return (1.0 - next_reduce / open_rate) * leverage * 100.0
            return (next_reduce / open_rate - 1.0) * leverage * 100.0
        except Exception:
            return None

    # =========================================================
    # 网格机器人：各持仓交易对的预期加仓/减仓价位线
    # =========================================================

    @staticmethod
    def _grid_anchor_price(custom: dict, positions: dict, trade: dict) -> float:
        """减仓锚点 = 下一剩余格 entry（LIFO 最新一格）；无持仓格时回退
        grid_last_fill_price / open_rate。与 GridBotBase._grid_anchor_price 一致。"""
        reduce_anchor = PositionService._f(custom.get("grid_reduce_anchor_price"))
        best_idx = None
        best_entry = 0.0
        for key, val in (positions or {}).items():
            if not isinstance(val, dict):
                continue
            try:
                idx = int(key)
                entry = PositionService._f(val.get("entry"))
                qty = PositionService._f(val.get("qty"))
            except (TypeError, ValueError):
                continue
            if entry > 0 and qty > 0 and (best_idx is None or idx > best_idx):
                best_idx = idx
                best_entry = entry
        if best_entry > 0:
            if reduce_anchor > 0 and abs(reduce_anchor - best_entry) <= max(
                1e-8, best_entry * 1e-9
            ):
                return reduce_anchor
            return best_entry
        last_fill = PositionService._f(custom.get("grid_last_fill_price"))
        if last_fill > 0:
            return last_fill
        return PositionService._f(trade.get("open_rate"))

    @staticmethod
    def _grid_add_anchor_price(custom: dict, positions: dict, trade: dict) -> float:
        """加仓链锚点 = grid_add_anchor_price；缺失时回退减仓锚点（最新剩余格）。
        与 GridBotBase 保持一致：加仓锚点独立，减仓按每格 entry 独立计算。"""
        add_anchor = PositionService._f(custom.get("grid_add_anchor_price"))
        if add_anchor > 0:
            return add_anchor
        return PositionService._grid_anchor_price(custom, positions, trade)

    @staticmethod
    def get_grid_levels(bot_id: int, dry_run: bool | None = None):
        """按 GridBotBase 锚定跟踪网格逻辑计算每个持仓交易对的预期加仓/减仓价位链。

        锚点 = 下一剩余格 entry（LIFO 最新一格），不是最近成交价；
        多头：加仓链 add_anchor-step 向下、减仓链按每格 entry 独立计算止盈价；
        空头镜像。加仓链始终返回：策略加仓不受 trailing_up/trailing_down 控制，
        trailing 仅决定区间是否跟随价格平移。
        """
        bot = BotManager.get(bot_id)
        if not bot or (bot.get("strategyType") or "dca") != "grid":
            return []

        snapshot = PositionService.get_snapshot(bot_id=bot_id, dry_run=dry_run)
        g = PositionService._grid_cfg(bot)
        count = int(PositionService._f(g.get("grid_count"), 0))
        algo = str(g.get("spacing_algo", "arithmetic")).lower()

        result = []
        for side in ("long", "short"):
            trades = PositionService._extract_trades(snapshot.get(f"{side}_status"))
            if not trades:
                continue
            custom_map = PositionService._load_custom_data(
                [t.get("trade_id") for t in trades if t.get("trade_id")],
                get_bot_db_path(bot_id, side),
                cache_key=(bot_id, side),
            )
            is_short = side == "short"

            for t in trades:
                pair = t.get("pair")
                if not pair:
                    continue
                # ★ tick 精度：图表线/预览价按交易所 PRICE_FILTER 小数位渲染
                price_decimals = PositionService._price_decimals(bot, pair, side)
                custom = custom_map.get(t.get("trade_id")) or {}
                positions = PositionService._stored_json(custom.get("grid_positions"))
                if not isinstance(positions, dict) or not positions:
                    continue

                lower = PositionService._f(custom.get("grid_dyn_lower"))
                upper = PositionService._f(custom.get("grid_dyn_upper"))
                if not (lower > 0 and upper > lower):
                    lower = PositionService._f(g.get("lower_price"))
                    upper = PositionService._f(g.get("upper_price"))
                step = PositionService._grid_step(lower, upper, count, algo)
                if step <= 0:
                    continue

                anchor = PositionService._grid_anchor_price(custom, positions, t)
                if anchor <= 0:
                    continue
                add_anchor = PositionService._grid_add_anchor_price(custom, positions, t)
                if add_anchor <= 0:
                    add_anchor = anchor

                # ★ 动态加仓步长：与 GridBotBase._grid_add_step_mult 同口径，
                #   mult = 1 + factor * streak^1.5，仅加仓链使用，减仓链不变
                add_step = PositionService._grid_step_at_price(
                    lower, upper, count, algo, add_anchor
                )
                if add_step <= 0:
                    add_step = step
                if bool(g.get("dynamic_step_enable")):
                    try:
                        streak = int(float(custom.get("grid_add_streak") or 0))
                    except (TypeError, ValueError):
                        streak = 0
                    if streak > 0:
                        try:
                            factor = float(g.get("dynamic_step_factor", 0.2) or 0.0)
                        except (TypeError, ValueError):
                            factor = 0.2
                        if factor > 0:
                            add_step = step * (1.0 + factor * (streak ** 1.5))

                lo = lower if lower > 0 else 0.0
                hi = upper if upper > 0 else float("inf")
                add_chain = []
                if is_short:
                    p = add_anchor + add_step
                    for _ in range(count + 2):
                        if p > hi:
                            break
                        add_chain.append(p)
                        p += add_step
                else:
                    p = add_anchor - add_step
                    for _ in range(count + 2):
                        if p < lo:
                            break
                        add_chain.append(p)
                        p -= add_step
                add_lines = add_chain

                tp_pct = PositionService._effective_tp_pct(g)
                reduce_lines = PositionService._grid_slot_reduce_levels(
                    positions, step, tp_pct, is_short, lo, hi,
                    lower=lower, upper=upper, count=count, algo=algo,
                )

                # 实际减仓次数 ≈ 有效格位数（每次减仓一格量、LIFO 扣最新格，
                # 价格单边走完链条即可全平）；合并格等边界情况为近似值
                actual_reduce_count = sum(
                    1 for v in positions.values()
                    if isinstance(v, dict)
                    and PositionService._f(v.get("entry")) > 0
                    and PositionService._f(v.get("qty")) > 0
                )
                # 下一次减仓价 = 最新剩余格自己的止盈价。
                next_reduce = PositionService._grid_newest_slot_reduce(
                    positions, step, tp_pct, is_short,
                    lower=lower, upper=upper, count=count, algo=algo,
                )
                grid_lines = PositionService._grid_levels_list(lower, upper, count, algo)
                result.append({
                    "pair": pair,
                    "side": side,
                    "price_decimals": price_decimals,
                    "anchor": PositionService._round_price(anchor, price_decimals),
                    "lower": lower,
                    "upper": upper,
                    "next_reduce": (
                        PositionService._round_price(next_reduce, price_decimals)
                        if next_reduce else None
                    ),
                    "actual_reduce_count": actual_reduce_count,
                    "grid_lines": [
                        PositionService._round_price(v, price_decimals) for v in grid_lines
                    ],
                    "add_lines": sorted({
                        PositionService._round_price(v, price_decimals) for v in add_lines
                    }),
                    "reduce_lines": sorted({
                        PositionService._round_price(v, price_decimals) for v in reduce_lines
                    }),
                })
        return result

    # =========================================================
    # 时间计算
    # =========================================================

    @staticmethod
    def _holding_minutes(open_date_str):
        try:
            open_time = datetime.fromisoformat(open_date_str)
            if open_time.tzinfo is None:
                open_time = open_time.replace(tzinfo=timezone.utc)
            now = datetime.now(timezone.utc)
            return int((now - open_time).total_seconds() / 60)
        except Exception as e:
            print("holding_minutes error:", open_date_str, e)
            return 0

    @staticmethod
    def _holding_minutes_from_ts(ts):
        try:
            if ts is None:
                return 0
            if isinstance(ts, (int, float)):
                ts = float(ts)
                if ts > 1e12:
                    ts = ts / 1000.0
                open_time = datetime.fromtimestamp(ts, tz=timezone.utc)
            else:
                open_time = datetime.fromisoformat(str(ts))
                if open_time.tzinfo is None:
                    open_time = open_time.replace(tzinfo=timezone.utc)
            now = datetime.now(timezone.utc)
            return int((now - open_time).total_seconds() / 60)
        except Exception as e:
            print("holding_minutes_from_ts error:", ts, e)
            return 0

    # =========================================================
    # 当前持仓（支持 bot_id）
    # =========================================================

    @staticmethod
    def get_open_positions(bot_id: int | None = None, dry_run: bool | None = None):
        if bot_id is None:
            # 聚合
            all_long, all_short = [], []
            for bot in list_all_bots(dry_run=dry_run):
                if bot.get("status") == "draft":
                    continue
                pos = PositionService.get_open_positions(bot_id=bot["id"], dry_run=dry_run)
                for t in pos["long"]:
                    t.setdefault("bot_id", bot["id"])
                for t in pos["short"]:
                    t.setdefault("bot_id", bot["id"])
                all_long.extend(pos["long"])
                all_short.extend(pos["short"])
            return {"long": all_long, "short": all_short}

        snapshot = PositionService.get_snapshot(bot_id=bot_id, dry_run=dry_run)

        bot = BotManager.get(bot_id)
        is_grid = ((bot or {}).get("strategyType") or "dca") == "grid"

        long_roi_levels = PositionService._get_roi_levels(bot_id, "long")
        short_roi_levels = PositionService._get_roi_levels(bot_id, "short")

        long_trades = PositionService._extract_trades(snapshot["long_status"])
        short_trades = PositionService._extract_trades(snapshot["short_status"])

        # 从 sqlite 补 last_tp_time
        long_custom = PositionService._load_custom_data(
            [t.get("trade_id") for t in long_trades if t.get("trade_id")],
            get_bot_db_path(bot_id, "long"),
            cache_key=(bot_id, "long"),
        )
        short_custom = PositionService._load_custom_data(
            [t.get("trade_id") for t in short_trades if t.get("trade_id")],
            get_bot_db_path(bot_id, "short"),
            cache_key=(bot_id, "short"),
        )

        def _attach(trades, custom_map):
            for t in trades:
                tid = t.get("trade_id")
                c = custom_map.get(tid, {})
                if c.get("last_tp_time"):
                    t["last_tp_time"] = c["last_tp_time"]

        _attach(long_trades, long_custom)
        _attach(short_trades, short_custom)

        def _pick_base_ts(trade):
            last_tp = trade.get("last_tp_time")
            if last_tp:
                try:
                    return float(last_tp)
                except Exception:
                    pass
            ts = trade.get("open_timestamp") or trade.get("open_fill_timestamp")
            if ts:
                try:
                    return float(ts)
                except Exception:
                    pass
            return trade.get("open_date")

        def _enrich(trades, roi_levels, custom_map, side):
            for t in trades:
                # ★ tick 精度小数位，前端价格列按此渲染
                t["price_decimals"] = PositionService._price_decimals(
                    bot, t.get("pair"), side
                )
                base_ts = _pick_base_ts(t)
                round_minutes = (
                    PositionService._holding_minutes_from_ts(base_ts)
                    if base_ts and not isinstance(base_ts, str)
                    else PositionService._holding_minutes(base_ts)
                )
                total_minutes = PositionService._holding_minutes(t.get("open_date"))
                t["holding_minutes"] = total_minutes
                t["round_minutes"] = round_minutes
                if is_grid:
                    t["tp_roi"] = PositionService._grid_tp_roi(
                        t, custom_map.get(t.get("trade_id"), {}), bot, side
                    )
                else:
                    t["tp_roi"] = PositionService._current_roi(round_minutes, roi_levels)
                t["strategy_type"] = (bot or {}).get("strategyType") or "dca"
                t.setdefault("bot_id", bot_id)

        _enrich(long_trades, long_roi_levels, long_custom, "long")
        _enrich(short_trades, short_roi_levels, short_custom, "short")

        return {"long": long_trades, "short": short_trades}

    @staticmethod
    def _load_custom_data(trade_ids, db_path, cache_key=None):
        if not trade_ids or not db_path:
            return {}

        if cache_key:
            cache = _custom_data_cache.get(cache_key)
            if cache and time.time() - cache["time"] < CUSTOM_DATA_CACHE_SECONDS:
                cached = cache["data"]
                return {tid: cached.get(tid, {}) for tid in trade_ids}

        result = {tid: {} for tid in trade_ids}

        try:
            conn = sqlite3.connect(db_path, timeout=5)
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()
            placeholders = ",".join("?" * len(trade_ids))
            cur.execute(
                f"SELECT ft_trade_id, cd_key, cd_type, cd_value "
                f"FROM trade_custom_data WHERE ft_trade_id IN ({placeholders})",
                list(trade_ids),
            )
            for row in cur.fetchall():
                tid = row["ft_trade_id"]
                key = row["cd_key"]
                ctype = row["cd_type"]
                raw = row["cd_value"]
                if raw is None:
                    continue
                result.setdefault(tid, {})[key] = PositionService._decode_custom_value(ctype, raw)
            conn.close()
        except Exception as e:
            print("[PositionService] load custom_data error:", e)

        if cache_key:
            _custom_data_cache[cache_key] = {"time": time.time(), "data": result}

        return result

    @staticmethod
    def _decode_custom_value(ctype, raw):
        try:
            if ctype == "int":
                return int(float(raw))
            if ctype == "float":
                return float(raw)
            if ctype == "bool":
                return str(raw).lower() in ("1", "true", "t", "yes", "y")
            if ctype in ("json", "dict", "list"):
                return json.loads(raw)
            if ctype == "str":
                return raw
        except Exception:
            pass
        try:
            return json.loads(raw)
        except Exception:
            return raw

    # =========================================================
    # 计数 / 余额 / 利润
    # =========================================================

    @staticmethod
    def get_position_count(bot_id: int | None = None, dry_run: bool | None = None):
        if bot_id is None:
            all_positions = PositionService.get_all_positions(dry_run=dry_run)
            long_cnt = sum(1 for p in all_positions if p.get("side") == "LONG")
            short_cnt = sum(1 for p in all_positions if p.get("side") == "SHORT")
            return {"long": long_cnt, "short": short_cnt, "total": long_cnt + short_cnt}

        snapshot = PositionService.get_snapshot(bot_id=bot_id, dry_run=dry_run)
        long_positions = PositionService._extract_trades(snapshot["long_status"])
        short_positions = PositionService._extract_trades(snapshot["short_status"])
        return {
            "long": len(long_positions),
            "short": len(short_positions),
            "total": len(long_positions) + len(short_positions),
        }

    @staticmethod
    def get_account_summary(snapshot=None, bot_id: int | None = None, dry_run: bool | None = None,
                            account_id: str | None = None):
        if snapshot is None:
            snapshot = PositionService.get_snapshot(bot_id=bot_id, dry_run=dry_run, account_id=account_id)

        long_balance = snapshot["long_balance"]
        short_balance = snapshot["short_balance"]

        long_available = short_available = 0.0
        long_total = short_total = 0.0

        for item in long_balance.get("currencies", []):
            if item.get("currency") == "USDT":
                long_available = float(item.get("free", 0) or 0)
                long_total = float(item.get("balance", 0) or 0)

        for item in short_balance.get("currencies", []):
            if item.get("currency") == "USDT":
                short_available = float(item.get("free", 0) or 0)
                short_total = float(item.get("balance", 0) or 0)

        long_positions = PositionService._extract_trades(snapshot["long_status"])
        short_positions = PositionService._extract_trades(snapshot["short_status"])

        long_margin = sum(float(t.get("stake_amount", 0) or 0) for t in long_positions)
        short_margin = sum(float(t.get("stake_amount", 0) or 0) for t in short_positions)

        used_margin = long_margin + short_margin
        total_balance = long_total + short_total
        available_balance = total_balance - used_margin

        if dry_run is False:
            live_balance = PositionService._get_live_exchange_balance(
                bot_id=bot_id,
                account_id=account_id,
            )
            if live_balance is not None:
                total_balance = live_balance["total"]
                available_balance = live_balance["free"] - used_margin
                long_available = available_balance
                short_available = 0.0

        return {
            "total_balance": round(total_balance, 2),
            "available_balance": round(available_balance, 2),
            "used_margin": round(used_margin, 2),
            "long_margin": round(long_margin, 2),
            "short_margin": round(short_margin, 2),
            "long_available": round(long_available, 2),
            "short_available": round(short_available, 2),
        }

    @staticmethod
    def _get_live_exchange_balance(bot_id=None, account_id=None):
        bots = list_all_bots(dry_run=False)
        if bot_id is not None:
            bots = [bot for bot in bots if bot.get("id") == bot_id]
        accounts = {}
        for bot in bots:
            # BotManager.get 已解密，此处再兜底解密（覆盖绕过 _normalize 的调用方）
            account = decrypt_account(bot.get("exchangeAccountJson") or {})
            if (
                account.get("exchange")
                and (account_id is None or str(bot.get("exchangeAccountId") or "") == str(account_id))
                and account.get("apiKey")
                and account.get("apiSecret")
            ):
                key = (
                    account["exchange"], account["apiKey"],
                    account["apiSecret"], account.get("passphrase", "")
                )
                accounts[key] = account
        if not accounts:
            return None
        total = free = used = 0.0
        failed = False
        for account in accounts.values():
            try:
                wallets = ExchangeService.get_account_wallets(
                    account["exchange"], account["apiKey"],
                    account["apiSecret"], account.get("passphrase", "")
                )
                for balance in wallets.values():
                    total += balance["total"]
                    free += balance["free"]
                    used += balance["used"]
            except Exception as exc:
                failed = True
                print(f"[position] live balance lookup failed: {exc}")
        if failed:
            return None
        return {"total": total, "free": free, "used": used}

    @staticmethod
    def get_floating_profit(snapshot=None, long_positions=None, short_positions=None,
                            bot_id: int | None = None, dry_run: bool | None = None,
                            account_id: str | None = None):
        if snapshot is None:
            snapshot = PositionService.get_snapshot(bot_id=bot_id, dry_run=dry_run, account_id=account_id)
        if long_positions is None:
            long_positions = PositionService._extract_trades(snapshot["long_status"])
        if short_positions is None:
            short_positions = PositionService._extract_trades(snapshot["short_status"])

        long_float = 0.0
        for t in long_positions:
            p = t.get("profit_abs")
            if p is None:
                try:
                    p = (float(t.get("current_rate", 0)) - float(t.get("open_rate", 0))) * abs(
                        float(t.get("amount", 0)))
                except Exception:
                    p = 0.0
            long_float += float(p or 0)

        short_float = 0.0
        for t in short_positions:
            p = t.get("profit_abs")
            if p is None:
                try:
                    p = (float(t.get("open_rate", 0)) - float(t.get("current_rate", 0))) * abs(
                        float(t.get("amount", 0)))
                except Exception:
                    p = 0.0
            short_float += float(p or 0)

        return {
            "long_float": round(long_float, 2),
            "short_float": round(short_float, 2),
            "total_float": round(long_float + short_float, 2),
        }

    @staticmethod
    def get_closed_profit_summary(snapshot=None, long_trades=None, short_trades=None,
                                  long_status=None, short_status=None, bot_id: int | None = None,
                                  dry_run: bool | None = None, account_id: str | None = None):
        if snapshot is None:
            snapshot = PositionService.get_snapshot(bot_id=bot_id, dry_run=dry_run, account_id=account_id)
        if long_trades is None:
            long_trades = PositionService._extract_trades(snapshot["long_trades"])
        if short_trades is None:
            short_trades = PositionService._extract_trades(snapshot["short_trades"])
        if long_status is None:
            long_status = PositionService._extract_trades(snapshot["long_status"])
        if short_status is None:
            short_status = PositionService._extract_trades(snapshot["short_status"])

        long_open_realized = sum(float(t.get("realized_profit", 0) or 0) for t in long_status)
        short_open_realized = sum(float(t.get("realized_profit", 0) or 0) for t in short_status)

        long_closed = sum(
            float(t.get("close_profit_abs", 0) or 0) for t in long_trades if not t.get("is_open", True)
        )
        short_closed = sum(
            float(t.get("close_profit_abs", 0) or 0) for t in short_trades if not t.get("is_open", True)
        )

        long_profit = long_open_realized + long_closed
        short_profit = short_open_realized + short_closed

        # Deleted bots no longer have a Freqtrade database to contribute trades.
        # Keep their final cumulative result in the account-level total.
        if bot_id is None:
            archived = PositionService._archived_profit_summary(
                dry_run=dry_run, account_id=account_id
            )
            long_profit += archived["long_closed_profit"]
            short_profit += archived["short_closed_profit"]

        return {
            "long_closed_profit": round(long_profit, 2),
            "short_closed_profit": round(short_profit, 2),
            "total_closed_profit": round(long_profit + short_profit, 2),
        }

    @staticmethod
    def get_closed_profit(bot_id: int | None = None):
        return PositionService.get_closed_profit_summary(bot_id=bot_id)["total_closed_profit"]

    @staticmethod
    def get_total_profit_summary(snapshot=None, bot_id: int | None = None, dry_run: bool | None = None):
        if snapshot is None:
            snapshot = PositionService.get_snapshot(bot_id=bot_id, dry_run=dry_run)

        current = PositionService.get_profit_summary(snapshot, bot_id=bot_id, dry_run=dry_run)
        closed = PositionService.get_closed_profit_summary(snapshot, bot_id=bot_id, dry_run=dry_run)

        long_total = current["long_float"] + closed["long_closed_profit"]
        short_total = current["short_float"] + closed["short_closed_profit"]

        return {
            "long_total_profit": round(long_total, 2),
            "short_total_profit": round(short_total, 2),
            "total_profit": round(long_total + short_total, 2),
            "long_float": current["long_float"],
            "short_float": current["short_float"],
            "long_closed": closed["long_closed_profit"],
            "short_closed": closed["short_closed_profit"],
        }

    @staticmethod
    def get_profit_summary(snapshot=None, bot_id: int | None = None, dry_run: bool | None = None):
        if snapshot is None:
            snapshot = PositionService.get_snapshot(bot_id=bot_id, dry_run=dry_run)

        long_positions = PositionService._extract_trades(snapshot["long_status"])
        short_positions = PositionService._extract_trades(snapshot["short_status"])
        long_trades = PositionService._extract_trades(snapshot["long_trades"])
        short_trades = PositionService._extract_trades(snapshot["short_trades"])

        long_float = sum(float(t.get("profit_abs", 0) or 0) for t in long_positions)
        short_float = sum(float(t.get("profit_abs", 0) or 0) for t in short_positions)

        closed = PositionService.get_closed_profit_summary(
            snapshot,
            long_trades=long_trades,
            short_trades=short_trades,
            long_status=long_positions,
            short_status=short_positions,
            dry_run=dry_run,
        )

        if bot_id is not None:
            info = runtime.ROUND_INFO_BY_BOT.get(bot_id) or {}
            start_long_closed = info.get("start_long_closed")
            start_short_closed = info.get("start_short_closed")
            start_balance = info.get("start_balance") or 0.0
            tp_count = info.get("global_tp_count", 0)
            sl_count = info.get("global_sl_count", 0)
        else:
            start_long_closed = runtime.ROUND_INFO.get("start_long_closed")
            start_short_closed = runtime.ROUND_INFO.get("start_short_closed")
            start_balance = runtime.ROUND_INFO.get("start_balance") or 0.0
            tp_count = runtime.ROUND_INFO.get("global_tp_count", 0)
            sl_count = runtime.ROUND_INFO.get("global_sl_count", 0)

        if start_long_closed is None:
            start_long_closed = closed["long_closed_profit"]
        if start_short_closed is None:
            start_short_closed = closed["short_closed_profit"]

        long_closed_round = closed["long_closed_profit"] - start_long_closed
        short_closed_round = closed["short_closed_profit"] - start_short_closed

        long_round = long_float + long_closed_round
        short_round = short_float + short_closed_round
        total_round = long_round + short_round

        if start_balance:
            round_ratio = total_round / start_balance * 100
            long_ratio = long_round / start_balance * 100
            short_ratio = short_round / start_balance * 100
        else:
            round_ratio = long_ratio = short_ratio = 0.0

        return {
            "long_profit": round(long_round, 2),
            "short_profit": round(short_round, 2),
            "total_profit": round(total_round, 2),
            "long_float": round(long_float, 2),
            "short_float": round(short_float, 2),
            "long_closed": round(long_closed_round, 2),
            "short_closed": round(short_closed_round, 2),
            "round_ratio": round(round_ratio, 2),
            "long_ratio": round(long_ratio, 2),
            "short_ratio": round(short_ratio, 2),
            "position_count": {
                "long": len(long_positions),
                "short": len(short_positions),
                "total": len(long_positions) + len(short_positions),
            },
            "global_tp_count": tp_count,
            "global_sl_count": sl_count,
        }

    # =========================================================
    # 已关闭交易
    # =========================================================

    @staticmethod
    def get_closed_positions(bot_id: int | None = None, dry_run: bool | None = None):
        if bot_id is None:
            all_long, all_short = [], []
            bots = list_all_bots(dry_run=dry_run)
            active_bot_ids = {bot["id"] for bot in bots}
            for bot in bots:
                if bot.get("status") == "draft":
                    continue
                pos = PositionService.get_closed_positions(bot_id=bot["id"], dry_run=dry_run)
                for t in pos["long"]:
                    t.setdefault("bot_id", bot["id"])
                for t in pos["short"]:
                    t.setdefault("bot_id", bot["id"])
                all_long.extend(pos["long"])
                all_short.extend(pos["short"])
            archived = PositionService._archived_closed_positions(dry_run=dry_run)
            all_long.extend(
                trade for trade in archived["long"]
                if trade.get("bot_id") not in active_bot_ids
            )
            all_short.extend(
                trade for trade in archived["short"]
                if trade.get("bot_id") not in active_bot_ids
            )
            return {"long": all_long, "short": all_short}

        bot = BotManager.get(bot_id)
        if not bot:
            return PositionService._archived_closed_positions(
                bot_id=bot_id, dry_run=dry_run
            )

        snapshot = PositionService.get_snapshot(bot_id=bot_id, dry_run=dry_run)
        long_trades = PositionService._extract_trades(snapshot["long_trades"])
        short_trades = PositionService._extract_trades(snapshot["short_trades"])

        def enrich(trade, side):
            trade = {
                **trade,
                "side": side,
                "bot_id": bot_id,
                "price_decimals": PositionService._price_decimals(
                    bot, trade.get("pair"), side
                ),
            }
            tid = trade.get("trade_id")
            if tid is not None:
                reason = runtime.get_exit_reason(bot_id, tid)  # ★ 改这里
                if reason:
                    trade["exit_reason"] = reason
            return trade

        closed = {
            "long": [enrich(t, "LONG") for t in long_trades if not t.get("is_open", True)],
            "short": [enrich(t, "SHORT") for t in short_trades if not t.get("is_open", True)],
        }
        for side in ("long", "short"):
            trades_by_id = {
                trade["trade_id"]: trade
                for trade in PositionService._closed_trades_from_db(bot_id, bot, side)
            }
            for trade in closed[side]:
                trade_id = trade["trade_id"]
                trades_by_id[trade_id] = {
                    **trades_by_id.get(trade_id, {}),
                    **trade,
                }
            closed[side] = list(trades_by_id.values())
        return closed

    # =========================================================
    # 所有持仓
    # =========================================================

    @staticmethod
    def get_all_positions(bot_id: int | None = None, dry_run: bool | None = None):
        positions = PositionService.get_open_positions(bot_id=bot_id, dry_run=dry_run)
        result = []
        for t in positions["long"]:
            result.append({**t, "side": "LONG"})
        for t in positions["short"]:
            result.append({**t, "side": "SHORT"})
        return result

    # =========================================================
    # Force entry / exit
    # =========================================================

    @staticmethod
    def get_available_pairs(side: str, bot_id: int | None = None):
        if bot_id is None:
            # 聚合：从所有 running bot 里取
            all_pairs = set()
            opened = {
                p.get("pair")
                for p in PositionService.get_all_positions()
                if p.get("pair")
            }
            for bot in list_running_bots():
                if side == "long" and not bot.get("enableLong"):
                    continue
                if side == "short" and not bot.get("enableShort"):
                    continue
                try:
                    url = get_bot_url(bot["id"], side)
                    resp = FreqtradeClient.get_whitelist(url)
                    all_pairs.update(resp.get("whitelist", []))
                except Exception:
                    continue
            return [p for p in all_pairs if p not in opened]

        url = get_bot_url(bot_id, side)
        resp = FreqtradeClient.get_whitelist(url)
        whitelist = resp.get("whitelist", [])

        positions = PositionService.get_open_positions(bot_id=bot_id)
        # Hedge mode allows the same pair to be open in opposite directions.
        # Only an existing position in the requested direction occupies it.
        requested_positions = positions["long"] if side.lower() == "long" else positions["short"]
        opened = {
            t.get("pair")
            for t in requested_positions
            if t.get("pair")
        }
        return [p for p in whitelist if p not in opened]

    @staticmethod
    def force_enter(side: str, pair: str, amount_usdt: float, bot_id: int | None = None):
        if bot_id is None:
            raise ValueError("force_enter 需要指定 bot_id")
        if side.lower() not in ("long", "short"):
            raise ValueError("side 必须是 long 或 short")
        if amount_usdt <= 0:
            raise ValueError("amount_usdt 必须大于 0")

        url = get_bot_url(bot_id, side)
        payload = {
            "pair": pair,
            "side": side,
            "stakeamount": amount_usdt,
            "ordertype": "market",
        }
        return FreqtradeClient.post(url, "/api/v1/forceenter", payload)

    @staticmethod
    def get_action_limits(bot_id: int, side: str, pair: str):
        if side.lower() not in ("long", "short"):
            raise ValueError("side 必须是 long 或 short")
        bot = BotManager.get(bot_id)
        if not bot:
            raise ValueError("机器人不存在")
        leverage = float(bot.get("leverage") or 1)
        limits = ExchangeService.get_binance_usdt_futures_pair_limits(pair) or {}
        min_notional = float(limits.get("min_notional") or 10)
        summary = PositionService.get_account_summary(bot_id=bot_id)
        available_margin = float(summary.get(f"{side.lower()}_available") or 0)
        max_notional = max(0.0, available_margin * leverage)
        return {
            "min_notional": round(min_notional, 2),
            "available_margin": round(available_margin, 2),
            "leverage": leverage,
            "max_notional": round(max_notional, 2),
        }

    @staticmethod
    def trade_action(trade_id: int, side: str, action: str, amount: float = None,
                     price: float = None, bot_id: int | None = None,
                     amount_usdt: float = None):
        # amount_usdt is the public unit. Freqtrade's forceexit API expects base currency.
        if amount_usdt is None:
            amount_usdt = amount
        if bot_id is None:
            # 尝试从所有 running bot 里找
            for bot in list_running_bots():
                try:
                    return PositionService.trade_action(
                        trade_id, side, action, amount_usdt=amount_usdt,
                        price=price, bot_id=bot["id"]
                    )
                except Exception:
                    continue
            raise ValueError("trade_id 未匹配到任何 bot")

        url = get_bot_url(bot_id, side.lower())

        positions = PositionService.get_open_positions(bot_id=bot_id)
        trades = positions["long"] if side.upper() == "LONG" else positions["short"]
        trade = next((t for t in trades if t.get("trade_id") == trade_id), None)
        if not trade:
            raise ValueError("Trade not found")

        if action == "market_exit":
            payload = {"tradeid": trade_id}
            if amount_usdt is not None:
                current_rate = float(trade.get("current_rate") or 0)
                if current_rate <= 0:
                    raise ValueError("无法获取持仓当前价格")
                payload["amount"] = PositionService._exit_amount(
                    trade, amount_usdt, current_rate
                )
            return FreqtradeClient.post(url, "/api/v1/forceexit", payload)

        if action == "limit_exit":
            if price is None or price <= 0:
                raise ValueError("限价必须大于 0")
            payload = {"tradeid": trade_id, "ordertype": "limit", "price": price}
            if amount_usdt is not None:
                payload["amount"] = PositionService._exit_amount(
                    trade, amount_usdt, price
                )
            return FreqtradeClient.post(url, "/api/v1/forceexit", payload)

        if action == "increase":
            if amount_usdt is None or amount_usdt <= 0:
                raise ValueError("加仓金额必须大于 0 USDT")
            limits = PositionService.get_action_limits(bot_id, side, trade["pair"])
            if amount_usdt < limits["min_notional"]:
                raise ValueError(
                    f"加仓名义金额不能低于 {limits['min_notional']} USDT"
                )
            if amount_usdt > limits["max_notional"]:
                raise ValueError(
                    f"加仓名义金额不能超过可用上限 {limits['max_notional']} USDT"
                )
            payload = {
                "pair": trade["pair"],
                "side": "long" if side.upper() == "LONG" else "short",
                "stakeamount": amount_usdt / limits["leverage"],
                "ordertype": "market",
            }
            return FreqtradeClient.post(url, "/api/v1/forceenter", payload)

        raise ValueError(f"Unsupported action: {action}")

    @staticmethod
    def _exit_amount(trade: dict, amount_usdt: float, price: float) -> float:
        if amount_usdt <= 0:
            raise ValueError("退出数量必须大于 0 USDT")
        base_amount = float(trade.get("amount") or 0)
        if base_amount <= 0 or price <= 0:
            raise ValueError("持仓数量或价格无效")
        full_value = base_amount * price
        if amount_usdt >= full_value:
            return base_amount
        amount = amount_usdt / price
        if amount <= 0:
            raise ValueError("退出数量换算后无效")
        return min(amount, base_amount)

    @staticmethod
    def close_all(side: str, bot_id: int | None = None):
        if bot_id is None:
            results = []
            for bot in list_running_bots():
                res = PositionService.close_all(side, bot_id=bot["id"])
                results.extend(res.get("details", []))
            failed_count = sum(1 for item in results if not item["success"])
            return {
                "success": failed_count == 0,
                "side": side,
                "closed_count": len(results) - failed_count,
                "failed_count": failed_count,
                "details": results,
            }

        positions = PositionService.get_open_positions(bot_id=bot_id)
        trades = positions["long"] if side.lower() == "long" else positions["short"]
        trade_side = "LONG" if side.lower() == "long" else "SHORT"

        results = []
        for t in trades:
            tid = t.get("trade_id")
            if not tid:
                continue
            try:
                r = PositionService.force_exit(tid, trade_side, bot_id=bot_id)
                results.append({"trade_id": tid, "pair": t.get("pair"), "success": True, "result": r})
            except Exception as e:
                results.append({"trade_id": tid, "pair": t.get("pair"), "success": False, "error": str(e)})

        failed_count = sum(1 for item in results if not item["success"])
        return {
            "success": failed_count == 0,
            "side": side,
            "closed_count": len(results) - failed_count,
            "failed_count": failed_count,
            "details": results,
        }

    @staticmethod
    def force_exit(trade_id, side, bot_id: int | None = None):
        return PositionService.trade_action(
            trade_id=trade_id, side=side, action="market_exit", bot_id=bot_id
        )

    # =========================================================
    # 曲线（历史数据，保持全局）
    # =========================================================

    @staticmethod
    def _has_balance_data(snapshot):
        """Only persist a curve point after the exchange returned account data."""
        for side in ("long", "short"):
            balance = snapshot.get(f"{side}_balance")
            if isinstance(balance, dict) and balance.get("currencies"):
                return True
        return False

    @staticmethod
    def record_metrics():
        db = SessionLocal()
        try:
            now = int(time.time())
            running_bots = list_running_bots()

            # During restart the bots may not be ready yet. Do not append a
            # synthetic zero point and make the persisted curve appear reset.
            if not running_bots:
                return

            # 1) 全局
            snapshot = PositionService.get_snapshot(cache_seconds=3)
            if PositionService._has_balance_data(snapshot):
                summary = PositionService.get_account_summary(snapshot)
                floating = PositionService.get_floating_profit(snapshot)
                profit = PositionService.get_total_profit_summary(snapshot)

                equity = summary["total_balance"] + floating["total_float"]
                db.add(EquityHistory(
                    bot_id=None, timestamp=now,
                    equity=round(equity, 2),
                    wallet=round(summary["total_balance"], 2),
                    profit=round(floating["total_float"], 2),
                ))
                db.add(ProfitHistory(
                    bot_id=None, timestamp=now,
                    total_profit=round(profit["total_profit"], 2),
                    long_profit=round(profit["long_total_profit"], 2),
                    short_profit=round(profit["short_total_profit"], 2),
                ))

            # 2) 每个 running bot
            for bot in running_bots:
                bid = bot["id"]
                # ★ 同理，改为允许 3 秒缓存
                snap = PositionService.get_snapshot(bot_id=bid, cache_seconds=3)
                if not PositionService._has_balance_data(snap):
                    continue

                s = PositionService.get_account_summary(snap)
                f = PositionService.get_floating_profit(snap)
                p = PositionService.get_total_profit_summary(snap)

                db.add(EquityHistory(
                    bot_id=bid, timestamp=now,
                    equity=round(s["total_balance"] + f["total_float"], 2),
                    wallet=round(s["total_balance"], 2),
                    profit=round(f["total_float"], 2),
                ))
                db.add(ProfitHistory(
                    bot_id=bid, timestamp=now,
                    total_profit=round(p["total_profit"], 2),
                    long_profit=round(p["long_total_profit"], 2),
                    short_profit=round(p["short_total_profit"], 2),
                ))

            db.commit()
        except Exception as e:
            db.rollback()
            print("record metrics error:", e)
        finally:
            db.close()

    @staticmethod
    def get_balance_curve(period="1D", bot_id: int | None = None, dry_run: bool | None = None,
                          account_id: str | None = None):
        db = SessionLocal()
        try:
            now = int(time.time())
            start_time = now - PositionService._period_seconds(period)
            q = db.query(EquityHistory).filter(EquityHistory.timestamp >= start_time)

            if bot_id is None and account_id:
                ids = PositionService._account_bot_ids(account_id, dry_run)
                q = q.filter(EquityHistory.bot_id.in_(ids)) if ids else q.filter(False)
            elif bot_id is None and dry_run is None:
                q = q.filter(EquityHistory.bot_id.is_(None))
            elif bot_id is None:
                # The dashboard total is an account-level curve.  Do not
                # rebuild it by adding each bot's wallet curve.
                q = q.filter(EquityHistory.bot_id.is_(None))
            else:
                q = q.filter(EquityHistory.bot_id == bot_id)

            records = q.order_by(EquityHistory.timestamp.asc()).all()
            if bot_id is None and (dry_run is not None or account_id):
                records = PositionService._aggregate_equity_records(records)
            records = PositionService._limit_curve_records(records)
            return [
                {"time": r.timestamp, "balance": r.equity,
                 "wallet": r.wallet, "profit": r.profit}
                for r in records
            ]
        finally:
            db.close()

    @staticmethod
    def get_profit_curve(period="1D", bot_id: int | None = None, dry_run: bool | None = None):
        db = SessionLocal()
        try:
            now = int(time.time())
            start_time = now - PositionService._period_seconds(period)
            if bot_id is not None:
                archived = db.query(ArchivedProfit).filter(
                    ArchivedProfit.bot_id == bot_id
                ).first()
                if archived:
                    start_time = archived.timestamp - PositionService._period_seconds(period)
            if bot_id is None and dry_run is not None:
                ids = [b["id"] for b in list_all_bots(dry_run=dry_run)]
                ids.extend(
                    row[0] for row in db.query(ArchivedProfit.bot_id)
                    .filter(ArchivedProfit.dry_run == dry_run).all()
                )
                ids = list(dict.fromkeys(ids))
                q = db.query(ProfitHistory).filter(ProfitHistory.bot_id.in_(ids)) if ids else db.query(ProfitHistory).filter(False)
                records = q.order_by(
                    ProfitHistory.timestamp.asc(),
                    ProfitHistory.id.asc(),
                ).all()
                records.extend(PositionService._archived_curve_points(
                    db, bot_ids=ids, dry_run=dry_run
                ))
                records.sort(key=lambda item: (item.timestamp, item.id or 0))
                records = PositionService._aggregate_profit_records(records)
                previous = [record for record in records if record.timestamp < start_time]
                current = [record for record in records if record.timestamp >= start_time]
                if previous:
                    prior = previous[-1]
                    current.insert(0, ProfitHistory(
                        id=0,
                        timestamp=start_time,
                        total_profit=prior.total_profit,
                        long_profit=prior.long_profit,
                        short_profit=prior.short_profit,
                    ))
                records = current
            else:
                q = db.query(ProfitHistory).filter(
                    ProfitHistory.timestamp >= start_time
                )
                if bot_id is None:
                    q = q.filter(ProfitHistory.bot_id.is_(None))
                else:
                    q = q.filter(ProfitHistory.bot_id == bot_id)
                records = q.order_by(
                    ProfitHistory.timestamp.asc(),
                    ProfitHistory.id.asc(),
                ).all()
                if bot_id is not None:
                    records.extend(PositionService._archived_curve_points(
                        db, bot_ids=[bot_id], dry_run=dry_run
                    ))
                    records = [record for record in records if record.timestamp >= start_time]
                    records.sort(key=lambda item: (item.timestamp, item.id or 0))
            records = PositionService._limit_curve_records(records)
            return [
                {"time": r.timestamp, "total_profit": r.total_profit,
                 "long_profit": r.long_profit, "short_profit": r.short_profit}
                for r in records
            ]
        finally:
            db.close()

    @staticmethod
    def _aggregate_equity_records(records):
        """Combine per-bot curve points into one account-level point per tick."""
        grouped = {}
        for record in records:
            item = grouped.setdefault(
                record.timestamp,
                {"equity": 0.0, "wallet": 0.0, "profit": 0.0},
            )
            item["equity"] += float(record.equity or 0.0)
            item["wallet"] += float(record.wallet or 0.0)
            item["profit"] += float(record.profit or 0.0)

        return [
            EquityHistory(
                timestamp=timestamp,
                equity=round(values["equity"], 2),
                wallet=round(values["wallet"], 2),
                profit=round(values["profit"], 2),
            )
            for timestamp, values in sorted(grouped.items())
        ]

    @staticmethod
    def _aggregate_profit_records(records):
        """Build a total curve from each bot's latest cumulative value.

        Scheduler calls for different bots can cross a second boundary. Adding
        only records with an identical timestamp therefore drops bots from
        some points and makes the total curve disagree with the bot cards.
        """
        by_bot = {}
        timestamps = set()
        for record in records:
            if record.bot_id is None:
                continue
            by_bot.setdefault(record.bot_id, []).append(record)
            timestamps.add(record.timestamp)

        if not timestamps:
            return []

        for bot_records in by_bot.values():
            bot_records.sort(key=lambda item: (item.timestamp, item.id or 0))

        latest = {}
        indexes = {bot_id: 0 for bot_id in by_bot}
        aggregated = []

        for timestamp in sorted(timestamps):
            for bot_id, bot_records in by_bot.items():
                index = indexes[bot_id]
                while (
                    index < len(bot_records)
                    and bot_records[index].timestamp <= timestamp
                ):
                    latest[bot_id] = bot_records[index]
                    index += 1
                indexes[bot_id] = index

            totals = {
                "total_profit": sum(
                    float(record.total_profit or 0.0) for record in latest.values()
                ),
                "long_profit": sum(
                    float(record.long_profit or 0.0) for record in latest.values()
                ),
                "short_profit": sum(
                    float(record.short_profit or 0.0) for record in latest.values()
                ),
            }
            aggregated.append(
                ProfitHistory(
                    timestamp=timestamp,
                    total_profit=round(totals["total_profit"], 2),
                    long_profit=round(totals["long_profit"], 2),
                    short_profit=round(totals["short_profit"], 2),
                )
            )

        return aggregated

    @staticmethod
    def _sampling_step(period):
        return {"1D": 1, "7D": 5, "30D": 15, "90D": 60, "ALL": 300}.get(period, 1)

    @staticmethod
    def _limit_curve_records(records, max_points=MAX_CURVE_POINTS):
        if len(records) <= max_points:
            return records
        step = max(1, (len(records) - 1) // (max_points - 1))
        sampled = records[::step]
        if sampled[-1] is not records[-1]:
            sampled.append(records[-1])
        return sampled[:max_points]

    @staticmethod
    def _period_seconds(period: str):
        return {
            "1D": 86400,
            "7D": 86400 * 7,
            "30D": 86400 * 30,
            "90D": 86400 * 90,
            "ALL": 86400 * 365 * 100,
        }.get(period, 86400)

    @staticmethod
    def collect_account_snapshot(bot_id: int | None = None):
        snapshot = PositionService.get_snapshot(bot_id=bot_id)
        return {
            "summary": PositionService.get_account_summary(snapshot),
            "floating": PositionService.get_floating_profit(snapshot),
            "profit": PositionService.get_total_profit_summary(snapshot),
        }
