"""面向对话框与页面动作的轻量异步任务组件。

把网络/耗时 I/O 移出 Qt 主线程，并集中处理 PyQt6 最容易崩的四类生命周期问题：

1. ``QThread`` 永不设 UI 为 parent，避免关窗销毁时触发 C++ ``abort()``；
2. 模块级强引用集合保活在途线程，直到 ``finished`` 再释放，防止提前 GC；
3. 结果通过独立无 parent 的 ``QObject`` 以 ``QueuedConnection`` 投递回主线程，
   后台线程不持有任何 Qt 控件引用；
4. ``AsyncTaskScope`` 在宿主销毁/关闭时自动置位，结合 ``sip.isdeleted`` 与按 key
   递增的代次号，丢弃关窗后或乱序到达的陈旧回调。
"""

from __future__ import annotations

from typing import Any, Callable, TypeVar

from PyQt6 import sip
from PyQt6.QtCore import QObject, Qt, QThread, pyqtSignal
from PyQt6.QtWidgets import QDialog

T = TypeVar("T")

#: 保活所有在途 worker 与主线程投递器，避免对话框关闭或被 GC 后线程对象提前销毁。
_ACTIVE_WORKERS: set[QThread] = set()
_ACTIVE_DISPATCHERS: set[QObject] = set()


class _TaskWorker(QThread):
    """无 parent 的一次性后台线程：只跑纯 Python 函数，不碰任何 Qt 控件。"""

    completed = pyqtSignal(bool, object)

    def __init__(self, fn: Callable[[], Any]) -> None:
        super().__init__(None)
        self._fn = fn

    def run(self) -> None:
        try:
            result = self._fn()
        except Exception as exc:  # noqa: BLE001 - 业务/网络异常统一交回主线程处理
            self.completed.emit(False, exc)
            return
        self.completed.emit(True, result)


class _MainThreadDispatcher(QObject):
    """在主线程接收 worker 结果并转发给受保护的回调，不挂在对话框名下。"""

    def __init__(self, callback: Callable[[bool, object], None]) -> None:
        super().__init__(None)
        self._callback = callback

    def deliver(self, ok: bool, payload: object) -> None:
        try:
            self._callback(ok, payload)
        finally:
            _ACTIVE_DISPATCHERS.discard(self)
            self.deleteLater()


class AsyncTaskScope:
    """绑定单个窗口/控件的异步任务作用域。

    每个 ``key`` 独立维护代次号：同一 ``key`` 发起新任务时，前一次在途任务的结果
    到达主线程后会被静默丢弃；不同 ``key``（如 ``"list"`` / ``"detail"`` /
    ``"write"``）互不干扰。
    """

    def __init__(self, owner: QObject) -> None:
        self._owner = owner
        self._disposed = False
        self._generations: dict[str, int] = {}
        self._active_counts: dict[str, int] = {}

        owner.destroyed.connect(self._on_owner_destroyed)
        if isinstance(owner, QDialog):
            owner.finished.connect(self._on_dialog_finished)

    def _on_owner_destroyed(self, *_args: object) -> None:
        self.dispose()

    def _on_dialog_finished(self, *_args: object) -> None:
        self.dispose()

    def dispose(self) -> None:
        """标记作用域失效：后续在途结果全部静默忽略，不再触碰 UI。"""
        if self._disposed:
            return
        self._disposed = True
        for key in list(self._generations):
            self._generations[key] += 1

    def is_alive(self) -> bool:
        return not self._disposed and not sip.isdeleted(self._owner)

    def cancel_key(self, key: str) -> None:
        """推进指定 ``key`` 的代次号，忽略该 key 当前在途任务的结果。"""
        self._generations[key] = self._generations.get(key, 0) + 1

    def has_active(self, key: str | None = None) -> bool:
        """是否有在途后台任务。传入 ``key`` 时仅检查该槽位。"""
        if key is not None:
            return self._active_counts.get(key, 0) > 0
        return any(count > 0 for count in self._active_counts.values())

    def run(
        self,
        fn: Callable[[], T],
        *,
        on_success: Callable[[T], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
        on_done: Callable[[], None] | None = None,
        key: str = "default",
    ) -> int:
        """在后台线程执行 ``fn``，并在主线程安全投递结果。返回本次任务代次号。"""
        seq = self._generations.get(key, 0) + 1
        self._generations[key] = seq
        self._active_counts[key] = self._active_counts.get(key, 0) + 1

        worker = _TaskWorker(fn)

        def _handle_result(ok: bool, payload: object) -> None:
            remaining = self._active_counts.get(key, 1) - 1
            if remaining <= 0:
                self._active_counts.pop(key, None)
            else:
                self._active_counts[key] = remaining

            if not self.is_alive():
                return
            if self._generations.get(key) != seq:
                return
            try:
                if ok:
                    if on_success is not None:
                        on_success(payload)  # type: ignore[arg-type]
                else:
                    if on_error is not None:
                        error = (
                            payload
                            if isinstance(payload, Exception)
                            else RuntimeError(str(payload))
                        )
                        on_error(error)
            finally:
                if on_done is not None and self.is_alive():
                    on_done()

        dispatcher = _MainThreadDispatcher(_handle_result)
        _ACTIVE_WORKERS.add(worker)
        _ACTIVE_DISPATCHERS.add(dispatcher)

        def _cleanup_worker() -> None:
            _ACTIVE_WORKERS.discard(worker)
            worker.deleteLater()

        worker.completed.connect(
            dispatcher.deliver, Qt.ConnectionType.QueuedConnection,
        )
        worker.finished.connect(_cleanup_worker)
        worker.start()
        return seq


def active_worker_count() -> int:
    """返回当前进程内由本模块保活的在途后台线程数（便于诊断与测试）。"""
    return len(_ACTIVE_WORKERS)
