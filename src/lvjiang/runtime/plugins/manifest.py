"""插件静态清单（``plugin.toml``）解析、发现与版本兼容性校验。"""
from __future__ import annotations

import ast
import importlib.resources
import zipfile
from pathlib import Path
from typing import Any

from packaging.version import InvalidVersion, Version

from .contracts import PLUGIN_API_VERSION, PluginEntrypoints, PluginManifest

MANIFEST_FILENAME = "plugin.toml"


def _strip_toml_comment(line: str) -> str:
    """剥离 TOML 行尾 `#` 注释，保留引号字符串内的 `#`。"""
    in_quote: str | None = None
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quote == '"':
            escaped = True
            continue
        if ch in ('"', "'"):
            if in_quote is None:
                in_quote = ch
            elif in_quote == ch:
                in_quote = None
            continue
        if ch == "#" and in_quote is None:
            return line[:idx]
    return line


def _parse_toml_value(raw: str) -> Any:
    """解析 plugin.toml 常用的标量与数组值（Python 3.10 无 tomllib 时的回退）。"""
    val = raw.strip()
    if val == "true":
        return True
    if val == "false":
        return False
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        items: list[Any] = []
        buf: list[str] = []
        in_quote: str | None = None
        escaped = False
        for ch in inner:
            if escaped:
                buf.append(ch)
                escaped = False
                continue
            if ch == "\\" and in_quote == '"':
                buf.append(ch)
                escaped = True
                continue
            if ch in ('"', "'"):
                if in_quote is None:
                    in_quote = ch
                elif in_quote == ch:
                    in_quote = None
                buf.append(ch)
                continue
            if ch == "," and in_quote is None:
                part = "".join(buf).strip()
                if part:
                    items.append(_parse_toml_value(part))
                buf.clear()
                continue
            buf.append(ch)
        tail = "".join(buf).strip()
        if tail:
            items.append(_parse_toml_value(tail))
        return items
    try:
        return ast.literal_eval(val)
    except (SyntaxError, ValueError) as exc:
        raise ValueError(f"无法解析 TOML 值: {val!r}") from exc


def _parse_simple_toml(text: str) -> dict[str, Any]:
    """轻量 TOML 解析回退：供 Python 3.10（Android Chaquopy）解析 plugin.toml。"""
    root: dict[str, Any] = {}
    current: dict[str, Any] = root
    pending_key: str | None = None
    pending_buf: list[str] = []
    bracket_depth = 0

    def _commit_assignment(key: str, raw_val: str) -> None:
        clean_key = key.strip()
        if (clean_key.startswith('"') and clean_key.endswith('"')) or (
            clean_key.startswith("'") and clean_key.endswith("'")
        ):
            clean_key = str(ast.literal_eval(clean_key))
        current[clean_key] = _parse_toml_value(raw_val)

    for raw_line in text.splitlines():
        line = _strip_toml_comment(raw_line).strip()
        if not line:
            continue
        if pending_key is not None:
            pending_buf.append(line)
            bracket_depth += line.count("[") - line.count("]")
            if bracket_depth <= 0:
                _commit_assignment(pending_key, " ".join(pending_buf))
                pending_key = None
                pending_buf.clear()
                bracket_depth = 0
            continue
        if line.startswith("[") and line.endswith("]"):
            sec_path = [p.strip() for p in line[1:-1].split(".") if p.strip()]
            if not sec_path:
                raise ValueError(f"无效 TOML 表头: {line!r}")
            target = root
            for part in sec_path:
                node = target.setdefault(part, {})
                if not isinstance(node, dict):
                    raise ValueError(f"TOML 键冲突: {part!r}")
                target = node
            current = target
            continue
        if "=" not in line:
            raise ValueError(f"无效 TOML 语句: {line!r}")
        key, rhs = line.split("=", 1)
        rhs = rhs.strip()
        depth = rhs.count("[") - rhs.count("]")
        if depth > 0:
            pending_key = key
            pending_buf = [rhs]
            bracket_depth = depth
        else:
            _commit_assignment(key, rhs)

    if pending_key is not None:
        raise ValueError(f"TOML 数组未闭合: {pending_key.strip()!r}")
    return root


def _loads_toml(text: str) -> dict[str, Any]:
    """优先使用 Python 3.11+ 标准库 ``tomllib``，Python 3.10（Android）回退到轻量解析器。"""
    try:
        import tomllib

        return tomllib.loads(text)
    except ModuleNotFoundError:
        return _parse_simple_toml(text)


def _is_valid_app_name(name: str) -> bool:
    return bool(name) and name.isascii() and name.isidentifier() and not name.startswith("_")


