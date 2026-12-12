"""无 UI 依赖的单任务执行原语。"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from loguru import logger

from ...core.config.wf_configs import TRANSIENT_ID_PREFIX, get_wf_config
from ...core.fs_util import task_result_path
from ...core.json_files import formatted_json
from ...workflows.result_protocol import return_failure_message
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
    soft_stop_check: Callable[[], bool] | None = None,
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
        soft_stop_check=soft_stop_check,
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


@dataclass(frozen=True)
class ItemLifecycleSpec:
    """单任务运行实例内嵌的条目生命周期计划（prepare_item → 主任务 → finish_item）。"""

    prepare_wf: str = ""
    finish_wf: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    require_prepare: bool = False


@dataclass
class ItemLifecycleOutcome:
    """单任务 + 条目生命周期的联合执行结果（业务主结果与收尾结果分离）。"""

    main_result: Any = None
    main_return_value: Any = None
    main_exception: Exception | None = None
    entered_task: bool = False
    skipped: bool = False
    failed_stage: str = ""  # "" | "prepare" | "task"
    cleanup_ran: bool = False
    cleanup_ok: bool = True
    cleanup_error: str = ""


def _build_lifecycle_variables(
    phase_key: str,
    username: str,
    raw_params: dict[str, Any],
    *,
    item_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    phase_vars = raw_params.get(phase_key)
    extra = (
        dict(phase_vars)
        if isinstance(phase_vars, dict)
        else {k: v for k, v in raw_params.items() if not isinstance(v, dict)}
    )
    return {
        "username": username,
        "batch_phase": phase_key,
        "batch_users": [username],
        "batch_index": 0,
        "batch_round": 0,
        "batch_rounds": 1,
        "batch_state": {},
        "batch_item_result": item_summary or {},
        **extra,
    }


def _execute_lifecycle_phase(
    engine: Any,
    phase_key: str,
    wf_rel: str,
    username: str,
    raw_params: dict[str, Any],
    *,
    stop_check: Callable[[], bool],
    item_summary: dict[str, Any] | None = None,
) -> tuple[str, str]:
    from ...workflows.discovery import resolve_workflow_path
    from ...workflows.result_protocol import (
        RESULT_FAILED,
        RESULT_SKIPPED,
        RESULT_SUCCESS,
        parse_workflow_return,
    )

    wf_path, _ = resolve_workflow_path(wf_rel, "")
    if wf_path is None:
        return RESULT_FAILED, f"工作流不存在: {wf_rel}"
    variables = _build_lifecycle_variables(
        phase_key, username, raw_params, item_summary=item_summary,
    )
    engine.return_value = None
    engine.execute(wf_path, initial_variables=variables)
    if stop_check():
        return "interrupted", "已中止"
    parsed = parse_workflow_return(getattr(engine, "return_value", None))
    if parsed.status == RESULT_FAILED:
        return RESULT_FAILED, parsed.message or "阶段返回失败"
    if parsed.status == RESULT_SKIPPED:
        return RESULT_SKIPPED, parsed.message
    return RESULT_SUCCESS, ""


def run_item_with_lifecycle(
    engine: Any,
    run_main: Callable[[], Any],
    *,
    username: str,
    lifecycle: ItemLifecycleSpec | None,
    stop_check: Callable[[], bool],
) -> ItemLifecycleOutcome:
    """在同一个运行实例与引擎内串行执行 prepare_item → 主任务 → finish_item。"""
    from ...workflows.result_protocol import RESULT_FAILED, RESULT_SKIPPED

    outcome = ItemLifecycleOutcome()
    if lifecycle is not None and lifecycle.require_prepare:
        if not lifecycle.prepare_wf:
            outcome.failed_stage = "prepare"
            outcome.main_result = {"error": "用户准备失败: 未配置条目准备工作流"}
            return outcome
        try:
            prep_status, prep_msg = _execute_lifecycle_phase(
                engine, "prepare_item", lifecycle.prepare_wf, username,
                lifecycle.params, stop_check=stop_check,
            )
        except Exception as exc:  # noqa: BLE001
            outcome.failed_stage = "prepare"
            outcome.main_result = {"error": f"条目准备异常: {exc}"}
            return outcome
        if stop_check() or prep_status == "interrupted":
            return outcome
        if prep_status == RESULT_SKIPPED:
            outcome.skipped = True
            outcome.main_result = {"status": RESULT_SKIPPED, "message": prep_msg}
            outcome.main_return_value = {"status": RESULT_SKIPPED, "message": prep_msg}
            engine.return_value = outcome.main_return_value
            return outcome
        if prep_status == RESULT_FAILED:
            outcome.failed_stage = "prepare"
            outcome.main_result = {"error": f"条目准备失败: {prep_msg}"}
            return outcome

    outcome.entered_task = True
    engine.return_value = None
    try:
        outcome.main_result = run_main()
        outcome.main_return_value = getattr(engine, "return_value", None)
    except Exception as exc:  # noqa: BLE001
        outcome.main_exception = exc
        outcome.failed_stage = "task"
    else:
        _, failure = normalize_script_failure(
            outcome.main_result,
            outcome.main_return_value,
            stopped=stop_check(),
        )
        if failure is not None:
            outcome.failed_stage = "task"

    main_status = (
        "interrupted" if stop_check()
        else "failed" if outcome.failed_stage == "task"
        else "completed"
    )

    if lifecycle is not None and lifecycle.finish_wf and not stop_check():
        outcome.cleanup_ran = True
        try:
            fin_status, fin_msg = _execute_lifecycle_phase(
                engine, "finish_item", lifecycle.finish_wf, username,
                lifecycle.params, stop_check=stop_check,
                item_summary={"status": main_status},
            )
            outcome.cleanup_ok = fin_status != RESULT_FAILED
            outcome.cleanup_error = "" if outcome.cleanup_ok else fin_msg
        except Exception as exc:  # noqa: BLE001
            outcome.cleanup_ok = False
            outcome.cleanup_error = str(exc)
        finally:
            engine.return_value = outcome.main_return_value

    return outcome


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
