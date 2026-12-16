"""插件系统强类型契约定义（零 Qt 依赖）。"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: 当前宿主支持的最高插件 API 大版本。
PLUGIN_API_VERSION = 2

#: 当前宿主默认能力集合，供插件通过 ``ctx.supports(cap)`` / ``ui.supports(cap)`` 探测。
DEFAULT_HOST_CAPABILITIES: frozenset[str] = frozenset({
    "window_branding",
    "tab_id",
    "tab_order",
    "control_action_meta",
    "window_lifecycle",
    "plugin_state",
    "config_policy_registrar",
})


@dataclass(frozen=True)
class WindowBranding:
    """插件声明的窗口品牌信息（存中文原文，不在导入期翻译，不含版本号与状态后缀）。"""

    title: str
    priority: int = 0
    short_name: str = ""
    include_version: bool = True
    plugin_id: str = ""


@dataclass(frozen=True)
class TabContribution:
    """插件向主窗口左/右栏注入的页签声明。"""

    id: str
    label: str
    builder: Callable[..., Any]
    order: int = 100
    plugin_id: str = ""


@dataclass(frozen=True)
class ControlActionSpec:
    """插件向本地控制面注册的动作契约。"""

    name: str
    handler: Callable[..., dict[str, Any]]
    summary: str = ""
    plugin_id: str = ""
    headless_supported: bool = True


@dataclass(frozen=True)
class PluginEntrypoints:
    """三阶段入口声明（``module.path:callable`` 或仅 ``module.path``）。"""

    config_policy: str = ""
    core: str = ""
    ui: str = ""


@dataclass(frozen=True)
class PluginManifest:
    """插件静态清单（来自 ``plugin.toml``，或由旧版 ``AppHooks`` 派生）。"""

    id: str
    name: str = ""
    version: str = "0.0.0"
    plugin_api: int = PLUGIN_API_VERSION
    min_host_version: str = ""
    max_host_version_exclusive: str = ""
    summary: str = ""
    tier: str = "public"
    required_features: tuple[str, ...] = ()
    abi: str = "py3-none-any"
    vendor_dir: str | None = None
    requires: tuple[str, ...] = ()
    after: tuple[str, ...] = ()
    environments: tuple[str, ...] = ("desktop", "headless", "ondevice")
    i18n_dir: str | None = None
    entrypoints: PluginEntrypoints = field(default_factory=PluginEntrypoints)
    root_path: Path | None = None
    source: str = "legacy"

@dataclass(frozen=True)
class LoadedPlugin:
    """已装配到宿主的插件元信息。"""

    id: str
    name: str
    version: str
    source: str
    api_version: int
    manifest: PluginManifest | None = None


@dataclass(frozen=True)
class PluginFailure:
    """单插件在发现/校验/装配阶段的失败记录。"""

    plugin_id: str
    spec: str
    stage: str
    error: str


@dataclass(frozen=True)
class PluginSkipped:
    """单插件因停用配置或依赖停用而被跳过的记录（正常状态，非故障）。"""

    plugin_id: str
    spec: str
    reason: str
    cause: str = "disabled"


@dataclass(frozen=True)
class InstalledPluginInfo:
    """已安装插件的只读巡检信息（免执行加载，用于插件管理界面展示）。"""

    id: str
    name: str
    version: str
    source: str
    requires: tuple[str, ...] = ()
    after: tuple[str, ...] = ()
    spec: str = ""
    manifest: PluginManifest | None = None
