# backend/config/settings.py
# 配置集中入口：路径常量为代码内固定项；机密与环境相关项一律走环境变量。
# 变量来源优先级：进程环境变量 > backend/.env（若存在）> 代码默认值。
# backend/.env 不入库（见根目录 .env.example 与 backend/config/settings.example.py）。

import os
import secrets
from pathlib import Path


def _load_dotenv(path: Path) -> None:
    """极简 .env 加载：不引入 python-dotenv 依赖，仅解析 KEY=VALUE 行。"""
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


BASE_DIR = Path(__file__).resolve().parents[2]

_load_dotenv(BASE_DIR / "backend" / ".env")


def _env_bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw else default


FREQTRADE_DIR = Path(os.getenv("FREQHEDGE_FREQTRADE_DIR") or (BASE_DIR / "freqtrade"))

# 每个 bot 占 2 个连续端口：long = base, short = base + 1
PORT_START = _env_int("FREQHEDGE_PORT_START", 8100)
PORT_END = _env_int("FREQHEDGE_PORT_END", 8900)

# ===== 运行模式 =====
# 默认按生产模式处理（强制固定全部运行期机密）；本地开发可显式设置
# FREQHEDGE_ENV=development（或 FREQHEDGE_DEMO_MODE=true）允许随机回退。
DEV_MODE = _env_bool("FREQHEDGE_DEMO_MODE", False)
APP_ENV = os.getenv("FREQHEDGE_ENV", "").strip().lower()
if APP_ENV in ("production", "prod"):
    IS_PRODUCTION = True
elif APP_ENV in ("development", "dev", "local", "test"):
    IS_PRODUCTION = False
else:
    IS_PRODUCTION = not DEV_MODE

# freqtrade RPC 账号（后端调用各实例 api_server 时使用，须与生成的实例配置一致）
AUTH_USER = os.getenv("FREQHEDGE_RPC_USER", "freqtrader")

# freqtrade RPC JWT/WS 密钥（schema 要求 jwt_secret_key ≥32 字符，ws_token 同理不低于 32）
# 服务间密钥：本机 freqtrade 策略进程反向调用后端（区间预取/方向状态/动态白名单扫描/事件上报）
# 时携带 X-Service-Token。策略进程没有用户登录态，用此密钥与 JWT 并存鉴权，
# 仅对白名单端点生效。
# 以上机密在运行时必须固定：生产模式缺失/非法直接拒绝启动；开发模式才回退随机值。
_REQUIRED_SECRET_ENV_KEYS = (
    "FREQHEDGE_RPC_PASSWORD",
    "FREQHEDGE_RPC_JWT_SECRET",
    "FREQHEDGE_RPC_WS_TOKEN",
    "FREQHEDGE_SERVICE_TOKEN",
    "FREQHEDGE_ENCRYPTION_KEY",
)
_MIN_LENGTH_SECRET_KEYS = (
    "FREQHEDGE_RPC_JWT_SECRET",
    "FREQHEDGE_RPC_WS_TOKEN",
    "FREQHEDGE_SERVICE_TOKEN",
)


def _collect_runtime_secrets() -> dict[str, str]:
    return {
        key: (os.getenv(key, "") or "").strip()
        for key in _REQUIRED_SECRET_ENV_KEYS
    }


