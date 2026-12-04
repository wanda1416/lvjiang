"""profile.yaml 原文三方合并。保护「云端删了没改过的 key 不能自动跟着删」。"""
from __future__ import annotations

from lvjiang.core.profile.definition_merge import merge_definitions


def _keys(document: dict, section: str = "quota") -> list[str]:
    return [item["key"] for item in document[section]]


def test_remote_delete_of_untouched_key_fast_forwards():
    base = {"quota": [{"key": "keep", "label": "留"}, {"key": "gone", "label": "删"}]}
    local = {"quota": [{"key": "keep", "label": "留"}, {"key": "gone", "label": "删"}]}
    remote = {"quota": [{"key": "keep", "label": "留"}]}

    merged = merge_definitions(base, local, remote)

    assert _keys(merged.document) == ["keep"]
    assert merged.conflicts == ()


def test_remote_delete_of_locally_edited_key_stays_and_conflicts():
    base = {"quota": [{"key": "keep", "label": "旧"}]}
    local = {"quota": [{"key": "keep", "label": "本机改过"}]}
    remote = {"quota": []}

    merged = merge_definitions(base, local, remote)

    assert _keys(merged.document) == ["keep"]
    assert [item.id for item in merged.conflicts] == ["quota:keep:remote_delete"]


def test_local_add_and_remote_add_both_stay():
    base = {"quota": [{"key": "base", "label": "基"}]}
    local = {"quota": [{"key": "base", "label": "基"}, {"key": "mine", "label": "本"}]}
    remote = {"quota": [{"key": "base", "label": "基"}, {"key": "theirs", "label": "云"}]}

    merged = merge_definitions(base, local, remote)

    assert _keys(merged.document) == ["base", "theirs", "mine"]
    assert merged.conflicts == ()


def test_both_sides_changed_scalar_keeps_local_until_resolved():
    base = {"quota": [{"key": "a", "label": "旧"}]}
    local = {"quota": [{"key": "a", "label": "本机"}]}
    remote = {"quota": [{"key": "a", "label": "云端"}]}

    pending = merge_definitions(base, local, remote)
    assert pending.document["quota"][0]["label"] == "本机"
    assert pending.conflicts[0].id == "quota:a:label"
    assert pending.conflicts[0].local == "本机"
    assert pending.conflicts[0].remote == "云端"

    chosen = merge_definitions(base, local, remote, {"quota:a:label": "remote"})
    assert chosen.document["quota"][0]["label"] == "云端"
    assert chosen.conflicts == ()


def test_sources_union_keeps_adds_from_both_sides():
    base = {"stock": [{"key": "a", "sources": ["甲"]}]}
    local = {"stock": [{"key": "a", "sources": ["甲", "乙"]}]}
    remote = {"stock": [{"key": "a", "sources": ["甲", "丙"]}]}

    merged = merge_definitions(base, local, remote)

    assert merged.document["stock"][0]["sources"] == ["甲", "丙", "乙"]
    assert merged.conflicts == ()


def test_unknown_keyed_section_survives_and_fast_forwards_untouched_fields():
    """未加载插件留下的 season 条目不能因为不在 ProfileSchema 里就被丢掉。"""
    base = {"season": [{"key": "s1", "label": "旧", "plugin": 1}]}
    local = {"season": [{"key": "s1", "label": "旧", "plugin": 1}]}
    remote = {"season": [{"key": "s1", "label": "新", "plugin": 1}]}

    merged = merge_definitions(base, local, remote)

    assert merged.document["season"] == [{"key": "s1", "label": "新", "plugin": 1}]
    assert merged.conflicts == ()


def test_remote_delete_of_untouched_opaque_section_fast_forwards():
    base = {"notes": "free text", "quota": [{"key": "a"}]}
    local = {"notes": "free text", "quota": [{"key": "a"}]}
    remote = {"quota": [{"key": "a"}]}

    merged = merge_definitions(base, local, remote)

    assert "notes" not in merged.document
    assert merged.conflicts == ()


def test_remote_delete_of_edited_opaque_section_conflicts():
    base = {"notes": "free text"}
    local = {"notes": "edited text"}
    remote = {"quota": [{"key": "a"}]}

    merged = merge_definitions(base, local, remote)

    assert merged.document["notes"] == "edited text"
    assert [item.id for item in merged.conflicts] == ["notes:section"]


def test_both_sides_deleting_the_same_key_removes_it():
    base = {"note": [{"key": "gone", "label": "删"}, {"key": "stay", "label": "留"}]}
    local = {"note": [{"key": "stay", "label": "留"}]}
    remote = {"note": [{"key": "stay", "label": "留"}]}

    merged = merge_definitions(base, local, remote)

    assert _keys(merged.document, "note") == ["stay"]
    assert merged.conflicts == ()


def test_deleting_the_only_key_omits_the_empty_section():
    base = {"note": [{"key": "only", "label": "只"}]}
    local: dict = {}
    remote = {"note": [{"key": "only", "label": "只"}]}

    merged = merge_definitions(base, local, remote)

    assert merged.document == {}
    assert merged.conflicts == ()


def test_local_delete_of_unchanged_remote_key_is_pushed_without_asking():
    base = {"quota": [{"key": "gone", "label": "删"}, {"key": "stay", "label": "留"}]}
    local = {"quota": [{"key": "stay", "label": "留"}]}
    remote = {"quota": [{"key": "gone", "label": "删"}, {"key": "stay", "label": "留"}]}

    merged = merge_definitions(base, local, remote)

    assert _keys(merged.document) == ["stay"]
    assert merged.conflicts == ()


def test_field_removed_only_on_remote_fast_forwards():
    base = {"quota": [{"key": "a", "label": "甲", "cap": 1}]}
    local = {"quota": [{"key": "a", "label": "甲", "cap": 1}]}
    remote = {"quota": [{"key": "a", "label": "甲"}]}

    merged = merge_definitions(base, local, remote)

    assert merged.document["quota"] == [{"key": "a", "label": "甲"}]
    assert merged.conflicts == ()
