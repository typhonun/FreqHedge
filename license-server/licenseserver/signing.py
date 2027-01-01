# license-server/licenseserver/signing.py
"""Ed25519 令牌签发与验签（紧凑格式：base64url(payload).base64url(signature)）。"""
import base64
import json

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def generate_keypair() -> tuple[str, str]:
    """返回 (private_key_b64, public_key_b64)，均可直接写入环境变量。"""
    priv = Ed25519PrivateKey.generate()
    priv_raw = priv.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_raw = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return _b64url_encode(priv_raw), _b64url_encode(pub_raw)


def _load_private_key(raw: str) -> Ed25519PrivateKey:
    raw = (raw or "").strip()
    if not raw:
        raise ValueError("LS_SIGNING_PRIVATE_KEY 未配置")
    if raw.startswith("-----BEGIN"):
        return serialization.load_pem_private_key(raw.encode(), password=None)
    return Ed25519PrivateKey.from_private_bytes(_b64url_decode(raw))


def public_key_from_b64(raw: str) -> Ed25519PublicKey:
    raw = (raw or "").strip()
    if not raw:
        raise ValueError("公钥未配置")
    if raw.startswith("-----BEGIN"):
        return serialization.load_pem_public_key(raw.encode())
    return Ed25519PublicKey.from_public_bytes(_b64url_decode(raw))


def public_key_b64_from_private(raw_private: str) -> str:
    priv = _load_private_key(raw_private)
    pub_raw = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return _b64url_encode(pub_raw)


def sign_token(payload: dict, private_key_b64: str) -> str:
    priv = _load_private_key(private_key_b64)
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    sig = priv.sign(body)
    return f"{_b64url_encode(body)}.{_b64url_encode(sig)}"


def verify_token(token: str, public_key_b64: str) -> dict | None:
    try:
        body_b64, sig_b64 = (token or "").split(".", 1)
        body = _b64url_decode(body_b64)
        sig = _b64url_decode(sig_b64)
        public_key_from_b64(public_key_b64).verify(sig, body)
        payload = json.loads(body.decode("utf-8"))
        return payload if isinstance(payload, dict) else None
    except Exception:
        return None
