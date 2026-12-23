"""第三方 Git 仓库插件源：安全拉取、静态扫描、更新检查与受管槽位安装。

设计要点：
- 以系统 ``git`` CLI 作为拉取通道，原生支持 SSH（如 ``git@github.com:user/repo.git``）
  与 HTTPS 仓库；未安装 ``git`` 时明确不可用。
- 所有 ``git`` 调用强制禁用 hooks、ext 协议、submodules 与 fsmonitor，且禁止交互式弹窗，
  防止仅扫描仓库时触发代码执行或后台线程永久卡死。
- 扫描阶段仅静态解析 ``plugin.toml``，绝不 ``import`` 任何插件 Python 代码；
  支持「仓库根目录即插件」「一级子目录即插件」「``plugins/<id>/`` 子目录即插件」三种布局。
- 实际安装通过 ``store.install_plugin_dir`` 物化到 ``installed/<id>/<ver>-<commit8>/``
  不可变槽位，复用现有 ``state.json`` 与 ``pending_gc`` 机制。
"""
from __future__ import annotations

import ctypes
import hashlib
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from loguru import logger

from .bundle import abi_compatible
from .manifest import (
    MANIFEST_FILENAME,
    check_manifest_compatibility,
    parse_manifest_toml,
)
from .store import (
    ManagedPluginRecord,
    default_store_root,
    install_plugin_dir,
    is_update_available,
    load_store_state,
    save_store_state,
)

GIT_REPOS_DIRNAME = "git_repos"
_EMPTY_HOOKS_DIRNAME = ".empty_hooks"
_SKIP_SCAN_DIRS = frozenset({
    ".git",
    ".github",
    ".gitlab",
    "__pycache__",
    ".venv",
    "venv",
    "tests",
    "docs",
    "scripts",
    "node_modules",
})
_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


class GitUnavailableError(RuntimeError):
    """系统未安装 ``git`` 或不在 PATH 中。"""


class GitSourceError(RuntimeError):
    """Git 仓库拉取、扫描或安装失败。"""


@dataclass(frozen=True)
class GitDiscoveredPlugin:
    """从 Git 仓库静态扫描出的单条插件声明。"""

    id: str
    name: str
    version: str
    summary: str
    subpath: str
    abi: str = "py3-none-any"
    tier: str = "public"
    requires: tuple[str, ...] = ()
    compatible: bool = True
    incompatibility_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "summary": self.summary,
            "subpath": self.subpath,
            "abi": self.abi,
            "tier": self.tier,
            "requires": list(self.requires),
            "compatible": self.compatible,
            "incompatibility_reason": self.incompatibility_reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GitDiscoveredPlugin:
        raw_req = data.get("requires")
        requires = (
            tuple(str(x).strip() for x in raw_req if str(x).strip())
            if isinstance(raw_req, list)
            else ()
        )
        return cls(
            id=str(data.get("id") or "").strip(),
            name=str(data.get("name") or "").strip(),
            version=str(data.get("version") or "0.0.0").strip(),
            summary=str(data.get("summary") or "").strip(),
            subpath=str(data.get("subpath") or ".").strip(),
            abi=str(data.get("abi") or "py3-none-any").strip(),
            tier=str(data.get("tier") or "public").strip(),
            requires=requires,
            compatible=bool(data.get("compatible", True)),
            incompatibility_reason=str(data.get("incompatibility_reason") or "").strip(),
        )


@dataclass(frozen=True)
class GitSourceRecord:
    """持久化在 ``state.json`` 中的第三方 Git 插件源记录。"""

    id: str
    url: str
    ref: str
    last_commit: str = ""
    remote_commit: str = ""
    last_checked_at: str = ""
    plugins: tuple[GitDiscoveredPlugin, ...] = ()
    scan_errors: tuple[str, ...] = ()

    @property
    def has_remote_update(self) -> bool:
        return bool(self.remote_commit and self.last_commit and self.remote_commit != self.last_commit)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "url": self.url,
            "ref": self.ref,
            "last_commit": self.last_commit,
            "remote_commit": self.remote_commit,
            "last_checked_at": self.last_checked_at,
            "plugins": [item.to_dict() for item in self.plugins],
            "scan_errors": list(self.scan_errors),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GitSourceRecord:
        raw_plugins = data.get("plugins")
        plugins = tuple(
            GitDiscoveredPlugin.from_dict(item)
            for item in raw_plugins
            if isinstance(item, dict) and str(item.get("id") or "").strip()
        ) if isinstance(raw_plugins, list) else ()
        raw_errors = data.get("scan_errors")
        scan_errors = (
            tuple(str(x) for x in raw_errors if str(x).strip())
            if isinstance(raw_errors, list)
            else ()
        )
        return cls(
            id=str(data.get("id") or "").strip(),
            url=str(data.get("url") or "").strip(),
            ref=str(data.get("ref") or "").strip(),
            last_commit=str(data.get("last_commit") or "").strip(),
            remote_commit=str(data.get("remote_commit") or "").strip(),
            last_checked_at=str(data.get("last_checked_at") or "").strip(),
            plugins=plugins,
            scan_errors=scan_errors,
        )


