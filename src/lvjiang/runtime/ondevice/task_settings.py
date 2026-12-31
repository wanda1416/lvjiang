"""手机任务配置桥：编辑用户显式指定，写入与启动/同步互斥。"""
from __future__ import annotations

import hashlib
import importlib
import json
from typing import Any

from ...core.config.wf_configs import get_wf_config, update_wf_config
from ...core.users.document import (
    delete_user_workflow_params,
    get_user_workflow_params,
    set_user_workflow_params,
)
from ..task_params import (
    merge_task_params,
    parameters_for_env,
    parameters_for_values,
    resolve_task_params,
)
from . import task_runner
from .offline import configuration_status, sync_status


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _tasks() -> list[dict]:
    from ...workflows.discovery import list_exposed_scripts
    from .plugins import ensure_loaded
    ensure_loaded()
    if not configuration_status().get("ready"):
        raise ValueError("预置配置未就绪，请重新打开或更新应用")
    return list_exposed_scripts("android", device_entry=True)


def _adapter(task: dict):
    if not task.get("class"):
        return None
    from ...workflows import implementations
    cls = implementations.get_workflow_class(task["class"])
    module = getattr(cls, "DEVICE_SETTINGS_MODULE", "")
    return importlib.import_module(module) if module else None


def _task(task_id: str) -> dict:
    for task in _tasks():
        if task["id"] == task_id:
            return task
    raise ValueError("任务已不可用，请重新加载设置列表")


def _user(username: str) -> None:
    if username not in task_runner.local_user_names():
        raise ValueError("用户资料不可用，请在用户管理中检查")


def _normalize_android_values(definitions: list[dict], values: dict) -> dict:
    from ...workflows.builtins._coerce import to_bool
    for definition in parameters_for_env(definitions, "android"):
        name = definition["name"]
        kind = definition.get("type", "select")
        if kind == "bool":
            values[name] = to_bool(values.get(name))
        elif kind == "checkgroup":
            saved = values.get(name)
            saved = saved if isinstance(saved, dict) else {}
            values[name] = {option if isinstance(option, str) else option["value"]: bool(
                saved.get(option if isinstance(option, str) else option["value"], True)
            ) for option in definition.get("options", [])}
    return values


def _view(username: str, task_id: str) -> dict:
    _user(username)
    task = _task(task_id)
    adapter = _adapter(task)
    if adapter:
        view = adapter.get_settings(username)
        values = view["values"]
        source = "user"
    else:
        definitions = task.get("parameters", [])
        values, source = resolve_task_params(task_id, username, definitions)
        values = _normalize_android_values(definitions, values)
        view = {"kind": "parameters", "definitions": parameters_for_env(definitions, "android"),
                "values": values}
    # 同步、元数据、共享配置和该任务的用户覆盖都属于编辑基线。
    token = hashlib.sha256(_json({"sync": sync_status(), "view": view,
                                  "override": get_user_workflow_params(username, task_id)}).encode()).hexdigest()
    return {**view, "ok": True, "username": username, "task_id": task_id,
            "name": task.get("name", task_id), "note": task.get("note", ""), "source": source, "token": token,
            "dedicated": bool(adapter), "readonly": task_runner.is_running()}


def _global_view(task_id: str) -> dict:
    """全部用户共享参数：默认值叠加 workflow.json，不涉及任何用户覆盖。"""
    task = _task(task_id)
    if _adapter(task):
        raise ValueError("该任务使用用户专属配置，不能设置全部用户参数")
    definitions = task.get("parameters", [])
    shared = get_wf_config(task_id)
    values, _ = merge_task_params(definitions, shared, None)
    values = _normalize_android_values(definitions, values)
    view = {"kind": "parameters", "definitions": parameters_for_env(definitions, "android"),
            "values": values}
    token = hashlib.sha256(_json({"sync": sync_status(), "view": view,
                                  "global": shared}).encode()).hexdigest()
    return {**view, "ok": True, "username": "", "task_id": task_id,
            "name": task.get("name", task_id), "note": task.get("note", ""), "source": "global",
            "scope": "global", "token": token, "readonly": task_runner.is_running()}


