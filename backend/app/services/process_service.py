# backend/app/services/process_service.py
import os
import re
import signal
import subprocess
import sys
import time
import shutil
import importlib.util

from config.settings import FREQTRADE_DIR, SERVICE_TOKEN
from app.services.freqtrade_client import FreqtradeClient
from pathlib import Path

# 子进程组创建方式跨平台：Windows 用 CREATE_NEW_PROCESS_GROUP，
# POSIX（Linux/Docker）用 start_new_session（等价新会话/新进程组）
_NEW_GROUP_KWARGS = (
    {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    if os.name == "nt"
    else {"start_new_session": True}
)


class ProcessService:

    @staticmethod
    def _freqtrade_command() -> list[str]:
        """Use the active project interpreter with the repository Freqtrade package."""
        if importlib.util.find_spec("freqtrade") is not None:
            return [sys.executable, "-m", "freqtrade"]

        executable = shutil.which("freqtrade")
        if executable:
            return [executable]

        raise FileNotFoundError(
            "找不到项目内的 freqtrade。请先激活 venv，并执行 "
            "`python -m pip install -e .\\freqtrade`。"
        )

    # =========================================================
    # ★ 新增：统一从 config 里读策略类名
    # =========================================================
    @staticmethod
    def _resolve_strategy(cfg_path: Path, side: str) -> str:
        """
        优先从 config_botX_<side>.json 的 "strategy" 字段读；
        读不到再按 side 兜底到 DCA。
        """
        from app.services.config_service import ConfigService  # 延迟 import 避免循环
        try:
            cfg = ConfigService.read_json(cfg_path)
            s = (cfg or {}).get("strategy")
            if s:
                return s
        except Exception as e:
            print(f"[ProcessService] 读取 strategy 失败 {cfg_path}: {e}")

        # 兜底：老 config 或 config 缺 strategy 字段
        return "DcaTpLong" if side == "long" else "DcaTpShort"

    # =========================================================
    # 多实例：启停单 bot
    # =========================================================
    @classmethod
    def start_bot(cls, bot: dict):
        from app.services.config_service import ConfigService
        # 启动前同步策略文件（根目录 strategies/ 为事实来源），失败不阻断启动
        try:
            from app.core.strategy_sync import sync_strategies
            sync_strategies()
        except Exception as e:
            print(f"[ProcessService] 策略同步失败（非致命）: {e}")

        bot_id = bot["id"]
        base_dir = Path(FREQTRADE_DIR)

        started = []

        for side in ("long", "short"):
            enabled = bot.get("enableLong") if side == "long" else bot.get("enableShort")
            if not enabled:
                continue

            cfg = ConfigService.config_path(bot_id, side)
            if not cfg.exists():
                return {"success": False, "error": f"config {side} missing: {cfg}"}

            # 启动前把当前运行期 RPC 凭据同步进实例配置，避免后端重启后口令漂移导致 401
            try:
                ConfigService.sync_rpc_auth_config(bot_id, side)
            except Exception as e:
                print(f"[ProcessService] 同步 RPC 凭据失败 bot={bot_id} side={side}: {e}")

            port = cls._get_port(bot_id, side)
            old_pids = cls.get_port_pids(port)
            for pid in old_pids:
                cls.terminate_pid(pid, f"bot{bot_id}-{side}")
            time.sleep(0.5)

            log_path = ConfigService.log_path(bot_id, side)

            # ★ 从 config 里读策略类名（支持 grid / dca）
            strategy = cls._resolve_strategy(cfg, side)

            # 策略进程回调后端需要服务间密钥：用环境变量注入，不写进 config 文件
            import os as _os
            _env = dict(_os.environ)
            _env["DCATP_SERVICE_TOKEN"] = SERVICE_TOKEN

            proc = subprocess.Popen(
                [
                    *cls._freqtrade_command(), "trade",
                    "--config", str(cfg),
                    "--strategy", strategy,
                    "--strategy-path", str(base_dir / "user_data/strategies"),
                    "--logfile", str(log_path),
                ],
                cwd=str(base_dir),
                env=_env,
                **_NEW_GROUP_KWARGS,
            )
            print(f"[ProcessService] started bot={bot_id} side={side} strategy={strategy} pid={proc.pid}")
            started.append((side, proc.pid))

        for side, _ in started:
            url = f"http://127.0.0.1:{cls._get_port(bot_id, side)}"
            cls.wait_until_alive(url, timeout=30)

        return {"success": True, "started": [s for s, _ in started]}

    @classmethod
    def stop_bot(cls, bot: dict):
        bot_id = bot["id"]
        stopped = []
        for side in ("long", "short"):
            port = cls._get_port(bot_id, side)
            for pid in cls.get_port_pids(port):
                cls.terminate_pid(pid, f"bot{bot_id}-{side}")
                stopped.append(side)
        return {"success": True, "stopped": stopped}

    @classmethod
    def restart_bot_side(cls, bot_id: int, side: str):
        """停掉指定 side，重新拉起"""
        from app.services.bot_manager import BotManager
        bot = BotManager.get(bot_id)
        if not bot:
            return {"success": False, "error": "bot not found"}

        port = cls._get_port(bot_id, side)
        for pid in cls.get_port_pids(port):
            cls.terminate_pid(pid, f"bot{bot_id}-{side}")
        time.sleep(0.5)

        return cls._start_side(bot, side)

    @classmethod
    def _start_side(cls, bot: dict, side: str):
        """启动单个 side（供 restart_bot_side 用）"""
        from app.services.config_service import ConfigService

        bot_id = bot["id"]
        base_dir = Path(FREQTRADE_DIR)

        cfg = ConfigService.config_path(bot_id, side)
        if not cfg.exists():
            return {"success": False, "error": f"config {side} missing"}

        # 重启前把当前运行期 RPC 凭据同步进实例配置，避免口令漂移导致 401
        try:
            ConfigService.sync_rpc_auth_config(bot_id, side)
        except Exception as e:
            print(f"[ProcessService] 同步 RPC 凭据失败 bot={bot_id} side={side}: {e}")

        port = cls._get_port(bot_id, side)
        old_pids = cls.get_port_pids(port)
        for pid in old_pids:
            cls.terminate_pid(pid, f"bot{bot_id}-{side}")
        time.sleep(0.5)

        log_path = ConfigService.log_path(bot_id, side)

        # ★ 从 config 里读策略类名（支持 grid / dca）
        strategy = cls._resolve_strategy(cfg, side)

        import os as _os
        _env = dict(_os.environ)
        _env["DCATP_SERVICE_TOKEN"] = SERVICE_TOKEN

        subprocess.Popen(
            [
                *cls._freqtrade_command(), "trade",
                "--config", str(cfg),
                "--strategy", strategy,
                "--strategy-path", str(base_dir / "user_data/strategies"),
                "--logfile", str(log_path),
            ],
            cwd=str(base_dir),
            env=_env,
            **_NEW_GROUP_KWARGS,
        )
        print(f"[ProcessService] restarted bot={bot_id} side={side} strategy={strategy}")

        url = f"http://127.0.0.1:{port}"
        cls.wait_until_alive(url, timeout=30)
        return {"success": True, "side": side}

    @classmethod
    def status_bot(cls, bot: dict):
        bot_id = bot["id"]
        result = {}
        for side in ("long", "short"):
            port = cls._get_port(bot_id, side)
            url = f"http://127.0.0.1:{port}"
            result[side] = FreqtradeClient.is_freqtrade_alive(url)
        return result

    @classmethod
    def _get_port(cls, bot_id: int, side: str) -> int:
        """
        ★ 改为从 DB 读 port 字段
        """
        from app.services.bot_manager import BotManager
        bot = BotManager.get(bot_id)
        if not bot or not bot.get("port"):
            raise ValueError(f"bot {bot_id} 没有分配端口，请检查 DB 完整性")
        else:
            base = int(bot["port"])
        return base if side == "long" else base + 1

    @classmethod
    def wait_until_alive(cls, url, timeout=30):
        saw_unauthorized = False
        for _ in range(timeout):
            probe = FreqtradeClient.probe(url)
            if probe == "alive":
                return True
            if probe == "unauthorized":
                saw_unauthorized = True
            time.sleep(1)
        if saw_unauthorized:
            print(f"[ProcessService] {url} 已可达但 RPC 401：凭据与实例配置不一致，请固定 FREQHEDGE_RPC_PASSWORD 并重新保存配置后重启实例")
        return False

    @staticmethod
    def _port_of(url):
        try:
            from urllib.parse import urlparse
            return urlparse(url).port
        except Exception:
            return None

    # =========================================================
    # 进程工具（多实例也在用）
    # =========================================================

    @staticmethod
    def kill_process(process, name):
        print("kill_process called:", name)
        if process is None:
            print(name, "PROCESS IS NONE")
            return False
        print("PID:", process.pid)
        return ProcessService.terminate_pid(process.pid, name)

    @staticmethod
    def terminate_pid(pid, name):
        print(f"正在终止 {name} PID={pid}")
        try:
            if os.name == "nt":
                result = subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    capture_output=True, text=True
                )
                print(result.stdout)
                print(result.stderr)
                return result.returncode == 0
            # POSIX：先杀整个进程组（子进程由 start_new_session 起在同组），失败回退单 PID
            try:
                os.killpg(os.getpgid(pid), signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGTERM)
            return True
        except Exception as e:
            print(f"terminate {name} PID={pid} 失败: {e}")
            return False

    @staticmethod
    def get_port_pids(port):
        # 跨平台查占用端口的 PID：Windows netstat，POSIX ss（无 ss 时回退 lsof）
        if os.name == "nt":
            result = subprocess.run(
                ["cmd", "/c", f"netstat -ano | findstr LISTENING | findstr :{port}"],
                capture_output=True, text=True
            )
            pids = []
            for line in result.stdout.splitlines():
                parts = line.split()
                if len(parts) >= 5:
                    pid = parts[-1]
                    if pid.isdigit() and pid != "0":
                        if pid not in pids:
                            pids.append(pid)
            return pids
        out = ""
        if shutil.which("ss"):
            r = subprocess.run(
                ["ss", "-tlnp", f"sport = :{port}"],
                capture_output=True, text=True
            )
            out = r.stdout or ""
        elif shutil.which("lsof"):
            r = subprocess.run(
                ["lsof", "-ti", f"tcp:{port}", "-sTCP:LISTEN"],
                capture_output=True, text=True
            )
            out = r.stdout or ""
        pids = []
        for pid in re.findall(r"pid=(\d+)", out) or re.findall(r"^\s*(\d+)\s*$", out, re.M):
            if pid != "0" and pid not in pids:
                pids.append(pid)
        return pids

    @staticmethod
    def check_port(port):
        return bool(ProcessService.get_port_pids(port))

    @staticmethod
    def get_freqtrade_url(bot_id: int, side: str) -> str:
        """获取指定 bot 和 side 的 freqtrade API URL"""
        port = ProcessService._get_port(bot_id, side)
        return f"http://127.0.0.1:{port}"