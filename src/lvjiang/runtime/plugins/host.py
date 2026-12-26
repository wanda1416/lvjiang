"""强类型插件宿主容器：单一真相来源、归属追踪与事务性提交（零 Qt 依赖）。"""
from __future__ import annotations

import importlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from loguru import logger

from ...core.paths import (
    plugin_cache_dir as _plugin_cache_dir,
)
from ...core.paths import (
    plugin_session_dir as _plugin_session_dir,
)
from .contracts import (
    DEFAULT_HOST_CAPABILITIES,
    DEFAULT_HOST_CAPABILITY_VERSIONS,
    ControlActionSpec,
    LoadedPlugin,
    PluginFailure,
    PluginSkipped,
    TabContribution,
    TelemetryDisclosure,
    WindowBranding,
)
from .registrar import PluginContributionBuffer

if TYPE_CHECKING:
    from ...core.history.transfer import HistoryChannel


@dataclass
class _PluginRecord:
    """单个插件在宿主中已提交的贡献记录。"""

    plugin: LoadedPlugin
    track_identity: bool = True
    branding: WindowBranding | None = None
    left_tabs: list[TabContribution] = field(default_factory=list)
    right_tabs: list[TabContribution] = field(default_factory=list)
    menu_builders: list[Callable[..., None]] = field(default_factory=list)
    theme_stylesheet_builders: list[Callable[..., str]] = field(default_factory=list)
    control_actions: dict[str, ControlActionSpec] = field(default_factory=dict)
    asset_mutation_listeners: list[Callable[[Any], None]] = field(default_factory=list)
    workflows: dict[str, str] = field(default_factory=dict)
    builtin_modules: list[str] = field(default_factory=list)
    recognizer_classes: list[type] = field(default_factory=list)
    profile_period_modules: list[str] = field(default_factory=list)
    telemetry_modules: list[str] = field(default_factory=list)
    telemetry_disclosures: list[TelemetryDisclosure] = field(default_factory=list)
    config_policy_modules: list[str] = field(default_factory=list)
    sync_document_modules: list[str] = field(default_factory=list)
    config_reload_callbacks: list[Callable[[], None]] = field(default_factory=list)
    shutdown_callbacks: list[Callable[[], None]] = field(default_factory=list)
    offline_session_files: list[Callable[[], tuple[str, ...]]] = field(
        default_factory=list
    )
    offline_database_files: list[str] = field(default_factory=list)
    history_channels: list[Callable[[], tuple[HistoryChannel, ...]]] = field(
        default_factory=list
    )
    window_ready_callbacks: list[Callable[[Any], None]] = field(default_factory=list)
    window_close_guards: list[Callable[[], tuple[str, str] | None]] = field(
        default_factory=list
    )
    window_cleanup_callbacks: list[Callable[[], None]] = field(default_factory=list)


