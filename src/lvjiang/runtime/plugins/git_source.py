"""第三方 Git 仓库插件源：安全拉取、静态扫描、更新检查与受管槽位安装。

设计要点：
- 优先使用系统 ``git`` CLI 作为拉取通道，原生支持 SSH（如 ``git@github.com:user/repo.git``）、
  带凭证私有仓库与任意自建 Git 仓库；
- 未安装系统 ``git`` 时，对公开的 GitHub / GitLab / Gitee HTTPS 仓库提供免 Git 回退通道：
  通过 Git Smart HTTP ``info/refs`` 检查最新 commit，下载平台归档 ZIP 并安全解压后扫描安装；
  同时兼容直接填写仓库主页地址（如 ``https://github.com/user/repo`` 或 ``.../tree/dev``）；
- 所有 ``git`` 调用强制禁用 hooks、ext 协议、submodules 与 fsmonitor，且禁止交互式弹窗，
  防止仅扫描仓库时触发代码执行或后台线程永久卡死；
- 扫描阶段仅静态解析 ``plugin.toml``，绝不 ``import`` 任何插件 Python 代码；
  支持「仓库根目录即插件」「一级子目录即插件」「``plugins/<id>/`` 子目录即插件」三种布局；
- 实际安装通过 ``store.install_plugin_dir`` 物化到 ``installed/<id>/<ver>-<commit8>/``
  不可变槽位，复用现有 ``state.json`` 与 ``pending_gc`` 机制。
"""
from __future__ import annotations

import ctypes
import hashlib
import io
import os
import re
import shutil
import stat
import subprocess
import threading
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from loguru import logger

from ...core.net.http import open_bytes
from .bundle import (
    MAX_PLUGIN_ARCHIVE_BYTES,
    MAX_PLUGIN_EXPANDED_BYTES,
    MAX_PLUGIN_MEMBERS,
    abi_compatible,
)
from .deps import inspect_requirements_file, redact_url_credentials
from .manifest import (
    MANIFEST_FILENAME,
    check_manifest_compatibility,
    parse_manifest_toml,
)
from .store import (
    ManagedPluginRecord,
    _make_staging_dir,
    default_store_root,
    install_plugin_dir,
    is_update_available,
    load_store_state,
    save_store_state,
    store_state_lock,
)

_REPO_CACHE_LOCKS_GUARD = threading.Lock()
_REPO_CACHE_LOCKS: dict[tuple[str, str], threading.RLock] = {}


@contextmanager
def _repo_cache_lock(repo_id: str, *, root: Path | None = None) -> Iterator[None]:
    """按 ``(repos_root, repo_id)`` 串行化本地 Git 缓存目录的拉取、重置与清理。"""
    key = (str(_git_repos_root(root).resolve()), repo_id)
    with _REPO_CACHE_LOCKS_GUARD:
        lock = _REPO_CACHE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _REPO_CACHE_LOCKS[key] = lock
    with lock:
        yield

