"""任务启动参数解析：元数据默认值、共享配置与用户独立覆盖。"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

from ..core.config.wf_configs import get_wf_config
from ..core.users.document import get_user_workflow_params


def parameters_for_env(
    parameter_defs: list[dict], run_env: str,
) -> list[dict]:
    """返回当前环境应展示的参数定义。

    参数未声明 ``env``（或声明空列表）时对全部环境可见；声明后只在列表
    包含当前环境时可见。此筛选只约束 UI 展示，不裁剪运行时参数快照。
    """
    return [
        item for item in parameter_defs
        if isinstance(item, dict)
        and (not item.get("env") or run_env in item["env"])
    ]


def parameters_for_values(
    parameter_defs: list[dict], values: dict[str, Any],
) -> list[dict]:
    """返回当前取值下应当展示的参数定义（按 ``require`` 依赖筛选）。

    与 :func:`parameters_for_env` 同一条边界：只约束 UI 展示，不裁剪运行时参数
    快照。条件不满足的参数照旧出现在 :func:`merge_task_params` 的结果里，wf 引用
    它不会报未定义；该值此时无意义，由 wf 自己保证不使用。
    """
    from ..workflows.param_require import visible_parameter_names

    visible = visible_parameter_names(parameter_defs, values)
    return [
        item for item in parameter_defs
        if isinstance(item, dict) and str(item.get("name", "")) in visible
    ]


def parameter_defaults(parameter_defs: list[dict]) -> dict[str, Any]:
    return {
        str(item["name"]): deepcopy(item.get("default"))
        for item in parameter_defs
        if isinstance(item, dict) and item.get("name") and "default" in item
    }


def _declared(values: dict[str, Any], parameter_defs: list[dict]) -> dict[str, Any]:
    names = {
        str(item["name"])
        for item in parameter_defs
        if isinstance(item, dict) and item.get("name")
    }
    return {key: deepcopy(value) for key, value in values.items() if key in names}


def resolve_task_params(
    workflow_id: str,
    username: str,
    parameter_defs: list[dict],
    users_dir: Path | None = None,
) -> tuple[dict[str, Any], str]:
    """返回最终启动变量及来源（global/user）。"""
    override = (
        get_user_workflow_params(username, workflow_id, users_dir) if username else None
    )
    return merge_task_params(parameter_defs, get_wf_config(workflow_id), override)


def normalize_parameter_value(definition: dict, value: Any) -> Any:
    """把旧快照里的标量参数值归一成当前定义要求的容器形态。

    ``list`` 参数最早只有一个旧值（例如属性单元选人的 ``profile_key`` 是单个
    字符串），升级后同一参数改声明成列表；不抛错、不丢值，按单元素列表读入。
    """
    if str(definition.get("type") or "select") != "list":
        return value
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, tuple):
        return list(value)
    return value


def normalize_parameter_values(
    parameter_defs: list[dict], values: dict[str, Any],
) -> dict[str, Any]:
    """按参数定义逐个归一化容器类型，不新增/删除键。"""
    normalized = dict(values)
    for item in parameter_defs:
        if not isinstance(item, dict) or not item.get("name"):
            continue
        name = str(item["name"])
        if name in normalized:
            normalized[name] = normalize_parameter_value(item, normalized[name])
    return normalized


def merge_task_params(
    parameter_defs: list[dict],
    shared_config: dict[str, Any],
    user_override: dict[str, Any] | None,
) -> tuple[dict[str, Any], str]:
    """用调用方提供的启动快照合成最终参数。"""
    shared = _declared(shared_config, parameter_defs)
    effective = {**parameter_defaults(parameter_defs), **shared}
    if user_override is None:
        effective = normalize_parameter_values(parameter_defs, effective)
        return effective, "global"
    effective.update(_declared(user_override, parameter_defs))
    effective = normalize_parameter_values(parameter_defs, effective)
    return effective, "user"
