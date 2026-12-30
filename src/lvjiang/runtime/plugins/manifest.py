"""插件静态清单（``plugin.toml``）解析、发现与版本兼容性校验。"""
from __future__ import annotations

import ast
import importlib.resources
import zipfile
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from packaging.version import InvalidVersion, Version

from .contracts import (
    DEFAULT_HOST_CAPABILITY_VERSIONS,
    HOST_CAPABILITY_SPECS,
    PLUGIN_API_VERSION,
    ConfigPolicyDecl,
    ControlActionDecl,
    CoreHooksDecl,
    PluginEntrypoints,
    PluginManifest,
    ProfilePeriodDecl,
    ProtectedListDecl,
    RegistryListDecl,
    SyncSessionDocumentDecl,
    SyncUserDocumentDecl,
    TabDecl,
    TelemetryDisclosure,
    UIHooksDecl,
    VersionedDirDecl,
    WindowBranding,
)

MANIFEST_FILENAME = "plugin.toml"


def _strip_toml_comment(line: str) -> str:
    in_quote: str | None = None
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_quote == '"' and ch == "\\":
            escaped = True
            continue
        if in_quote is not None:
            if ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
        elif ch == "#":
            return line[:idx]
    return line


def _split_top_level(text: str, sep: str = ",") -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    in_quote: str | None = None
    escaped = False
    depth = 0
    for ch in text:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if in_quote == '"' and ch == "\\":
            buf.append(ch)
            escaped = True
            continue
        if in_quote is not None:
            buf.append(ch)
            if ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
            buf.append(ch)
        elif ch in "[{":
            depth += 1
            buf.append(ch)
        elif ch in "]}":
            depth -= 1
            buf.append(ch)
        elif ch == sep and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_toml_value(raw: str) -> Any:
    val = raw.strip()
    if val == "true":
        return True
    if val == "false":
        return False
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        return [_parse_toml_value(item) for item in _split_top_level(inner)] if inner else []
    if val.startswith("{") and val.endswith("}"):
        inner = val[1:-1].strip()
        result: dict[str, Any] = {}
        if inner:
            for pair in _split_top_level(inner):
                k, sep, v = pair.partition("=")
                if not sep:
                    raise ValueError(f"无效的 TOML 内联表项: {pair!r}")
                result[k.strip().strip('"').strip("'")] = _parse_toml_value(v)
        return result
    return ast.literal_eval(val)


def _bracket_balance(text: str) -> int:
    depth = 0
    in_quote: str | None = None
    escaped = False
    for ch in text:
        if escaped:
            escaped = False
            continue
        if in_quote == '"' and ch == "\\":
            escaped = True
            continue
        if in_quote is not None:
            if ch == in_quote:
                in_quote = None
            continue
        if ch in ('"', "'"):
            in_quote = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
    return depth


def _parse_fallback_toml(text: str) -> dict[str, Any]:
    """轻量 TOML 兜底解析器（用于 Python 3.10 等无标准库 tomllib 的运行环境）。"""
    root: dict[str, Any] = {}
    current: dict[str, Any] = root
    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        line = _strip_toml_comment(lines[idx]).strip()
        idx += 1
        if not line:
            continue
        if line.startswith("[[") and line.endswith("]]"):
            path = [p.strip().strip('"').strip("'") for p in line[2:-2].split(".")]
            target: dict[str, Any] = root
            for part in path[:-1]:
                nxt = target.setdefault(part, {})
                if isinstance(nxt, list):
                    nxt = nxt[-1]
                target = nxt
            arr = target.setdefault(path[-1], [])
            if not isinstance(arr, list):
                raise ValueError(f"TOML 数组表冲突: {line}")
            entry: dict[str, Any] = {}
            arr.append(entry)
            current = entry
            continue
        if line.startswith("[") and line.endswith("]"):
            path = [p.strip().strip('"').strip("'") for p in line[1:-1].split(".")]
            target = root
            for part in path:
                nxt = target.setdefault(part, {})
                if isinstance(nxt, list):
                    nxt = nxt[-1]
                target = nxt
            current = target
            continue
        key, sep, raw_val = line.partition("=")
        if not sep:
            raise ValueError(f"无法解析的 TOML 行: {line!r}")
        key = key.strip().strip('"').strip("'")
        val_buf = raw_val.strip()
        while _bracket_balance(val_buf) > 0 and idx < len(lines):
            val_buf += " " + _strip_toml_comment(lines[idx]).strip()
            idx += 1
        current[key] = _parse_toml_value(val_buf)
    return root


