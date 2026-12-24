"""_resolve_exchange_account 保留原有快照 / 拒绝脱敏值入库 测试。"""
import json

from app import database
from app.core.crypto import decrypt_account, encrypt_account
from app.services import bot_manager
from app.services.bot_manager import BotManager, _resolve_exchange_account
from app.services.exchange_account_service import ExchangeAccountService


class _DummySession:
    def close(self):
        pass


def _patch_missing_account(monkeypatch, creds=None):
    monkeypatch.setattr(database, "SessionLocal", lambda: _DummySession())
    monkeypatch.setattr(
        ExchangeAccountService,
        "get_credentials",
        staticmethod(lambda db, account_id: creds),
    )


def _patch_db(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_manager, "DB_PATH", tmp_path / "dcatp_test.db")
    bot_manager._ensure_table()
    bot_manager._migrate()


def test_resolve_keeps_existing_snapshot_when_account_missing(monkeypatch):
    _patch_missing_account(monkeypatch, None)
    existing = {
        "exchange": "binance",
        "apiKey": "real-key",
        "apiSecret": "real-secret",
    }
    base = {"exchangeAccountId": "deleted-account", "exchangeAccount": None}
    assert _resolve_exchange_account(base, existing=existing) == existing


def test_resolve_rejects_masked_payload_and_preserves_existing(monkeypatch):
    _patch_missing_account(monkeypatch, None)
    existing = {"exchange": "binance", "apiKey": "real-key", "apiSecret": "real-secret"}
    masked = {"exchange": "binance", "apiKey": "****1234", "apiSecret": "***"}

    # 新建无原有快照：脱敏值绝不入库
    assert _resolve_exchange_account({"exchangeAccount": masked}, existing=None) == {}
    # 更新有原有快照：保留原有真实凭据
    assert _resolve_exchange_account({"exchangeAccount": masked}, existing=existing) == existing
    # 仅 passphrase 被脱敏同样拒绝
    partial_masked = {"exchange": "okx", "apiKey": "k", "apiSecret": "s", "passphrase": "***"}
    assert _resolve_exchange_account({"exchangeAccount": partial_masked}, existing=existing) == existing


def test_resolve_uses_account_book_and_rejects_masked_resolution(monkeypatch):
    existing = {"exchange": "binance", "apiKey": "old-key", "apiSecret": "old-secret"}
    real = {"exchange": "binance", "apiKey": "new-key", "apiSecret": "new-secret", "passphrase": ""}
    _patch_missing_account(monkeypatch, real)
    base = {
        "exchangeAccountId": "acc-1",
        "exchangeAccount": {"exchange": "binance", "apiKey": "****1234", "apiSecret": "***"},
    }
    assert _resolve_exchange_account(base, existing=existing) == real

    # 地址簿返回脱敏值（异常数据）也不能入库，回退保留原有快照
    _patch_missing_account(
        monkeypatch,
        {"exchange": "binance", "apiKey": "****1234", "apiSecret": "***", "passphrase": ""},
    )
    assert _resolve_exchange_account(base, existing=existing) == existing
    assert _resolve_exchange_account(base, existing=None) == {}


def test_resolve_accepts_plaintext_account_snapshot(monkeypatch):
    _patch_missing_account(monkeypatch, None)
    plain = {"exchange": "bybit", "apiKey": "key", "apiSecret": "secret"}
    assert _resolve_exchange_account({"exchangeAccount": plain}, existing=None) == plain


def test_update_preserves_db_exchange_account_when_lookup_fails(tmp_path, monkeypatch):
    _patch_db(tmp_path, monkeypatch)
    _patch_missing_account(monkeypatch, None)
    stored = {
        "exchange": "binance",
        "apiKey": "real-key",
        "apiSecret": "real-secret",
    }
    with bot_manager._conn() as c:
        cur = c.execute(
            "INSERT INTO bots (name, pair, capital, status, exchangeAccountId, exchangeAccountJson) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                "bot-a",
                json.dumps(["BTC/USDT"]),
                100.0,
                "stopped",
                "deleted-account",
                json.dumps(encrypt_account(stored)),
            ),
        )
        bot_id = cur.lastrowid
        c.commit()

    payload = {
        "base": {
            "name": "bot-a-renamed",
            "pair": ["BTC/USDT"],
            "capital": 100.0,
            "enableLong": True,
            "enableShort": False,
            "strategyType": "dca",
            "exchangeAccountId": "deleted-account",
            # 前端不回传明文密钥（这里模拟脱敏占位）
            "exchangeAccount": {"exchange": "binance", "apiKey": "****-key", "apiSecret": "***"},
        },
        "risk": {},
    }
    updated = BotManager.update(bot_id, payload)
    assert updated["name"] == "bot-a-renamed"

    with bot_manager._conn() as c:
        row = c.execute(
            "SELECT exchangeAccountJson FROM bots WHERE id=?", (bot_id,)
        ).fetchone()
    raw = json.loads(row["exchangeAccountJson"])
    assert raw.get("apiSecret") != "***"
    assert raw.get("apiKey") != "****-key"
    assert decrypt_account(raw) == stored


def test_create_never_stores_masked_account(tmp_path, monkeypatch):
    _patch_db(tmp_path, monkeypatch)
    _patch_missing_account(monkeypatch, None)
    payload = {
        "base": {
            "name": "masked-bot",
            "pair": ["BTC/USDT"],
            "capital": 100.0,
            "enableLong": True,
            "enableShort": False,
            "strategyType": "dca",
            "exchangeAccount": {"exchange": "binance", "apiKey": "****1234", "apiSecret": "***"},
        },
        "risk": {},
    }
    created = BotManager.create(payload)
    with bot_manager._conn() as c:
        row = c.execute(
            "SELECT exchangeAccountJson FROM bots WHERE id=?", (created["id"],)
        ).fetchone()
    raw = json.loads(row["exchangeAccountJson"])
    assert decrypt_account(raw) == {}
    assert "***" not in row["exchangeAccountJson"]
