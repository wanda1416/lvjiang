"""Profile 变更脚本的工作流执行器实现与注册入口。"""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from ..core.profile.triggers import ProfileTriggerEvent, set_trigger_executor


def execute_profile_trigger(
    event: ProfileTriggerEvent,
    users_dir: Path,
    stop_check: Callable[[], bool],
) -> None:
    """解析并执行 Profile 变更关联的工作流脚本。"""
    from .discovery import resolve_workflow_path
    from .engine.builders import ProfileWorkflowEngineBuilder

    path, _ = resolve_workflow_path(event.script)
    if path is None:
        raise FileNotFoundError(f"Profile 变更脚本不存在: workflows/{event.script}")
    runtime = ProfileWorkflowEngineBuilder(
        username=event.username,
        users_dir=users_dir,
        stop_check=stop_check,
    ).build()
    runtime.execute(path, initial_variables=event.variables())


def install_profile_trigger_executor() -> None:
    """向 core.profile.triggers 注册工作流执行器。"""
    set_trigger_executor(execute_profile_trigger)