def loads_toml(text: str) -> dict[str, Any]:
    """优先使用 Python 3.11+ 标准库 ``tomllib``，否则回退到纯 Python 兜底解析器。"""
    try:
        import tomllib
    except ModuleNotFoundError:
        return _parse_fallback_toml(text)
    return tomllib.loads(text)


def _is_valid_app_name(name: str) -> bool:
    return bool(name) and name.isascii() and name.isidentifier() and not name.startswith("_")


def _resolve_module_ref(raw: str, plugin_id: str) -> str:
    """将 ``.sub.mod[:attr]`` 相对引用补全为 ``lvjiang.apps.<plugin_id>.sub.mod[:attr]``。"""
    val = str(raw or "").strip()
    if not val:
        return ""
    if val.startswith("."):
        return f"lvjiang.apps.{plugin_id}{val}"
    return val


def _str_tuple(raw: Any, *, field_name: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError(f"plugin.toml {field_name} 必须是数组")
    return tuple(str(x).strip() for x in raw if str(x).strip())


def _ref_tuple(raw: Any, plugin_id: str, *, field_name: str) -> tuple[str, ...]:
    return tuple(_resolve_module_ref(x, plugin_id) for x in _str_tuple(raw, field_name=field_name))


def _parse_config_policy(raw: Any) -> ConfigPolicyDecl:
    if raw is None:
        return ConfigPolicyDecl()
    if not isinstance(raw, dict):
        raise ValueError("plugin.toml config_policy 必须是表")

    versioned_files = _str_tuple(raw.get("versioned_files"), field_name="config_policy.versioned_files")

    versioned_dirs: list[VersionedDirDecl] = []
    for item in raw.get("versioned_dirs") or ():
        if not isinstance(item, dict):
            raise ValueError("plugin.toml config_policy.versioned_dirs 每项必须是表")
        rel_dir = str(item.get("path") or "").strip()
        pattern = str(item.get("pattern") or "").strip()
        if not rel_dir or not pattern:
            raise ValueError("plugin.toml config_policy.versioned_dirs 缺少 path 或 pattern")
        versioned_dirs.append(
            VersionedDirDecl(
                path=rel_dir,
                pattern=pattern,
                depth=int(item.get("depth", 1)),
                has_content_version=bool(item.get("has_content_version", True)),
            )
        )

    protected_lists: list[ProtectedListDecl] = []
    for item in raw.get("protected_lists") or ():
        if not isinstance(item, dict):
            raise ValueError("plugin.toml config_policy.protected_lists 每项必须是表")
        rel_path = str(item.get("path") or "").strip()
        raw_fields = item.get("fields")
        if not rel_path or not isinstance(raw_fields, dict):
            raise ValueError("plugin.toml config_policy.protected_lists 缺少 path 或 fields 表")
        fields: list[tuple[str, str | None]] = []
        for k, v in raw_fields.items():
            key = str(k).strip()
            if not key:
                continue
            val_str = str(v).strip() if v is not None else ""
            fields.append((key, val_str or None))
        protected_lists.append(ProtectedListDecl(path=rel_path, fields=tuple(fields)))

    registry_lists: list[RegistryListDecl] = []
    for item in raw.get("registry_lists") or ():
        if not isinstance(item, dict):
            raise ValueError("plugin.toml config_policy.registry_lists 每项必须是表")
        rel_path = str(item.get("path") or "").strip()
        paths = _str_tuple(item.get("paths"), field_name="config_policy.registry_lists.paths")
        if not rel_path or not paths:
            raise ValueError("plugin.toml config_policy.registry_lists 缺少 path 或 paths")
        raw_identity = item.get("identity") or {}
        if not isinstance(raw_identity, dict):
            raise ValueError("plugin.toml config_policy.registry_lists.identity 必须是表")
        identity = tuple(
            (str(k).strip(), str(v).strip())
            for k, v in raw_identity.items()
            if str(k).strip() and str(v).strip()
        )
        registry_lists.append(RegistryListDecl(path=rel_path, paths=paths, identity=identity))

    return ConfigPolicyDecl(
        versioned_files=versioned_files,
        versioned_dirs=tuple(versioned_dirs),
        protected_lists=tuple(protected_lists),
        registry_lists=tuple(registry_lists),
    )


def _parse_core_hooks(raw: Any, plugin_id: str) -> CoreHooksDecl:
    if raw is None:
        return CoreHooksDecl()
    if not isinstance(raw, dict):
        raise ValueError("plugin.toml core 必须是表")

    raw_workflows = raw.get("workflows") or {}
    if not isinstance(raw_workflows, dict):
        raise ValueError("plugin.toml core.workflows 必须是表")
    workflows = tuple(
        (str(k).strip(), _resolve_module_ref(str(v), plugin_id))
        for k, v in raw_workflows.items()
        if str(k).strip() and str(v).strip()
    )

    profile_periods: list[ProfilePeriodDecl] = []
    for item in raw.get("profile_periods") or ():
        if not isinstance(item, dict):
            raise ValueError("plugin.toml core.profile_periods 每项必须是表")
        name = str(item.get("name") or "").strip()
        resolver = _resolve_module_ref(str(item.get("resolver") or ""), plugin_id)
        if not name or not resolver:
            raise ValueError("plugin.toml core.profile_periods 缺少 name 或 resolver")
        raw_label = item.get("label")
        label = str(raw_label).strip() if raw_label is not None and str(raw_label).strip() else None
        profile_periods.append(ProfilePeriodDecl(name=name, resolver=resolver, label=label))

    disclosures: list[TelemetryDisclosure] = []
    for item in raw.get("telemetry_disclosures") or ():
        if not isinstance(item, dict):
            raise ValueError("plugin.toml core.telemetry_disclosures 每项必须是表")
        title = str(item.get("title") or "").strip()
        purpose = str(item.get("purpose") or "").strip()
        if not title or not purpose:
            raise ValueError("plugin.toml core.telemetry_disclosures 缺少 title 或 purpose")
        raw_days = item.get("historical_upload_days")
        days = int(raw_days) if raw_days is not None else None
        disclosures.append(
            TelemetryDisclosure(
                title=title,
                purpose=purpose,
                collected=_str_tuple(item.get("collected"), field_name="telemetry_disclosures.collected"),
                excluded=_str_tuple(item.get("excluded"), field_name="telemetry_disclosures.excluded"),
                schema_names=_str_tuple(item.get("schema_names"), field_name="telemetry_disclosures.schema_names"),
                historical_upload_days=days,
            )
        )

    sync_user_docs: list[SyncUserDocumentDecl] = []
    for item in raw.get("sync_user_documents") or ():
        if not isinstance(item, dict):
            raise ValueError("plugin.toml core.sync_user_documents 每项必须是表")
        kind = str(item.get("kind") or "").strip()
        suffix = str(item.get("suffix") or "").strip()
        if not kind or not suffix:
            raise ValueError("plugin.toml core.sync_user_documents 缺少 kind 或 suffix")
        sync_user_docs.append(SyncUserDocumentDecl(kind=kind, suffix=suffix))

    sync_session_docs: list[SyncSessionDocumentDecl] = []
    for item in raw.get("sync_session_documents") or ():
        if not isinstance(item, dict):
            raise ValueError("plugin.toml core.sync_session_documents 每项必须是表")
        kind = str(item.get("kind") or "").strip()
        rel_path = str(item.get("rel_path") or "").strip()
        if not kind or not rel_path:
            raise ValueError("plugin.toml core.sync_session_documents 缺少 kind 或 rel_path")
        sync_session_docs.append(
            SyncSessionDocumentDecl(
                kind=kind,
                rel_path=rel_path,
                conflict_copy=bool(item.get("conflict_copy", True)),
            )
        )

    raw_offline = raw.get("offline") or {}
    if not isinstance(raw_offline, dict):
        raise ValueError("plugin.toml core.offline 必须是表")
    offline_db_files = _str_tuple(raw_offline.get("database_files"), field_name="core.offline.database_files")
    offline_session_files = _ref_tuple(
        raw_offline.get("session_files"), plugin_id, field_name="core.offline.session_files"
    )
    offline_static_session_files = _str_tuple(
        raw_offline.get("static_session_files"), field_name="core.offline.static_session_files"
    )

    raw_history = raw.get("history") or {}
    if not isinstance(raw_history, dict):
        raise ValueError("plugin.toml core.history 必须是表")
    history_channels = _ref_tuple(
        raw_history.get("channels"), plugin_id, field_name="core.history.channels"
    )

    control_actions: list[ControlActionDecl] = []
    for item in raw.get("control_actions") or ():
        if not isinstance(item, dict):
            raise ValueError("plugin.toml core.control_actions 每项必须是表")
        name = str(item.get("name") or "").strip()
        handler = _resolve_module_ref(str(item.get("handler") or ""), plugin_id)
        if not name or not handler:
            raise ValueError("plugin.toml core.control_actions 缺少 name 或 handler")
        control_actions.append(
            ControlActionDecl(
                name=name,
                handler=handler,
                summary=str(item.get("summary") or "").strip(),
                headless_supported=bool(item.get("headless_supported", True)),
            )
        )

    raw_lifecycle = raw.get("lifecycle") or {}
    if not isinstance(raw_lifecycle, dict):
        raise ValueError("plugin.toml core.lifecycle 必须是表")

    return CoreHooksDecl(
        workflows=workflows,
        builtin_modules=_ref_tuple(raw.get("builtin_modules"), plugin_id, field_name="core.builtin_modules"),
        recognizers=_ref_tuple(raw.get("recognizers"), plugin_id, field_name="core.recognizers"),
        profile_period_modules=_ref_tuple(
            raw.get("profile_period_modules"), plugin_id, field_name="core.profile_period_modules"
        ),
        profile_periods=tuple(profile_periods),
        telemetry_modules=_ref_tuple(
            raw.get("telemetry_modules"), plugin_id, field_name="core.telemetry_modules"
        ),
        telemetry_schemas=_ref_tuple(
            raw.get("telemetry_schemas"), plugin_id, field_name="core.telemetry_schemas"
        ),
        telemetry_disclosures=tuple(disclosures),
        sync_document_modules=_ref_tuple(
            raw.get("sync_document_modules"), plugin_id, field_name="core.sync_document_modules"
        ),
        sync_user_documents=tuple(sync_user_docs),
        sync_session_documents=tuple(sync_session_docs),
        offline_database_files=offline_db_files,
        offline_session_files=offline_session_files,
        offline_static_session_files=offline_static_session_files,
        history_channels=history_channels,
        control_actions=tuple(control_actions),
        asset_mutation_listeners=_ref_tuple(
            raw.get("asset_mutation_listeners"),
            plugin_id,
            field_name="core.asset_mutation_listeners",
        ),
        on_startup=_ref_tuple(raw_lifecycle.get("on_startup"), plugin_id, field_name="core.lifecycle.on_startup"),
        on_config_reload=_ref_tuple(
            raw_lifecycle.get("on_config_reload"), plugin_id, field_name="core.lifecycle.on_config_reload"
        ),
        on_shutdown=_ref_tuple(raw_lifecycle.get("on_shutdown"), plugin_id, field_name="core.lifecycle.on_shutdown"),
    )


def _parse_tabs(raw: Any, plugin_id: str, *, field_name: str) -> tuple[TabDecl, ...]:
    tabs: list[TabDecl] = []
    for item in raw or ():
        if not isinstance(item, dict):
            raise ValueError(f"plugin.toml {field_name} 每项必须是表")
        tab_id = str(item.get("id") or "").strip()
        label = str(item.get("label") or "").strip()
        builder = _resolve_module_ref(str(item.get("builder") or ""), plugin_id)
        if not tab_id or not label or not builder:
            raise ValueError(f"plugin.toml {field_name} 缺少 id、label 或 builder")
        tabs.append(
            TabDecl(
                id=tab_id,
                label=label,
                builder=builder,
                order=int(item.get("order", 100)),
            )
        )
    return tuple(tabs)


def _parse_ui_hooks(raw: Any, plugin_id: str) -> UIHooksDecl:
    if raw is None:
        return UIHooksDecl()
    if not isinstance(raw, dict):
        raise ValueError("plugin.toml ui 必须是表")

    branding: WindowBranding | None = None
    raw_branding = raw.get("branding")
    if raw_branding is not None:
        if not isinstance(raw_branding, dict):
            raise ValueError("plugin.toml ui.branding 必须是表")
        title = str(raw_branding.get("title") or "").strip()
        if not title:
            raise ValueError("plugin.toml ui.branding 缺少 title")
        branding = WindowBranding(
            title=title,
            priority=int(raw_branding.get("priority", 0)),
            short_name=str(raw_branding.get("short_name") or "").strip(),
            include_version=bool(raw_branding.get("include_version", True)),
            plugin_id=plugin_id,
        )

    raw_lifecycle = raw.get("lifecycle") or {}
    if not isinstance(raw_lifecycle, dict):
        raise ValueError("plugin.toml ui.lifecycle 必须是表")

    return UIHooksDecl(
        branding=branding,
        left_tabs=_parse_tabs(raw.get("left_tabs"), plugin_id, field_name="ui.left_tabs"),
        right_tabs=_parse_tabs(raw.get("right_tabs"), plugin_id, field_name="ui.right_tabs"),
        menu_builders=_ref_tuple(raw.get("menu_builders"), plugin_id, field_name="ui.menu_builders"),
        theme_stylesheets=_ref_tuple(
            raw.get("theme_stylesheets"), plugin_id, field_name="ui.theme_stylesheets"
        ),
        on_window_ready=_ref_tuple(
            raw_lifecycle.get("on_window_ready"), plugin_id, field_name="ui.lifecycle.on_window_ready"
        ),
        on_window_closing=_ref_tuple(
            raw_lifecycle.get("on_window_closing"), plugin_id, field_name="ui.lifecycle.on_window_closing"
        ),
        on_window_cleanup=_ref_tuple(
            raw_lifecycle.get("on_window_cleanup"), plugin_id, field_name="ui.lifecycle.on_window_cleanup"
        ),
    )


def _parse_required_capabilities(raw: Any) -> tuple[tuple[str, int], ...]:
    """解析 ``required_capabilities``：支持 ``["cap"]`` 与 ``{cap = 1}`` 两种写法。"""
    if raw is None:
        return ()
    result: dict[str, int] = {}
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, str) or not item.strip():
                raise ValueError(f"plugin.toml required_capabilities 列表项必须是非空字符串: {item!r}")
            name = item.strip()
            result.setdefault(name, 1)
        return tuple(result.items())
    if isinstance(raw, dict):
        for key, value in raw.items():
            name = str(key or "").strip()
            if not name:
                raise ValueError("plugin.toml required_capabilities 键名不能为空")
            if type(value) is not int or value < 1:
                raise ValueError(
                    f"plugin.toml required_capabilities.{name} 版本必须是 >= 1 的整数: {value!r}"
                )
            result[name] = value
        return tuple(result.items())
    raise ValueError("plugin.toml required_capabilities 必须是字符串列表或表")


