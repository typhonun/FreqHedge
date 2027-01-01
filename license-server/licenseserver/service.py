# license-server/licenseserver/service.py
"""授权业务逻辑：Paddle 事件处理、激活、心跳、人工签发。"""
import secrets
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

from . import config, db, mail, paddle, signing

KEY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

SUBSCRIPTION_PREFIX = "subscription."
VALID_STATUSES = ("active", "trialing", "past_due")
GRACE_END_STATUSES = ("canceled", "paused")


class LicenseError(Exception):
    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def generate_license_key() -> str:
    groups = ["".join(secrets.choice(KEY_ALPHABET) for _ in range(4)) for _ in range(4)]
    return "FH-" + "-".join(groups)


def normalize_key(key: str) -> str:
    return (key or "").strip().upper()


def get_plan(code: str | None) -> dict:
    return config.PLANS.get(code or "") or config.PLANS[config.DEFAULT_PLAN]


def resolve_plan(items) -> str:
    for item in items or []:
        if not isinstance(item, dict):
            continue
        price = item.get("price") or {}
        price_id = price.get("id") or item.get("price_id") or ""
        if price_id and price_id in config.PRICE_PLAN_MAP:
            return config.PRICE_PLAN_MAP[price_id]
    return config.DEFAULT_PLAN


def _subscription_valid(sub: dict | None, now: datetime) -> bool:
    if not sub:
        return False
    status = (sub.get("status") or "").lower()
    end = _parse_iso(sub.get("current_period_end"))
    if status in VALID_STATUSES:
        return end is None or end > now
    if status in GRACE_END_STATUSES:
        return end is not None and end > now
    return False


# ---------- 客户与许可证 ----------

def ensure_customer(conn: sqlite3.Connection, email: str = "", paddle_customer_id: str = "") -> int:
    email = (email or "").strip().lower()
    paddle_customer_id = (paddle_customer_id or "").strip()
    row = None
    if paddle_customer_id:
        row = conn.execute(
            "SELECT id, email FROM customers WHERE paddle_customer_id=?",
            (paddle_customer_id,),
        ).fetchone()
    if not row and email:
        row = conn.execute("SELECT id, email FROM customers WHERE email=?", (email,)).fetchone()
    if row:
        if email and not row["email"]:
            conn.execute("UPDATE customers SET email=? WHERE id=?", (email, row["id"]))
        if paddle_customer_id:
            conn.execute(
                "UPDATE customers SET paddle_customer_id=? WHERE id=? AND (paddle_customer_id IS NULL OR paddle_customer_id='')",
                (paddle_customer_id, row["id"]),
            )
        return int(row["id"])
    cur = conn.execute(
        "INSERT INTO customers(email, paddle_customer_id, created_at) VALUES(?,?,?)",
        (email or None, paddle_customer_id or None, db.now_iso()),
    )
    return int(cur.lastrowid)


def ensure_license(conn: sqlite3.Connection, customer_id: int, subscription_id: int | None, plan: str) -> int:
    row = None
    if subscription_id is not None:
        row = conn.execute(
            "SELECT id FROM licenses WHERE subscription_id=? ORDER BY id LIMIT 1",
            (subscription_id,),
        ).fetchone()
    if row:
        conn.execute("UPDATE licenses SET plan=? WHERE id=?", (plan, row["id"]))
        return int(row["id"])
    license_key = generate_license_key()
    cur = conn.execute(
        "INSERT INTO licenses(license_key, customer_id, subscription_id, plan, status, activation_limit, created_at)"
        " VALUES(?,?,?,?, 'active', 1, ?)",
        (license_key, customer_id, subscription_id, plan, db.now_iso()),
    )
    return int(cur.lastrowid)


