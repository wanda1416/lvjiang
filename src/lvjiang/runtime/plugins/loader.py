"""三阶段插件装配规划与执行器（发现/校验 -> i18n/配置策略 -> 核心能力 -> 桌面 UI）。"""
from __future__ import annotations

import importlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loguru import logger

from .contracts import LoadedPlugin, PluginManifest
from .hooks import AppHooks
from .host import PluginHost
from .manifest import check_manifest_compatibility, discover_manifest
from .registrar import (
    ConfigPolicyRegistrar,
    PluginContext,
    PluginContributionBuffer,
    PluginUIContext,
)


@dataclass(frozen=True)
class PluginPlanItem:
    spec: str
    id: str
    is_explicit: bool
    manifest: PluginManifest | None = None
    legacy_hooks: AppHooks | None = None


@dataclass(frozen=True)
class PluginPlan:
    environment: str
    items: tuple[PluginPlanItem, ...]


def _resolve_callable(entrypoint: str) -> Callable[..., Any]:
    if ":" in entrypoint:
        mod_path, attr = entrypoint.split(":", 1)
    else:
        mod_path, attr = entrypoint, "register"
    module = importlib.import_module(mod_path)
    fn = getattr(module, attr, None)
    if not callable(fn):
        raise RuntimeError(f"插件入口 {entrypoint!r} 不可调用")
    return fn


def _ensure_mounted(item: PluginPlanItem) -> None:
    from . import (
        _DEFAULT_PLUGINS_ROOT,
        _default_plugin_archive,
        _mount_app,
        builtin_app_ids,
        parse_app_spec,
    )
    from .archive import materialize

    name, path = parse_app_spec(item.spec)
    if path is not None:
        _mount_app(name, path)
    elif name not in builtin_app_ids():
        archive = _default_plugin_archive(name)
        if archive is not None:
            _mount_app(name, materialize(name, archive, root=_DEFAULT_PLUGINS_ROOT))


def _record_or_raise(
    host: PluginHost,
    *,
    plugin_id: str,
    spec: str,
    stage: str,
    error: Exception | str,
    is_explicit: bool,
    strict_explicit: bool,
) -> None:
    message = str(error)
    host.record_failure(plugin_id, spec, stage, message)
    if is_explicit and strict_explicit:
        if isinstance(error, Exception):
            raise error
        raise RuntimeError(message)
    logger.warning("[plugin] 跳过插件 {}（阶段={}）: {}", plugin_id or spec, stage, message)


def plan_plugins(
    specs: Iterable[str],
    *,
    explicit_specs: Iterable[str] = (),
    environment: str = "desktop",
    strict_explicit: bool = True,
    host: PluginHost | None = None,
) -> PluginPlan:
    """发现插件清单、校验兼容性与环境、按依赖关系拓扑排序。"""
    from . import (
        get_plugin_host,
        load_app,
        order_plugins_by_dependencies,
        parse_app_spec,
    )

    target_host = host or get_plugin_host()
    explicit_names = {parse_app_spec(s)[0] for s in explicit_specs}
    candidates: list[PluginPlanItem] = []

    for spec in specs:
        name, _ = parse_app_spec(spec)
        is_explicit = name in explicit_names
        try:
            manifest = discover_manifest(spec)
        except Exception as exc:  # noqa: BLE001
            _record_or_raise(
                target_host,
                plugin_id=name,
                spec=spec,
                stage="manifest",
                error=exc,
                is_explicit=is_explicit,
                strict_explicit=strict_explicit,
            )
            continue

        if manifest is not None:
            incompat = check_manifest_compatibility(manifest)
            if incompat is not None:
                _record_or_raise(
                    target_host,
                    plugin_id=manifest.id,
                    spec=spec,
                    stage="compatibility",
                    error=incompat,
                    is_explicit=is_explicit,
                    strict_explicit=strict_explicit,
                )
                continue
            if environment not in manifest.environments:
                logger.info(
                    "[plugin] 插件 {} 不适用于当前环境 {}，跳过",
                    manifest.id,
                    environment,
                )
                continue
            candidates.append(
                PluginPlanItem(
                    spec=spec,
                    id=manifest.id,
                    is_explicit=is_explicit,
                    manifest=manifest,
                )
            )
            continue

        try:
            hooks = load_app(spec)
        except Exception as exc:  # noqa: BLE001
            _record_or_raise(
                target_host,
                plugin_id=name,
                spec=spec,
                stage="load",
                error=exc,
                is_explicit=is_explicit,
                strict_explicit=strict_explicit,
            )
            continue

        candidates.append(
            PluginPlanItem(
                spec=spec,
                id=hooks.id or name,
                is_explicit=is_explicit,
                legacy_hooks=hooks,
            )
        )

    already_loaded = set(target_host.app_ids())
    # 在非严格自动发现模式下，剔除缺失硬依赖的插件及其下游依赖者。
    valid = list(candidates)
    while True:
        available = already_loaded | {item.id for item in valid if item.id}
        dropped = False
        kept: list[PluginPlanItem] = []
        for item in valid:
            reqs = (
                item.manifest.requires
                if item.manifest is not None
                else item.legacy_hooks.requires_app_ids
                if item.legacy_hooks is not None
                else ()
            )
            missing = [req for req in reqs if req not in available]
            if missing:
                _record_or_raise(
                    target_host,
                    plugin_id=item.id,
                    spec=item.spec,
                    stage="dependency",
                    error=RuntimeError(
                        f"插件 {item.id!r} 依赖尚未加载的插件: "
                        f"{', '.join(missing)}；请先加载依赖插件"
                    ),
                    is_explicit=item.is_explicit,
                    strict_explicit=strict_explicit,
                )
                dropped = True
                continue
            kept.append(item)
        valid = kept
        if not dropped:
            break

    ordered = order_plugins_by_dependencies(
        valid,
        get_id=lambda item: item.id,
        get_requires=lambda item: (
            item.manifest.requires
            if item.manifest is not None
            else item.legacy_hooks.requires_app_ids
            if item.legacy_hooks is not None
            else ()
        ),
        get_after=lambda item: item.manifest.after if item.manifest is not None else (),
        already_loaded=already_loaded,
    )
    return PluginPlan(environment=environment, items=tuple(ordered))