def _parse_plugin_subdir(raw: Any, *, field_name: str) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    normalized = text.rstrip("/")
    if (
        not normalized
        or normalized.startswith("/")
        or "\\" in normalized
        or ":" in normalized
        or normalized in {".", ".."}
    ):
        raise ValueError(f"plugin.toml {field_name} 必须是插件内的相对子目录: {raw!r}")
    from .bundle import safe_plugin_path

    if not safe_plugin_path(normalized):
        raise ValueError(f"plugin.toml {field_name} 包含不安全路径: {raw!r}")
    return normalized


def parse_manifest_toml(
    text: str,
    *,
    root_path: Path | None = None,
    source: str = "external_dir",
) -> PluginManifest:
    """解析 ``plugin.toml`` 文本为 ``PluginManifest``。"""
    data = loads_toml(text)
    if not isinstance(data, dict):
        raise ValueError("plugin.toml 顶层必须是表")

    raw_id = str(data.get("id") or "").strip()
    if not _is_valid_app_name(raw_id):
        raise ValueError(f"plugin.toml 缺少合法插件 id: {raw_id!r}")
    from ...core.paths import RESERVED_PLUGIN_SESSION_IDS

    if raw_id.startswith("_") or raw_id in RESERVED_PLUGIN_SESSION_IDS:
        raise ValueError(f"plugin.toml 插件 id 命中宿主保留名: {raw_id!r}")

    schema_version = int(data.get("schema_version", 1))
    if schema_version not in (1, 2):
        raise ValueError(f"不支持的 plugin.toml schema_version: {schema_version}")

    raw_ep = data.get("entrypoints") or {}
    if not isinstance(raw_ep, dict):
        raise ValueError("plugin.toml entrypoints 必须是表")

    entrypoints = PluginEntrypoints(
        config_policy=_resolve_module_ref(str(raw_ep.get("config_policy") or ""), raw_id),
        core=_resolve_module_ref(str(raw_ep.get("core") or ""), raw_id),
        ui=_resolve_module_ref(str(raw_ep.get("ui") or ""), raw_id),
    )

    requires = _str_tuple(data.get("requires"), field_name="requires")
    after = _str_tuple(data.get("after"), field_name="after")
    raw_envs = data.get("environments")
    if raw_envs is None:
        environments: tuple[str, ...] = ("desktop", "headless", "ondevice")
    else:
        environments = _str_tuple(raw_envs, field_name="environments")

    raw_i18n = data.get("i18n_dir")
    i18n_dir = str(raw_i18n).strip() if raw_i18n is not None and str(raw_i18n).strip() else None

    vendor_dir = _parse_plugin_subdir(data.get("vendor_dir"), field_name="vendor_dir")
    wheel_dir = _parse_plugin_subdir(data.get("wheel_dir"), field_name="wheel_dir")

    tier = str(data.get("tier") or "public").strip().lower()
    if tier not in {"public", "member"}:
        raise ValueError(f"plugin.toml 的 tier 必须是 'public' 或 'member': {tier!r}")

    required_features = _str_tuple(data.get("required_features"), field_name="required_features")
    required_capabilities = _parse_required_capabilities(data.get("required_capabilities"))
    abi = str(data.get("abi") or "py3-none-any").strip() or "py3-none-any"

    config_policy = _parse_config_policy(data.get("config_policy"))
    core_hooks = _parse_core_hooks(data.get("core"), raw_id)
    ui_hooks = _parse_ui_hooks(data.get("ui"), raw_id)

    return PluginManifest(
        id=raw_id,
        name=str(data.get("name") or raw_id).strip(),
        version=str(data.get("version") or "0.0.0").strip(),
        plugin_api=int(data.get("plugin_api", PLUGIN_API_VERSION)),
        min_host_version=str(data.get("min_host_version") or "").strip(),
        max_host_version_exclusive=str(data.get("max_host_version_exclusive") or "").strip(),
        summary=str(data.get("summary") or "").strip(),
        tier=tier,
        required_features=required_features,
        required_capabilities=required_capabilities,
        abi=abi,
        vendor_dir=vendor_dir,
        wheel_dir=wheel_dir,
        requires=requires,
        after=after,
        environments=environments,
        i18n_dir=i18n_dir,
        entrypoints=entrypoints,
        config_policy=config_policy,
        core=core_hooks,
        ui=ui_hooks,
        root_path=root_path,
        source=source,
    )


