# backend/app/services/position_service.py
from app.services.freqtrade_client import FreqtradeClient
import pathlib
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
from app.services.position_account import (
    _archived_profit_summary,
    _account_bot_ids,
    _archived_curve_points,
    _default_for,
    _empty_snapshot,
    _merge_balance,
    get_account_summary,
    _get_live_exchange_balance,
    get_floating_profit,
    record_metrics,
    _aggregate_equity_records,
    _aggregate_profit_records,
    _sampling_step,
    _limit_curve_records,
    _period_seconds,
    collect_account_snapshot,
)
from app.services.position_profit import (
    archive_bot_trades,
    _archived_closed_positions,
    archive_bot_profit,
    _extract_trades,
    _closed_trades_from_db,
    _date_timestamp,
    _read_trade_rows,
    _load_custom_data,
    _decode_custom_value,
    get_closed_profit_summary,
    get_closed_profit,
    get_total_profit_summary,
    get_profit_summary,
    get_closed_positions,
)
from app.services.position_grid import (
    _current_roi,
    _f,
    _get_roi_levels,
    _grid_add_anchor_price,
    _grid_anchor_price,
    _grid_cfg,
    _grid_levels_list,
    _grid_mode,
    _grid_newest_slot_reduce,
    _grid_next_reduce,
    _grid_reduce_chain,
    _grid_reduce_distance,
    _grid_slot_reduce_levels,
    _grid_step,
    _grid_step_at_price,
    _grid_tp_roi,
    _holding_minutes,
    _holding_minutes_from_ts,
    _price_decimals,
    _round_price,
    _stored_json,
    _effective_tp_pct,
    _bot_exchange_ctx,
    get_grid_levels,
    get_price_decimals,
)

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