GIT_REPOS_DIRNAME = "git_repos"
_EMPTY_HOOKS_DIRNAME = ".empty_hooks"
_HTTP_USER_AGENT = "lvjiang-plugin-client"
_MAX_INFO_REFS_BYTES = 8 * 1024 * 1024
_HOSTED_GIT_PROVIDERS: dict[str, tuple[str, str]] = {
    "github.com": ("github", "github.com"),
    "www.github.com": ("github", "github.com"),
    "gitlab.com": ("gitlab", "gitlab.com"),
    "www.gitlab.com": ("gitlab", "gitlab.com"),
    "gitee.com": ("gitee", "gitee.com"),
    "www.gitee.com": ("gitee", "gitee.com"),
}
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
    python_deps: tuple[str, ...] = ()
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
            "python_deps": list(self.python_deps),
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
        raw_py_deps = data.get("python_deps")
        python_deps = (
            tuple(str(x).strip() for x in raw_py_deps if str(x).strip())
            if isinstance(raw_py_deps, list)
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
            python_deps=python_deps,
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


@dataclass(frozen=True)
class _HttpsHostRepo:
    """公开托管平台（GitHub / GitLab / Gitee）的标准化 HTTPS 仓库描述。"""

    provider: str
    host: str
    repo_path: str
    extracted_ref: str = ""

    @property
    def canonical_url(self) -> str:
        return f"https://{self.host}/{self.repo_path}"

    @property
    def git_url(self) -> str:
        return f"{self.canonical_url}.git"

    @property
    def info_refs_url(self) -> str:
        return f"{self.git_url}/info/refs?service=git-upload-pack"

    def archive_zip_url(self, ref_or_sha: str) -> str:
        encoded_ref = urllib.parse.quote(ref_or_sha, safe="")
        if self.provider == "github":
            return f"https://codeload.github.com/{self.repo_path}/zip/{encoded_ref}"
        if self.provider == "gitlab":
            encoded_proj = urllib.parse.quote(self.repo_path, safe="")
            return f"https://gitlab.com/api/v4/projects/{encoded_proj}/repository/archive.zip?sha={encoded_ref}"
        return f"https://gitee.com/{self.repo_path}/repository/archive/{encoded_ref}.zip"


def _parse_https_host_repo(url: str) -> _HttpsHostRepo | None:
    """识别公开托管平台 HTTPS 仓库地址，支持省略 ``.git`` 与网页 ``/tree/<ref>`` 地址。"""
    cleaned = str(url or "").strip()
    if not cleaned:
        return None
    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except ValueError:
        return None

    if parsed.scheme.lower() not in {"http", "https"}:
        return None
    if parsed.username is not None or parsed.password is not None or parsed.port is not None:
        return None
    hostname = (parsed.hostname or "").lower()
    provider_entry = _HOSTED_GIT_PROVIDERS.get(hostname)
    if provider_entry is None:
        return None
    provider, canonical_host = provider_entry

    raw_segments = [urllib.parse.unquote(seg) for seg in parsed.path.split("/") if seg]
    if not raw_segments:
        return None
    if any(seg in {".", ".."} or any(ch.isspace() or ord(ch) < 32 for ch in seg) for seg in raw_segments):
        return None

    extracted_ref = ""
    if provider in {"github", "gitee"}:
        if len(raw_segments) == 2:
            repo_segs = list(raw_segments)
        elif len(raw_segments) >= 4 and raw_segments[2] == "tree":
            repo_segs = [raw_segments[0], raw_segments[1]]
            extracted_ref = "/".join(raw_segments[3:])
        else:
            return None
    else:
        if "-" in raw_segments:
            dash_idx = raw_segments.index("-")
            repo_segs = list(raw_segments[:dash_idx])
            tail = raw_segments[dash_idx + 1:]
            if len(repo_segs) < 2 or len(tail) < 2 or tail[0] != "tree":
                return None
            extracted_ref = "/".join(tail[1:])
        else:
            if len(raw_segments) < 2:
                return None
            repo_segs = list(raw_segments)

    last = repo_segs[-1]
    if last.endswith(".git") and len(last) > 4:
        repo_segs[-1] = last[:-4]
    if any(not seg for seg in repo_segs):
        return None

    return _HttpsHostRepo(
        provider=provider,
        host=canonical_host,
        repo_path="/".join(repo_segs),
        extracted_ref=extracted_ref,
    )


def supports_https_fallback(url: str) -> bool:
    """判断仓库地址是否支持无系统 Git 的公开 HTTPS 回退通道。"""
    return _parse_https_host_repo(url) is not None


def validate_git_url(url: str) -> str:
    cleaned = str(url or "").strip()
    if not cleaned:
        raise ValueError("Git 仓库地址不能为空")
    if cleaned.startswith("-"):
        raise ValueError("Git 仓库地址不能以 '-' 开头")
    if any(ch in cleaned for ch in ("\x00", "\r", "\n")):
        raise ValueError("Git 仓库地址包含非法控制字符")
    hosted = _parse_https_host_repo(cleaned)
    if hosted is not None:
        return hosted.canonical_url
    if cleaned.lower().startswith(("http://", "https://")):
        return cleaned.rstrip("/")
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


def normalize_git_source(url: str, ref: str = "") -> tuple[str, str]:
    """规范化仓库地址与分支引用（自动剥离托管平台 ``.git`` / 尾斜杠并提取 ``/tree/<ref>``）。"""
    cleaned = str(url or "").strip()
    norm_url = validate_git_url(cleaned)
    explicit_ref = validate_git_ref(ref)
    if explicit_ref:
        return norm_url, explicit_ref
    hosted = _parse_https_host_repo(cleaned)
    if hosted is not None and hosted.extracted_ref:
        return norm_url, validate_git_ref(hosted.extracted_ref)
    return norm_url, ""


def make_repo_id(url: str, ref: str = "") -> str:
    norm_url, norm_ref = normalize_git_source(url, ref)
    key = f"{norm_url}\0{norm_ref}".encode("utf-8")
    return hashlib.sha1(key).hexdigest()[:12]


def _git_remote_url(norm_url: str) -> str:
    hosted = _parse_https_host_repo(norm_url)
    return hosted.git_url if hosted is not None else norm_url


def _git_repos_root(root: Path | None = None) -> Path:
    return default_store_root(root) / GIT_REPOS_DIRNAME


def _http_commit_marker_path(repo_id: str, *, root: Path | None = None) -> Path:
    return _git_repos_root(root) / f"{repo_id}.commit"


def _has_repo_cache(cache_dir: Path, *, repo_id: str, root: Path | None = None) -> bool:
    if (cache_dir / ".git").exists():
        return True
    return cache_dir.is_dir() and _http_commit_marker_path(repo_id, root=root).is_file()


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
        detail = redact_url_credentials((proc.stderr or proc.stdout or "").strip())
        if len(detail) > 400:
            detail = detail[:400] + "…"
        raise GitSourceError(detail or f"Git 命令执行失败（退出码 {proc.returncode}）")
    return proc


def _http_get_bytes(
    url: str,
    *,
    timeout: float,
    max_bytes: int,
    headers: dict[str, str] | None = None,
) -> bytes:
    req_headers = {"User-Agent": _HTTP_USER_AGENT}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    try:
        data = open_bytes(req, timeout=timeout, max_bytes=max_bytes + 1)
    except urllib.error.HTTPError as exc:
        if exc.code in {401, 403}:
            raise GitSourceError(
                f"HTTPS 访问被拒绝（HTTP {exc.code}）。若是私有仓库或受限接口，请安装系统 Git 并配置访问凭证。"
            ) from exc
        if exc.code == 404:
            raise GitSourceError(
                "未找到远端仓库或分支（HTTP 404）。请检查仓库地址、分支名；若是私有仓库，请安装系统 Git。"
            ) from exc
        raise GitSourceError(f"HTTPS 请求失败（HTTP {exc.code}）") from exc
    except TimeoutError as exc:
        raise GitSourceError(f"HTTPS 请求超时（>{int(timeout)}s）") from exc
    except urllib.error.URLError as exc:
        raise GitSourceError(f"HTTPS 网络连接失败: {exc.reason}") from exc

    if len(data) > max_bytes:
        raise GitSourceError(f"远端响应体积超过安全上限（>{max_bytes // (1024 * 1024)} MiB）")
    return data


def _parse_git_upload_pack_refs(payload: bytes) -> list[tuple[str, str]]:
    """解析 Git Smart HTTP v1 ``info/refs?service=git-upload-pack`` 响应中的 ref 列表。"""
    entries: list[tuple[str, str]] = []
    pos = 0
    total = len(payload)
    while pos + 4 <= total:
        len_hex = payload[pos : pos + 4]
        try:
            pkt_len = int(len_hex, 16)
        except ValueError as exc:
            raise GitSourceError("远端返回的 Git HTTP 引用格式无效") from exc
        if pkt_len == 0:
            pos += 4
            continue
        if pkt_len < 4 or pos + pkt_len > total:
            raise GitSourceError("远端返回的 Git HTTP 引用数据不完整")
        line_bytes = payload[pos + 4 : pos + pkt_len]
        pos += pkt_len
        if line_bytes.startswith(b"#"):
            continue
        if b"\x00" in line_bytes:
            line_bytes = line_bytes.split(b"\x00", 1)[0]
        line = line_bytes.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) >= 2 and _HEX_SHA_RE.match(parts[0]):
            entries.append((parts[0], parts[1]))
    return entries


