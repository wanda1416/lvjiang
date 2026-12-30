"""受管插件本地存储、远端目录发现、下载校验与会员授权解密安装。

本地目录结构（位于可写插件根，默认 ``<PROJECT_ROOT>/plugins``）：
- ``installed/<id>/<version>-<short8>/``：不可变版本目录，不原地覆盖，避免 Windows ``.pyd`` 锁；
- ``state.json``：原子写回的激活版本指针与 ``pending_gc`` 待清理目录列表；
- ``cache/{public,member}_index.json``：远端目录缓存。
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import secrets
import shutil
import tempfile
import threading
import time
import urllib.request
import zipfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from loguru import logger
from packaging.version import Version

from ...core.config.content_service import ServiceError, request_json
from ...core.config.protected_remote import (
    ProtectedAccess,
    report_access_status,
)
from ...core.config.protected_remote import (
    snapshot as protected_snapshot,
)
from ...core.net.http import open_bytes
from .bundle import (
    MAX_PLUGIN_ARCHIVE_BYTES,
    PLUGIN_MEMBER_INDEX_URL,
    PLUGIN_PUBLIC_INDEX_URL,
    abi_compatible,
    current_platform_abi,
    decrypt_plugin_archive,
    digest,
    parse_plugin_index,
    select_plugin_release,
    validate_plugin_archive,
)
from .contracts import PLUGIN_API_VERSION
from .deps import (
    DEFAULT_VENDOR_DIR,
    DEFAULT_WHEEL_DIR,
    DEPS_STAMP_FILENAME,
    MAX_VENDOR_EXPANDED_BYTES,
    REQUIREMENTS_FILENAME,
    compute_deps_fingerprint,
    install_plugin_requirements,
)
from .manifest import (
    MANIFEST_FILENAME,
    _current_host_version,
    check_manifest_compatibility,
    parse_manifest_toml,
)

STATE_FILENAME = "state.json"
STATE_SCHEMA_VERSION = 1
_STATE_LOCK = threading.RLock()


@contextmanager
def store_state_lock(root: Path | None = None) -> Iterator[None]:
    """保护受管插件 ``state.json`` 读-改-写与槽位替换原子性的进程内+跨进程锁。"""
    from ...core.fs_util import interprocess_lock

    lock_path = default_store_root(root) / ".state.lock"
    with _STATE_LOCK, interprocess_lock(lock_path, timeout=15.0):
        yield


@dataclass(frozen=True)
class ManagedPluginRecord:
    """本地受管插件的已安装状态记录。"""

    id: str
    active: str
    version: str
    abi: str
    tier: str
    sha256: str
    installed_at: str
    directory: Path
    origin: str = "store"
    git_url: str = ""
    git_ref: str = ""
    git_subpath: str = ""
    git_commit: str = ""
    vendor_dir: str = ""
    requirements_sha256: str = ""
    deps_abi: str = ""

@dataclass(frozen=True)
class RemotePluginOffer:
    """远端目录中兼容当前宿主的单条插件可下载版本。"""

    id: str
    name: str
    summary: str
    tier: str
    version: str
    abi: str
    url: str
    sha256: str
    size_bytes: int
    key_id: str = ""
    required_level: int = 0
    required_features: tuple[str, ...] = ()
    requires: tuple[str, ...] = ()
    min_host_version: str = ""
    max_host_version_exclusive: str = ""
    catalog_revision: int = 0
    git_url: str = ""
    git_ref: str = ""
    git_subpath: str = ""
    git_commit: str = ""


def default_store_root(root: Path | None = None) -> Path:
    if root is not None:
        return root
    from . import _DEFAULT_PLUGINS_ROOT

    return _DEFAULT_PLUGINS_ROOT


def _state_path(root: Path) -> Path:
    return root / STATE_FILENAME


def load_store_state(root: Path | None = None) -> dict[str, Any]:
    target_root = default_store_root(root)
    path = _state_path(target_root)
    if not path.is_file():
        return {
            "schema_version": STATE_SCHEMA_VERSION,
            "installed": {},
            "pending_gc": [],
            "git_sources": [],
            "seeded_versions": {},
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("state.json 顶层不是对象")
        installed = data.get("installed")
        pending_gc = data.get("pending_gc")
        git_sources = data.get("git_sources")
        seeded_versions = data.get("seeded_versions")
        return {
            "schema_version": STATE_SCHEMA_VERSION,
            "installed": dict(installed) if isinstance(installed, dict) else {},
            "pending_gc": [str(x) for x in pending_gc] if isinstance(pending_gc, list) else [],
            "git_sources": [dict(x) for x in git_sources if isinstance(x, dict)]
            if isinstance(git_sources, list)
            else [],
            "seeded_versions": {
                str(k): str(v) for k, v in seeded_versions.items()
            }
            if isinstance(seeded_versions, dict)
            else {},
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning("[plugin-store] 读取 {} 失败，回退空状态: {}", path, exc)
        return {
            "schema_version": STATE_SCHEMA_VERSION,
            "installed": {},
            "pending_gc": [],
            "git_sources": [],
            "seeded_versions": {},
        }


def save_store_state(state: dict[str, Any], root: Path | None = None) -> None:
    target_root = default_store_root(root)
    target_root.mkdir(parents=True, exist_ok=True)
    path = _state_path(target_root)
    payload = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=str(target_root))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def active_managed_plugin_dir(plugin_id: str, *, root: Path | None = None) -> Path | None:
    """返回受管插件当前激活的不可变版本目录；不存在或无效时返回 None。"""
    target_root = default_store_root(root)
    state = load_store_state(target_root)
    rec = state["installed"].get(plugin_id)
    if not isinstance(rec, dict):
        return None
    active = str(rec.get("active") or "").strip()
    if not active or "/" in active or "\\" in active or active in {".", ".."}:
        return None
    directory = target_root / "installed" / plugin_id / active
    if directory.is_dir() and (directory / "__init__.py").is_file():
        return directory
    return None


def list_managed_plugin_ids(*, root: Path | None = None) -> tuple[str, ...]:
    target_root = default_store_root(root)
    state = load_store_state(target_root)
    found: list[str] = []
    for pid in sorted(state["installed"].keys(), key=str.lower):
        if active_managed_plugin_dir(pid, root=target_root) is not None:
            found.append(pid)
    return tuple(found)


def get_managed_record(plugin_id: str, *, root: Path | None = None) -> ManagedPluginRecord | None:
    target_root = default_store_root(root)
    state = load_store_state(target_root)
    rec = state["installed"].get(plugin_id)
    directory = active_managed_plugin_dir(plugin_id, root=target_root)
    if not isinstance(rec, dict) or directory is None:
        return None
    return ManagedPluginRecord(
        id=plugin_id,
        active=str(rec.get("active") or ""),
        version=str(rec.get("version") or "0.0.0"),
        abi=str(rec.get("abi") or "py3-none-any"),
        tier=str(rec.get("tier") or "public"),
        sha256=str(rec.get("sha256") or ""),
        installed_at=str(rec.get("installed_at") or ""),
        directory=directory,
        origin=str(rec.get("origin") or "store"),
        git_url=str(rec.get("git_url") or ""),
        git_ref=str(rec.get("git_ref") or ""),
        git_subpath=str(rec.get("git_subpath") or ""),
        git_commit=str(rec.get("git_commit") or ""),
        vendor_dir=str(rec.get("vendor_dir") or ""),
        requirements_sha256=str(rec.get("requirements_sha256") or ""),
        deps_abi=str(rec.get("deps_abi") or ""),
    )


def cleanup_pending_gc(*, root: Path | None = None) -> int:
    """启动前清理历史遗留的版本目录（Windows 解除 .pyd 锁定后删除）。"""
    target_root = default_store_root(root)
    installed_base = (target_root / "installed").resolve()
    removed = 0

    with store_state_lock(target_root):
        state = load_store_state(target_root)
        pending: list[str] = list(state.get("pending_gc") or [])
        if pending:
            installed = state.get("installed") or {}
            active_rels = {
                f"{pid}/{entry['active']}"
                for pid, entry in installed.items()
                if isinstance(entry, dict) and entry.get("active")
            }
            remaining: list[str] = []
            for rel in pending:
                if rel in active_rels:
                    continue
                candidate = (installed_base / rel).resolve()
                if not candidate.is_relative_to(installed_base) or candidate == installed_base:
                    continue
                if not candidate.exists():
                    removed += 1
                    continue
                try:
                    shutil.rmtree(candidate)
                    removed += 1
                except OSError:
                    remaining.append(rel)

            if len(remaining) != len(pending):
                state["pending_gc"] = remaining
                try:
                    save_store_state(state, target_root)
                except OSError as exc:
                    logger.debug("[plugin-store] 更新 pending_gc 状态失败: {}", exc)

    # 额外清扫上次强杀/异常退出遗留的暂存目录（.<id>-*）
    if installed_base.is_dir():
        for plugin_dir in installed_base.iterdir():
            if not plugin_dir.is_dir():
                continue
            for entry in plugin_dir.iterdir():
                if entry.is_dir() and entry.name.startswith("."):
                    try:
                        shutil.rmtree(entry)
                        removed += 1
                    except OSError:
                        pass
    return removed


def _make_staging_dir(parent: Path, prefix: str) -> Path:
    """在 ``parent`` 下创建继承父目录权限的暂存目录。

    Python 3.12+ 在 Windows 上 ``tempfile.mkdtemp`` 会以 ``0o700`` 剥离父目录继承 ACL；
    当程序以管理员身份运行时，重命名后的插件目录会变成仅管理员可访问。使用普通
    ``mkdir`` 保留父目录继承 ACL 可彻底避免该问题。
    """
    for _ in range(32):
        candidate = parent / f"{prefix}{secrets.token_hex(6)}"
        try:
            candidate.mkdir(mode=0o777, exist_ok=False)
            return candidate
        except FileExistsError:
            continue
    raise OSError(f"无法在 {parent} 创建暂存目录")


def install_plugin_zip(
    raw_zip: bytes,
    *,
    root: Path | None = None,
    tier: str | None = None,
) -> ManagedPluginRecord:
    """校验并将插件压缩包解包至不可变版本目录，原子切换 ``state.json`` 指针。"""
    manifest = validate_plugin_archive(raw_zip)
    target_root = default_store_root(root)
    plugin_base = target_root / "installed" / manifest.id
    plugin_base.mkdir(parents=True, exist_ok=True)

    sha = digest(raw_zip)
    slot_name = f"{manifest.version}-{sha[:8]}"
    slot_dir = plugin_base / slot_name

    if not (slot_dir.is_dir() and (slot_dir / "__init__.py").is_file()):
        staging = _make_staging_dir(plugin_base, f".{manifest.id}-")
        try:
            with zipfile.ZipFile(io.BytesIO(raw_zip)) as bundle:
                bundle.extractall(staging)
            extracted_root = staging / manifest.id
            if not (extracted_root.is_dir() and (extracted_root / "__init__.py").is_file()):
                raise ValueError(f"压缩包缺少顶层插件目录 {manifest.id}/__init__.py")
            if slot_dir.exists():
                shutil.rmtree(slot_dir, ignore_errors=True)
            extracted_root.rename(slot_dir)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    resolved_tier = (tier or manifest.tier or "public").strip().lower()
    installed_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with store_state_lock(target_root):
        state = load_store_state(target_root)
        prev = state["installed"].get(manifest.id)
        if isinstance(prev, dict):
            prev_active = str(prev.get("active") or "").strip()
            if prev_active and prev_active != slot_name:
                gc_rel = f"{manifest.id}/{prev_active}"
                if gc_rel not in state["pending_gc"]:
                    state["pending_gc"].append(gc_rel)

        active_rel = f"{manifest.id}/{slot_name}"
        if active_rel in state["pending_gc"]:
            state["pending_gc"] = [rel for rel in state["pending_gc"] if rel != active_rel]

        state["installed"][manifest.id] = {
            "active": slot_name,
            "version": manifest.version,
            "abi": manifest.abi,
            "tier": resolved_tier,
            "sha256": sha,
            "installed_at": installed_at,
        }
        save_store_state(state, target_root)

    return ManagedPluginRecord(
        id=manifest.id,
        active=slot_name,
        version=manifest.version,
        abi=manifest.abi,
        tier=resolved_tier,
        sha256=sha,
        installed_at=installed_at,
        directory=slot_dir,
    )

_DIR_INSTALL_SKIP_DIRS = frozenset({
    ".git",
    "__pycache__",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    ".venv",
    "venv",
})
_DIR_INSTALL_SKIP_SUFFIXES = frozenset({".pyc", ".pyo"})


def _copy_plugin_dir_safe(
    source_dir: Path,
    dest_dir: Path,
    *,
    skip_top_dirs: frozenset[str] = frozenset(),
    max_bytes: int = MAX_PLUGIN_ARCHIVE_BYTES,
) -> str:
    """安全复制插件目录并计算确定性内容摘要；拒绝符号链接与越界路径。"""
    source_root = source_dir.resolve()
    hasher = hashlib.sha256()
    total_bytes = 0
    files: list[tuple[Path, Path]] = []

    for dirpath, dirnames, filenames in os.walk(source_root, followlinks=False):
        current = Path(dirpath)
        is_top = current == source_root
        kept_dirs: list[str] = []
        for dirname in sorted(dirnames):
            if dirname in _DIR_INSTALL_SKIP_DIRS:
                continue
            if is_top and dirname in skip_top_dirs:
                continue
            candidate = current / dirname
            if candidate.is_symlink():
                raise ValueError(f"插件目录包含不允许的符号链接: {candidate.relative_to(source_root)}")
            kept_dirs.append(dirname)
        dirnames[:] = kept_dirs

        for filename in sorted(filenames):
            candidate = current / filename
            if candidate.suffix.lower() in _DIR_INSTALL_SKIP_SUFFIXES:
                continue
            if candidate.is_symlink():
                raise ValueError(f"插件目录包含不允许的符号链接: {candidate.relative_to(source_root)}")
            resolved = candidate.resolve()
            if not resolved.is_relative_to(source_root):
                raise ValueError(f"插件文件越界: {candidate}")
            rel = candidate.relative_to(source_root)
            size = candidate.stat().st_size
            total_bytes += size
            if total_bytes > max_bytes:
                raise ValueError(
                    f"插件体积超过上限 ({max_bytes // (1024 * 1024)} MiB)"
                )
            files.append((candidate, rel))

    dest_dir.mkdir(parents=True, exist_ok=True)
    for src_file, rel in files:
        target = dest_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        data = src_file.read_bytes()
        hasher.update(rel.as_posix().encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(data)
        target.write_bytes(data)

    return hasher.hexdigest()


def _slot_has_matching_deps_stamp(slot_dir: Path, vendor_rel: str, fingerprint: str) -> bool:
    stamp_file = slot_dir / vendor_rel / DEPS_STAMP_FILENAME
    if not stamp_file.is_file():
        return False
    try:
        data = json.loads(stamp_file.read_text(encoding="utf-8"))
        return isinstance(data, dict) and data.get("requirements_sha256") == fingerprint
    except Exception:  # noqa: BLE001
        return False


def install_plugin_dir(
    source_dir: Path,
    *,
    root: Path | None = None,
    origin: str = "git",
    git_url: str = "",
    git_ref: str = "",
    git_subpath: str = "",
    git_commit: str = "",
    host_version: str | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> ManagedPluginRecord:
    """校验并将本地目录（如 Git 检出目录）物化为不可变槽位，原子切换 ``state.json``。"""
    from . import builtin_app_ids

    src = Path(source_dir)
    if not src.is_dir():
        raise ValueError(f"插件目录不存在: {src}")
    manifest_path = src / MANIFEST_FILENAME
    if not manifest_path.is_file():
        raise ValueError(f"插件目录缺少 {MANIFEST_FILENAME}: {src}")
    if not (src / "__init__.py").is_file():
        raise ValueError(f"插件目录缺少 __init__.py: {src}")

    manifest = parse_manifest_toml(
        manifest_path.read_text(encoding="utf-8"),
        root_path=src,
        source="managed",
    )
    if manifest.id in set(builtin_app_ids()):
        raise ValueError(f"不能通过第三方来源覆盖内置插件 {manifest.id!r}")

    compat_err = check_manifest_compatibility(manifest, host_version=host_version)
    if compat_err:
        raise ValueError(compat_err)
    if not abi_compatible(manifest.abi):
        raise ValueError(f"插件 {manifest.id!r} 的 ABI ({manifest.abi}) 与当前平台不兼容")

    target_root = default_store_root(root)
    plugin_base = target_root / "installed" / manifest.id
    plugin_base.mkdir(parents=True, exist_ok=True)

    vendor_rel = manifest.vendor_dir or DEFAULT_VENDOR_DIR
    wheel_rel = manifest.wheel_dir or DEFAULT_WHEEL_DIR
    req_file = src / REQUIREMENTS_FILENAME
    has_reqs = req_file.is_file()
    deps_fingerprint = ""
    deps_abi = ""

    if has_reqs:
        deps_abi = current_platform_abi()
        src_vendor = src / vendor_rel
        src_wheels = src / wheel_rel
        deps_fingerprint = compute_deps_fingerprint(
            req_file.read_bytes(),
            vendor_dir=src_vendor if src_vendor.is_dir() else None,
            wheel_dir=src_wheels if src_wheels.is_dir() else None,
            abi=deps_abi,
        )

    staging = _make_staging_dir(plugin_base, f".{manifest.id}-")
    try:
        copied_root = staging / manifest.id
        content_sha = _copy_plugin_dir_safe(
            src,
            copied_root,
            skip_top_dirs=frozenset({wheel_rel}),
        )

        if has_reqs:
            target_vendor = copied_root / vendor_rel
            prev_rec = get_managed_record(manifest.id, root=target_root)
            reused = False
            if (
                prev_rec is not None
                and prev_rec.requirements_sha256 == deps_fingerprint
                and prev_rec.deps_abi == deps_abi
                and _slot_has_matching_deps_stamp(prev_rec.directory, vendor_rel, deps_fingerprint)
            ):
                if on_progress is not None:
                    on_progress("依赖未变化，正在复用已安装依赖…")
                logger.info(
                    "[plugin-store] 插件 {} 依赖未变化（{}），复用旧槽位 {}",
                    manifest.id,
                    deps_abi,
                    prev_rec.active,
                )
                _copy_plugin_dir_safe(
                    prev_rec.directory / vendor_rel,
                    target_vendor,
                    max_bytes=MAX_VENDOR_EXPANDED_BYTES,
                )
                reused = True

            if not reused:
                install_plugin_requirements(
                    src,
                    target_vendor,
                    wheel_dir=src / wheel_rel,
                    cache_dir=target_root / "cache" / "wheels",
                    on_progress=on_progress,
                )

        short_tag = (git_commit.strip()[:8] or content_sha[:8]).lower()
        base_slot = f"{manifest.version}-{short_tag}"
        slot_name = base_slot
        if has_reqs and (plugin_base / base_slot).exists():
            if not _slot_has_matching_deps_stamp(plugin_base / base_slot, vendor_rel, deps_fingerprint):
                slot_name = f"{base_slot}-{deps_fingerprint[:6]}"

        slot_dir = plugin_base / slot_name
        if not (slot_dir.is_dir() and (slot_dir / "__init__.py").is_file()):
            if slot_dir.exists():
                shutil.rmtree(slot_dir, ignore_errors=True)
            copied_root.rename(slot_dir)
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    has_vendor_dir = (slot_dir / vendor_rel).is_dir()
    resolved_tier = (manifest.tier or "public").strip().lower()
    installed_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    entry: dict[str, Any] = {
        "active": slot_name,
        "version": manifest.version,
        "abi": manifest.abi,
        "tier": resolved_tier,
        "sha256": content_sha,
        "installed_at": installed_at,
        "origin": origin or "git",
    }
    if git_url:
        entry["git_url"] = git_url
    if git_ref:
        entry["git_ref"] = git_ref
    if git_subpath:
        entry["git_subpath"] = git_subpath
    if git_commit:
        entry["git_commit"] = git_commit
    if has_vendor_dir:
        entry["vendor_dir"] = vendor_rel
    if deps_fingerprint:
        entry["requirements_sha256"] = deps_fingerprint
    if deps_abi:
        entry["deps_abi"] = deps_abi
    with store_state_lock(target_root):
        state = load_store_state(target_root)
        prev = state["installed"].get(manifest.id)
        if isinstance(prev, dict):
            prev_active = str(prev.get("active") or "").strip()
            if prev_active and prev_active != slot_name:
                gc_rel = f"{manifest.id}/{prev_active}"
                if gc_rel not in state["pending_gc"]:
                    state["pending_gc"].append(gc_rel)
        active_rel = f"{manifest.id}/{slot_name}"
        if active_rel in state["pending_gc"]:
            state["pending_gc"] = [rel for rel in state["pending_gc"] if rel != active_rel]
        state["installed"][manifest.id] = entry
        save_store_state(state, target_root)
    logger.info(
        "[plugin-store] 插件 {} v{} 已安装到槽位 {}（origin={}, vendor={}）",
        manifest.id,
        manifest.version,
        slot_name,
        origin or "git",
        vendor_rel if has_vendor_dir else "-",
    )

    return ManagedPluginRecord(
        id=manifest.id,
        active=slot_name,
        version=manifest.version,
        abi=manifest.abi,
        tier=resolved_tier,
        sha256=content_sha,
        installed_at=installed_at,
        directory=slot_dir,
        origin=origin or "git",
        git_url=git_url,
        git_ref=git_ref,
        git_subpath=git_subpath,
        git_commit=git_commit,
        vendor_dir=vendor_rel if has_vendor_dir else "",
        requirements_sha256=deps_fingerprint,
        deps_abi=deps_abi,
    )


def uninstall_managed_plugin(plugin_id: str, *, root: Path | None = None) -> bool:
    """卸载受管插件：移除激活指针并将旧目录加入 ``pending_gc``（可立即删则立即删）。"""
    target_root = default_store_root(root)
    with store_state_lock(target_root):
        state = load_store_state(target_root)
        prev = state["installed"].pop(plugin_id, None)
        if not isinstance(prev, dict):
            return False

        prev_active = str(prev.get("active") or "").strip()
        if prev_active:
            old_dir = target_root / "installed" / plugin_id / prev_active
            try:
                if old_dir.exists():
                    shutil.rmtree(old_dir)
            except OSError:
                gc_rel = f"{plugin_id}/{prev_active}"
                if gc_rel not in state["pending_gc"]:
                    state["pending_gc"].append(gc_rel)

        save_store_state(state, target_root)
    return True


def _default_fetch_bytes(url: str, *, max_bytes: int, timeout: float) -> bytes:
    return open_bytes(urllib.request.Request(url), timeout=timeout, max_bytes=max_bytes)


def official_public_git_repos() -> tuple[tuple[str, str], ...]:
    """从 ``app.yaml`` 的 ``plugins.public_git_repos`` 读取预置官方公开 Git 仓库列表。

    ``ref`` 留空时默认只拉取远端主分支（HEAD），开发走 dev 分支不会污染线上用户。
    """
    from ...core.config.resolver import load_app_config

    data = load_app_config()
    plugins_cfg = data.get("plugins") if isinstance(data, dict) else None
    raw_repos = plugins_cfg.get("public_git_repos") if isinstance(plugins_cfg, dict) else None
    if not isinstance(raw_repos, list):
        return ()

    result: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for entry in raw_repos:
        if isinstance(entry, str):
            url, ref = entry.strip(), ""
        elif isinstance(entry, dict):
            url = str(entry.get("url") or "").strip()
            ref = str(entry.get("ref") or "").strip()
        else:
            continue
        if not url:
            continue
        pair = (url, ref)
        if pair not in seen:
            seen.add(pair)
            result.append(pair)
    return tuple(result)


def _compare_versions(left: str, right: str) -> int:
    try:
        lv = Version(left or "0.0.0")
        rv = Version(right or "0.0.0")
        return (lv > rv) - (lv < rv)
    except Exception:
        return (left > right) - (left < right)


def _offer_source_rank(offer: RemotePluginOffer) -> tuple[int, int]:
    """同版本号时的来源优先级：site > public repo；同为 site 时 member > public。"""
    is_site = 0 if offer.git_url else 1
    is_member = 1 if offer.tier == "member" else 0
    return (is_site, is_member)


def _merge_offer(
    offers_by_id: dict[str, RemotePluginOffer],
    candidate: RemotePluginOffer,
) -> None:
    """按版本号优先合并同名插件，相同版本号时 site > public repo。"""
    existing = offers_by_id.get(candidate.id)
    if existing is None:
        offers_by_id[candidate.id] = candidate
        return
    cmp = _compare_versions(candidate.version, existing.version)
    if cmp > 0 or (cmp == 0 and _offer_source_rank(candidate) > _offer_source_rank(existing)):
        offers_by_id[candidate.id] = candidate


def fetch_remote_catalog(
    *,
    fetch: Callable[..., bytes] | None = None,
    public_url: str = PLUGIN_PUBLIC_INDEX_URL,
    member_url: str = PLUGIN_MEMBER_INDEX_URL,
    public_git_repos: Sequence[tuple[str, str]] | None = None,
    git_repo_fetcher: Callable[..., tuple[str, str, str, tuple[Any, ...]]] | None = None,
    host_version: str | None = None,
    plugin_api: int = PLUGIN_API_VERSION,
    environment: str = "desktop",
    current_abi: str | None = None,
    timeout: float = 10.0,
    root: Path | None = None,
) -> list[RemotePluginOffer]:
    """拉取公开（含 ``app.yaml`` 预置公开 Git 仓库）与会员插件远端目录，按宿主兼容规则筛选。"""
    fetcher = fetch or _default_fetch_bytes
    eff_host = _current_host_version() if host_version is None else host_version
    cache_dir = default_store_root(root) / "cache"

    if public_git_repos is not None:
        resolved_git_repos = tuple(public_git_repos)
    elif fetch is None or git_repo_fetcher is not None:
        resolved_git_repos = official_public_git_repos()
    else:
        resolved_git_repos = ()

    offers_by_id: dict[str, RemotePluginOffer] = {}
    errors: list[str] = []
    attempted_sources = 0

    if resolved_git_repos:
        if git_repo_fetcher is None:
            from .git_source import fetch_git_repo_plugins

            repo_fetcher: Callable[..., tuple[str, str, str, tuple[Any, ...]]] = fetch_git_repo_plugins
        else:
            repo_fetcher = git_repo_fetcher
        for repo_url, repo_ref in resolved_git_repos:
            if not repo_url:
                continue
            attempted_sources += 1
            try:
                norm_url, norm_ref, commit, plugins = repo_fetcher(
                    repo_url,
                    repo_ref,
                    root=root,
                    host_version=eff_host,
                    timeout=max(timeout, 30.0),
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(f"public_git({repo_url}): {exc}")
                logger.debug("[plugin-store] 拉取官方公开 Git 仓库 {} 失败: {}", repo_url, exc)
                continue

            for item in plugins:
                if not item.compatible:
                    continue
                _merge_offer(
                    offers_by_id,
                    RemotePluginOffer(
                        id=item.id,
                        name=item.name,
                        summary=item.summary,
                        tier="public",
                        version=item.version,
                        abi=item.abi,
                        url=norm_url,
                        sha256="",
                        size_bytes=0,
                        requires=tuple(item.requires),
                        git_url=norm_url,
                        git_ref=norm_ref,
                        git_subpath=item.subpath,
                        git_commit=commit,
                    ),
                )

    for channel, url in (("public", public_url), ("member", member_url)):
        if not url:
            continue
        attempted_sources += 1
        try:
            raw = fetcher(url, max_bytes=512 * 1024, timeout=timeout)
            parsed = parse_plugin_index(json.loads(raw.decode("utf-8")), expected_tier=channel)
            try:
                cache_dir.mkdir(parents=True, exist_ok=True)
                (cache_dir / f"{channel}_index.json").write_bytes(raw)
            except OSError:
                pass
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{channel}: {exc}")
            logger.debug("[plugin-store] 拉取 {} 插件目录失败: {}", channel, exc)
            continue

        rev = int(parsed["catalog_revision"])
        for entry in parsed["plugins"]:
            selected = select_plugin_release(
                entry,
                host_version=eff_host,
                plugin_api=plugin_api,
                environment=environment,
                current_abi=current_abi,
            )
            if selected is None:
                continue
            _merge_offer(
                offers_by_id,
                RemotePluginOffer(
                    id=entry["id"],
                    name=entry["name"],
                    summary=entry.get("summary", ""),
                    tier=entry["tier"],
                    version=selected["version"],
                    abi=selected["abi"],
                    url=selected["url"],
                    sha256=selected["sha256"],
                    size_bytes=int(selected.get("size_bytes") or 0),
                    key_id=str(selected.get("key_id") or ""),
                    required_level=int(entry.get("required_level") or (1 if entry["tier"] == "member" else 0)),
                    required_features=tuple(entry.get("required_features") or ()),
                    requires=tuple(entry.get("requires") or ()),
                    min_host_version=str(selected.get("min_host_version") or ""),
                    max_host_version_exclusive=str(selected.get("max_host_version_exclusive") or ""),
                    catalog_revision=rev,
                ),
            )

    if not offers_by_id and attempted_sources > 0 and len(errors) >= attempted_sources:
        raise RuntimeError("无法连接插件目录：" + "；".join(errors))

    return sorted(offers_by_id.values(), key=lambda item: (item.tier != "public", item.id))

def _authorize_member_plugin(
    offer: RemotePluginOffer,
    access: ProtectedAccess,
    *,
    request_grant: Callable[..., dict[str, Any]] | None = None,
    timeout: float = 15.0,
) -> bytes:
    """复用 Cloudflare Worker ``/v1/key`` 校验激活码并换取一次性 AES 解密密钥。"""
    from ...core.license.code import normalize_code

    nonce = secrets.token_hex(16) if access.serial else ""
    body: dict[str, Any] = {"code": normalize_code(access.code), "key_id": offer.key_id}
    if access.serial:
        body.update(serial=access.serial, nonce=nonce)

    requester = request_grant or request_json
    try:
        grant = requester(access.service, "/v1/key", body, timeout=timeout)
    except ServiceError as error:
        if error.status == 403 and error.code == "forbidden":
            reason = {
                "license_unregistered": "激活码尚未在云端登记",
                "license_disabled": "激活码已在云端停用",
                "license_expired": "激活码的云端授权已过期",
                "insufficient_level": "激活码等级不足以下载此会员插件",
                "package_unavailable": "会员插件包不存在或已下架",
            }.get(error.reason, "云端拒绝授权，请检查激活码状态")
            report_access_status(access, "denied", reason)
            raise PermissionError(reason) from error
        raise

    expires_at = access.expires_at
    if access.serial:
        from ...core.license.activation import STATUS_REASON, accept_status

        data = accept_status(access.code, access.serial, grant.get("receipt"), nonce)
        if data["status"] != "active":
            reason = STATUS_REASON.get(data["status"], "激活状态无效")
            report_access_status(access, "denied", reason)
            raise PermissionError(reason)
        expires_at = min(
            value for value in (expires_at, data["expires_at"]) if value is not None
        )
        if data.get("package_key_id") != offer.key_id:
            raise ValueError("会员插件签名回执未关联本次请求的包")
        if data.get("package_status") in {"package_unavailable", "insufficient_level"}:
            report_access_status(access, "denied", "云端会员插件不可用或等级不足")
            raise PermissionError("云端会员插件不可用或等级不足")
        proof = json.dumps(
            [
                offer.key_id,
                grant.get("key"),
                grant.get("sha256"),
                grant.get("min_app_version"),
                grant.get("config_version"),
                grant.get("expires"),
            ],
            separators=(",", ":"),
        ).encode("utf-8")
        if (
            data.get("package_status") != "allowed"
            or data.get("package_grant_hash") != hashlib.sha256(proof).hexdigest()
        ):
            raise ValueError("会员插件密钥响应不匹配服务器签名")

    if grant.get("sha256") != offer.sha256:
        raise ValueError("会员插件授权响应摘要与公开索引不一致")

    expires = min(filter(None, (access.expires, grant.get("expires"))), default=None)
    if (expires is not None and date.fromisoformat(expires) < date.today()) or (
        expires_at is not None and time.time() >= expires_at
    ):
        report_access_status(access, "denied", "会员授权已过期")
        raise PermissionError("会员授权已过期")

    report_access_status(access, "allowed", "最近检查通过")
    return base64.b64decode(grant["key"], validate=True)


def download_and_install_plugin(
    offer: RemotePluginOffer,
    *,
    root: Path | None = None,
    fetch: Callable[..., bytes] | None = None,
    access: ProtectedAccess | None = None,
    request_grant: Callable[..., dict[str, Any]] | None = None,
    timeout: float = 30.0,
) -> ManagedPluginRecord:
    """下载、验签/解密并安装指定的远端插件版本。"""
    if offer.git_url:
        from .git_source import install_plugin_from_git_repo

        return install_plugin_from_git_repo(
            offer.git_url,
            offer.git_ref,
            offer.git_subpath,
            offer.id,
            root=root,
            origin="store",
            refresh=True,
            timeout=max(timeout, 60.0),
        )

    fetcher = fetch or _default_fetch_bytes
    if offer.tier == "public":
        raw_zip = fetcher(offer.url, max_bytes=MAX_PLUGIN_ARCHIVE_BYTES, timeout=timeout)
        if digest(raw_zip) != offer.sha256:
            raise ValueError(f"插件 {offer.id!r} 下载文件摘要不匹配")
        return install_plugin_zip(raw_zip, root=root, tier="public")

    if offer.tier == "member":
        resolved_access = access if access is not None else protected_snapshot()
        if resolved_access is None:
            raise PermissionError("下载会员插件需要先在「设置 → 功能激活」中激活 Lv1")
        key_bytes = _authorize_member_plugin(
            offer,
            resolved_access,
            request_grant=request_grant,
            timeout=min(timeout, 15.0),
        )
        encrypted = fetcher(offer.url, max_bytes=MAX_PLUGIN_ARCHIVE_BYTES + 64, timeout=timeout)
        if digest(encrypted) != offer.sha256:
            raise ValueError(f"会员插件 {offer.id!r} 密文摘要不匹配")
        raw_zip = decrypt_plugin_archive(encrypted, key_bytes, expected_plugin_id=offer.id)
        return install_plugin_zip(raw_zip, root=root, tier="member")

    raise ValueError(f"未知的插件通道: {offer.tier!r}")


def is_update_available(installed_version: str, remote_version: str) -> bool:
    try:
        return Version(remote_version) > Version(installed_version or "0.0.0")
    except Exception:  # noqa: BLE001
        return remote_version != installed_version


def is_offer_update_available(
    record: ManagedPluginRecord | None,
    offer: RemotePluginOffer,
) -> bool:
    """判断插件中心远端条目相对本地受管记录是否存在可更新版本（支持 Git commit 对比）。"""
    if record is None:
        return False
    if offer.git_url:
        if record.origin == "git" and record.git_url and record.git_url != offer.git_url:
            return False
        if (not record.git_url or record.git_url == offer.git_url) and offer.git_commit and record.git_commit:
            if offer.git_commit != record.git_commit:
                return True
            if offer.git_ref != record.git_ref:
                return True
    return is_update_available(record.version, offer.version)


def default_seed_root(seed_root: Path | None = None) -> Path:
    """随发行包携带的只读预置插件种子目录（默认 ``<PROJECT_ROOT>/data/plugins_seed``）。"""
    if seed_root is not None:
        return Path(seed_root)
    from ...constants import PROJECT_ROOT

    return PROJECT_ROOT / "data" / "plugins_seed"


def _version_gte(left: str, right: str) -> bool:
    try:
        return Version(left or "0.0.0") >= Version(right or "0.0.0")
    except Exception:  # noqa: BLE001
        return (left or "") == (right or "")


def seed_managed_plugins(
    seed_root: Path | None = None,
    *,
    store_root: Path | None = None,
) -> tuple[str, ...]:
    """将发行包随附的只读 ``data/plugins_seed`` 按需种子化到可写受管存储 ``plugins/``。

    幂等且不破坏用户状态：
    - 无种子目录或无 ``state.json`` 时立即返回空元组（开发环境零开销）；
    - 用户已通过插件中心热更新到同版本或更高版本时保留用户槽位；
    - 用户主动卸载过同版本或更高版本种子时（记录在 ``seeded_versions``）不再强制重装；
    - 仅当新安装包携带更低版本未安装或更高版本种子时才原子写入新槽位。
    """
    from . import builtin_app_ids

    src_root = default_seed_root(seed_root)
    if not _state_path(src_root).is_file():
        return ()

    seed_state = load_store_state(src_root)
    seed_entries = seed_state.get("installed") or {}
    if not isinstance(seed_entries, dict) or not seed_entries:
        return ()

    target_root = default_store_root(store_root)
    builtin_ids = set(builtin_app_ids())
    seeded: list[str] = []

    with store_state_lock(target_root):
        target_state = load_store_state(target_root)
        target_installed: dict[str, Any] = target_state["installed"]
        seeded_versions: dict[str, str] = target_state.setdefault("seeded_versions", {})
        pending_gc: list[str] = target_state["pending_gc"]
        dirty = False

        for pid, raw_entry in sorted(seed_entries.items(), key=lambda kv: kv[0].lower()):
            if pid in builtin_ids or not isinstance(raw_entry, dict):
                continue
            active = str(raw_entry.get("active") or "").strip()
            version = str(raw_entry.get("version") or "0.0.0").strip()
            if not active or "/" in active or "\\" in active or active in {".", ".."}:
                continue
            src_slot = src_root / "installed" / pid / active
            if not src_slot.is_dir() or not (src_slot / "__init__.py").is_file():
                continue

            existing = target_installed.get(pid)
            if isinstance(existing, dict):
                existing_ver = str(existing.get("version") or "0.0.0")
                existing_dir = active_managed_plugin_dir(pid, root=target_root)
                if existing_dir is not None and _version_gte(existing_ver, version):
                    if not _version_gte(seeded_versions.get(pid, ""), version):
                        seeded_versions[pid] = version
                        dirty = True
                    continue
            else:
                prev_seeded = seeded_versions.get(pid, "")
                if prev_seeded and _version_gte(prev_seeded, version):
                    continue

            plugin_base = target_root / "installed" / pid
            plugin_base.mkdir(parents=True, exist_ok=True)
            dst_slot = plugin_base / active
            if not (dst_slot.is_dir() and (dst_slot / "__init__.py").is_file()):
                staging = _make_staging_dir(plugin_base, f".seed-{pid}-")
                try:
                    staged_slot = staging / active
                    _copy_plugin_dir_safe(src_slot, staged_slot)
                    if dst_slot.exists():
                        shutil.rmtree(dst_slot, ignore_errors=True)
                    os.replace(staged_slot, dst_slot)
                finally:
                    shutil.rmtree(staging, ignore_errors=True)

            if isinstance(existing, dict):
                old_active = str(existing.get("active") or "").strip()
                if old_active and old_active != active:
                    rel = f"{pid}/{old_active}"
                    if rel not in pending_gc:
                        pending_gc.append(rel)

            target_installed[pid] = dict(raw_entry)
            seeded_versions[pid] = version
            seeded.append(pid)
            dirty = True

        if dirty:
            save_store_state(target_state, target_root)

    if seeded:
        logger.info("[plugin-store] 已从预置种子初始化受管插件: {}", ", ".join(seeded))
    return tuple(seeded)
