"""插件分发包协议：安全校验、AES-GCM 密文信封、索引解析与版本兼容选包。

与配置包（``core/config/protected_bundle.py``）物理隔离：
- 使用独立 AAD（``lvjiang-protected-plugin-v1``），防止配置包与插件包混用；
- 放宽体积与成员数上限以容纳带 ``_vendor/`` 原生扩展的插件；
- 版本选择以 ``plugin_api`` + ``min_host_version``（默认不设上限）+ ``abi`` 为准，
  保证宿主发版不牵连已有插件重打。
"""
from __future__ import annotations

import hashlib
import io
import platform
import re
import stat
import sys
import zipfile
from collections.abc import Iterable, Mapping
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from packaging.version import InvalidVersion, Version

from .contracts import (
    DEFAULT_HOST_CAPABILITY_VERSIONS,
    PLUGIN_API_VERSION,
    PluginManifest,
)
from .manifest import MANIFEST_FILENAME, parse_manifest_toml

PLUGIN_PUBLIC_INDEX_URL = "https://wanda1416.github.io/lvjiang/plugin/public/index.json"
PLUGIN_MEMBER_INDEX_URL = "https://wanda1416.github.io/lvjiang/plugin/member/index.json"

PLUGIN_AAD = b"lvjiang-protected-plugin-v1"
PLUGIN_INDEX_SCHEMA_VERSION = 1

MAX_PLUGIN_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_PLUGIN_EXPANDED_BYTES = 192 * 1024 * 1024
MAX_PLUGIN_MEMBER_BYTES = 32 * 1024 * 1024
MAX_PLUGIN_MEMBERS = 10000

_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
_KEY_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,80}$")


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def current_platform_abi() -> str:
    """返回当前运行时的平台 ABI 坐标，例如 ``cp312-win_amd64``。"""
    py = f"cp{sys.version_info.major}{sys.version_info.minor}"
    machine = platform.machine().lower()
    if machine in {"x86_64", "amd64"}:
        arch = "amd64" if sys.platform == "win32" else "x86_64"
    elif machine in {"arm64", "aarch64"}:
        arch = "arm64" if sys.platform in {"win32", "darwin"} else "aarch64"
    else:
        arch = machine or "unknown"

    if sys.platform == "win32":
        plat = f"win_{arch}"
    elif sys.platform == "darwin":
        plat = f"macosx_{arch}"
    else:
        plat = f"linux_{arch}"
    return f"{py}-{plat}"


def abi_compatible(package_abi: str, target_abi: str | None = None) -> bool:
    """判断插件包 ABI 是否兼容当前平台。纯 Python 包 ``py3-none-any`` 全平台兼容。"""
    normalized = (package_abi or "py3-none-any").strip()
    if normalized in {"", "py3-none-any", "any", "auto"}:
        return True
    current = target_abi or current_platform_abi()
    return normalized == current


def safe_plugin_path(name: str) -> bool:
    """校验插件包内相对路径安全（防路径穿越、绝对路径与 Windows 保留名，不误伤第三方 ``license.txt``）。"""
    if not isinstance(name, str) or not name or name.startswith("/") or "\\" in name:
        return False
    return all(
        part not in {"", ".", ".."}
        and not part.endswith((".", " "))
        and not re.search(r'[<>:"|?*\x00-\x1f]', part)
        and not re.fullmatch(r"(?i:con|prn|aux|nul|com[1-9]|lpt[1-9])", part.split(".")[0])
        for part in name.split("/")
    )