def _select_remote_ref_sha(
    entries: list[tuple[str, str]],
    norm_ref: str,
    target: str,
    *,
    allow_first_fallback: bool,
) -> str:
    if not entries:
        if norm_ref and _HEX_SHA_RE.match(norm_ref):
            return norm_ref
        raise GitSourceError(f"远端未找到分支或引用 {target!r}")

    if not norm_ref:
        for sha, ref_name in entries:
            if ref_name == "HEAD":
                return sha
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

    if _HEX_SHA_RE.match(norm_ref):
        return norm_ref
    if allow_first_fallback:
        return entries[0][0]
    raise GitSourceError(f"远端未找到分支或引用 {target!r}")


def _http_ls_remote_commit(
    hosted: _HttpsHostRepo,
    norm_ref: str,
    *,
    timeout: float,
) -> str:
    payload = _http_get_bytes(
        hosted.info_refs_url,
        timeout=timeout,
        max_bytes=_MAX_INFO_REFS_BYTES,
    )
    entries = _parse_git_upload_pack_refs(payload)
    target = norm_ref or "HEAD"
    return _select_remote_ref_sha(
        entries,
        norm_ref,
        target,
        allow_first_fallback=False,
    )


def _extract_repo_archive_safe(raw_zip: bytes, dest_dir: Path) -> None:
    """安全解压平台归档 ZIP，自动剥离唯一的顶层包装目录并拦截路径穿越与 Zip Bomb。"""
    try:
        bundle = zipfile.ZipFile(io.BytesIO(raw_zip))
    except (zipfile.BadZipFile, RuntimeError) as exc:
        raise GitSourceError(f"下载的仓库归档无效或受损（{exc}）") from exc

    with bundle:
        members = bundle.infolist()
        if not members:
            raise GitSourceError("仓库归档为空")
        if len(members) > MAX_PLUGIN_MEMBERS:
            raise GitSourceError(f"仓库归档文件数量超过上限（>{MAX_PLUGIN_MEMBERS}）")

        parsed_files: list[tuple[zipfile.ZipInfo, tuple[str, ...]]] = []
        for info in members:
            raw_name = info.filename
            if "\x00" in raw_name or "\\" in raw_name or raw_name.startswith("/"):
                raise GitSourceError(f"仓库归档包含不安全路径: {raw_name!r}")
            parts = tuple(p for p in raw_name.split("/") if p)
            if not parts:
                continue
            if ":" in parts[0] or any(part in {".", ".."} for part in parts):
                raise GitSourceError(f"仓库归档包含越界路径: {raw_name!r}")
            if info.is_dir():
                continue
            if stat.S_ISLNK(info.external_attr >> 16):
                logger.debug("[plugin-git] 跳过归档符号链接: {}", raw_name)
                continue
            parsed_files.append((info, parts))

        if not parsed_files:
            raise GitSourceError("仓库归档中未包含任何可用文件")

        first_segs = {parts[0] for _info, parts in parsed_files}
        strip_top = len(first_segs) == 1 and all(len(parts) >= 2 for _info, parts in parsed_files)

        dest_root = dest_dir.resolve()
        total_expanded = 0
        written = 0
        for info, parts in parsed_files:
            rel_parts = parts[1:] if strip_top else parts
            if not rel_parts:
                continue
            target = (dest_root / Path(*rel_parts)).resolve()
            if not target.is_relative_to(dest_root):
                raise GitSourceError(f"仓库归档路径越界: {info.filename!r}")
            target.parent.mkdir(parents=True, exist_ok=True)
            with bundle.open(info, "r") as src_stream, target.open("wb") as dst_stream:
                while True:
                    chunk = src_stream.read(65_536)
                    if not chunk:
                        break
                    total_expanded += len(chunk)
                    if total_expanded > MAX_PLUGIN_EXPANDED_BYTES:
                        raise GitSourceError(
                            f"仓库归档解压后体积超过上限（>{MAX_PLUGIN_EXPANDED_BYTES // (1024 * 1024)} MiB）"
                        )
                    dst_stream.write(chunk)
            written += 1

        if written == 0:
            raise GitSourceError("仓库归档中未包含任何可用文件")


