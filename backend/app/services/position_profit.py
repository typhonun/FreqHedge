# ============================================================
# 轮次收益与归档纯逻辑（自 position_service.py 拆分，P1-2B）
# 含：交易行映射（_extract_trades/_read_trade_rows）、归档写入、
# 已结盈亏汇总/轮次收益。DB 读取细节（连接/查询）保留于此模块，
# 主体 _open_trades_from_db 经懒加载转发调用 _read_trade_rows。
# 跨模块调用（get_snapshot/get_open_positions/_get_live_exchange_balance/
# get_account_summary/get_floating_profit/_has_balance_data/_price_decimals）
# 为函数内懒加载，避免循环导入。
# ============================================================
import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

from app.core import runtime
from app.database import SessionLocal
from app.models.archived_bot import ArchivedBot
from app.models.archived_profit import ArchivedProfit
from app.models.archived_trade import ArchivedTrade
from app.models.equity_history import EquityHistory
from app.models.profit_history import ProfitHistory
from app.services.bot_manager import BotManager
from app.services.bot_runtime import get_bot_db_path, list_all_bots

CUSTOM_DATA_CACHE_SECONDS = 3
_custom_data_cache = {}


def _archived_profit_summary(dry_run=None, account_id=None):
    from app.services.position_account import _archived_profit_summary as _fn
    return _fn(dry_run=dry_run, account_id=account_id)


def _price_decimals(bot, pair, side=None):
    from app.services.position_grid import _price_decimals as _fn
    return _fn(bot, pair, side)


def _has_balance_data(snapshot):
    from app.services.position_service import PositionService
    return PositionService._has_balance_data(snapshot)


def get_snapshot(bot_id=None, cache_seconds=1, dry_run=None, account_id=None):
    from app.services.position_service import PositionService
    return PositionService.get_snapshot(bot_id=bot_id, cache_seconds=cache_seconds, dry_run=dry_run, account_id=account_id)


def get_open_positions(bot_id=None, dry_run=None):
    from app.services.position_service import PositionService
    return PositionService.get_open_positions(bot_id=bot_id, dry_run=dry_run)


def _open_trades_from_db(bot_id, side):
    from app.services.position_service import PositionService
    return PositionService._open_trades_from_db(bot_id, side)


def get_account_summary(snapshot=None, bot_id=None, dry_run=None):
    from app.services.position_account import get_account_summary as _fn
    return _fn(snapshot=snapshot, bot_id=bot_id, dry_run=dry_run)


def get_floating_profit(snapshot=None, long_positions=None, short_positions=None):
    from app.services.position_account import get_floating_profit as _fn
    return _fn(snapshot=snapshot, long_positions=long_positions, short_positions=short_positions)


def archive_bot_trades(bot: dict):
    """Persist closed trades and settle open positions before bot data is removed."""
    bot_id = int(bot["id"])
    closed = get_closed_positions(bot_id=bot_id)
    open_positions = get_open_positions(bot_id=bot_id)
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
            for trade in _open_trades_from_db(bot_id, side)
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


def archive_bot_profit(bot: dict):
    """Persist a bot's final cumulative profit before its trade database is removed."""
    bot_id = int(bot["id"])
    db = SessionLocal()
    try:
        archived = db.query(ArchivedProfit).filter(
            ArchivedProfit.bot_id == bot_id
        ).first()
        snapshot = get_snapshot(bot_id=bot_id, cache_seconds=1)
        if archived:
            values = {
                "total_profit": archived.total_profit,
                "long_profit": archived.long_profit,
                "short_profit": archived.short_profit,
            }
        elif _has_balance_data(snapshot):
            summary = get_total_profit_summary(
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
        if _has_balance_data(snapshot):
            summary = get_account_summary(snapshot)
            floating = get_floating_profit(snapshot)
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

        total_snapshot = get_snapshot(cache_seconds=1)
        if _has_balance_data(total_snapshot):
            total_summary = get_account_summary(total_snapshot)
            total_floating = get_floating_profit(total_snapshot)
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


def _extract_trades(data):
    if isinstance(data, list):
        return [dict(t) for t in data]
    if isinstance(data, dict):
        trades = data.get("trades")
        if isinstance(trades, list):
            return [dict(t) for t in trades]
    return []


def _closed_trades_from_db(bot_id: int, bot: dict, side: str):
    db_path = get_bot_db_path(bot_id, side)
    if not db_path.exists():
        return []

    rows = _read_trade_rows(db_path, is_open=False)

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
            "open_timestamp": _date_timestamp(open_date),
            "close_timestamp": _date_timestamp(close_date),
            "profit_pct": round(close_profit * 100, 2),
            "profit_abs": trade.get("close_profit_abs"),
            "price_decimals": _price_decimals(
                bot, trade.get("pair"), side
            ),
        })
    return result