def _read_zip_manifest(archive: Path, name: str) -> PluginManifest | None:
    try:
        with zipfile.ZipFile(archive) as bundle:
            candidates = (f"{name}/{MANIFEST_FILENAME}", MANIFEST_FILENAME)
            for member in candidates:
                try:
                    raw = bundle.read(member).decode("utf-8")
                except KeyError:
                    continue
                return parse_manifest_toml(raw, root_path=archive, source="external_zip")
    except (OSError, zipfile.BadZipFile, UnicodeDecodeError):
        return None
    return None


def _preferred_source_for(name: str) -> str | None:
    try:
        from ...core.config.session import load_preferred_plugin_sources

        return load_preferred_plugin_sources().get(name)
    except Exception:  # noqa: BLE001
        return None


def discover_all_manifests(spec: str) -> tuple[PluginManifest, ...]:
    """列举同一插件 ID 在全部可用来源中的静态清单（按默认优先级排序，不去重来源）。"""
    from . import (
        _DEFAULT_PLUGINS_ROOT,
        APPS_PACKAGE,
        _default_plugin_archive,
        builtin_app_ids,
        parse_app_spec,
    )

    name, path = parse_app_spec(spec)
    if path is not None:
        target = path if path.is_absolute() else Path.cwd() / path
        if target.is_file() and target.suffix.lower() == ".zip":
            zip_manifest = _read_zip_manifest(target, name)
            if zip_manifest is not None:
                return (zip_manifest,)
            return ()
        manifest_file = target / MANIFEST_FILENAME
        if manifest_file.is_file():
            return (
                parse_manifest_toml(
                    manifest_file.read_text(encoding="utf-8"),
                    root_path=target,
                    source="explicit_path",
                ),
            )
        return ()

    found: list[PluginManifest] = []

    if name in builtin_app_ids():
        try:
            pkg_root = importlib.resources.files(f"{APPS_PACKAGE}.{name}")
            manifest_res = pkg_root.joinpath(MANIFEST_FILENAME)
            if manifest_res.is_file():
                root_path = Path(str(pkg_root)) if isinstance(pkg_root, Path) else None
                found.append(
                    parse_manifest_toml(
                        manifest_res.read_text(encoding="utf-8"),
                        root_path=root_path,
                        source="builtin",
                    )
                )
        except (ModuleNotFoundError, FileNotFoundError, OSError):
            pass

    default_dir = _DEFAULT_PLUGINS_ROOT / name
    manifest_file = default_dir / MANIFEST_FILENAME
    if manifest_file.is_file():
        found.append(
            parse_manifest_toml(
                manifest_file.read_text(encoding="utf-8"),
                root_path=default_dir,
                source="external_dir",
            )
        )

    from .store import active_managed_plugin_dir

    managed_dir = active_managed_plugin_dir(name, root=_DEFAULT_PLUGINS_ROOT)
    if managed_dir is not None:
        managed_manifest = managed_dir / MANIFEST_FILENAME
        if managed_manifest.is_file():
            found.append(
                parse_manifest_toml(
                    managed_manifest.read_text(encoding="utf-8"),
                    root_path=managed_dir,
                    source="managed",
                )
            )

    archive = _default_plugin_archive(name)
    if archive is not None:
        zip_manifest = _read_zip_manifest(archive, name)
        if zip_manifest is not None:
            found.append(zip_manifest)

    return tuple(found)


