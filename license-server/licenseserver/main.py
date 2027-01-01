# license-server/licenseserver/main.py
"""FreqHedge 授权服务入口。

启动：
  uvicorn licenseserver.main:app --host 0.0.0.0 --port 9100
"""
import json
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from . import config, db, paddle, service

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("license-server")


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    if not config.SIGNING_PRIVATE_KEY:
        logger.warning("[license-server] LS_SIGNING_PRIVATE_KEY 未配置，/activate 与 /heartbeat 将失败")
    if not config.PADDLE_WEBHOOK_SECRET:
        logger.warning("[license-server] LS_PADDLE_WEBHOOK_SECRET 未配置，Paddle webhook 验签将全部失败")
    yield


app = FastAPI(lifespan=lifespan)


class ActivateIn(BaseModel):
    license_key: str
    instance_id: str
    app_version: str = ""


class HeartbeatIn(BaseModel):
    license_key: str
    instance_id: str


class DeactivateIn(BaseModel):
    license_key: str
    instance_id: str


def _error(exc: service.LicenseError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"code": exc.code, "message": exc.message},
    )


@app.get("/health")
def health():
    return {"ok": True}


@app.post("/webhooks/paddle")
async def paddle_webhook(request: Request):
    raw_body = await request.body()
    signature = request.headers.get("Paddle-Signature", "")
    if not paddle.verify_signature(signature, raw_body, config.PADDLE_WEBHOOK_SECRET):
        logger.warning("[license-server] Paddle webhook 验签失败")
        return JSONResponse(status_code=400, content={"code": "BAD_SIGNATURE", "message": "invalid signature"})

    try:
        event = json.loads(raw_body.decode("utf-8"))
    except Exception:
        return JSONResponse(status_code=400, content={"code": "BAD_BODY", "message": "invalid json"})

    try:
        result = service.handle_event(event)
        logger.info("[license-server] webhook handled: %s", result)
        return {"received": True, "result": result}
    except Exception as exc:
        # 不向 Paddle 抛 5xx，避免无意义重试；记录日志人工排查
        logger.exception("[license-server] webhook 处理异常: %s", exc)
        return {"received": True, "error": str(exc)}


@app.post("/activate")
def activate(body: ActivateIn):
    try:
        with db.get_conn() as conn:
            return service.activate(conn, body.license_key, body.instance_id, body.app_version)
    except service.LicenseError as exc:
        return _error(exc)


@app.post("/heartbeat")
def heartbeat(body: HeartbeatIn):
    try:
        with db.get_conn() as conn:
            return service.heartbeat(conn, body.license_key, body.instance_id)
    except service.LicenseError as exc:
        return _error(exc)


@app.post("/deactivate")
def deactivate(body: DeactivateIn):
    try:
        with db.get_conn() as conn:
            service.deactivate(conn, body.license_key, body.instance_id)
        return {"success": True}
    except service.LicenseError as exc:
        return _error(exc)
