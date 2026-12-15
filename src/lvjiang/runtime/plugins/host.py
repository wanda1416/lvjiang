"""强类型插件宿主容器：单一真相来源、归属追踪与事务性提交（零 Qt 依赖）。"""
from __future__ import annotations

import importlib
import inspect
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from loguru import logger

from .contracts import (
    DEFAULT_HOST_CAPABILITIES,
    ControlActionSpec,
    LoadedPlugin,
    PluginFailure,
    PluginManifest,
    PluginSkipped,
    TabContribution,
    WindowBranding,
)
from .hooks import AppHooks, TelemetryDisclosure
from .registrar import PluginContributionBuffer

if TYPE_CHECKING:
    from ...core.history.transfer import HistoryChannel


@dataclass
class _PluginRecord:
    """单个插件在宿主中已提交的贡献记录。"""

    plugin: LoadedPlugin
    legacy_hooks: AppHooks | None = None
    track_identity: bool = True
    branding: WindowBranding | None = None
    left_tabs: list[TabContribution] = field(default_factory=list)
    right_tabs: list[TabContribution] = field(default_factory=list)
    menu_builders: list[Callable[..., None]] = field(default_factory=list)
    theme_stylesheet_builders: list[Callable[..., str]] = field(default_factory=list)
    control_actions: dict[str, ControlActionSpec] = field(default_factory=dict)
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
    """强类型插件宿主。管理插件生命周期、冲突校验、扩展点查询与兼容镜像。"""

    def __init__(
        self,
        *,
        capabilities: frozenset[str] = DEFAULT_HOST_CAPABILITIES,
        mirror_registry: dict[str, Any] | None = None,
    ) -> None:
        self._capabilities = capabilities
        self._records: dict[str, _PluginRecord] = {}
        self._failures: list[PluginFailure] = []
        self._skipped: list[PluginSkipped] = []
        self._mirror_registry = mirror_registry

    @property
    def capabilities(self) -> frozenset[str]:
        return self._capabilities

    def supports(self, capability: str) -> bool:
        return capability in self._capabilities

    def reset(self) -> None:
        """清空所有已登记插件与失败记录（测试隔离用）。"""
        self._records.clear()
        self._failures.clear()
        self._skipped.clear()
        if self._mirror_registry is not None:
            self._mirror_registry.clear()

    def unregister(self, plugin_id: str) -> bool:
        removed = self._records.pop(plugin_id, None) is not None
        if removed:
            self._sync_mirror()
        return removed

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

    def hooks(self) -> tuple[AppHooks, ...]:
        result: list[AppHooks] = []
        for rec in self._records.values():
            if not rec.track_identity:
                continue
            if rec.legacy_hooks is not None:
                result.append(rec.legacy_hooks)
            else:
                result.append(self._synthesize_hooks(rec))
        return tuple(result)

    def _synthesize_hooks(self, rec: _PluginRecord) -> AppHooks:
        return AppHooks(
            id=rec.plugin.id,
            name=rec.plugin.name,
            requires_app_ids=rec.plugin.manifest.requires if rec.plugin.manifest else (),
            window_title=rec.branding.title if rec.branding else None,
            left_tab_builders=[(t.label, t.builder) for t in rec.left_tabs],
            right_tab_builders=[(t.label, t.builder) for t in rec.right_tabs],
            control_action_handlers={
                name: spec.handler for name, spec in rec.control_actions.items()
            },
            menu_builders=list(rec.menu_builders),
            theme_stylesheet_builders=list(rec.theme_stylesheet_builders),
            recognizer_classes=list(rec.recognizer_classes),
            workflow_implementations=dict(rec.workflows),
            builtin_modules=list(rec.builtin_modules),
            profile_period_modules=list(rec.profile_period_modules),
            telemetry_modules=list(rec.telemetry_modules),
            telemetry_disclosures=list(rec.telemetry_disclosures),
            config_policy_modules=list(rec.config_policy_modules),
            sync_document_modules=list(rec.sync_document_modules),
            configuration_reload_callbacks=list(rec.config_reload_callbacks),
            offline_session_files=(
                rec.offline_session_files[0] if rec.offline_session_files else None
            ),
            offline_database_files=tuple(rec.offline_database_files),
            history_channels=(
                rec.history_channels[0] if rec.history_channels else None
            ),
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
        legacy_hooks: AppHooks | None = None,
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
            self._sync_mirror()
            raise

        self._records[key] = _PluginRecord(
            plugin=loaded_plugin,
            legacy_hooks=legacy_hooks,
            track_identity=track_identity,
            branding=buffer.branding,
            left_tabs=list(buffer.left_tabs),
            right_tabs=list(buffer.right_tabs),
            menu_builders=list(buffer.menu_builders),
            theme_stylesheet_builders=list(buffer.theme_stylesheet_builders),
            control_actions=dict(buffer.control_actions),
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
        self._sync_mirror()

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
        self._sync_mirror()

    def _apply_side_effects(
        self, owner_label: str, buffer: PluginContributionBuffer
    ) -> None:
        for mod_path in buffer.config_policy_modules:
            try:
                importlib.import_module(mod_path)
            except Exception:  # noqa: BLE001
                logger.exception("[plugin] 配置策略模块加载失败: {}", mod_path)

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

    def register_legacy_hooks(
        self,
        hooks: AppHooks,
        *,
        manifest: PluginManifest | None = None,
        source: str = "legacy",
        already_loaded: Iterable[str] = (),
    ) -> None:
        """兼容适配器：把旧版 ``AppHooks`` 无损转译并提交到宿主。"""
        loaded_ids = set(self.app_ids()) | {str(x) for x in already_loaded if x}
        missing = [
            app_id for app_id in hooks.requires_app_ids if app_id not in loaded_ids
        ]
        if missing:
            raise RuntimeError(
                f"插件 {hooks.id or hooks.name!r} 依赖尚未加载的插件: "
                f"{', '.join(missing)}；请先加载依赖插件"
            )

        pid = hooks.id or ""
        if hooks.i18n_directory is not None:
            from ...i18n import load_app_i18n

            load_app_i18n(pid or hooks.name, directory=hooks.i18n_directory)

        logger.info("[plugin] 注册插件: {}", hooks.name or "<unnamed>")

        buffer = PluginContributionBuffer(plugin_id=pid or hooks.name or "")
        buffer.config_policy_modules = list(hooks.config_policy_modules)
        buffer.startup_callbacks = list(hooks.startup_callbacks)
        if hooks.window_title:
            buffer.branding = WindowBranding(
                title=hooks.window_title,
                priority=0,
                include_version=False,
                plugin_id=pid,
            )
            logger.info("[plugin]   window_title = {}", hooks.window_title)

        for idx, (label, builder) in enumerate(hooks.left_tab_builders):
            tab_id = f"{pid}.left.{idx}" if pid else ""
            buffer.left_tabs.append(
                TabContribution(
                    id=tab_id,
                    label=label,
                    builder=builder,
                    order=100 + idx,
                    plugin_id=pid,
                )
            )
        if hooks.left_tab_builders:
            logger.info(
                "[plugin]   left tabs: {}",
                [label for label, _ in hooks.left_tab_builders],
            )

        for idx, (label, builder) in enumerate(hooks.right_tab_builders):
            tab_id = f"{pid}.right.{idx}" if pid else ""
            buffer.right_tabs.append(
                TabContribution(
                    id=tab_id,
                    label=label,
                    builder=builder,
                    order=100 + idx,
                    plugin_id=pid,
                )
            )
        if hooks.right_tab_builders:
            logger.info(
                "[plugin]   right tabs: {}",
                [label for label, _ in hooks.right_tab_builders],
            )

        for action_name, handler in hooks.control_action_handlers.items():
            doc = inspect.getdoc(handler) or ""
            summary = doc.splitlines()[0].strip() if doc else ""
            buffer.control_actions[action_name] = ControlActionSpec(
                name=action_name,
                handler=handler,
                summary=summary,
                plugin_id=pid or hooks.name or "<unnamed>",
            )
        if hooks.control_action_handlers:
            logger.info(
                "[plugin]   control actions: {}",
                sorted(hooks.control_action_handlers),
            )

        buffer.menu_builders = list(hooks.menu_builders)
        if hooks.menu_builders:
            logger.info("[plugin]   menu builders: {}", len(hooks.menu_builders))

        buffer.theme_stylesheet_builders = list(hooks.theme_stylesheet_builders)
        buffer.recognizer_classes = list(hooks.recognizer_classes)
        buffer.workflows = dict(hooks.workflow_implementations)
        buffer.builtin_modules = list(hooks.builtin_modules)
        buffer.profile_period_modules = list(hooks.profile_period_modules)
        buffer.telemetry_modules = list(hooks.telemetry_modules)
        buffer.telemetry_disclosures = list(hooks.telemetry_disclosures)
        buffer.sync_document_modules = list(hooks.sync_document_modules)
        buffer.config_reload_callbacks = list(hooks.configuration_reload_callbacks)
        if hooks.offline_session_files is not None:
            buffer.offline_session_files = [hooks.offline_session_files]
        buffer.offline_database_files = list(hooks.offline_database_files)
        if hooks.history_channels is not None:
            buffer.history_channels = [hooks.history_channels]

        loaded = LoadedPlugin(
            id=pid,
            name=hooks.name,
            version=manifest.version if manifest else "0.0.0",
            source=source,
            api_version=manifest.plugin_api if manifest else 1,
            manifest=manifest,
        )
        self.commit_buffer(
            buffer,
            loaded,
            legacy_hooks=hooks,
            track_identity=bool(pid),
            record_key=pid or f"__anon__:{id(hooks)}",
        )

    def export_legacy_registry(self, target: dict[str, Any]) -> dict[str, Any]:
        """把宿主当前状态同步到旧式 ``registry`` 字典，供向后兼容。"""
        target.clear()
        app_ids = list(self.app_ids())
        if app_ids:
            target["app_ids"] = app_ids
            target["hooks"] = {h.id: h for h in self.hooks() if h.id}

        brandings = self.brandings()
        if brandings:
            best = max(brandings, key=lambda b: b.priority)
            target["window_title"] = best.title

        left_tabs = [(t.label, t.builder) for t in self.left_tabs()]
        if left_tabs:
            target["left_tab_builders"] = left_tabs
        right_tabs = [(t.label, t.builder) for t in self.right_tabs()]
        if right_tabs:
            target["right_tab_builders"] = right_tabs

        actions = self.control_actions()
        if actions:
            target["control_action_handlers"] = {
                name: spec.handler for name, spec in actions.items()
            }
            target["control_action_owners"] = {
                name: spec.plugin_id for name, spec in actions.items()
            }

        menus = list(self.menu_builders())
        if menus:
            target["menu_builders"] = menus
        themes = list(self.theme_stylesheet_builders())
        if themes:
            target["theme_stylesheet_builders"] = themes
        recognizers = [
            cls for rec in self._records.values() for cls in rec.recognizer_classes
        ]
        if recognizers:
            target["recognizer_classes"] = recognizers
        workflows: dict[str, str] = {}
        for rec in self._records.values():
            workflows.update(rec.workflows)
        if workflows:
            target["workflow_implementations"] = workflows
        builtins = [
            mod for rec in self._records.values() for mod in rec.builtin_modules
        ]
        if builtins:
            target["builtin_modules"] = builtins
        periods = [
            mod for rec in self._records.values() for mod in rec.profile_period_modules
        ]
        if periods:
            target["profile_period_modules"] = periods
        tele_mods = [
            mod for rec in self._records.values() for mod in rec.telemetry_modules
        ]
        if tele_mods:
            target["telemetry_modules"] = tele_mods
        disclosures = list(self.telemetry_disclosures())
        if disclosures:
            target["telemetry_disclosures"] = disclosures
        cfg_mods = [
            mod for rec in self._records.values() for mod in rec.config_policy_modules
        ]
        if cfg_mods:
            target["config_policy_modules"] = cfg_mods
        sync_mods = [
            mod for rec in self._records.values() for mod in rec.sync_document_modules
        ]
        if sync_mods:
            target["sync_document_modules"] = sync_mods
        return target

    def _sync_mirror(self) -> None:
        if self._mirror_registry is not None:
            self.export_legacy_registry(self._mirror_registry)
