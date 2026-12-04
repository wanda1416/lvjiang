"""profile.yaml 的原文三方合并。

输入是 ``yaml.safe_load`` 的结果，不经过 ProfileSchema。未加载插件留下的
小节和条目因此会留下来。比较的尺子是上次成功同步的基线：

- 只有一边相对基线多出来的 key，采纳那一边；
- 两边都删了同一个 key，这个 key 删除；
- 两边都改了同一个标量，记冲突并暂时留本机的值；
- 云端删了本机没改过的 key，不自动跟着删，记冲突并留在本机；
- ``sources`` / ``uses`` 按集合合并：新增取并集，只有相对基线删掉的才删除。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

_MISSING = object()
_SET_FIELDS = frozenset({"sources", "uses"})


@dataclass(frozen=True)
class DefinitionConflict:
    """一处需要用户裁决的差异。``local`` / ``remote`` / ``base`` 是原文值。"""

    id: str
    kind: str
    section: str = ""
    key: str = ""
    field: str = ""
    local: Any = None
    remote: Any = None
    base: Any = None

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DefinitionMerge:
    document: dict[str, Any]
    conflicts: tuple[DefinitionConflict, ...]


def merge_definitions(
    base: Any,
    local: Any,
    remote: Any,
    resolutions: dict[str, str] | None = None,
) -> DefinitionMerge:
    """把本机和云端相对基线的改动合成一份文档。

    ``resolutions`` 的值是 ``local`` 或 ``remote``，键是冲突 id。已裁决的
    差异不再出现在结果里。
    """
    choices = {
        key: value for key, value in (resolutions or {}).items()
        if value in ("local", "remote")
    }
    conflicts: list[DefinitionConflict] = []
    document = _merge_root(_as_doc(base), _as_doc(local), _as_doc(remote), choices, conflicts)
    return DefinitionMerge(document, tuple(conflicts))


def _as_doc(value: Any) -> Any:
    if value is None:
        return {}
    return value


def _merge_root(base: Any, local: Any, remote: Any, choices: dict[str, str],
                conflicts: list[DefinitionConflict]) -> Any:
    if not all(isinstance(item, dict) for item in (base, local, remote)):
        return _pick_opaque("", "", "", base, local, remote, choices, conflicts, kind="section")
    names = _order(remote, local, base)
    merged: dict[str, Any] = {}
    for name in names:
        base_value = base.get(name, _MISSING)
        local_value = local.get(name, _MISSING)
        remote_value = remote.get(name, _MISSING)
        if _is_keyed_section(base_value) and _is_keyed_section(local_value) and _is_keyed_section(remote_value):
            items = _merge_keys(
                name,
                [] if base_value is _MISSING else base_value,
                [] if local_value is _MISSING else local_value,
                [] if remote_value is _MISSING else remote_value,
                choices, conflicts)
            if items:
                merged[name] = items
            continue
        picked = _pick_opaque(
            name, "", "", base_value, local_value, remote_value, choices, conflicts, kind="section")
        if picked is not _MISSING:
            merged[name] = picked
    return merged


def _is_keyed_section(value: Any) -> bool:
    if value is _MISSING:
        return True
    return isinstance(value, list) and all(_is_keyed_item(item) for item in value)


def _is_keyed_item(item: Any) -> bool:
    return isinstance(item, dict) and isinstance(item.get("key"), str) and bool(item.get("key"))


def _merge_keys(section: str, base: list, local: list, remote: list,
                choices: dict[str, str], conflicts: list[DefinitionConflict]) -> list:
    base_order, base_map = _index(base)
    local_order, local_map = _index(local)
    remote_order, remote_map = _index(remote)
    order = _order(
        {key: None for key in remote_order},
        {key: None for key in local_order},
        {key: None for key in base_order},
    )
    merged = []
    for key in order:
        item = _merge_key(
            section, key,
            base_map.get(key, _MISSING),
            local_map.get(key, _MISSING),
            remote_map.get(key, _MISSING),
            choices, conflicts)
        if item is not None:
            merged.append(item)
    return merged


def _index(items: list) -> tuple[list[str], dict[str, dict]]:
    order: list[str] = []
    found: dict[str, dict] = {}
    for item in items:
        key = item["key"]
        if key not in found:
            order.append(key)
        found[key] = item
    return order, found


def _merge_key(section: str, key: str, base: Any, local: Any, remote: Any,
               choices: dict[str, str], conflicts: list[DefinitionConflict]) -> dict | None:
    if local is _MISSING and remote is _MISSING:
        return None
    if base is _MISSING and local is _MISSING:
        return None if remote is _MISSING else remote
    if base is _MISSING and remote is _MISSING:
        return local
    if base is not _MISSING and remote is _MISSING and local is not _MISSING:
        if local == base:
            return None
        conflict_id = f"{section}:{key}:remote_delete"
        choice = choices.get(conflict_id)
        if choice == "remote":
            return None
        if choice != "local":
            conflicts.append(DefinitionConflict(
                conflict_id, "remote_delete", section, key, "", local, None,
                None if base is _MISSING else base))
        return local
    if base is not _MISSING and local is _MISSING and remote is not _MISSING:
        if remote == base:
            return None
        conflict_id = f"{section}:{key}:local_delete"
        choice = choices.get(conflict_id)
        if choice == "local":
            return None
        if choice != "remote":
            conflicts.append(DefinitionConflict(
                conflict_id, "local_delete", section, key, "", None, remote, base))
        return remote
    assert isinstance(local, dict) and isinstance(remote, dict)
    base_item = base if isinstance(base, dict) else {}
    return _merge_fields(section, key, base_item, local, remote, choices, conflicts)


def _merge_fields(section: str, key: str, base: dict, local: dict, remote: dict,
                  choices: dict[str, str], conflicts: list[DefinitionConflict]) -> dict:
    merged: dict[str, Any] = {}
    for field in _order(remote, local, base):
        base_value = base.get(field, _MISSING)
        local_value = local.get(field, _MISSING)
        remote_value = remote.get(field, _MISSING)
        if field in _SET_FIELDS and _all_lists(base_value, local_value, remote_value):
            merged_set = _merge_set(
                [] if base_value is _MISSING else base_value,
                [] if local_value is _MISSING else local_value,
                [] if remote_value is _MISSING else remote_value)
            if merged_set or (local_value == [] and remote_value == []):
                merged[field] = merged_set
            continue
        picked = _pick_opaque(
            section, key, field, base_value, local_value, remote_value,
            choices, conflicts, kind="field")
        if picked is not _MISSING:
            merged[field] = picked
    return merged


def _all_lists(*values: Any) -> bool:
    return all(value is _MISSING or isinstance(value, list) for value in values)


def _merge_set(base: list, local: list, remote: list) -> list:
    base_set = {str(item) for item in base}
    local_set = {str(item) for item in local}
    remote_set = {str(item) for item in remote}
    removed = (base_set - local_set) | (base_set - remote_set)
    result = (base_set - removed) | (local_set - base_set) | (remote_set - base_set)
    ordered: list[str] = []
    for item in [*remote, *local]:
        text = str(item)
        if text in result and text not in ordered:
            ordered.append(text)
    return ordered


def _pick_opaque(section: str, key: str, field: str, base: Any, local: Any, remote: Any,
                 choices: dict[str, str], conflicts: list[DefinitionConflict], *, kind: str) -> Any:
    if local == remote:
        return _MISSING if local is _MISSING else local
    if local == base:
        return _MISSING if remote is _MISSING else remote
    if remote == base:
        return _MISSING if local is _MISSING else local
    conflict_id = f"{section}:{key}:{field}" if kind == "field" else f"{section}:section"
    choice = choices.get(conflict_id)
    if choice == "remote":
        return _MISSING if remote is _MISSING else remote
    if choice != "local":
        conflicts.append(DefinitionConflict(
            conflict_id, kind, section, key, field,
            None if local is _MISSING else local,
            None if remote is _MISSING else remote,
            None if base is _MISSING else base))
    return _MISSING if local is _MISSING else local


def _order(*docs: dict) -> list[str]:
    names: list[str] = []
    for doc in docs:
        for name in doc:
            if name not in names:
                names.append(name)
    return names
