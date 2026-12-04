"""profile 定义同步与历史版本 —— profile.yaml 走 definition 只追加版本表。

常规同步优先快进，只在双边真正分叉时按云端基线做 key 级三方合并：
1. 本机 sha == 云端 sha：只记版本，不上传。
2. 本机未改（local_sha == stored_sha）：直接快进拉取云端最新版。
3. 云端未改（stored_version == remote_version 或 stored_sha == remote_sha）：直接带 ``expected_version`` 上传。
4. 双边分叉（或无基线记录）：按 ``stored_version`` 从云端取基线（取不到则退化为空文档）做三方合并；
   有冲突则记入 ``_sync/definition_conflicts.json`` 等待用户在账号页裁决，无冲突则合并并上传。

``allow_push=False``（镜像端，如 Android）只拉不推。
页面结构不在这里，它在 ``layout_sync.py`` 按多版本槽位手动管理。
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import json
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml
from loguru import logger

from ..account.service import profile_sync_state, save_profile_sync_state
from ..config import dump_yaml
from ..fs_util import atomic_write_bytes
from ..json_files import formatted_json
from ..profile.definition_diff import DefinitionDiff, diff_texts
from ..profile.definition_merge import DefinitionConflict, merge_definitions
from .client import SyncConflict, SyncError, post
from .round_state import cloud_state, invalidate

_ROUTE = "/api/sync/profile/definition"
_LEGACY_BASELINE_NAME = "definition_base.yaml"
_CONFLICTS_NAME = "definition_conflicts.json"

# ─── 历史版本正文缓存 ──────────────────────────────────────────
# 版本正文不可变（只追加表 + 内容寻址），所以按 sha 缓存永远不会陈旧；能变的
# 只有版本列表，那个每次打开对话框重拉，不进缓存。
#: 最多留几份 gzip 正文（约 4 KB/份）
_PAYLOAD_LIMIT = 16
#: 最多留几份解压后的文本（约 19 KB/份）；再往前的只保字节，用时重新解压
_TEXT_LIMIT = 6
#: 最多留几份算好的 diff
_DIFF_LIMIT = 16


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

    @property
    def short_sha(self) -> str:
        return self.sha256[:8]

    @property
    def origin_label(self) -> str:
        return self.origin_name or "未记录设备"

    def describe(self) -> str:
        parts = [f"版本 {self.version}", f"来源 {self.origin_label}"]
        if self.updated_at:
            parts.append(self.updated_at)
        if self.size:
            parts.append(f"{self.size} 字节")
        if self.restored_from is not None:
            parts.append(f"恢复自 v{self.restored_from}")
        elif self.summary:
            parts.append(self.summary)
        return " · ".join(parts)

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


_payloads: OrderedDict[str, _CachedPayload] = OrderedDict()
_diffs: OrderedDict[tuple[str, str], DefinitionDiff] = OrderedDict()


def reset_definition_cache() -> None:
    """清空历史版本缓存。登出、换账号、清空云端版本表、测试隔离都要调。"""
    _payloads.clear()
    _diffs.clear()


def cached_version_text(sha: str) -> str | None:
    """命中则返回解压后的文本，并把这条标成最近使用。

    文本被 LRU 淘汰掉但字节还在时，就地重新解压（本地几毫秒），不要再联网。
    """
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
    _payloads[sha] = _CachedPayload(sha, raw, text)
    _payloads.move_to_end(sha)
    _trim_payloads()
    return text


def load_version_text(sha: str, fetch: Callable[[], DefinitionVersion | None]) -> str | None:
    """取某版正文文本：命中缓存就不联网，未命中才调用 ``fetch()``。

    ``fetch`` 只在真正需要下载时调用，因此同一内容点几次按钮都只发一次请求。
    """
    hit = cached_version_text(sha)
    if hit is not None:
        return hit
    detail = fetch()
    if detail is None:
        return None
    raw = detail.decode()
    text = remember_version_payload(sha or detail.sha256, _gzip(raw))
    return text


def cached_definition_diff(old_sha: str | None, new_sha: str) -> DefinitionDiff | None:
    key = (old_sha or "", new_sha)
    diff = _diffs.get(key)
    if diff is not None:
        _diffs.move_to_end(key)
    return diff


def remember_definition_diff(
    old_sha: str | None, new_sha: str, diff: DefinitionDiff,
) -> DefinitionDiff:
    key = (old_sha or "", new_sha)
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
    _clear_conflicts(path)
    return DefinitionVersion(
        version=new_version if new_version is not None else target_version,
        sha256=new_sha,
        updated_at=str(result.get("updated_at") or ""),
        size=len(raw),
        restored_from=target_version,
        summary=body["summary"],
    )


def clear_definition_sync_cache() -> None:
    """删掉定义冲突记录、遗留基线文件和历史版本正文缓存。清除同步水位时调用。"""
    directory = _sync_dir(_yaml_path(None))
    for name in (_LEGACY_BASELINE_NAME, _CONFLICTS_NAME):
        (directory / name).unlink(missing_ok=True)
    reset_definition_cache()


def definition_conflicts_pending(yaml_path: Path | None = None) -> bool:
    """本机是否还有未裁决的定义冲突。"""
    path = _conflicts_path(_yaml_path(yaml_path))
    data = _read_json(path)
    conflicts = data.get("conflicts") if isinstance(data, dict) else None
    return isinstance(conflicts, list) and bool(conflicts)


def load_definition_conflicts(yaml_path: Path | None = None) -> list[dict[str, Any]]:
    path = _conflicts_path(_yaml_path(yaml_path))
    data = _read_json(path)
    conflicts = data.get("conflicts") if isinstance(data, dict) else None
    if not isinstance(conflicts, list):
        return []
    return [item for item in conflicts if isinstance(item, dict)]


def load_definition_resolutions(yaml_path: Path | None = None) -> dict[str, str]:
    """已经记下、尚未被下一轮同步消化的选择。"""
    path = _conflicts_path(_yaml_path(yaml_path))
    data = _read_json(path)
    found = data.get("resolutions") if isinstance(data, dict) else None
    if not isinstance(found, dict):
        return {}
    return {
        str(key): value for key, value in found.items() if value in ("local", "remote")
    }


def save_definition_resolutions(
    choices: dict[str, str], yaml_path: Path | None = None,
) -> None:
    """记下用户对当前冲突的选择。下一轮同步按这些选择合并，不再逐条追问。"""
    path = _conflicts_path(_yaml_path(yaml_path))
    data = _read_json(path)
    if not isinstance(data, dict):
        data = {}
    data["resolutions"] = {
        key: value for key, value in choices.items() if value in ("local", "remote")
    }
    _write_json(path, data)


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
        _clear_conflicts(path)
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
    _clear_conflicts(path)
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

    resolutions = _resolutions_for(path, remote_version, remote_sha)
    merged = merge_definitions(base_doc, local_doc, remote_doc, resolutions)
    removed = _removed_keys(local_doc, merged.document)
    if removed:
        from ..profile.key_rename import drop_dangling_sync_targets
        drop_dangling_sync_targets(merged.document, removed)

    if merged.conflicts:
        _store_conflicts(path, remote_version, remote_sha, merged.conflicts, resolutions)
        if merged.document != local_doc:
            _write_profile_locked(path, dump_yaml(merged.document).encode("utf-8"))
            if removed:
                from ..profile.key_rename import purge_deleted_key_references
                purge_deleted_key_references(removed)
        report.errors.append(
            f"定义有 {len(merged.conflicts)} 处冲突需要裁决，请在账号页点「裁决定义冲突」。")
        return

    if merged.document == remote_doc:
        outgoing = remote_bytes
    else:
        outgoing = dump_yaml(merged.document).encode("utf-8")

    if outgoing != local_bytes:
        _write_profile_locked(path, outgoing)
        if removed:
            from ..profile.key_rename import purge_deleted_key_references
            purge_deleted_key_references(removed)

    if _sha(outgoing) == remote_sha:
        _adopt(remote_sha, remote_version if remote_version is not None else _version(meta.get("version")))
        _clear_conflicts(path)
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
    _clear_conflicts(path)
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
    _clear_conflicts(path)
    report.pulled = 1
    logger.info("[definition] 已拉取云端定义（本地让位，schema 已重载）")


def _adopt(sha: str, version: int | None) -> None:
    state = profile_sync_state()
    state["definition_sha"] = sha
    if version is not None:
        state["definition_version"] = version
    save_profile_sync_state(state)


def _resolutions_for(path: Path, remote_version: int | None, remote_sha: str) -> dict[str, str]:
    data = _read_json(_conflicts_path(path))
    if not isinstance(data, dict) or not _same_remote(data, remote_version, remote_sha):
        return {}
    found = data.get("resolutions")
    if not isinstance(found, dict):
        return {}
    return {str(key): value for key, value in found.items() if value in ("local", "remote")}


def _store_conflicts(path: Path, remote_version: int | None, remote_sha: str,
                     conflicts: tuple[DefinitionConflict, ...],
                     resolutions: dict[str, str]) -> None:
    dest = _conflicts_path(path)
    if not conflicts:
        dest.unlink(missing_ok=True)
        return
    ids = {item.id for item in conflicts}
    _write_json(dest, {
        "remote_version": remote_version,
        "remote_sha": remote_sha,
        "conflicts": [item.to_json() for item in conflicts],
        "resolutions": {key: value for key, value in resolutions.items() if key in ids},
    })


def _same_remote(data: dict, remote_version: int | None, remote_sha: str) -> bool:
    if remote_version is not None:
        return data.get("remote_version") == remote_version
    return data.get("remote_sha") == remote_sha


def _clear_conflicts(path: Path) -> None:
    _conflicts_path(path).unlink(missing_ok=True)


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


def _sync_dir(path: Path) -> Path:
    return path.parent / "_sync"


def _conflicts_path(path: Path) -> Path:
    return _sync_dir(path) / _CONFLICTS_NAME


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _version(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _read_json(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(formatted_json(data), encoding="utf-8", newline="\n")
