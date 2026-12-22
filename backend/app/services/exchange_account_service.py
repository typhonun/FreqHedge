# backend/app/services/exchange_account_service.py
# 交易所账户（地址簿）的持久化服务：CRUD + 密钥加解密 + 脱敏 + bot 引用统计。
import json
import secrets

from sqlalchemy.orm import Session

from app.core.crypto import encrypt_account, decrypt_account, mask_account
from app.models.exchange_account import ExchangeAccount

# 前端 localStorage 迁移用的旧 key（仅用于一次性导入识别，不再读写）
LEGACY_STORAGE_KEY = "exchange_api_accounts_v1"

MASKED_SECRET = "***"


def _mask(account: dict) -> dict:
    """对外返回的脱敏副本：apiSecret/passphrase -> "***"，apiKey -> "****后4位"。"""
    return mask_account(account)


def _is_masked_secret(value) -> bool:
    return value in (None, "", MASKED_SECRET)


def _is_masked_api_key(value) -> bool:
    return isinstance(value, str) and value.startswith("****")


class ExchangeAccountService:

    # ---------- 读 ----------
    @staticmethod
    def _to_dict(row: ExchangeAccount, *, masked: bool = True) -> dict:
        try:
            data = json.loads(row.data or "{}")
        except (TypeError, ValueError):
            data = {}
        data["id"] = row.id
        if masked:
            return _mask(decrypt_account(data))
        return decrypt_account(data)

    @staticmethod
    def list_accounts(db: Session, *, masked: bool = True) -> list[dict]:
        rows = db.query(ExchangeAccount).order_by(ExchangeAccount.created_at).all()
        accounts = [ExchangeAccountService._to_dict(r, masked=masked) for r in rows]
        if masked:
            usage = ExchangeAccountService._usage_map()
            for acc in accounts:
                acc["usedByBots"] = usage.get(acc["id"], 0)
        return accounts

    @staticmethod
    def get_account(db: Session, account_id: str, *, masked: bool = True) -> dict | None:
        row = db.query(ExchangeAccount).filter(ExchangeAccount.id == account_id).first()
        if not row:
            return None
        return ExchangeAccountService._to_dict(row, masked=masked)

    @staticmethod
    def get_credentials(db: Session, account_id: str) -> dict | None:
        """内部使用：返回解密后的 {exchange, apiKey, apiSecret, passphrase}。"""
        acc = ExchangeAccountService.get_account(db, account_id, masked=False)
        if not acc:
            return None
        return {
            "exchange": acc.get("exchange") or "",
            "apiKey": acc.get("apiKey") or "",
            "apiSecret": acc.get("apiSecret") or "",
            "passphrase": acc.get("passphrase") or "",
        }

    # ---------- 写 ----------
    @staticmethod
    def upsert(db: Session, account: dict) -> dict:
        """新建或更新账户。account 需含 id；密钥字段为脱敏占位时保留库中旧值。"""
        account_id = str(account.get("id") or "").strip()
        if not account_id:
            account_id = "acc_" + secrets.token_urlsafe(12)

        row = db.query(ExchangeAccount).filter(ExchangeAccount.id == account_id).first()
        existing = {}
        if row:
            try:
                existing = json.loads(row.data or "{}")
            except (TypeError, ValueError):
                existing = {}
            existing = decrypt_account(existing)

        # 合并：显式传入的字段覆盖；密钥类字段遇到脱敏占位则沿用旧值
        merged = dict(existing)
        for key, value in account.items():
            if key in ("apiSecret", "passphrase") and _is_masked_secret(value):
                continue
            if key == "apiKey" and (not value or _is_masked_api_key(value)):
                continue
            merged[key] = value
        merged["id"] = account_id
        merged["isSimulation"] = bool(merged.get("isSimulation"))
        merged["isProtected"] = bool(merged.get("isProtected"))
        merged["isDefault"] = bool(merged.get("isDefault"))
        merged["totalCapital"] = float(merged.get("totalCapital") or 0)
        merged["status"] = merged.get("status") or "ok"
        merged["lastChecked"] = merged.get("lastChecked") or ""

        if merged["isDefault"]:
            # 同一模式（实盘/模拟）内只允许一个默认账户
            for other in db.query(ExchangeAccount).all():
                if other.id == account_id:
                    continue
                try:
                    odata = json.loads(other.data or "{}")
                except (TypeError, ValueError):
                    odata = {}
                if bool(odata.get("isSimulation")) == merged["isSimulation"] and odata.get("isDefault"):
                    odata["isDefault"] = False
                    other.data = json.dumps(encrypt_account(odata), ensure_ascii=False)

        row = row or ExchangeAccount(id=account_id)
        row.data = json.dumps(encrypt_account(merged), ensure_ascii=False)
        db.add(row)
        db.commit()
        db.refresh(row)
        return ExchangeAccountService._to_dict(row, masked=True)

    @staticmethod
    def delete(db: Session, account_id: str) -> bool:
        row = db.query(ExchangeAccount).filter(ExchangeAccount.id == account_id).first()
        if not row:
            return False
        db.delete(row)
        db.commit()
        return True

    @staticmethod
    def update_fields(db: Session, account_id: str, fields: dict) -> dict | None:
        """轻量更新（status/totalCapital/lastChecked 等），不动密钥。"""
        acc = ExchangeAccountService.get_account(db, account_id, masked=False)
        if not acc:
            return None
        acc.update({k: v for k, v in fields.items() if v is not None})
        row = db.query(ExchangeAccount).filter(ExchangeAccount.id == account_id).first()
        row.data = json.dumps(encrypt_account(acc), ensure_ascii=False)
        db.commit()
        return ExchangeAccountService._to_dict(row, masked=True)

    # ---------- bot 引用 ----------
    @staticmethod
    def _usage_map() -> dict:
        """account_id -> 引用它的 bot 数量（懒加载 BotManager，避免循环导入）。"""
        try:
            from app.services.bot_manager import BotManager
            counts: dict = {}
            for bot in BotManager.list_all():
                aid = bot.get("exchangeAccountId")
                if aid:
                    counts[str(aid)] = counts.get(str(aid), 0) + 1
            return counts
        except Exception as e:
            print(f"[exchange_account] usage scan failed: {e}")
            return {}
