"""工作流文件头部的 ``#%`` YAML 元数据解析与校验。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml
from loguru import logger

_META_LINE = re.compile(r"^\s*#%\s?(.*)$")
#: 只收**有消费点**的字段。目录已不再表达脚本语义；
#: 作者排序、停用、版本门槛这类没有当前需求的字段一律不收——
#: 加了不读的字段迟早会烂。
_TOP_LEVEL_FIELDS = {
    "id",
    "name",
    "group",
    "note",
    "env",
    "parameters",
    "scope",
    "hidden",
    "runnable",
    "batchable",
    "batch_check",
    "batch_user_selector",
    "batch_unit_profile_keys",
    "requires",
    "provides",
    "plugins",
}
#: 脚本可声明的运行能力。声明的目的是**加载期就能判定**能不能跑，而不是跑到
#: 那一条指令才失败——并发输入只有 a11y 手势能落地，ADB shell input 做不到。
CAPABILITIES = {
    "device_gesture": "设备端执行（安卓输入设为「设备端执行」）",
    "unbounded_loops": "不限循环次数（条件循环可超过 100 万次，需自行保证能退出）",
}
#: 脚本向宿主/引擎承诺提供的能力（与 ``requires`` 方向相反）。
#: 加载期据此确定运行策略（如是否启用显式进度而非历史耗时推算）。
PROVIDED_CAPABILITIES = {
    "progress": "主动上报任务进度（通过 progress / progress_step 上报，引擎不再按历史耗时推算）",
}
#: 脚本 id 是稳定逻辑标识，不是路径。首字符必须是 Unicode 字母，
#: 后续允许 Unicode 字母、数字和下划线；中文脚本名属于合法 id。
#: ``[^\W\d_]`` 是 Python ``re`` 下的“Unicode 单词字符，但不是数字或
#: 下划线”，比手写 CJK 区段完整，也不会退化成只接受 ASCII。
SCRIPT_ID_RE = re.compile(r"^[^\W\d_]\w*$", re.UNICODE)
_PLUGIN_ID_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]*$")
_PARAMETER_TYPES = {"select", "number", "bool", "checkgroup", "text", "list"}
_PARAMETER_NAME = re.compile(
    r"^[a-zA-Z_\u4e00-\u9fff][a-zA-Z0-9_\u4e00-\u9fff]*$",
)
_COMMON_PARAMETER_FIELDS = {"name", "label", "type", "default", "env", "require"}
_TYPE_PARAMETER_FIELDS = {
    "select": {"options"},
    "number": {"min", "max"},
    "bool": set(),
    "checkgroup": {"options"},
    "text": {"placeholder", "multiline"},
    "list": {"options", "placeholder"},
}


class WorkflowMetadataError(ValueError):
    """``.wf`` 文件头部元数据无法解析或不符合约定。"""


METADATA_WARNING = "⚠ 无法识别脚本元数据，请修改脚本文件开头的 #% 定义。"


def _error(path: str, message: str) -> WorkflowMetadataError:
    return WorkflowMetadataError(f"工作流元数据 {path}: {message}")


def _validate_string_list(value: Any, path: str) -> None:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise _error(path, "必须是字符串列表")


def known_envs() -> list[str]:
    """配置层提供的可用环境 key。

    与 UI 环境控件共用 :func:`load_available_envs`，包括配置缺失时的桌面
    回退，避免编辑器能选择的值和元数据校验接受的值不一致。
    """
    from ..core.config.resolver import load_available_envs

    return [key for key, _display in load_available_envs()]


def _validate_env_list(value: Any, path: str) -> None:
    """``env`` 必须是系统参数里存在的环境：拼错一个字母的脚本会在所有环境
    都不显示且无法启动，必须在解析期就报出来。"""
    _validate_string_list(value, path)
    allowed = known_envs()
    if not allowed:
        return
    unknown = [item for item in value if item not in allowed]
    if unknown:
        raise _error(
            path,
            f"包含未知环境 {', '.join(unknown)}；"
            f"系统参数中定义的环境只有 {', '.join(allowed)}",
        )


def _validate_options(
    value: Any, path: str, *, label_required: bool,
) -> list[Any]:
    if not isinstance(value, list) or not value:
        raise _error(path, "必须是非空列表")
    normalized: list[Any] = []
    for index, option in enumerate(value):
        option_path = f"{path}[{index}]"
        if isinstance(option, str):
            normalized.append(option)
            continue
        if not isinstance(option, dict):
            raise _error(option_path, "必须是字符串或 {value, label} 映射")
        if "value" not in option:
            raise _error(option_path, "缺少 value")
        if not isinstance(option["value"], str):
            raise _error(f"{option_path}.value", "必须是字符串")
        if label_required and "label" not in option:
            raise _error(option_path, "select 的映射选项缺少 label")
        if "label" in option and not isinstance(option["label"], str):
            raise _error(f"{option_path}.label", "必须是字符串")
        normalized.append({
            key: option[key] for key in ("value", "label") if key in option
        })
    return normalized


def _validate_parameter(parameter: Any, index: int) -> dict | None:
    path = f"parameters[{index}]"
    if not isinstance(parameter, dict):
        raise _error(path, "必须是键值映射")

    name = parameter.get("name")
    if not isinstance(name, str) or not name.strip():
        raise _error(f"{path}.name", "必须是非空字符串")
    if _PARAMETER_NAME.fullmatch(name) is None:
        raise _error(f"{path}.name", "不是合法的 DSL 变量名")
    if "label" in parameter and not isinstance(parameter["label"], str):
        raise _error(f"{path}.label", "必须是字符串")
    if "env" in parameter:
        _validate_env_list(parameter["env"], f"{path}.env")
    if "require" in parameter:
        # 这里只校验单条语法；引用的参数是否存在、类型是否可比，要等全部参数
        # 收齐后由 _validate_requires_across 对账。
        from .param_require import RequireError, parse_require
        try:
            parse_require(parameter["require"])
        except RequireError as exc:
            raise _error(f"{path}.require", str(exc)) from exc

    param_type = parameter.get("type", "select")
    if not isinstance(param_type, str):
        raise _error(f"{path}.type", "必须是字符串")
    if param_type not in _PARAMETER_TYPES:
        # 过去这里静默 return None：参数被整个丢弃，UI 不显示、批量不注入，
        # 而脚本里的 default 继续生效，用户完全看不到「参数消失了」。
        raise _error(
            f"{path}.type",
            f"未知类型 {param_type!r}，必须是 "
            + " / ".join(sorted(_PARAMETER_TYPES))
            + " 之一",
        )

    allowed = _COMMON_PARAMETER_FIELDS | _TYPE_PARAMETER_FIELDS[param_type]
    normalized = {key: value for key, value in parameter.items() if key in allowed}

    if param_type == "list":
        # 有序字符串列表：与 checkgroup 的区别是保留顺序与重复语义，
        # 并且 default 是列表本身，而不是 {选项: 布尔} 映射。
        if "options" in parameter:
            normalized["options"] = _validate_options(
                parameter["options"], f"{path}.options", label_required=False)
        if "placeholder" in parameter and not isinstance(parameter["placeholder"], str):
            raise _error(f"{path}.placeholder", "必须是字符串")
        if "default" in parameter:
            default = parameter["default"]
            if not isinstance(default, list) or any(
                not isinstance(item, str) for item in default
            ):
                raise _error(f"{path}.default", "必须是字符串列表")
            if "options" in normalized:
                allowed_values = {
                    option if isinstance(option, str) else option["value"]
                    for option in normalized["options"]
                }
                unknown = [item for item in default if item not in allowed_values]
                if unknown:
                    raise _error(
                        f"{path}.default",
                        f"包含 options 中不存在的值: {', '.join(unknown)}",
                    )
    elif param_type in {"select", "checkgroup"}:
        if "options" not in parameter:
            raise _error(f"{path}.options", f"{param_type} 参数必须声明 options")
        normalized["options"] = _validate_options(
            parameter["options"],
            f"{path}.options",
            label_required=param_type == "select",
        )
        option_values = {
            option if isinstance(option, str) else option["value"]
            for option in normalized["options"]
        }
        default = parameter.get("default")
        if param_type == "select" and default is not None:
            if not isinstance(default, str) or default not in option_values:
                raise _error(f"{path}.default", "必须是 options 中已有的字符串值")
        if param_type == "checkgroup" and default is not None:
            if not isinstance(default, dict):
                raise _error(f"{path}.default", "必须是 {选项值: 布尔值} 映射")
            if any(not isinstance(key, str) for key in default):
                raise _error(f"{path}.default", "所有选项键都必须是字符串")
            unknown_defaults = set(default) - option_values
            if unknown_defaults:
                raise _error(
                    f"{path}.default",
                    f"包含 options 中不存在的值: {', '.join(sorted(unknown_defaults))}",
                )
            if any(not isinstance(value, bool) for value in default.values()):
                raise _error(f"{path}.default", "所有值都必须是布尔值")
    elif param_type == "number":
        for field in ("min", "max", "default"):
            if field in parameter and (
                not isinstance(parameter[field], int)
                or isinstance(parameter[field], bool)
            ):
                raise _error(f"{path}.{field}", "必须是整数")
        minimum = parameter.get("min", 0)
        maximum = parameter.get("max", 999999)
        if minimum > maximum:
            raise _error(path, "min 不能大于 max")
        default = parameter.get("default")
        if default is not None and not minimum <= default <= maximum:
            raise _error(f"{path}.default", "必须位于 min 与 max 之间")
    elif param_type == "text":
        if "multiline" in parameter and not isinstance(parameter["multiline"], bool):
            raise _error(f"{path}.multiline", "必须是布尔值")
        # 自由文本没有可枚举的取值，只能约束类型：写成数字或布尔多半是
        # YAML 里漏了引号，当场报出来比运行时拿到 True 当兑换码强。
        for field in ("default", "placeholder"):
            if field in parameter and not isinstance(parameter[field], str):
                raise _error(f"{path}.{field}", "必须是字符串")
    elif "default" in parameter:
        default = parameter["default"]
        from .builtins._coerce import is_bool_text
        if not isinstance(default, bool) and not is_bool_text(default):
            raise _error(
                f"{path}.default", "必须是布尔值或 true / false / 1 / 0")
    return normalized


def _validate_requires(value: Any) -> None:
    """requires 必须是已登记能力的列表。

    拼错的能力名不能静默放行——那会让「声明了却没门禁」看起来一切正常。
    """
    if not isinstance(value, list) or not value:
        raise _error("requires", "必须是非空列表")
    for item in value:
        if not isinstance(item, str) or item not in CAPABILITIES:
            known = "、".join(sorted(CAPABILITIES))
            raise _error("requires", f"未知能力 {item!r}；可用：{known}")


def _validate_provides(value: Any) -> list[str]:
    """``provides`` 必须是已登记提供能力的非空列表。"""
    if not isinstance(value, list) or not value:
        raise _error("provides", "必须是非空列表")
    normalized: list[str] = []
    for item in value:
        if not isinstance(item, str) or item not in PROVIDED_CAPABILITIES:
            known = "、".join(sorted(PROVIDED_CAPABILITIES))
            raise _error("provides", f"未知能力 {item!r}；可用：{known}")
        if item not in normalized:
            normalized.append(item)
    return normalized


def _validate_plugins(value: Any) -> list[str]:
    """``plugins`` 必须是脚本依赖的插件 ID 非空列表（去重保序）。"""
    if not isinstance(value, list) or not value:
        raise _error("plugins", "必须是非空列表")
    normalized: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise _error(f"plugins[{index}]", "必须是非空字符串")
        pid = item.strip()
        if _PLUGIN_ID_RE.fullmatch(pid) is None:
            raise _error(
                f"plugins[{index}]",
                f"非法插件 ID {pid!r}（仅允许字母开头及字母/数字/下划线/连字符）",
            )
        if pid not in normalized:
            normalized.append(pid)
    return normalized


def _validate_profile_key_list(value: Any) -> list[str]:
    """``batch_unit_profile_keys``：属性单元选人键的候选列表。

    只校验形状（字符串列表、去空、去重），不在解析期核对 Profile 定义是否存在：
    脚本可能先于定义写好，而且同一份脚本在不同账户下能用的键也可能不同。真正
    生效的取值由条目准备工作流在运行期按本次勾选任务的声明给出候选，再由用户
    在下拉框里选一个（默认第一个）。
    """
    _validate_string_list(value, "batch_unit_profile_keys")
    keys: list[str] = []
    for item in value:
        key = item.strip()
        if not key:
            raise _error("batch_unit_profile_keys", "列表项必须是非空字符串")
        if key not in keys:
            keys.append(key)
    return keys


def _validate_metadata(data: Any) -> dict:
    if not isinstance(data, dict):
        raise _error("根节点", "必须是键值映射")

    normalized = {key: value for key, value in data.items()
                  if key in _TOP_LEVEL_FIELDS}

    for field in ("name", "note", "group"):
        if field in normalized and not isinstance(normalized[field], str):
            raise _error(field, "必须是字符串")
    if "name" in normalized and not normalized["name"].strip():
        raise _error("name", "必须是非空字符串")
    if "env" in normalized:
        _validate_env_list(normalized["env"], "env")
    if "requires" in normalized:
        _validate_requires(normalized["requires"])
    if "provides" in normalized:
        normalized["provides"] = _validate_provides(normalized["provides"])
    if "plugins" in normalized:
        normalized["plugins"] = _validate_plugins(normalized["plugins"])
    if "batch_unit_profile_keys" in normalized:
        normalized["batch_unit_profile_keys"] = _validate_profile_key_list(
            normalized["batch_unit_profile_keys"])
    if "id" in normalized and (
            not isinstance(normalized["id"], str)
            or SCRIPT_ID_RE.fullmatch(normalized["id"]) is None):
        raise _error(
            "id", "只能使用 Unicode 字母、数字和下划线，且必须以字母开头")
    if "scope" in normalized and normalized["scope"] not in {"daily", "dedicated"}:
        raise _error("scope", "必须是 daily 或 dedicated")
    if "batch_check" in normalized and (
            not isinstance(normalized["batch_check"], str)
            or _PARAMETER_NAME.fullmatch(normalized["batch_check"]) is None):
        raise _error("batch_check", "必须是合法的 DSL 子过程名")
    for field in ("hidden", "runnable", "batchable", "batch_user_selector"):
        if field in normalized and not isinstance(normalized[field], bool):
            raise _error(field, "必须是布尔值")

    parameters = normalized.get("parameters", [])
    if not isinstance(parameters, list):
        raise _error("parameters", "必须是列表")
    names: set[str] = set()
    normalized_parameters: list[dict] = []
    for index, parameter in enumerate(parameters):
        item = _validate_parameter(parameter, index)
        if item is None:
            continue
        name = item["name"]
        if name in names:
            raise _error(f"parameters[{index}].name", f"参数名重复: {name}")
        names.add(name)
        normalized_parameters.append(item)
    if "parameters" in normalized:
        normalized["parameters"] = normalized_parameters
    _validate_requires_across(normalized_parameters)
    return normalized


def _validate_requires_across(parameters: list[dict]) -> None:
    """参数间的 ``require`` 引用对账：名字、类型、比较值与循环依赖。

    拼错一个参数名会让控件永远不出现，和 ``env`` 写错环境名一样必须在解析期
    报出来，而不是等用户发现某个参数“消失了”。
    """
    from .param_require import RequireError, validate_requires

    try:
        validate_requires(parameters)
    except RequireError as exc:
        raise _error("parameters.require", str(exc)) from exc


def parse_metadata(text: str) -> dict:
    """解析文件第一行起连续的 ``#%`` 元数据，并严格校验。"""
    lines: list[str] = []
    for raw in text.splitlines():
        match = _META_LINE.match(raw)
        if match is None:
            break
        lines.append(match.group(1))

    if not lines:
        return {}

    try:
        data = yaml.safe_load("\n".join(lines))
    except yaml.YAMLError as exc:
        raise WorkflowMetadataError(f"工作流元数据 YAML 解析失败: {exc}") from exc
    return _validate_metadata(data)