def validate_runtime_secrets(
    values: dict[str, str] | None = None,
    production: bool | None = None,
) -> dict[str, list[str]]:
    """校验运行期机密配置。

    - 非法值（长度不足 / Fernet 格式错误）在任何模式下都拒绝启动；
    - 缺失值仅在 production 模式下拒绝启动，开发模式允许随机回退。
    返回 {"missing": [...], "invalid": [...]} 供调用方/测试使用。
    """
    if production is None:
        production = IS_PRODUCTION
    vals = _collect_runtime_secrets() if values is None else {
        key: str((values or {}).get(key, "") or "").strip()
        for key in _REQUIRED_SECRET_ENV_KEYS
    }

    missing = [key for key in _REQUIRED_SECRET_ENV_KEYS if not vals.get(key)]
    invalid = []
    for key in _MIN_LENGTH_SECRET_KEYS:
        value = vals.get(key, "")
        if value and len(value) < 32:
            invalid.append(f"{key}（至少 32 字符）")
    encryption_key = vals.get("FREQHEDGE_ENCRYPTION_KEY", "")
    if encryption_key:
        try:
            from cryptography.fernet import Fernet

            Fernet(encryption_key.encode())
        except Exception:
            invalid.append("FREQHEDGE_ENCRYPTION_KEY（须为 32 字节 urlsafe-base64 Fernet 密钥）")

    if invalid:
        raise RuntimeError(
            "运行期机密配置无效，拒绝启动："
            + "；".join(invalid)
            + "。请在 backend/.env 中修正后重启。"
        )
    if production and missing:
        raise RuntimeError(
            "生产模式缺少固定机密，拒绝启动："
            + ", ".join(missing)
            + "。请在 backend/.env 中固定这些值（可用 "
            "`python backend/scripts/ensure_env_secrets.py backend/.env` 生成），"
            "或仅在本地开发时设置 FREQHEDGE_ENV=development / FREQHEDGE_DEMO_MODE=true。"
        )
    return {"missing": missing, "invalid": invalid}


_RUNTIME_SECRETS = _collect_runtime_secrets()
validate_runtime_secrets(_RUNTIME_SECRETS, IS_PRODUCTION)

AUTH_PASSWORD = _RUNTIME_SECRETS["FREQHEDGE_RPC_PASSWORD"] or secrets.token_urlsafe(32)
RPC_JWT_SECRET = _RUNTIME_SECRETS["FREQHEDGE_RPC_JWT_SECRET"] or secrets.token_urlsafe(48)
RPC_WS_TOKEN = _RUNTIME_SECRETS["FREQHEDGE_RPC_WS_TOKEN"] or secrets.token_urlsafe(48)
SERVICE_TOKEN = _RUNTIME_SECRETS["FREQHEDGE_SERVICE_TOKEN"] or secrets.token_urlsafe(48)
if not IS_PRODUCTION:
    for _key in _REQUIRED_SECRET_ENV_KEYS:
        if not _RUNTIME_SECRETS[_key]:
            print(f"[warn] 开发模式未设置 {_key}：本次启动使用随机/空值回退，"
                  "重启后旧实例配置/密文可能失效；生产模式会直接拒绝启动。")

