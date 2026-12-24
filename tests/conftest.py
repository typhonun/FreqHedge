"""测试环境变量注入：必须在任何被测模块导入前执行。

backend/config/settings.py 在 import 时校验 FREQHEDGE_SECRET_KEY，
并在生产模式（默认）下校验全部固定运行期机密；未设置即抛 RuntimeError
（本地由 backend/.env 兜底，CI 干净环境无此文件）。
conftest 在收集阶段最先加载，此处用 setdefault 注入假密钥：
本地有真实 .env 时不覆盖，CI 无 .env 时自动补齐。
"""
import os

os.environ.setdefault("FREQHEDGE_SECRET_KEY", "ci-test-only-secret-key-not-for-production")
os.environ.setdefault("FREQHEDGE_SERVICE_TOKEN", "ci-test-only-service-token-32chars-minimum")
os.environ.setdefault("FREQHEDGE_RPC_JWT_SECRET", "ci-test-only-rpc-jwt-secret-32chars-minimum")
os.environ.setdefault("FREQHEDGE_RPC_WS_TOKEN", "ci-test-only-rpc-ws-token-32chars-minimum")
os.environ.setdefault("FREQHEDGE_RPC_PASSWORD", "ci-test-only-rpc-password")
os.environ.setdefault("FREQHEDGE_ENCRYPTION_KEY", "A" * 43 + "=")
