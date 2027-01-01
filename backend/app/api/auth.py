# backend/app/api/auth.py
import secrets
import time
from collections import defaultdict
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy.orm import Session
from config.settings import (
    DEV_MODE, FRONTEND_URL, MAIL_ENABLED, SERVICE_TOKEN,
    LOGIN_RATE_LIMIT_MAX_FAILS, LOGIN_RATE_LIMIT_WINDOW_SECONDS,
)
from app.db import get_db
from app.services.auth_service import AuthService
from app.services.mail_service import MailService
from typing import Optional

router = APIRouter()
security = HTTPBearer(auto_error=False)

# 登录失败计数：key = (ip, email)，value = [失败次数, 窗口起始时间戳]
# 纯内存实现，进程重启清零；窗口外自动重置
_login_fails: dict = defaultdict(lambda: [0, 0.0])


def _is_trusted_proxy(host: str) -> bool:
    """直连方是本机/内网（如 nginx 容器）时才采信转发头，避免公网客户端伪造。"""
    import ipaddress
    try:
        addr = ipaddress.ip_address((host or "").strip())
    except ValueError:
        return False
    return addr.is_loopback or addr.is_private or addr.is_link_local


def _client_ip(request: Request) -> str:
    """取真实客户端 IP：反向代理后 request.client.host 是代理 IP。

    仅当直连方是受信代理时读转发头：优先 X-Real-IP（nginx 用 $remote_addr
    覆盖，客户端传不进来），其次 X-Forwarded-For 的最右一项（最近一层代理
    追加的真实地址）；直连后端时忽略这些头，防止伪造绕过限流。
    """
    peer = request.client.host if request.client else "unknown"
    if not _is_trusted_proxy(peer):
        return peer
    real = (request.headers.get("x-real-ip") or "").strip()
    if real:
        return real
    xff = (request.headers.get("x-forwarded-for") or "").strip()
    if xff:
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        if parts:
            return parts[-1]
    return peer


def _check_login_rate_limit(ip: str, email: str) -> None:
    count, window_start = _login_fails[(ip, email.lower())]
    if count >= LOGIN_RATE_LIMIT_MAX_FAILS and (time.time() - window_start) < LOGIN_RATE_LIMIT_WINDOW_SECONDS:
        raise HTTPException(429, "登录失败次数过多，请稍后再试")


def _record_login_failure(ip: str, email: str) -> None:
    now = time.time()
    entry = _login_fails[(ip, email.lower())]
    if now - entry[1] >= LOGIN_RATE_LIMIT_WINDOW_SECONDS:
        entry[0] = 0
        entry[1] = now
    entry[0] += 1


def _clear_login_failures(ip: str, email: str) -> None:
    _login_fails.pop((ip, email.lower()), None)


# ================= Schemas =================
class UpdateProfileIn(BaseModel):
    nickname: str = Field(min_length=1, max_length=32)


class ChangePasswordIn(BaseModel):
    old_password: str = Field(min_length=1)
    new_password: str = Field(min_length=8, max_length=64)


class RegisterIn(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=64)
    nickname: str = Field(default="", max_length=32)


class LoginIn(BaseModel):
    email: EmailStr
    password: str


class ForgotIn(BaseModel):
    email: EmailStr


class ResetIn(BaseModel):
    token: str
    new_password: str = Field(min_length=8, max_length=64)


class VerifyIn(BaseModel):
    token: str


class UserOut(BaseModel):
    id: int
    email: str
    nickname: str
    is_verified: bool = False
    created_at: Optional[str] = None


# ================= 依赖 =================
def get_current_user(
    creds: HTTPAuthorizationCredentials = Depends(security),
    db: Session = Depends(get_db),
):
    if not creds:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    # decode_token 内部已校验签名与 exp（SECRET_KEY 来自环境变量）：
    # 签名错误 / 已过期一律返回 None，此处统一归并为 401
    payload = AuthService.decode_token(creds.credentials)
    if not payload or "sub" not in payload:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        uid = int(payload["sub"])
    except (TypeError, ValueError):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "Invalid token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    user = AuthService.get_by_id(db, uid)
    if not user or not user.is_active:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "User not found",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


