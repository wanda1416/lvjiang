"""三阶段插件装配规划与执行器（发现/校验 -> i18n/配置策略 -> 核心能力 -> 桌面 UI）。"""
from __future__ import annotations

import importlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loguru import logger

from .contracts import (
    ControlActionSpec,
    InstalledPluginInfo,
    LoadedPlugin,
    PluginManifest,
    TabContribution,
)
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
    manifest: PluginManifest


@dataclass(frozen=True)
class PluginPlan:
    environment: str
    items: tuple[PluginPlanItem, ...]


def _resolve_symbol(ref: str) -> Any:
    if ":" not in ref:
        raise RuntimeError(f"插件符号引用必须为 'module.path:attr' 形式: {ref!r}")
    mod_path, attr = ref.split(":", 1)
    module = importlib.import_module(mod_path)
    obj = getattr(module, attr, None)
    if obj is None:
        raise RuntimeError(f"插件符号 {ref!r} 不存在")
    return obj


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


class _LazyCallable:
    def __init__(self, target: str) -> None:
        self._target = target
        self._resolved: Callable[..., Any] | None = None

    @property
    def target(self) -> str:
        return self._target

    def resolve(self) -> Callable[..., Any]:
        if self._resolved is None:
            self._resolved = _resolve_callable(self._target)
        return self._resolved

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self.resolve()(*args, **kwargs)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _LazyCallable):
            return self._target == other._target
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self._target)

    def __repr__(self) -> str:
        return f"_LazyCallable({self._target!r})"


def apply_manifest_config_policy(
    manifest: PluginManifest,
    registrar: ConfigPolicyRegistrar,
) -> None:
    """将 ``plugin.toml`` 中的 ``[config_policy]`` 声明写入配置策略注册器。"""
    decl = manifest.config_policy
    for prot in decl.protected_lists:
        registrar.protect_list(prot.path, dict(prot.fields))
    for reg in decl.registry_lists:
        registrar.registry_list(
            reg.path,
            reg.paths,
            identity=dict(reg.identity) if reg.identity else None,
        )
    for rel_path in decl.versioned_files:
        registrar.versioned_file(rel_path)
    for vdir in decl.versioned_dirs:
        registrar.versioned_dir(
            vdir.path,
            vdir.pattern,
            depth=vdir.depth,
            has_content_version=vdir.has_content_version,
        )


def apply_manifest_core(
    manifest: PluginManifest,
    buffer: PluginContributionBuffer,
) -> None:
    """将 ``plugin.toml`` 中的 ``[core]`` 声明填充到核心贡献缓冲（零 Qt 依赖）。"""
    decl = manifest.core
    for wf_name, cls_path in decl.workflows:
        buffer.workflows[wf_name] = cls_path.replace(":", ".")
    for mod in decl.builtin_modules:
        if mod not in buffer.builtin_modules:
            buffer.builtin_modules.append(mod)
    for rec_ref in decl.recognizers:
        cls = _resolve_symbol(rec_ref)
        buffer.recognizer_classes.append(cls)
    for mod in decl.profile_period_modules:
        if mod not in buffer.profile_period_modules:
            buffer.profile_period_modules.append(mod)
    for period in decl.profile_periods:
        buffer.profile_periods.append(
            (period.name, _resolve_callable(period.resolver), period.label)
        )
    for mod in decl.telemetry_modules:
        if mod not in buffer.telemetry_modules:
            buffer.telemetry_modules.append(mod)
    for schema_ref in decl.telemetry_schemas:
        buffer.telemetry_schemas.append(_resolve_symbol(schema_ref))
    buffer.telemetry_disclosures.extend(decl.telemetry_disclosures)
    for mod in decl.sync_document_modules:
        if mod not in buffer.sync_document_modules:
            buffer.sync_document_modules.append(mod)
    for user_doc in decl.sync_user_documents:
        buffer.sync_user_documents.append((user_doc.kind, user_doc.suffix))
    for sess_doc in decl.sync_session_documents:
        buffer.sync_session_documents.append(
            (sess_doc.kind, sess_doc.rel_path, sess_doc.conflict_copy)
        )
    for db_name in decl.offline_database_files:
        if db_name and db_name not in buffer.offline_database_files:
            buffer.offline_database_files.append(db_name)
    for factory_ref in decl.offline_session_files:
        buffer.offline_session_files.append(_LazyCallable(factory_ref))
    if decl.offline_static_session_files:
        static_files = decl.offline_static_session_files

        def _static_session_files(files: tuple[str, ...] = static_files) -> tuple[str, ...]:
            return files

        buffer.offline_session_files.append(_static_session_files)
    for ch_ref in decl.history_channels:
        buffer.history_channels.append(_LazyCallable(ch_ref))
    for action in decl.control_actions:
        buffer.control_actions[action.name] = ControlActionSpec(
            name=action.name,
            handler=_LazyCallable(action.handler),
            summary=action.summary,
            plugin_id=manifest.id,
            headless_supported=action.headless_supported,
        )
    for cb_ref in decl.asset_mutation_listeners:
        buffer.asset_mutation_listeners.append(_LazyCallable(cb_ref))
    for cb_ref in decl.on_startup:
        buffer.startup_callbacks.append(_LazyCallable(cb_ref))
    for cb_ref in decl.on_config_reload:
        buffer.config_reload_callbacks.append(_LazyCallable(cb_ref))
    for cb_ref in decl.on_shutdown:
        buffer.shutdown_callbacks.append(_LazyCallable(cb_ref))