DATA_DIR = Path(os.getenv("FREQHEDGE_DATA_DIR") or (BASE_DIR / "backend" / "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DCATP_DB = DATA_DIR / "dcatp.db"


# ===== 多实例路径 helper =====
def bot_config_path(bot_id: int, side: str) -> Path:
    return FREQTRADE_DIR / "user_data" / "bots" / str(bot_id) / f"config_bot{bot_id}_{side}.json"


def bot_log_path(bot_id: int, side: str) -> Path:
    return FREQTRADE_DIR / "user_data" / "bots" / str(bot_id) / "logs" / f"{side}.log"


def bot_db_path(bot_id: int, side: str) -> Path:
    return FREQTRADE_DIR / "user_data" / "bots" / str(bot_id) / f"tradesv3_bot{bot_id}_{side}.sqlite"


# ===== config 模板（唯一事实来源在仓库根目录 strategies/）=====
STRATEGIES_DIR = Path(os.getenv("FREQHEDGE_STRATEGIES_DIR") or (BASE_DIR / "strategies"))
CONFIG_TEMPLATE = STRATEGIES_DIR / "config_template.json"

# ===== Auth =====
SECRET_KEY = os.getenv("FREQHEDGE_SECRET_KEY", "").strip()
if not SECRET_KEY:
    raise RuntimeError(
        "未设置 FREQHEDGE_SECRET_KEY 环境变量，拒绝启动。"
        "请在 backend/.env 中设置（参考根目录 .env.example 与 "
        "backend/config/settings.example.py），生成命令："
        "PowerShell: -join ((48..57)+(97..122)+(65..90) | Get-Random -Count 64 | ForEach-Object {[char]$_}); "
        "Linux/macOS: openssl rand -hex 32"
    )
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24 * 7
RESET_TOKEN_EXPIRE_MINUTES = 30

# 交易所密钥加密（见 P0-3）：Fernet 密钥，格式须为 32 字节 urlsafe-base64。
# 生产模式已在 validate_runtime_secrets 中强制要求非空且格式合法。
ENCRYPTION_KEY = _RUNTIME_SECRETS["FREQHEDGE_ENCRYPTION_KEY"]

# 前端地址（生成邮件里的链接用）
FRONTEND_URL = os.getenv("FREQHEDGE_FRONTEND_URL", "http://localhost:5173")

# 后端 API 地址（用于策略内部调用）
API_BASE_URL = os.getenv("FREQHEDGE_API_BASE_URL", "http://localhost:9000")

# ===== SMTP（未配齐时自动禁用，邮件功能静默跳过）=====
SMTP_HOST = os.getenv("FREQHEDGE_SMTP_HOST", "").strip()
SMTP_PORT = _env_int("FREQHEDGE_SMTP_PORT", 465)
SMTP_USER = os.getenv("FREQHEDGE_SMTP_USER", "").strip()
SMTP_PASSWORD = os.getenv("FREQHEDGE_SMTP_PASSWORD", "").strip()
SMTP_FROM = os.getenv("FREQHEDGE_SMTP_FROM", SMTP_USER).strip()
SMTP_FROM_NAME = os.getenv("FREQHEDGE_SMTP_FROM_NAME", "DcaTp").strip()
MAIL_ENABLED = bool(SMTP_HOST and SMTP_USER and SMTP_PASSWORD and SMTP_FROM)

# 演示/开发模式（DEV_MODE）定义见上方“运行模式”段：True 时不真发邮件、
# 重置链接直接回显，并允许运行期机密随机回退（仅本地开发使用）。

# ===== CORS 白名单（逗号分隔多个 Origin；默认保留本地开发值）=====
_raw_cors = os.getenv("FREQHEDGE_CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173")
CORS_ORIGINS = [o.strip() for o in _raw_cors.split(",") if o.strip()]

# ===== 登录失败限速（内存计数，按 IP+邮箱；进程重启后清零）=====
LOGIN_RATE_LIMIT_MAX_FAILS = _env_int("FREQHEDGE_LOGIN_RATE_LIMIT_MAX_FAILS", 5)
LOGIN_RATE_LIMIT_WINDOW_SECONDS = _env_int("FREQHEDGE_LOGIN_RATE_LIMIT_WINDOW_SECONDS", 300)

# ===== 订阅授权（License）=====
# 自托管实例按 License 令牌解锁配额与高级功能；未激活按免费档运行。
# 授权服务地址留空时不启用激活/心跳（仍按免费档判定）。
LICENSE_SERVER_URL = os.getenv("FREQHEDGE_LICENSE_SERVER_URL", "").strip().rstrip("/")
# 授权服务 Ed25519 公钥（与 license-server 的 LS_SIGNING_PUBLIC_KEY 对应）
LICENSE_PUBLIC_KEY = os.getenv("FREQHEDGE_LICENSE_PUBLIC_KEY", "").strip()
LICENSE_HEARTBEAT_SECONDS = _env_int("FREQHEDGE_LICENSE_HEARTBEAT_SECONDS", 6 * 3600)
LICENSE_OFFLINE_GRACE_DAYS = _env_int("FREQHEDGE_LICENSE_OFFLINE_GRACE_DAYS", 7)
# 默认 false：自托管版不启用门控（完整功能）。仅在部署云版时显式置 true。
# 说明：本项目为 GPLv3 开源，该门控为守约型（honor-based），不是 DRM；仅用于未来托管/云版的可选控制。
LICENSE_ENFORCE = _env_bool("FREQHEDGE_LICENSE_ENFORCE", False)
