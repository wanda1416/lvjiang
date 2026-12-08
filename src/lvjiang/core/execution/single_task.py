"""无 UI 依赖的单任务执行原语。"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from loguru import logger

from ...workflows.result_protocol import return_failure_message
from ..config.wf_configs import TRANSIENT_ID_PREFIX, get_wf_config
from ..fs_util import task_result_path
from ..json_files import formatted_json
from ..task_params import merge_task_params, resolve_task_params

_UNSET = object()


def resolve_window_offset(
    target_kind: str,
    target_window: dict[str, Any] | None,
    input_ctrl: Any = None,
) -> tuple[int, int]:
    """根据目标类型返回 ``(window_left, window_top)`` 并为 Windows 输入绑定 ``target_hwnd``。"""
    if target_kind == "adb":
        return 0, 0
    if target_window is None:
        raise ValueError("Windows 目标缺少窗口信息")
    if input_ctrl is not None and target_window.get("hwnd") is not None:
        input_ctrl.target_hwnd = target_window["hwnd"]
    return int(target_window["left"]), int(target_window["top"])


def build_device_engine(
    *,
    capture: Any,
    ocr: Any,
    input_ctrl: Any,
    layout: Any,
    run_env: str = "windows",
    input_sim: Any = None,
    delay_params: Any = None,
    android_apps: Any = None,
    android_device: Any = None,
    window_left: int = 0,
    window_top: int = 0,
    stop_check: Callable[[], bool] | None = None,
    pause_event: Any = None,
    unattended: bool = False,
) -> Any:
    """统一组装 ``DeviceWorkflowEngineBuilder`` 并构建 ``WorkflowEngine``。"""
    from ...workflows.engine import DeviceWorkflowEngineBuilder

    return DeviceWorkflowEngineBuilder(
        capture=capture,
        ocr=ocr,
        input_ctrl=input_ctrl,
        layout=layout,
        input_sim=input_sim,
        delay_params=delay_params,
        android_apps=android_apps,
        android_device=android_device,
        run_env=run_env,
        window_left=window_left,
        window_top=window_top,
        stop_check=stop_check,
        pause_event=pause_event,
        unattended=unattended,
    ).build()


def instantiate_class_workflow(
    class_name: str,
    *,
    capture: Any,
    ocr: Any,
    input_ctrl: Any,
    layout: Any,
    input_sim: Any = None,
    delay_params: Any = None,
    window_left: int = 0,
    window_top: int = 0,
    stop_check: Callable[[], bool] | None = None,
    pause_event: Any = None,
) -> Any:
    """按注册名称加载并实例化 Python class 工作流。"""
    from ...workflows.implementations import get_workflow_class

    wf_class = get_workflow_class(class_name)
    if wf_class is None:
        raise LookupError(f"未注册的工作流实现: {class_name}")
    return wf_class(
        capture=capture,
        ocr=ocr,
        input_ctrl=input_ctrl,
        layout=layout,
        input_sim=input_sim,
        delay_params=delay_params,
        window_left=window_left,
        window_top=window_top,
        stop_check=stop_check,
        pause_event=pause_event,
    )


def resolve_effective_params(
    workflow_id: str,
    username: str,
    parameter_defs: list[dict],
    *,
    scope: str = "daily",
    users_dir: Path | None = None,
    temporary: bool = False,
    saved_params: dict[str, Any] | None = None,
    shared_config: dict[str, Any] | None = None,
    user_override: dict[str, Any] | None | object = _UNSET,
    overrides: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str]:
    """统一收敛执行期参数合并（默认值 → 全局共享 → 用户独立 → 临时覆写）。"""
    is_temp = temporary or workflow_id.startswith(TRANSIENT_ID_PREFIX)
    if scope == "daily":
        if is_temp:
            params, source = merge_task_params(
                parameter_defs,
                deepcopy(saved_params or {}),
                None,
            )
        elif shared_config is not None or user_override is not _UNSET:
            shared = shared_config if shared_config is not None else get_wf_config(workflow_id)
            override = None if user_override is _UNSET else user_override
            params, source = merge_task_params(parameter_defs, shared, override)  # type: ignore[arg-type]
        else:
            params, source = resolve_task_params(
                workflow_id, username, parameter_defs, users_dir,
            )
    else:
        source = "global"
        if shared_config is not None:
            params = deepcopy(shared_config)
        else:
            params = get_wf_config(workflow_id) or {}
    if overrides:
        params.update(deepcopy(overrides))
    return params, source


def to_serializable(obj: Any) -> Any:
    """递归将包含 ``to_dict()`` 的结果转换为可 JSON 序列化的结构。"""
    if isinstance(obj, list):
        return [to_serializable(item) for item in obj]
    if isinstance(obj, dict):
        return {k: to_serializable(v) for k, v in obj.items()}
    if hasattr(obj, "to_dict"):
        return obj.to_dict()
    return obj


def save_task_result(
    username: str,
    flow_id: str,
    result: Any,
    *,
    started_at: datetime | None = None,
    task_run_id: str = "",
    interrupted: bool = False,
) -> Path | None:
    """将工作流结果以标准 UTF-8 JSON 写入 ``logs/output/``。"""
    if not isinstance(result, (dict, list)):
        return None
    serializable = to_serializable(result)
    save_path = task_result_path(
        username or "default",
        flow_id,
        started_at or datetime.now(),
        task_run_id=task_run_id,
        interrupted=interrupted,
    )
    save_path.parent.mkdir(parents=True, exist_ok=True)
    save_path.write_text(
        formatted_json(serializable),
        encoding="utf-8",
        newline="\n",
    )
    return save_path


def finish_history_safely(
    run_handle: Any,
    *,
    context: str = "任务",
    **kwargs: Any,
) -> None:
    """安全结束历史记录；历史库写入异常不拖垮主执行流程。"""
    if run_handle is None:
        return
    try:
        run_handle.finish(**kwargs)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"{context}历史收尾失败，继续退出: {exc}")


def normalize_script_failure(
    result: Any,
    return_value: Any,
    *,
    stopped: bool = False,
) -> tuple[Any, str | None]:
    """按 ``workflows/result_protocol.py`` 与 ``result['error']`` 归一化单脚本业务失败。"""
    if not stopped:
        failure = return_failure_message(return_value)
        if failure is not None and not (isinstance(result, dict) and result.get("error")):
            if isinstance(result, dict):
                result = {**result, "error": failure}
            else:
                result = {"error": failure, "result": result}
    if isinstance(result, dict) and result.get("error"):
        return result, str(result["error"])
    return result, None


class SingleTaskExecutor:
    """单脚本同步执行原语门面（供日常、批量、控制面与后续跨端复用）。"""

    resolve_window_offset = staticmethod(resolve_window_offset)
    build_engine = staticmethod(build_device_engine)
    instantiate_workflow = staticmethod(instantiate_class_workflow)
    resolve_params = staticmethod(resolve_effective_params)
    to_serializable = staticmethod(to_serializable)
    save_result = staticmethod(save_task_result)
    finish_history = staticmethod(finish_history_safely)
    normalize_failure = staticmethod(normalize_script_failure)

    def execute(
        self,
        engine: Any,
        *,
        wf_instance: Any = None,
        wf_path: Path | None = None,
        initial_variables: dict[str, Any] | None = None,
        stopped: bool = False,
    ) -> tuple[Any, str | None]:
        """在给定 ``WorkflowEngine`` 上执行类工作流或 DSL 脚本并归一化失败。"""
        target = wf_instance if wf_instance is not None else wf_path
        if target is None:
            raise ValueError("必须提供 wf_instance 或 wf_path")
        result = engine.execute(target, initial_variables=initial_variables or {})
        return normalize_script_failure(
            result,
            getattr(engine, "return_value", None),
            stopped=stopped,
        )
