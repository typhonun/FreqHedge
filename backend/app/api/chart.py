from fastapi import APIRouter, Query
import ccxt
import json
import time
from app.services.position_service import PositionService
from pathlib import Path
from fastapi import Depends
from sqlalchemy.orm import Session
from datetime import datetime, timedelta, timezone
from app.database import get_db
from app.models.trade_event import TradeEvent
from app.services.bot_manager import BotManager
from app.schemas.chart import (
    TradeEventCreate,
    TradeEventOut
)
from app.api.auth import get_service_or_current_user

BASE_DIR = Path(__file__).resolve().parents[3]
router = APIRouter()

# 全局 K 线缓存
kline_cache = {}
# 网格建议缓存
suggest_cache = {}

exchange = ccxt.binance({
    "enableRateLimit": True,
    "rateLimit": 1200,  # 略微调大速率限制，防止瞬间并发触发限流
    "options": {
        "defaultType": "future"
    }
})


def load_whitelist_pairs():
    """从 bots 表读所有 bot 的 pair 并集"""
    pairs = set()
    try:
        bots = BotManager.list_all()
        for b in bots:
            for p in (b.get("pair") or []):
                pairs.add(p)
    except Exception as e:
        print(f"[chart] 读取 bot pair 失败: {e}")
    return list(pairs)


@router.get("/strategies")
def get_strategies():
    return [
        "DcaTpLong",
        "DcaTpShort"
    ]


@router.get("/pairs/{bot_id}")
def get_pairs(bot_id: int, dry_run: bool | None = Query(None)):
    bot = BotManager.get(bot_id)
    if not bot or (dry_run is not None and bool(bot.get("dryRun")) != dry_run):
        return []
    return bot.get("pair") or []


@router.get("/candles")
def get_candles(
        pair: str,
        timeframe: str = "5m",
        end_time: int | None = None,
        limit: int = 1500
):
    if not pair or not pair.strip():
        return []

    since = None
    if end_time:
        end_time_sec = end_time // 1000
        tf_sec = {
            "1m": 60, "5m": 300, "15m": 900, "30m": 1800,
            "1h": 3600, "4h": 14400, "1d": 86400
        }.get(timeframe, 60)
        since = int(end_time_sec - (limit + 10) * tf_sec) * 1000
    else:
        key = f"{pair}_{timeframe}_{limit}"
        now = time.time()
        if key in kline_cache:
            cache_time, data = kline_cache[key]
            if now - cache_time < 300:
                return data

    fetch_kwargs = {"timeframe": timeframe, "limit": limit}
    if since and since > 0:
        fetch_kwargs["since"] = since

    try:
        ohlcv = exchange.fetch_ohlcv(pair, **fetch_kwargs)
        data = [
            {"time": c[0], "open": c[1], "high": c[2], "low": c[3],
             "close": c[4], "volume": c[5]}
            for c in ohlcv
        ]
        if not end_time:
            kline_cache[key] = (time.time(), data)
        return data
    except Exception as e:
        print(f"[chart] fetch candles failed for {pair}: {e}")
        return []


@router.get("/latest")
def latest_candle(pair: str, timeframe: str = "30m"):
    # ★ 必须和 get_candles 里面首次缓存的 key 保持完全一致（默认 limit 是 1500）
    key = f"{pair}_{timeframe}_1500"

    if key in kline_cache:
        data = kline_cache[key][1]
        if data:
            return data[-1]

    return None


@router.get("/price")
def latest_price(pair: str):
    if not pair or not pair.strip():
        return {"pair": pair, "price": 0.0}

    try:
        ticker = exchange.fetch_ticker(pair)
        price = ticker.get("last") or ticker.get("close")
        if price is None or float(price) <= 0:
            raise ValueError(f"Invalid price for {pair}")
        return {"pair": pair, "price": float(price)}
    except Exception as e:
        print(f"[chart] latest_price failed for {pair}: {e}")
        return {"pair": pair, "price": 0.0}


@router.get("/grid-levels/{bot_id}")
def get_grid_levels(bot_id: int, dry_run: bool | None = Query(None)):
    """网格机器人各持仓交易对的预期加仓线/减仓线（前端K线预览用）"""
    bot = BotManager.get(bot_id)
    if not bot or (dry_run is not None and bool(bot.get("dryRun")) != dry_run):
        return []
    if (bot.get("strategyType") or "dca") != "grid":
        return []
    return PositionService.get_grid_levels(bot_id=bot_id, dry_run=dry_run)


@router.get("/pair-precision/{bot_id}")
def get_pair_precision(
    bot_id: int,
    pair: str,
    side: str | None = Query(None),
    dry_run: bool | None = Query(None),
):
    """交易对 tick 精度对应的价格小数位（PRICE_FILTER），前端价格展示用"""
    bot = BotManager.get(bot_id)
    if not bot or (dry_run is not None and bool(bot.get("dryRun")) != dry_run):
        return {"pair": pair, "decimals": None}
    decimals = PositionService.get_price_decimals(bot_id=bot_id, pair=pair, side=side)
    return {"pair": pair, "decimals": decimals}


@router.get("/bot-positions/{bot_id}")
def get_bot_positions(bot_id: int, dry_run: bool | None = Query(None)):
    bot = BotManager.get(bot_id)
    if not bot or (dry_run is not None and bool(bot.get("dryRun")) != dry_run):
        return []
    positions = PositionService.get_open_positions(bot_id=bot_id, dry_run=dry_run)
    result = []
    for p in positions["long"]:
        result.append({**p, "side": "LONG"})
    for p in positions["short"]:
        result.append({**p, "side": "SHORT"})
    return result


