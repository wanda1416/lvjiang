"""配置基础设施 —— 全部配置读写的唯一收口

两类数据、两个入口：
- 元数据（config/system + config/local）→ ConfigResolver
  双层合并读、按模式路由写（开发→system，用户→local 影子/diff）
- 运行态（config/session/session.json）→ SessionStore
- 界面与辅助状态（config/session/interface.json）→ InterfaceStore
  全量内存缓存 + 线程锁 + 写即原子落盘，节点级 get/set

另有：
- SessionManager：users/{name}.json 的用户级 session 持久化
- load_yaml / save_yaml：通用 YAML 读写助手
- 数据模型：UserConfig / InputSimConfig / DelayParam / ReferenceGridConfig
"""
from dataclasses import fields
from pathlib import Path
from typing import Any

import yaml
from loguru import logger

from .document_store import DocumentDirectoryStore
from .interface import (
    InterfaceStore,
    get_interface_store,
    load_env,
    load_reference_grid,
    load_ui_page_state,
    save_env,
    save_reference_grid,
    update_ui_page_state,
)
from .merge import DELETED_KEY, compute_diff, merge_doc
from .models import (
    AndroidAppConfig,
    DelayParam,
    FontSizeConfig,
    HotkeyConfig,
    InputSimConfig,
    ReferenceGridConfig,
    UserConfig,
    parse_android_apps,
    parse_delay_params,
)
from .plans import (
    PLAN_MODE_ADB,
    PLAN_MODE_WINDOW,
    PLAN_MODES,
    Plan,
    get_active_plan,
    get_active_plan_id,
    load_plans,
    save_plans,
    set_active_plan_id,
)
from .resolver import (
    ConfigResolver,
    get_resolver,
    load_app_config,
    load_available_envs,
    save_app_config,
    save_app_config_node,
)
from .session import (
    SessionStore,
    get_session_store,
    load_disabled_plugins,
    load_settings,
    save_disabled_plugins,
    save_settings,
)
from .users import SessionManager
from .wf_configs import (
    delete_wf_config,
    get_all_wf_configs,
    get_wf_config,
    prune_wf_configs,
    set_wf_config,
    update_wf_config,
)

__all__ = [
    # 基础设施
    "DELETED_KEY",
    "ConfigResolver",
    "DocumentDirectoryStore",
    "compute_diff",
    "get_resolver",
    "merge_doc",
    "SessionStore",
    "InterfaceStore",
    "get_interface_store",
    "get_session_store",
    "load_ui_page_state",
    "update_ui_page_state",
    "SessionManager",
    "load_yaml",
    "save_yaml",
    # 数据模型
    "DelayParam",
    "AndroidAppConfig",
    "FontSizeConfig",
    "HotkeyConfig",
    "InputSimConfig",
    "ReferenceGridConfig",
    "UserConfig",
    "parse_delay_params",
    "parse_android_apps",
    # 便捷函数
    "load_app_config",
    "save_app_config",
    "load_disabled_plugins",
    "save_disabled_plugins",
    "load_settings",
    "save_settings",
    "load_reference_grid",
    "save_reference_grid",
    "load_env",
    "save_env",
    "load_available_envs",
    "save_app_config_node",
    "load_user_config",
    # 方案（机器级的图库+环境+布局+连接模式组合）
    "Plan",
    "PLAN_MODES",
    "PLAN_MODE_ADB",
    "PLAN_MODE_WINDOW",
    "load_plans",
    "save_plans",
    "get_active_plan",
    "get_active_plan_id",
    "set_active_plan_id",
    # 工作流配置统一存储
    "get_wf_config",
    "set_wf_config",
    "update_wf_config",
    "delete_wf_config",
    "get_all_wf_configs",
    "prune_wf_configs",
]


_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_YAML_DUMPER = getattr(yaml, "CSafeDumper", yaml.SafeDumper)


def load_yaml(path: Path) -> dict[str, Any]:
    """加载 YAML 文件（不存在返回空 dict）"""
    if not path.exists():
        return {}
    with open(path, "r", encoding="utf-8") as f:
        data = yaml.load(f, Loader=_YAML_LOADER)
    return data if data else {}


def dump_yaml(data: dict[str, Any]) -> str:
    """YAML 序列化的唯一入口（保序不排序键、不缩进 block sequence）。

    全仓库写 YAML 的排版都由这里决定：任何外部工具用别的序列化器（js-yaml、
    ruamel、编辑器格式化都会把 block sequence 缩进）写出的文件，在本地保存
    一次就会整篇重排。需要判断「磁盘上的字节是否本仓库写的」时用它比对，
    而不是在每个调用点各写一份参数。
    """
    return yaml.dump(
        data,
        Dumper=_YAML_DUMPER,
        allow_unicode=True,
        default_flow_style=False,
        sort_keys=False,
    )

def save_yaml(path: Path, data: dict[str, Any]) -> None:
    """保存 YAML 文件（自动建父目录，保序不排序键）"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(dump_yaml(data))


def load_user_config() -> UserConfig:
    """加载用户配置：session settings + app.yaml。"""
    data: dict[str, Any] = {}

    # session.json 节点
    settings = load_settings()
    if settings:
        data.update(settings)

    # app.yaml 合并视图
    app = load_app_config()
    sim = app.get("input_simulation")
    if isinstance(sim, dict):
        data["input_sim"] = sim
    params = app.get("delay_params")
    if isinstance(params, dict):
        data["delay_params"] = params
    if "android_apps" in app:
        logger.warning("app.yaml 不再支持顶层 android_apps；请将应用注册改为 apps 下的 android/windows 配置")
    registered_apps = app.get("apps")
    if isinstance(registered_apps, dict):
        data["android_apps"] = registered_apps

    # 忽略未知字段（settings 节点可能含旧版本/其他模块写入的 key）
    known = {f.name for f in fields(UserConfig)}
    return UserConfig(**{k: v for k, v in data.items() if k in known})
