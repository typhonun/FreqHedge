# backend/app/services/backtest_job.py
import json
import math
import os
import queue
import re
import subprocess
import threading
import time
import uuid

from app.services.backtest_perf import PerfRecorder, parse_download_command
from app.services.backtest_ratelimit import (
    RateLimitBackoff,
    is_rate_limit_error,
    parse_retry_after_seconds,
    release_global_download,
    try_acquire_global_download,
)
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Optional

BASE_DIR = Path(__file__).resolve().parents[2]

FREQTRADE_DIR = BASE_DIR / "freqtrade"

MAX_LOG_LINES = 20000
# 日志超过上限后按批次裁剪，避免每追加一行都 del 头部造成 O(n) 搬移。
_LOG_TRIM_BATCH = max(1, min(2000, MAX_LOG_LINES // 4))

# 子进程超时配置（秒）
# 可通过环境变量覆盖：
#   BACKTEST_JOB_STUCK_TIMEOUT - 无输出超时（默认 900s = 15min）
#   BACKTEST_JOB_MAX_TIMEOUT   - 最大运行时间（默认 14400s = 4h）
_STUCK_TIMEOUT = int(os.getenv("BACKTEST_JOB_STUCK_TIMEOUT", "900") or 900)
_MAX_TIMEOUT = int(os.getenv("BACKTEST_JOB_MAX_TIMEOUT", "14400") or 14400)


def _json_safe(value):
    """Recursively replace NaN/Inf so FastAPI can serialize the result."""
    if isinstance(value, float):
        return value if math.isfinite(value) else 0.0
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


@dataclass
class BacktestJob:
    job_id: str
    bot_id: int
    kind: str = "backtest"
    status: str = "pending"          # pending | queued | running | success | failed | cancelled
    stage: str = "初始化"
    percent: float = 0.0
    started_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None
    elapsed: float = 0.0
    result: Optional[dict] = None
    error: Optional[str] = None
    log_tail: str = ""
    log_lines: list[str] = field(default_factory=list)
    log_base: int = 0
    progress_current: int = 0
    progress_total: int = 0
    progress_range: tuple[float, float] = (0.0, 100.0)
    _progress_probe: Optional[Callable[[], tuple[int, int, str]]] = None
    cleanup_paths: list[Path] = field(default_factory=list)
    _proc: Optional[subprocess.Popen] = None
    _procs: set = field(default_factory=set)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    perf: PerfRecorder = field(default_factory=PerfRecorder)

    def append_log(self, line: str) -> None:
        with self._lock:
            self.log_lines.append(line)
            overflow = len(self.log_lines) - MAX_LOG_LINES
            if overflow >= _LOG_TRIM_BATCH:
                del self.log_lines[:overflow]
                self.log_base += overflow
            self.log_tail = "".join(self.log_lines[-30:])

    def set_progress(
        self,
        stage: str,
        current: int = 0,
        total: int = 0,
        progress_range: tuple[float, float] = (0.0, 100.0),
        probe=None,
    ) -> None:
        with self._lock:
            self.stage = stage
            self.progress_current = current
            self.progress_total = total
            self.progress_range = progress_range
            self._progress_probe = probe
            if total > 0:
                ratio = min(1.0, max(0.0, current / total))
                self.percent = progress_range[0] + (
                    progress_range[1] - progress_range[0]
                ) * ratio

    def refresh_progress(self) -> None:
        with self._lock:
            if self.status != "running":
                return
            probe = self._progress_probe
        if probe is None:
            return
        current, total, stage = probe()
        with self._lock:
            self.progress_current = current
            self.progress_total = total
            self.stage = stage
            if total > 0:
                ratio = min(1.0, max(0.0, current / total))
                self.percent = self.progress_range[0] + (
                    self.progress_range[1] - self.progress_range[0]
                ) * ratio

    def to_public(self, include_result: bool = False) -> dict:
        self.refresh_progress()
        if self.status == "running":
            self.elapsed = time.time() - self.started_at
        data = {
            "job_id": self.job_id,
            "bot_id": self.bot_id,
            "kind": self.kind,
            "status": self.status,
            "stage": self.stage,
            "percent": round(self.percent, 1),
            "elapsed": round(self.elapsed, 2),
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "error": self.error,
            "log_tail": self.log_tail[-2000:] if self.log_tail else "",
            "progress_current": self.progress_current,
            "progress_total": self.progress_total,
            "log_cursor": self.log_base + len(self.log_lines),
        }
        data["perf"] = self.perf.summary()
        if include_result:
            data["result"] = _json_safe(self.result)
        return data

    def cancel(self):
        with self._lock:
            procs = list(self._procs)
            if self._proc and self._proc not in self._procs:
                procs.append(self._proc)
            for proc in procs:
                if proc.poll() is None:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
            self.status = "cancelled"
            self.stage = "已取消"
            self.finished_at = time.time()
            self.elapsed = self.finished_at - self.started_at


JOBS: Dict[str, BacktestJob] = {}
JOBS_LOCK = threading.Lock()

# ── 阶段5：全局回测并发治理（进程级单例）─────────────────
# 单个 freqtrade 回测为 CPU+内存密集；无上限并发会导致互相抢占、整机变慢
# 甚至 OOM。信号量限制同时运行的回测 job 数（DCATP_BACKTEST_JOBS，默认1），
# 等待者状态为 queued（前端可见“排队中”徽标），而非直接启动。
# 仅限制 backtest kind；download 已由阶段2信号量与本信号量分别治理。
# queued 的 cancelled 检查在 acquire 超时轮询中完成，避免排队期间无法取消。
_backtest_semaphore: threading.BoundedSemaphore | None = None
_backtest_sem_lock = threading.Lock()


def _backtest_job_limit() -> int:
    try:
        return max(1, int(os.getenv("DCATP_BACKTEST_JOBS", "1") or 1))
    except (TypeError, ValueError):
        return 1


def get_backtest_semaphore() -> threading.BoundedSemaphore:
    global _backtest_semaphore
    with _backtest_sem_lock:
        if _backtest_semaphore is None:
            _backtest_semaphore = threading.BoundedSemaphore(_backtest_job_limit())
        return _backtest_semaphore


def reset_backtest_semaphore_for_test() -> None:
    global _backtest_semaphore
    with _backtest_sem_lock:
        _backtest_semaphore = None


def _acquire_backtest_slot(job: "BacktestJob") -> bool:
    """获取回测槽位；等待期间状态置 queued，并轮询 cancelled。

    返回 True=已持槽（调用方负责在 finally 释放）；False=已取消/放弃。
    """
    sem = get_backtest_semaphore()
    job.status = "queued"
    job.stage = "排队等待（回测并发上限保护）"
    while True:
        if job.status == "cancelled":
            return False
        if sem.acquire(timeout=2.0):
            return True
        if job.status == "cancelled":
            return False


def _release_backtest_slot() -> None:
    try:
        get_backtest_semaphore().release()
    except ValueError:
        pass


# 下载与回测共享数据 IO 槽位：避免同时读写同一批 feather/抢占磁盘与网络。
# 默认容量 1（下载/回测串行错峰）；可用 DCATP_DATA_IO_SLOTS 调高。
_data_io_semaphore: threading.BoundedSemaphore | None = None
_data_io_sem_lock = threading.Lock()


def _data_io_limit() -> int:
    try:
        return max(1, int(os.getenv("DCATP_DATA_IO_SLOTS", "1") or 1))
    except (TypeError, ValueError):
        return 1


def get_data_io_semaphore() -> threading.BoundedSemaphore:
    global _data_io_semaphore
    with _data_io_sem_lock:
        if _data_io_semaphore is None:
            _data_io_semaphore = threading.BoundedSemaphore(_data_io_limit())
        return _data_io_semaphore


def _acquire_data_io_slot(job: "BacktestJob") -> bool:
    sem = get_data_io_semaphore()
    job.status = "queued"
    job.stage = "排队等待数据 IO 槽位（下载/回测错峰）"
    while True:
        if job.status == "cancelled":
            return False
        if sem.acquire(timeout=2.0):
            return True
        if job.status == "cancelled":
            return False


def _release_data_io_slot() -> None:
    try:
        get_data_io_semaphore().release()
    except ValueError:
        pass


def reset_data_io_semaphore_for_test() -> None:
    global _data_io_semaphore
    with _data_io_sem_lock:
        _data_io_semaphore = None


# 任务结束回调（如下游数据保留清理），由 backtest.py 注册
JOB_FINISHED_HOOKS: list = []


def register_job_finished_hook(fn) -> None:
    JOB_FINISHED_HOOKS.append(fn)


def _notify_job_finished(job: "BacktestJob") -> None:
    for hook in list(JOB_FINISHED_HOOKS):
        try:
            hook(job)
        except Exception:
            pass


def get_job(job_id: str) -> Optional[BacktestJob]:
    with JOBS_LOCK:
        return JOBS.get(job_id)


def list_jobs(bot_id: Optional[int] = None) -> list:
    with JOBS_LOCK:
        jobs = list(JOBS.values())
    if bot_id is not None:
        jobs = [j for j in jobs if j.bot_id == bot_id]
    return [j.to_public() for j in jobs]


def create_job(bot_id: int, kind: str = "backtest") -> BacktestJob:
    job = BacktestJob(job_id=uuid.uuid4().hex[:12], bot_id=bot_id, kind=kind)
    with JOBS_LOCK:
        JOBS[job.job_id] = job
        now = time.time()
        for k in list(JOBS.keys()):
            j = JOBS[k]
            if j.finished_at and now - j.finished_at > 1800:
                JOBS.pop(k, None)
    return job


# ★ 进度关键词：更贴近 freqtrade 真实输出
# freqtrade 主循环不输出进度行，BTProgress 按百分比变化输出
# "BT_PROGRESS <action> <ratio 0..1>"，据此映射真实进度区间：
#   dataload 5-25% / convert 25-30% / analyze 30% / backtest 30-95% / 报告 95-100%
_BT_PROGRESS_RE = re.compile(r"BT_PROGRESS\s+(\w+)\s+([0-9]*\.?[0-9]+)")
_BT_PROGRESS_RANGES = {
    "dataload": (5.0, 25.0, "加载历史数据"),
    "convert": (25.0, 30.0, "转换 K 线数据"),
    "analyze": (30.0, 30.0, "计算指标中"),
    "backtest": (30.0, 95.0, "回测计算中"),
}


def _parse_progress_line(line: str) -> Optional[tuple]:
    low = line.lower()

    match = _BT_PROGRESS_RE.search(line)
    if match:
        action = match.group(1).lower()
        spec = _BT_PROGRESS_RANGES.get(action)
        if spec:
            start, end, stage = spec
            ratio = min(1.0, max(0.0, float(match.group(2))))
            return (stage, start + (end - start) * ratio)

    # 加载 config / 启动
    if "using config" in low or "parameter" in low:
        return ("加载配置", 8)

    # 加载数据
    if "loading data" in low or "load data" in low:
        return ("加载历史数据", 20)
    if "downloaded" in low and "candles" in low:
        return ("数据已就绪", 28)

    # 回测主体（BT_PROGRESS 已覆盖主循环，这里仅兜底指标计算阶段）
    if "running backtesting" in low or "backtesting" in low and "start" in low:
        return ("计算指标中", 30)

    # 统计
    if "generating report" in low or "backtest result" in low:
        return ("生成回测报告", 80)
    if "backtesting report" in low:
        return ("统计回测结果", 88)
    if "exit reason stats" in low:
        return ("统计退出原因", 92)
    if "summary metrics" in low:
        return ("汇总指标", 96)
    if "left open trades" in low:
        return ("未平仓统计", 97)

    return None


def run_job_async(job: BacktestJob, cmd: list, cwd: str, parse_result_fn):
    """
    后台线程执行 freqtrade，流式读取 stdout 更新进度。
    parse_result_fn(stdout_text) -> dict
    """

    def _worker():
        _bt_slot = False
        _io_slot = False
        if job.kind == "backtest":
            _bt_slot = _acquire_backtest_slot(job)
            if not _bt_slot:
                return
            _io_slot = _acquire_data_io_slot(job)
            if not _io_slot:
                _release_backtest_slot()
                return
        job.status = "running"
        job.stage = "启动 freqtrade"
        job.percent = 5
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        stdout_buf = []
        try:
            # ★ 这里必须写完整参数，不能是 ...
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="ignore",
                bufsize=1,
                env=env,
            )
            with job._lock:
                job._proc = proc

            # 使用队列 + 读取线程，避免 readline 阻塞导致无法检测超时
            line_queue: queue.Queue = queue.Queue()

            def _reader():
                try:
                    for line in iter(proc.stdout.readline, ""):
                        line_queue.put(line)
                    line_queue.put(None)  # EOF 标记
                except Exception:
                    line_queue.put(None)

            reader_thread = threading.Thread(target=_reader, daemon=True)
            reader_thread.start()

            last_output_time = time.time()
            timed_out = False
            stuck_detected = False

            while True:
                try:
                    line = line_queue.get(timeout=5)
                except queue.Empty:
                    # 每 5 秒检查一次超时/卡住
                    now = time.time()
                    if now - job.started_at > _MAX_TIMEOUT:
                        timed_out = True
                        job.append_log(f"\n[timeout] 任务运行超过最大时间 {_MAX_TIMEOUT}s，强制终止\n")
                        break
                    if now - last_output_time > _STUCK_TIMEOUT:
                        stuck_detected = True
                        job.append_log(f"\n[stuck] 已 {_STUCK_TIMEOUT}s 无输出，判定为卡住，强制终止\n")
                        break
                    continue

                if line is None:
                    break  # EOF

                last_output_time = time.time()
                stdout_buf.append(line)
                job.append_log(line)
                if len(stdout_buf) > 3000:
                    stdout_buf = stdout_buf[-2000:]

                if job.kind != "download":
                    parsed = _parse_progress_line(line)
                    if parsed:
                        job.stage = parsed[0]
                        # 单调不回退：关键词兜底与 BT_PROGRESS 区间交叉时不倒退
                        job.percent = max(job.percent, parsed[1])

                job.elapsed = time.time() - job.started_at
                job.log_tail = "".join(stdout_buf[-30:])

            if timed_out or stuck_detected:
                try:
                    proc.terminate()
                    proc.wait(timeout=10)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                with job._lock:
                    job._proc = None

                job.status = "failed"
                job.stage = "超时" if timed_out else "卡住"
                job.percent = 100
                if timed_out:
                    job.error = f"任务运行超过最大时间 {_MAX_TIMEOUT}s，已强制终止。"
                else:
                    job.error = f"已 {_STUCK_TIMEOUT}s 无输出，判定为卡住，已强制终止。"
                job.finished_at = time.time()
                job.elapsed = job.finished_at - job.started_at
                return

            proc.wait()
            rc = proc.returncode
            job.elapsed = time.time() - job.started_at

            if job.status == "cancelled":
                return

            if rc != 0:
                job.status = "failed"
                job.stage = "下载失败" if job.kind == "download" else "回测失败"
                job.percent = 100
                job.error = "freqtrade 返回非零退出码：\n" + "".join(stdout_buf[-40:])
                job.finished_at = time.time()

                # ★ 核心修改：即使报错也调用一次合并，防止旧的 .bak 残留导致数据丢失
                try:
                    if job.kind == "download":
                        parse_result_fn("".join(stdout_buf))
                except Exception as e:
                    print(f"[job] 下载失败后的合并兜底失败: {e}")
                return

            job.stage = "解析结果"
            job.percent = 98

            # ★ 诊断：确认回测真的跑了
            full_stdout = "".join(stdout_buf)
            print(f"[job] kind={job.kind}, rc={rc}, stdout_len={len(full_stdout)}")

            if job.kind == "backtest":
                has_report = "BACKTESTING REPORT" in full_stdout
                print(f"[job] has_report={has_report}")

                if not has_report:
                    job.status = "failed"
                    job.stage = "回测失败"
                    job.percent = 100
                    job.error = (
                            "freqtrade 未产出回测报告（配置错误/数据缺失）：\n"
                            + full_stdout[-3000:]
                    )
                    job.finished_at = time.time()
                    return

            try:
                result = parse_result_fn("".join(stdout_buf))
                if not isinstance(result, dict) or not isinstance(
                    result.get("summary"), dict
                ):
                    job.status = "failed"
                    job.stage = "解析结果失败"
                    job.percent = 100
                    job.error = (
                        "回测已执行完成，但未能解析出有效结果（缺少 summary/trades）。"
                        "请检查回测报告输出或数据完整性。\n\n"
                        + full_stdout[-3000:]
                    )
                    job.finished_at = time.time()
                    return
                job.result = result
                job.status = "success"
                job.stage = "完成"
                job.percent = 100
            except Exception as pe:
                job.status = "failed"
                job.stage = "解析结果失败"
                job.error = f"结果解析异常: {pe}"
            finally:
                job.finished_at = time.time()
                job.elapsed = job.finished_at - job.started_at

        except Exception as e:
            job.status = "failed"
            job.stage = "异常"
            job.error = str(e)
            job.finished_at = time.time()
            job.elapsed = job.finished_at - job.started_at
        finally:
            if _io_slot:
                _release_data_io_slot()
            if _bt_slot:
                _release_backtest_slot()
            for path in job.cleanup_paths:
                try:
                    path.unlink(missing_ok=True)
                except OSError as exc:
                    job.append_log(f"\n[cleanup] {path}: {exc}\n")
            _notify_job_finished(job)
            job.elapsed = time.time() - job.started_at

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    return t


def run_pipeline_async(job: BacktestJob, pipeline_fn):
    """Run a sequence of dynamically prepared subprocesses as one visible job."""

    def _worker():
        # 阶段5：pipeline 的 backtest 子命令（纯回测命令）同样受并发槽限制；
        # 含下载命令的 pipeline 由阶段2下载信号量治理，二者互不叠加等待。
        _bt_slot = False
        _io_slot = False
        if job.kind == "backtest":
            _bt_slot = _acquire_backtest_slot(job)
            if not _bt_slot:
                return
        # 阶段2：全局下载信号量（仅下载 job）——与实盘共用同一 IP 权重池，
        # 任意时刻至多 DCATP_DOWNLOAD_JOBS（默认1）个下载 job 在跑。
        _dl_slot = False
        if job.kind == "download":
            job.stage = "等待下载槽位（限频保护，与实盘共用 IP 权重池）"
            _dl_slot = try_acquire_global_download()
            if not _dl_slot and job.status != "cancelled":
                job.status = "failed"
                job.error = "等待下载槽位超时，已放弃以保护实盘权重池。"
                job.finished_at = time.time()
                _notify_job_finished(job)
                if _bt_slot:
                    _release_backtest_slot()
                return
        # 下载/回测共享数据 IO 槽位，避免同时抢磁盘/网络
        _io_slot = _acquire_data_io_slot(job)
        if not _io_slot:
            if _dl_slot:
                release_global_download()
            if _bt_slot:
                _release_backtest_slot()
            return
        job.status = "running"
        job.stage = "准备下载任务"
        job.percent = 0
        _backoff = RateLimitBackoff()
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        def run_command(cmd: list, cwd: str, stage: str) -> dict:
            if job.status == "cancelled":
                return {"success": False, "cancelled": True, "stdout": ""}
            job.stage = stage
            _dl = parse_download_command(cmd)
            if _dl is not None:
                job.perf.record_download_call(**_dl)
            _cmd_start = time.perf_counter()
            job.append_log(f"\n$ {' '.join(str(part) for part in cmd)}\n")
            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=cwd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="ignore",
                    bufsize=1,
                    env=env,
                )
            except OSError as exc:
                return {"success": False, "stdout": "", "error": str(exc)}
            with job._lock:
                job._procs.add(proc)
                job._proc = proc

            # 使用队列 + 读取线程，避免 readline 阻塞
            line_queue: queue.Queue = queue.Queue()

            def _reader():
                try:
                    for line in iter(proc.stdout.readline, ""):
                        line_queue.put(line)
                    line_queue.put(None)
                except Exception:
                    line_queue.put(None)

            reader_thread = threading.Thread(target=_reader, daemon=True)
            reader_thread.start()

            output = []
            last_output_time = time.time()
            timed_out = False
            stuck_detected = False
            cmd_start_time = time.time()

            while True:
                try:
                    line = line_queue.get(timeout=5)
                except queue.Empty:
                    now = time.time()
                    if now - job.started_at > _MAX_TIMEOUT:
                        timed_out = True
                        job.append_log(f"\n[timeout] 任务运行超过最大时间 {_MAX_TIMEOUT}s，强制终止\n")
                        break
                    if now - last_output_time > _STUCK_TIMEOUT:
                        stuck_detected = True
                        job.append_log(f"\n[stuck] 已 {_STUCK_TIMEOUT}s 无输出，判定为卡住，强制终止\n")
                        break
                    if job.status == "cancelled":
                        break
                    continue

                if line is None:
                    break

                last_output_time = time.time()
                output.append(line)
                if len(output) > 1000:
                    output = output[-500:]
                # 阶段2：限频识别（熔断只记状态+退避等待，不自动重试已启子进程）
                if _dl is not None and is_rate_limit_error(line):
                    delay = _backoff.next_delay(parse_retry_after_seconds(line))
                    job.append_log(f"\n[ratelimit] 检测到 429/418 限频（第 {_backoff.attempts} 次）"
                                   f"{'，建议等待 ' + str(delay) + 's' if delay is not None else '，已超上限停止新分片'}\n")
                    if _backoff.exhausted:
                        proc.terminate()
                        break
                job.append_log(line)
                job.elapsed = time.time() - job.started_at
                if job.kind == "backtest":
                    parsed = _parse_progress_line(line)
                    if parsed:
                        job.stage = parsed[0]
                        job.percent = max(job.percent, parsed[1])
                if job.status == "cancelled":
                    proc.terminate()
                    break

            if timed_out or stuck_detected:
                try:
                    proc.terminate()
                    proc.wait(timeout=10)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                with job._lock:
                    job._procs.discard(proc)
                    if job._proc is proc:
                        job._proc = None
                error_msg = (
                    f"任务运行超过最大时间 {_MAX_TIMEOUT}s，已强制终止。"
                    if timed_out
                    else f"已 {_STUCK_TIMEOUT}s 无输出，判定为卡住，已强制终止。"
                )
                return {
                    "success": False,
                    "returncode": -1,
                    "stdout": "".join(output),
                    "error": error_msg,
                }

            proc.wait()
            with job._lock:
                job._procs.discard(proc)
                if job._proc is proc:
                    job._proc = None
            job.perf.record_stage("freqtrade_download" if _dl is not None else "freqtrade_run_command",
                                  time.perf_counter() - _cmd_start)
            return {
                "success": proc.returncode == 0 and job.status != "cancelled",
                "returncode": proc.returncode,
                "stdout": "".join(output),
            }

        try:
            result = pipeline_fn(run_command)
            if job.status == "cancelled":
                return
            if not isinstance(result, dict) or not result.get("success", True):
                job.status = "failed"
                job.stage = "回测失败" if job.kind == "backtest" else "下载失败"
                job.error = (
                    result.get("error", "任务未成功")
                    if isinstance(result, dict)
                    else "任务未返回有效结果"
                )
                job.finished_at = time.time()
                return
            job.result = result
            job.status = "success"
            job.stage = "完成"
            job.percent = 100
        except Exception as exc:
            job.status = "failed"
            job.stage = "回测异常" if job.kind == "backtest" else "下载异常"
            job.error = str(exc)
            job.append_log(f"\n[error] {exc}\n")
        finally:
            if _io_slot:
                _release_data_io_slot()
            if _dl_slot:
                release_global_download()
            if _bt_slot:
                _release_backtest_slot()
            for path in job.cleanup_paths:
                try:
                    path.unlink(missing_ok=True)
                except OSError as exc:
                    job.append_log(f"\n[cleanup] {path}: {exc}\n")
            _notify_job_finished(job)
            job.finished_at = time.time()
            job.elapsed = job.finished_at - job.started_at

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    return thread


def get_job_logs(job: BacktestJob, cursor: int = 0) -> dict:
    job.refresh_progress()
    start = max(0, min(cursor - job.log_base, len(job.log_lines)))
    lines = job.log_lines[start:]
    return {
        "cursor": job.log_base + start + len(lines),
        "lines": "".join(lines),
        "done": job.status in ("success", "failed", "cancelled"),
    }