def _license_row(conn: sqlite3.Connection, license_key: str):
    return conn.execute(
        "SELECT l.*, s.status AS sub_status, s.current_period_end AS sub_period_end, "
        "       s.plan AS sub_plan, c.email AS customer_email "
        "FROM licenses l "
        "LEFT JOIN subscriptions s ON s.id = l.subscription_id "
        "LEFT JOIN customers c ON c.id = l.customer_id "
        "WHERE l.license_key=?",
        (normalize_key(license_key),),
    ).fetchone()


# ---------- 令牌 ----------

def _issue_token(license_row: sqlite3.Row, now: datetime) -> tuple[str, dict]:
    plan = get_plan(license_row["plan"])
    payload = {
        "lid": int(license_row["id"]),
        "lic": license_row["license_key"],
        "plan": license_row["plan"],
        "features": list(plan["features"]),
        "limits": dict(plan["limits"]),
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=config.TOKEN_TTL_SECONDS)).timestamp()),
        "jti": uuid.uuid4().hex,
    }
    return signing.sign_token(payload, config.SIGNING_PRIVATE_KEY), plan


def _check_license_valid(license_row: sqlite3.Row, now: datetime) -> None:
    if not license_row:
        raise LicenseError(404, "NOT_FOUND", "License Key 不存在")
    if (license_row["status"] or "").lower() == "revoked":
        raise LicenseError(403, "REVOKED", "License 已被吊销")
    sub = {
        "status": license_row["sub_status"],
        "current_period_end": license_row["sub_period_end"],
    }
    if not _subscription_valid(sub, now):
        raise LicenseError(403, "EXPIRED", "订阅已到期或未生效")


# ---------- 激活 / 心跳 ----------

def activate(conn: sqlite3.Connection, license_key: str, instance_id: str, app_version: str = "") -> dict:
    instance_id = (instance_id or "").strip()
    if not instance_id:
        raise LicenseError(400, "BAD_REQUEST", "缺少 instance_id")
    row = _license_row(conn, license_key)
    now = db.utcnow()
    _check_license_valid(row, now)

    existing = conn.execute(
        "SELECT 1 FROM activations WHERE license_id=? AND instance_id=?",
        (row["id"], instance_id),
    ).fetchone()
    if not existing:
        count = conn.execute(
            "SELECT COUNT(*) AS c FROM activations WHERE license_id=?", (row["id"],)
        ).fetchone()["c"]
        if count >= int(row["activation_limit"] or 1):
            raise LicenseError(
                409,
                "ACTIVATION_LIMIT",
                "该 License 已达到激活设备上限；如需更换实例请联系支持重置激活",
            )
        conn.execute(
            "INSERT INTO activations(license_id, instance_id, app_version, first_seen_at, last_seen_at)"
            " VALUES(?,?,?,?,?)",
            (row["id"], instance_id, app_version or "", _iso(now), _iso(now)),
        )
    else:
        conn.execute(
            "UPDATE activations SET last_seen_at=?, app_version=? WHERE license_id=? AND instance_id=?",
            (_iso(now), app_version or "", row["id"], instance_id),
        )

    token, plan = _issue_token(row, now)
    return {
        "plan": row["plan"],
        "features": list(plan["features"]),
        "limits": dict(plan["limits"]),
        "token": token,
        "token_expires_at": _iso(now + timedelta(seconds=config.TOKEN_TTL_SECONDS)),
        "subscription_end": row["sub_period_end"],
    }