def discover_manifest(
    spec: str,
    *,
    preferred_source: str | None = None,
) -> PluginManifest | None:
    """在不执行插件 Python 代码的前提下读取 ``plugin.toml``。

    同名插件存在多个来源时，优先返回 ``preferred_source``（未显式传入时读取
    ``session.json`` 的 ``plugins.preferred_sources``）；未命中时回退默认优先级。
    """
    candidates = discover_all_manifests(spec)
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]

    from . import parse_app_spec

    name, path = parse_app_spec(spec)
    if path is not None:
        return candidates[0]

    wanted = preferred_source if preferred_source is not None else _preferred_source_for(name)
    if wanted:
        for item in candidates:
            if item.source == wanted:
                return item
    return candidates[0]


def _current_host_version() -> str:
    try:
        from ..._version import __version__

        return str(__version__ or "")
    except Exception:  # noqa: BLE001
        return ""


def _normalize_host_capabilities(
    host_capabilities: Mapping[str, int] | Iterable[str] | None,
) -> dict[str, int]:
    if host_capabilities is None:
        return dict(DEFAULT_HOST_CAPABILITY_VERSIONS)
    if isinstance(host_capabilities, Mapping):
        return {str(k): int(v) for k, v in host_capabilities.items()}
    return {str(k): 1 for k in host_capabilities}


