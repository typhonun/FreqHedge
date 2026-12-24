# ============================================================
# 回测性能基线量测（阶段 0）
# 纯函数计时/统计/指纹，不改变任何回测与下载的业务逻辑与请求内容。
# 用途：优化前后用指纹对比结果等价性，分阶段耗时定位瓶颈。
# ============================================================
import hashlib
import json
import threading
import time
from contextlib import contextmanager


class PerfRecorder:
    """线程安全的分阶段计时与下载请求量统计（进程内，job 级别）。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._stages: dict[str, float] = {}
        self._stage_counts: dict[str, int] = {}
        self._download_calls: list[dict] = []

    def record_stage(self, name: str, seconds: float) -> None:
        if not name or seconds is None:
            return
        with self._lock:
            self._stages[name] = self._stages.get(name, 0.0) + float(seconds)
            self._stage_counts[name] = self._stage_counts.get(name, 0) + 1

    @contextmanager
    def stage(self, name: str):
        start = time.perf_counter()
        try:
            yield
        finally:
            self.record_stage(name, time.perf_counter() - start)

    def record_download_call(self, pairs_count: int, timeframe: str = "",
                             timerange: str = "", prepend: bool = False,
                             candle_types: tuple | list | None = None,
                             window: str = "") -> None:
        """记录一次 freqtrade download-data 子进程调用的特征（不记录请求内容细节）。"""
        with self._lock:
            self._download_calls.append({
                "pairs_count": int(pairs_count or 0),
                "timeframe": str(timeframe or ""),
                "timerange": str(timerange or window or ""),
                "prepend": bool(prepend),
                "candle_types": list(candle_types or []),
            })

    def summary(self) -> dict:
        with self._lock:
            stages = {k: round(v, 3) for k, v in self._stages.items()}
            counts = dict(self._stage_counts)
            calls = list(self._download_calls)
        total_pairs_requests = sum(c["pairs_count"] for c in calls)
        return {
            "stages_seconds": stages,
            "stage_counts": counts,
            "download_calls": len(calls),
            "download_pairs_requests": total_pairs_requests,
            "download_detail": calls,
        }


def parse_download_command(cmd: list) -> dict | None:
    """从 freqtrade download-data 命令行解析统计特征；非下载命令返回 None。纯函数。"""
    if not cmd or "download-data" not in [str(c) for c in cmd]:
        return None
    strs = [str(c) for c in cmd]
    def _opt_value(flag):
        try:
            idx = strs.index(flag)
            return strs[idx + 1] if idx + 1 < len(strs) else ""
        except ValueError:
            return ""
    pairs_count = 0
    candle_types: list[str] = []
    prepend = "--prepend" in strs
    i = 0
    while i < len(strs):
        if strs[i] == "--pairs":
            j = i + 1
            while j < len(strs) and not strs[j].startswith("-"):
                pairs_count += 1
                j += 1
            i = j
            continue
        if strs[i] == "--candle-types":
            j = i + 1
            while j < len(strs) and not strs[j].startswith("-"):
                candle_types.append(strs[j])
                j += 1
            i = j
            continue
        i += 1
    return {
        "pairs_count": pairs_count,
        "timeframe": _opt_value("-t") or _opt_value("--timeframe"),
        "timerange": _opt_value("--timerange"),
        "prepend": prepend,
        "candle_types": candle_types,
    }


def baseline_fingerprint(summary: dict | None = None,
                         trades_count: int | None = None,
                         selected_union: list | None = None,
                         manifest_identity: dict | None = None) -> dict:
    """结果等价性指纹：关键摘要量化后哈希。优化前后指纹一致即结果未漂移。

    - profit_total 量化到分（round 2），浮点噪声不误报；
    - selected_union 排序后哈希；manifest_identity 整体哈希。
    """
    payload: dict = {}
    if isinstance(summary, dict):
        keys = ("total_trades", "profit_total", "profit_total_pct",
                "starting_balance", "final_balance")
        payload["summary"] = {
            k: (round(float(summary[k]), 2) if isinstance(summary.get(k), (int, float)) and k != "total_trades"
                else summary.get(k))
            for k in keys if k in summary
        }
    if trades_count is not None:
        payload["trades_count"] = int(trades_count)
    if selected_union is not None:
        payload["selected_union"] = sorted(str(p) for p in selected_union)
    if manifest_identity is not None:
        payload["manifest_identity"] = manifest_identity
    raw = json.dumps(payload, sort_keys=True, default=str, ensure_ascii=False)
    payload["fingerprint"] = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return payload
