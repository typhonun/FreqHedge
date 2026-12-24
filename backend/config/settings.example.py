# backend/config/settings.example.py
# 模板文件：复制为 backend/config/settings.py 后才可导入使用。
# 每个常量对应一个环境变量，值一律留空或占位。实际取值以 backend/.env
# 或进程环境变量为准（见 settings.py 中的读取逻辑）。
# 本文件本身不读取任何真实机密，仅作说明文档。

import os
from pathlib import Path  # noqa: F401  (模板占位)

BASE_DIR = Path(__file__).resolve().parents[2]  # 仓库根目录

# ===== 路径（代码常量，一般无需改）=====
FREQTRADE_DIR = os.getenv("FREQHEDGE_FREQTRADE_DIR") or (BASE_DIR / "freqtrade")
DATA_DIR = os.getenv("FREQHEDGE_DATA_DIR") or (BASE_DIR / "backend" / "data")
DCATP_DB = DATA_DIR / "dcatp.db"

# ===== 每 bot 占 2 个连续端口 =====
PORT_START = int(os.getenv("FREQHEDGE_PORT_START") or 8100)
PORT_END = int(os.getenv("FREQHEDGE_PORT_END") or 8900)

# ===== 运行模式 =====
# 默认 production：下列运行期机密缺失/非法时拒绝启动；
# 本地开发可设 FREQHEDGE_ENV=development 或 FREQHEDGE_DEMO_MODE=true 允许随机回退。
APP_ENV = os.getenv("FREQHEDGE_ENV", "").strip().lower()
DEV_MODE = os.getenv("FREQHEDGE_DEMO_MODE", "").strip().lower() in ("1", "true", "yes", "on")
IS_PRODUCTION = (
    APP_ENV in ("production", "prod")
    if APP_ENV
    else not DEV_MODE
)

# ===== freqtrade RPC 账号与运行期机密（生产模式必填，重启后保持不变）=====
AUTH_USER = os.getenv("FREQHEDGE_RPC_USER", "freqtrader")
AUTH_PASSWORD = os.getenv("FREQHEDGE_RPC_PASSWORD", "")
RPC_JWT_SECRET = os.getenv("FREQHEDGE_RPC_JWT_SECRET", "")  # ≥32 字符
RPC_WS_TOKEN = os.getenv("FREQHEDGE_RPC_WS_TOKEN", "")  # ≥32 字符
SERVICE_TOKEN = os.getenv("FREQHEDGE_SERVICE_TOKEN", "")  # ≥32 字符

# ===== Auth（必填）=====
SECRET_KEY = os.getenv("FREQHEDGE_SECRET_KEY", "")  # 必填，至少 32 字符随机串
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24 * 7
RESET_TOKEN_EXPIRE_MINUTES = 30

# ===== 密钥加密（P0-3）=====
ENCRYPTION_KEY = os.getenv("FREQHEDGE_ENCRYPTION_KEY", "")  # Fernet 密钥，32 字节 urlsafe-base64；生产模式必填

# ===== URL =====
FRONTEND_URL = os.getenv("FREQHEDGE_FRONTEND_URL", "http://localhost:5173")
API_BASE_URL = os.getenv("FREQHEDGE_API_BASE_URL", "http://localhost:9000")

# ===== SMTP（留空则禁用邮件）=====
SMTP_HOST = os.getenv("FREQHEDGE_SMTP_HOST", "")
SMTP_PORT = int(os.getenv("FREQHEDGE_SMTP_PORT") or 465)
SMTP_USER = os.getenv("FREQHEDGE_SMTP_USER", "")
SMTP_PASSWORD = os.getenv("FREQHEDGE_SMTP_PASSWORD", "")
SMTP_FROM = os.getenv("FREQHEDGE_SMTP_FROM", SMTP_USER)
SMTP_FROM_NAME = os.getenv("FREQHEDGE_SMTP_FROM_NAME", "DcaTp")
MAIL_ENABLED = bool(SMTP_HOST and SMTP_USER and SMTP_PASSWORD and SMTP_FROM)

# ===== 演示/开发模式（默认 False；定义见上方运行模式段）=====