class PositionService:

    @staticmethod
    def archive_bot_trades(bot: dict):
        return archive_bot_trades(bot)

    @staticmethod
    def _archived_closed_positions(bot_id: int | None = None, dry_run: bool | None = None):
        return _archived_closed_positions(bot_id, dry_run)

    @staticmethod
    def archive_bot_profit(bot: dict):
        return archive_bot_profit(bot)

    @staticmethod
    def _archived_profit_summary(dry_run: bool | None = None, account_id: str | None = None):
        return _archived_profit_summary(dry_run, account_id)

    @staticmethod
    def _account_bot_ids(account_id, dry_run=None):
        return _account_bot_ids(account_id, dry_run)

    @staticmethod
    def _archived_curve_points(db, bot_ids=None, dry_run=None):
        return _archived_curve_points(db, bot_ids, dry_run)

    # =========================================================
    # 底层：单 bot 拉数据（带缓存 + 兜底）
    # =========================================================

    @staticmethod
    def _extract_trades(data):
        return _extract_trades(data)

    @staticmethod
    def _closed_trades_from_db(bot_id: int, bot: dict, side: str):
        return _closed_trades_from_db(bot_id, bot, side)

    @staticmethod
    def _date_timestamp(value):
        return _date_timestamp(value)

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
    def _read_trade_rows(db_path: pathlib.Path, is_open: bool):
        return _read_trade_rows(db_path, is_open)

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
        return _merge_balance(acc, incoming)

    # =========================================================
    # ROI levels：从 bots 表读
    # =========================================================

    @staticmethod
    def _get_roi_levels(bot_id: int, side: str):
        return _get_roi_levels(bot_id, side)

    @staticmethod
    def _current_roi(holding_minutes, roi_levels):
        return _current_roi(holding_minutes, roi_levels)

    # =========================================================
    # 网格机器人：目标止盈 = 预计下次减仓价对应的收益率
    # =========================================================

    @staticmethod
    def _f(value, default=0.0):
        return _f(value, default)

    @staticmethod
    def _stored_json(value):
        return _stored_json(value)

    @staticmethod
    def _bot_exchange_ctx(bot, side=None):
        return _bot_exchange_ctx(bot, side)

    @staticmethod
    def _price_decimals(bot, pair, side=None):
        return _price_decimals(bot, pair, side)

    @staticmethod
    def get_price_decimals(bot_id: int, pair: str, side: str | None = None):
        return get_price_decimals(bot_id, pair, side)

    @staticmethod
    def _round_price(value, decimals):
        return _round_price(value, decimals)

    @staticmethod
    def _grid_cfg(bot):
        return _grid_cfg(bot)

    @staticmethod
    def _grid_levels_list(lower, upper, count, algo):
        return _grid_levels_list(lower, upper, count, algo)

    @staticmethod
    def _grid_step(lower, upper, count, algo):
        return _grid_step(lower, upper, count, algo)

    @staticmethod
    def _grid_step_at_price(lower, upper, count, algo, price):
        return _grid_step_at_price(lower, upper, count, algo, price)

    @staticmethod
    def _grid_mode(g: dict) -> str:
        return _grid_mode(g)

    @staticmethod
    def _effective_tp_pct(g: dict) -> float:
        return _effective_tp_pct(g)

    @staticmethod
    def _grid_reduce_distance(anchor, step, tp_pct) -> float:
        return _grid_reduce_distance(anchor, step, tp_pct)

    @staticmethod
    def _grid_next_reduce(anchor, step, tp_pct, is_short: bool) -> float:
        return _grid_next_reduce(anchor, step, tp_pct, is_short)

    @staticmethod
    def _grid_reduce_chain(anchor, step, tp_pct, is_short: bool, count: int, lo: float, hi: float):
        return _grid_reduce_chain(anchor, step, tp_pct, is_short, count, lo, hi)

    @staticmethod
    def _grid_slot_reduce_levels(positions, step, tp_pct, is_short: bool, lo: float, hi: float, lower=0.0, upper=0.0, count=0, algo='arithmetic'):
        return _grid_slot_reduce_levels(positions, step, tp_pct, is_short, lo, hi, lower, upper, count, algo)

    @staticmethod
    def _grid_newest_slot_reduce(positions, step, tp_pct, is_short: bool, lower=0.0, upper=0.0, count=0, algo='arithmetic') -> float:
        return _grid_newest_slot_reduce(positions, step, tp_pct, is_short, lower, upper, count, algo)

    @staticmethod
    def _grid_tp_roi(trade: dict, custom: dict, bot: dict, side: str):
        return _grid_tp_roi(trade, custom, bot, side)

    # =========================================================
    # 网格机器人：各持仓交易对的预期加仓/减仓价位线
    # =========================================================

    @staticmethod
    def _grid_anchor_price(custom: dict, positions: dict, trade: dict) -> float:
        return _grid_anchor_price(custom, positions, trade)

    @staticmethod
    def _grid_add_anchor_price(custom: dict, positions: dict, trade: dict) -> float:
        return _grid_add_anchor_price(custom, positions, trade)

    @staticmethod
    def get_grid_levels(bot_id: int, dry_run: bool | None = None):
        return get_grid_levels(bot_id, dry_run)

    # =========================================================
    # 时间计算
    # =========================================================

    @staticmethod
    def _holding_minutes(open_date_str):
        return _holding_minutes(open_date_str)

    @staticmethod
    def _holding_minutes_from_ts(ts):
        return _holding_minutes_from_ts(ts)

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
        return _load_custom_data(trade_ids, db_path, cache_key)

    @staticmethod
    def _decode_custom_value(ctype, raw):
        return _decode_custom_value(ctype, raw)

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
    def get_account_summary(snapshot=None, bot_id: int | None = None, dry_run: bool | None = None, account_id: str | None = None):
        return get_account_summary(snapshot, bot_id, dry_run, account_id)

    @staticmethod
    def _get_live_exchange_balance(bot_id=None, account_id=None):
        return _get_live_exchange_balance(bot_id, account_id)

    @staticmethod
    def get_floating_profit(snapshot=None, long_positions=None, short_positions=None, bot_id: int | None = None, dry_run: bool | None = None, account_id: str | None = None):
        return get_floating_profit(snapshot, long_positions, short_positions, bot_id, dry_run, account_id)

    @staticmethod
    def get_closed_profit_summary(snapshot=None, long_trades=None, short_trades=None, long_status=None, short_status=None, bot_id: int | None = None, dry_run: bool | None = None, account_id: str | None = None):
        return get_closed_profit_summary(snapshot, long_trades, short_trades, long_status, short_status, bot_id, dry_run, account_id)

    @staticmethod
    def get_closed_profit(bot_id: int | None = None):
        return get_closed_profit(bot_id)

    @staticmethod
    def get_total_profit_summary(snapshot=None, bot_id: int | None = None, dry_run: bool | None = None):
        return get_total_profit_summary(snapshot, bot_id, dry_run)

    @staticmethod
    def get_profit_summary(snapshot=None, bot_id: int | None = None, dry_run: bool | None = None):
        return get_profit_summary(snapshot, bot_id, dry_run)

    # =========================================================
    # 已关闭交易
    # =========================================================

    @staticmethod
    def get_closed_positions(bot_id: int | None = None, dry_run: bool | None = None):
        return get_closed_positions(bot_id, dry_run)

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
        return record_metrics()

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
                account_map = {
                    b["id"]: (str(b.get("exchangeAccountId") or b["id"]))
                    for b in list_all_bots(dry_run=dry_run)
                }
                records = PositionService._aggregate_equity_records(records, account_map=account_map)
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
                records = PositionService._aggregate_profit_records(
                    [r for r in records], archived_points=None
                )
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
    def _aggregate_equity_records(records, account_map=None):
        return _aggregate_equity_records(records, account_map=account_map)

    @staticmethod
    def _aggregate_profit_records(records, archived_points=None):
        return _aggregate_profit_records(records, archived_points=archived_points)

    @staticmethod
    def _sampling_step(period):
        return _sampling_step(period)

    @staticmethod
    def _limit_curve_records(records, max_points=500):
        return _limit_curve_records(records, max_points)

    @staticmethod
    def _period_seconds(period: str):
        return _period_seconds(period)

    @staticmethod
    def collect_account_snapshot(bot_id: int | None = None):
        return collect_account_snapshot(bot_id)
