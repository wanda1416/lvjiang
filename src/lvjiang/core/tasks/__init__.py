"""纯 Python 异步任务执行层（零 Qt 依赖）。

统一管理分通道线程池、协作取消令牌、在途去重与应用退出收线；当前主要服务于
``ui.async_ops`` 与主窗口后台任务，预留给 ``runtime`` / ``workflows`` 复用。
"""
from __future__ import annotations

from .cancel import CancelToken, TaskCancelledError
from .executor import (
    LANE_MAX_WORKERS,
    TaskExecutor,
    TaskHandle,
    active_task_count,
    get_executor,
    reset_executors,
    shutdown_all,
    spawn_daemon_thread,
    submit_task,
)

__all__ = [
    "CancelToken",
    "LANE_MAX_WORKERS",
    "TaskCancelledError",
    "TaskExecutor",
    "TaskHandle",
    "active_task_count",
    "get_executor",
    "reset_executors",
    "shutdown_all",
    "spawn_daemon_thread",
    "submit_task",
]