def _http_sync_repo(
    hosted: _HttpsHostRepo,
    norm_ref: str,
    *,
    repo_id: str,
    root: Path | None = None,
    timeout: float = 120.0,
) -> tuple[Path, str]:
    repos_root = _git_repos_root(root)
    repos_root.mkdir(parents=True, exist_ok=True)
    cache_dir = repos_root / repo_id
    marker_path = _http_commit_marker_path(repo_id, root=root)

    commit = _http_ls_remote_commit(hosted, norm_ref, timeout=min(timeout, 20.0))
    if cache_dir.is_dir() and not (cache_dir / ".git").exists() and marker_path.is_file():
        try:
            cached_commit = marker_path.read_text(encoding="utf-8").strip()
        except OSError:
            cached_commit = ""
        if cached_commit == commit:
            return cache_dir, commit

    archive_url = hosted.archive_zip_url(commit)
    raw_zip = _http_get_bytes(
        archive_url,
        timeout=timeout,
        max_bytes=MAX_PLUGIN_ARCHIVE_BYTES,
    )
    staging = _make_staging_dir(repos_root, f".{repo_id}-")
    try:
        _extract_repo_archive_safe(raw_zip, staging)
        if cache_dir.exists():
            shutil.rmtree(cache_dir)
        staging.rename(cache_dir)
        marker_path.write_text(f"{commit}\n", encoding="utf-8", newline="\n")
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return cache_dir, commit


