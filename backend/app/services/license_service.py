# backend/app/services/license_service.py
"""订阅授权：本地状态机、令牌验签、配额与功能门控。

设计要点：
- 未激活（无 license_key）按免费档运行，不是错误状态；
- 开发模式（非生产 / DEMO）或 FREQHEDGE_LICENSE_ENFORCE=false 时全部门控放行；
- 到期不主动停止已运行 bot，只阻断开新仓的新动作（新建/启动/回测/扫描/导出）。
"""
import base64
import json
import os
import secrets
from datetime import datetime, timedelta, timezone

import requests
from fastapi import HTTPException

from config import settings
from app.database import SessionLocal
from app.models.license import LicenseState

APP_VERSION = os.getenv("FREQHEDGE_VERSION", "unknown")

FREE_ENTITLEMENT = {
    "plan": "free",
    "features": [],
    "limits": {"bots": 1, "exchange_accounts": 1, "backtest_concurrency": 1},
}

FEATURE_LABELS = {
    "scanner_multi": "多因子选币 / 动态白名单",
    "hedge_group": "网格多空对冲组",
    "portfolio_risk": "组合级全局风控",
    "backtest_export": "回测报告导出",
}

RESOURCE_LABELS = {
    "bots": "机器人数量",
    "exchange_accounts": "交易所账户数量",
    "backtest_concurrency": "并发回测任务数",
}


def _b64url_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _parse_token_payload(token: str) -> dict | None:
    """验签并解析令牌（不校验 exp，exp 由调用方按场景判断）。"""
    try:
        body_b64, sig_b64 = (token or "").split(".", 1)
        body = _b64url_decode(body_b64)
        sig = _b64url_decode(sig_b64)
        pub = _load_public_key()
        if pub is None:
            return None
        pub.verify(sig, body)
        payload = json.loads(body.decode("utf-8"))
        return payload if isinstance(payload, dict) else None
    except Exception:
        return None


def _load_public_key():
    raw = (settings.LICENSE_PUBLIC_KEY or "").strip()
    if not raw:
        return None
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        if raw.startswith("-----BEGIN"):
            return serialization.load_pem_public_key(raw.encode())
        return Ed25519PublicKey.from_public_bytes(_b64url_decode(raw))
    except Exception:
        return None


def _enforcement_active() -> bool:
    if not settings.LICENSE_ENFORCE:
        return False
    if not settings.IS_PRODUCTION or settings.DEV_MODE:
        return False
    return True


def _now() -> datetime:
    return datetime.utcnow()


def _now_ts() -> float:
    return datetime.now(timezone.utc).timestamp()