def apply_manifest_ui(
    manifest: PluginManifest,
    buffer: PluginContributionBuffer,
) -> None:
    """将 ``plugin.toml`` 中的 ``[ui]`` 声明填充到桌面 UI 贡献缓冲（回调懒解析）。"""
    decl = manifest.ui
    if decl.branding is not None:
        buffer.branding = decl.branding
    for tab in decl.left_tabs:
        buffer.left_tabs.append(
            TabContribution(
                id=tab.id,
                label=tab.label,
                builder=_LazyCallable(tab.builder),
                order=tab.order,
                plugin_id=manifest.id,
            )
        )
    for tab in decl.right_tabs:
        buffer.right_tabs.append(
            TabContribution(
                id=tab.id,
                label=tab.label,
                builder=_LazyCallable(tab.builder),
                order=tab.order,
                plugin_id=manifest.id,
            )
        )
    for ref in decl.menu_builders:
        buffer.menu_builders.append(_LazyCallable(ref))
    for ref in decl.theme_stylesheets:
        buffer.theme_stylesheet_builders.append(_LazyCallable(ref))
    for ref in decl.on_window_ready:
        buffer.window_ready_callbacks.append(_LazyCallable(ref))
    for ref in decl.on_window_closing:
        buffer.window_close_guards.append(_LazyCallable(ref))
    for ref in decl.on_window_cleanup:
        buffer.window_cleanup_callbacks.append(_LazyCallable(ref))


def _mount_vendor_dir(vendor_path: Path, *, plugin_id: str = "") -> None:
    """将插件自带的 ``_vendor/`` 目录及其安全 ``.pth`` 子目录追加到 ``sys.path`` 末尾。"""
    import json
    import sys

    from .bundle import current_platform_abi
    from .deps import DEPS_STAMP_FILENAME

    resolved_root = vendor_path.resolve()
    stamp_file = resolved_root / DEPS_STAMP_FILENAME
    stamp_abi = ""
    installed_count = 0
    if stamp_file.is_file():
        try:
            stamp_data = json.loads(stamp_file.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[plugin] 插件 {} 的依赖标记文件损坏（{}）：{}",
                plugin_id or resolved_root.parent.name,
                stamp_file.name,
                exc,
            )
        else:
            if isinstance(stamp_data, dict):
                stamp_abi = str(stamp_data.get("abi") or "").strip()
                installed_map = stamp_data.get("installed")
                if isinstance(installed_map, dict):
                    installed_count = len(installed_map)
                has_native = bool(stamp_data.get("has_native_wheels", False))
                current_abi = current_platform_abi()
                if has_native and stamp_abi and stamp_abi != current_abi:
                    msg = (
                        f"插件 {plugin_id or resolved_root.parent.name!r} 的原生依赖 ABI ({stamp_abi}) "
                        f"与当前运行环境 ({current_abi}) 不匹配；请在「插件管理 → 第三方插件」重新安装或更新该插件以重建当前平台依赖"
                    )
                    logger.error("[plugin] {}", msg)
                    raise RuntimeError(msg)

    root_str = str(resolved_root)
    newly_added = False
    if root_str not in sys.path:
        # 追加到 sys.path 末尾，保证宿主内置依赖优先级始终高于插件 _vendor
        sys.path.append(root_str)
        newly_added = True

    for pth_file in sorted(resolved_root.glob("*.pth"), key=lambda p: p.name.lower()):
        if pth_file.is_symlink() or not pth_file.is_file():
            continue
        try:
            lines = pth_file.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for raw_line in lines:
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            # 安全拦截：绝不执行 .pth 中的任何 import 语句
            if line.startswith(("import ", "import\t")):
                logger.warning("[plugin] 跳过不安全的 .pth 代码行 ({}): {}", pth_file.name, line[:60])
                continue
            if Path(line).is_absolute():
                continue
            candidate = (resolved_root / line).resolve()
            if not candidate.is_relative_to(resolved_root) or not candidate.is_dir():
                continue
            cand_str = str(candidate)
            if cand_str not in sys.path:
                sys.path.append(cand_str)

    if newly_added:
        logger.info(
            "[plugin] 已挂载插件 {} 依赖目录（deps={}, abi={}）",
            plugin_id or resolved_root.parent.name,
            installed_count,
            stamp_abi or "prebundled",
        )


