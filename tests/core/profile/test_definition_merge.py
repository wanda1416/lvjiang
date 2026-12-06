"""profile.yaml 原文三方合并：只出文档，不产生任何「待裁决项」。

两条硬要求：

1. 两台机器改不同 key、或改同一 key 的不同字段，必须各取各的，谁也不许盖谁；
2. 撞到同一个原语（同一字段的值、或同一 key 的删除 vs 修改）时按改动时刻取
   晚的一方；时刻缺失或不可解析则采云端（它已经是一次成功提交）。
"""
from __future__ import annotations

from typing import Any

from lvjiang.core.profile.definition_merge import merge_definitions


def _keys(document: dict, section: str = "quota") -> list[str]:
    return [item["key"] for item in document[section]]


def test_changes_to_different_keys_both_survive():
    """A 改 key1、B 改 key2：各留各的，这是保留 key 级合并的唯一理由。"""
    base = {"quota": [{"key": "k1", "label": "一"}, {"key": "k2", "label": "二"}]}
    local = {"quota": [{"key": "k1", "label": "一（本机）"}, {"key": "k2", "label": "二"}]}
    remote = {"quota": [{"key": "k1", "label": "一"}, {"key": "k2", "label": "二（云端）"}]}

    merged = merge_definitions(base, local, remote)

    assert merged["quota"][0]["label"] == "一（本机）"
    assert merged["quota"][1]["label"] == "二（云端）"


def test_different_fields_of_the_same_key_both_survive():
    base = {"quota": [{"key": "a", "label": "甲", "cap": 3}]}
    local = {"quota": [{"key": "a", "label": "甲", "cap": 5}]}
    remote = {"quota": [{"key": "a", "label": "乙", "cap": 3}]}

    merged = merge_definitions(base, local, remote)

    assert merged["quota"] == [{"key": "a", "label": "乙", "cap": 5}]


def test_deleted_key_elsewhere_does_not_disturb_other_edits():
    """一边删 key、另一边改别的 key：两件事都算数。"""
    base = {"quota": [{"key": "gone", "label": "删"}, {"key": "keep", "label": "旧"}]}
    local = {"quota": [{"key": "gone", "label": "删"}, {"key": "keep", "label": "新"}]}
    remote = {"quota": [{"key": "keep", "label": "旧"}]}

    merged = merge_definitions(base, local, remote)

    assert _keys(merged) == ["keep"]
    assert merged["quota"][0]["label"] == "新"


def test_same_field_on_both_sides_later_side_wins():
    base = {"quota": [{"key": "a", "label": "旧"}]}
    local = {"quota": [{"key": "a", "label": "本机"}]}
    remote = {"quota": [{"key": "a", "label": "云端"}]}

    local_newer = merge_definitions(
        base, local, remote,
        local_updated_at="2026-12-06T10:00:00Z",
        remote_updated_at="2026-12-06T09:00:00Z")
    remote_newer = merge_definitions(
        base, local, remote,
        local_updated_at="2026-12-06T08:00:00Z",
        remote_updated_at="2026-12-06T09:00:00Z")

    assert local_newer["quota"][0]["label"] == "本机"
    assert remote_newer["quota"][0]["label"] == "云端"


def test_missing_or_unparsable_timestamp_falls_back_to_cloud():
    base = {"quota": [{"key": "a", "label": "旧"}]}
    local = {"quota": [{"key": "a", "label": "本机"}]}
    remote = {"quota": [{"key": "a", "label": "云端"}]}

    assert merge_definitions(base, local, remote)["quota"][0]["label"] == "云端"
    assert merge_definitions(
        base, local, remote,
        local_updated_at="不是时间",
        remote_updated_at="2026-12-06T09:00:00Z")["quota"][0]["label"] == "云端"


def test_local_add_and_remote_add_both_stay():
    base = {"quota": [{"key": "base", "label": "基"}]}
    local = {"quota": [{"key": "base", "label": "基"}, {"key": "mine", "label": "本"}]}
    remote = {"quota": [{"key": "base", "label": "基"}, {"key": "theirs", "label": "云"}]}

    merged = merge_definitions(base, local, remote)

    assert _keys(merged) == ["base", "theirs", "mine"]


def test_same_key_added_on_both_sides_keeps_later_side():
    base: dict[str, Any] = {}
    local = {"quota": [{"key": "a", "label": "本机"}]}
    remote = {"quota": [{"key": "a", "label": "云端"}]}

    merged = merge_definitions(
        base, local, remote,
        local_updated_at="2026-12-06T09:00:00Z",
        remote_updated_at="2026-12-06T10:00:00Z")

    assert merged["quota"] == [{"key": "a", "label": "云端"}]


