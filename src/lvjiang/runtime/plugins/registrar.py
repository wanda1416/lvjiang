"""插件分域注册器与事务性贡献缓冲（零 Qt 依赖）。"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .contracts import (
    DEFAULT_HOST_CAPABILITIES,
    DEFAULT_HOST_CAPABILITY_VERSIONS,
    ControlActionSpec,
    TabContribution,
    TelemetryDisclosure,
    WindowBranding,
)

if TYPE_CHECKING:
    from ...core.history.transfer import HistoryChannel

class ConfigPolicyRegistrar:
    """配置合并策略与版本化路径的显式注册器（可重放、幂等）。"""

    def __init__(self, plugin_id: str = "") -> None:
        self.plugin_id = plugin_id

    def protect_list(self, rel_path: str, mapping: Mapping[str, str | None]) -> None:
        from ...core.config.merge import register_protected_list_paths

        register_protected_list_paths(rel_path, dict(mapping))

    def registry_list(
        self,
        rel_path: str,
        paths: Iterable[str],
        *,
        identity: dict[str, str] | None = None,
    ) -> None:
        from ...core.config.merge import (
            register_registry_list_identity,
            register_registry_list_paths,
        )

        register_registry_list_paths(rel_path, tuple(paths))
        if identity:
            register_registry_list_identity(rel_path, identity)

    def versioned_file(self, rel_path: str) -> None:
        from ...core.config.versioning import register_versioned_file

        register_versioned_file(rel_path)

    def versioned_dir(
        self,
        rel_dir: str,
        pattern: str,
        *,
        depth: int = 1,
        has_content_version: bool = True,
    ) -> None:
        from ...core.config.versioning import (
            VERSIONED_DIRS,
            VersionedDir,
            register_versioned_dir,
        )

        target = VersionedDir(rel_dir, pattern, depth, has_content_version)
        if target in VERSIONED_DIRS.get(rel_dir, ()):
            return
        register_versioned_dir(
            rel_dir,
            pattern,
            depth=depth,
            has_content_version=has_content_version,
        )


@dataclass
class PluginContributionBuffer:
    """收集单次插件装配的全部贡献，供 ``PluginHost`` 原子提交。"""

    plugin_id: str
    workflows: dict[str, str] = field(default_factory=dict)
    builtin_modules: list[str] = field(default_factory=list)
    recognizer_classes: list[type] = field(default_factory=list)
    profile_period_modules: list[str] = field(default_factory=list)
    profile_periods: list[tuple[str, Callable[..., Any], str | None]] = field(
        default_factory=list
    )
    telemetry_modules: list[str] = field(default_factory=list)
    telemetry_schemas: list[Any] = field(default_factory=list)
    telemetry_disclosures: list[TelemetryDisclosure] = field(default_factory=list)
    sync_document_modules: list[str] = field(default_factory=list)
    sync_user_documents: list[tuple[str, str]] = field(default_factory=list)
    sync_session_documents: list[tuple[str, str, bool]] = field(default_factory=list)
    offline_session_files: list[Callable[[], tuple[str, ...]]] = field(
        default_factory=list
    )
    offline_database_files: list[str] = field(default_factory=list)
    history_channels: list[Callable[[], tuple[HistoryChannel, ...]]] = field(
        default_factory=list
    )
    control_actions: dict[str, ControlActionSpec] = field(default_factory=dict)
    asset_mutation_listeners: list[Callable[[Any], None]] = field(default_factory=list)
    startup_callbacks: list[Callable[[], None]] = field(default_factory=list)
    config_reload_callbacks: list[Callable[[], None]] = field(default_factory=list)
    shutdown_callbacks: list[Callable[[], None]] = field(default_factory=list)
    config_policy_modules: list[str] = field(default_factory=list)
    branding: WindowBranding | None = None
    left_tabs: list[TabContribution] = field(default_factory=list)
    right_tabs: list[TabContribution] = field(default_factory=list)
    menu_builders: list[Callable[..., None]] = field(default_factory=list)
    theme_stylesheet_builders: list[Callable[..., str]] = field(default_factory=list)
    window_ready_callbacks: list[Callable[[Any], None]] = field(default_factory=list)
    window_close_guards: list[Callable[[], tuple[str, str] | None]] = field(
        default_factory=list
    )
    window_cleanup_callbacks: list[Callable[[], None]] = field(default_factory=list)


class _WorkflowRegistrar:
    def __init__(self, buffer: PluginContributionBuffer) -> None:
        self._buffer = buffer

    def register(self, name: str, class_path: str) -> None:
        self._buffer.workflows[name] = class_path.replace(":", ".")


class _BuiltinRegistrar:
    def __init__(self, buffer: PluginContributionBuffer) -> None:
        self._buffer = buffer

    def register_module(self, module_path: str) -> None:
        if module_path not in self._buffer.builtin_modules:
            self._buffer.builtin_modules.append(module_path)


class _RecognizerRegistrar:
    def __init__(self, buffer: PluginContributionBuffer) -> None:
        self._buffer = buffer

    def register(self, cls: type) -> None:
        self._buffer.recognizer_classes.append(cls)


class _ProfilePeriodRegistrar:
    def __init__(self, buffer: PluginContributionBuffer) -> None:
        self._buffer = buffer

    def register_module(self, module_path: str) -> None:
        if module_path not in self._buffer.profile_period_modules:
            self._buffer.profile_period_modules.append(module_path)

    def register(
        self,
        name: str,
        resolver: Callable[..., Any],
        *,
        label: str | None = None,
    ) -> None:
        self._buffer.profile_periods.append((name, resolver, label))


class _TelemetryRegistrar:
    def __init__(self, buffer: PluginContributionBuffer) -> None:
        self._buffer = buffer

    def register_module(self, module_path: str) -> None:
        if module_path not in self._buffer.telemetry_modules:
            self._buffer.telemetry_modules.append(module_path)

    def register_schema(self, schema: Any) -> None:
        self._buffer.telemetry_schemas.append(schema)

    def add_disclosure(self, disclosure: TelemetryDisclosure) -> None:
        self._buffer.telemetry_disclosures.append(disclosure)


class _SyncRegistrar:
    def __init__(self, buffer: PluginContributionBuffer) -> None:
        self._buffer = buffer

    def register_module(self, module_path: str) -> None:
        if module_path not in self._buffer.sync_document_modules:
            self._buffer.sync_document_modules.append(module_path)

    def register_user_document(self, kind: str, suffix: str) -> None:
        self._buffer.sync_user_documents.append((kind, suffix))

    def register_session_document(
        self,
        kind: str,
        rel_path: str,
        *,
        conflict_copy: bool = True,
    ) -> None:
        self._buffer.sync_session_documents.append((kind, rel_path, conflict_copy))


class _OfflineRegistrar:
    def __init__(self, buffer: PluginContributionBuffer) -> None:
        self._buffer = buffer

    def add_session_files(self, factory: Callable[[], tuple[str, ...]]) -> None:
        self._buffer.offline_session_files.append(factory)

    def add_database_files(self, *names: str) -> None:
        for name in names:
            if name and name not in self._buffer.offline_database_files:
                self._buffer.offline_database_files.append(name)


class _HistoryRegistrar:
    def __init__(self, buffer: PluginContributionBuffer) -> None:
        self._buffer = buffer

    def add_channels(self, factory: Callable[[], tuple[HistoryChannel, ...]]) -> None:
        self._buffer.history_channels.append(factory)


class _ControlRegistrar:
    def __init__(self, buffer: PluginContributionBuffer) -> None:
        self._buffer = buffer

    def register_action(
        self,
        name: str,
        handler: Callable[..., dict[str, Any]],
        *,
        summary: str = "",
        headless_supported: bool = True,
    ) -> None:
        self._buffer.control_actions[name] = ControlActionSpec(
            name=name,
            handler=handler,
            summary=summary,
            plugin_id=self._buffer.plugin_id,
            headless_supported=headless_supported,
        )


class _MutationRegistrar:
    def __init__(self, buffer: PluginContributionBuffer) -> None:
        self._buffer = buffer

    def on_change(self, listener: Callable[[Any], None]) -> None:
        if listener not in self._buffer.asset_mutation_listeners:
            self._buffer.asset_mutation_listeners.append(listener)


class _LifecycleRegistrar:
    def __init__(self, buffer: PluginContributionBuffer) -> None:
        self._buffer = buffer

    def on_startup(self, callback: Callable[[], None]) -> None:
        self._buffer.startup_callbacks.append(callback)

    def on_config_reload(self, callback: Callable[[], None]) -> None:
        self._buffer.config_reload_callbacks.append(callback)

    def on_shutdown(self, callback: Callable[[], None]) -> None:
        self._buffer.shutdown_callbacks.append(callback)


def _coerce_capability_versions(
    capabilities: frozenset[str] | Mapping[str, int] | None,
) -> dict[str, int]:
    if capabilities is None:
        return dict(DEFAULT_HOST_CAPABILITY_VERSIONS)
    if isinstance(capabilities, Mapping):
        return {str(k): int(v) for k, v in capabilities.items()}
    return {
        str(cap): DEFAULT_HOST_CAPABILITY_VERSIONS.get(str(cap), 1)
        for cap in capabilities
    }


class PluginContext:
    """核心能力注册上下文（桌面 / 无头 / 设备端通用，零 Qt 依赖）。"""

    def __init__(
        self,
        plugin_id: str,
        buffer: PluginContributionBuffer,
        capabilities: frozenset[str] | Mapping[str, int] = DEFAULT_HOST_CAPABILITIES,
    ) -> None:
        self.plugin_id = plugin_id
        self._buffer = buffer
        self._capability_versions = _coerce_capability_versions(capabilities)
        self._capabilities = frozenset(self._capability_versions)
        self.workflows = _WorkflowRegistrar(buffer)
        self.builtins = _BuiltinRegistrar(buffer)
        self.recognizers = _RecognizerRegistrar(buffer)
        self.profile_periods = _ProfilePeriodRegistrar(buffer)
        self.telemetry = _TelemetryRegistrar(buffer)
        self.sync = _SyncRegistrar(buffer)
        self.offline = _OfflineRegistrar(buffer)
        self.history = _HistoryRegistrar(buffer)
        self.control = _ControlRegistrar(buffer)
        self.mutations = _MutationRegistrar(buffer)
        self.lifecycle = _LifecycleRegistrar(buffer)

    def supports(self, capability: str, min_version: int = 1) -> bool:
        return self._capability_versions.get(capability, 0) >= min_version

    def capability_version(self, capability: str) -> int:
        return self._capability_versions.get(capability, 0)
    def data_dir(
        self,
        *,
        config: Any = None,
        ensure: bool = False,
    ):
        """返回当前插件的私有运行时数据目录 ``config/session/<plugin_id>/``。"""
        from ...core.paths import plugin_session_dir

        return plugin_session_dir(self.plugin_id, config, ensure=ensure)

    def cache_dir(
        self,
        *parts: str,
        config: Any = None,
        ensure: bool = False,
    ):
        """返回当前插件的可重建缓存目录 ``config/session/_cache/plugins/<plugin_id>/``。"""
        from ...core.paths import plugin_cache_dir

        return plugin_cache_dir(self.plugin_id, config, *parts, ensure=ensure)

    def config_path(
        self,
        filename: str = "config.json",
        *,
        config: Any = None,
    ):
        """返回当前插件的私有配置文件路径（默认 ``config.json``）。"""
        return self.data_dir(config=config) / filename


class PluginUIContext:
    """桌面 UI 扩展注册上下文（仅桌面端执行）。"""

    def __init__(
        self,
        plugin_id: str,
        buffer: PluginContributionBuffer,
        capabilities: frozenset[str] | Mapping[str, int] = DEFAULT_HOST_CAPABILITIES,
    ) -> None:
        self.plugin_id = plugin_id
        self._buffer = buffer
        self._capability_versions = _coerce_capability_versions(capabilities)
        self._capabilities = frozenset(self._capability_versions)

    def supports(self, capability: str, min_version: int = 1) -> bool:
        return self._capability_versions.get(capability, 0) >= min_version

    def capability_version(self, capability: str) -> int:
        return self._capability_versions.get(capability, 0)
    def data_dir(
        self,
        *,
        config: Any = None,
        ensure: bool = False,
    ):
        """返回当前插件的私有运行时数据目录 ``config/session/<plugin_id>/``。"""
        from ...core.paths import plugin_session_dir

        return plugin_session_dir(self.plugin_id, config, ensure=ensure)

    def cache_dir(
        self,
        *parts: str,
        config: Any = None,
        ensure: bool = False,
    ):
        """返回当前插件的可重建缓存目录 ``config/session/_cache/plugins/<plugin_id>/``。"""
        from ...core.paths import plugin_cache_dir

        return plugin_cache_dir(self.plugin_id, config, *parts, ensure=ensure)

    def config_path(
        self,
        filename: str = "config.json",
        *,
        config: Any = None,
    ):
        """返回当前插件的私有配置文件路径（默认 ``config.json``）。"""
        return self.data_dir(config=config) / filename

    def set_branding(self, branding: WindowBranding) -> None:
        self._buffer.branding = WindowBranding(
            title=branding.title,
            priority=branding.priority,
            short_name=branding.short_name,
            include_version=branding.include_version,
            plugin_id=branding.plugin_id or self.plugin_id,
        )

    def add_left_tab(self, tab: TabContribution) -> None:
        self._buffer.left_tabs.append(
            TabContribution(
                id=tab.id,
                label=tab.label,
                builder=tab.builder,
                order=tab.order,
                plugin_id=tab.plugin_id or self.plugin_id,
            )
        )

    def add_right_tab(self, tab: TabContribution) -> None:
        self._buffer.right_tabs.append(
            TabContribution(
                id=tab.id,
                label=tab.label,
                builder=tab.builder,
                order=tab.order,
                plugin_id=tab.plugin_id or self.plugin_id,
            )
        )

    def add_menu_builder(self, builder: Callable[..., None]) -> None:
        self._buffer.menu_builders.append(builder)

    def add_theme_stylesheet(self, builder: Callable[..., str]) -> None:
        self._buffer.theme_stylesheet_builders.append(builder)

    def on_window_ready(self, callback: Callable[[Any], None]) -> None:
        self._buffer.window_ready_callbacks.append(callback)

    def on_window_closing(
        self, guard: Callable[[], tuple[str, str] | None]
    ) -> None:
        self._buffer.window_close_guards.append(guard)

    def on_window_cleanup(self, callback: Callable[[], None]) -> None:
        self._buffer.window_cleanup_callbacks.append(callback)
