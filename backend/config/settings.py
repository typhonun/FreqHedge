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

# freqtrade RPC 账号（后端调用各实例 api_server 时使用，须与生成的实例配置一致）
AUTH_USER = os.getenv("FREQHEDGE_RPC_USER", "freqtrader")
AUTH_PASSWORD = os.getenv("FREQHEDGE_RPC_PASSWORD") or secrets.token_urlsafe(32)

# freqtrade RPC JWT/WS 密钥（schema 要求 jwt_secret_key ≥32 字符，ws_token 同理不低于 32）
# 优先走环境变量，未设则启动时随机生成回退（进程内固定，重启后变化需重建实例配置）
_RPC_JWT_SECRET_ENV = os.getenv("FREQHEDGE_RPC_JWT_SECRET", "").strip()
RPC_JWT_SECRET = _RPC_JWT_SECRET_ENV or secrets.token_urlsafe(48)
_RPC_WS_TOKEN_ENV = os.getenv("FREQHEDGE_RPC_WS_TOKEN", "").strip()
RPC_WS_TOKEN = _RPC_WS_TOKEN_ENV or secrets.token_urlsafe(48)
if len(RPC_JWT_SECRET) < 32:
    raise RuntimeError("FREQHEDGE_RPC_JWT_SECRET 长度不足 32 字符，freqtrade 将拒绝启动")
if len(RPC_WS_TOKEN) < 32:
    raise RuntimeError("FREQHEDGE_RPC_WS_TOKEN 长度不足 32 字符，freqtrade 将拒绝启动")

# 服务间密钥：本机 freqtrade 策略进程反向调用后端（区间预取/方向状态/动态白名单扫描/事件上报）
# 时携带 X-Service-Token。策略进程没有用户登录态，用此密钥与 JWT 并存鉴权，
# 仅对白名单端点生效。优先环境变量，未设则启动时随机生成（重启后须重新生成实例配置）。
_SERVICE_TOKEN_ENV = os.getenv("FREQHEDGE_SERVICE_TOKEN", "").strip()
SERVICE_TOKEN = _SERVICE_TOKEN_ENV or secrets.token_urlsafe(48)
if len(SERVICE_TOKEN) < 32:
    raise RuntimeError("FREQHEDGE_SERVICE_TOKEN 长度不足 32 字符")
if not _SERVICE_TOKEN_ENV:
    print("[warn] 未设置 FREQHEDGE_SERVICE_TOKEN：策略回调密钥为本次启动随机生成，"
          "后端重启后须重新生成实例配置才能继续回调（生产环境请在 backend/.env 固定）")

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

# 预留给后续密钥加密（见 P0-3）：Fernet 密钥，格式须为 32 字节 urlsafe-base64。
ENCRYPTION_KEY = os.getenv("FREQHEDGE_ENCRYPTION_KEY", "").strip()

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

# 演示/开发模式：True 时不真发邮件、重置链接直接回显（仅本地开发使用）
# 默认 False；未启用 SMTP 时在 auth 层同样按此模式处理，仅用于本地调试
DEV_MODE = _env_bool("FREQHEDGE_DEMO_MODE", False)

# ===== CORS 白名单（逗号分隔多个 Origin；默认保留本地开发值）=====
_raw_cors = os.getenv("FREQHEDGE_CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173")
CORS_ORIGINS = [o.strip() for o in _raw_cors.split(",") if o.strip()]

# ===== 登录失败限速（内存计数，按 IP+邮箱；进程重启后清零）=====
LOGIN_RATE_LIMIT_MAX_FAILS = _env_int("FREQHEDGE_LOGIN_RATE_LIMIT_MAX_FAILS", 5)
LOGIN_RATE_LIMIT_WINDOW_SECONDS = _env_int("FREQHEDGE_LOGIN_RATE_LIMIT_WINDOW_SECONDS", 300)