def heartbeat(conn: sqlite3.Connection, license_key: str, instance_id: str) -> dict:
    instance_id = (instance_id or "").strip()
    if not instance_id:
        raise LicenseError(400, "BAD_REQUEST", "缺少 instance_id")
    row = _license_row(conn, license_key)
    if not row:
        raise LicenseError(404, "NOT_FOUND", "License Key 不存在")
    if (row["status"] or "").lower() == "revoked":
        raise LicenseError(403, "REVOKED", "License 已被吊销")
    act = conn.execute(
        "SELECT 1 FROM activations WHERE license_id=? AND instance_id=?",
        (row["id"], instance_id),
    ).fetchone()
    if not act:
        raise LicenseError(403, "NOT_ACTIVATED", "该实例尚未激活此 License")

    now = db.utcnow()
    _check_license_valid(row, now)
    conn.execute(
        "UPDATE activations SET last_seen_at=? WHERE license_id=? AND instance_id=?",
        (_iso(now), row["id"], instance_id),
    )
    token, plan = _issue_token(row, now)
    return {
        "plan": row["plan"],
        "features": list(plan["features"]),
        "limits": dict(plan["limits"]),
        "token": token,
        "token_expires_at": _iso(now + timedelta(seconds=config.TOKEN_TTL_SECONDS)),
        "subscription_end": row["sub_period_end"],
    }


def deactivate(conn: sqlite3.Connection, license_key: str, instance_id: str) -> None:
    row = _license_row(conn, license_key)
    if not row:
        raise LicenseError(404, "NOT_FOUND", "License Key 不存在")
    conn.execute(
        "DELETE FROM activations WHERE license_id=? AND instance_id=?",
        (row["id"], (instance_id or "").strip()),
    )


# ---------- Paddle 事件 ----------

def _resolve_email(data: dict, paddle_customer_id: str) -> str:
    custom = data.get("custom_data") or {}
    email = str(custom.get("email") or "").strip()
    if email:
        return email
    if data.get("customer_email"):
        return str(data["customer_email"]).strip()
    return paddle.fetch_customer_email(paddle_customer_id)


def _handle_subscription_event(conn: sqlite3.Connection, data: dict) -> dict:
    sub_id = str(data.get("id") or "").strip()
    if not sub_id:
        return {"skipped": "missing subscription id"}
    paddle_customer_id = str(data.get("customer_id") or "").strip()
    status = str(data.get("status") or "active").lower()
    period = data.get("current_billing_period") or {}
    period_end = period.get("ends_at") or data.get("current_period_end") or data.get("next_billed_at")
    plan = resolve_plan(data.get("items"))

    email = _resolve_email(data, paddle_customer_id)
    customer_id = ensure_customer(conn, email=email, paddle_customer_id=paddle_customer_id)

    existing = conn.execute(
        "SELECT id FROM subscriptions WHERE paddle_subscription_id=?", (sub_id,)
    ).fetchone()
    if existing:
        conn.execute(
            "UPDATE subscriptions SET plan=?, status=?, current_period_end=?, updated_at=? WHERE id=?",
            (plan, status, _iso(_parse_iso(period_end)) if _parse_iso(period_end) else None,
             db.now_iso(), existing["id"]),
        )
        subscription_row_id = int(existing["id"])
    else:
        cur = conn.execute(
            "INSERT INTO subscriptions(paddle_subscription_id, customer_id, plan, status, current_period_end, updated_at)"
            " VALUES(?,?,?,?,?,?)",
            (sub_id, customer_id, plan, status,
             _iso(_parse_iso(period_end)) if _parse_iso(period_end) else None, db.now_iso()),
        )
        subscription_row_id = int(cur.lastrowid)

    before = conn.execute(
        "SELECT id FROM licenses WHERE subscription_id=? ORDER BY id LIMIT 1", (subscription_row_id,)
    ).fetchone()
    license_id = ensure_license(conn, customer_id, subscription_row_id, plan)
    created = before is None
    result = {"subscription": sub_id, "status": status, "plan": plan, "license_created": created}

    if created:
        row = conn.execute("SELECT license_key FROM licenses WHERE id=?", (license_id,)).fetchone()
        key = row["license_key"]
        sent = mail.send_license_email(email, key, plan, period_end)
        result["license_key"] = key
        result["email_sent"] = sent
        result["email"] = email
    return result


