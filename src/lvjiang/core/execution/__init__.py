"""执行原语与无 UI 并发拦截层。"""
from __future__ import annotations

from .gate import (
    ExecutionGate,
    ExecutionRequest,
    GateDecision,
    GateDenial,
    GateLease,
    resolve_target_lock_key,
    windows_target_lock_key,
)
from .single_task import (
    SingleTaskExecutor,
    build_device_engine,
    finish_history_safely,
    instantiate_class_workflow,
    normalize_script_failure,
    resolve_effective_params,
    resolve_window_offset,
    save_task_result,
    to_serializable,
)

__all__ = [
    "ExecutionGate",
    "ExecutionRequest",
    "GateDecision",
    "GateDenial",
    "GateLease",
    "SingleTaskExecutor",
    "build_device_engine",
    "finish_history_safely",
    "instantiate_class_workflow",
    "normalize_script_failure",
    "resolve_effective_params",
    "resolve_target_lock_key",
    "resolve_window_offset",
    "save_task_result",
    "to_serializable",
    "windows_target_lock_key",
]