def parse_metadata_file(path: str | Path) -> dict:
    """读取 ``.wf`` 文件并解析其文件头元数据。"""
    source = Path(path)
    try:
        return parse_metadata(source.read_text(encoding="utf-8-sig"))
    except UnicodeError as exc:
        raise WorkflowMetadataError(f"{source}: 文件不是有效的 UTF-8") from exc
    except OSError as exc:
        logger.warning(f"读取工作流文件失败: {exc}")
        return {}
    except WorkflowMetadataError as exc:
        raise WorkflowMetadataError(f"{source}: {exc}") from exc


def metadata_for_script_config(path: str | Path) -> tuple[dict, str]:
    """为脚本配置读取元数据；单文件错误降级为该脚本自己的警告。

    严格解析器仍负责指出具体错误，但脚本发现和手动加载属于用户入口，
    不能让一个 ``.wf`` 的元数据问题中断调用方或污染其他脚本。
    """
    try:
        return parse_metadata_file(path), ""
    except Exception as exc:  # noqa: BLE001 — 单个用户/系统 WF 不得拖垮发现全集
        logger.error(f"{METADATA_WARNING} {type(exc).__name__}: {exc}")
        return {}, METADATA_WARNING


def metadata_error(text: str) -> str:
    """返回可展示的 front-matter 错误；空字符串表示通过。"""
    try:
        parse_metadata(text)
    except Exception as exc:  # noqa: BLE001 — 编辑器必须把问题显示出来
        return f"{type(exc).__name__}: {exc}"
    return ""