def is_git_available() -> bool:
    """检查系统 PATH 中是否存在可用的 ``git`` 可执行文件。"""
    return shutil.which("git") is not None


def is_running_as_admin() -> bool:
    """检测当前律匠进程是否以管理员 / root 权限运行。"""
    try:
        if os.name == "nt":
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        geteuid = getattr(os, "geteuid", None)
        if callable(geteuid):
            return int(geteuid()) == 0
    except Exception:  # noqa: BLE001
        return False
    return False


def validate_git_url(url: str) -> str:
    cleaned = str(url or "").strip()
    if not cleaned:
        raise ValueError("Git 仓库地址不能为空")
    if cleaned.startswith("-"):
        raise ValueError("Git 仓库地址不能以 '-' 开头")
    if any(ch in cleaned for ch in ("\x00", "\r", "\n")):
        raise ValueError("Git 仓库地址包含非法控制字符")
    return cleaned


def validate_git_ref(ref: str) -> str:
    cleaned = str(ref or "").strip()
    if not cleaned:
        return ""
    if cleaned.startswith("-"):
        raise ValueError("分支或标签名不能以 '-' 开头")
    if any(ch.isspace() or ch in ("\x00", "\r", "\n") for ch in cleaned) or ".." in cleaned:
        raise ValueError(f"非法的分支或标签名: {cleaned!r}")
    return cleaned


def make_repo_id(url: str, ref: str = "") -> str:
    norm_url = validate_git_url(url)
    norm_ref = validate_git_ref(ref)
    key = f"{norm_url}\0{norm_ref}".encode("utf-8")
    return hashlib.sha1(key).hexdigest()[:12]


def _git_repos_root(root: Path | None = None) -> Path:
    return default_store_root(root) / GIT_REPOS_DIRNAME


def _empty_hooks_dir(root: Path | None = None) -> Path:
    hooks_dir = _git_repos_root(root) / _EMPTY_HOOKS_DIRNAME
    hooks_dir.mkdir(parents=True, exist_ok=True)
    return hooks_dir