def list_settings(username: str, scope: str = "user") -> str:
    from ...workflows.discovery import script_display_name
    with task_runner.CONTROL_LOCK:
        try:
            if scope != "global":
                _user(username)
            items = []
            for task in _tasks():
                try:
                    adapter = _adapter(task)
                    if adapter or parameters_for_env(task.get("parameters", []), "android"):
                        if scope == "global" or adapter is not None:
                            source = "user" if adapter else "global"
                        else:
                            source = "global" if get_user_workflow_params(
                                username, task["id"]) is None else "user"
                        items.append({"id": task["id"], "name": script_display_name(task),
                                      "dedicated": bool(adapter), "source": source})
                except Exception as exc:
                    items.append({"id": task["id"], "name": script_display_name(task),
                                  "error": f"配置不可用：{exc}"})
            return _json({"ok": True, "tasks": items, "readonly": task_runner.is_running()})
        except Exception as exc:
            return _json({"ok": False, "message": str(exc)})


def get_settings(username: str, task_id: str, scope: str = "user") -> str:
    with task_runner.CONTROL_LOCK:
        try:
            return _json(_global_view(task_id) if scope == "global" else _view(username, task_id))
        except Exception as exc:
            return _json({"ok": False, "message": str(exc)})


def preview_parameters(username: str, task_id: str, payload: str, scope: str = "user") -> str:
    """只计算草稿依赖，不落盘、不切换活动用户。"""
    with task_runner.CONTROL_LOCK:
        try:
            task = _task(task_id)
            definitions = parameters_for_env(task.get("parameters", []), "android")
            values = json.loads(payload)
            if not isinstance(values, dict):
                raise ValueError("参数必须是对象")
            if scope == "global":
                if _adapter(task):
                    raise ValueError("该任务使用用户专属配置，不能设置全部用户参数")
                effective, _ = merge_task_params(task.get("parameters", []), get_wf_config(task_id), None)
            else:
                _user(username)
                effective, _ = resolve_task_params(task_id, username, task.get("parameters", []))
            for definition in definitions:
                name = definition["name"]
                if name in values:
                    try:
                        effective[name] = validate_parameter_value(definition, values[name])
                    except (ValueError, TypeError):
                        pass
            visible = parameters_for_values(definitions, effective)
            return _json({"ok": True, "visible": [item["name"] for item in visible]})
        except Exception as exc:
            return _json({"ok": False, "message": str(exc)})


def validate_parameter_value(definition: dict, value: Any) -> Any:
    kind = definition.get("type", "select")
    if kind == "number":
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise ValueError("请输入整数")
        try:
            value = int(value)
        except ValueError:
            raise ValueError("请输入整数") from None
        minimum, maximum = definition.get("min", 0), definition.get("max", 999999)
        if not minimum <= value <= maximum:
            raise ValueError(f"请输入 {minimum}～{maximum} 之间的整数")
    elif kind == "bool":
        if not isinstance(value, bool):
            raise ValueError("请选择开关状态")
    elif kind == "text":
        if not isinstance(value, str):
            raise ValueError("请输入文本")
    elif kind == "list":
        from ..task_params import normalize_parameter_value
        value = normalize_parameter_value(definition, value)
        if not isinstance(value, list) or any(
            not isinstance(item, str) for item in value
        ):
            raise ValueError("请输入字符串列表")
        options = {
            item if isinstance(item, str) else item["value"]
            for item in definition.get("options", [])
        }
        if options and any(item not in options for item in value):
            raise ValueError("列表项不在候选中")
    else:
        options = {item if isinstance(item, str) else item["value"] for item in definition.get("options", [])}
        if kind == "select" and value not in options:
            raise ValueError("请选择有效选项")
        if kind == "checkgroup":
            if not isinstance(value, dict) or set(value) - options or any(
                not isinstance(item, bool) for item in value.values()
            ):
                raise ValueError("请选择有效项目")
    return value


def validate_for_run(task: dict, username: str, extra_values: dict | None = None) -> None:
    """保留旧参数后，按新定义校验实际使用的手机字段；不落盘。"""
    adapter = _adapter(task)
    if adapter and hasattr(adapter, "validate_for_run"):
        adapter.validate_for_run(username)
        return
    definitions = task.get("parameters", [])
    values, _ = resolve_task_params(task["id"], username, definitions)
    values.update(extra_values or {})
    from ...workflows.builtins._coerce import to_bool
    for definition in definitions:
        if definition.get("type") == "bool" and definition["name"] in values:
            values[definition["name"]] = to_bool(values[definition["name"]])
    mobile = parameters_for_env(definitions, "android")
    for definition in parameters_for_values(mobile, values):
        name = definition["name"]
        if name not in values:
            continue
        try:
            validate_parameter_value(definition, values[name])
        except (ValueError, TypeError) as exc:
            raise ValueError(f"任务参数「{definition.get('label', name)}」不适用于当前脚本，请在任务设置中修改：{exc}") from exc