def ls_remote_commit(
    url: str,
    ref: str = "",
    *,
    root: Path | None = None,
    timeout: float = 20.0,
) -> str:
    """轻量查询远端指定分支/标签或默认分支的最新 commit SHA。"""
    norm_url, norm_ref = normalize_git_source(url, ref)
    target = norm_ref or "HEAD"
    if not is_git_available():
        hosted = _parse_https_host_repo(norm_url)
        if hosted is None:
            raise GitUnavailableError(
                "未检测到系统 Git；SSH、私有仓库或自建 Git 地址需要安装系统 Git，"
                "仅公开的 GitHub / GitLab / Gitee HTTPS 仓库支持免 Git 拉取。"
            )
        return _http_ls_remote_commit(hosted, norm_ref, timeout=timeout)

    proc = _run_git(["ls-remote", "--", _git_remote_url(norm_url), target], root=root, timeout=timeout)

    entries: list[tuple[str, str]] = []
    for line in proc.stdout.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and _HEX_SHA_RE.match(parts[0]):
            entries.append((parts[0], parts[1]))

    return _select_remote_ref_sha(
        entries,
        norm_ref,
        target,
        allow_first_fallback=True,
    )


def list_git_remote_branches(
    url: str,
    *,
    root: Path | None = None,
    timeout: float = 20.0,
) -> tuple[str, ...]:
    """列出远端仓库的分支名（``refs/heads/*``），供切换分支下拉选择。"""
    norm_url, _ = normalize_git_source(url, "")
    if is_git_available():
        proc = _run_git(
            ["ls-remote", "--heads", "--", _git_remote_url(norm_url)],
            root=root,
            timeout=timeout,
        )
        branches: set[str] = set()
        for line in proc.stdout.splitlines():
            parts = line.strip().split()
            if len(parts) >= 2 and parts[1].startswith("refs/heads/"):
                branch = parts[1][len("refs/heads/"):].strip()
                if branch:
                    branches.add(branch)
        return tuple(sorted(branches))

    hosted = _parse_https_host_repo(norm_url)
    if hosted is None:
        raise GitUnavailableError(
            "未检测到系统 Git；SSH、私有仓库或自建 Git 地址需要安装系统 Git，"
            "仅公开的 GitHub / GitLab / Gitee HTTPS 仓库支持免 Git 拉取。"
        )
    payload = _http_get_bytes(
        hosted.info_refs_url,
        timeout=timeout,
        max_bytes=_MAX_INFO_REFS_BYTES,
    )
    entries = _parse_git_upload_pack_refs(payload)
    branches = {
        ref_name[len("refs/heads/"):].strip()
        for _sha, ref_name in entries
        if ref_name.startswith("refs/heads/")
    }
    return tuple(sorted(name for name in branches if name))


