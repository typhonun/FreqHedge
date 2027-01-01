"""订阅授权（客户端 LicenseService + 授权服务 license-server）测试。"""
import json
import sys
import time
import types
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "license-server"))

from licenseserver import config as ls_config  # noqa: E402
from licenseserver import db as ls_db  # noqa: E402
from licenseserver import paddle as ls_paddle  # noqa: E402
from licenseserver import service as ls_service  # noqa: E402
from licenseserver import signing as ls_signing  # noqa: E402

from app.services import license_service as svc  # noqa: E402
from config import settings  # noqa: E402


# ================= 客户端：令牌与状态机 =================

@pytest.fixture()
def keypair():
    priv, pub = ls_signing.generate_keypair()
    return priv, pub


@pytest.fixture()
def enforce(monkeypatch, keypair):
    _, pub = keypair
    monkeypatch.setattr(settings, "LICENSE_PUBLIC_KEY", pub)
    monkeypatch.setattr(settings, "LICENSE_ENFORCE", True)
    monkeypatch.setattr(settings, "IS_PRODUCTION", True)
    monkeypatch.setattr(settings, "DEV_MODE", False)
    monkeypatch.setattr(svc.LicenseService, "current_usage_all", classmethod(lambda cls: {
        "bots": 0, "exchange_accounts": 0, "backtest_concurrency": 0,
    }))
    return pub


def _row(**kw):
    defaults = dict(
        instance_id="inst-1", license_key=None, token=None, plan=None,
        status="unlicensed", last_success_at=None, last_error=None,
    )
    defaults.update(kw)
    return types.SimpleNamespace(**defaults)


def _token(priv, exp_offset, plan="pro"):
    payload = {
        "lid": 1, "lic": "FH-TEST-TEST-TEST-TEST", "plan": plan,
        "features": ["scanner_multi", "hedge_group", "portfolio_risk", "backtest_export"],
        "limits": {"bots": 10, "exchange_accounts": 10, "backtest_concurrency": 2},
        "iat": int(time.time()), "exp": int(time.time()) + exp_offset, "jti": "j1",
    }
    return ls_signing.sign_token(payload, priv)


def test_unlicensed_is_free_tier(monkeypatch, enforce):
    monkeypatch.setattr(svc.LicenseService, "_get_or_create_row", classmethod(lambda cls: _row()))
    state = svc.LicenseService.get_state()
    assert state["effective"] == "unlicensed"
    assert state["plan"] == "free"
    assert state["limits"]["bots"] == 1
    assert state["features"] == []


def test_valid_token_is_active(monkeypatch, enforce, keypair):
    priv, _ = keypair
    row = _row(
        license_key="FH-TEST-TEST-TEST-TEST",
        token=_token(priv, 3600),
        plan="pro",
        status="active",
        last_success_at=datetime.utcnow(),
    )
    monkeypatch.setattr(svc.LicenseService, "_get_or_create_row", classmethod(lambda cls: row))
    state = svc.LicenseService.get_state()
    assert state["effective"] == "active"
    assert state["plan"] == "pro"
    assert "scanner_multi" in state["features"]
    assert state["limits"]["bots"] == 10


def test_expired_token_within_grace(monkeypatch, enforce, keypair):
    priv, _ = keypair
    row = _row(
        license_key="FH-TEST-TEST-TEST-TEST",
        token=_token(priv, -60),
        plan="pro",
        status="active",
        last_success_at=datetime.utcnow() - timedelta(days=1),
    )
    monkeypatch.setattr(svc.LicenseService, "_get_or_create_row", classmethod(lambda cls: row))
    state = svc.LicenseService.get_state()
    assert state["effective"] == "grace"
    assert state["plan"] == "pro"


