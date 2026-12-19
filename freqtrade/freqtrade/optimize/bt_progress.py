import logging

from freqtrade.enums import BacktestState

logger = logging.getLogger(__name__)


class BTProgress:
    _action: BacktestState = BacktestState.STARTUP
    _progress: float = 0
    _max_steps: float = 0

    def __init__(self):
        self._last_emitted_pct = -1

    def init_step(self, action: BacktestState, max_steps: float):
        self._action = action
        self._max_steps = max_steps
        self._progress = 0
        self._last_emitted_pct = -1
        self._emit_progress()

    def set_new_value(self, new_value: float):
        self._progress = new_value
        self._emit_progress()

    def increment(self):
        self._progress += 1
        self._emit_progress()

    def _emit_progress(self):
        # 节流输出进度日志（每变化 1% 一行）：CLI stdout 无原生进度条，
        # 后端靠解析 "BT_PROGRESS <action> <ratio>" 驱动前端真实进度条。
        if self._max_steps <= 0:
            return
        pct = int(self.progress * 100)
        if pct != self._last_emitted_pct:
            self._last_emitted_pct = pct
            logger.info(f"BT_PROGRESS {self._action} {self.progress:.4f}")

    @property
    def progress(self):
        """
        Get progress as ratio, capped to be between 0 and 1 (to avoid small calculation errors).
        """
        return max(
            min(round(self._progress / self._max_steps, 5) if self._max_steps > 0 else 0, 1), 0
        )

    @property
    def action(self):
        return str(self._action)