def _save_global(task_id: str, token: str, payload: str, reset: bool,
                 username: str = "") -> str:
    if reset:
        raise ValueError("全部用户参数没有用户覆盖可恢复")
    view = _global_view(task_id)
    valid_tokens = {view["token"]}
    if username:
        # 从「跟随全部用户」的单用户视图点「保存到全部用户」时，客户端持有的是
        # _view(username, task_id) 的 token；只要磁盘与同步状态未变，两者都应视为有效基线。
        try:
            user_view = _view(username, task_id)
        except Exception:  # noqa: BLE001 — 用户不可用时仍按全局 token 校验
            user_view = None
        if (user_view is not None
                and not user_view.get("dedicated")
                and user_view.get("source") == "global"):
            valid_tokens.add(user_view["token"])
    if not token or token not in valid_tokens:
        return _json({"ok": False, "conflict": True,
                      "message": "配置已变更或重新同步，请重新加载后编辑"})
    values = json.loads(payload)
    if not isinstance(values, dict):
        raise ValueError("参数必须是对象")
    definitions = view["definitions"]
    normalized = dict(view["values"])
    for definition in definitions:
        name = definition["name"]
        if name in values:
            try:
                normalized[name] = validate_parameter_value(definition, values[name])
            except (ValueError, TypeError):
                pass
    errors = {}
    patch = {}
    for definition in parameters_for_values(definitions, normalized):
        name = definition["name"]
        try:
            value = validate_parameter_value(definition, values.get(name, view["values"].get(name)))
        except (ValueError, TypeError) as exc:
            errors[name] = str(exc)
            continue
        if value != view["values"].get(name):
            patch[name] = value
    if errors:
        return _json({"ok": False, "message": "请检查标记的参数", "errors": errors})
    if patch:
        update_wf_config(task_id, patch)
    return _json({"ok": True, "message": "已保存" if patch else "没有需要保存的修改"})


def save_settings(username: str, task_id: str, token: str, payload: str, reset: bool = False,
                  scope: str = "user") -> str:
    with task_runner.CONTROL_LOCK:
        try:
            if task_runner.is_running():
                raise ValueError("停止任务后可修改参数")
            if scope == "global":
                return _save_global(task_id, token, payload, reset, username=username)
            view = _view(username, task_id)
            if not token or view["token"] != token:
                return _json({"ok": False, "conflict": True,
                              "message": "配置已变更或重新同步，请重新加载后编辑"})
            adapter = _adapter(_task(task_id))
            if reset:
                if adapter:
                    raise ValueError("该任务使用用户专属配置，不能恢复通用配置")
                delete_user_workflow_params(username, task_id)
            else:
                values = json.loads(payload)
                if not isinstance(values, dict):
                    raise ValueError("参数必须是对象")
                if adapter:
                    adapter.save_settings(username, values)
                else:
                    definitions = view["definitions"]
                    # 先规范化有效控制参数，再计算 require，避免数值输入字符串影响依赖。
                    normalized = dict(view["values"])
                    errors = {}
                    for definition in definitions:
                        name = definition["name"]
                        if name in values:
                            try:
                                normalized[name] = validate_parameter_value(definition, values[name])
                            except (ValueError, TypeError):
                                pass
                    visible = parameters_for_values(definitions, normalized)
                    patch = {}
                    for definition in visible:
                        name = definition["name"]
                        try:
                            patch[name] = validate_parameter_value(definition, values.get(name, view["values"].get(name)))
                        except (ValueError, TypeError) as exc:
                            errors[name] = str(exc)
                    if errors:
                        return _json({"ok": False, "message": "请检查标记的参数", "errors": errors})
                    old = get_user_workflow_params(username, task_id) or {}
                    # 固定当前生效值为用户独立配置，保留不可见及桌面字段。
                    set_user_workflow_params(username, task_id, {**view["values"], **old, **patch})
            return _json({"ok": True, "message": "已恢复通用配置" if reset else "已保存"})
        except Exception as exc:
            return _json({"ok": False, "message": str(exc)})
