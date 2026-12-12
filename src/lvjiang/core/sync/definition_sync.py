"""profile 定义同步与历史版本 —— profile.yaml 走 definition 只追加版本表。

常规同步优先快进，只在双边真正分叉时按云端基线做 key 级三方合并：
1. 本机 sha == 云端 sha：只记版本，不上传。
2. 本机未改（local_sha == stored_sha）：直接快进拉取云端最新版。
3. 云端未改（stored_version == remote_version 或 stored_sha == remote_sha）：直接带 ``expected_version`` 上传。
4. 双边分叉（或无基线记录）：按 ``stored_version`` 从云端取基线（取不到则退化为空文档）做 key 级
   三方合并后直接上传；两边改了同一个原语时按改动时刻取晚的一方，不做人工裁决。

``allow_push=False``（镜像端，如 Android）只拉不推。
页面结构不在这里，它在 ``layout_sync.py`` 按多版本槽位手动管理。
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import re
import shutil
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml
from loguru import logger

from ..account.service import profile_sync_state, save_profile_sync_state
from ..config import dump_yaml
from ..fs_util import atomic_write_bytes
from ..paths import cache_directory
from ..profile.definition_diff import DefinitionDiff, diff_texts
from ..profile.definition_merge import merge_definitions
from .client import SyncConflict, SyncError, post
from .round_state import cloud_state, invalidate

_ROUTE = "/api/sync/profile/definition"
#: 本机这份内容开始"未同步"的时刻与内容摘要：只用于两边改同一原语时判新旧。
_DIRTY_AT_KEY = "definition_dirty_at"
_DIRTY_SHA_KEY = "definition_dirty_sha"

# ─── 历史版本正文缓存 ──────────────────────────────────────────
# 版本正文不可变（只追加表 + 内容寻址），所以按 sha 缓存永远不会陈旧；能变的
# 只有版本列表，那个每次打开对话框重拉，不进缓存。
#: 最多留几份 gzip 正文（约 4 KB/份）
_PAYLOAD_LIMIT = 16
#: 最多留几份解压后的文本（约 19 KB/份）；再往前的只保字节，用时重新解压
_TEXT_LIMIT = 6
#: 最多留几份算好的 diff
_DIFF_LIMIT = 16
#: 磁盘上最多留几份：与云端列表上限一致（服务端 LIST_LIMIT = 100），
#: 列表里看不到的版本本来也只能按版本号恢复，多留只会挤掉可见的那些。
_DISK_LIMIT = 100


@dataclass
class DefinitionSyncReport:
    pushed: int = 0
    pulled: int = 0
    errors: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class DefinitionVersion:
    """云端的一份定义历史版本（payload 按需解压）。"""

    version: int
    sha256: str
    updated_at: str = ""
    origin_instance_id: str = ""
    origin_name: str = ""
    platform: str = ""
    size: int = 0
    restored_from: int | None = None
    summary: str = ""
    payload_base64: str = ""
    zipped: bool = False

    def decode(self) -> bytes:
        raw = base64.b64decode(self.payload_base64 or "")
        if self.zipped:
            raw = gzip.decompress(raw)
        return raw


@dataclass(frozen=True)
class _CachedPayload:
    """一份版本正文：gzip 原字节常留，解压文本按 LRU 淘汰。"""

    sha256: str
    gzip_bytes: bytes | None = None
    text: str = ""


_cache_lock = threading.RLock()
_payloads: OrderedDict[str, _CachedPayload] = OrderedDict()
_diffs: OrderedDict[tuple[str, str], DefinitionDiff] = OrderedDict()


def reset_definition_cache() -> None:
    """只清内存里的正文与差异缓存；磁盘那份归 :func:`clear_definition_sync_cache`。

    测试与临时隔离需要"清内存但不动盘"的语义，所以两者不合并。
    """
    with _cache_lock:
        _payloads.clear()
        _diffs.clear()


def has_cached_version_text(sha: str) -> bool:
    """该 sha 的正文是否已命中内存或磁盘缓存（不触发网络请求）。"""
    if not sha:
        return False
    with _cache_lock:
        item = _payloads.get(sha)
        if item is not None and (item.text or item.gzip_bytes):
            return True
    path = _disk_path(sha)
    return path is not None and path.is_file()


def cached_version_text(sha: str) -> str | None:
    """命中则返回解压后的文本，并把这条标成最近使用。

    文本被 LRU 淘汰掉但字节还在时，就地重新解压（本地几毫秒），不要再联网。
    """
    with _cache_lock:
        item = _payloads.get(sha)
        if item is None:
            return None
        if not item.text:
            if not item.gzip_bytes:
                return None
            try:
                text = gzip.decompress(item.gzip_bytes).decode("utf-8")
            except (OSError, UnicodeDecodeError):
                return None
            item = replace(item, text=text)
            _payloads[sha] = item
            _payloads.move_to_end(sha)
            _trim_payloads()
            return item.text
        _payloads.move_to_end(sha)
        return item.text


def remember_version_payload(sha: str, raw: bytes) -> str:
    """把一份 gzip 正文放进缓存，返回解压后的文本。内容不合法时抛 ValueError。"""
    try:
        text = gzip.decompress(raw).decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"版本正文无法解码：{exc}") from exc
    with _cache_lock:
        _payloads[sha] = _CachedPayload(sha, raw, text)
        _payloads.move_to_end(sha)
        _trim_payloads()
    return text

def load_version_text(sha: str, fetch: Callable[[], DefinitionVersion | None]) -> str | None:
    """取某版正文文本：内存 → ``_cache`` 磁盘 → 联网，命中哪层就不往下走。

    磁盘按内容寻址，所以同一份正文重启后也不用再下载；``fetch`` 只在真正需要
    下载时调用，点几次按钮最多发一次请求。
    """
    hit = cached_version_text(sha)
    if hit is not None:
        return hit
    stored = _disk_cached_payload(sha)
    if stored is not None:
        try:
            return remember_version_payload(sha, stored)
        except ValueError:
            # gzip CRC 就是完整性校验：解不开的文件删掉，回落联网。
            _drop_disk_payload(sha)
    detail = fetch()
    if detail is None:
        return None
    raw = detail.decode()
    payload = _gzip(raw)
    key = sha or detail.sha256
    text = remember_version_payload(key, payload)
    _store_disk_payload(key, payload)
    return text


def cached_definition_diff(old_sha: str | None, new_sha: str) -> DefinitionDiff | None:
    key = (old_sha or "", new_sha)
    with _cache_lock:
        diff = _diffs.get(key)
        if diff is not None:
            _diffs.move_to_end(key)
        return diff


def remember_definition_diff(
    old_sha: str | None, new_sha: str, diff: DefinitionDiff,
) -> DefinitionDiff:
    key = (old_sha or "", new_sha)
    with _cache_lock:
        _diffs[key] = diff
        _diffs.move_to_end(key)
        while len(_diffs) > _DIFF_LIMIT:
            _diffs.popitem(last=False)
    return diff

def diff_version_texts(
    old_sha: str | None, new_sha: str, old_text: str | None, new_text: str | None,
) -> DefinitionDiff:
    """带缓存的差异计算：同一对 sha 只算一次。"""
    cached = cached_definition_diff(old_sha, new_sha)
    if cached is not None:
        return cached
    return remember_definition_diff(old_sha, new_sha, diff_texts(old_text, new_text))


def _gzip(raw: bytes) -> bytes:
    return gzip.compress(raw)


# ─── 磁盘正文缓存：config/session/_cache/definition-versions/<sha 前 16 位>.gz ───
def _disk_cache_dir() -> Path:
    return cache_directory(None, "definition-versions")


def _disk_path(sha: str) -> Path | None:
    """缓存文件路径；不是 64 位十六进制摘要就不碰磁盘（防路径穿越，也放过合成 sha 的用例）。

    文件名只取摘要前 16 位（64 bit）：这个目录最多 100 份文件，撞名概率约 1e-16，
    换来的是目录里一眼能认出是哪一版，而不是一串 64 字符。
    """
    if not re.fullmatch(r"[0-9a-f]{64}", sha or ""):
        return None
    return _disk_cache_dir() / f"{sha[:16]}.gz"


def _disk_cached_payload(sha: str) -> bytes | None:
    path = _disk_path(sha)
    if path is None or not path.is_file():
        return None
    try:
        return path.read_bytes()
    except OSError as exc:
        logger.debug("[definition] 读历史版本缓存失败，改为联网：{}", exc)
        return None


def _store_disk_payload(sha: str, payload: bytes) -> None:
    path = _disk_path(sha)
    if path is None:
        return
    try:
        atomic_write_bytes(path, payload, prefix=".definition-version-")
    except OSError as exc:
        logger.debug("[definition] 写历史版本缓存失败，本次仍可用：{}", exc)
        return
    _trim_disk_cache()


def _drop_disk_payload(sha: str) -> None:
    path = _disk_path(sha)
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _trim_disk_cache() -> None:
    """超过 ``_DISK_LIMIT`` 份就按 mtime 删最旧的；数量与上限一致，不做字节统计。"""
    try:
        files = sorted(
            (item for item in _disk_cache_dir().iterdir() if item.suffix == ".gz"),
            key=lambda item: item.stat().st_mtime)
    except OSError:
        return
    for path in files[: max(0, len(files) - _DISK_LIMIT)]:
        try:
            path.unlink()
        except OSError:
            continue


def _trim_payloads() -> None:
    while len(_payloads) > _PAYLOAD_LIMIT:
        _payloads.popitem(last=False)
    for index, sha in enumerate(reversed(_payloads)):
        if index < _TEXT_LIMIT:
            continue
        item = _payloads[sha]
        if item.text:
            _payloads[sha] = replace(item, text="")


def _parse_version(item: object) -> DefinitionVersion | None:
    if not isinstance(item, dict):
        return None
    ver = _version(item.get("version"))
    sha = item.get("sha256")
    if ver is None or ver < 1 or not isinstance(sha, str) or not sha:
        return None
    restored = item.get("restored_from")
    restored_from = restored if (isinstance(restored, int) and not isinstance(restored, bool) and restored >= 1) else None
    return DefinitionVersion(
        version=ver,
        sha256=sha,
        updated_at=str(item.get("updated_at") or item.get("created_at") or ""),
        origin_instance_id=str(item.get("origin_instance_id") or ""),
        origin_name=str(item.get("origin_name") or ""),
        platform=str(item.get("platform") or ""),
        size=int(item.get("size") or 0),
        restored_from=restored_from,
        summary=str(item.get("summary") or ""),
        payload_base64=str(item.get("payload_base64") or ""),
        zipped=bool(item.get("zipped")),
    )


def list_definition_versions(token: str) -> list[DefinitionVersion]:
    """列出云端保存的定义历史版本，新的在前。"""
    body = post(_ROUTE, {"action": "list"}, token)
    raw = body.get("versions") if isinstance(body, dict) else None
    if not isinstance(raw, list):
        return []
    found: list[DefinitionVersion] = []
    for item in raw:
        parsed = _parse_version(item)
        if parsed is not None:
            found.append(parsed)
    return found


def fetch_definition_version(token: str, version: int) -> DefinitionVersion | None:
    """按版本号读取云端的一份定义历史（含正文）。"""
    return _parse_version(post(_ROUTE, {"version": version}, token).get("definition"))


def restore_definition_version(
    token: str, target_version: int, yaml_path: Path | None = None,
) -> DefinitionVersion:
    """把指定历史版本恢复为新的云端最新版并落盘。"""
    target = fetch_definition_version(token, target_version)
    if target is None:
        raise SyncError(f"云端不存在版本 {target_version}")
    try:
        raw = target.decode()
    except (ValueError, OSError, gzip.BadGzipFile) as exc:
        raise ValueError(f"历史版本内容无法解码：{exc}") from exc
    target_doc = _load_doc(raw, f"版本 {target_version}")

    latest_meta = post(_ROUTE, {}, token).get("definition")
    latest_version = _version(latest_meta.get("version")) if isinstance(latest_meta, dict) else None
    latest_sha = str(latest_meta.get("sha256") or "") if isinstance(latest_meta, dict) else None

    path = _yaml_path(yaml_path)
    removed: set[tuple[str, str]] = set()
    if path.is_file():
        local_doc = _safe_load_doc(path.read_bytes())
        if local_doc is not None:
            removed = _removed_keys(local_doc, target_doc)

    body: dict[str, Any] = {
        "payload_base64": base64.b64encode(gzip.compress(raw)).decode("ascii"),
        "sha256": _sha(raw),
        "restored_from": target_version,
        "summary": f"恢复自版本 {target_version}",
    }
    if latest_sha:
        body["expected_sha"] = latest_sha
    if latest_version is not None:
        body["expected_version"] = latest_version

    result = post(_ROUTE, body, token)
    invalidate()
    new_version = _version(result.get("version"))
    if new_version is None:
        new_version = None if latest_version is None else latest_version + 1
    new_sha = str(result.get("sha256") or _sha(raw))

    _write_profile_locked(path, raw)
    if removed:
        from ..profile.key_rename import purge_deleted_key_references
        purge_deleted_key_references(removed)
    _adopt(new_sha, new_version)
    return DefinitionVersion(
        version=new_version if new_version is not None else target_version,
        sha256=new_sha,
        updated_at=str(result.get("updated_at") or ""),
        size=len(raw),
        restored_from=target_version,
        summary=body["summary"],
    )


def clear_definition_sync_cache() -> None:
    """清空历史版本正文的内存与磁盘缓存。清除同步状态时调用。"""
    reset_definition_cache()
    shutil.rmtree(_disk_cache_dir(), ignore_errors=True)


def _mark_local_dirty(local_sha: str) -> None:
    """记下「本机这份内容」开始未同步的时刻，供两边改同一原语时判新旧。"""
    state = profile_sync_state()
    if state.get(_DIRTY_SHA_KEY) == local_sha:
        return
    state[_DIRTY_SHA_KEY] = local_sha
    state[_DIRTY_AT_KEY] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    save_profile_sync_state(state)


def _local_dirty_at(local_sha: str) -> str:
    """本机这份内容的改动时刻；与当前内容对不上就返回空（交给云端赢）。"""
    state = profile_sync_state()
    if state.get(_DIRTY_SHA_KEY) != local_sha:
        return ""
    value = state.get(_DIRTY_AT_KEY)
    return value if isinstance(value, str) else ""


def sync_definition(token: str, yaml_path: Path | None = None,
                    on_progress=None, *, allow_push: bool = True) -> DefinitionSyncReport:
    """一轮定义同步。网络失败不覆盖本机；双边分叉时做 key 级三方合并。"""
    path = _yaml_path(yaml_path)
    report = DefinitionSyncReport()
    if on_progress:
        on_progress({"step": "definition", "detail": "检查"})
    if not path.is_file():
        _pull_to_local(token, path, report)
        return report

    try:
        cloud = cloud_state(token, post)
    except SyncError as error:
        report.errors.append(str(error))
        return report

    local_bytes = path.read_bytes()
    local_sha = _sha(local_bytes)
    remote_sha, remote_version, fetched = _remote_head(token, cloud, report)
    if report.errors:
        return report

    if remote_sha == local_sha:
        _adopt(local_sha, remote_version)
        return report

    if not allow_push:
        if remote_sha is None:
            logger.debug("[definition] 云端暂无定义；镜像端不上行，保持本地")
            return report
        _pull_to_local(token, path, report, fetched=fetched)
        return report

    if remote_sha is None:
        _push_bytes(
            token, path, local_bytes,
            remote_sha=None,
            remote_version=0 if "definition_version" in cloud else None,
            cloud=cloud, report=report, on_progress=on_progress, creating=True,
        )
        return report

    state = profile_sync_state()
    stored_sha = state.get("definition_sha")
    stored_version = _version(state.get("definition_version"))
    if local_sha != stored_sha:
        # 本机这份内容还没同步上去：记下它开始"未同步"的时刻，供合并判新旧。
        _mark_local_dirty(local_sha)

    # 1. 本机未改、云端更新 → 直接快进拉取
    if isinstance(stored_sha, str) and stored_sha == local_sha:
        _fast_forward_pull(
            token, path, local_bytes, remote_sha, remote_version, fetched, report)
        return report

    # 2. 云端未改、本机改了 → 直接带 expected_version 上传（1 次 PUT，免去先 GET）
    if (
        (stored_version is not None and remote_version is not None and stored_version == remote_version)
        or (isinstance(stored_sha, str) and stored_sha == remote_sha)
    ):
        _push_bytes(
            token, path, local_bytes,
            remote_sha=remote_sha, remote_version=remote_version,
            cloud=cloud, report=report, on_progress=on_progress,
        )
        return report

    # 3. 双边分叉（或升级后无完整基线）：取云端最新 + 历史基线做 key 级三方合并
    if fetched is None:
        fetched = _fetch(token, report)
        if report.errors or fetched is None:
            return report
        remote_sha = str(fetched[1].get("sha256") or remote_sha)
        if remote_version is None:
            remote_version = _version(fetched[1].get("version"))

    base_doc = _fetch_base_doc(token, stored_version, report)
    if report.errors:
        return report

    _merge_and_sync(
        token, path, base_doc, local_bytes, fetched,
        remote_sha, remote_version, cloud, report, on_progress,
    )
    return report


def _fast_forward_pull(
    token: str, path: Path, local_bytes: bytes,
    remote_sha: str, remote_version: int | None,
    fetched, report: DefinitionSyncReport,
) -> None:
    current = fetched if fetched is not None else _fetch(token, report)
    if report.errors or current is None:
        return
    remote_bytes, meta = current
    actual_sha = str(meta.get("sha256") or remote_sha)
    actual_ver = remote_version if remote_version is not None else _version(meta.get("version"))

    removed: set[tuple[str, str]] = set()
    local_doc = _safe_load_doc(local_bytes)
    remote_doc = _safe_load_doc(remote_bytes)
    if local_doc is not None and remote_doc is not None:
        removed = _removed_keys(local_doc, remote_doc)

    _write_profile_locked(path, remote_bytes)
    if removed:
        from ..profile.key_rename import purge_deleted_key_references
        purge_deleted_key_references(removed)
    _adopt(actual_sha, actual_ver)
    report.pulled = 1
    logger.info("[definition] 已快进拉取云端定义（本地未改，schema 已重载）")


def _fetch_base_doc(
    token: str, stored_version: int | None, report: DefinitionSyncReport,
) -> Any:
    """按上次同步的版本号取不可变基线。没有版本号或远端已不存在时退化为空文档。"""
    if stored_version is None or stored_version < 1:
        return {}
    try:
        remote = post(_ROUTE, {"version": stored_version}, token).get("definition")
    except SyncError as error:
        if error.code == "not_found":
            return {}
        report.errors.append(str(error))
        return {}
    decoded = _decode_definition(remote, report)
    if report.errors or decoded is None:
        return {}
    raw, _meta = decoded
    try:
        return _load_doc(raw, "基线")
    except ValueError:
        return {}


def _merge_and_sync(
    token: str, path: Path, base_doc: Any, local_bytes: bytes, fetched,
    remote_sha: str, remote_version: int | None, cloud: dict,
    report: DefinitionSyncReport, on_progress,
) -> None:
    remote_bytes, meta = fetched
    try:
        local_doc = _load_doc(local_bytes, "本机定义")
        remote_doc = _load_doc(remote_bytes, "云端定义")
    except ValueError as error:
        report.errors.append(str(error))
        return

    merged_doc = merge_definitions(
        base_doc, local_doc, remote_doc,
        local_updated_at=_local_dirty_at(_sha(local_bytes)),
        remote_updated_at=str(meta.get("created_at") or meta.get("updated_at") or ""),
    )
    removed = _removed_keys(local_doc, merged_doc)
    if removed:
        from ..profile.key_rename import drop_dangling_sync_targets
        drop_dangling_sync_targets(merged_doc, removed)

    if merged_doc == remote_doc:
        outgoing = remote_bytes
    else:
        outgoing = dump_yaml(merged_doc).encode("utf-8")

    if outgoing != local_bytes:
        _write_profile_locked(path, outgoing)
        if removed:
            from ..profile.key_rename import purge_deleted_key_references
            purge_deleted_key_references(removed)

    if _sha(outgoing) == remote_sha:
        _adopt(remote_sha, remote_version if remote_version is not None else _version(meta.get("version")))
        report.pulled = 1
        return

    _push_bytes(
        token, path, outgoing,
        remote_sha=remote_sha, remote_version=remote_version,
        cloud=cloud, report=report, on_progress=on_progress,
    )


def _push_bytes(
    token: str, path: Path, raw: bytes,
    *, remote_sha: str | None, remote_version: int | None,
    cloud: dict, report: DefinitionSyncReport, on_progress,
    creating: bool = False,
) -> None:
    body: dict[str, Any] = {
        "payload_base64": base64.b64encode(gzip.compress(raw)).decode("ascii"),
        "sha256": _sha(raw),
    }
    if remote_sha:
        body["expected_sha"] = remote_sha
    version = remote_version
    if version is None and creating and "definition_version" in cloud:
        version = 0
    if version is not None:
        body["expected_version"] = version

    try:
        result = post(_ROUTE, body, token)
    except SyncConflict:
        invalidate()
        report.errors.append(
            "云端定义在上传期间已有更新，本机文件未改，将在下一轮同步合并。"
            if not creating else "云端定义在上传期间已有版本，本机文件未改。")
        return
    except SyncError as error:
        report.errors.append(str(error))
        return

    invalidate()
    new_version = _version(result.get("version"))
    if new_version is None:
        new_version = None if remote_version is None else remote_version + 1
    sha = str(result.get("sha256") or _sha(raw))
    _adopt(sha, new_version)
    report.pushed = 1
    if on_progress:
        on_progress({"step": "definition", "detail": "已上传", "pushed": 1})


def _removed_keys(local_doc: Any, target_doc: Any) -> set[tuple[str, str]]:
    """本机还有、目标文档里没有的 key。"""
    if not isinstance(local_doc, dict):
        return set()
    target = target_doc if isinstance(target_doc, dict) else {}
    removed: set[tuple[str, str]] = set()
    for section, items in local_doc.items():
        if not isinstance(items, list):
            continue
        kept: set[str] = set()
        current = target.get(section)
        if isinstance(current, list):
            for item in current:
                if isinstance(item, dict) and isinstance(item.get("key"), str) and item["key"]:
                    kept.add(item["key"])
        for item in items:
            if not isinstance(item, dict):
                continue
            key = item.get("key")
            if isinstance(key, str) and key and key not in kept:
                removed.add((str(section), key))
    return removed


def _load_doc(raw: bytes, label: str) -> Any:
    try:
        data = yaml.safe_load(raw.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ValueError(f"{label}不是合法 YAML，未上传也未覆盖。") from exc
    return {} if data is None else data


def _safe_load_doc(raw: bytes) -> Any | None:
    try:
        return _load_doc(raw, "")
    except ValueError:
        return None


def _remote_head(token: str, cloud: dict, report: DefinitionSyncReport):
    """返回 (sha, version, fetched)。老服务端的 state 没有摘要时再 GET 一次。"""
    if "definition_sha256" in cloud:
        sha = cloud.get("definition_sha256") or None
        return sha, _version(cloud.get("definition_version")), None
    fetched = _fetch(token, report)
    if report.errors or fetched is None:
        return None, None, None
    meta = fetched[1]
    return meta.get("sha256") or None, _version(meta.get("version")), fetched


def _fetch(token: str, report: DefinitionSyncReport, body: dict | None = None):
    try:
        remote = post(_ROUTE, body or {}, token).get("definition")
    except SyncError as error:
        report.errors.append(str(error))
        return None
    return _decode_definition(remote, report)


def _decode_definition(remote: Any, report: DefinitionSyncReport):
    if not isinstance(remote, dict):
        return None
    try:
        raw = base64.b64decode(remote.get("payload_base64") or "")
        if remote.get("zipped"):
            raw = gzip.decompress(raw)
    except (ValueError, OSError, gzip.BadGzipFile) as exc:
        report.errors.append(f"云端定义无法解码：{exc}")
        return None
    return raw, remote


def _pull_to_local(token: str, path: Path, report: DefinitionSyncReport,
                   fetched=None) -> None:
    """整份镜像或本地文件缺失时使用。解码失败不写文件。"""
    current = fetched if fetched is not None else _fetch(token, report)
    if report.errors or current is None:
        return
    raw, remote = current
    removed: set[tuple[str, str]] = set()
    if path.is_file():
        local_doc = _safe_load_doc(path.read_bytes())
        remote_doc = _safe_load_doc(raw)
        if local_doc is not None and remote_doc is not None:
            removed = _removed_keys(local_doc, remote_doc)
    _write_profile_locked(path, raw)
    if removed:
        from ..profile.key_rename import purge_deleted_key_references
        purge_deleted_key_references(removed)
    sha = str(remote.get("sha256") or _sha(raw))
    _adopt(sha, _version(remote.get("version")))
    report.pulled = 1
    logger.info("[definition] 已拉取云端定义（本地让位，schema 已重载）")


def _adopt(sha: str, version: int | None) -> None:
    state = profile_sync_state()
    state["definition_sha"] = sha
    if version is not None:
        state["definition_version"] = version
    state.pop(_DIRTY_AT_KEY, None)
    state.pop(_DIRTY_SHA_KEY, None)
    save_profile_sync_state(state)


def _write_profile_locked(path: Path, raw: bytes) -> None:
    """在锁内原子替换 profile.yaml 并重载内存 schema（不建 _backup-* 目录）。"""
    from ..fs_util import interprocess_lock
    from ..profile.maintenance import profile_lock

    with profile_lock, interprocess_lock(path, suffix="profile"):
        current = path.read_bytes() if path.is_file() else None
        if current == raw:
            return
        if current is not None and _is_canonical(current) and not _is_canonical(raw):
            logger.warning(
                "[definition] 云端定义的 YAML 排版与本机序列化器不同"
                "（可能由网页端或其它工具写入），已原样落盘；"
                "下次本地保存会按本机口径整篇重排")
        atomic_write_bytes(path, raw, prefix=".profile_sync_")
        if _is_live_profile(path):
            from ..profile.schema import reload_profile_config
            reload_profile_config()


def _is_canonical(raw: bytes) -> bool:
    try:
        data = yaml.safe_load(raw.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError):
        return False
    if not data:
        return False
    return dump_yaml(data).encode("utf-8") == raw


def _is_live_profile(path: Path) -> bool:
    from ..profile.schema import _PROFILE_PATH
    try:
        return path.resolve() == _PROFILE_PATH.resolve()
    except OSError:
        return False


def _yaml_path(path: Path | None) -> Path:
    if path is not None:
        return path
    from ...constants import SESSION_CONFIG_DIR
    return SESSION_CONFIG_DIR / "profile.yaml"


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _version(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value
