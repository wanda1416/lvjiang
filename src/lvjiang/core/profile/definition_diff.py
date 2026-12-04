"""profile.yaml 两个历史版本之间的 key 级差异。

历史版本对话框只需要回答一件事：「这一版比上一版改了什么」。整份定义有一万六千
多字符，其中 99% 两个版本完全相同；把全文摊开等于让人自己找不同。这里把差异算成
四类结构化结果——新增、删除、字段变化、未变数量——列表字段（来源/用途）再按条目
展开成 ``+`` / ``-``。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import yaml

#: 这些字段是「词表」，变化时按条目展开比整串前后对比可读得多。
_ITEM_FIELDS = frozenset({"sources", "uses"})


@dataclass(frozen=True)
class FieldChange:
    """一个 key 上的一个字段差异。``added_items`` / ``removed_items`` 只对词表字段有值。"""

    name: str
    before: Any
    after: Any
    added_items: tuple[str, ...] = ()
    removed_items: tuple[str, ...] = ()


@dataclass(frozen=True)
class KeyChange:
    section: str
    key: str
    label: str
    fields: tuple[FieldChange, ...]


@dataclass(frozen=True)
class DefinitionDiff:
    """一份差异结果。``added`` / ``removed`` 是 ``(section, key, label)``。"""

    added: tuple[tuple[str, str, str], ...] = ()
    removed: tuple[tuple[str, str, str], ...] = ()
    changed: tuple[KeyChange, ...] = ()
    unchanged: int = 0
    #: 新版里每个模型的 key 数量（首个版本时用来给出全貌）
    section_counts: dict[str, int] = field(default_factory=dict)
    #: 新版正文解析不出来。别把它当成「全删了」呈现，那会吓人。
    parse_error: bool = False

    @property
    def is_empty(self) -> bool:
        return not (self.added or self.removed or self.changed)

    @property
    def total(self) -> int:
        return self.unchanged + len(self.added) + len(self.changed)


def parse_document(text: str | None) -> dict[str, Any]:
    """把版本原文解析成文档；空文本或坏 YAML 都当空文档，不抛异常。"""
    return _try_parse(text) or {}


def _try_parse(text: str | None) -> dict[str, Any] | None:
    """解析成功返回 dict，坏内容返回 ``None``（调用方据此区分「空」和「写坏了」）。"""
    if not text:
        return {}
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    return data if isinstance(data, dict) else None


def diff_texts(old_text: str | None, new_text: str | None) -> DefinitionDiff:
    """比较两版原文。``old_text`` 为空表示这是首个版本（全部算「已有内容」）。

    首个版本不做逐条「新增」，否则一屏都是 ``+``，反而看不出「这版有什么」。
    """
    new_doc = _try_parse(new_text)
    if new_doc is None:
        return DefinitionDiff(parse_error=True)
    if not old_text:
        counts = {section: len(items) for section, items in new_doc.items()
                  if isinstance(items, list)}
        return DefinitionDiff(unchanged=sum(counts.values()), section_counts=counts)
    return diff_documents(parse_document(old_text), new_doc)


def diff_documents(old: dict[str, Any], new: dict[str, Any]) -> DefinitionDiff:
    old_index = _index(old)
    new_index = _index(new)
    added = tuple(
        (section, key, _label(None, new_index[(section, key)]))
        for section, key in sorted(set(new_index) - set(old_index)))
    removed = tuple(
        (section, key, _label(old_index[(section, key)], None))
        for section, key in sorted(set(old_index) - set(new_index)))
    changed: list[KeyChange] = []
    unchanged = 0
    for section, key in sorted(set(old_index) & set(new_index)):
        before, after = old_index[(section, key)], new_index[(section, key)]
        fields = _field_changes(before, after)
        if fields:
            changed.append(KeyChange(section, key, _label(before, after), fields))
        else:
            unchanged += 1
    counts = {section: len(items) for section, items in new.items()
              if isinstance(items, list)}
    return DefinitionDiff(added, removed, tuple(changed), unchanged, counts)


def _index(document: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    found: dict[tuple[str, str], dict[str, Any]] = {}
    for section, items in document.items():
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("key"), str) and item["key"]:
                found[(str(section), item["key"])] = item
    return found


def _label(before: dict[str, Any] | None, after: dict[str, Any] | None) -> str:
    for source in (after, before):
        if isinstance(source, dict):
            label = source.get("label")
            if isinstance(label, str) and label:
                return label
    return ""


def _field_changes(before: dict[str, Any], after: dict[str, Any]) -> tuple[FieldChange, ...]:
    changes: list[FieldChange] = []
    for name in sorted(set(before) | set(after)):
        old_value = before.get(name)
        new_value = after.get(name)
        if old_value == new_value:
            continue
        added_items: tuple[str, ...] = ()
        removed_items: tuple[str, ...] = ()
        if name in _ITEM_FIELDS and isinstance(old_value, list) and isinstance(new_value, list):
            old_items = {str(item) for item in old_value}
            new_items = {str(item) for item in new_value}
            added_items = tuple(sorted(new_items - old_items))
            removed_items = tuple(sorted(old_items - new_items))
        changes.append(FieldChange(name, old_value, new_value, added_items, removed_items))
    return tuple(changes)
