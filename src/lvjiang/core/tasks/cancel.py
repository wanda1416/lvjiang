"""纯 Python 协作取消原语（零 Qt 依赖）。"""
from __future__ import annotations

import threading


class TaskCancelledError(RuntimeError):
    """后台任务被协作取消时抛出，供调用方与 UI 桥接层静默识别。"""


class CancelToken:
    """线程安全的协作取消令牌。

    可由任意线程调用 :meth:`cancel`，后台任务通过 :attr:`is_cancelled`、
    :meth:`raise_if_cancelled` 或 :meth:`wait` 感知取消请求。
    """

    __slots__ = ("_event",)

    def __init__(self) -> None:
        self._event = threading.Event()

    def cancel(self) -> None:
        self._event.set()

    @property
    def is_cancelled(self) -> bool:
        return self._event.is_set()

    def raise_if_cancelled(self) -> None:
        if self._event.is_set():
            raise TaskCancelledError("task cancelled")

    def wait(self, timeout: float | None = None) -> bool:
        """等待取消信号，返回是否在超时前被取消。"""
        return self._event.wait(timeout)
