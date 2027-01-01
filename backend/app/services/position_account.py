# ============================================================
# 账户聚合纯逻辑（自 position_service.py 拆分，P1-2A）
# 含：空快照构造、余额归并、归档盈亏汇总、账户摘要/浮盈、曲线聚合与采样、指标落库。
# 跨模块调用（get_snapshot/_extract_trades/get_total_profit_summary/_has_balance_data）
# 为函数内懒加载，避免与 position_profit/主体循环导入。
# ============================================================
import json
import time
from datetime import datetime, timezone

from app.core.crypto import decrypt_account
from app.database import SessionLocal
from app.models.archived_profit import ArchivedProfit
from app.models.equity_history import EquityHistory
from app.models.profit_history import ProfitHistory
from app.services.bot_manager import BotManager
from app.services.bot_runtime import list_all_bots, list_running_bots
from app.services.exchange_service import ExchangeService

MAX_CURVE_POINTS = 500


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


def _extract_trades(data):
    from app.services.position_profit import _extract_trades as _fn
    return _fn(data)


def _has_balance_data(snapshot):
    from app.services.position_service import PositionService
    return PositionService._has_balance_data(snapshot)


def get_snapshot(bot_id=None, cache_seconds=5, dry_run=None, account_id=None):
    from app.services.position_service import PositionService
    return PositionService.get_snapshot(bot_id=bot_id, cache_seconds=cache_seconds, dry_run=dry_run, account_id=account_id)


def get_total_profit_summary(snapshot=None, bot_id=None, dry_run=None):
    from app.services.position_profit import get_total_profit_summary as _fn
    return _fn(snapshot=snapshot, bot_id=bot_id, dry_run=dry_run)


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


def _merge_balance(acc: dict, incoming: dict) -> dict:
    """Merge one bot's balance into the aggregate snapshot.

    Bots that share a single exchange account each report the *whole*
    account wallet through Freqtrade, so summing balances would multiply
    the wallet by the number of bots (and the equity curve would jump
    whenever a bot starts/stops).  For the aggregated snapshot we keep,
    per currency, the maximum balance seen across bots from the same
    account and sum only across distinct accounts is impossible to tell
    apart here, so we simply keep the largest single report: the account
    wallet is by definition the max over its bots, not their sum.
    """
    if not incoming:
        return acc
    if not acc:
        return json.loads(json.dumps(incoming))

    acc_cur = {c["currency"]: c for c in acc.get("currencies", [])}
    for c in incoming.get("currencies", []):
        code = c["currency"]
        if code in acc_cur:
            # 同一账户被多个 bot 重复上报 → 取最大值（同一钱包），不求和，
            # 避免 bot 启停时全局权益翻倍/腰斩跳变。
            cur = acc_cur[code]
            for field in ("free", "balance", "used"):
                cur[field] = max(float(cur.get(field, 0) or 0), float(c.get(field, 0) or 0))
        else:
            acc_cur[code] = json.loads(json.dumps(c))

    acc["currencies"] = list(acc_cur.values())
    return acc


