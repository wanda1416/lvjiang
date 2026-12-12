"""面向 Qt 窗口与对话框的异步任务桥接层（基于 ``lvjiang.core.tasks``）。

把后台执行委托给 ``core.tasks`` 的分通道线程池，本模块只负责 Qt 侧四项防崩护栏：

1. 不挂任何 UI 为后台对象 parent，且不再每次点击都新建/销毁 OS ``QThread``；
2. 独立无 parent 的 ``_MainThreadDispatcher(QObject)`` 通过 ``QueuedConnection``
   把线程池结果安全投递回 Qt 主线程，并由模块级强引用集合保活直到投递完成；
3. ``AsyncTaskScope`` 自动挂接宿主的 ``destroyed`` 与 ``QDialog.finished``，
   关窗时自动置位并触发协作取消（``CancelToken``），结合 ``sip.isdeleted``
   防止关窗后访问已删 C++ 控件；
4. 按 ``key`` 递增代次号，同一槽位发起新请求时自动取消前次令牌并丢弃乱序晚到的旧响应。
"""
from __future__ import annotations

import itertools
from typing import Callable, TypeVar

from loguru import logger
from PyQt6 import sip
from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtWidgets import QDialog

from ...core.tasks import (
    CancelToken,
    TaskCancelledError,
    TaskHandle,
    active_task_count,
    shutdown_all,
    submit_task,
)

T = TypeVar("T")

#: 保活尚未完成主线程投递的转发器，防止在后台完成前被 GC。
_ACTIVE_DISPATCHERS: set[QObject] = set()
#: 为每个 AsyncTaskScope 分配进程内唯一编号，避免跨作用域共享 dedup_key 互相取消。
_SCOPE_IDS = itertools.count(1)


class _MainThreadDispatcher(QObject):
    """在主线程构造、无 parent 的跨线程结果转发器。

    工作线程只 ``emit`` 信号，Qt 事件循环以 ``QueuedConnection`` 在主线程调用
    ``_deliver``，随后立刻释放强引用并 ``deleteLater()``。
    """

    _arrived = pyqtSignal(bool, object)
    _progressed = pyqtSignal(object)

    def __init__(
        self,
        callback: Callable[[bool, object], None],
        progress_callback: Callable[[object], None] | None = None,
    ) -> None:
        super().__init__(None)
        self._callback = callback
        self._progress_callback = progress_callback
        self._arrived.connect(
            self._deliver, Qt.ConnectionType.QueuedConnection,  # type: ignore[call-arg]
        )
        if progress_callback is not None:
            self._progressed.connect(
                self._deliver_progress,
                Qt.ConnectionType.QueuedConnection,  # type: ignore[call-arg]
            )

    def post(self, ok: bool, payload: object) -> None:
        """从任意工作线程安全投递结果到 Qt 主线程。"""
        if sip.isdeleted(self):
            return
        self._arrived.emit(ok, payload)

    def post_progress(self, payload: object) -> None:
        """从工作线程安全投递中间进度到 Qt 主线程。"""
        if self._progress_callback is None or sip.isdeleted(self):
            return
        self._progressed.emit(payload)

    def _deliver_progress(self, payload: object) -> None:
        if self._progress_callback is not None:
            self._progress_callback(payload)

    def _deliver(self, ok: bool, payload: object) -> None:
        try:
            self._callback(ok, payload)
        finally:
            _ACTIVE_DISPATCHERS.discard(self)
            self.deleteLater()


