# backend/app/services/freqtrade_client.py
import requests

from config.settings import (
    AUTH_USER,
    AUTH_PASSWORD,
)


class FreqtradeClient:

    AUTH = (AUTH_USER, AUTH_PASSWORD)

    # =========================
    # GET / POST
    # =========================

    @classmethod
    def get(cls, base_url, endpoint, params=None):
        r = requests.get(
            f"{base_url}{endpoint}",
            params=params,
            auth=cls.AUTH,
            timeout=10,
        )
        r.raise_for_status()
        return r.json()

    @classmethod
    def post(cls, base_url, endpoint, payload=None):
        r = requests.post(
            f"{base_url}{endpoint}",
            json=payload,
            auth=cls.AUTH,
            timeout=30,
        )
        r.raise_for_status()
        return r.json()

    # =========================
    # 状态 / 余额 / 交易
    # =========================

    @classmethod
    def get_status(cls, url):
        return cls.get(url, "/api/v1/status")

    @classmethod
    def get_balance(cls, url):
        return cls.get(url, "/api/v1/balance")

    @classmethod
    def get_trades(cls, url):
        return cls.get(url, "/api/v1/trades")

    # =========================
    # 启停 / 入场
    # =========================

    @classmethod
    def start_bot(cls, url):
        return cls.post(url, "/api/v1/start")

    @classmethod
    def stop_bot(cls, url):
        return cls.post(url, "/api/v1/stop")

    @classmethod
    def stop_entry(cls, url):
        return cls.post(url, "/api/v1/stopentry")

    @classmethod
    def start_entry(cls, url):
        return cls.post(url, "/api/v1/reload_config")

    # =========================
    # 通用 command
    # =========================

    @classmethod
    def send_command(cls, url, command):
        return cls.post(url, f"/api/v1/{command}")

    # =========================
    # Bot 状态
    # =========================

    @classmethod
    def get_bot_state(cls, url):
        try:
            data = cls.get(url, "/api/v1/status")
            if isinstance(data, dict):
                state = data.get("state")
                if state:
                    return state.upper()
            return "STOPPED"
        except Exception as e:
            # 凭据不一致时进程仍在跑，单独标记，避免上层误判已停止
            if cls.is_unauthorized(e):
                print(f"[rpc] {url} 返回 401，凭据不一致（RPC 口令与实例配置不符），请在 backend/.env 固定 FREQHEDGE_RPC_PASSWORD 后重新保存该机器人配置")
                return "UNAUTHORIZED"
            print("status error:", e)
            return "STOPPED"

    # =========================
    # 存活探测
    # =========================

    @classmethod
    def is_unauthorized(cls, exc) -> bool:
        """请求异常是否为 HTTP 401（进程在跑但 RPC 凭据对不上）。"""
        resp = getattr(exc, "response", None)
        return resp is not None and getattr(resp, "status_code", None) in (401, 403)

    @classmethod
    def probe(cls, url) -> str:
        """四态探测：alive（200）/ unauthorized（401，进程在跑但凭据错）/
        timeout（连接建立但响应超时，进程可能只是忙）/ down（连不上，进程真死）。"""
        try:
            r = requests.get(
                f"{url}/api/v1/status",
                auth=cls.AUTH,
                timeout=3,
            )
            if r.status_code == 200:
                return "alive"
            if r.status_code in (401, 403):
                return "unauthorized"
            return "down"
        except requests.exceptions.Timeout:
            return "timeout"
        except Exception:
            return "down"

    @classmethod
    def is_freqtrade_alive(cls, url):
        return cls.probe(url) == "alive"

    # =========================
    # 白名单
    # =========================

    @classmethod
    def get_whitelist(cls, url):
        return cls.get(url, "/api/v1/whitelist")

    @classmethod
    def reload_config(cls, url):
        """重新加载配置（热更新）"""
        return cls.post(url, "/api/v1/reload_config")