def get_account_summary(snapshot=None, bot_id: int | None = None, dry_run: bool | None = None,
                        account_id: str | None = None):
    if snapshot is None:
        snapshot = get_snapshot(bot_id=bot_id, dry_run=dry_run, account_id=account_id)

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

    long_positions = _extract_trades(snapshot["long_status"])
    short_positions = _extract_trades(snapshot["short_status"])

    long_margin = sum(float(t.get("stake_amount", 0) or 0) for t in long_positions)
    short_margin = sum(float(t.get("stake_amount", 0) or 0) for t in short_positions)

    used_margin = long_margin + short_margin
    total_balance = long_total + short_total
    available_balance = total_balance - used_margin

    if dry_run is False:
        live_balance = _get_live_exchange_balance(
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


def get_floating_profit(snapshot=None, long_positions=None, short_positions=None,
                        bot_id: int | None = None, dry_run: bool | None = None,
                        account_id: str | None = None):
    if snapshot is None:
        snapshot = get_snapshot(bot_id=bot_id, dry_run=dry_run, account_id=account_id)
    if long_positions is None:
        long_positions = _extract_trades(snapshot["long_status"])
    if short_positions is None:
        short_positions = _extract_trades(snapshot["short_status"])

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


def record_metrics():
    db = SessionLocal()
    try:
        now = int(time.time())
        running_bots = list_running_bots()

        # During restart the bots may not be ready yet. Do not append a
        # synthetic zero point and make the persisted curve appear reset.
        if not running_bots:
            return

        # 已删除 bot 的归档盈亏：采样时按 dry_run 注入全局点，
        # 使删除时刻的总收益曲线平滑延续而非阶跃消失。
        archived_totals = _archived_profit_summary()

        # 1) 全局（账户级口径：钱包只取一次，见 _merge_balance）
        snapshot = get_snapshot(cache_seconds=3)
        if _has_balance_data(snapshot):
            summary = get_account_summary(snapshot)
            floating = get_floating_profit(snapshot)
            profit = get_total_profit_summary(snapshot)

            equity = summary["total_balance"] + floating["total_float"]
            db.add(EquityHistory(
                bot_id=None, timestamp=now,
                equity=round(equity, 2),
                wallet=round(summary["total_balance"], 2),
                profit=round(floating["total_float"], 2),
            ))
            # 全局快照已含归档盈亏（get_closed_profit_summary 在 bot_id=None 时叠加），
            # 这里不得再加 archived_totals，否则删 bot 后重复计入。
            db.add(ProfitHistory(
                bot_id=None, timestamp=now,
                total_profit=round(profit["total_profit"], 2),
                long_profit=round(profit["long_total_profit"], 2),
                short_profit=round(profit["short_total_profit"], 2),
            ))

        # 2) 每个 running bot（权益口径与全局一致：钱包为整账户钱包，
        #    读时聚合按账户分组取 max，前向填充，bot 启停不再跳变）
        for bot in running_bots:
            bid = bot["id"]
            # ★ 同理，改为允许 3 秒缓存
            snap = get_snapshot(bot_id=bid, cache_seconds=3)
            if not _has_balance_data(snap):
                continue

            s = get_account_summary(snap)
            f = get_floating_profit(snap)
            # 必须带 bot_id：否则 get_closed_profit_summary 会把全部归档盈亏
            # 叠加到每个 bot 的记录上，多条 bot 同时运行时收益被重复计入、
            # 收益曲线出现凭空跳升（且归档后永久保留）。
            p = get_total_profit_summary(snap, bot_id=bid, dry_run=bot.get("dryRun"))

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


def _aggregate_equity_records(records, account_map=None):
    """Combine per-bot curve points into one account-level point per tick.

    Each bot's stored ``equity``/``wallet`` is the whole shared-account
    wallet, so summing it across bots multiplies the wallet.  Instead,
    per tick and per exchange account we take the max wallet among that
    account's bots (the account itself), sum floating profit across all
    bots, and sum wallets across distinct accounts.  Ticks are
    forward-filled per bot (latest-known value) so a briefly offline bot
    (e.g. during a backend restart) does not drop its contribution and
    make the curve jump.
    """
    if not records:
        return []
    account_map = account_map or {}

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

        if not latest:
            continue
        # 钱包按账户分组取 max（同一账户多 bot 重复上报同一钱包），
        # 跨账户求和；浮盈是各 bot 真实持仓盈亏，跨 bot 求和。
        wallets_by_account = {}
        for bot_id, record in latest.items():
            group = account_map.get(bot_id, ("bot", bot_id))
            wallet = float(record.wallet or 0.0)
            wallets_by_account[group] = max(
                wallets_by_account.get(group, 0.0), wallet
            )
        wallet = sum(wallets_by_account.values())
        profit = sum(float(r.profit or 0.0) for r in latest.values())
        if wallet > 0:
            equity = wallet + profit
        else:
            equity = max(float(r.equity or 0.0) for r in latest.values())
            wallet = equity
        aggregated.append(
            EquityHistory(
                timestamp=timestamp,
                equity=round(equity, 2),
                wallet=round(wallet, 2),
                profit=round(profit, 2),
            )
        )
    return aggregated


def _aggregate_profit_records(records, archived_points=None):
    """Build a total curve from each bot's latest cumulative value.

    Scheduler calls for different bots can cross a second boundary. Adding
    only records with an identical timestamp therefore drops bots from
    some points and makes the total curve disagree with the bot cards.

    Deleted bots contribute a single archived point (their final
    cumulative profit) at deletion time; before that timestamp they are
    absent, from that timestamp on their final value is carried forward,
    so deleting a bot no longer makes the total jump by its contribution.
    """
    by_bot = {}
    timestamps = set()
    for record in records:
        if record.bot_id is None:
            continue
        by_bot.setdefault(record.bot_id, []).append(record)
        timestamps.add(record.timestamp)
    for point in archived_points or []:
        if point.bot_id is None:
            continue
        by_bot.setdefault(point.bot_id, []).append(point)
        timestamps.add(point.timestamp)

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


def _sampling_step(period):
    return {"1D": 1, "7D": 5, "30D": 15, "90D": 60, "ALL": 300}.get(period, 1)


def _limit_curve_records(records, max_points=MAX_CURVE_POINTS):
    if len(records) <= max_points:
        return records
    step = max(1, (len(records) - 1) // (max_points - 1))
    sampled = records[::step]
    if sampled[-1] is not records[-1]:
        sampled.append(records[-1])
    return sampled[:max_points]


def _period_seconds(period: str):
    return {
        "1D": 86400,
        "7D": 86400 * 7,
        "30D": 86400 * 30,
        "90D": 86400 * 90,
        "ALL": 86400 * 365 * 100,
    }.get(period, 86400)


def collect_account_snapshot(bot_id: int | None = None):
    snapshot = get_snapshot(bot_id=bot_id)
    return {
        "summary": get_account_summary(snapshot),
        "floating": get_floating_profit(snapshot),
        "profit": get_total_profit_summary(snapshot),
    }