def get_service_or_current_user(
    request: Request,
    creds: HTTPAuthorizationCredentials = Depends(security),
    db: Session = Depends(get_db),
):
    """策略进程回调与用户请求共用依赖（二选一通过即放行）。

    - 带 X-Service-Token 且与 SERVICE_TOKEN 常量时间比较相等 → 放行（返回 "service"）；
    - 否则回退到 JWT 用户校验（get_current_user 逻辑）。
    仅挂在策略反向调用的白名单端点上，其余接口仍只认 JWT。
    """
    svc = request.headers.get("X-Service-Token", "")
    if svc and secrets.compare_digest(svc, SERVICE_TOKEN):
        return "service"
    return get_current_user(creds=creds, db=db)


# 策略进程反向调用的回调白名单（method, 路径模式正则）。
# 路由级依赖聚合判断：名单内路径认可服务密钥，其余仍只认 JWT，
# 避免“服务密钥可调用所有接口”或“路由级 JWT 先行拦截导致密钥永远走不到”的问题。
import re as _re

_SERVICE_CALLBACK_PATTERNS = [
    ("POST", _re.compile(r"^/api/scanner/range/bot$")),
    ("GET", _re.compile(r"^/api/risk/direction$")),
    ("POST", _re.compile(r"^/chart/event$")),
    ("POST", _re.compile(r"^/bots/\d+/dynamic-whitelist-scan$")),
]


def require_auth_or_service_callback(
    request: Request,
    creds: HTTPAuthorizationCredentials = Depends(security),
    db: Session = Depends(get_db),
):
    """路由级统一鉴权：回调白名单走服务密钥/JWT 双通道，其余接口只认 JWT。"""
    svc = request.headers.get("X-Service-Token", "")
    if svc and secrets.compare_digest(svc, SERVICE_TOKEN):
        for method, pattern in _SERVICE_CALLBACK_PATTERNS:
            if request.method == method and pattern.match(request.url.path):
                return "service"
    return get_current_user(creds=creds, db=db)


# ================= 路由 =================
@router.post("/register")
async def register(body: RegisterIn, db: Session = Depends(get_db)):
    if AuthService.get_by_email(db, body.email):
        raise HTTPException(400, "该邮箱已被注册")
    user = AuthService.create_user(db, body.email, body.password, body.nickname)

    # ★ 开发模式或未配置 SMTP 时不发邮件（不报错，避免本地调试被卡住），
    # 但把验证链接返回，方便本地走通验证流程
    verify_url = f"{FRONTEND_URL}/verify-email?token={user.verify_token}"
    if DEV_MODE or not MAIL_ENABLED:
        print(f"[DEV] 验证链接 for {user.email}: {verify_url}")
    else:
        try:
            await MailService.send_verify_email(user.email, user.verify_token)
        except Exception as e:
            print(f"[auth] send verify mail failed: {e}")

    token = AuthService.create_access_token(user.id, user.email)
    resp = {
        "access_token": token,
        "token_type": "bearer",
        "user": {
            "id": user.id,
            "email": user.email,
            "nickname": user.nickname,
            "is_verified": user.is_verified,
            "created_at": user.created_at.isoformat() if user.created_at else None,
        },
    }
    if DEV_MODE or not MAIL_ENABLED:
        resp["dev_verify_url"] = verify_url
    return resp


@router.post("/login")
def login(body: LoginIn, request: Request, db: Session = Depends(get_db)):
    ip = _client_ip(request)
    _check_login_rate_limit(ip, body.email)

    user = AuthService.get_by_email(db, body.email)
    if not user or not AuthService.verify_password(body.password, user.password_hash):
        _record_login_failure(ip, body.email)
        raise HTTPException(401, "邮箱或密码错误")
    if not user.is_active:
        raise HTTPException(403, "账号已被禁用")

    _clear_login_failures(ip, body.email)
    user.last_login = datetime.utcnow()
    db.commit()

    token = AuthService.create_access_token(user.id, user.email)
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": {
            "id": user.id,
            "email": user.email,
            "nickname": user.nickname,
            "is_verified": user.is_verified,
            "created_at": user.created_at.isoformat() if user.created_at else None,
        },
    }


