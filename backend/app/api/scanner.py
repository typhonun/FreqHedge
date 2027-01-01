# backend/app/api/scanner.py
from fastapi import APIRouter, Depends, Query, HTTPException
from app.api.auth import get_service_or_current_user
from pydantic import BaseModel
from typing import Optional
from app.services.grid_scanner import GridScanner
from app.services.license_service import require_feature
import asyncio
import logging
import time
import ccxt

logger = logging.getLogger(__name__)

router = APIRouter()
scanner = GridScanner()


def _scanner_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, ccxt.RequestTimeout):
        detail = "连接 Binance 超时，请检查网络或代理后重试"
    elif isinstance(exc, ccxt.RateLimitExceeded):
        detail = "Binance 请求过于频繁，请稍后重试"
    elif isinstance(exc, ccxt.NetworkError):
        detail = "连接 Binance 失败，请检查网络后重试"
    else:
        detail = "行情扫描失败，请稍后重试"
    logger.warning(f"[Scanner] 上游行情接口异常: {exc}")
    return HTTPException(502, detail)
class BotBoundsRequest(BaseModel):
    bot_id: int
    side: str = "long"
    days: int = 30
    pairs: Optional[list] = None
    persist: bool = True


@router.get("/grid", dependencies=[Depends(require_feature("scanner_multi"))])
async def scan_grid_pairs(
    volume_top_n: int = Query(200, ge=0, le=2000),
    mcap_max_rank: int = Query(200, ge=0, le=2000),
    optimal_min_score: float = Query(55.0, ge=0, le=100),
    min_atr_pct: float = Query(3.0, ge=0, le=100),
    max_hurst: float = Query(0.65, ge=0, le=1),
    max_adx: float = Query(0.0, ge=0, le=100),
    daily_trend_enable: bool = Query(False),
    daily_ema_fast: int = Query(20, ge=2, le=200),
    daily_ema_mid: int = Query(50, ge=3, le=300),
    daily_ema_slow: int = Query(200, ge=4, le=500),
):
    # 放到线程池执行，防止阻塞 FastAPI 主事件循环
    try:
        result = await asyncio.to_thread(
            scanner.scan,
            target_long=volume_top_n,
            target_short=volume_top_n,
            top_n=volume_top_n,
            mcap_max_rank=mcap_max_rank,
            min_score=optimal_min_score,
            min_atr_pct=min_atr_pct,
            max_hurst=max_hurst,
            max_adx=max_adx,
            daily_trend_enable=daily_trend_enable,
            daily_ema_fast=daily_ema_fast,
            daily_ema_mid=daily_ema_mid,
            daily_ema_slow=daily_ema_slow,
        )
    except ccxt.BaseError as exc:
        raise _scanner_http_error(exc) from exc
    return result


@router.get("/hedge", dependencies=[Depends(require_feature("scanner_multi"))])
async def scan_hedge_pairs(
    count: int = Query(10, ge=1, le=50),
    volume_top_n: int = Query(200, ge=0, le=2000),
    mcap_max_rank: int = Query(200, ge=0, le=2000),
    optimal_min_score: Optional[float] = Query(None, ge=0, le=100),
):
    """对冲模式选币：高波动 + 低方向性（ADX 低 / EMA 纠缠 / 震荡市）评分榜"""
    try:
        result = await asyncio.to_thread(
            scanner.scan_hedge,
            count,
            top_n=volume_top_n,
            mcap_max_rank=mcap_max_rank,
            min_score=optimal_min_score,
        )
    except ccxt.BaseError as exc:
        raise _scanner_http_error(exc) from exc
    return {"candidates": result}


@router.post("/range/bot", dependencies=[Depends(get_service_or_current_user)])
async def get_bot_range(req: BotBoundsRequest):
    if req.days not in (7, 30, 90):
        raise HTTPException(400, "days 只支持 7 / 30 / 90")

    pairs = req.pairs
    if not pairs:
        try:
            from app.services.bot_manager import BotManager
            bot = BotManager.get(req.bot_id) or {}
            pairs = bot.get("pair") or []
        except Exception:
            pairs = []

    if not pairs:
        raise HTTPException(400, "白名单为空")

    try:
        results = await asyncio.to_thread(scanner.get_all_ranges, pairs, req.days)
    except ccxt.BaseError as exc:
        raise _scanner_http_error(exc) from exc

    if req.persist:
        try:
            from app.core.config_manager import ConfigManager
            key = f"grid_prefetch_range_{req.bot_id}_{req.side}"
            # ★ 按 pair 逐个写入或者写个整体字典，这里写整体
            ConfigManager.set_bot_kv(key, {
                "days": req.days,
                "generated_at": time.time(),
                "pairs": results
            })
        except Exception:
            pass

    return {"success": True, "results": results}