def parse_manifest_toml(
    text: str,
    *,
    root_path: Path | None = None,
    source: str = "external_dir",
) -> PluginManifest:
    """解析 ``plugin.toml`` 文本为 ``PluginManifest``。"""
    data = _loads_toml(text)
    if not isinstance(data, dict):
        raise ValueError("plugin.toml 顶层必须是表")

    raw_id = str(data.get("id") or "").strip()
    if not _is_valid_app_name(raw_id):
        raise ValueError(f"plugin.toml 缺少合法插件 id: {raw_id!r}")

    schema_version = int(data.get("schema_version", 1))
    if schema_version != 1:
        raise ValueError(f"不支持的 plugin.toml schema_version: {schema_version}")

    raw_ep = data.get("entrypoints") or {}
    if not isinstance(raw_ep, dict):
        raise ValueError("plugin.toml entrypoints 必须是表")

    entrypoints = PluginEntrypoints(
        config_policy=str(raw_ep.get("config_policy") or "").strip(),
        core=str(raw_ep.get("core") or "").strip(),
        ui=str(raw_ep.get("ui") or "").strip(),
    )

    requires = tuple(str(x).strip() for x in (data.get("requires") or ()) if str(x).strip())
    after = tuple(str(x).strip() for x in (data.get("after") or ()) if str(x).strip())
    raw_envs = data.get("environments")
    if raw_envs is None:
        environments: tuple[str, ...] = ("desktop", "headless", "ondevice")
    else:
        environments = tuple(str(x).strip() for x in raw_envs if str(x).strip())

    raw_i18n = data.get("i18n_dir")
    i18n_dir = str(raw_i18n).strip() if raw_i18n is not None and str(raw_i18n).strip() else None

    raw_vendor = data.get("vendor_dir")
    vendor_dir = str(raw_vendor).strip() if raw_vendor is not None and str(raw_vendor).strip() else None

    tier = str(data.get("tier") or "public").strip().lower()
    if tier not in {"public", "member"}:
        raise ValueError(f"plugin.toml 的 tier 必须是 'public' 或 'member': {tier!r}")

    required_features = tuple(
        str(x).strip() for x in (data.get("required_features") or ()) if str(x).strip()
    )
    abi = str(data.get("abi") or "py3-none-any").strip() or "py3-none-any"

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
        abi=abi,
        vendor_dir=vendor_dir,
        requires=requires,
        after=after,
        environments=environments,
        i18n_dir=i18n_dir,
        entrypoints=entrypoints,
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


def discover_manifest(spec: str) -> PluginManifest | None:
    """在不执行插件 Python 代码的前提下读取 ``plugin.toml``。"""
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
        manifest_file = target / MANIFEST_FILENAME
        if manifest_file.is_file():
            return parse_manifest_toml(
                manifest_file.read_text(encoding="utf-8"),
                root_path=target,
                source="explicit_path",
            )
        return None

    if name in builtin_app_ids():
        try:
            pkg_root = importlib.resources.files(f"{APPS_PACKAGE}.{name}")
            manifest_res = pkg_root.joinpath(MANIFEST_FILENAME)
            if manifest_res.is_file():
                root_path = Path(str(pkg_root)) if isinstance(pkg_root, Path) else None
                return parse_manifest_toml(
                    manifest_res.read_text(encoding="utf-8"),
                    root_path=root_path,
                    source="builtin",
                )
        except (ModuleNotFoundError, FileNotFoundError, OSError):
            return None
        return None

    default_dir = _DEFAULT_PLUGINS_ROOT / name
    manifest_file = default_dir / MANIFEST_FILENAME
    if manifest_file.is_file():
        return parse_manifest_toml(
            manifest_file.read_text(encoding="utf-8"),
            root_path=default_dir,
            source="external_dir",
        )

    from .store import active_managed_plugin_dir

    managed_dir = active_managed_plugin_dir(name, root=_DEFAULT_PLUGINS_ROOT)
    if managed_dir is not None:
        managed_manifest = managed_dir / MANIFEST_FILENAME
        if managed_manifest.is_file():
            return parse_manifest_toml(
                managed_manifest.read_text(encoding="utf-8"),
                root_path=managed_dir,
                source="managed",
            )

    archive = _default_plugin_archive(name)
    if archive is not None:
        return _read_zip_manifest(archive, name)
    return None


def _current_host_version() -> str:
    try:
        from ..._version import __version__

        return str(__version__ or "")
    except Exception:  # noqa: BLE001
        return ""


def check_manifest_compatibility(
    manifest: PluginManifest,
    *,
    host_version: str | None = None,
) -> str | None:
    """检查插件清单与当前宿主 API / 版本的兼容性。不兼容时返回中文原因。"""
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
    return None