@router.get("/me", response_model=UserOut)
def me(user=Depends(get_current_user)):
    return {
        "id": user.id,
        "email": user.email,
        "nickname": user.nickname,
        "is_verified": user.is_verified,
        "created_at": user.created_at.isoformat() if user.created_at else None,
    }


@router.put("/profile", response_model=UserOut)
def update_profile(
    body: UpdateProfileIn,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    user = AuthService.update_nickname(db, user, body.nickname)
    return {
        "id": user.id,
        "email": user.email,
        "nickname": user.nickname,
        "is_verified": user.is_verified,
        "created_at": user.created_at.isoformat() if user.created_at else None,
    }


@router.post("/change-password")
def change_password(
    body: ChangePasswordIn,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """修改当前用户的密码"""
    ok = AuthService.change_password(db, user, body.old_password, body.new_password)
    if not ok:
        raise HTTPException(400, "原密码错误")
    return {"success": True, "message": "密码修改成功"}


@router.post("/logout")
def logout():
    return {"success": True}


@router.post("/forgot")
async def forgot(body: ForgotIn, db: Session = Depends(get_db)):
    user = AuthService.get_by_email(db, body.email)

    # 用户不存在：仍然返回成功，防止枚举邮箱
    if not user:
        return {"success": True, "message": "如果邮箱存在，重置链接已发送"}

    # 生成 token（无论开发/生产都要生成）
    token = AuthService.gen_reset_token(db, user)
    reset_url = f"{FRONTEND_URL}/reset-password?token={token}"

    # ★ 开发模式或未配置 SMTP：不真发邮件，直接把链接返回仅供本地调试
    if DEV_MODE or not MAIL_ENABLED:
        print(f"[DEV] 重置链接 for {user.email}: {reset_url}")
        return {
            "success": True,
            "dev_mode": True,
            "dev_reset_url": reset_url,
            "message": "开发/未配置邮件模式：重置链接已生成",
        }

    # 生产模式：发邮件
    try:
        await MailService.send_reset_email(user.email, token)
    except Exception as e:
        print(f"[auth] send reset mail failed: {e}")

    return {"success": True, "message": "如果邮箱存在，重置链接已发送"}


@router.post("/reset")
def reset(body: ResetIn, db: Session = Depends(get_db)):
    ok = AuthService.consume_reset_token(db, body.token, body.new_password)
    if not ok:
        raise HTTPException(400, "重置链接无效或已过期")
    return {"success": True}


@router.post("/verify")
def verify(body: VerifyIn, db: Session = Depends(get_db)):
    """消费邮箱验证 token。公开接口：验证链接可能在未登录状态下打开。"""
    ok = AuthService.consume_verify_token(db, body.token)
    if not ok:
        raise HTTPException(400, "验证链接无效或已过期")
    return {"success": True, "message": "邮箱验证成功"}


@router.post("/send-verify")
async def send_verify(
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """重新发送验证邮件"""
    if user.is_verified:
        return {"success": True, "message": "邮箱已验证"}

    # 生成新 token（防止旧 token 泄漏）
    user.verify_token = secrets.token_urlsafe(32)
    db.commit()

    verify_url = f"{FRONTEND_URL}/verify-email?token={user.verify_token}"
    if DEV_MODE or not MAIL_ENABLED:
        print(f"[DEV] 验证链接 for {user.email}: {verify_url}")
        return {"success": True, "dev_verify_url": verify_url,
                "message": "开发/未配置邮件模式：验证链接已生成"}

    try:
        await MailService.send_verify_email(user.email, user.verify_token)
    except Exception as e:
        print(f"[auth] send verify mail failed: {e}")
        raise HTTPException(500, "邮件发送失败，请稍后重试")

    return {"success": True, "message": "验证邮件已发送"}