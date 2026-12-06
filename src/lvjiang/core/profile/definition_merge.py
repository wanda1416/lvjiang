"""profile.yaml 的原文三方合并 —— 只产出文档，不产出「待裁决项」。

判定尺子是上次成功同步的基线：某个原语只有一边相对基线改过，就采纳那一边。
``sources`` / ``uses`` 按集合合并：两边新增取并集，只有相对基线删掉的才删。

两边都改了**同一个**原语（同一字段的值，或同一个 key 的「删除 vs 修改」）时，
没有可信的自动判据，只能定一条覆盖规则：比较两侧的更新时刻，晚的赢；时刻
不可比就采云端——云端那份已经是一次成功提交，而本机这份随时还能再改，且任何
被盖掉的内容都留在只追加的「历史版本」里，随时切回来。

这里不设冲突记录、不设裁决：这份定义是低频编辑的配置，两边改不同 key 或不同
字段时天然各取各的，真正撞在一起的概率低到不值得为它写一套人工仲裁流程。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

_MISSING = object()
_SET_FIELDS = frozenset({"sources", "uses"})


def merge_definitions(
    base: Any,
    local: Any,
    remote: Any,
    *,
    local_updated_at: str = "",
    remote_updated_at: str = "",
) -> Any:
    """把本机与云端相对基线的改动合成一份文档。

    ``local_updated_at`` 是本机这份内容的改动时刻，``remote_updated_at`` 是云端
    那一版的提交时刻；两者只用于「同一原语两边都改」时判谁放最后，任一侧缺失
    或无法解析时采云端。
    """
    local_wins = _later(local_updated_at, remote_updated_at)
    return _merge_root(_as_doc(base), _as_doc(local), _as_doc(remote), local_wins)


def _as_doc(value: Any) -> Any:
    if value is None:
        return {}
    return value


def _later(local_at: str, remote_at: str) -> bool:
    """本机改动是否晚于云端那一版；任一侧时刻不可用时由云端赢。"""
    local = _stamp(local_at)
    remote = _stamp(remote_at)
    if local is None or remote is None:
        return False
    return local > remote


def _stamp(text: str) -> datetime | None:
    """解析服务端的 ISO 时刻或本机记下的时刻，统一成带时区的 datetime。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    if raw.endswith(("Z", "z")):
        raw = f"{raw[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _merge_root(base: Any, local: Any, remote: Any, local_wins: bool) -> Any:
    if not all(isinstance(item, dict) for item in (base, local, remote)):
        return _pick(base, local, remote, local_wins)
    merged: dict[str, Any] = {}
    for name in _order(remote, local, base):
        base_value = base.get(name, _MISSING)
        local_value = local.get(name, _MISSING)
        remote_value = remote.get(name, _MISSING)
        if (_is_keyed_section(base_value) and _is_keyed_section(local_value)
                and _is_keyed_section(remote_value)):
            items = _merge_keys(
                [] if base_value is _MISSING else base_value,
                [] if local_value is _MISSING else local_value,
                [] if remote_value is _MISSING else remote_value,
                local_wins)
            if items:
                merged[name] = items
            continue
        picked = _pick(base_value, local_value, remote_value, local_wins)
        if picked is not _MISSING:
            merged[name] = picked
    return merged


def _is_keyed_section(value: Any) -> bool:
    if value is _MISSING:
        return True
    return isinstance(value, list) and all(_is_keyed_item(item) for item in value)


def _is_keyed_item(item: Any) -> bool:
    return isinstance(item, dict) and isinstance(item.get("key"), str) and bool(item.get("key"))


def _merge_keys(base: list, local: list, remote: list, local_wins: bool) -> list:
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
            key,
            base_map.get(key, _MISSING),
            local_map.get(key, _MISSING),
            remote_map.get(key, _MISSING),
            local_wins)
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


def _merge_key(key: str, base: Any, local: Any, remote: Any, local_wins: bool) -> dict | None:
    if local is _MISSING and remote is _MISSING:
        return None
    if base is _MISSING and local is _MISSING:
        return None if remote is _MISSING else remote
    if base is _MISSING and remote is _MISSING:
        return local
    if base is not _MISSING and remote is _MISSING and local is not _MISSING:
        # 云端删了这个 key：本机没动过就跟删，动过则按改动时刻决定留不留。
        if local == base:
            return None
        return local if local_wins else None
    if base is not _MISSING and local is _MISSING and remote is not _MISSING:
        # 本机删了这个 key：云端没动过就删，动过则按改动时刻决定删不删。
        if remote == base:
            return None
        return None if local_wins else remote
    assert isinstance(local, dict) and isinstance(remote, dict)
    base_item = base if isinstance(base, dict) else {}
    return _merge_fields(key, base_item, local, remote, local_wins)


def _merge_fields(key: str, base: dict, local: dict, remote: dict, local_wins: bool) -> dict:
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
        picked = _pick(base_value, local_value, remote_value, local_wins)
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


def _pick(base: Any, local: Any, remote: Any, local_wins: bool) -> Any:
    """一个原子值：一边改过取那边，两边都改则按改动时刻取一方。"""
    if local == remote:
        return _MISSING if local is _MISSING else local
    if local == base:
        return _MISSING if remote is _MISSING else remote
    if remote == base:
        return _MISSING if local is _MISSING else local
    winner = local if local_wins else remote
    return _MISSING if winner is _MISSING else winner


def _order(*docs: dict) -> list[str]:
    names: list[str] = []
    for doc in docs:
        for name in doc:
            if name not in names:
                names.append(name)
    return names