def cache_refresh_loop():
    warmup_cache()
    while True:
        try:
            warmup_cache()
        except Exception as e:
            print(f"缓存刷新失败: {e}")

        # ★ 核心优化 2：从 60 秒改为 300 秒（5分钟），大幅降低请求频率
        time.sleep(300)


def warmup_cache():
    print("\n===== 开始预热K线缓存 =====")
    pairs = load_whitelist_pairs()

    # 仅为 30m 周期做预热（如果要支持前端随意切周期，建议前端切换时自行拉取）
    timeframes = ["30m"]

    for pair in pairs:
        for tf in timeframes:
            try:
                key = f"{pair}_{tf}"
                print(f"预热: {key}")
                ohlcv = exchange.fetch_ohlcv(pair, timeframe=tf, limit=1000)
                data = [
                    {"time": c[0], "open": c[1], "high": c[2], "low": c[3],
                     "close": c[4], "volume": c[5]}
                    for c in ohlcv
                ]
                kline_cache[key] = (time.time(), data)
            except Exception as e:
                print(f"{pair} 预热失败: {e}")

    print("===== K线缓存预热完成 =====\n")


@router.post("/event", dependencies=[Depends(get_service_or_current_user)])
def create_event(event: TradeEventCreate, db: Session = Depends(get_db)):
    # 用 candle_time 去重
    if event.candle_time:
        exists = db.query(TradeEvent).filter(
            TradeEvent.strategy == event.strategy,
            TradeEvent.pair == event.pair,
            TradeEvent.event_type == event.event_type,
            TradeEvent.candle_time == event.candle_time,
            TradeEvent.trade_id == event.trade_id
        ).first()
        if exists:
            return exists

    # 退化为用 time 做 5 分钟窗口去重
    else:
        # 事件时间由策略以 UTC ISO 写入，这里必须用 UTC，不能依赖进程本地时区
        # （Docker 容器是 UTC，Windows 宿主机是 UTC+8，用 now() 会差 8 小时导致去重失效）
        time_threshold = datetime.now(timezone.utc) - timedelta(minutes=5)
        exists = db.query(TradeEvent).filter(
            TradeEvent.strategy == event.strategy,
            TradeEvent.pair == event.pair,
            TradeEvent.event_type == event.event_type,
            TradeEvent.time >= time_threshold,
            TradeEvent.trade_id == event.trade_id
        ).first()
        if exists:
            return exists

    obj = TradeEvent(
        bot_id=event.bot_id,
        strategy=event.strategy,
        pair=event.pair,
        trade_id=event.trade_id,
        event_type=event.event_type,
        side=event.side,
        price=event.price,
        amount=event.amount,
        time=event.time,
        candle_time=event.candle_time,
        message=event.message
    )
    db.add(obj)
    db.commit()
    db.refresh(obj)
    return obj


@router.get("/events", response_model=list[TradeEventOut])
def get_events(
        bot_id: int | None = None,
        strategy: str | None = None,
        pair: str = None,
        dry_run: bool | None = None,
        db: Session = Depends(get_db),
):
    pairs = [pair, pair.replace(":USDT", ""), pair.replace("/", "")]
    q = db.query(TradeEvent).filter(TradeEvent.pair.in_(pairs))
    if bot_id is not None:
        q = q.filter(TradeEvent.bot_id == bot_id)
    elif dry_run is not None:
        ids = [b["id"] for b in BotManager.list_all() if bool(b.get("dryRun")) == dry_run]
        q = q.filter(TradeEvent.bot_id.in_(ids)) if ids else q.filter(False)
    if strategy:
        q = q.filter(TradeEvent.strategy == strategy)
    return q.order_by(TradeEvent.time).all()


@router.get("/grid/suggest")
def suggest_grid_range(
        pair: str,
        days: int = 30,
        timeframe: str = "1d"
):
    # ★ 核心优化 3：为智能建议添加 10 分钟缓存，防止用户狂点按钮
    cache_key = f"{pair}_{days}_{timeframe}"
    now = time.time()

    if cache_key in suggest_cache:
        cache_time, cached_data = suggest_cache[cache_key]
        if now - cache_time < 600:
            return cached_data

    try:
        limit = max(int(days), 10)
        ohlcv = exchange.fetch_ohlcv(pair, timeframe=timeframe, limit=limit)
        if not ohlcv or len(ohlcv) < 2:
            return {"error": "no data"}

        highs = [c[2] for c in ohlcv]
        lows = [c[3] for c in ohlcv]
        closes = [c[4] for c in ohlcv]

        high = max(highs)
        low = min(lows)
        current = closes[-1]

        lower_price = low * 0.97
        upper_price = high * 1.03

        if current >= upper_price:
            upper_price = current * 1.05
        if current <= lower_price:
            lower_price = current * 0.95

        result = {
            "lower_price": round(lower_price, 4),
            "upper_price": round(upper_price, 4),
            "raw_high": round(high, 4),
            "raw_low": round(low, 4),
            "current_price": round(current, 4),
            "suggest_grid_count": 20,
            "days": days,
        }

        # 写入缓存
        suggest_cache[cache_key] = (now, result)
        return result

    except Exception as e:
        print(f"[grid/suggest] error: {e}")
        return {"error": str(e)}