def preload_plugin_i18n(plan: PluginPlan) -> None:
    """在导入任何插件业务代码前加载插件词表。"""
    from ...i18n import load_app_i18n

    for item in plan.items:
        directory: Path | None = None
        if item.manifest is not None and item.manifest.i18n_dir:
            if item.manifest.source == "external_zip":
                _ensure_mounted(item)
                from . import _DEFAULT_PLUGINS_ROOT

                directory = _DEFAULT_PLUGINS_ROOT / item.id / item.manifest.i18n_dir
            elif item.manifest.root_path is not None:
                directory = item.manifest.root_path / item.manifest.i18n_dir
        elif item.legacy_hooks is not None:
            directory = item.legacy_hooks.i18n_directory
        try:
            load_app_i18n(item.id, directory=directory)
        except Exception:  # noqa: BLE001
            logger.exception("[i18n] 预加载插件词表失败: {}", item.id)


def load_core_plugins(
    plan: PluginPlan,
    *,
    host: PluginHost | None = None,
    strict_explicit: bool = True,
) -> list[AppHooks]:
    """阶段 B：按拓扑序装配全部插件的核心能力（零 Qt 依赖）。"""
    from . import get_plugin_host

    target_host = host or get_plugin_host()
    for item in plan.items:
        logger.info("加载插件: {}", item.spec)
        if item.manifest is not None and item.manifest.entrypoints.core:
            try:
                _ensure_mounted(item)
                if item.manifest.entrypoints.config_policy:
                    cfg_fn = _resolve_callable(item.manifest.entrypoints.config_policy)
                    cfg_fn(ConfigPolicyRegistrar(item.manifest.id))
                fn = _resolve_callable(item.manifest.entrypoints.core)
                buf = PluginContributionBuffer(plugin_id=item.manifest.id)
                ctx = PluginContext(item.manifest.id, buf, target_host.capabilities)
                fn(ctx)
                loaded = LoadedPlugin(
                    id=item.manifest.id,
                    name=item.manifest.name,
                    version=item.manifest.version,
                    source=item.manifest.source,
                    api_version=item.manifest.plugin_api,
                    manifest=item.manifest,
                )
                target_host.commit_buffer(buf, loaded)
            except Exception as exc:  # noqa: BLE001
                _record_or_raise(
                    target_host,
                    plugin_id=item.id,
                    spec=item.spec,
                    stage="core",
                    error=exc,
                    is_explicit=item.is_explicit,
                    strict_explicit=strict_explicit,
                )
        elif item.legacy_hooks is not None:
            try:
                target_host.register_legacy_hooks(
                    item.legacy_hooks,
                    manifest=item.manifest,
                    source="legacy",
                )
            except Exception as exc:  # noqa: BLE001
                _record_or_raise(
                    target_host,
                    plugin_id=item.id,
                    spec=item.spec,
                    stage="core",
                    error=exc,
                    is_explicit=item.is_explicit,
                    strict_explicit=strict_explicit,
                )
    return list(target_host.hooks())


def load_ui_plugins(
    plan: PluginPlan,
    *,
    host: PluginHost | None = None,
    strict_explicit: bool = True,
) -> None:
    """阶段 C：仅桌面端装配插件的 UI 扩展（在 QApplication 与 i18n 就绪后调用）。"""
    from . import get_plugin_host

    target_host = host or get_plugin_host()
    loaded_ids = set(target_host.app_ids())
    for item in plan.items:
        if item.manifest is None or not item.manifest.entrypoints.ui:
            continue
        if item.manifest.id not in loaded_ids:
            continue
        try:
            _ensure_mounted(item)
            fn = _resolve_callable(item.manifest.entrypoints.ui)
            buf = PluginContributionBuffer(plugin_id=item.manifest.id)
            ui_ctx = PluginUIContext(item.manifest.id, buf, target_host.capabilities)
            fn(ui_ctx)
            target_host.commit_ui_buffer(item.manifest.id, buf)
        except Exception as exc:  # noqa: BLE001
            _record_or_raise(
                target_host,
                plugin_id=item.id,
                spec=item.spec,
                stage="ui",
                error=exc,
                is_explicit=item.is_explicit,
                strict_explicit=strict_explicit,
            )
