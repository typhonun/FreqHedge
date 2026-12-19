# backend/app/core/crypto.py
# 交易所密钥（apiSecret/passphrase）的对称加密层。
# 落库形式：enc:v1:<Fernet密文>；读取时自动识别前缀并解密。
# 未配置 FREQHEDGE_ENCRYPTION_KEY 时：加密为明文直存（并打告警日志）、
# 解密对明文原样返回，兼容开发环境；生产环境必须配置密钥。
import logging
import os

from cryptography.fernet import Fernet, InvalidToken

logger = logging.getLogger(__name__)

_PREFIX = "enc:v1:"


def _get_fernet() -> Fernet | None:
    key = os.getenv("FREQHEDGE_ENCRYPTION_KEY", "").strip()
    if not key:
        return None
    try:
        return Fernet(key.encode())
    except Exception as exc:
        raise RuntimeError(
            "FREQHEDGE_ENCRYPTION_KEY 格式无效：须为 Fernet 密钥"
            "（32 字节 urlsafe-base64）。生成命令："
            'python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"'
        ) from exc


_fernet = _get_fernet()

if _fernet is None:
    logger.warning(
        "[crypto] 未设置 FREQHEDGE_ENCRYPTION_KEY，apiSecret 将明文落库（仅限本地开发）"
    )


def is_encrypted(value: str | None) -> bool:
    return bool(value) and value.startswith(_PREFIX)


def encrypt_secret(plaintext: str | None) -> str:
    """明文 -> enc:v1:<密文>；空值原样返回；已加密的幂等不重复加密。"""
    if not plaintext:
        return plaintext or ""
    if is_encrypted(plaintext):
        return plaintext
    if _fernet is None:
        logger.warning("[crypto] 无加密密钥，apiSecret 明文落库，请尽快配置 FREQHEDGE_ENCRYPTION_KEY")
        return plaintext
    token = _fernet.encrypt(plaintext.encode()).decode()
    return f"{_PREFIX}{token}"


def decrypt_secret(stored: str | None) -> str:
    """enc:v1:<密文> -> 明文；明文（旧数据）原样返回；空值返回空串。"""
    if not stored:
        return ""
    if not is_encrypted(stored):
        return stored
    if _fernet is None:
        raise RuntimeError(
            "数据库中存在加密的 apiSecret，但未设置 FREQHEDGE_ENCRYPTION_KEY，无法解密。"
            "请在 backend/.env 中配置与加密时一致的密钥。"
        )
    try:
        return _fernet.decrypt(stored[len(_PREFIX):].encode()).decode()
    except InvalidToken as exc:
        raise RuntimeError("apiSecret 解密失败：FREQHEDGE_ENCRYPTION_KEY 与加密时不一致") from exc


def encrypt_account(account: dict | None) -> dict:
    """就地加密账户 dict 的 apiSecret/passphrase 字段（返回新 dict，不改原对象）。"""
    if not isinstance(account, dict):
        return {}
    out = dict(account)
    for field in ("apiSecret", "passphrase"):
        if out.get(field):
            out[field] = encrypt_secret(out[field])
    return out


def decrypt_account(account: dict | None) -> dict:
    """就地解密账户 dict 的 apiSecret/passphrase 字段（返回新 dict，不改原对象）。"""
    if not isinstance(account, dict):
        return {}
    out = dict(account)
    for field in ("apiSecret", "passphrase"):
        if out.get(field):
            out[field] = decrypt_secret(out[field])
    return out


def mask_account(account: dict | None) -> dict:
    """返回脱敏副本：apiSecret/passphrase 置 "***"（仅表示已设置），apiKey 保留后 4 位。

    供所有对外接口回吐使用，绝不下发明文/密文。
    """
    if not isinstance(account, dict):
        return {}
    out = dict(account)
    for field in ("apiSecret", "passphrase"):
        if out.get(field):
            out[field] = "***"
    api_key = out.get("apiKey") or ""
    if api_key:
        out["apiKey"] = ("****" + api_key[-4:]) if len(api_key) > 4 else "****"
    return out