def _date_timestamp(value):
    if not value:
        return None
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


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
            result.setdefault(tid, {})[key] = _decode_custom_value(ctype, raw)
        conn.close()
    except Exception as e:
        print("[PositionService] load custom_data error:", e)

    if cache_key:
        _custom_data_cache[cache_key] = {"time": time.time(), "data": result}

    return result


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


def get_closed_profit_summary(snapshot=None, long_trades=None, short_trades=None,
                              long_status=None, short_status=None, bot_id: int | None = None,
                              dry_run: bool | None = None, account_id: str | None = None):
    if snapshot is None:
        snapshot = get_snapshot(bot_id=bot_id, dry_run=dry_run, account_id=account_id)
    if long_trades is None:
        long_trades = _extract_trades(snapshot["long_trades"])
    if short_trades is None:
        short_trades = _extract_trades(snapshot["short_trades"])
    if long_status is None:
        long_status = _extract_trades(snapshot["long_status"])
    if short_status is None:
        short_status = _extract_trades(snapshot["short_status"])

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
        archived = _archived_profit_summary(
            dry_run=dry_run, account_id=account_id
        )
        long_profit += archived["long_closed_profit"]
        short_profit += archived["short_closed_profit"]

    return {
        "long_closed_profit": round(long_profit, 2),
        "short_closed_profit": round(short_profit, 2),
        "total_closed_profit": round(long_profit + short_profit, 2),
    }


def get_closed_profit(bot_id: int | None = None):
    return get_closed_profit_summary(bot_id=bot_id)["total_closed_profit"]


def get_total_profit_summary(snapshot=None, bot_id: int | None = None, dry_run: bool | None = None):
    if snapshot is None:
        snapshot = get_snapshot(bot_id=bot_id, dry_run=dry_run)

    current = get_profit_summary(snapshot, bot_id=bot_id, dry_run=dry_run)
    closed = get_closed_profit_summary(snapshot, bot_id=bot_id, dry_run=dry_run)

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


def get_profit_summary(snapshot=None, bot_id: int | None = None, dry_run: bool | None = None):
    if snapshot is None:
        snapshot = get_snapshot(bot_id=bot_id, dry_run=dry_run)

    long_positions = _extract_trades(snapshot["long_status"])
    short_positions = _extract_trades(snapshot["short_status"])
    long_trades = _extract_trades(snapshot["long_trades"])
    short_trades = _extract_trades(snapshot["short_trades"])

    long_float = sum(float(t.get("profit_abs", 0) or 0) for t in long_positions)
    short_float = sum(float(t.get("profit_abs", 0) or 0) for t in short_positions)

    closed = get_closed_profit_summary(
        snapshot,
        long_trades=long_trades,
        short_trades=short_trades,
        long_status=long_positions,
        short_status=short_positions,
        bot_id=bot_id,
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


def get_closed_positions(bot_id: int | None = None, dry_run: bool | None = None):
    if bot_id is None:
        all_long, all_short = [], []
        bots = list_all_bots(dry_run=dry_run)
        active_bot_ids = {bot["id"] for bot in bots}
        for bot in bots:
            if bot.get("status") == "draft":
                continue
            pos = get_closed_positions(bot_id=bot["id"], dry_run=dry_run)
            for t in pos["long"]:
                t.setdefault("bot_id", bot["id"])
            for t in pos["short"]:
                t.setdefault("bot_id", bot["id"])
            all_long.extend(pos["long"])
            all_short.extend(pos["short"])
        archived = _archived_closed_positions(dry_run=dry_run)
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
        return _archived_closed_positions(
            bot_id=bot_id, dry_run=dry_run
        )

    snapshot = get_snapshot(bot_id=bot_id, dry_run=dry_run)
    long_trades = _extract_trades(snapshot["long_trades"])
    short_trades = _extract_trades(snapshot["short_trades"])

    def enrich(trade, side):
        trade = {
            **trade,
            "side": side,
            "bot_id": bot_id,
            "price_decimals": _price_decimals(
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
            for trade in _closed_trades_from_db(bot_id, bot, side)
        }
        for trade in closed[side]:
            trade_id = trade["trade_id"]
            trades_by_id[trade_id] = {
                **trades_by_id.get(trade_id, {}),
                **trade,
            }
        closed[side] = list(trades_by_id.values())
    return closed
