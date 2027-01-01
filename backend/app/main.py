# app/main.py

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from threading import Thread
import threading

from contextlib import asynccontextmanager
from config.settings import CORS_ORIGINS
from app.models import user as _user_model  # noqa 确保建表
from app.models import exchange_account as _exchange_account_model  # noqa 确保建表
from app.models import license as _license_model  # noqa 确保建表
from app.api import auth
from app.api import license as license_api
from app.api.auth import get_current_user, require_auth_or_service_callback
from app.api.chart import cache_refresh_loop
from app.services.risk_service import RiskService
from app.services.risk_config_service import RiskConfigService
from app.api.risk import router as risk_router
from app.api.position import router as position_router
from app.api.chart import router as chart_router
from app.api import exchange
from app.api import logs
from app.api import bots, backtest, combo
from app.api import scanner
from app.services.health_monitor import (
    start_health_monitor,
    stop_health_monitor,
)
from app.database import Base, engine

from app.scheduler.equity_scheduler import (
    start_scheduler,
    stop_scheduler
)
from app.services.bot_manager import BotManager


@asynccontextmanager
async def lifespan(app: FastAPI):

    Base.metadata.create_all(bind=engine)
    print("Database tables initialized.")

    RiskConfigService.load()

    start_scheduler()

    try:
        BotManager.cleanup_stale_drafts(max_age_minutes=60)
    except Exception as e:
        print(f"[startup] cleanup_stale_drafts failed: {e}")

    # 启动时把根目录 strategies/ 同步进 freqtrade 的 user_data/strategies/
    try:
        from app.core.strategy_sync import sync_strategies
        sync_strategies()
    except Exception as e:
        print(f"[startup] strategy sync failed: {e}")

    # 启动对账：核对 status='running' 的 bot 端口/进程/探测结果，
    # 纠正 DB 状态或重新拉起失联实例（必须在风控/健康监控启动前完成）
    try:
        from app.services.health_monitor import reconcile_running_bots_on_startup
        reconcile_running_bots_on_startup()
    except Exception as e:
        print(f"[startup] reconcile_running_bots failed: {e}")

    # 历史数据保留清理：启动后空闲时执行（内部会等待在跑任务结束）
    try:
        backtest.schedule_retention_cleanup(delay=15)
    except Exception as e:
        print(f"[startup] retention cleanup schedule failed: {e}")

    threading.Thread(
        target=RiskService.monitor,
        daemon=True
    ).start()

    Thread(
        target=cache_refresh_loop,
        daemon=True
    ).start()

    start_health_monitor()

    print("Application started.")

    yield

    stop_health_monitor()
    stop_scheduler()

    print("Application stopped.")


app = FastAPI(lifespan=lifespan)


app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition"],
)


@app.get("/")
def root():
    # 健康检查豁免鉴权：仅返回 ok，不暴露任何信息
    return "ok"


# 路由级统一鉴权：策略回调白名单（区间预取/持仓方向/事件上报/动态白名单扫描）
# 认可服务间密钥，其余接口只认用户 JWT（见 auth.require_auth_or_service_callback）。
_protected = [Depends(require_auth_or_service_callback)]

# =========================================================
# Routers —— 保留的
# =========================================================

app.include_router(position_router, prefix="/position", tags=["position"], dependencies=_protected)
app.include_router(chart_router,    prefix="/chart", tags=["chart"], dependencies=_protected)
app.include_router(bots.router,     prefix="/bots", tags=["bots"], dependencies=_protected)
app.include_router(backtest.router, prefix="/bots", tags=["backtest"], dependencies=_protected)
app.include_router(risk_router,     prefix="/api/risk", tags=["risk"], dependencies=_protected)
app.include_router(logs.router,     prefix="/logs", tags=["logs"], dependencies=_protected)
app.include_router(exchange.router, prefix="/exchange", tags=["exchange"], dependencies=_protected)
app.include_router(auth.router,     prefix="/auth", tags=["auth"])
app.include_router(scanner.router,  prefix="/api/scanner", tags=["scanner"], dependencies=_protected)
app.include_router(combo.router,    prefix="/combo", tags=["combo"], dependencies=_protected)
app.include_router(license_api.router, prefix="/license", tags=["license"], dependencies=_protected)