def sync_git_repo(
    url: str,
    ref: str = "",
    *,
    root: Path | None = None,
    timeout: float = 120.0,
) -> tuple[Path, str]:
    """将远端仓库浅克隆或同步到缓存目录，返回 ``(repo_dir, commit_sha)``。"""
    norm_url, norm_ref = normalize_git_source(url, ref)
    repo_id = make_repo_id(norm_url, norm_ref)
    with _repo_cache_lock(repo_id, root=root):
        if not is_git_available():
            hosted = _parse_https_host_repo(norm_url)
            if hosted is None:
                raise GitUnavailableError(
                    "未检测到系统 Git；SSH、私有仓库或自建 Git 地址需要安装系统 Git，"
                    "仅公开的 GitHub / GitLab / Gitee HTTPS 仓库支持免 Git 拉取。"
                )
            return _http_sync_repo(hosted, norm_ref, repo_id=repo_id, root=root, timeout=timeout)

        remote_url = _git_remote_url(norm_url)
        repos_root = _git_repos_root(root)
        repos_root.mkdir(parents=True, exist_ok=True)
        cache_dir = repos_root / repo_id
        marker_path = _http_commit_marker_path(repo_id, root=root)

        if (cache_dir / ".git").exists():
            try:
                _run_git(["remote", "set-url", "origin", "--", remote_url], cwd=cache_dir, root=root, timeout=15.0)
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
            clone_args.extend(["--", remote_url, str(cache_dir)])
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
                _run_git(["remote", "add", "origin", "--", remote_url], cwd=cache_dir, root=root, timeout=15.0)
                _run_git(["fetch", "--depth", "1", "origin", "--", norm_ref], cwd=cache_dir, root=root, timeout=timeout)
                _run_git(["checkout", "--detach", "FETCH_HEAD"], cwd=cache_dir, root=root, timeout=30.0)

        if marker_path.exists():
            try:
                marker_path.unlink()
            except OSError:
                pass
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

    python_deps: tuple[str, ...] = ()
    try:
        python_deps = inspect_requirements_file(plugin_dir)
    except Exception as exc:  # noqa: BLE001
        if not compat_reason:
            compat_reason = str(exc)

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
            python_deps=python_deps,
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
    with store_state_lock(target_root):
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


def _update_existing_git_source(record: GitSourceRecord, *, root: Path | None = None) -> bool:
    """仅更新仍存在于 ``state.json`` 中的源记录；若已被移除或切换分支则放弃写入。"""
    target_root = default_store_root(root)
    with store_state_lock(target_root):
        state = load_store_state(target_root)
        sources: list[dict[str, Any]] = [
            dict(item) for item in (state.get("git_sources") or []) if isinstance(item, dict)
        ]
        for idx, item in enumerate(sources):
            if str(item.get("id") or "") == record.id:
                sources[idx] = record.to_dict()
                state["git_sources"] = sources
                save_store_state(state, target_root)
                return True
        return False


def _replace_git_source(old_id: str, record: GitSourceRecord, *, root: Path | None = None) -> None:
    """把旧源记录原地替换为新源记录，保持列表顺序且只写一次状态。"""
    target_root = default_store_root(root)
    with store_state_lock(target_root):
        state = load_store_state(target_root)
        sources: list[dict[str, Any]] = [
            dict(item) for item in (state.get("git_sources") or []) if isinstance(item, dict)
        ]
        if record.id != old_id and any(str(item.get("id") or "") == record.id for item in sources):
            raise GitSourceError("该仓库的目标分支已作为独立仓库源添加，请先移除重复项")
        for idx, item in enumerate(sources):
            if str(item.get("id") or "") == old_id:
                sources[idx] = record.to_dict()
                break
        else:
            raise GitSourceError(f"未找到 Git 插件源: {old_id}")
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
    norm_url, norm_ref = normalize_git_source(url, ref)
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
    _update_existing_git_source(updated, root=target_root)
    return updated


