"""插件系统强类型契约定义（零 Qt 依赖）。"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: 当前宿主支持的最高插件 API 大版本。
PLUGIN_API_VERSION = 2

@dataclass(frozen=True)
class HostCapabilitySpec:
    """宿主对外暴露的挂载点/能力规格与版本声明。"""

    name: str
    version: int = 1
    since_host: str = "0.16.2"


#: 宿主能力注册表：记录每项挂载点能力的版本号与引入的宿主版本。
HOST_CAPABILITY_SPECS: dict[str, HostCapabilitySpec] = {
    "window_branding": HostCapabilitySpec("window_branding", 1, "0.16.2"),
    "tab_id": HostCapabilitySpec("tab_id", 1, "0.16.2"),
    "tab_order": HostCapabilitySpec("tab_order", 1, "0.16.2"),
    "control_action_meta": HostCapabilitySpec("control_action_meta", 1, "0.16.2"),
    "window_lifecycle": HostCapabilitySpec("window_lifecycle", 1, "0.16.2"),
    "plugin_state": HostCapabilitySpec("plugin_state", 1, "0.16.2"),
    "config_policy_registrar": HostCapabilitySpec("config_policy_registrar", 1, "0.16.2"),
    "asset_mutation": HostCapabilitySpec("asset_mutation", 1, "0.16.3"),
    "config_raw_write": HostCapabilitySpec("config_raw_write", 1, "0.16.3"),
    "tools_menu": HostCapabilitySpec("tools_menu", 1, "0.16.3"),
    "menu_shortcuts": HostCapabilitySpec("menu_shortcuts", 1, "0.16.3"),
    "execution_history": HostCapabilitySpec("execution_history", 1, "0.16.3"),
}

#: 当前宿主默认能力版本映射，供清单兼容性校验与 ``ctx.supports(cap, min_version=...)`` 使用。
DEFAULT_HOST_CAPABILITY_VERSIONS: dict[str, int] = {
    name: spec.version for name, spec in HOST_CAPABILITY_SPECS.items()
}

#: 当前宿主默认能力集合，供插件通过 ``ctx.supports(cap)`` / ``ui.supports(cap)`` 探测。
DEFAULT_HOST_CAPABILITIES: frozenset[str] = frozenset(HOST_CAPABILITY_SPECS)


@dataclass(frozen=True)
class TelemetryDisclosure:
    """插件声明的数据用途；通用同意框负责统一呈现和授权。"""

    title: str
    purpose: str
    collected: tuple[str, ...] = ()
    excluded: tuple[str, ...] = ()
    schema_names: tuple[str, ...] = ()
    historical_upload_days: int | None = None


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
    """三阶段可选逃生舱入口声明（``module.path:callable`` 或仅 ``module.path``）。"""

    config_policy: str = ""
    core: str = ""
    ui: str = ""


@dataclass(frozen=True)
class VersionedDirDecl:
    """``[config_policy]`` 中的版本化目录声明。"""

    path: str
    pattern: str
    depth: int = 1
    has_content_version: bool = True


@dataclass(frozen=True)
class ProtectedListDecl:
    """``[config_policy]`` 中的受保护列表声明。"""

    path: str
    fields: tuple[tuple[str, str | None], ...] = ()


@dataclass(frozen=True)
class RegistryListDecl:
    """``[config_policy]`` 中的登记表列表声明。"""

    path: str
    paths: tuple[str, ...] = ()
    identity: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ConfigPolicyDecl:
    """``plugin.toml`` 阶段 A 声明式配置策略。"""

    versioned_files: tuple[str, ...] = ()
    versioned_dirs: tuple[VersionedDirDecl, ...] = ()
    protected_lists: tuple[ProtectedListDecl, ...] = ()
    registry_lists: tuple[RegistryListDecl, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not (
            self.versioned_files
            or self.versioned_dirs
            or self.protected_lists
            or self.registry_lists
        )


@dataclass(frozen=True)
class ProfilePeriodDecl:
    """``[core]`` 中的显式 Profile 周期声明。"""

    name: str
    resolver: str
    label: str | None = None


@dataclass(frozen=True)
class SyncUserDocumentDecl:
    """``[core]`` 中的账号用户级同步文档声明。"""

    kind: str
    suffix: str


@dataclass(frozen=True)
class SyncSessionDocumentDecl:
    """``[core]`` 中的账号会话级同步文档声明。"""

    kind: str
    rel_path: str
    conflict_copy: bool = True


@dataclass(frozen=True)
class ControlActionDecl:
    """``[core]`` 中的本地控制面动作声明。"""

    name: str
    handler: str
    summary: str = ""
    headless_supported: bool = True


@dataclass(frozen=True)
class CoreHooksDecl:
    """``plugin.toml`` 阶段 B 声明式核心扩展点（零 Qt 依赖）。"""

    workflows: tuple[tuple[str, str], ...] = ()
    builtin_modules: tuple[str, ...] = ()
    recognizers: tuple[str, ...] = ()
    profile_period_modules: tuple[str, ...] = ()
    profile_periods: tuple[ProfilePeriodDecl, ...] = ()
    telemetry_modules: tuple[str, ...] = ()
    telemetry_schemas: tuple[str, ...] = ()
    telemetry_disclosures: tuple[TelemetryDisclosure, ...] = ()
    sync_document_modules: tuple[str, ...] = ()
    sync_user_documents: tuple[SyncUserDocumentDecl, ...] = ()
    sync_session_documents: tuple[SyncSessionDocumentDecl, ...] = ()
    offline_database_files: tuple[str, ...] = ()
    offline_session_files: tuple[str, ...] = ()
    offline_static_session_files: tuple[str, ...] = ()
    history_channels: tuple[str, ...] = ()
    control_actions: tuple[ControlActionDecl, ...] = ()
    asset_mutation_listeners: tuple[str, ...] = ()
    on_startup: tuple[str, ...] = ()
    on_config_reload: tuple[str, ...] = ()
    on_shutdown: tuple[str, ...] = ()


@dataclass(frozen=True)
class TabDecl:
    """``[ui]`` 中的主窗口左右栏页签声明。"""

    id: str
    label: str
    builder: str
    order: int = 100


@dataclass(frozen=True)
class UIHooksDecl:
    """``plugin.toml`` 阶段 C 声明式桌面 UI 扩展点（仅桌面端解析）。"""

    branding: WindowBranding | None = None
    left_tabs: tuple[TabDecl, ...] = ()
    right_tabs: tuple[TabDecl, ...] = ()
    menu_builders: tuple[str, ...] = ()
    theme_stylesheets: tuple[str, ...] = ()
    on_window_ready: tuple[str, ...] = ()
    on_window_closing: tuple[str, ...] = ()
    on_window_cleanup: tuple[str, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not (
            self.branding is not None
            or self.left_tabs
            or self.right_tabs
            or self.menu_builders
            or self.theme_stylesheets
            or self.on_window_ready
            or self.on_window_closing
            or self.on_window_cleanup
        )


@dataclass(frozen=True)
class PluginManifest:
    """插件静态清单（唯一声明真相，来自 ``plugin.toml``）。"""

    id: str
    name: str = ""
    version: str = "0.0.0"
    plugin_api: int = PLUGIN_API_VERSION
    min_host_version: str = ""
    max_host_version_exclusive: str = ""
    summary: str = ""
    tier: str = "public"
    required_features: tuple[str, ...] = ()
    required_capabilities: tuple[tuple[str, int], ...] = ()
    abi: str = "py3-none-any"
    vendor_dir: str | None = None
    wheel_dir: str | None = None
    requires: tuple[str, ...] = ()
    after: tuple[str, ...] = ()
    environments: tuple[str, ...] = ("desktop", "headless", "ondevice")
    i18n_dir: str | None = None
    entrypoints: PluginEntrypoints = field(default_factory=PluginEntrypoints)
    config_policy: ConfigPolicyDecl = field(default_factory=ConfigPolicyDecl)
    core: CoreHooksDecl = field(default_factory=CoreHooksDecl)
    ui: UIHooksDecl = field(default_factory=UIHooksDecl)
    root_path: Path | None = None
    source: str = "external_dir"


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
