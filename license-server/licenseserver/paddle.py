# license-server/licenseserver/paddle.py
"""Paddle webhook 验签与客户邮箱查询。"""
import hashlib
import hmac
import time

import requests

from . import config


def verify_signature(header: str, raw_body: bytes, secret: str, tolerance: int | None = None) -> bool:
    """校验 Paddle-Signature: ts=<unix>;h1=<hex>。

    签名内容为 f"{ts}:{raw_body}"，HMAC-SHA256，密钥为 webhook secret。
    """
    if not header or not secret:
        return False
    parts = {}
    for item in header.split(";"):
        if "=" in item:
            k, _, v = item.partition("=")
            parts[k.strip()] = v.strip()
    ts = parts.get("ts", "")
    h1 = parts.get("h1", "")
    if not ts or not h1:
        return False
    try:
        ts_int = int(ts)
    except ValueError:
        return False
    tol = config.PADDLE_SIGNATURE_TOLERANCE_SECONDS if tolerance is None else tolerance
    if abs(time.time() - ts_int) > tol:
        return False
    signed_payload = f"{ts}:".encode("utf-8") + raw_body
    expected = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, h1.lower())


def fetch_customer_email(customer_id: str) -> str:
    """通过 Paddle API 查客户邮箱；未配置 API key 或查询失败时返回空串。"""
    if not customer_id or not config.PADDLE_API_KEY:
        return ""
    try:
        resp = requests.get(
            f"{config.PADDLE_API_BASE}/customers/{customer_id}",
            headers={"Authorization": f"Bearer {config.PADDLE_API_KEY}"},
            timeout=10,
        )
        if resp.status_code != 200:
            return ""
        data = (resp.json() or {}).get("data") or {}
        return str(data.get("email") or "").strip()
    except Exception:
        return ""