class PluginHost:
    """强类型插件宿主。管理插件生命周期、冲突校验与扩展点查询。"""

    def __init__(
        self,
        *,
        capabilities: frozenset[str] | Mapping[str, int] = DEFAULT_HOST_CAPABILITIES,
    ) -> None:
        if isinstance(capabilities, Mapping):
            self._capability_versions = {str(k): int(v) for k, v in capabilities.items()}
        else:
            self._capability_versions = {
                str(cap): DEFAULT_HOST_CAPABILITY_VERSIONS.get(str(cap), 1)
                for cap in capabilities
            }
        self._capabilities = frozenset(self._capability_versions)
        self._records: dict[str, _PluginRecord] = {}
        self._failures: list[PluginFailure] = []
        self._skipped: list[PluginSkipped] = []

    @property
    def capabilities(self) -> frozenset[str]:
        return self._capabilities

    @property
    def capability_versions(self) -> dict[str, int]:
        return dict(self._capability_versions)

    def capability_version(self, capability: str) -> int:
        return self._capability_versions.get(capability, 0)

    def supports(self, capability: str, min_version: int = 1) -> bool:
        return self._capability_versions.get(capability, 0) >= min_version
    def plugin_data_dir(
        self,
        plugin_id: str,
        *,
        config: Path | None = None,
        ensure: bool = False,
    ) -> Path:
        """返回插件私有运行时数据目录 ``config/session/<plugin_id>/``。"""
        return _plugin_session_dir(plugin_id, config, ensure=ensure)

    def plugin_cache_dir(
        self,
        plugin_id: str,
        *parts: str,
        config: Path | None = None,
        ensure: bool = False,
    ) -> Path:
        """返回插件可重建缓存目录 ``config/session/_cache/plugins/<plugin_id>/``。"""
        return _plugin_cache_dir(plugin_id, config, *parts, ensure=ensure)

    def plugin_config_path(
        self,
        plugin_id: str,
        filename: str = "config.json",
        *,
        config: Path | None = None,
    ) -> Path:
        """返回插件私有配置文件路径（默认 ``config/session/<plugin_id>/config.json``）。"""
        return self.plugin_data_dir(plugin_id, config=config) / filename

    def reset(self) -> None:
        """清空所有已登记插件与失败记录（测试隔离用）。"""
        from ...core.config.mutation_hooks import remove_mutation_listeners_by_owner

        for rec in self._records.values():
            if rec.asset_mutation_listeners:
                remove_mutation_listeners_by_owner(rec.plugin.id)
        self._records.clear()
        self._failures.clear()
        self._skipped.clear()

    def unregister(self, plugin_id: str) -> bool:
        removed = self._records.pop(plugin_id, None)
        if removed is not None and removed.asset_mutation_listeners:
            from ...core.config.mutation_hooks import remove_mutation_listeners_by_owner

            remove_mutation_listeners_by_owner(removed.plugin.id)
        return removed is not None
    def record_failure(
        self, plugin_id: str, spec: str, stage: str, error: str
    ) -> None:
        self._failures.append(
            PluginFailure(
                plugin_id=plugin_id,
                spec=spec,
                stage=stage,
                error=error,
            )
        )

    def failed_plugins(self) -> tuple[PluginFailure, ...]:
        return tuple(self._failures)

    def record_skipped(
        self,
        plugin_id: str,
        spec: str,
        reason: str,
        *,
        cause: str = "disabled",
    ) -> None:
        self._skipped.append(
            PluginSkipped(
                plugin_id=plugin_id,
                spec=spec,
                reason=reason,
                cause=cause,
            )
        )

    def skipped_plugins(self) -> tuple[PluginSkipped, ...]:
        return tuple(self._skipped)

    def disabled_plugin_ids(self) -> frozenset[str]:
        return frozenset(item.plugin_id for item in self._skipped if item.plugin_id)

    def loaded_plugins(self) -> tuple[LoadedPlugin, ...]:
        return tuple(
            rec.plugin for rec in self._records.values() if rec.track_identity
        )

    def app_ids(self) -> tuple[str, ...]:
        return tuple(
            rec.plugin.id
            for rec in self._records.values()
            if rec.track_identity and rec.plugin.id
        )

    def brandings(self) -> tuple[WindowBranding, ...]:
        return tuple(
            rec.branding for rec in self._records.values() if rec.branding is not None
        )

    def left_tabs(self) -> tuple[TabContribution, ...]:
        items = [tab for rec in self._records.values() for tab in rec.left_tabs]
        return tuple(sorted(items, key=lambda t: t.order))

    def right_tabs(self) -> tuple[TabContribution, ...]:
        items = [tab for rec in self._records.values() for tab in rec.right_tabs]
        return tuple(sorted(items, key=lambda t: t.order))

    def menu_builders(self) -> tuple[Callable[..., None], ...]:
        return tuple(
            builder for rec in self._records.values() for builder in rec.menu_builders
        )

    def theme_stylesheet_builders(self) -> tuple[Callable[..., str], ...]:
        return tuple(
            builder
            for rec in self._records.values()
            for builder in rec.theme_stylesheet_builders
        )

    def telemetry_disclosures(self) -> tuple[TelemetryDisclosure, ...]:
        return tuple(
            item
            for rec in self._records.values()
            for item in rec.telemetry_disclosures
        )

    def workflows(self) -> dict[str, str]:
        merged: dict[str, str] = {}
        for rec in self._records.values():
            merged.update(rec.workflows)
        return merged

    def builtin_modules(self) -> tuple[str, ...]:
        return tuple(
            mod for rec in self._records.values() for mod in rec.builtin_modules
        )

    def recognizer_classes(self) -> tuple[type, ...]:
        return tuple(
            cls for rec in self._records.values() for cls in rec.recognizer_classes
        )

    def profile_period_modules(self) -> tuple[str, ...]:
        return tuple(
            mod for rec in self._records.values() for mod in rec.profile_period_modules
        )

    def telemetry_modules(self) -> tuple[str, ...]:
        return tuple(
            mod for rec in self._records.values() for mod in rec.telemetry_modules
        )

    def sync_document_modules(self) -> tuple[str, ...]:
        return tuple(
            mod for rec in self._records.values() for mod in rec.sync_document_modules
        )

    def control_actions(self) -> dict[str, ControlActionSpec]:
        merged: dict[str, ControlActionSpec] = {}
        for rec in self._records.values():
            merged.update(rec.control_actions)
        return merged

    def control_action(self, name: str) -> ControlActionSpec | None:
        for rec in self._records.values():
            if name in rec.control_actions:
                return rec.control_actions[name]
        return None

    def config_reload_callbacks(self) -> tuple[Callable[[], None], ...]:
        return tuple(
            cb
            for rec in self._records.values()
            for cb in rec.config_reload_callbacks
        )

    def shutdown_callbacks(self) -> tuple[Callable[[], None], ...]:
        return tuple(
            cb for rec in self._records.values() for cb in rec.shutdown_callbacks
        )

    def offline_database_files(self) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(
                name
                for rec in self._records.values()
                for name in rec.offline_database_files
            )
        )

    def offline_session_file_factories(self) -> tuple[Callable[[], tuple[str, ...]], ...]:
        return tuple(
            fn
            for rec in self._records.values()
            for fn in rec.offline_session_files
        )

    def history_channel_factories(
        self,
    ) -> tuple[Callable[[], tuple[HistoryChannel, ...]], ...]:
        return tuple(
            fn for rec in self._records.values() for fn in rec.history_channels
        )

    def window_ready_callbacks(self) -> tuple[Callable[[Any], None], ...]:
        return tuple(
            cb for rec in self._records.values() for cb in rec.window_ready_callbacks
        )

    def window_close_guards(
        self,
    ) -> tuple[Callable[[], tuple[str, str] | None], ...]:
        return tuple(
            cb for rec in self._records.values() for cb in rec.window_close_guards
        )

    def window_cleanup_callbacks(self) -> tuple[Callable[[], None], ...]:
        return tuple(
            cb for rec in self._records.values() for cb in rec.window_cleanup_callbacks
        )

    def _validate_conflicts(
        self, key: str, buffer: PluginContributionBuffer
    ) -> None:
        other_records = {k: v for k, v in self._records.items() if k != key}

        existing_actions: dict[str, str] = {}
        for rec in other_records.values():
            for action_name in rec.control_actions:
                existing_actions[action_name] = rec.plugin.id or rec.plugin.name
        for action_name in buffer.control_actions:
            owner = existing_actions.get(action_name)
            if owner is not None:
                raise RuntimeError(
                    f"控制面动作 {action_name!r} 冲突：已由插件 {owner!r} 注册，"
                    f"不能被 {buffer.plugin_id!r} 覆盖"
                )

        existing_left_ids = {
            tab.id: rec.plugin.id
            for rec in other_records.values()
            for tab in rec.left_tabs
            if tab.id
        }
        for tab in buffer.left_tabs:
            if tab.id and tab.id in existing_left_ids:
                raise RuntimeError(
                    f"左侧页签 ID {tab.id!r} 冲突：已由插件 {existing_left_ids[tab.id]!r} 注册"
                )

        existing_right_ids = {
            tab.id: rec.plugin.id
            for rec in other_records.values()
            for tab in rec.right_tabs
            if tab.id
        }
        for tab in buffer.right_tabs:
            if tab.id and tab.id in existing_right_ids:
                raise RuntimeError(
                    f"右侧页签 ID {tab.id!r} 冲突：已由插件 {existing_right_ids[tab.id]!r} 注册"
                )

        existing_workflows = {
            wf_name: rec.plugin.id
            for rec in other_records.values()
            for wf_name in rec.workflows
        }
        for wf_name in buffer.workflows:
            if wf_name in existing_workflows:
                raise RuntimeError(
                    f"工作流 {wf_name!r} 冲突：已由插件 {existing_workflows[wf_name]!r} 注册"
                )

        existing_recognizers = {
            getattr(cls, "name", ""): rec.plugin.id
            for rec in other_records.values()
            for cls in rec.recognizer_classes
            if getattr(cls, "name", "")
        }
        for cls in buffer.recognizer_classes:
            rec_name = getattr(cls, "name", "")
            if rec_name and rec_name in existing_recognizers:
                raise RuntimeError(
                    f"识别器 {rec_name!r} 冲突：已由插件 {existing_recognizers[rec_name]!r} 注册"
                )

    def commit_buffer(
        self,
        buffer: PluginContributionBuffer,
        loaded_plugin: LoadedPlugin,
        *,
        track_identity: bool = True,
        record_key: str | None = None,
    ) -> None:
        """校验冲突、执行底层注册并原子提交插件贡献；失败时回滚不留半注册状态。"""
        key = record_key or loaded_plugin.id or f"__anon__:{id(loaded_plugin)}"
        self._validate_conflicts(key, buffer)

        previous = self._records.get(key)
        try:
            self._apply_side_effects(loaded_plugin.id or loaded_plugin.name, buffer)
        except Exception:
            if previous is not None:
                self._records[key] = previous
            else:
                self._records.pop(key, None)
            raise

        self._records[key] = _PluginRecord(
            plugin=loaded_plugin,
            track_identity=track_identity,
            branding=buffer.branding,
            left_tabs=list(buffer.left_tabs),
            right_tabs=list(buffer.right_tabs),
            menu_builders=list(buffer.menu_builders),
            theme_stylesheet_builders=list(buffer.theme_stylesheet_builders),
            control_actions=dict(buffer.control_actions),
            asset_mutation_listeners=list(buffer.asset_mutation_listeners),
            workflows=dict(buffer.workflows),
            builtin_modules=list(buffer.builtin_modules),
            recognizer_classes=list(buffer.recognizer_classes),
            profile_period_modules=list(buffer.profile_period_modules),
            telemetry_modules=list(buffer.telemetry_modules),
            telemetry_disclosures=list(buffer.telemetry_disclosures),
            config_policy_modules=list(buffer.config_policy_modules),
            sync_document_modules=list(buffer.sync_document_modules),
            config_reload_callbacks=list(buffer.config_reload_callbacks),
            shutdown_callbacks=list(buffer.shutdown_callbacks),
            offline_session_files=list(buffer.offline_session_files),
            offline_database_files=list(buffer.offline_database_files),
            history_channels=list(buffer.history_channels),
            window_ready_callbacks=list(buffer.window_ready_callbacks),
            window_close_guards=list(buffer.window_close_guards),
            window_cleanup_callbacks=list(buffer.window_cleanup_callbacks),
        )

    def commit_ui_buffer(
        self,
        plugin_id: str,
        buffer: PluginContributionBuffer,
    ) -> None:
        """为已注册核心能力的插件追加桌面 UI 贡献。"""
        rec = self._records.get(plugin_id)
        if rec is None:
            raise RuntimeError(f"插件 {plugin_id!r} 尚未注册核心能力，不能注册 UI")
        self._validate_conflicts(plugin_id, buffer)
        if buffer.branding is not None:
            rec.branding = buffer.branding
        rec.left_tabs = list(buffer.left_tabs)
        rec.right_tabs = list(buffer.right_tabs)
        rec.menu_builders = list(buffer.menu_builders)
        rec.theme_stylesheet_builders = list(buffer.theme_stylesheet_builders)
        rec.window_ready_callbacks = list(buffer.window_ready_callbacks)
        rec.window_close_guards = list(buffer.window_close_guards)
        rec.window_cleanup_callbacks = list(buffer.window_cleanup_callbacks)

    def _apply_side_effects(
        self, owner_label: str, buffer: PluginContributionBuffer
    ) -> None:
        for mod_path in buffer.config_policy_modules:
            try:
                importlib.import_module(mod_path)
            except Exception:  # noqa: BLE001
                logger.exception("[plugin] 配置策略模块加载失败: {}", mod_path)

        if buffer.asset_mutation_listeners:
            from ...core.config.mutation_hooks import (
                add_mutation_listener,
                remove_mutation_listeners_by_owner,
            )

            remove_mutation_listeners_by_owner(owner_label)
            for listener in buffer.asset_mutation_listeners:
                add_mutation_listener(listener, owner=owner_label)

        for callback in buffer.startup_callbacks:
            try:
                callback()
            except Exception:  # noqa: BLE001
                logger.exception("[plugin] 启动初始化失败: {}", owner_label)

        if buffer.recognizer_classes:
            try:
                from ...core.recognizers import register_recognizer

                for cls in buffer.recognizer_classes:
                    register_recognizer(cls)
            except Exception:  # noqa: BLE001
                logger.exception("[plugin] 识别器注册失败")
            logger.info("[plugin]   recognizers: {}", len(buffer.recognizer_classes))

        if buffer.workflows:
            try:
                from ...workflows.implementations import register_workflow

                for name, cls_path in buffer.workflows.items():
                    register_workflow(name, cls_path)
            except Exception:  # noqa: BLE001
                logger.exception("[plugin] 工作流注册失败")
            logger.info("[plugin]   workflows: {}", list(buffer.workflows.keys()))

        if buffer.builtin_modules:
            from ...workflows.builtins._registry import assign_app, list_functions

            before = set(list_functions())
            try:
                for mod_path in buffer.builtin_modules:
                    importlib.import_module(mod_path)
                    logger.info("[plugin]   builtin module 已加载: {}", mod_path)
            except Exception:  # noqa: BLE001
                logger.exception("[plugin] 内置函数模块加载失败")
            assign_app(
                owner_label,
                buffer.builtin_modules,
                set(list_functions()) - before,
            )
            logger.info("[plugin]   builtin modules: {}", len(buffer.builtin_modules))

        for mod_path in buffer.profile_period_modules:
            try:
                importlib.import_module(mod_path)
                logger.info("[plugin]   profile period module 已加载: {}", mod_path)
            except Exception:  # noqa: BLE001
                logger.exception("[plugin] Profile 周期模块加载失败: {}", mod_path)
                raise

        if buffer.profile_periods:
            from ...core.profile.periods import (
                get_profile_period,
                register_profile_period,
            )

            for period_name, resolver, label in buffer.profile_periods:
                existing = get_profile_period(period_name)
                if existing is not None and existing.resolver is resolver:
                    continue
                register_profile_period(period_name, resolver, label=label)

        for mod_path in buffer.telemetry_modules:
            try:
                importlib.import_module(mod_path)
                logger.info("[plugin]   telemetry module 已加载: {}", mod_path)
            except Exception:  # noqa: BLE001
                logger.exception("[plugin] 统计事件 schema 模块加载失败: {}", mod_path)

        if buffer.telemetry_schemas:
            from ...core.telemetry.registry import register_schema

            for schema in buffer.telemetry_schemas:
                register_schema(schema)

        for mod_path in buffer.sync_document_modules:
            try:
                importlib.import_module(mod_path)
                logger.info("[plugin]   sync document module 已加载: {}", mod_path)
            except Exception:  # noqa: BLE001
                logger.exception("[plugin] 同步文档声明模块加载失败: {}", mod_path)

        if buffer.sync_user_documents or buffer.sync_session_documents:
            from ...core.sync.registry import (
                register_session_document,
                register_user_document_kind,
            )

            for kind, suffix in buffer.sync_user_documents:
                register_user_document_kind(kind, suffix)
            for kind, rel_path, conflict_copy in buffer.sync_session_documents:
                register_session_document(kind, rel_path, conflict_copy=conflict_copy)
