"""三阶段插件装配规划与执行器（发现/校验 -> i18n/配置策略 -> 核心能力 -> 桌面 UI）。"""
from __future__ import annotations

import importlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loguru import logger

from .contracts import InstalledPluginInfo, LoadedPlugin, PluginManifest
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
    import sys

    from . import (
        _DEFAULT_PLUGINS_ROOT,
        _default_plugin_archive,
        _mount_app,
        builtin_app_ids,
        parse_app_spec,
    )
    from .archive import materialize
    from .bundle import abi_compatible
    from .store import active_managed_plugin_dir

    if item.manifest is not None and not abi_compatible(item.manifest.abi):
        raise RuntimeError(
            f"插件 {item.manifest.id!r} 的 ABI ({item.manifest.abi}) 与当前平台不兼容"
        )

    name, path = parse_app_spec(item.spec)
    mounted_dir: Path | None = None
    if path is not None:
        mounted_dir = path if path.is_absolute() else Path.cwd() / path
        _mount_app(name, path)
    elif name not in builtin_app_ids():
        source_dir = _DEFAULT_PLUGINS_ROOT / name
        if source_dir.is_dir() and (source_dir / "__init__.py").is_file():
            mounted_dir = source_dir
        else:
            managed_dir = active_managed_plugin_dir(name, root=_DEFAULT_PLUGINS_ROOT)
            if managed_dir is not None:
                mounted_dir = managed_dir
                _mount_app(name, managed_dir)
            else:
                archive = _default_plugin_archive(name)
                if archive is not None:
                    mounted_dir = materialize(name, archive, root=_DEFAULT_PLUGINS_ROOT)
                    _mount_app(name, mounted_dir)

    if mounted_dir is not None and item.manifest is not None and item.manifest.vendor_dir:
        vendor_path = mounted_dir / item.manifest.vendor_dir
        if vendor_path.is_dir():
            vendor_str = str(vendor_path)
            if vendor_str not in sys.path:
                # 追加到 sys.path 末尾，保证宿主内置依赖优先级始终高于插件 _vendor
                sys.path.append(vendor_str)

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
    disabled_ids: Iterable[str] = (),
    check_entitlement: Callable[[str], bool] | None = None,
) -> PluginPlan:
    """发现插件清单、校验兼容性与环境、按依赖关系拓扑排序。

    ``disabled_ids`` 优先生效：命中停用列表的插件（含 ``--all-plugins`` 与
    显式 ``-reg``）直接跳过，不导入其 Python 代码；强依赖已停用插件的下游插件
    同样按级联停用正常跳过（不记为故障）。
    """
    from . import (
        _DEFAULT_PLUGINS_ROOT,
        get_plugin_host,
        load_app,
        order_plugins_by_dependencies,
        parse_app_spec,
    )
    from .store import cleanup_pending_gc

    cleanup_pending_gc(root=_DEFAULT_PLUGINS_ROOT)
    target_host = host or get_plugin_host()
    explicit_names = {parse_app_spec(s)[0] for s in explicit_specs}
    disabled_set = {str(x).strip() for x in disabled_ids if str(x).strip()}
    candidates: list[PluginPlanItem] = []

    for spec in specs:
        name, _ = parse_app_spec(spec)
        is_explicit = name in explicit_names
        if name in disabled_set:
            logger.info("[plugin] 跳过已停用插件: {}", name)
            target_host.record_skipped(name, spec, "已由用户配置停用", cause="disabled")
            continue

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
            if manifest.id in disabled_set:
                logger.info("[plugin] 跳过已停用插件: {}", manifest.id)
                target_host.record_skipped(
                    manifest.id, spec, "已由用户配置停用", cause="disabled"
                )
                continue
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
            if manifest.required_features and (
                manifest.source == "managed" or check_entitlement is not None
            ):
                if check_entitlement is not None:
                    ent_check = check_entitlement
                else:
                    from ...core.license import has_feature as ent_check

                missing_feats = [f for f in manifest.required_features if not ent_check(f)]
                if missing_feats:
                    reason = f"需要激活功能: {', '.join(missing_feats)}"
                    logger.info("[plugin] 跳过未授权受管插件 {}（{}）", manifest.id, reason)
                    target_host.record_skipped(
                        manifest.id, spec, reason, cause="entitlement"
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

        hooks_id = hooks.id or name
        if hooks_id in disabled_set:
            logger.info("[plugin] 跳过已停用插件: {}", hooks_id)
            target_host.record_skipped(
                hooks_id, spec, "已由用户配置停用", cause="disabled"
            )
            continue

        candidates.append(
            PluginPlanItem(
                spec=spec,
                id=hooks_id,
                is_explicit=is_explicit,
                legacy_hooks=hooks,
            )
        )

    already_loaded = set(target_host.app_ids())
    disabled_effective = set(disabled_set)
    # 1) 优先处理因前置依赖被停用而级联停用的插件（正常跳过，不抛错、不记故障）。
    # 2) 在非严格自动发现模式下，剔除缺失硬依赖的插件及其下游依赖者。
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
            disabled_reqs = [req for req in reqs if req in disabled_effective]
            if disabled_reqs:
                reason = f"依赖插件已停用: {', '.join(disabled_reqs)}"
                logger.info("[plugin] 跳过插件 {}（{}）", item.id, reason)
                target_host.record_skipped(
                    item.id,
                    item.spec,
                    reason,
                    cause="dependency_disabled",
                )
                if item.id:
                    disabled_effective.add(item.id)
                dropped = True
                continue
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
        elif item.manifest is None and item.legacy_hooks is not None:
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


def inspect_installed_plugins(
    extra_specs: Iterable[str] = (),
    *,
    host: PluginHost | None = None,
) -> tuple[InstalledPluginInfo, ...]:
    """免执行巡检全部已安装插件的只读信息（含已停用插件）。"""
    from . import (
        _DEFAULT_PLUGINS_ROOT,
        _default_plugin_archive,
        builtin_app_ids,
        discover_app_ids,
        get_plugin_host,
        parse_app_spec,
    )

    target_host = host or get_plugin_host()
    loaded_by_id = {item.id: item for item in target_host.loaded_plugins() if item.id}
    hooks_by_id = {item.id: item for item in target_host.hooks() if item.id}
    builtins = set(builtin_app_ids())

    specs_by_id: dict[str, str] = {}
    for app_id in discover_app_ids():
        specs_by_id.setdefault(app_id, app_id)
    for app_id in loaded_by_id:
        specs_by_id.setdefault(app_id, app_id)
    for skipped in target_host.skipped_plugins():
        if not skipped.plugin_id:
            continue
        existing_spec = specs_by_id.get(skipped.plugin_id)
        if existing_spec is None or ("@" not in existing_spec and "@" in skipped.spec):
            specs_by_id[skipped.plugin_id] = skipped.spec or skipped.plugin_id
    for raw_spec in extra_specs:
        try:
            name, _ = parse_app_spec(raw_spec)
        except KeyError:
            continue
        existing_spec = specs_by_id.get(name)
        if existing_spec is None or ("@" not in existing_spec and "@" in raw_spec):
            specs_by_id[name] = raw_spec

    deduped: dict[str, InstalledPluginInfo] = {}

    def _record(info: InstalledPluginInfo) -> None:
        prev = deduped.get(info.id)
        if prev is None:
            deduped[info.id] = info
            return
        # 优先保留带 manifest 或已加载的信息
        prev_score = (1 if prev.manifest is not None else 0) + (1 if prev.id in loaded_by_id else 0)
        new_score = (1 if info.manifest is not None else 0) + (1 if info.id in loaded_by_id else 0)
        if new_score > prev_score:
            deduped[info.id] = info

    for pid, spec in specs_by_id.items():
        manifest: PluginManifest | None = None
        try:
            manifest = discover_manifest(spec)
        except Exception:  # noqa: BLE001
            manifest = None

        if manifest is not None:
            _record(
                InstalledPluginInfo(
                    id=manifest.id,
                    name=manifest.name or manifest.id,
                    version=manifest.version or "0.0.0",
                    source=manifest.source,
                    requires=manifest.requires,
                    after=manifest.after,
                    spec=spec,
                    manifest=manifest,
                )
            )
            continue

        loaded = loaded_by_id.get(pid)
        legacy_hooks = hooks_by_id.get(pid)
        if loaded is not None:
            _record(
                InstalledPluginInfo(
                    id=pid,
                    name=loaded.name or pid,
                    version=loaded.version or "0.0.0",
                    source=loaded.source or ("builtin" if pid in builtins else "legacy"),
                    requires=legacy_hooks.requires_app_ids if legacy_hooks else (),
                    spec=spec,
                    manifest=loaded.manifest,
                )
            )
            continue

        if pid in builtins:
            source = "builtin"
        elif (_DEFAULT_PLUGINS_ROOT / pid / "__init__.py").is_file():
            source = "external_dir"
        elif _default_plugin_archive(pid) is not None:
            source = "external_zip"
        else:
            source = "explicit_path"

        _record(
            InstalledPluginInfo(
                id=pid,
                name=pid,
                version="0.0.0",
                source=source,
                spec=spec,
            )
        )
    return tuple(deduped.values())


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