def script_traits(meta: dict) -> dict:
    """取出「性质」类字段并套用默认值。

    **未声明即不可注册、不可批量**：发现层递归扫描 workflows 全树，被
    import 的过程库、批量生命周期钩子、归档文件都和正式脚本混在同一棵树
    里，只有作者显式声明 ``runnable`` / ``batchable`` 的才注册为脚本。反
    过来写默认值 true，任何漏写元数据的内部文件都会冒到用户的日常列表里。

    ``batchable`` 隐含 ``runnable``——能排进批量的必然有独立入口，作者不
    需要为同一个脚本写两行。
    """
    return {
        "runnable": bool(meta.get("runnable", False))
        or bool(meta.get("batchable", False)),
        "batchable": bool(meta.get("batchable", False)),
        "hidden": bool(meta.get("hidden", False)),
        "scope": meta.get("scope") or "daily",
    }


def build_flow_config(path: str | Path) -> dict:
    """由 ``.wf`` 路径及其元数据构造 GUI 使用的 flow 配置。"""
    source = Path(path)
    meta, warning = metadata_for_script_config(source)
    return {
        "id": f"__loaded__:{source.stem}",
        "name": meta.get("name") or f"[外部] {source.name}",
        "note": warning or meta.get("note") or "",
        "wf_file": str(source),
        "runnable": True,      # 用户显式加载的文件就是要跑的
        "batchable": False,    # 临时项不参与批量编排
        "batch_check": "",
        "scope": meta.get("scope") or "daily",
        "group": (meta.get("group") or "").strip(),
        "parameters": meta.get("parameters") or [],
        "env": meta.get("env") or [],
        "requires": meta.get("requires") or [],
        "provides": meta.get("provides") or [],
        "plugins": list(meta.get("plugins") or []),
    }