def _ensure_mounted(item: PluginPlanItem) -> Path | None:
    from . import (
        _DEFAULT_PLUGINS_ROOT,
        _default_plugin_archive,
        _mount_app,
        builtin_app_ids,
        parse_app_spec,
    )
    from .archive import materialize
    from .bundle import abi_compatible
    from .deps import DEFAULT_VENDOR_DIR
    from .store import active_managed_plugin_dir

    if not abi_compatible(item.manifest.abi):
        raise RuntimeError(
            f"插件 {item.manifest.id!r} 的 ABI ({item.manifest.abi}) 与当前平台不兼容"
        )

    name, path = parse_app_spec(item.spec)
    mounted_dir: Path | None = None
    mount_target: Path | None = None
    if path is not None:
        resolved = path if path.is_absolute() else Path.cwd() / path
        if resolved.is_file() and resolved.suffix.lower() == ".zip":
            mounted_dir = materialize(name, resolved, root=resolved.parent)
            mount_target = mounted_dir
        else:
            mounted_dir = resolved
            mount_target = path
    elif item.manifest.source == "managed":
        managed_dir = item.manifest.root_path or active_managed_plugin_dir(
            name, root=_DEFAULT_PLUGINS_ROOT
        )
        if managed_dir is not None:
            mounted_dir = managed_dir
            mount_target = managed_dir
    elif item.manifest.source == "external_zip":
        archive = _default_plugin_archive(name)
        if archive is not None:
            mounted_dir = materialize(name, archive, root=_DEFAULT_PLUGINS_ROOT)
            mount_target = mounted_dir
    elif item.manifest.source == "external_dir":
        source_dir = _DEFAULT_PLUGINS_ROOT / name
        if source_dir.is_dir() and (source_dir / "__init__.py").is_file():
            mounted_dir = source_dir
            mount_target = source_dir
    elif name not in builtin_app_ids():
        source_dir = _DEFAULT_PLUGINS_ROOT / name
        if source_dir.is_dir() and (source_dir / "__init__.py").is_file():
            mounted_dir = source_dir
        else:
            managed_dir = active_managed_plugin_dir(name, root=_DEFAULT_PLUGINS_ROOT)
            if managed_dir is not None:
                mounted_dir = managed_dir
                mount_target = managed_dir
            else:
                archive = _default_plugin_archive(name)
                if archive is not None:
                    mounted_dir = materialize(name, archive, root=_DEFAULT_PLUGINS_ROOT)
                    mount_target = mounted_dir

    # 必须先于 _mount_app 挂载 _vendor/，防止插件 __init__.py 顶层 import 依赖时失败
    if mounted_dir is not None:
        vendor_rel = item.manifest.vendor_dir or DEFAULT_VENDOR_DIR
        vendor_path = mounted_dir / vendor_rel
        if vendor_path.is_dir():
            _mount_vendor_dir(vendor_path, plugin_id=item.manifest.id)

    if mount_target is not None:
        _mount_app(name, mount_target)
    return mounted_dir


