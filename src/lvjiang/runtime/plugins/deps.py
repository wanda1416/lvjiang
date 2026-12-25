"""第三方插件纯 Python 依赖解析、镜像回退下载与插件内隔离安装器。

核心原则：
1. 所有依赖一律安装在插件槽位内 ``<slot>/<vendor_dir>/``（默认 ``_vendor``），
   禁止向宿主 ``.venv``、冻结包 ``_internal/`` 或系统 ``site-packages`` 写入任何文件。
2. 默认国内镜像优先（阿里云 -> 清华），失败自动回退官方 ``pypi.org``，全部经
   ``lvjiang.core.net.http.open_bytes`` 发起请求（自动继承 Happy Eyeballs 与系统代理）。
3. 支持无 wheel 包由作者在插件内自带：
   - 预置源码包放在 ``<vendor_dir>/``（默认 ``_vendor/``），安装时保留并跳过重装；
   - 离线 wheel 放在 ``<wheel_dir>/``（默认 ``wheels/``），按当前平台 ABI 优先离线安装。
4. 宿主已内置包作为不可变约束：兼容则跳过，冲突则拒绝安装，绝不覆写宿主环境。
"""
from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import posixpath
import re
import secrets
import stat
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from email.parser import Parser
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from loguru import logger
from packaging.markers import default_environment
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet
from packaging.tags import Tag, sys_tags
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import InvalidVersion, Version

from ...core.net.http import open_bytes
from .bundle import MAX_PLUGIN_EXPANDED_BYTES, MAX_PLUGIN_MEMBERS, safe_plugin_path
from .manifest import loads_toml

DEFAULT_VENDOR_DIR = "_vendor"
DEFAULT_WHEEL_DIR = "wheels"
REQUIREMENTS_FILENAME = "requirements.txt"
DEPS_STAMP_FILENAME = ".lvj_deps_stamp.json"
BUNDLED_DISTS_FILENAME = "_bundled_dists.json"

DEFAULT_INDEX_URLS: tuple[str, ...] = (
    "https://mirrors.aliyun.com/pypi/simple/",
    "https://pypi.tuna.tsinghua.edu.cn/simple/",
    "https://pypi.org/simple/",
)
ENV_PYPI_INDEX_URL = "LVJIANG_PLUGIN_PYPI_INDEX_URL"

MAX_SIMPLE_INDEX_BYTES = 16 * 1024 * 1024
MAX_WHEEL_BYTES = 64 * 1024 * 1024
MAX_VENDOR_EXPANDED_BYTES = MAX_PLUGIN_EXPANDED_BYTES
MAX_VENDOR_FILES = MAX_PLUGIN_MEMBERS
MAX_SOLVER_PACKAGES = 128
MAX_BACKTRACK_STEPS = 256

_TOPLEVEL_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DATA_SUBDIR_RE = re.compile(r"^[^/]+\.data/(purelib|platlib)/(.+)$")
_DATA_SKIP_RE = re.compile(r"^[^/]+\.data/([^/]+)/")


class PluginDependencyError(RuntimeError):
    """第三方插件依赖解析、校验或安装失败。"""


@dataclass(frozen=True)
class WheelCandidate:
    """单个候选 wheel（本地离线或远端索引）。"""

    name: str
    version: Version
    filename: str
    tag_rank: int
    url: str = ""
    sha256: str = ""
    local_path: Path | None = None
    requires_python: str = ""
    yanked: bool = False


@dataclass(frozen=True)
class DependencyInstallResult:
    """单次插件依赖安装结果摘要。"""

    installed: dict[str, str]
    skipped_host: tuple[str, ...]
    skipped_prebundled: tuple[str, ...]
    from_local_wheels: tuple[str, ...]
    requirements_sha256: str
    abi: str


def sanitize_url_for_log(url: str) -> str:
    """脱敏 URL 中的 userinfo（用户名/密码/Token），用于日志输出。"""
    try:
        parsed = urllib.parse.urlsplit(url)
        if parsed.username or parsed.password:
            host = parsed.hostname or ""
            if ":" in host:
                host = f"[{host}]"
            netloc = f"{host}:{parsed.port}" if parsed.port else host
            return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))
        return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    except Exception:  # noqa: BLE001
        return url


_URL_USERINFO_RE = re.compile(r"(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*://)(?P<userinfo>[^/\s@]+@)")


def redact_url_credentials(text: str) -> str:
    """脱敏任意文本（如 git 错误输出）中所有 URL 的 userinfo。"""
    return _URL_USERINFO_RE.sub(r"\g<scheme>", str(text or ""))


def resolve_index_urls(index_urls: tuple[str, ...] | list[str] | None = None) -> tuple[str, ...]:
    """解析 PyPI Simple 镜像列表，支持环境变量前置覆盖，并保证末位回退顺序去重。"""
    urls: list[str] = []
    env_override = os.environ.get(ENV_PYPI_INDEX_URL, "").strip()
    if env_override:
        urls.append(env_override)
    base = tuple(index_urls) if index_urls is not None else DEFAULT_INDEX_URLS
    urls.extend(base)

    seen: set[str] = set()
    normalized: list[str] = []
    for raw in urls:
        text = str(raw or "").strip()
        if not text:
            continue
        if not text.endswith("/"):
            text += "/"
        if text not in seen:
            seen.add(text)
            normalized.append(text)
    return tuple(normalized)


def _eval_marker(req: Requirement, env: dict[str, str], extras: tuple[str, ...] = ()) -> bool:
    if req.marker is None:
        return True
    if not extras:
        return bool(req.marker.evaluate({**env, "extra": ""}))
    return any(bool(req.marker.evaluate({**env, "extra": ext})) for ext in extras)