def check_manifest_compatibility(
    manifest: PluginManifest,
    *,
    host_version: str | None = None,
    host_capabilities: Mapping[str, int] | Iterable[str] | None = None,
) -> str | None:
    """检查插件清单与当前宿主 API / 版本 / 挂载点能力的兼容性。不兼容时返回中文原因。"""
    if manifest.plugin_api < 1 or manifest.plugin_api > PLUGIN_API_VERSION:
        return (
            f"插件 {manifest.id!r} 需要 plugin_api={manifest.plugin_api}，"
            f"当前宿主仅支持 1..{PLUGIN_API_VERSION}"
        )

    current = _current_host_version() if host_version is None else host_version
    if manifest.min_host_version and current and current != "0.0.0.dev0":
        try:
            if Version(current) < Version(manifest.min_host_version):
                return (
                    f"插件 {manifest.id!r} 要求宿主版本 >= {manifest.min_host_version}，"
                    f"当前版本为 {current}"
                )
        except InvalidVersion:
            return (
                f"插件 {manifest.id!r} 的 min_host_version={manifest.min_host_version!r} 无效"
            )

    if manifest.max_host_version_exclusive and current and current != "0.0.0.dev0":
        try:
            if Version(current) >= Version(manifest.max_host_version_exclusive):
                return (
                    f"插件 {manifest.id!r} 仅支持宿主版本 < {manifest.max_host_version_exclusive}，"
                    f"当前版本为 {current}"
                )
        except InvalidVersion:
            return (
                f"插件 {manifest.id!r} 的 max_host_version_exclusive="
                f"{manifest.max_host_version_exclusive!r} 无效"
            )

    if manifest.required_capabilities:
        cap_versions = _normalize_host_capabilities(host_capabilities)
        for cap_name, req_ver in manifest.required_capabilities:
            actual_ver = cap_versions.get(cap_name)
            if actual_ver is None:
                spec = HOST_CAPABILITY_SPECS.get(cap_name)
                since_hint = f"（宿主 >= {spec.since_host}）" if spec else ""
                return (
                    f"插件 {manifest.id!r} 需要宿主挂载点 {cap_name!r} >= v{req_ver}"
                    f"{since_hint}，当前宿主未提供"
                )
            if actual_ver < req_ver:
                return (
                    f"插件 {manifest.id!r} 需要宿主挂载点 {cap_name!r} >= v{req_ver}，"
                    f"当前宿主仅提供 v{actual_ver}"
                )
    return None