def _format_failure_context(manifest: PluginManifest | None) -> str:
    if manifest is None:
        return ""
    parts = [
        f"source={manifest.source}",
        f"version={manifest.version or '0.0.0'}",
        f"abi={manifest.abi or 'py3-none-any'}",
    ]
    if manifest.root_path is not None and manifest.root_path.is_dir():
        from .deps import DEFAULT_VENDOR_DIR, DEPS_STAMP_FILENAME

        vendor_rel = manifest.vendor_dir or DEFAULT_VENDOR_DIR
        vendor_dir = manifest.root_path / vendor_rel
        parts.append(f"vendor={'yes' if vendor_dir.is_dir() else 'no'}")
        stamp_file = vendor_dir / DEPS_STAMP_FILENAME
        if stamp_file.is_file():
            parts.append("stamp=yes")
    return ", ".join(parts)


def _record_or_raise(
    host: PluginHost,
    *,
    plugin_id: str,
    spec: str,
    stage: str,
    error: Exception | str,
    is_explicit: bool,
    strict_explicit: bool,
    manifest: PluginManifest | None = None,
) -> None:
    message = str(error)
    ctx = _format_failure_context(manifest)
    recorded = f"{message} [{ctx}]" if ctx else message
    host.record_failure(plugin_id, spec, stage, recorded)
    if is_explicit and strict_explicit:
        if isinstance(error, Exception):
            logger.opt(exception=error).error(
                "[plugin] 显式插件 {} 加载失败（阶段={}, {}）: {}",
                plugin_id or spec,
                stage,
                ctx or "-",
                message,
            )
            raise error
        logger.error(
            "[plugin] 显式插件 {} 加载失败（阶段={}, {}）: {}",
            plugin_id or spec,
            stage,
            ctx or "-",
            message,
        )
        raise RuntimeError(message)
    if isinstance(error, Exception):
        logger.opt(exception=error).error(
            "[plugin] 跳过插件 {}（阶段={}, {}）: {}",
            plugin_id or spec,
            stage,
            ctx or "-",
            message,
        )
    else:
        logger.error(
            "[plugin] 跳过插件 {}（阶段={}, {}）: {}",
            plugin_id or spec,
            stage,
            ctx or "-",
            message,
        )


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
    """发现插件 ``plugin.toml`` 清单、校验兼容性与环境、按依赖关系拓扑排序。

    ``disabled_ids`` 优先生效：命中停用列表的插件（含 ``--all-plugins`` 与
    显式 ``-reg``）直接跳过，不导入其 Python 代码；强依赖已停用插件的下游插件
    同样按级联停用正常跳过（不记为故障）。缺少 ``plugin.toml`` 的插件视为失败。
    """
    from . import (
        _DEFAULT_PLUGINS_ROOT,
        get_plugin_host,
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

        if manifest is None:
            _record_or_raise(
                target_host,
                plugin_id=name,
                spec=spec,
                stage="manifest",
                error=RuntimeError(f"插件 {name!r} 缺少 plugin.toml 清单"),
                is_explicit=is_explicit,
                strict_explicit=strict_explicit,
            )
            continue

        if manifest.id in disabled_set:
            logger.info("[plugin] 跳过已停用插件: {}", manifest.id)
            target_host.record_skipped(
                manifest.id, spec, "已由用户配置停用", cause="disabled"
            )
            continue
        incompat = check_manifest_compatibility(
            manifest,
            host_capabilities=target_host.capability_versions,
        )
        if incompat is not None:
            _record_or_raise(
                target_host,
                plugin_id=manifest.id,
                spec=spec,
                stage="compatibility",
                error=incompat,
                is_explicit=is_explicit,
                strict_explicit=strict_explicit,
                manifest=manifest,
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
            reqs = item.manifest.requires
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
                    manifest=item.manifest,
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
        get_requires=lambda item: item.manifest.requires,
        get_after=lambda item: item.manifest.after,
        already_loaded=already_loaded,
    )
    return PluginPlan(environment=environment, items=tuple(ordered))


def preload_plugin_i18n(plan: PluginPlan) -> None:
    """在导入任何插件业务代码前加载插件词表。"""
    from ...i18n import load_app_i18n

    for item in plan.items:
        directory: Path | None = None
        if item.manifest.i18n_dir:
            if item.manifest.source == "external_zip":
                mounted_dir = _ensure_mounted(item)
                if mounted_dir is not None:
                    directory = mounted_dir / item.manifest.i18n_dir
                else:
                    from . import _DEFAULT_PLUGINS_ROOT

                    directory = _DEFAULT_PLUGINS_ROOT / item.id / item.manifest.i18n_dir
            elif item.manifest.root_path is not None:
                directory = item.manifest.root_path / item.manifest.i18n_dir
        try:
            load_app_i18n(item.id, directory=directory)
        except Exception:  # noqa: BLE001
            logger.exception("[i18n] 预加载插件词表失败: {}", item.id)


def load_core_plugins(
    plan: PluginPlan,
    *,
    host: PluginHost | None = None,
    strict_explicit: bool = True,
) -> list[LoadedPlugin]:
    """阶段 B：按拓扑序装配全部插件的核心能力（零 Qt 依赖）。"""
    from . import get_plugin_host

    target_host = host or get_plugin_host()
    for item in plan.items:
        logger.info("加载插件: {}", item.spec)
        try:
            _ensure_mounted(item)
            cfg_registrar = ConfigPolicyRegistrar(item.manifest.id)
            if not item.manifest.config_policy.is_empty:
                apply_manifest_config_policy(item.manifest, cfg_registrar)
            if item.manifest.entrypoints.config_policy:
                cfg_fn = _resolve_callable(item.manifest.entrypoints.config_policy)
                cfg_fn(cfg_registrar)

            buf = PluginContributionBuffer(plugin_id=item.manifest.id)
            apply_manifest_core(item.manifest, buf)
            if item.manifest.entrypoints.core:
                fn = _resolve_callable(item.manifest.entrypoints.core)
                ctx = PluginContext(item.manifest.id, buf, target_host.capability_versions)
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
                manifest=item.manifest,
            )
    return list(target_host.loaded_plugins())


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
        if loaded is not None:
            _record(
                InstalledPluginInfo(
                    id=pid,
                    name=loaded.name or pid,
                    version=loaded.version or "0.0.0",
                    source=loaded.source or ("builtin" if pid in builtins else "external_dir"),
                    requires=loaded.manifest.requires if loaded.manifest else (),
                    after=loaded.manifest.after if loaded.manifest else (),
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


def inspect_installed_plugin_candidates(
    extra_specs: Iterable[str] = (),
    *,
    host: PluginHost | None = None,
) -> tuple[InstalledPluginInfo, ...]:
    """列举全部已安装插件的全部来源候选（同名插件在不同来源同时存在时会全部返回）。"""
    from . import (
        discover_app_ids,
        get_plugin_host,
        parse_app_spec,
    )
    from .manifest import discover_all_manifests

    target_host = host or get_plugin_host()
    loaded_by_id = {item.id: item for item in target_host.loaded_plugins() if item.id}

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

    results: list[InstalledPluginInfo] = []
    seen_keys: set[tuple[str, str]] = set()

    for pid, spec in specs_by_id.items():
        try:
            manifests = discover_all_manifests(spec)
        except Exception:  # noqa: BLE001
            manifests = ()

        if manifests:
            for manifest in manifests:
                key = (manifest.id, manifest.source)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                results.append(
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
        if loaded is not None:
            key = (pid, loaded.source or "external_dir")
            if key not in seen_keys:
                seen_keys.add(key)
                results.append(
                    InstalledPluginInfo(
                        id=pid,
                        name=loaded.name or pid,
                        version=loaded.version or "0.0.0",
                        source=loaded.source or "external_dir",
                        requires=loaded.manifest.requires if loaded.manifest else (),
                        after=loaded.manifest.after if loaded.manifest else (),
                        spec=spec,
                        manifest=loaded.manifest,
                    )
                )

    return tuple(results)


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
        has_ui_decl = not item.manifest.ui.is_empty
        has_ui_ep = bool(item.manifest.entrypoints.ui)
        if not has_ui_decl and not has_ui_ep:
            continue
        if item.manifest.id not in loaded_ids:
            continue
        try:
            _ensure_mounted(item)
            buf = PluginContributionBuffer(plugin_id=item.manifest.id)
            if has_ui_decl:
                apply_manifest_ui(item.manifest, buf)
            if has_ui_ep:
                fn = _resolve_callable(item.manifest.entrypoints.ui)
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
                manifest=item.manifest,
            )