def validate_plugin_archive(
    raw_zip: bytes,
    *,
    expected_plugin_id: str | None = None,
) -> PluginManifest:
    """校验插件压缩包的路径安全、体积上限与 ``plugin.toml`` 合法性。"""
    if not raw_zip or len(raw_zip) > MAX_PLUGIN_ARCHIVE_BYTES:
        raise ValueError("插件压缩包大小无效或超限")

    try:
        with zipfile.ZipFile(io.BytesIO(raw_zip)) as archive:
            members = archive.infolist()
            if not members or len(members) > MAX_PLUGIN_MEMBERS:
                raise ValueError("插件压缩包文件数量无效或超限")

            seen: set[str] = set()
            total_expanded = 0
            manifest_bytes: bytes | None = None
            top_dirs: set[str] = set()

            for member in members:
                name = member.filename
                if member.is_dir():
                    trimmed = name.rstrip("/")
                    if trimmed and not safe_plugin_path(trimmed):
                        raise ValueError(f"插件包包含不安全目录路径: {name!r}")
                    continue
                if not safe_plugin_path(name):
                    raise ValueError(f"插件包包含不安全路径: {name!r}")
                lowered = name.casefold()
                if lowered in seen:
                    raise ValueError(f"插件包包含重复或大小写冲突路径: {name!r}")
                if stat.S_ISLNK(member.external_attr >> 16):
                    raise ValueError(f"插件包不允许包含符号链接: {name!r}")
                if member.file_size > MAX_PLUGIN_MEMBER_BYTES:
                    raise ValueError(f"插件包单文件超限: {name!r}")
                total_expanded += member.file_size
                if total_expanded > MAX_PLUGIN_EXPANDED_BYTES:
                    raise ValueError("插件包解压总大小超限")
                seen.add(lowered)

                parts = name.split("/")
                if len(parts) < 2:
                    raise ValueError(f"插件包文件必须位于顶层插件目录内: {name!r}")
                top_dirs.add(parts[0])
                if len(parts) == 2 and parts[1] == MANIFEST_FILENAME:
                    manifest_bytes = archive.read(member)

            if len(top_dirs) != 1:
                raise ValueError(f"插件包必须只包含单一顶层插件目录，实际为: {sorted(top_dirs)}")
            top_dir = next(iter(top_dirs))
            if f"{top_dir}/__init__.py".casefold() not in seen:
                raise ValueError(f"插件包缺少入口 {top_dir}/__init__.py")
            if manifest_bytes is None:
                raise ValueError(f"插件包缺少清单 {top_dir}/{MANIFEST_FILENAME}")
    except (zipfile.BadZipFile, RuntimeError) as error:
        raise ValueError("插件压缩包格式无效") from error

    manifest = parse_manifest_toml(manifest_bytes.decode("utf-8"), source="external_zip")
    if manifest.id != top_dir:
        raise ValueError(f"插件包顶层目录 {top_dir!r} 与清单 id {manifest.id!r} 不一致")
    if expected_plugin_id and manifest.id != expected_plugin_id:
        raise ValueError(f"插件 id 期望 {expected_plugin_id!r}，实际为 {manifest.id!r}")
    return manifest


def encrypt_plugin_archive(raw_zip: bytes, key: bytes, nonce: bytes) -> bytes:
    """校验并加密插件压缩包，输出 ``nonce(12B) + AES-GCM ciphertext``。"""
    if len(nonce) != 12:
        raise ValueError("AES-GCM nonce 必须为 12 字节")
    validate_plugin_archive(raw_zip)
    encrypted = nonce + AESGCM(key).encrypt(nonce, raw_zip, PLUGIN_AAD)
    if len(encrypted) > MAX_PLUGIN_ARCHIVE_BYTES + 64:
        raise ValueError("加密插件包大小超限")
    return encrypted


def decrypt_plugin_archive(
    payload: bytes,
    key: bytes,
    *,
    expected_plugin_id: str | None = None,
) -> bytes:
    """解密会员插件包并校验内部压缩包结构，返回明文 zip 字节。"""
    from cryptography.exceptions import InvalidTag

    if not 28 <= len(payload) <= MAX_PLUGIN_ARCHIVE_BYTES + 64:
        raise ValueError("加密插件包大小无效")
    try:
        plain = AESGCM(key).decrypt(payload[:12], payload[12:], PLUGIN_AAD)
    except InvalidTag as error:
        raise ValueError("加密插件包认证失败") from error
    validate_plugin_archive(plain, expected_plugin_id=expected_plugin_id)
    return plain