def _remove_repo_cache(source_id: str, *, root: Path | None = None) -> None:
    cache_dir = _git_repos_root(root) / source_id
    if cache_dir.exists():
        def _retry_rm(func, target, _exc) -> None:
            try:
                os.chmod(target, stat.S_IWRITE)
                func(target)
            except OSError as exc:
                logger.debug("[plugin-git] 清理缓存目录 {} 失败: {}", target, exc)

        try:
            shutil.rmtree(cache_dir, onerror=_retry_rm)
        except OSError as exc:
            logger.debug("[plugin-git] 清理缓存目录 {} 失败: {}", cache_dir, exc)
    marker_path = _http_commit_marker_path(source_id, root=root)
    if marker_path.exists():
        try:
            marker_path.unlink()
        except OSError as exc:
            logger.debug("[plugin-git] 清理缓存标记 {} 失败: {}", marker_path, exc)


def remove_git_source(source_id: str, *, root: Path | None = None) -> bool:
    """移除 Git 仓库源记录并删除本地缓存目录（不影响已安装到 ``installed/`` 的插件）。"""
    target_root = default_store_root(root)
    with store_state_lock(target_root):
        state = load_store_state(target_root)
        before = list(state.get("git_sources") or [])
        after = [item for item in before if isinstance(item, dict) and str(item.get("id") or "") != source_id]
        if len(after) == len(before):
            return False
        state["git_sources"] = after
        save_store_state(state, target_root)
    with _repo_cache_lock(source_id, root=target_root):
        _remove_repo_cache(source_id, root=target_root)
    return True


def switch_git_source_ref(
    source_id: str,
    ref: str,
    *,
    root: Path | None = None,
    host_version: str | None = None,
    timeout: float = 120.0,
) -> GitSourceRecord:
    """把已添加仓库切换为另一个分支：同步新分支后原地替换源并清理旧缓存。

    失败时保留旧源记录与旧缓存不变；不触碰已安装到 ``installed/`` 的插件槽位。
    """
    target_root = default_store_root(root)
    sources = list_git_sources(root=target_root)
    existing = next((s for s in sources if s.id == source_id), None)
    if existing is None:
        raise GitSourceError(f"未找到 Git 插件源: {source_id}")
    norm_url, norm_ref = normalize_git_source(existing.url, ref)
    if norm_ref == existing.ref:
        return existing
    new_id = make_repo_id(norm_url, norm_ref)
    if any(s.id == new_id for s in sources):
        raise GitSourceError("该仓库的目标分支已作为独立仓库源添加，请先移除重复项")

    with _repo_cache_lock(new_id, root=target_root):
        if any(s.id == new_id for s in list_git_sources(root=target_root)):
            raise GitSourceError("该仓库的目标分支已作为独立仓库源添加，请先移除重复项")
        cache_dir, commit = sync_git_repo(norm_url, norm_ref, root=target_root, timeout=timeout)
        try:
            plugins, errors = scan_git_repo_plugins(cache_dir, host_version=host_version)
            now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            record = GitSourceRecord(
                id=new_id,
                url=norm_url,
                ref=norm_ref,
                last_commit=commit,
                remote_commit=commit,
                last_checked_at=now,
                plugins=plugins,
                scan_errors=errors,
            )
            _replace_git_source(existing.id, record, root=target_root)
        except BaseException:
            if not any(s.id == new_id for s in list_git_sources(root=target_root)):
                _remove_repo_cache(new_id, root=target_root)
            raise
    with _repo_cache_lock(existing.id, root=target_root):
        _remove_repo_cache(existing.id, root=target_root)
    return record