class LicenseService:

    # ---------- 本地状态行 ----------
    @staticmethod
    def _get_or_create_row(db=None) -> LicenseState:
        own = db is None
        if own:
            db = SessionLocal()
        try:
            row = db.query(LicenseState).filter(LicenseState.id == 1).first()
            if not row:
                row = LicenseState(
                    id=1,
                    instance_id=secrets.token_urlsafe(18),
                    status="unlicensed",
                )
                db.add(row)
                db.commit()
                db.refresh(row)
            elif not row.instance_id:
                row.instance_id = secrets.token_urlsafe(18)
                db.commit()
                db.refresh(row)
            return row
        finally:
            if own:
                db.close()

    @staticmethod
    def get_instance_id() -> str:
        return LicenseService._get_or_create_row().instance_id

    @staticmethod
    def _mask_key(key: str | None) -> str:
        key = (key or "").strip()
        if not key:
            return ""
        if len(key) <= 8:
            return "****"
        return f"{key[:4]}****{key[-4:]}"

    # ---------- 状态计算 ----------
    @staticmethod
    def get_state() -> dict:
        row = LicenseService._get_or_create_row()
        enforced = _enforcement_active()

        base = {
            "enforced": enforced,
            "instance_id": row.instance_id,
            "license_key_masked": LicenseService._mask_key(row.license_key),
            "last_success_at": row.last_success_at.isoformat() if row.last_success_at else None,
            "last_error": row.last_error,
            "usage": LicenseService.current_usage_all(),
        }

        if not enforced:
            payload = _parse_token_payload(row.token) if row.token else None
            ent = LicenseService._entitlement_from_payload(payload)
            base.update({**ent, "effective": "dev", "token_expires_at": None})
            return base

        now = _now()
        payload = _parse_token_payload(row.token) if row.token else None
        ent = LicenseService._entitlement_from_payload(payload) if row.license_key else dict(FREE_ENTITLEMENT)

        if not row.license_key:
            effective = "unlicensed"
            ent = dict(FREE_ENTITLEMENT)
        elif (row.status or "").lower() == "expired":
            effective = "expired"
        elif payload and int(payload.get("exp") or 0) > _now_ts():
            effective = "active"
        elif row.last_success_at and now - row.last_success_at < timedelta(days=settings.LICENSE_OFFLINE_GRACE_DAYS):
            effective = "grace"
        else:
            effective = "expired"

        exp_ts = payload.get("exp") if payload else None
        base.update({
            **ent,
            "effective": effective,
            "token_expires_at": (
                datetime.utcfromtimestamp(int(exp_ts)).isoformat() if exp_ts else None
            ),
        })
        return base

    @staticmethod
    def _entitlement_from_payload(payload: dict | None) -> dict:
        if not payload:
            return dict(FREE_ENTITLEMENT)
        features = payload.get("features")
        limits = payload.get("limits")
        return {
            "plan": payload.get("plan") or "free",
            "features": list(features) if isinstance(features, list) else [],
            "limits": dict(limits) if isinstance(limits, dict) else dict(FREE_ENTITLEMENT["limits"]),
        }

    # ---------- 激活与心跳 ----------
    @staticmethod
    def _post(path: str, body: dict, timeout: int = 10):
        url = f"{settings.LICENSE_SERVER_URL}{path}"
        return requests.post(url, json=body, timeout=timeout)

    @staticmethod
    def activate(license_key: str) -> dict:
        key = (license_key or "").strip().upper()
        if not key:
            raise HTTPException(400, detail={"code": "BAD_REQUEST", "message": "请输入 License Key"})
        if not settings.LICENSE_SERVER_URL:
            raise HTTPException(400, detail={"code": "NOT_CONFIGURED", "message": "未配置授权服务地址"})
        row = LicenseService._get_or_create_row()
        try:
            resp = LicenseService._post("/activate", {
                "license_key": key,
                "instance_id": row.instance_id,
                "app_version": APP_VERSION,
            })
        except requests.RequestException as exc:
            raise HTTPException(502, detail={"code": "SERVER_UNREACHABLE", "message": f"无法连接授权服务：{exc}"})

        if resp.status_code != 200:
            body = _safe_json(resp)
            detail = body.get("detail") if isinstance(body.get("detail"), dict) else body
            code = (detail or {}).get("code") or "ACTIVATION_FAILED"
            message = (detail or {}).get("message") or "激活失败"
            status_code = resp.status_code if resp.status_code in (400, 403, 404, 409) else 400
            raise HTTPException(status_code, detail={"code": code, "message": message})

        data = _safe_json(resp)
        token = data.get("token")
        payload = _parse_token_payload(token)
        if not payload:
            raise HTTPException(500, detail={
                "code": "TOKEN_INVALID",
                "message": "授权服务返回的令牌无法验证，请检查 FREQHEDGE_LICENSE_PUBLIC_KEY 配置",
            })

        db = SessionLocal()
        try:
            row = db.query(LicenseState).filter(LicenseState.id == 1).first()
            row.license_key = key
            row.token = token
            row.plan = payload.get("plan") or "free"
            row.status = "active"
            row.last_success_at = _now()
            row.last_error = None
            db.commit()
        finally:
            db.close()
        return LicenseService.get_state()

    @staticmethod
    def heartbeat():
        """向授权服务续签；网络错误仅记录，不改变已有令牌与 last_success_at。"""
        row = LicenseService._get_or_create_row()
        if not row.license_key or not settings.LICENSE_SERVER_URL:
            return None
        try:
            resp = LicenseService._post("/heartbeat", {
                "license_key": row.license_key,
                "instance_id": row.instance_id,
            })
        except requests.RequestException as exc:
            LicenseService._set_error(str(exc))
            return None

        db = SessionLocal()
        try:
            row = db.query(LicenseState).filter(LicenseState.id == 1).first()
            if resp.status_code == 200:
                data = _safe_json(resp)
                token = data.get("token")
                payload = _parse_token_payload(token)
                if not payload:
                    row.last_error = "invalid token from server"
                    db.commit()
                    return None
                row.token = token
                row.plan = payload.get("plan") or row.plan
                row.status = "active"
                row.last_success_at = _now()
                row.last_error = None
                db.commit()
            else:
                body = _safe_json(resp)
                detail = body.get("detail") if isinstance(body.get("detail"), dict) else body
                code = (detail or {}).get("code") or "HEARTBEAT_FAILED"
                message = (detail or {}).get("message") or ""
                row.last_error = f"{code}: {message}"[:255]
                if code in ("EXPIRED", "REVOKED", "NOT_ACTIVATED", "NOT_FOUND"):
                    row.status = "expired"
                db.commit()
        finally:
            db.close()
        return None

    @staticmethod
    def _set_error(message: str) -> None:
        db = SessionLocal()
        try:
            row = db.query(LicenseState).filter(LicenseState.id == 1).first()
            if row:
                row.last_error = (message or "")[:255]
                db.commit()
        finally:
            db.close()

    @staticmethod
    def deactivate() -> dict:
        """解绑当前实例（释放激活槽位），并清空本地授权。"""
        row = LicenseService._get_or_create_row()
        if row.license_key and settings.LICENSE_SERVER_URL:
            try:
                LicenseService._post("/deactivate", {
                    "license_key": row.license_key,
                    "instance_id": row.instance_id,
                })
            except requests.RequestException:
                pass
        db = SessionLocal()
        try:
            row = db.query(LicenseState).filter(LicenseState.id == 1).first()
            row.license_key = None
            row.token = None
            row.plan = None
            row.status = "unlicensed"
            row.last_success_at = None
            row.last_error = None
            db.commit()
        finally:
            db.close()
        return LicenseService.get_state()

    # ---------- 配额 ----------
    @staticmethod
    def quota_limit(resource: str) -> int:
        state = LicenseService.get_state()
        limits = state.get("limits") or FREE_ENTITLEMENT["limits"]
        try:
            limit = int(limits.get(resource, FREE_ENTITLEMENT["limits"].get(resource, 1)))
        except (TypeError, ValueError):
            limit = 1
        if resource == "backtest_concurrency":
            try:
                from app.services.backtest_job import _backtest_job_limit
                limit = min(limit, _backtest_job_limit())
            except Exception:
                pass
        return max(0, limit)

    @staticmethod
    def current_usage_all() -> dict:
        return {
            "bots": LicenseService.current_usage("bots"),
            "exchange_accounts": LicenseService.current_usage("exchange_accounts"),
            "backtest_concurrency": LicenseService.current_usage("backtest_concurrency"),
        }

    @staticmethod
    def current_usage(resource: str) -> int:
        if resource == "bots":
            try:
                from app.services.bot_manager import BotManager
                return len([b for b in BotManager.list_all() if (b.get("status") or "") != "draft"])
            except Exception:
                return 0
        if resource == "exchange_accounts":
            try:
                from app.models.exchange_account import ExchangeAccount
                db = SessionLocal()
                try:
                    return db.query(ExchangeAccount).count()
                finally:
                    db.close()
            except Exception:
                return 0
        if resource == "backtest_concurrency":
            try:
                from app.services.backtest_job import list_jobs
                return len([
                    j for j in list_jobs()
                    if j.get("kind") == "backtest" and j.get("status") in ("pending", "queued", "running")
                ])
            except Exception:
                return 0
        return 0

    # ---------- 配置特征识别 ----------
    @staticmethod
    def features_used_by_config(data: dict) -> list[str]:
        if not isinstance(data, dict):
            return []
        features: list[str] = []
        base = data.get("base") if isinstance(data.get("base"), dict) else {}
        grid_cfg = data.get("gridConfig") or {}
        grid = grid_cfg.get("grid") if isinstance(grid_cfg.get("grid"), dict) else grid_cfg
        if not isinstance(grid, dict):
            grid = {}

        if bool(grid.get("hedge_mode")) or str(grid.get("hedge_group") or "").strip():
            features.append("hedge_group")

        scan = (
            bool(grid.get("scanner_enabled"))
            or bool(grid.get("dynamic_whitelist"))
            or str(base.get("pairSelectionMode") or "").lower() in ("scanner", "hedge")
        )
        if not scan:
            for key in ("longConfig", "shortConfig"):
                cfg = data.get(key) if isinstance(data.get(key), dict) else {}
                ps = cfg.get("pair_switch") if isinstance(cfg.get("pair_switch"), dict) else {}
                if str(ps.get("mode") or "").lower() == "scanner" or bool(ps.get("dynamic_whitelist")):
                    scan = True
                    break
        if scan:
            features.append("scanner_multi")
        return features

    # ---------- 门控异常 ----------
    @staticmethod
    def raise_feature_locked(feature: str):
        label = FEATURE_LABELS.get(feature, feature)
        raise HTTPException(403, detail={
            "code": "FEATURE_LOCKED",
            "feature": feature,
            "message": f"当前套餐未解锁「{label}」，请升级订阅后使用",
        })

    @staticmethod
    def raise_quota_exceeded(resource: str, limit: int, current: int):
        label = RESOURCE_LABELS.get(resource, resource)
        raise HTTPException(403, detail={
            "code": "QUOTA_EXCEEDED",
            "resource": resource,
            "limit": limit,
            "current": current,
            "message": f"当前套餐「{label}」上限为 {limit}，已达 {current}，请升级订阅",
        })

    @staticmethod
    def raise_expired():
        raise HTTPException(403, detail={
            "code": "LICENSE_EXPIRED",
            "message": "订阅已到期且超过离线宽限期，请续费并重新激活",
        })

    # ---------- 供路由调用的校验函数 ----------
    @staticmethod
    def ensure_features_allowed(features) -> None:
        if not _enforcement_active():
            return
        state = LicenseService.get_state()
        allowed = set(state.get("features") or [])
        for feature in features or []:
            if feature not in allowed:
                LicenseService.raise_feature_locked(feature)

    @staticmethod
    def ensure_config_allowed(data: dict) -> None:
        LicenseService.ensure_features_allowed(LicenseService.features_used_by_config(data))

    @staticmethod
    def ensure_quota(resource: str) -> None:
        if not _enforcement_active():
            return
        limit = LicenseService.quota_limit(resource)
        current = LicenseService.current_usage(resource)
        if current >= limit:
            LicenseService.raise_quota_exceeded(resource, limit, current)

    @staticmethod
    def ensure_can_start() -> None:
        if not _enforcement_active():
            return
        state = LicenseService.get_state()
        if state.get("effective") == "expired":
            LicenseService.raise_expired()


def _safe_json(resp) -> dict:
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


# ---------- FastAPI 依赖工厂 ----------
def require_feature(feature: str):
    def _dep():
        LicenseService.ensure_features_allowed([feature])
    return _dep


def enforce_quota(resource: str):
    def _dep():
        LicenseService.ensure_quota(resource)
    return _dep


def require_can_start():
    LicenseService.ensure_can_start()


def ensure_feature_unless_service(request, feature: str) -> None:
    """策略进程（X-Service-Token）回调不做功能门控；用户请求走正常门控。"""
    svc = request.headers.get("X-Service-Token", "") if request is not None else ""
    if svc and secrets.compare_digest(svc, settings.SERVICE_TOKEN):
        return
    LicenseService.ensure_features_allowed([feature])