def _collect_dist_closure(
    root_reqs: list[Requirement],
    *,
    env: dict[str, str],
) -> dict[str, str]:
    """从顶层依赖递归展开当前环境下的运行时发行包版本映射（不引入 dev 依赖）。"""
    dists_by_name: dict[str, importlib.metadata.Distribution] = {}
    for dist in importlib.metadata.distributions():
        raw_name = dist.metadata.get("Name") if dist.metadata else None
        if not raw_name:
            continue
        canon = str(canonicalize_name(str(raw_name)))
        dists_by_name.setdefault(canon, dist)

    resolved: dict[str, str] = {}
    queue: list[tuple[str, tuple[str, ...]]] = []
    seen_extras: set[tuple[str, str]] = set()

    for req in root_reqs:
        if not _eval_marker(req, env):
            continue
        req_canon = str(canonicalize_name(req.name))
        extras = tuple(sorted(req.extras))
        queue.append((req_canon, extras))

    while queue:
        pkg_name, extras = queue.pop(0)
        found_dist = dists_by_name.get(pkg_name)
        if found_dist is None:
            continue
        resolved.setdefault(pkg_name, str(found_dist.version))

        req_extras = extras or ("",)
        unseen = tuple(ext for ext in req_extras if (pkg_name, ext) not in seen_extras)
        if not unseen:
            continue
        for ext in unseen:
            seen_extras.add((pkg_name, ext))

        for raw_dep in found_dist.requires or ():
            try:
                dep_req = Requirement(raw_dep)
            except InvalidRequirement:
                continue
            if not _eval_marker(dep_req, env, extras=extras):
                continue
            dep_canon = canonicalize_name(dep_req.name)
            dep_extras = tuple(sorted(dep_req.extras))
            queue.append((dep_canon, dep_extras))

    return resolved


def collect_runtime_host_distributions(pyproject_path: Path | None = None) -> dict[str, str]:
    """收集宿主运行时实际携带的发行包清单（排除 ``dev`` 可选依赖）。"""
    env = {k: str(v) for k, v in default_environment().items()}
    root_reqs: list[Requirement] = []

    if pyproject_path is not None and pyproject_path.is_file():
        data = loads_toml(pyproject_path.read_text(encoding="utf-8"))
        raw_deps = data.get("project", {}).get("dependencies") or ()
        for item in raw_deps:
            try:
                root_reqs.append(Requirement(str(item)))
            except InvalidRequirement:
                continue
    else:
        try:
            raw_reqs = importlib.metadata.requires("lvjiang") or ()
        except importlib.metadata.PackageNotFoundError:
            raw_reqs = ()
        for item in raw_reqs:
            try:
                req = Requirement(item)
            except InvalidRequirement:
                continue
            if "extra ==" in str(req.marker or "") or "extra==" in str(req.marker or ""):
                continue
            root_reqs.append(req)

    if not root_reqs:
        # 源码直接运行且未 editable 安装时兜底读取仓库根目录 pyproject.toml
        candidate = Path(__file__).resolve().parents[4] / "pyproject.toml"
        if candidate.is_file() and candidate != pyproject_path:
            return collect_runtime_host_distributions(candidate)
        return {}

    return _collect_dist_closure(root_reqs, env=env)