def test_sources_union_keeps_adds_from_both_sides():
    base = {"stock": [{"key": "a", "sources": ["甲"]}]}
    local = {"stock": [{"key": "a", "sources": ["甲", "乙"]}]}
    remote = {"stock": [{"key": "a", "sources": ["甲", "丙"]}]}

    merged = merge_definitions(base, local, remote)

    assert merged["stock"][0]["sources"] == ["甲", "丙", "乙"]


def test_unknown_keyed_section_survives_and_takes_remote_change():
    """未加载插件留下的 season 条目不能因为不在 ProfileSchema 里就被丢掉。"""
    base = {"season": [{"key": "s1", "label": "旧", "plugin": 1}]}
    local = {"season": [{"key": "s1", "label": "旧", "plugin": 1}]}
    remote = {"season": [{"key": "s1", "label": "新", "plugin": 1}]}

    merged = merge_definitions(base, local, remote)

    assert merged["season"] == [{"key": "s1", "label": "新", "plugin": 1}]


def test_remote_delete_of_untouched_key_follows_cloud():
    base = {"quota": [{"key": "keep", "label": "留"}, {"key": "gone", "label": "删"}]}
    local = {"quota": [{"key": "keep", "label": "留"}, {"key": "gone", "label": "删"}]}
    remote = {"quota": [{"key": "keep", "label": "留"}]}

    merged = merge_definitions(base, local, remote)

    assert _keys(merged) == ["keep"]


def test_remote_delete_of_locally_edited_key_follows_later_side():
    base = {"quota": [{"key": "a", "label": "旧"}]}
    local = {"quota": [{"key": "a", "label": "本机改过"}]}
    remote = {"quota": []}

    kept = merge_definitions(
        base, local, remote,
        local_updated_at="2026-12-06T10:00:00Z",
        remote_updated_at="2026-12-06T09:00:00Z")
    dropped = merge_definitions(
        base, local, remote,
        local_updated_at="2026-12-06T08:00:00Z",
        remote_updated_at="2026-12-06T09:00:00Z")

    assert _keys(kept) == ["a"]
    assert "quota" not in dropped


def test_local_delete_of_untouched_remote_key_is_applied():
    base = {"quota": [{"key": "gone", "label": "删"}, {"key": "stay", "label": "留"}]}
    local = {"quota": [{"key": "stay", "label": "留"}]}
    remote = {"quota": [{"key": "gone", "label": "删"}, {"key": "stay", "label": "留"}]}

    merged = merge_definitions(base, local, remote)

    assert _keys(merged) == ["stay"]


def test_local_delete_of_remotely_edited_key_follows_later_side():
    base = {"quota": [{"key": "a", "label": "旧"}]}
    local: dict[str, Any] = {"quota": []}
    remote = {"quota": [{"key": "a", "label": "云端改过"}]}

    restored = merge_definitions(
        base, local, remote,
        local_updated_at="2026-12-06T08:00:00Z",
        remote_updated_at="2026-12-06T09:00:00Z")
    removed = merge_definitions(
        base, local, remote,
        local_updated_at="2026-12-06T10:00:00Z",
        remote_updated_at="2026-12-06T09:00:00Z")

    assert restored["quota"] == [{"key": "a", "label": "云端改过"}]
    assert "quota" not in removed


def test_both_sides_deleting_the_same_key_removes_it():
    base = {"note": [{"key": "gone", "label": "删"}, {"key": "stay", "label": "留"}]}
    local = {"note": [{"key": "stay", "label": "留"}]}
    remote = {"note": [{"key": "stay", "label": "留"}]}

    merged = merge_definitions(base, local, remote)

    assert _keys(merged, "note") == ["stay"]


def test_deleting_the_only_key_omits_the_empty_section():
    base = {"note": [{"key": "only", "label": "只"}]}
    local: dict[str, Any] = {}
    remote = {"note": [{"key": "only", "label": "只"}]}

    merged = merge_definitions(base, local, remote)

    assert merged == {}


def test_field_removed_only_on_remote_fast_forwards():
    base = {"quota": [{"key": "a", "label": "甲", "cap": 1}]}
    local = {"quota": [{"key": "a", "label": "甲", "cap": 1}]}
    remote = {"quota": [{"key": "a", "label": "甲"}]}

    merged = merge_definitions(base, local, remote)

    assert merged["quota"] == [{"key": "a", "label": "甲"}]


def test_remote_delete_of_locally_edited_opaque_section_follows_later_side():
    base = {"notes": "free text"}
    local = {"notes": "edited text"}
    remote = {"quota": [{"key": "a"}]}

    local_newer = merge_definitions(
        base, local, remote,
        local_updated_at="2026-12-06T10:00:00Z",
        remote_updated_at="2026-12-06T09:00:00Z")
    remote_newer = merge_definitions(
        base, local, remote,
        local_updated_at="2026-12-06T08:00:00Z",
        remote_updated_at="2026-12-06T09:00:00Z")

    assert local_newer["notes"] == "edited text"
    assert "notes" not in remote_newer