def test_expired_token_beyond_grace(monkeypatch, enforce, keypair):
    priv, _ = keypair
    row = _row(
        license_key="FH-TEST-TEST-TEST-TEST",
        token=_token(priv, -60),
        plan="pro",
        status="active",
        last_success_at=datetime.utcnow() - timedelta(days=30),
    )
    monkeypatch.setattr(svc.LicenseService, "_get_or_create_row", classmethod(lambda cls: row))
    state = svc.LicenseService.get_state()
    assert state["effective"] == "expired"


def test_heartbeat_revoke_marks_expired(monkeypatch, enforce, keypair):
    priv, _ = keypair
    row = _row(
        license_key="FH-TEST-TEST-TEST-TEST",
        token=_token(priv, 3600),
        plan="pro",
        status="expired",
        last_success_at=datetime.utcnow(),
    )
    monkeypatch.setattr(svc.LicenseService, "_get_or_create_row", classmethod(lambda cls: row))
    assert svc.LicenseService.get_state()["effective"] == "expired"


def test_dev_mode_bypasses_enforcement(monkeypatch):
    monkeypatch.setattr(settings, "LICENSE_ENFORCE", True)
    monkeypatch.setattr(settings, "IS_PRODUCTION", False)
    monkeypatch.setattr(settings, "DEV_MODE", True)
    monkeypatch.setattr(svc.LicenseService, "_get_or_create_row", classmethod(lambda cls: _row()))
    monkeypatch.setattr(svc.LicenseService, "current_usage_all", classmethod(lambda cls: {}))
    state = svc.LicenseService.get_state()
    assert state["effective"] == "dev"
    assert state["enforced"] is False
    # 门控放行
    svc.LicenseService.ensure_quota("bots")
    svc.LicenseService.ensure_features_allowed(["scanner_multi"])
    svc.LicenseService.ensure_can_start()


# ================= 客户端：门控 =================

def _gate_state(monkeypatch, features, limits, effective):
    monkeypatch.setattr(svc.LicenseService, "get_state", classmethod(lambda cls: {
        "effective": effective,
        "plan": "free" if not features else "pro",
        "features": features,
        "limits": limits,
        "usage": {},
    }))


def test_quota_exceeded(monkeypatch, enforce):
    _gate_state(monkeypatch, [], {"bots": 1, "exchange_accounts": 1, "backtest_concurrency": 1}, "unlicensed")
    monkeypatch.setattr(svc.LicenseService, "current_usage", classmethod(lambda cls, r: 1))
    with pytest.raises(HTTPException) as exc:
        svc.LicenseService.ensure_quota("bots")
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == "QUOTA_EXCEEDED"


def test_feature_locked(monkeypatch, enforce):
    _gate_state(monkeypatch, [], {"bots": 1, "exchange_accounts": 1, "backtest_concurrency": 1}, "unlicensed")
    with pytest.raises(HTTPException) as exc:
        svc.LicenseService.ensure_features_allowed(["hedge_group"])
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == "FEATURE_LOCKED"
    assert exc.value.detail["feature"] == "hedge_group"


def test_feature_allowed_for_pro(monkeypatch, enforce):
    _gate_state(monkeypatch, ["hedge_group"], {"bots": 10}, "active")
    svc.LicenseService.ensure_features_allowed(["hedge_group"])


def test_expired_blocks_start(monkeypatch, enforce):
    _gate_state(monkeypatch, [], {"bots": 1}, "expired")
    with pytest.raises(HTTPException) as exc:
        svc.LicenseService.ensure_can_start()
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == "LICENSE_EXPIRED"


def test_features_used_by_config_detection():
    grid_hedge = {"gridConfig": {"grid": {"hedge_mode": True, "hedge_group": "g1"}}}
    assert "hedge_group" in svc.LicenseService.features_used_by_config(grid_hedge)

    dca_scanner = {"longConfig": {"pair_switch": {"mode": "scanner", "dynamic_whitelist": True}}}
    assert svc.LicenseService.features_used_by_config(dca_scanner) == ["scanner_multi"]

    grid_scanner = {"gridConfig": {"grid": {"scanner_enabled": True}}}
    assert svc.LicenseService.features_used_by_config(grid_scanner) == ["scanner_multi"]

    manual = {"gridConfig": {"grid": {"scanner_enabled": False, "dynamic_whitelist": False}}, "base": {"pairSelectionMode": "manual"}}
    assert svc.LicenseService.features_used_by_config(manual) == []