def handle_event(event: dict) -> dict:
    """处理 Paddle webhook 事件（幂等）。"""
    event_id = str(event.get("event_id") or event.get("id") or "").strip()
    event_type = str(event.get("event_type") or event.get("eventType") or "").strip()
    data = event.get("data") or {}
    if not event_id:
        return {"skipped": "missing event_id"}

    with db.get_conn() as conn:
        try:
            conn.execute(
                "INSERT INTO webhook_events(event_id, type, received_at) VALUES(?,?,?)",
                (event_id, event_type, db.now_iso()),
            )
        except sqlite3.IntegrityError:
            return {"duplicate": True, "event_id": event_id}

        if event_type.startswith(SUBSCRIPTION_PREFIX):
            result = _handle_subscription_event(conn, data)
            result["event_type"] = event_type
            return result

        if event_type == "transaction.completed":
            sub_id = str(data.get("subscription_id") or "").strip()
            paddle_customer_id = str(data.get("customer_id") or "").strip()
            email = _resolve_email(data, paddle_customer_id)
            if sub_id:
                sub = conn.execute(
                    "SELECT id, customer_id FROM subscriptions WHERE paddle_subscription_id=?", (sub_id,)
                ).fetchone()
                if sub and email:
                    conn.execute("UPDATE customers SET email=? WHERE id=? AND (email IS NULL OR email='')",
                                 (email, sub["customer_id"]))
            elif email and paddle_customer_id:
                ensure_customer(conn, email=email, paddle_customer_id=paddle_customer_id)
            return {"event_type": event_type, "handled": True}

        return {"event_type": event_type, "ignored": True}


# ---------- 管理/人工签发 ----------

def issue_license(email: str, plan: str = "", period_days: int = 30) -> dict:
    plan = plan or config.DEFAULT_PLAN
    email = (email or "").strip().lower()
    if not email:
        raise LicenseError(400, "BAD_REQUEST", "缺少 email")
    with db.get_conn() as conn:
        customer_id = ensure_customer(conn, email=email)
        period_end = db.utcnow() + timedelta(days=int(period_days))
        sub_stub = f"manual-{uuid.uuid4().hex[:12]}"
        cur = conn.execute(
            "INSERT INTO subscriptions(paddle_subscription_id, customer_id, plan, status, current_period_end, updated_at)"
            " VALUES(?,?,?,?,?,?)",
            (sub_stub, customer_id, plan, "active", _iso(period_end), db.now_iso()),
        )
        license_id = ensure_license(conn, customer_id, int(cur.lastrowid), plan)
        row = conn.execute("SELECT * FROM licenses WHERE id=?", (license_id,)).fetchone()
        return {
            "license_key": row["license_key"],
            "plan": plan,
            "email": email,
            "period_end": _iso(period_end),
            "license_id": license_id,
        }


def revoke_license(license_key: str) -> bool:
    with db.get_conn() as conn:
        cur = conn.execute(
            "UPDATE licenses SET status='revoked' WHERE license_key=?", (normalize_key(license_key),)
        )
        return cur.rowcount > 0


def restore_license(license_key: str) -> bool:
    with db.get_conn() as conn:
        cur = conn.execute(
            "UPDATE licenses SET status='active' WHERE license_key=?", (normalize_key(license_key),)
        )
        return cur.rowcount > 0


def reset_activations(license_key: str) -> int:
    with db.get_conn() as conn:
        row = _license_row(conn, license_key)
        if not row:
            return 0
        cur = conn.execute("DELETE FROM activations WHERE license_id=?", (row["id"],))
        return cur.rowcount


def list_licenses() -> list:
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT l.license_key, l.plan, l.status, s.status AS sub_status, s.current_period_end, "
            "       c.email, (SELECT COUNT(*) FROM activations a WHERE a.license_id=l.id) AS activations "
            "FROM licenses l LEFT JOIN subscriptions s ON s.id=l.subscription_id "
            "LEFT JOIN customers c ON c.id=l.customer_id ORDER BY l.id"
        ).fetchall()
        return [dict(r) for r in rows]