class AsyncTaskScope:
    """绑定单个窗口/控件的异步任务作用域。

    每个 ``key`` 独立维护代次号与在途句柄：同一 ``key`` 发起新任务时，前一次
    在途任务会收到协作取消信号，且结果到达主线程后被静默丢弃；不同 ``key``
    （如 ``"list"`` / ``"detail"`` / ``"write"``）互不干扰。
    """

    def __init__(self, owner: QObject) -> None:
        self._owner = owner
        self._scope_id = f"scope:{next(_SCOPE_IDS)}"
        self._disposed = False
        self._generations: dict[str, int] = {}
        self._active_counts: dict[str, int] = {}
        self._handles: dict[str, set[TaskHandle[object]]] = {}

        owner.destroyed.connect(self._on_owner_destroyed)
        if isinstance(owner, QDialog):
            owner.finished.connect(self._on_dialog_finished)

    def _on_owner_destroyed(self, *_args: object) -> None:
        self.dispose()

    def _on_dialog_finished(self, *_args: object) -> None:
        self.dispose()

    def dispose(self) -> None:
        """标记作用域失效并协作取消所有在途任务；后续到达的结果全部静默忽略。"""
        if self._disposed:
            return
        self._disposed = True
        for key in list(self._generations):
            self._generations[key] += 1
        for handles in self._handles.values():
            for handle in list(handles):
                handle.cancel()
        self._handles.clear()

    def is_alive(self) -> bool:
        return not self._disposed and not sip.isdeleted(self._owner)

    def cancel_key(self, key: str) -> None:
        """推进指定 ``key`` 的代次号并协作取消该槽位在途任务。"""
        self._generations[key] = self._generations.get(key, 0) + 1
        for handle in list(self._handles.get(key, ())):
            handle.cancel()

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
        lane: str = "network",
        dedup_key: str | None = None,
    ) -> int:
        """在后台通道执行 ``fn``，并在主线程安全投递结果。返回本次任务代次号。"""
        return self._submit(
            lambda _token, _report: fn(),
            on_progress=None,
            on_success=on_success,
            on_error=on_error,
            on_done=on_done,
            key=key,
            lane=lane,
            dedup_key=dedup_key,
        )

    def run_cancellable(
        self,
        fn: Callable[[CancelToken], T],
        *,
        on_success: Callable[[T], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
        on_done: Callable[[], None] | None = None,
        key: str = "default",
        lane: str = "network",
        dedup_key: str | None = None,
    ) -> int:
        """同 :meth:`run`，但把 :class:`CancelToken` 传给 ``fn`` 以便长任务中途退出。"""
        return self._submit(
            lambda token, _report: fn(token),
            on_progress=None,
            on_success=on_success,
            on_error=on_error,
            on_done=on_done,
            key=key,
            lane=lane,
            dedup_key=dedup_key,
        )

    def run_progress(
        self,
        fn: Callable[[CancelToken, Callable[[object], None]], T],
        *,
        on_progress: Callable[[object], None] | None = None,
        on_success: Callable[[T], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
        on_done: Callable[[], None] | None = None,
        key: str = "default",
        lane: str = "network",
        dedup_key: str | None = None,
    ) -> int:
        """同 :meth:`run_cancellable`，额外注入 ``report(payload)`` 将进度安全推回主线程。"""
        return self._submit(
            fn,
            on_progress=on_progress,
            on_success=on_success,
            on_error=on_error,
            on_done=on_done,
            key=key,
            lane=lane,
            dedup_key=dedup_key,
        )

    def _submit(
        self,
        fn: Callable[[CancelToken, Callable[[object], None]], T],
        *,
        on_progress: Callable[[object], None] | None,
        on_success: Callable[[T], None] | None,
        on_error: Callable[[Exception], None] | None,
        on_done: Callable[[], None] | None,
        key: str,
        lane: str,
        dedup_key: str | None,
    ) -> int:
        # 同一 key 发起新请求时，先协作取消旧在途任务（去重复用时不取消）
        if dedup_key is None:
            for old in list(self._handles.get(key, ())):
                old.cancel()

        seq = self._generations.get(key, 0) + 1
        self._generations[key] = seq
        self._active_counts[key] = self._active_counts.get(key, 0) + 1

        token = CancelToken()
        handle_box: list[TaskHandle[T]] = []

        def _handle_result(ok: bool, payload: object) -> None:
            remaining = self._active_counts.get(key, 1) - 1
            if remaining <= 0:
                self._active_counts.pop(key, None)
            else:
                self._active_counts[key] = remaining

            if handle_box:
                bucket = self._handles.get(key)
                if bucket is not None:
                    bucket.discard(handle_box[0])  # type: ignore[arg-type]
                    if not bucket:
                        self._handles.pop(key, None)

            if not self.is_alive():
                return
            if self._generations.get(key) != seq:
                return
            try:
                if not ok and isinstance(payload, TaskCancelledError):
                    return
                if ok:
                    if on_success is not None:
                        on_success(payload)  # type: ignore[arg-type]
                else:
                    error = (
                        payload
                        if isinstance(payload, Exception)
                        else RuntimeError(str(payload))
                    )
                    if on_error is not None:
                        on_error(error)
                    else:
                        logger.opt(exception=error).warning(
                            "[async_ops] 后台任务失败（未注册 on_error）key={} lane={}: {}",
                            key,
                            lane,
                            error,
                        )
            finally:
                if on_done is not None and self.is_alive():
                    on_done()

        def _handle_progress(payload: object) -> None:
            if on_progress is None or not self.is_alive():
                return
            if self._generations.get(key) != seq:
                return
            on_progress(payload)

        dispatcher = _MainThreadDispatcher(
            _handle_result,
            _handle_progress if on_progress is not None else None,
        )
        _ACTIVE_DISPATCHERS.add(dispatcher)

        scoped_dedup_key = (
            f"{self._scope_id}:{dedup_key}" if dedup_key is not None else None
        )
        try:
            handle = submit_task(
                lambda: fn(token, dispatcher.post_progress),
                lane=lane,
                dedup_key=scoped_dedup_key,
                cancel_token=token,
            )
        except Exception:
            remaining = self._active_counts.get(key, 1) - 1
            if remaining <= 0:
                self._active_counts.pop(key, None)
            else:
                self._active_counts[key] = remaining
            _ACTIVE_DISPATCHERS.discard(dispatcher)
            raise
        handle_box.append(handle)
        self._handles.setdefault(key, set()).add(handle)  # type: ignore[arg-type]
        handle.add_done_callback(dispatcher.post)
        return seq


def active_worker_count(lane: str | None = None) -> int:
    """返回当前进程内由异步层托管的在途任务数（便于诊断与测试）。"""
    return active_task_count(lane)


def shutdown_ui_async(*, wait: bool = False) -> None:
    """应用退出时统一收线：取消并关闭所有后台通道。"""
    shutdown_all(wait=wait)