def host_bundled_distributions() -> dict[str, Version]:
    """返回当前宿主运行时已内置的不可变发行包版本表。

    冻结发行包优先读取随包打入的 ``lvjiang/_bundled_dists.json``，
    开发模式读取当前解释器的运行时依赖闭包。
    """
    bundled_file = Path(__file__).resolve().parents[2] / BUNDLED_DISTS_FILENAME
    raw_map: dict[str, str]
    if bundled_file.is_file():
        try:
            loaded = json.loads(bundled_file.read_text(encoding="utf-8"))
            raw_map = (
                {canonicalize_name(str(k)): str(v) for k, v in loaded.items()}
                if isinstance(loaded, dict)
                else {}
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("[plugin-deps] 读取 {} 失败: {}", bundled_file, exc)
            raw_map = {}
    else:
        raw_map = collect_runtime_host_distributions()

    result: dict[str, Version] = {}
    for name, ver_str in raw_map.items():
        try:
            result[canonicalize_name(name)] = Version(ver_str)
        except InvalidVersion:
            continue
    return result


def _strip_inline_comment(line: str) -> str:
    in_quote = False
    for idx, ch in enumerate(line):
        if ch in {'"', "'"}:
            in_quote = not in_quote
        elif ch == "#" and not in_quote and (idx == 0 or line[idx - 1].isspace()):
            return line[:idx]
    return line


def parse_requirements_text(
    text: str,
    *,
    env: dict[str, str] | None = None,
) -> list[Requirement]:
    """按安全子集解析 ``requirements.txt``；拒绝任何选项旗标、URL 与本地路径。"""
    resolved_env = env or {k: str(v) for k, v in default_environment().items()}
    logical_lines: list[tuple[int, str]] = []
    buffer = ""
    start_line = 1

    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.rstrip()
        if not buffer:
            start_line = lineno
        if stripped.endswith("\\"):
            buffer += stripped[:-1] + " "
            continue
        buffer += stripped
        logical_lines.append((start_line, buffer.strip()))
        buffer = ""
    if buffer:
        logical_lines.append((start_line, buffer.strip()))

    requirements: list[Requirement] = []
    for lineno, raw in logical_lines:
        cleaned = _strip_inline_comment(raw).strip()
        if not cleaned:
            continue
        if cleaned.startswith("-"):
            raise PluginDependencyError(
                f"requirements.txt 第 {lineno} 行包含不允许的 pip 指令或选项: {cleaned!r}"
            )
        if "://" in cleaned or cleaned.startswith(("git+", "hg+", "svn+", "bzr+", ".", "/", "\\")):
            raise PluginDependencyError(
                f"requirements.txt 第 {lineno} 行不允许使用 URL 或本地路径依赖: {cleaned!r}"
            )
        try:
            req = Requirement(cleaned)
        except InvalidRequirement as exc:
            raise PluginDependencyError(
                f"requirements.txt 第 {lineno} 行格式无效 ({cleaned!r}): {exc}"
            ) from exc
        if req.url:
            raise PluginDependencyError(
                f"requirements.txt 第 {lineno} 行不允许直接 URL 依赖: {cleaned!r}"
            )
        if _eval_marker(req, resolved_env):
            requirements.append(req)

    return requirements


def inspect_requirements_file(
    plugin_dir: Path,
    *,
    env: dict[str, str] | None = None,
) -> tuple[str, ...]:
    """静态扫描插件目录的 ``requirements.txt``，返回当前环境适用的依赖声明列表。"""
    req_path = Path(plugin_dir) / REQUIREMENTS_FILENAME
    if not req_path.is_file():
        return ()
    text = req_path.read_bytes().decode("utf-8-sig")
    reqs = parse_requirements_text(text, env=env)
    return tuple(str(req) for req in reqs)


def scan_prebundled_vendor(vendor_dir: Path) -> tuple[dict[str, Version], set[str]]:
    """识别作者已自带在 ``<vendor_dir>/`` 中的发行包与顶层模块名。"""
    versions: dict[str, Version] = {}
    names: set[str] = set()
    if not vendor_dir.is_dir():
        return versions, names

    for entry in sorted(vendor_dir.iterdir(), key=lambda p: p.name.lower()):
        if entry.is_symlink():
            continue
        if entry.is_dir() and entry.name.endswith(".dist-info"):
            meta_file = entry / "METADATA"
            if meta_file.is_file():
                parsed = Parser().parsestr(meta_file.read_text(encoding="utf-8", errors="replace"), headersonly=True)
                raw_name = parsed.get("Name")
                raw_ver = parsed.get("Version")
                if raw_name:
                    canon = canonicalize_name(raw_name)
                    names.add(canon)
                    if raw_ver:
                        try:
                            versions[canon] = Version(raw_ver.strip())
                        except InvalidVersion:
                            pass
            continue

        if entry.name.startswith(".") or entry.name == "__pycache__":
            continue
        if entry.is_dir() and (entry / "__init__.py").is_file():
            names.add(canonicalize_name(entry.name))
        elif entry.is_file():
            stem = entry.name.split(".", 1)[0]
            if _TOPLEVEL_NAME_RE.match(stem):
                names.add(canonicalize_name(stem))

    return versions, names


def _scan_prebundled_requires(vendor_dir: Path) -> dict[str, tuple[str, ...]]:
    """读取预置 ``<vendor_dir>/*.dist-info/METADATA`` 中的 ``Requires-Dist`` 声明。"""
    requires_map: dict[str, tuple[str, ...]] = {}
    if not vendor_dir.is_dir():
        return requires_map
    for entry in sorted(vendor_dir.iterdir(), key=lambda p: p.name.lower()):
        if entry.is_symlink() or not (entry.is_dir() and entry.name.endswith(".dist-info")):
            continue
        meta_file = entry / "METADATA"
        if not meta_file.is_file():
            continue
        parsed = Parser().parsestr(
            meta_file.read_text(encoding="utf-8", errors="replace"),
            headersonly=True,
        )
        raw_name = parsed.get("Name")
        if not raw_name:
            continue
        canon = str(canonicalize_name(raw_name))
        requires_map[canon] = tuple(str(x) for x in (parsed.get_all("Requires-Dist") or ()))
    return requires_map


def scan_local_wheels(
    wheel_dir: Path,
    *,
    supported_tags: list[Tag] | None = None,
) -> dict[str, list[WheelCandidate]]:
    """扫描插件内离线 ``wheels/`` 目录，按当前平台 ABI 优先级索引可用 wheel。"""
    result: dict[str, list[WheelCandidate]] = {}
    if not wheel_dir.is_dir():
        return result

    tags = supported_tags if supported_tags is not None else list(sys_tags())
    tag_index = {tag: idx for idx, tag in enumerate(tags)}

    for entry in sorted(wheel_dir.iterdir(), key=lambda p: p.name.lower()):
        if entry.is_symlink() or not entry.is_file() or entry.suffix.lower() != ".whl":
            continue
        try:
            pkg_name, version, _build, wheel_tags = parse_wheel_filename(entry.name)
        except Exception as exc:  # noqa: BLE001
            logger.debug("[plugin-deps] 跳过非法 wheel 文件名 {}: {}", entry.name, exc)
            continue

        best_rank: int | None = None
        for tag in wheel_tags:
            rank = tag_index.get(tag)
            if rank is not None and (best_rank is None or rank < best_rank):
                best_rank = rank
        if best_rank is None:
            continue

        canon = canonicalize_name(pkg_name)
        result.setdefault(canon, []).append(
            WheelCandidate(
                name=canon,
                version=version,
                filename=entry.name,
                tag_rank=best_rank,
                local_path=entry,
            )
        )

    for items in result.values():
        items.sort(key=lambda item: (item.version, -item.tag_rank), reverse=True)
    return result


class _SimpleHTMLParser(HTMLParser):
    """PEP 503 Simple HTML 索引解析器。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.files: list[dict[str, Any]] = []
        self._current_attrs: dict[str, str | None] | None = None
        self._current_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "a":
            self._current_attrs = {k.lower(): v for k, v in attrs}
            self._current_text = []

    def handle_data(self, data: str) -> None:
        if self._current_attrs is not None:
            self._current_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._current_attrs is not None:
            href = (self._current_attrs.get("href") or "").strip()
            text = "".join(self._current_text).strip()
            filename = text or posixpath.basename(urllib.parse.urlparse(href).path)
            sha256 = ""
            clean_href, fragment = urllib.parse.urldefrag(href)
            if fragment.startswith("sha256="):
                sha256 = fragment[len("sha256=") :].strip().lower()
            yanked_raw = self._current_attrs.get("data-yanked")
            self.files.append({
                "filename": filename,
                "url": clean_href,
                "hashes": {"sha256": sha256} if sha256 else {},
                "requires-python": self._current_attrs.get("data-requires-python") or "",
                "yanked": yanked_raw is not None,
            })
            self._current_attrs = None
            self._current_text = []


def _default_fetch_bytes(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    max_bytes: int = MAX_SIMPLE_INDEX_BYTES,
    timeout: float = 30.0,
) -> bytes:
    req = urllib.request.Request(url, headers=headers or {})
    return open_bytes(req, timeout=timeout, max_bytes=max_bytes)


def _is_safe_http_url(url: str) -> bool:
    try:
        scheme = urllib.parse.urlsplit(url).scheme.lower()
    except ValueError:
        return False
    return scheme in {"http", "https"}


def _parse_simple_response(
    raw: bytes,
    *,
    base_url: str,
) -> list[dict[str, Any]]:
    stripped = raw.lstrip()
    if stripped.startswith(b"{"):
        data = json.loads(raw.decode("utf-8"))
        raw_files = data.get("files") if isinstance(data, dict) else None
        if not isinstance(raw_files, list):
            return []
        normalized: list[dict[str, Any]] = []
        for entry in raw_files:
            if not isinstance(entry, dict):
                continue
            href = str(entry.get("url") or "").strip()
            if not href:
                continue
            full_url = urllib.parse.urljoin(base_url, href)
            if not _is_safe_http_url(full_url):
                continue
            normalized.append({
                "filename": str(entry.get("filename") or posixpath.basename(urllib.parse.urlparse(href).path)),
                "url": full_url,
                "hashes": entry.get("hashes") if isinstance(entry.get("hashes"), dict) else {},
                "requires-python": str(entry.get("requires-python") or ""),
                "yanked": bool(entry.get("yanked", False)),
            })
        return normalized

    parser = _SimpleHTMLParser()
    parser.feed(raw.decode("utf-8", errors="replace"))
    safe_files: list[dict[str, Any]] = []
    for entry in parser.files:
        full_url = urllib.parse.urljoin(base_url, str(entry["url"]))
        if not _is_safe_http_url(full_url):
            continue
        entry["url"] = full_url
        safe_files.append(entry)
    return safe_files


def _select_best_wheel_per_version(
    files: list[dict[str, Any]],
    *,
    package_name: str,
    supported_tags: list[Tag],
    python_version: Version,
    allow_yanked: bool,
) -> tuple[list[WheelCandidate], bool]:
    """从 Simple API 文件列表筛选兼容当前 Python 与 ABI 的 wheel；返回 ``(candidates, saw_any_files)``。"""
    tag_index = {tag: idx for idx, tag in enumerate(supported_tags)}
    best_by_version: dict[Version, WheelCandidate] = {}
    saw_any_files = False

    for entry in files:
        filename = str(entry.get("filename") or "").strip()
        if not filename:
            continue
        saw_any_files = True
        if not filename.lower().endswith(".whl"):
            continue
        yanked = bool(entry.get("yanked", False))
        if yanked and not allow_yanked:
            continue

        req_py = str(entry.get("requires-python") or "").strip()
        if req_py:
            try:
                if not SpecifierSet(req_py).contains(python_version, prereleases=True):
                    continue
            except Exception:  # noqa: BLE001
                pass

        try:
            whl_name, version, _build, wheel_tags = parse_wheel_filename(filename)
        except Exception:  # noqa: BLE001
            continue
        if canonicalize_name(whl_name) != package_name:
            continue

        best_rank: int | None = None
        for tag in wheel_tags:
            rank = tag_index.get(tag)
            if rank is not None and (best_rank is None or rank < best_rank):
                best_rank = rank
        if best_rank is None:
            continue

        hashes = entry.get("hashes") or {}
        sha256 = str(hashes.get("sha256") or "").strip().lower() if isinstance(hashes, dict) else ""
        candidate = WheelCandidate(
            name=package_name,
            version=version,
            filename=filename,
            tag_rank=best_rank,
            url=str(entry.get("url") or ""),
            sha256=sha256,
            requires_python=req_py,
            yanked=yanked,
        )
        prev = best_by_version.get(version)
        if prev is None or candidate.tag_rank < prev.tag_rank:
            best_by_version[version] = candidate

    ordered = sorted(best_by_version.values(), key=lambda c: c.version, reverse=True)
    return ordered, saw_any_files


def _query_remote_wheels(
    package_name: str,
    *,
    index_urls: tuple[str, ...],
    supported_tags: list[Tag],
    python_version: Version,
    allow_yanked: bool,
    fetch: Callable[..., bytes],
    timeout: float,
) -> list[WheelCandidate]:
    """依次尝试镜像源查询预编译 wheel；全部失败或无可用 wheel 时抛出可行动错误。"""
    canon = canonicalize_name(package_name)
    errors: list[str] = []
    saw_sdist_only = False

    for idx_pos, index_url in enumerate(index_urls):
        project_url = urllib.parse.urljoin(index_url, f"{canon}/")
        safe_index = sanitize_url_for_log(index_url)
        try:
            raw = fetch(
                project_url,
                headers={"Accept": "application/vnd.pypi.simple.v1+json, text/html;q=0.5"},
                max_bytes=MAX_SIMPLE_INDEX_BYTES,
                timeout=timeout,
            )
            files = _parse_simple_response(raw, base_url=project_url)
        except urllib.error.HTTPError as exc:
            errors.append(f"{safe_index} -> HTTP {exc.code}")
            logger.debug("[plugin-deps] 查询 {} 失败 ({} -> HTTP {})，尝试下一源", canon, safe_index, exc.code)
            continue
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{safe_index} -> {exc}")
            logger.debug("[plugin-deps] 查询 {} 失败 ({} -> {})，尝试下一源", canon, safe_index, exc)
            continue

        candidates, saw_any = _select_best_wheel_per_version(
            files,
            package_name=canon,
            supported_tags=supported_tags,
            python_version=python_version,
            allow_yanked=allow_yanked,
        )
        if candidates:
            if idx_pos > 0:
                logger.info("[plugin-deps] 依赖 {} 通过备用镜像 {} 解析成功", canon, safe_index)
            return candidates
        if saw_any:
            saw_sdist_only = True
            errors.append(f"{safe_index} -> 仅存在源码包或无匹配当前平台的 wheel")
        else:
            errors.append(f"{safe_index} -> 未找到发行文件")

    if saw_sdist_only:
        raise PluginDependencyError(
            f"依赖 {canon!r} 没有匹配当前平台的预编译 wheel（可能是纯源码包 .tar.gz）；"
            f"请联系插件作者将其放入插件目录的 {DEFAULT_VENDOR_DIR}/ 或将编译好的 .whl 放入 {DEFAULT_WHEEL_DIR}/。\n"
            f"尝试源结果：{'；'.join(errors)}"
        )
    raise PluginDependencyError(
        f"无法从 PyPI 镜像源获取依赖 {canon!r}：{'；'.join(errors)}"
    )


def _read_wheel_raw_requires_dist(wheel_path: Path) -> tuple[str, ...]:
    try:
        with zipfile.ZipFile(wheel_path) as zf:
            meta_name = next(
                (name for name in zf.namelist() if name.endswith(".dist-info/METADATA")),
                None,
            )
            if meta_name is None:
                return ()
            raw_meta = zf.read(meta_name).decode("utf-8", errors="replace")
    except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
        raise PluginDependencyError(f"读取 wheel 元数据失败 ({wheel_path.name}): {exc}") from exc

    parsed = Parser().parsestr(raw_meta, headersonly=True)
    return tuple(str(x) for x in (parsed.get_all("Requires-Dist") or ()))


def _read_wheel_requires_dist(
    wheel_path: Path,
    *,
    env: dict[str, str],
    extras: tuple[str, ...],
) -> list[Requirement]:
    reqs: list[Requirement] = []
    for raw_dep in _read_wheel_raw_requires_dist(wheel_path):
        try:
            req = Requirement(raw_dep)
        except InvalidRequirement:
            continue
        if _eval_marker(req, env, extras=extras):
            reqs.append(req)
    return reqs


def _parse_extra_requires_dist(
    raw_requires: Iterable[str],
    *,
    env: dict[str, str],
    extras: tuple[str, ...],
) -> list[Requirement]:
    """仅提取由指定 ``extras`` 激活的条件依赖（排除无 extra 时已生效的常规依赖）。"""
    if not extras:
        return []
    reqs: list[Requirement] = []
    for raw_dep in raw_requires:
        try:
            req = Requirement(raw_dep)
        except InvalidRequirement:
            continue
        if req.marker is None:
            continue
        if not _eval_marker(req, env) and _eval_marker(req, env, extras=extras):
            reqs.append(req)
    return reqs


def _is_valid_cached_zip(path: Path) -> bool:
    try:
        with zipfile.ZipFile(path) as zf:
            return zf.testzip() is None
    except (OSError, zipfile.BadZipFile, RuntimeError):
        return False


def _download_wheel_to_cache(
    candidate: WheelCandidate,
    *,
    cache_dir: Path,
    fetch: Callable[..., bytes],
    timeout: float,
) -> Path:
    if candidate.local_path is not None:
        return candidate.local_path

    if Path(candidate.filename).name != candidate.filename or not safe_plugin_path(candidate.filename):
        raise PluginDependencyError(f"非法的 wheel 文件名: {candidate.filename!r}")

    cache_dir.mkdir(parents=True, exist_ok=True)
    cached_path = cache_dir / candidate.filename
    if cached_path.is_file():
        data = cached_path.read_bytes()
        if candidate.sha256:
            if hashlib.sha256(data).hexdigest() == candidate.sha256:
                return cached_path
        elif _is_valid_cached_zip(cached_path):
            return cached_path
        logger.warning("[plugin-deps] 本地缓存 wheel 已损坏或校验失败，重新下载: {}", candidate.filename)
        cached_path.unlink(missing_ok=True)

    if not candidate.url or not _is_safe_http_url(candidate.url):
        raise PluginDependencyError(f"wheel {candidate.filename} 缺少合法下载地址")

    data = fetch(candidate.url, max_bytes=MAX_WHEEL_BYTES, timeout=timeout)
    if len(data) > MAX_WHEEL_BYTES:
        raise PluginDependencyError(f"wheel {candidate.filename} 超过大小上限")
    if candidate.sha256:
        actual = hashlib.sha256(data).hexdigest()
        if actual != candidate.sha256:
            raise PluginDependencyError(
                f"wheel {candidate.filename} sha256 校验失败（期望 {candidate.sha256}，实际 {actual}）"
            )

    tmp_path = cache_dir / f".{candidate.filename}.{secrets.token_hex(6)}.tmp"
    try:
        tmp_path.write_bytes(data)
        if not candidate.sha256 and not _is_valid_cached_zip(tmp_path):
            raise PluginDependencyError(f"下载的 wheel {candidate.filename} 不是有效的 ZIP 归档")
        os.replace(tmp_path, cached_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
    return cached_path


def _wheel_target_relpath(member_name: str) -> str | None:
    """按 PEP 427 将 wheel 内成员路径映射为 ``_vendor`` 相对路径。"""
    if not safe_plugin_path(member_name):
        raise PluginDependencyError(f"wheel 包含不安全路径: {member_name!r}")

    data_match = _DATA_SUBDIR_RE.match(member_name)
    if data_match:
        rel = data_match.group(2)
        if not safe_plugin_path(rel):
            raise PluginDependencyError(f"wheel .data 包含不安全路径: {member_name!r}")
        return rel

    if _DATA_SKIP_RE.match(member_name):
        return None
    return member_name


def _extract_wheel_safe(
    wheel_path: Path,
    target_vendor_dir: Path,
    *,
    running_bytes: int,
    running_files: int,
) -> tuple[int, int]:
    """安全分块解压单个 wheel 到插件 ``_vendor/`` 目录，防范 Zip Bomb 且不覆盖作者已自带的文件。"""
    target_root = target_vendor_dir.resolve()
    chunk_size = 64 * 1024
    try:
        with zipfile.ZipFile(wheel_path) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                if stat.S_ISLNK(info.external_attr >> 16):
                    raise PluginDependencyError(f"wheel 不允许包含符号链接: {info.filename!r}")
                rel = _wheel_target_relpath(info.filename)
                if rel is None:
                    continue

                dest = (target_root / rel).resolve()
                if not dest.is_relative_to(target_root):
                    raise PluginDependencyError(f"wheel 解压路径越界: {info.filename!r}")

                running_files += 1
                if running_files > MAX_VENDOR_FILES:
                    raise PluginDependencyError(f"插件依赖文件总数超过上限（>{MAX_VENDOR_FILES}）")

                if dest.exists():
                    # 保留作者自带文件或先安装文件，绝不静默覆盖
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                member_bytes = 0
                try:
                    with zf.open(info) as src_stream, dest.open("wb") as out_stream:
                        while True:
                            chunk = src_stream.read(chunk_size)
                            if not chunk:
                                break
                            member_bytes += len(chunk)
                            running_bytes += len(chunk)
                            if member_bytes > MAX_WHEEL_BYTES:
                                raise PluginDependencyError(f"wheel 单文件实际解压体积超限: {info.filename!r}")
                            if running_bytes > MAX_VENDOR_EXPANDED_BYTES:
                                raise PluginDependencyError(
                                    f"插件依赖解压总体积超过上限（>{MAX_VENDOR_EXPANDED_BYTES // (1024 * 1024)} MiB）"
                                )
                            out_stream.write(chunk)
                except Exception:
                    dest.unlink(missing_ok=True)
                    raise
    except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
        if isinstance(exc, PluginDependencyError):
            raise
        raise PluginDependencyError(f"解压 wheel 失败 ({wheel_path.name}): {exc}") from exc

    return running_bytes, running_files


def _dir_content_digest(directory: Path | None) -> str:
    if directory is None or not directory.is_dir():
        return ""
    hasher = hashlib.sha256()
    root = directory.resolve()
    for path in sorted(root.rglob("*"), key=lambda p: p.as_posix()):
        if path.is_symlink() or not path.is_file():
            continue
        if "__pycache__" in path.parts or path.suffix.lower() in {".pyc", ".pyo"}:
            continue
        rel = path.relative_to(root).as_posix()
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(path.read_bytes())
    return hasher.hexdigest()


def compute_deps_fingerprint(
    req_bytes: bytes,
    *,
    vendor_dir: Path | None,
    wheel_dir: Path | None,
    abi: str,
) -> str:
    """计算影响插件依赖解析结果的确定性指纹，用于同依赖升级秒级复用。"""
    hasher = hashlib.sha256()
    hasher.update(abi.encode("utf-8"))
    hasher.update(b"\0")
    hasher.update(req_bytes)
    hasher.update(b"\0")
    hasher.update(_dir_content_digest(vendor_dir).encode("utf-8"))
    hasher.update(b"\0")
    hasher.update(_dir_content_digest(wheel_dir).encode("utf-8"))
    return hasher.hexdigest()


def _allows_prereleases(specifiers: list[SpecifierSet]) -> bool:
    return any(bool(spec.prereleases) for spec in specifiers)


def _specifiers_compatible(
    version: Version,
    specifiers: list[SpecifierSet],
    *,
    allow_prereleases: bool | None = None,
) -> bool:
    prereleases = _allows_prereleases(specifiers) if allow_prereleases is None else allow_prereleases
    if not specifiers:
        return prereleases or not version.is_prerelease
    return all(spec.contains(version, prereleases=prereleases) for spec in specifiers)


def _has_exact_pin(specifiers: list[SpecifierSet]) -> bool:
    return any(sp.operator in {"==", "==="} for spec in specifiers for sp in spec)


def install_plugin_requirements(
    source_plugin_dir: Path,
    target_vendor_dir: Path,
    *,
    wheel_dir: Path | None = None,
    cache_dir: Path | None = None,
    index_urls: tuple[str, ...] | list[str] | None = None,
    host_dists: dict[str, Version] | None = None,
    supported_tags: list[Tag] | None = None,
    env: dict[str, str] | None = None,
    fetch: Callable[..., bytes] | None = None,
    timeout: float = 30.0,
    on_progress: Callable[[str], None] | None = None,
) -> DependencyInstallResult:
    """解析并安装插件 ``requirements.txt`` 到插件槽位内的 ``target_vendor_dir``。"""
    from .bundle import current_platform_abi

    src_dir = Path(source_plugin_dir)
    req_file = src_dir / REQUIREMENTS_FILENAME
    resolved_env = env or {k: str(v) for k, v in default_environment().items()}
    py_ver_str = resolved_env.get("python_version") or "3.12"
    py_version = Version(py_ver_str)
    tags = supported_tags if supported_tags is not None else list(sys_tags())
    abi = current_platform_abi()
    eff_cache = cache_dir or (src_dir / ".wheel_cache")
    eff_fetch = fetch or _default_fetch_bytes
    eff_indexes = resolve_index_urls(index_urls)

    req_bytes = req_file.read_bytes() if req_file.is_file() else b""
    fingerprint = compute_deps_fingerprint(
        req_bytes,
        vendor_dir=target_vendor_dir,
        wheel_dir=wheel_dir,
        abi=abi,
    )

    if not req_file.is_file():
        return DependencyInstallResult(
            installed={},
            skipped_host=(),
            skipped_prebundled=(),
            from_local_wheels=(),
            requirements_sha256=fingerprint,
            abi=abi,
        )

    top_reqs = parse_requirements_text(req_bytes.decode("utf-8-sig"), env=resolved_env)
    prebundled_versions, prebundled_names = scan_prebundled_vendor(target_vendor_dir)
    prebundled_requires = _scan_prebundled_requires(target_vendor_dir)
    eff_host = host_dists if host_dists is not None else host_bundled_distributions()
    local_wheels = scan_local_wheels(wheel_dir, supported_tags=tags) if wheel_dir else {}

    if not top_reqs:
        target_vendor_dir.mkdir(parents=True, exist_ok=True)
        (target_vendor_dir / DEPS_STAMP_FILENAME).write_text(
            json.dumps(
                {
                    "requirements_sha256": fingerprint,
                    "abi": abi,
                    "has_native_wheels": False,
                    "installed": {},
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
            newline="\n",
        )
        return DependencyInstallResult(
            installed={},
            skipped_host=(),
            skipped_prebundled=(),
            from_local_wheels=(),
            requirements_sha256=fingerprint,
            abi=abi,
        )

    if on_progress is not None:
        on_progress("正在解析插件依赖…")

    constraints: dict[str, list[SpecifierSet]] = {}
    extras_map: dict[str, set[str]] = {}
    expanded_extras: dict[str, set[str]] = {}
    skipped_host: set[str] = set()
    skipped_prebundled: set[str] = set()
    last_conflict_error: str | None = None

    for req in top_reqs:
        canon = canonicalize_name(req.name)
        constraints.setdefault(canon, []).append(req.specifier)
        if req.extras:
            extras_map.setdefault(canon, set()).update(req.extras)

    remote_candidate_cache: dict[tuple[str, bool], list[WheelCandidate]] = {}
    skipped_requires_cache: dict[tuple[str, str, Version | None], tuple[str, ...] | None] = {}
    wheel_file_cache: dict[str, Path] = {}
    selected_wheels: dict[str, WheelCandidate] = {}
    steps = 0

    def _get_remote_candidates(canon: str, allow_yanked: bool) -> list[WheelCandidate]:
        key = (canon, allow_yanked)
        if key in remote_candidate_cache:
            return remote_candidate_cache[key]

        if on_progress is not None:
            on_progress(f"正在查询依赖 {canon}…")
        remote_list = _query_remote_wheels(
            canon,
            index_urls=eff_indexes,
            supported_tags=tags,
            python_version=py_version,
            allow_yanked=allow_yanked,
            fetch=eff_fetch,
            timeout=timeout,
        )
        remote_candidate_cache[key] = remote_list
        return remote_list

    def _load_skipped_raw_requires(
        pkg: str,
        version: Version | None,
        *,
        source: str,
    ) -> tuple[str, ...] | None:
        cache_key = (source, pkg, version)
        if cache_key in skipped_requires_cache:
            return skipped_requires_cache[cache_key]

        raw: tuple[str, ...] | None = None
        if source == "prebundled":
            raw = prebundled_requires.get(pkg)
        elif source == "host" and version is not None:
            local_match = next(
                (c for c in local_wheels.get(pkg, ()) if c.version == version and c.local_path is not None),
                None,
            )
            if local_match is not None and local_match.local_path is not None:
                try:
                    raw = _read_wheel_raw_requires_dist(local_match.local_path)
                except PluginDependencyError:
                    raw = None
            if raw is None:
                try:
                    dist = importlib.metadata.distribution(pkg)
                    if Version(str(dist.version)) == version:
                        raw = tuple(str(x) for x in (dist.requires or ()))
                except (importlib.metadata.PackageNotFoundError, InvalidVersion, OSError):
                    raw = None
            if raw is None:
                try:
                    remote_list = _get_remote_candidates(pkg, allow_yanked=True)
                    remote_match = next((c for c in remote_list if c.version == version), None)
                    if remote_match is not None:
                        whl_path = _download_wheel_to_cache(
                            remote_match,
                            cache_dir=eff_cache,
                            fetch=eff_fetch,
                            timeout=timeout,
                        )
                        raw = _read_wheel_raw_requires_dist(whl_path)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("[plugin-deps] 读取宿主依赖 {}=={} extra 元数据失败: {}", pkg, version, exc)
                    raw = None

        skipped_requires_cache[cache_key] = raw
        return raw

    def _enqueue_sub_reqs(
        pkg: str,
        sub_reqs: list[Requirement],
        target_pending: list[str],
    ) -> bool:
        for sub in sub_reqs:
            sub_canon = str(canonicalize_name(sub.name))
            constraints.setdefault(sub_canon, []).append(sub.specifier)
            if sub.extras:
                extras_map.setdefault(sub_canon, set()).update(sub.extras)
            if sub_canon in selected_wheels and not _specifiers_compatible(
                selected_wheels[sub_canon].version,
                constraints[sub_canon],
            ):
                return False
            if sub_canon != pkg:
                if sub_canon not in target_pending:
                    target_pending.append(sub_canon)
            elif sub.extras - expanded_extras.get(pkg, set()):
                if pkg not in target_pending:
                    target_pending.append(pkg)
        return True

    def _try_candidates(pkg: str, candidates: list[WheelCandidate], rest: list[str]) -> bool:
        nonlocal steps
        for cand in candidates:
            steps += 1
            if steps > MAX_BACKTRACK_STEPS:
                raise PluginDependencyError("插件依赖版本求解超时（回溯步数超过上限）")

            if on_progress is not None and cand.local_path is None:
                on_progress(f"正在下载依赖 {cand.name}=={cand.version}…")
            whl_path = _download_wheel_to_cache(
                cand,
                cache_dir=eff_cache,
                fetch=eff_fetch,
                timeout=timeout,
            )
            wheel_file_cache[cand.filename] = whl_path
            wanted_extras_tuple = tuple(sorted(extras_map.get(pkg, ())))
            sub_reqs = _read_wheel_requires_dist(
                whl_path,
                env=resolved_env,
                extras=wanted_extras_tuple,
            )

            # 保存快照以便回溯
            saved_constraints = {k: list(v) for k, v in constraints.items()}
            saved_extras = {k: set(v) for k, v in extras_map.items()}
            saved_expanded = {k: set(v) for k, v in expanded_extras.items()}
            saved_skipped_host = set(skipped_host)
            saved_skipped_prebundled = set(skipped_prebundled)
            selected_wheels[pkg] = cand
            expanded_extras[pkg] = set(wanted_extras_tuple)
            new_pending = list(rest)

            if _enqueue_sub_reqs(pkg, sub_reqs, new_pending) and _solve(new_pending):
                return True

            # 回溯恢复
            selected_wheels.pop(pkg, None)
            constraints.clear()
            constraints.update(saved_constraints)
            extras_map.clear()
            extras_map.update(saved_extras)
            expanded_extras.clear()
            expanded_extras.update(saved_expanded)
            skipped_host.clear()
            skipped_host.update(saved_skipped_host)
            skipped_prebundled.clear()
            skipped_prebundled.update(saved_skipped_prebundled)

        return False

    def _solve(pending: list[str]) -> bool:
        nonlocal last_conflict_error
        while pending:
            pkg = pending[0]
            rest = pending[1:]
            specs = constraints.get(pkg, [])

            # 宿主内置包绝对优先：禁止插件 _vendor 覆盖或绕过宿主版本约束
            if pkg in eff_host:
                host_ver = eff_host[pkg]
                if pkg in prebundled_names:
                    logger.warning(
                        "[plugin-deps] 插件自带目录同时包含宿主内置依赖 {}（宿主版本 {}），运行时将以宿主为准",
                        pkg,
                        host_ver,
                    )
                if not _specifiers_compatible(host_ver, specs, allow_prereleases=True):
                    spec_text = ",".join(str(s) for s in specs if str(s)) or "*"
                    last_conflict_error = (
                        f"依赖冲突：需要 {pkg} {spec_text}，"
                        f"但宿主已内置 {pkg}=={host_ver}，禁止在插件内覆盖宿主依赖"
                    )
                    return False
                wanted_extras = extras_map.get(pkg, set())
                new_extras = wanted_extras - expanded_extras.get(pkg, set())
                if new_extras:
                    raw_requires = _load_skipped_raw_requires(pkg, host_ver, source="host")
                    if raw_requires is None:
                        last_conflict_error = (
                            f"无法解析宿主内置依赖 {pkg}=={host_ver} 的可选依赖 "
                            f"{', '.join(sorted(new_extras))}"
                        )
                        return False
                    extra_reqs = _parse_extra_requires_dist(
                        raw_requires,
                        env=resolved_env,
                        extras=tuple(sorted(new_extras)),
                    )
                    expanded_extras[pkg] = set(wanted_extras)
                    new_rest = list(rest)
                    if not _enqueue_sub_reqs(pkg, extra_reqs, new_rest):
                        return False
                    rest = new_rest
                skipped_host.add(pkg)
                pending = rest
                continue

            if pkg in prebundled_names:
                pre_ver = prebundled_versions.get(pkg)
                if pre_ver is not None and not _specifiers_compatible(
                    pre_ver, specs, allow_prereleases=True
                ):
                    last_conflict_error = (
                        f"插件自带目录 {target_vendor_dir.name}/ 中的 {pkg}=={pre_ver} "
                        f"不满足依赖约束 {','.join(str(s) for s in specs if str(s))}"
                    )
                    return False
                wanted_extras = extras_map.get(pkg, set())
                new_extras = wanted_extras - expanded_extras.get(pkg, set())
                if new_extras:
                    raw_requires = _load_skipped_raw_requires(pkg, pre_ver, source="prebundled")
                    if raw_requires is None:
                        ver_label = f"=={pre_ver}" if pre_ver is not None else ""
                        last_conflict_error = (
                            f"无法解析预置依赖 {pkg}{ver_label} 的可选依赖 "
                            f"{', '.join(sorted(new_extras))}"
                        )
                        return False
                    extra_reqs = _parse_extra_requires_dist(
                        raw_requires,
                        env=resolved_env,
                        extras=tuple(sorted(new_extras)),
                    )
                    expanded_extras[pkg] = set(wanted_extras)
                    new_rest = list(rest)
                    if not _enqueue_sub_reqs(pkg, extra_reqs, new_rest):
                        return False
                    rest = new_rest
                skipped_prebundled.add(pkg)
                pending = rest
                continue

            if pkg in selected_wheels:
                chosen = selected_wheels[pkg]
                if not _specifiers_compatible(chosen.version, specs):
                    return False
                wanted_extras = extras_map.get(pkg, set())
                done_extras = expanded_extras.get(pkg, set())
                new_extras = wanted_extras - done_extras
                if new_extras:
                    whl_path = wheel_file_cache[chosen.filename]
                    extra_reqs = _read_wheel_requires_dist(
                        whl_path,
                        env=resolved_env,
                        extras=tuple(sorted(wanted_extras)),
                    )
                    expanded_extras[pkg] = set(wanted_extras)
                    new_rest = list(rest)
                    if not _enqueue_sub_reqs(pkg, extra_reqs, new_rest):
                        return False
                    rest = new_rest
                pending = rest
                continue

            if len(selected_wheels) >= MAX_SOLVER_PACKAGES:
                raise PluginDependencyError(f"插件依赖数量超过安全上限（>{MAX_SOLVER_PACKAGES}）")

            allow_yanked = _has_exact_pin(specs)
            cache_key = (pkg, allow_yanked)
            local_all = list(local_wheels.get(pkg, ()))

            if cache_key in remote_candidate_cache:
                merged = local_all + remote_candidate_cache[cache_key]
                merged.sort(key=lambda c: (c.version, c.local_path is not None, -c.tag_rank), reverse=True)
                valid_cands = [c for c in merged if _specifiers_compatible(c.version, specs)]
                if not valid_cands:
                    return False
                return _try_candidates(pkg, valid_cands, rest)

            local_valid = [c for c in local_all if _specifiers_compatible(c.version, specs)]
            tried_local_versions: set[Version] = set()
            if local_valid:
                logger.info(
                    "[plugin-deps] 依赖 {} 命中插件内离线 wheel: {}",
                    pkg,
                    local_valid[0].filename,
                )
                if _try_candidates(pkg, local_valid, rest):
                    return True
                tried_local_versions = {c.version for c in local_valid}

            try:
                remote_list = _get_remote_candidates(pkg, allow_yanked)
            except PluginDependencyError:
                if local_valid and last_conflict_error:
                    return False
                raise

            remote_valid = [
                c
                for c in remote_list
                if _specifiers_compatible(c.version, specs) and c.version not in tried_local_versions
            ]
            if not remote_valid:
                return False
            return _try_candidates(pkg, remote_valid, rest)

        return True

    initial_pending: list[str] = list(dict.fromkeys(str(canonicalize_name(req.name)) for req in top_reqs))
    if not _solve(initial_pending):
        detail = last_conflict_error or "插件依赖版本约束无法同时满足，请检查 requirements.txt 版本范围"
        logger.error("[plugin-deps] 插件 {} 依赖求解失败: {}", src_dir.name, detail)
        raise PluginDependencyError(detail)

    target_vendor_dir.mkdir(parents=True, exist_ok=True)
    running_bytes = 0
    running_files = 0
    installed_versions: dict[str, str] = {}
    from_local: list[str] = []
    has_native_wheels = False

    total = len(selected_wheels)
    for idx, (pkg, cand) in enumerate(sorted(selected_wheels.items()), start=1):
        if on_progress is not None:
            on_progress(f"正在安装插件依赖 ({idx}/{total})：{pkg}=={cand.version}")
        whl_path = wheel_file_cache[cand.filename]
        running_bytes, running_files = _extract_wheel_safe(
            whl_path,
            target_vendor_dir,
            running_bytes=running_bytes,
            running_files=running_files,
        )
        installed_versions[pkg] = str(cand.version)
        if cand.local_path is not None:
            from_local.append(pkg)
        try:
            _n, _v, _b, whl_tags = parse_wheel_filename(cand.filename)
            if any(tag.abi != "none" or tag.platform != "any" for tag in whl_tags):
                has_native_wheels = True
        except Exception:  # noqa: BLE001
            pass

    (target_vendor_dir / DEPS_STAMP_FILENAME).write_text(
        json.dumps(
            {
                "requirements_sha256": fingerprint,
                "abi": abi,
                "has_native_wheels": has_native_wheels,
                "installed": installed_versions,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    logger.info(
        "[plugin-deps] 插件 {} 依赖准备完成（installed={}, skipped_host={}, prebundled={}, local_wheels={}, native={}）",
        src_dir.name,
        len(installed_versions),
        len(skipped_host),
        len(skipped_prebundled),
        len(from_local),
        has_native_wheels,
    )

    return DependencyInstallResult(
        installed=installed_versions,
        skipped_host=tuple(sorted(skipped_host)),
        skipped_prebundled=tuple(sorted(skipped_prebundled)),
        from_local_wheels=tuple(sorted(from_local)),
        requirements_sha256=fingerprint,
        abi=abi,
    )