def parse_plugin_index(
    document: Any,
    *,
    expected_tier: str | None = None,
) -> dict[str, Any]:
    """校验并规范化 ``plugin/{public,member}/index.json``。"""
    if not isinstance(document, dict):
        raise ValueError("插件索引必须是 JSON 对象")
    if document.get("schema_version") != PLUGIN_INDEX_SCHEMA_VERSION:
        raise ValueError(f"不支持的插件索引 schema_version: {document.get('schema_version')!r}")
    revision = document.get("catalog_revision")
    if type(revision) is not int or revision < 0:
        raise ValueError("插件索引 catalog_revision 无效")
    raw_plugins = document.get("plugins")
    if not isinstance(raw_plugins, list):
        raise ValueError("插件索引 plugins 必须是列表")

    seen_ids: set[str] = set()
    normalized_plugins: list[dict[str, Any]] = []

    for item in raw_plugins:
        if not isinstance(item, dict):
            raise ValueError("插件条目必须是对象")
        pid = str(item.get("id") or "").strip()
        if not pid or not pid.isascii() or not pid.isidentifier() or pid in seen_ids:
            raise ValueError(f"插件条目 id 无效或重复: {pid!r}")
        seen_ids.add(pid)
        tier = str(item.get("tier") or expected_tier or "public").strip().lower()
        if tier not in {"public", "member"}:
            raise ValueError(f"插件 {pid!r} 的 tier 无效: {tier!r}")
        if expected_tier and tier != expected_tier:
            raise ValueError(f"插件 {pid!r} 的 tier={tier!r} 与索引通道 {expected_tier!r} 不一致")

        releases = item.get("releases")
        if not isinstance(releases, list):
            raise ValueError(f"插件 {pid!r} 的 releases 必须是列表")

        norm_releases: list[dict[str, Any]] = []
        for rel in releases:
            if not isinstance(rel, dict):
                raise ValueError(f"插件 {pid!r} 的发布条目无效")
            ver = str(rel.get("version") or "").strip()
            try:
                Version(ver)
            except InvalidVersion as error:
                raise ValueError(f"插件 {pid!r} 的版本号无效: {ver!r}") from error
            api = rel.get("plugin_api")
            if type(api) is not int or api < 1:
                raise ValueError(f"插件 {pid!r} 的 plugin_api 无效: {api!r}")
            url = str(rel.get("url") or "").strip()
            sha = str(rel.get("sha256") or "").strip()
            if not url or not _SHA256_RE.fullmatch(sha):
                raise ValueError(f"插件 {pid!r} v{ver} 的 url 或 sha256 无效")
            key_id = str(rel.get("key_id") or "").strip()
            if tier == "member" and not _KEY_ID_RE.fullmatch(key_id):
                raise ValueError(f"会员插件 {pid!r} v{ver} 缺少合法 key_id")

            raw_req_caps = rel.get("required_capabilities")
            norm_req_caps: dict[str, int] = {}
            if isinstance(raw_req_caps, list):
                for item_cap in raw_req_caps:
                    cname = str(item_cap or "").strip()
                    if cname:
                        norm_req_caps.setdefault(cname, 1)
            elif isinstance(raw_req_caps, dict):
                for cname, cver in raw_req_caps.items():
                    cname_s = str(cname or "").strip()
                    if cname_s and type(cver) is int and cver >= 1:
                        norm_req_caps[cname_s] = cver

            norm_releases.append({
                "version": ver,
                "plugin_api": api,
                "min_host_version": str(rel.get("min_host_version") or "").strip(),
                "max_host_version_exclusive": str(rel.get("max_host_version_exclusive") or "").strip(),
                "required_capabilities": norm_req_caps,
                "abi": str(rel.get("abi") or "py3-none-any").strip() or "py3-none-any",
                "key_id": key_id,
                "url": url,
                "sha256": sha,
                "size_bytes": int(rel.get("size_bytes") or 0),
                "published_at": str(rel.get("published_at") or "").strip(),
            })

        normalized_plugins.append({
            "id": pid,
            "name": str(item.get("name") or pid).strip(),
            "summary": str(item.get("summary") or "").strip(),
            "tier": tier,
            "required_level": int(item.get("required_level") or (1 if tier == "member" else 0)),
            "required_features": [str(x).strip() for x in (item.get("required_features") or ()) if str(x).strip()],
            "requires": [str(x).strip() for x in (item.get("requires") or ()) if str(x).strip()],
            "environments": [str(x).strip() for x in (item.get("environments") or ("desktop",)) if str(x).strip()],
            "releases": norm_releases,
        })

    return {
        "schema_version": PLUGIN_INDEX_SCHEMA_VERSION,
        "catalog_revision": revision,
        "plugins": normalized_plugins,
    }


def select_plugin_release(
    plugin_entry: dict[str, Any],
    *,
    host_version: str,
    plugin_api: int = PLUGIN_API_VERSION,
    environment: str = "desktop",
    current_abi: str | None = None,
    host_capabilities: Mapping[str, int] | Iterable[str] | None = None,
) -> dict[str, Any] | None:
    """从插件条目中选出兼容当前宿主版本、API、ABI 与挂载点能力的最高版本发布。"""
    envs = plugin_entry.get("environments") or ()
    if envs and environment not in envs:
        return None

    check_host = bool(host_version and host_version != "0.0.0.dev0")
    parsed_host = Version(host_version) if check_host else None
    if host_capabilities is None:
        cap_versions = dict(DEFAULT_HOST_CAPABILITY_VERSIONS)
    elif isinstance(host_capabilities, Mapping):
        cap_versions = {str(k): int(v) for k, v in host_capabilities.items()}
    else:
        cap_versions = {str(k): 1 for k in host_capabilities}

    candidates: list[tuple[Version, dict[str, Any]]] = []
    for rel in plugin_entry.get("releases") or ():
        rel_api = rel.get("plugin_api", 0)
        if rel_api < 1 or rel_api > plugin_api:
            continue
        if not abi_compatible(str(rel.get("abi") or "py3-none-any"), current_abi):
            continue
        if parsed_host is not None:
            min_v = str(rel.get("min_host_version") or "").strip()
            max_v = str(rel.get("max_host_version_exclusive") or "").strip()
            try:
                if min_v and parsed_host < Version(min_v):
                    continue
                if max_v and parsed_host >= Version(max_v):
                    continue
            except InvalidVersion:
                continue
        rel_req_caps = rel.get("required_capabilities") or {}
        if isinstance(rel_req_caps, Mapping):
            caps_ok = all(
                cap_versions.get(str(cname), 0) >= int(cver)
                for cname, cver in rel_req_caps.items()
            )
            if not caps_ok:
                continue
        try:
            ver = Version(str(rel["version"]))
        except (KeyError, InvalidVersion):
            continue
        candidates.append((ver, rel))
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return candidates[0][1]