def is_git_plugin_update_available(
    record: ManagedPluginRecord | None,
    *,
    source_commit: str,
    remote_version: str,
    source_ref: str | None = None,
    source_url: str | None = None,
) -> bool:
    """判断已安装的 Git 插件是否有可更新版本（commit/分支变化或版本号升高）。"""
    if record is None:
        return False
    if record.origin == "git":
        if source_url and record.git_url and record.git_url != source_url:
            return False
        if source_commit and record.git_commit and source_commit != record.git_commit:
            return True
        if source_ref is not None and record.git_ref != source_ref:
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
    on_progress: Callable[[str], None] | None = None,
) -> ManagedPluginRecord:
    """从指定 Git 源安装或更新目标插件到不可变槽位。"""
    target_root = default_store_root(root)
    source = next((s for s in list_git_sources(root=target_root) if s.id == source_id), None)
    if source is None:
        raise GitSourceError(f"未找到 Git 插件源: {source_id}")

    cache_dir = _git_repos_root(target_root) / source.id
    if refresh or not _has_repo_cache(cache_dir, repo_id=source.id, root=target_root):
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
        on_progress=on_progress,
    )


def fetch_git_repo_plugins(
    url: str,
    ref: str = "",
    *,
    root: Path | None = None,
    host_version: str | None = None,
    timeout: float = 120.0,
) -> tuple[str, str, str, tuple[GitDiscoveredPlugin, ...]]:
    """拉取并静态扫描指定 Git 仓库（不写入第三方 ``git_sources``，供插件中心公开仓库源复用）。"""
    norm_url, norm_ref = normalize_git_source(url, ref)
    cache_dir, commit = sync_git_repo(norm_url, norm_ref, root=root, timeout=timeout)
    plugins, _errors = scan_git_repo_plugins(cache_dir, host_version=host_version)
    return norm_url, norm_ref, commit, plugins


def install_plugin_from_git_repo(
    url: str,
    ref: str,
    subpath: str,
    plugin_id: str,
    *,
    root: Path | None = None,
    origin: str = "store",
    refresh: bool = True,
    host_version: str | None = None,
    timeout: float = 120.0,
    on_progress: Callable[[str], None] | None = None,
) -> ManagedPluginRecord:
    """直接从指定 Git 仓库安装或更新目标插件（默认以 ``origin="store"`` 记入插件中心受管槽位）。"""
    target_root = default_store_root(root)
    norm_url, norm_ref = normalize_git_source(url, ref)
    repo_id = make_repo_id(norm_url, norm_ref)
    cache_dir = _git_repos_root(target_root) / repo_id

    if refresh or not _has_repo_cache(cache_dir, repo_id=repo_id, root=target_root):
        cache_dir, commit = sync_git_repo(norm_url, norm_ref, root=target_root, timeout=timeout)
    else:
        marker = _http_commit_marker_path(repo_id, root=target_root)
        if marker.is_file():
            commit = marker.read_text(encoding="utf-8").strip()
        else:
            commit = _run_git(["rev-parse", "HEAD"], cwd=cache_dir, root=target_root, timeout=15.0).stdout.strip()

    plugins, _errors = scan_git_repo_plugins(cache_dir, host_version=host_version)
    plugin = next((p for p in plugins if p.id == plugin_id), None)
    if plugin is None:
        raise GitSourceError(f"仓库中未找到插件 {plugin_id!r}")
    if not plugin.compatible:
        raise GitSourceError(plugin.incompatibility_reason or f"插件 {plugin_id!r} 与当前宿主不兼容")

    effective_subpath = subpath or plugin.subpath
    plugin_dir = cache_dir if effective_subpath in ("", ".") else (cache_dir / effective_subpath)
    resolved_cache = cache_dir.resolve()
    resolved_plugin = plugin_dir.resolve()
    if not resolved_plugin.is_relative_to(resolved_cache):
        raise GitSourceError(f"非法的插件子路径: {effective_subpath!r}")

    return install_plugin_dir(
        resolved_plugin,
        root=target_root,
        origin=origin,
        git_url=norm_url,
        git_ref=norm_ref,
        git_subpath=effective_subpath,
        git_commit=commit,
        host_version=host_version,
        on_progress=on_progress,
    )
