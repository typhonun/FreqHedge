# ============================================================
# 限频治理（阶段 2）
# 背景：下载与实盘共用同一 IP 的交易所权重池，418/429 封禁会打断实盘。
# 本模块只做三件事，不改任何下载请求内容：
#   1. 全局下载任务信号量（同一时刻至多 N 个下载 job，默认 1）；
#   2. 429/418 日志识别 + 指数退避状态机（只供调度层等待，不重试已失败的
#      子进程——freqtrade 进程一旦限频报错应整 job 失败，避免同 IP 连续撞墙）；
#   3. 权重预算粗估（仅提示，不拦截）。
# 状态机为纯函数，便于单测；信号量为进程级单例（后端单进程部署假设）。
# ============================================================
import os
import re
import threading
import time

# 限频错误特征（ccxt/freqtrade 常见文案）
# 注意：429/418 只有在「错误上下文」中才算限频——freqtrade 正常日志里
# 的 `length 429`（K 线根数）与 `12:06:01,429`（毫秒时间戳）都会被裸
# `\b429\b` 误判，曾导致下载在无真实限频时被误杀。
_RATE_LIMIT_PATTERNS = (
    re.compile(
        r"(?:\bHTTP\b|\bstatus(?:\s*code)?\b|\bcode\b|Client Error|Exception|Error)"
        r"\s*[:=]?\s*(?:429|418)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?:429|418)\b\s*(?:Client Error|Too Many|too many)", re.IGNORECASE),
    re.compile(r"Way too much request weight", re.IGNORECASE),
    re.compile(r"RateLimitExceeded", re.IGNORECASE),
    re.compile(r"too many requests", re.IGNORECASE),
    re.compile(r"\bIP banned\b|\bbanned until\b", re.IGNORECASE),
)
_RETRY_AFTER_RE = re.compile(r"[Rr]etry-[Aa]fter[:\s]+(\d+)")


def is_rate_limit_error(text: str) -> bool:
    """文本是否疑似交易所限频/封禁。纯函数。"""
    if not text:
        return False
    return any(p.search(text) for p in _RATE_LIMIT_PATTERNS)


def parse_retry_after_seconds(text: str) -> int | None:
    """解析 Retry-After（秒）；无则 None。纯函数。"""
    if not text:
        return None
    m = _RETRY_AFTER_RE.search(text)
    if not m:
        return None
    try:
        return max(0, int(m.group(1)))
    except ValueError:
        return None


class RateLimitBackoff:
    """指数退避状态机：30s→60s→120s→240s→300s 封顶。

    只记录“应在何时重试”，不执行重试。max_attempts 超限后状态为 exhausted，
    调用方应停止启动新分片、让当前 job 失败（已下载分片由 covered 判断跳过）。
    """

    BASE_SECONDS = 30
    MAX_SECONDS = 300

    def __init__(self, max_attempts: int = 5):
        self.max_attempts = max(1, int(max_attempts))
        self.attempts = 0
        self.retry_after_hint: int | None = None

    def next_delay(self, retry_after: int | None = None) -> float | None:
        """记录一次限频并返回建议等待秒数；超限返回 None。"""
        self.attempts += 1
        if self.attempts > self.max_attempts:
            return None
        if retry_after is not None:
            self.retry_after_hint = int(retry_after)
            return float(retry_after)
        delay = min(self.BASE_SECONDS * (2 ** (self.attempts - 1)), self.MAX_SECONDS)
        return float(delay)

    @property
    def exhausted(self) -> bool:
        return self.attempts > self.max_attempts

    def summary(self) -> dict:
        return {
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
            "exhausted": self.exhausted,
            "next_delay_hint": self.retry_after_hint,
        }


def estimate_download_weight_hint(pairs_count: int, windows_count: int,
                                  timeframes_count: int = 1) -> dict:
    """粗估本次下载的请求规模（仅提示）。纯函数，不做精确权重计算。

    Binance klines 接口按 limit 计权，粗估每 (pair×window×tf) 约数次请求。
    阈值仅用于分级提示：<=200 ok / <=1000 warn / 其余 high。
    """
    pairs_count = max(0, int(pairs_count or 0))
    windows_count = max(1, int(windows_count or 1))
    timeframes_count = max(1, int(timeframes_count or 1))
    est = pairs_count * windows_count * timeframes_count
    if est <= 200:
        level = "ok"
    elif est <= 1000:
        level = "warn"
    else:
        level = "high"
    return {
        "pairs_count": pairs_count,
        "windows_count": windows_count,
        "timeframes_count": timeframes_count,
        "estimated_requests": est,
        "level": level,
        "hint": ("预计请求规模较小。" if level == "ok"
                 else "预计请求规模较大，注意与实盘共用同一 IP 权重池，建议错峰或缩小区间。"
                 if level == "high" else
                 "预计请求规模中等，与实盘共用同一 IP 权重池，请留意限频告警。"),
    }


# ── 全局下载信号量（进程级单例）────────────────────────────────
_global_download_semaphore: threading.BoundedSemaphore | None = None
_global_download_lock = threading.Lock()


def _global_download_limit() -> int:
    try:
        return max(1, int(os.getenv("DCATP_DOWNLOAD_JOBS", "1") or 1))
    except (TypeError, ValueError):
        return 1


def get_global_download_semaphore() -> threading.BoundedSemaphore:
    global _global_download_semaphore
    with _global_download_lock:
        limit = _global_download_limit()
        if _global_download_semaphore is None:
            _global_download_semaphore = threading.BoundedSemaphore(limit)
        return _global_download_semaphore


def try_acquire_global_download(timeout: float = 3600.0) -> bool:
    """获取全局下载槽位；timeout 内拿不到返回 False。默认不等太久由调用方决定。"""
    return get_global_download_semaphore().acquire(timeout=max(0.0, timeout))


def release_global_download() -> None:
    try:
        get_global_download_semaphore().release()
    except ValueError:
        pass  # 重复释放忽略（BoundedSemaphore 超额释放抛 ValueError）


def reset_global_download_semaphore_for_test() -> None:
    """测试辅助：重置信号量（生产代码勿用）。"""
    global _global_download_semaphore
    with _global_download_lock:
        _global_download_semaphore = None