# ================= 授权服务端 =================

@pytest.fixture()
def server_env(monkeypatch, tmp_path, keypair):
    priv, pub = keypair
    monkeypatch.setattr(ls_config, "DB_PATH", tmp_path / "licenses.db")
    monkeypatch.setattr(ls_config, "SIGNING_PRIVATE_KEY", priv)
    monkeypatch.setattr(ls_config, "SIGNING_PUBLIC_KEY", pub)
    monkeypatch.setattr(ls_config, "PADDLE_WEBHOOK_SECRET", "whsec_test")
    monkeypatch.setattr(ls_config, "MAIL_ENABLED", False)
    ls_db.init_db()
    return priv, pub


def test_paddle_signature_verification():
    body = json.dumps({"event_id": "evt_1", "event_type": "subscription.activated"}).encode()
    ts = str(int(time.time()))
    import hashlib
    import hmac
    expected = hmac.new(b"whsec_test", f"{ts}:".encode() + body, hashlib.sha256).hexdigest()
    header = f"ts={ts};h1={expected}"
    assert ls_paddle.verify_signature(header, body, "whsec_test", tolerance=300)
    assert not ls_paddle.verify_signature(header, body, "wrong-secret", tolerance=300)
    assert not ls_paddle.verify_signature(f"ts={int(time.time()) - 1000};h1={expected}", body, "whsec_test", tolerance=300)


def test_subscription_webhook_issues_license_and_activation_flow(server_env, keypair):
    priv, pub = keypair
    event = {
        "event_id": "evt_activation_1",
        "event_type": "subscription.activated",
        "data": {
            "id": "sub_123",
            "customer_id": "ctm_123",
            "status": "active",
            "current_billing_period": {"ends_at": "2099-01-01T00:00:00Z"},
            "custom_data": {"email": "buyer@example.com"},
            "items": [],
        },
    }
    result = ls_service.handle_event(event)
    assert result["license_created"] is True
    key = result["license_key"]

    # 幂等：重复事件不再创建新 license
    dup = ls_service.handle_event(event)
    assert dup.get("duplicate") is True

    # 激活
    with ls_db.get_conn() as conn:
        act = ls_service.activate(conn, key, "inst-1", "1.0")
    payload = ls_signing.verify_token(act["token"], pub)
    assert payload and payload["plan"] == "pro"
    assert "hedge_group" in payload["features"]

    # 第二实例超激活上限
    with ls_db.get_conn() as conn:
        with pytest.raises(ls_service.LicenseError) as exc:
            ls_service.activate(conn, key, "inst-2", "1.0")
    assert exc.value.code == "ACTIVATION_LIMIT"

    # 心跳正常
    with ls_db.get_conn() as conn:
        hb = ls_service.heartbeat(conn, key, "inst-1")
    assert hb["plan"] == "pro"

    # 吊销后心跳拒绝
    assert ls_service.revoke_license(key)
    with ls_db.get_conn() as conn:
        with pytest.raises(ls_service.LicenseError) as exc2:
            ls_service.heartbeat(conn, key, "inst-1")
    assert exc2.value.code == "REVOKED"


def test_manual_issue_and_expiry(server_env):
    result = ls_service.issue_license("manual@example.com", "pro", period_days=-1)
    with ls_db.get_conn() as conn:
        with pytest.raises(ls_service.LicenseError) as exc:
            ls_service.activate(conn, result["license_key"], "inst-x", "1.0")
    assert exc.value.code == "EXPIRED"

