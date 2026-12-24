"""后台任务：代次、取消、进度，一份实现供备战方案面板与分析对话框共用。

语义统一为：
- 每次 ``start`` 递增代次，旧任务的回调一律丢弃（对话框关闭、用户/方案切换、
  重新计算都不会让过期结果冒出来）；
- ``cancel`` 之后不再发 ``finished``——**不覆盖上一次完成的结果**，只发
  ``cancelled`` 让界面复位；
- 失败统一走 ``failed(message)``；
- 进度是线程共享的三个计数（evaluated / total / message），由主线程定时轮询后
  以 ``progress`` 信号发出，后台线程不碰任何 Qt 控件；轮询间隔同时是进度节流，
  避免高频计算为每次计数更新向主线程投递一次队列事件。

执行委托给宿主 ``ui.async_ops.AsyncTaskScope``（底层 ``core.tasks`` 通道池），
默认走 ``compute`` 通道，避免 CPU 密集计算占用网络通道；窗口/对话框销毁时由
作用域自动取消在途任务，并带有 ``sip.isdeleted`` 防护。
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from lvjiang.ui.async_ops import AsyncTaskScope, CancelToken


@dataclass
class JobProgress:
    """线程共享的进度计数；GIL 保证单个赋值原子。"""

    evaluated: int = 0
    total: int = 0
    message: str = ""


@dataclass(frozen=True)
class JobContext:
    """交给后台函数的上下文：是否已取消、进度计数。"""

    is_cancelled: Callable[[], bool]
    progress: JobProgress = field(default_factory=JobProgress)


JobFn = Callable[[JobContext], Any]


class JobController(QObject):
    """一个界面区域的后台任务控制器：同一时间只认最新一次 start。"""

    finished = pyqtSignal(object)          # result
    failed = pyqtSignal(str)               # error message
    cancelled = pyqtSignal()
    progress = pyqtSignal(int, int, str)   # evaluated, total, message

    def __init__(self, parent: QObject | None = None, *,
                 poll_interval_ms: int = 0, lane: str = "compute") -> None:
        super().__init__(parent)
        owner = parent if isinstance(parent, QObject) else self
        self._scope = AsyncTaskScope(owner)
        self._key = "job"
        self._lane = lane
        self._generation = 0
        self._cancelled = False
        self._running = False
        self._progress: JobProgress | None = None
        self._timer: QTimer | None = None
        if poll_interval_ms > 0:
            self._timer = QTimer(self)
            self._timer.setInterval(poll_interval_ms)
            self._timer.timeout.connect(self._poll)

    # ── 状态 ──

    @property
    def running(self) -> bool:
        return self._running

    @property
    def generation(self) -> int:
        return self._generation

    # ── 控制 ──

    def start(self, fn: JobFn) -> int:
        """启动新任务并返回其代次；之前的任务即使跑完也不会再回调。"""
        self._generation += 1
        generation = self._generation
        self._cancelled = False
        self._running = True
        progress = JobProgress()
        self._progress = progress

        def run(token: CancelToken):
            context = JobContext(
                is_cancelled=(
                    lambda: token.is_cancelled
                    or self._cancelled
                    or generation != self._generation
                ),
                progress=progress,
            )
            return fn(context)

        self._scope.run_cancellable(
            run,
            key=self._key,
            lane=self._lane,
            on_success=lambda result: self._on_job_finished(generation, result, None),
            on_error=lambda error: self._on_job_finished(generation, None, error),
        )
        if self._timer is not None:
            self._timer.start()
        return generation

    def cancel(self) -> None:
        if not self._running:
            return
        self._cancelled = True
        self._running = False
        self._scope.cancel_key(self._key)
        if self._timer is not None:
            self._timer.stop()
        self.cancelled.emit()

    def invalidate(self) -> None:
        """静默作废在途任务（用户/方案切换）：不发 cancelled。"""
        self._generation += 1
        self._running = False
        self._scope.cancel_key(self._key)
        if self._timer is not None:
            self._timer.stop()

    # ── 回调 ──

    def _poll(self) -> None:
        if self._progress is None or not self._running:
            return
        p = self._progress
        self.progress.emit(p.evaluated, p.total, p.message)

    def _on_job_finished(self, generation: int, result, error) -> None:
        if generation != self._generation or self._cancelled:
            return
        self._running = False
        if self._timer is not None:
            self._timer.stop()
            self._poll_final()
        if error is not None:
            self.failed.emit(str(error))
            return
        self.finished.emit(result)

    def _poll_final(self) -> None:
        if self._progress is not None:
            p = self._progress
            self.progress.emit(p.evaluated, p.total, p.message)