def _run_git(
    args: list[str],
    *,
    cwd: Path | None = None,
    root: Path | None = None,
    timeout: float = 120.0,
) -> subprocess.CompletedProcess[str]:
    git_bin = shutil.which("git")
    if not git_bin:
        raise GitUnavailableError("未检测到系统 Git，无法使用第三方插件功能。请先安装 Git。")

    hooks_dir = _empty_hooks_dir(root)
    cmd = [
        git_bin,
        "-c",
        f"core.hooksPath={hooks_dir}",
        "-c",
        "protocol.ext.allow=never",
        "-c",
        "submodule.recurse=false",
        "-c",
        "core.fsmonitor=false",
        *args,
    ]
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    if not env.get("GIT_SSH_COMMAND"):
        env["GIT_SSH_COMMAND"] = "ssh -o BatchMode=yes -o ConnectTimeout=15"

    kwargs: dict[str, Any] = {
        "cwd": str(cwd) if cwd is not None else None,
        "env": env,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "check": False,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    try:
        proc = subprocess.run(cmd, **kwargs)
    except subprocess.TimeoutExpired as exc:
        raise GitSourceError(f"Git 操作超时（>{int(timeout)}s）") from exc
    except OSError as exc:
        raise GitSourceError(f"无法启动 Git 进程: {exc}") from exc

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        if len(detail) > 400:
            detail = detail[:400] + "…"
        raise GitSourceError(detail or f"Git 命令执行失败（退出码 {proc.returncode}）")
    return proc


def ls_remote_commit(
    url: str,
    ref: str = "",
    *,
    root: Path | None = None,
    timeout: float = 20.0,
) -> str:
    """轻量查询远端指定分支/标签或默认分支的最新 commit SHA。"""
    norm_url = validate_git_url(url)
    norm_ref = validate_git_ref(ref)
    target = norm_ref or "HEAD"
    proc = _run_git(["ls-remote", "--", norm_url, target], root=root, timeout=timeout)

    entries: list[tuple[str, str]] = []
    for line in proc.stdout.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and _HEX_SHA_RE.match(parts[0]):
            entries.append((parts[0], parts[1]))

    if not entries:
        if norm_ref and _HEX_SHA_RE.match(norm_ref):
            return norm_ref
        raise GitSourceError(f"远端未找到分支或引用 {target!r}")

    if not norm_ref:
        return entries[0][0]

    preferred_refs = (
        f"refs/heads/{norm_ref}",
        f"refs/tags/{norm_ref}^{{}}",
        f"refs/tags/{norm_ref}",
        norm_ref,
    )
    for wanted in preferred_refs:
        for sha, ref_name in entries:
            if ref_name == wanted:
                return sha
    return entries[0][0]


def sync_git_repo(
    url: str,
    ref: str = "",
    *,
    root: Path | None = None,
    timeout: float = 120.0,
) -> tuple[Path, str]:
    """将远端仓库浅克隆或同步到缓存目录，返回 ``(repo_dir, commit_sha)``。"""
    norm_url = validate_git_url(url)
    norm_ref = validate_git_ref(ref)
    repo_id = make_repo_id(norm_url, norm_ref)
    repos_root = _git_repos_root(root)
    repos_root.mkdir(parents=True, exist_ok=True)
    cache_dir = repos_root / repo_id

    if (cache_dir / ".git").exists():
        try:
            _run_git(["remote", "set-url", "origin", "--", norm_url], cwd=cache_dir, root=root, timeout=15.0)
            fetch_args = ["fetch", "--depth", "1", "origin"]
            if norm_ref:
                fetch_args.extend(["--", norm_ref])
            _run_git(fetch_args, cwd=cache_dir, root=root, timeout=timeout)
            _run_git(["reset", "--hard", "FETCH_HEAD"], cwd=cache_dir, root=root, timeout=30.0)
            _run_git(["clean", "-fdx"], cwd=cache_dir, root=root, timeout=30.0)
        except GitSourceError:
            shutil.rmtree(cache_dir, ignore_errors=True)

    if not (cache_dir / ".git").exists():
        shutil.rmtree(cache_dir, ignore_errors=True)
        clone_args = ["clone", "--depth", "1", "--single-branch"]
        if norm_ref:
            clone_args.extend(["--branch", norm_ref])
        clone_args.extend(["--", norm_url, str(cache_dir)])
        try:
            _run_git(clone_args, root=root, timeout=timeout)
        except GitSourceError:
            if not (norm_ref and _HEX_SHA_RE.match(norm_ref)):
                shutil.rmtree(cache_dir, ignore_errors=True)
                raise
            # 支持直接指定 commit SHA
            shutil.rmtree(cache_dir, ignore_errors=True)
            cache_dir.mkdir(parents=True, exist_ok=True)
            _run_git(["init"], cwd=cache_dir, root=root, timeout=15.0)
            _run_git(["remote", "add", "origin", "--", norm_url], cwd=cache_dir, root=root, timeout=15.0)
            _run_git(["fetch", "--depth", "1", "origin", "--", norm_ref], cwd=cache_dir, root=root, timeout=timeout)
            _run_git(["checkout", "--detach", "FETCH_HEAD"], cwd=cache_dir, root=root, timeout=30.0)

    rev = _run_git(["rev-parse", "HEAD"], cwd=cache_dir, root=root, timeout=15.0)
    commit = rev.stdout.strip()
    return cache_dir, commit


def _inspect_candidate_dir(
    plugin_dir: Path,
    *,
    subpath: str,
    host_version: str | None = None,
) -> tuple[GitDiscoveredPlugin | None, str | None]:
    manifest_path = plugin_dir / MANIFEST_FILENAME
    if not manifest_path.is_file():
        return None, None
    if not (plugin_dir / "__init__.py").is_file():
        return None, f"{subpath}: 存在 {MANIFEST_FILENAME} 但缺少 __init__.py"
    try:
        manifest = parse_manifest_toml(
            manifest_path.read_text(encoding="utf-8"),
            root_path=plugin_dir,
            source="managed",
        )
    except Exception as exc:  # noqa: BLE001
        return None, f"{subpath}: 解析 {MANIFEST_FILENAME} 失败 ({exc})"

    compat_reason = check_manifest_compatibility(manifest, host_version=host_version) or ""
    if not compat_reason and not abi_compatible(manifest.abi):
        compat_reason = f"插件 ABI ({manifest.abi}) 与当前平台不兼容"

    return (
        GitDiscoveredPlugin(
            id=manifest.id,
            name=manifest.name or manifest.id,
            version=manifest.version or "0.0.0",
            summary=manifest.summary,
            subpath=subpath,
            abi=manifest.abi,
            tier=manifest.tier or "public",
            requires=manifest.requires,
            compatible=not bool(compat_reason),
            incompatibility_reason=compat_reason,
        ),
        None,
    )


def scan_git_repo_plugins(
    repo_dir: Path,
    *,
    host_version: str | None = None,
) -> tuple[tuple[GitDiscoveredPlugin, ...], tuple[str, ...]]:
    """纯静态扫描仓库中的插件，支持根目录单插件、一级子目录多插件与 ``plugins/`` 子目录。"""
    root_path = Path(repo_dir)
    if not root_path.is_dir():
        return (), (f"仓库目录不存在: {root_path}",)

    discovered: dict[str, GitDiscoveredPlugin] = {}
    errors: list[str] = []

    def _collect(candidate: Path, subpath: str) -> None:
        item, err = _inspect_candidate_dir(candidate, subpath=subpath, host_version=host_version)
        if err:
            errors.append(err)
        if item is None:
            return
        if item.id in discovered:
            errors.append(f"{subpath}: 插件 ID {item.id!r} 与 {discovered[item.id].subpath} 重复，已跳过")
            return
        discovered[item.id] = item

    # 模式 A：仓库根目录本身就是插件
    if (root_path / MANIFEST_FILENAME).is_file():
        _collect(root_path, ".")
        return tuple(discovered.values()), tuple(errors)

    # 模式 B1：一级子目录（如 flow_schedule/、yysls_gomoku/）
    try:
        entries = sorted(root_path.iterdir(), key=lambda p: p.name.lower())
    except OSError as exc:
        return (), (f"无法读取仓库目录: {exc}",)

    for entry in entries:
        if not entry.is_dir() or entry.is_symlink():
            continue
        if entry.name.startswith(".") or entry.name in _SKIP_SCAN_DIRS:
            continue
        if (entry / MANIFEST_FILENAME).is_file():
            _collect(entry, entry.name)

    # 模式 B2：仓库内 plugins/<id>/ 子目录（前提是 plugins/ 本身不是插件）
    plugins_subdir = root_path / "plugins"
    if (
        plugins_subdir.is_dir()
        and not plugins_subdir.is_symlink()
        and not (plugins_subdir / MANIFEST_FILENAME).is_file()
    ):
        try:
            sub_entries = sorted(plugins_subdir.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            sub_entries = []
        for entry in sub_entries:
            if not entry.is_dir() or entry.is_symlink():
                continue
            if entry.name.startswith(".") or entry.name in _SKIP_SCAN_DIRS:
                continue
            if (entry / MANIFEST_FILENAME).is_file():
                _collect(entry, f"plugins/{entry.name}")

    return tuple(discovered.values()), tuple(errors)


def list_git_sources(*, root: Path | None = None) -> tuple[GitSourceRecord, ...]:
    state = load_store_state(root)
    records: list[GitSourceRecord] = []
    for raw in state.get("git_sources") or []:
        if not isinstance(raw, dict):
            continue
        rec = GitSourceRecord.from_dict(raw)
        if rec.id and rec.url:
            records.append(rec)
    return tuple(records)


def _upsert_git_source(record: GitSourceRecord, *, root: Path | None = None) -> None:
    target_root = default_store_root(root)
    state = load_store_state(target_root)
    sources: list[dict[str, Any]] = [
        dict(item) for item in (state.get("git_sources") or []) if isinstance(item, dict)
    ]
    replaced = False
    for idx, item in enumerate(sources):
        if str(item.get("id") or "") == record.id:
            sources[idx] = record.to_dict()
            replaced = True
            break
    if not replaced:
        sources.append(record.to_dict())
    state["git_sources"] = sources
    save_store_state(state, target_root)


def add_or_refresh_git_source(
    url: str,
    ref: str = "",
    *,
    root: Path | None = None,
    host_version: str | None = None,
    timeout: float = 120.0,
) -> GitSourceRecord:
    """添加或刷新一个 Git 插件源：拉取仓库、静态扫描插件并持久化到 ``state.json``。"""
    norm_url = validate_git_url(url)
    norm_ref = validate_git_ref(ref)
    repo_id = make_repo_id(norm_url, norm_ref)
    cache_dir, commit = sync_git_repo(norm_url, norm_ref, root=root, timeout=timeout)
    plugins, errors = scan_git_repo_plugins(cache_dir, host_version=host_version)

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    record = GitSourceRecord(
        id=repo_id,
        url=norm_url,
        ref=norm_ref,
        last_commit=commit,
        remote_commit=commit,
        last_checked_at=now,
        plugins=plugins,
        scan_errors=errors,
    )
    _upsert_git_source(record, root=root)
    return record


def check_git_source_update(
    source_id: str,
    *,
    root: Path | None = None,
    timeout: float = 20.0,
) -> GitSourceRecord:
    """用 ``git ls-remote`` 轻量检查单个已保存源是否有新提交。"""
    target_root = default_store_root(root)
    existing = next((s for s in list_git_sources(root=target_root) if s.id == source_id), None)
    if existing is None:
        raise GitSourceError(f"未找到 Git 插件源: {source_id}")

    remote_sha = ls_remote_commit(existing.url, existing.ref, root=target_root, timeout=timeout)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    updated = GitSourceRecord(
        id=existing.id,
        url=existing.url,
        ref=existing.ref,
        last_commit=existing.last_commit,
        remote_commit=remote_sha,
        last_checked_at=now,
        plugins=existing.plugins,
        scan_errors=existing.scan_errors,
    )
    _upsert_git_source(updated, root=target_root)
    return updated


def remove_git_source(source_id: str, *, root: Path | None = None) -> bool:
    """移除 Git 仓库源记录并删除本地缓存目录（不影响已安装到 ``installed/`` 的插件）。"""
    target_root = default_store_root(root)
    state = load_store_state(target_root)
    before = list(state.get("git_sources") or [])
    after = [item for item in before if isinstance(item, dict) and str(item.get("id") or "") != source_id]
    if len(after) == len(before):
        return False
    state["git_sources"] = after
    save_store_state(state, target_root)

    cache_dir = _git_repos_root(target_root) / source_id
    if cache_dir.exists():
        try:
            shutil.rmtree(cache_dir)
        except OSError as exc:
            logger.debug("[plugin-git] 清理缓存目录 {} 失败: {}", cache_dir, exc)
    return True


def is_git_plugin_update_available(
    record: ManagedPluginRecord | None,
    *,
    source_commit: str,
    remote_version: str,
) -> bool:
    """判断已安装的 Git 插件是否有可更新版本（commit 变化或版本号升高）。"""
    if record is None:
        return False
    if record.origin == "git":
        if source_commit and record.git_commit and source_commit != record.git_commit:
            return True
    return is_update_available(record.version, remote_version)


def install_plugin_from_git_source(
    source_id: str,
    plugin_id: str,
    *,
    root: Path | None = None,
    refresh: bool = True,
    host_version: str | None = None,
    timeout: float = 120.0,
) -> ManagedPluginRecord:
    """从指定 Git 源安装或更新目标插件到不可变槽位。"""
    target_root = default_store_root(root)
    source = next((s for s in list_git_sources(root=target_root) if s.id == source_id), None)
    if source is None:
        raise GitSourceError(f"未找到 Git 插件源: {source_id}")

    cache_dir = _git_repos_root(target_root) / source.id
    if refresh or not (cache_dir / ".git").exists():
        source = add_or_refresh_git_source(
            source.url,
            source.ref,
            root=target_root,
            host_version=host_version,
            timeout=timeout,
        )
        cache_dir = _git_repos_root(target_root) / source.id

    plugin = next((p for p in source.plugins if p.id == plugin_id), None)
    if plugin is None:
        raise GitSourceError(f"仓库中未找到插件 {plugin_id!r}")
    if not plugin.compatible:
        raise GitSourceError(plugin.incompatibility_reason or f"插件 {plugin_id!r} 与当前宿主不兼容")

    plugin_dir = cache_dir if plugin.subpath in ("", ".") else (cache_dir / plugin.subpath)
    resolved_cache = cache_dir.resolve()
    resolved_plugin = plugin_dir.resolve()
    if not resolved_plugin.is_relative_to(resolved_cache):
        raise GitSourceError(f"非法的插件子路径: {plugin.subpath!r}")

    return install_plugin_dir(
        resolved_plugin,
        root=target_root,
        origin="git",
        git_url=source.url,
        git_ref=source.ref,
        git_subpath=plugin.subpath,
        git_commit=source.last_commit,
        host_version=host_version,
    )
