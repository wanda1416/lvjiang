"""插件静态清单（``plugin.toml``）解析、发现与版本兼容性校验。"""
from __future__ import annotations

import importlib.resources
import tomllib
import zipfile
from pathlib import Path

from packaging.version import InvalidVersion, Version

from .contracts import PLUGIN_API_VERSION, PluginEntrypoints, PluginManifest

MANIFEST_FILENAME = "plugin.toml"


def _is_valid_app_name(name: str) -> bool:
    return bool(name) and name.isascii() and name.isidentifier() and not name.startswith("_")


def parse_manifest_toml(
    text: str,
    *,
    root_path: Path | None = None,
    source: str = "external_dir",
) -> PluginManifest:
    """解析 ``plugin.toml`` 文本为 ``PluginManifest``。"""
    data = tomllib.loads(text)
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

    return PluginManifest(
        id=raw_id,
        name=str(data.get("name") or raw_id).strip(),
        version=str(data.get("version") or "0.0.0").strip(),
        plugin_api=int(data.get("plugin_api", PLUGIN_API_VERSION)),
        min_host_version=str(data.get("min_host_version") or "").strip(),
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
            resource = importlib.resources.files(f"{APPS_PACKAGE}.{name}").joinpath(
                MANIFEST_FILENAME
            )
            if resource.is_file():
                root = Path(str(resource)).parent if hasattr(resource, "__fspath__") else None
                return parse_manifest_toml(
                    resource.read_text(encoding="utf-8"),
                    root_path=root,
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

    if manifest.min_host_version:
        current = _current_host_version() if host_version is None else host_version
        if current and current != "0.0.0.dev0":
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
    return None
