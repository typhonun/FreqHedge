# license-server/licenseserver/config.py
"""授权服务配置：全部来自环境变量（可用 license-server/.env 兜底）。"""
import json
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]


def _load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


_load_dotenv(BASE_DIR / ".env")


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


DB_PATH = Path(os.getenv("LS_DB_PATH") or (BASE_DIR / "data" / "licenses.db"))

# Ed25519 私钥：base64url 编码的 32 字节种子；客户端只持有公钥。
SIGNING_PRIVATE_KEY = os.getenv("LS_SIGNING_PRIVATE_KEY", "").strip()
SIGNING_PUBLIC_KEY = os.getenv("LS_SIGNING_PUBLIC_KEY", "").strip()

# 签发给客户端的短期令牌有效期（默认 7 天）；客户端每 6h 心跳续签。
TOKEN_TTL_SECONDS = _env_int("LS_TOKEN_TTL_SECONDS", 7 * 24 * 3600)

# Paddle
PADDLE_WEBHOOK_SECRET = os.getenv("LS_PADDLE_WEBHOOK_SECRET", "").strip()
PADDLE_API_KEY = os.getenv("LS_PADDLE_API_KEY", "").strip()
PADDLE_API_BASE = os.getenv("LS_PADDLE_API_BASE", "https://api.paddle.com").strip().rstrip("/")
PADDLE_SIGNATURE_TOLERANCE_SECONDS = _env_int("LS_PADDLE_SIGNATURE_TOLERANCE_SECONDS", 300)

# 默认套餐与价目映射
DEFAULT_PLAN = os.getenv("LS_DEFAULT_PLAN", "pro").strip() or "pro"
try:
    PRICE_PLAN_MAP = json.loads(os.getenv("LS_PRICE_PLAN_MAP", "") or "{}")
except Exception:
    PRICE_PLAN_MAP = {}

PLANS = {
    "pro": {
        "features": ["scanner_multi", "hedge_group", "portfolio_risk", "backtest_export"],
        "limits": {"bots": 10, "exchange_accounts": 10, "backtest_concurrency": 2},
    },
}

# SMTP（未配置时不发信，仅记录日志，可用 admin CLI 查 key）
SMTP_HOST = os.getenv("LS_SMTP_HOST", "").strip()
SMTP_PORT = _env_int("LS_SMTP_PORT", 465)
SMTP_USER = os.getenv("LS_SMTP_USER", "").strip()
SMTP_PASSWORD = os.getenv("LS_SMTP_PASSWORD", "").strip()
SMTP_FROM = os.getenv("LS_SMTP_FROM", SMTP_USER).strip()
SMTP_FROM_NAME = os.getenv("LS_SMTP_FROM_NAME", "FreqHedge").strip()
SMTP_SSL = _env_bool("LS_SMTP_SSL", True)
MAIL_ENABLED = bool(SMTP_HOST and SMTP_USER and SMTP_PASSWORD and SMTP_FROM)

PUBLIC_BASE_URL = os.getenv("LS_PUBLIC_BASE_URL", "").strip().rstrip("/")
