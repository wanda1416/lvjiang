"""定义版本之间的 key 级差异：只报改动，不摊全文。"""
from __future__ import annotations

import yaml

from lvjiang.core.profile.definition_diff import diff_documents, diff_texts


def _doc(**sections):
    return {name: items for name, items in sections.items()}


def test_field_change_reports_before_and_after():
    old = _doc(note=[{"key": "n1", "label": "猫之行", "group": "活动", "cap": 7}])
    new = _doc(note=[{"key": "n1", "label": "猫之行", "group": "活动", "cap": 7, "soft": True}])

    diff = diff_documents(old, new)

    assert diff.added == () and diff.removed == ()
    assert len(diff.changed) == 1
    change = diff.changed[0]
    assert (change.section, change.key, change.label) == ("note", "n1", "猫之行")
    assert [(field.name, field.before, field.after) for field in change.fields] == [
        ("soft", None, True)]
    assert diff.unchanged == 0
    assert diff.section_counts == {"note": 1}


def test_added_and_removed_keys_carry_labels():
    old = _doc(quota=[{"key": "gone", "label": "旧配额"}])
    new = _doc(quota=[{"key": "fresh", "label": "新配额"}])

    diff = diff_documents(old, new)

    assert diff.added == (("quota", "fresh", "新配额"),)
    assert diff.removed == (("quota", "gone", "旧配额"),)
    assert diff.changed == ()


def test_vocabulary_fields_expand_into_added_and_removed_items():
    old = _doc(stock=[{"key": "a", "label": "甲", "sources": ["商店精选", "旧来源"]}])
    new = _doc(stock=[{"key": "a", "label": "甲", "sources": ["商店精选", "新来源"]}])

    diff = diff_documents(old, new)

    field = diff.changed[0].fields[0]
    assert field.name == "sources"
    assert field.added_items == ("新来源",)
    assert field.removed_items == ("旧来源",)


def test_unchanged_keys_are_counted_not_listed():
    old = _doc(quota=[{"key": "a", "label": "甲"}, {"key": "b", "label": "乙"}])
    new = _doc(quota=[{"key": "a", "label": "甲"}, {"key": "b", "label": "乙"}])

    diff = diff_documents(old, new)

    assert diff.is_empty
    assert diff.unchanged == 2


def test_first_version_reports_the_overview_instead_of_all_new():
    """首个版本没有上一版：不做逐条「新增」，否则一屏全是加号。"""
    text = yaml.safe_dump({"quota": [{"key": "a", "label": "甲"}],
                           "note": [{"key": "n", "label": "乙"}]}, allow_unicode=True)

    diff = diff_texts(None, text)

    assert diff.added == ()
    assert diff.unchanged == 2
    assert diff.section_counts == {"quota": 1, "note": 1}


def test_broken_version_content_is_flagged_instead_of_reported_as_removals():
    """写坏的正文不能渲染成「所有 key 都被删了」，那会把人吓坏。"""
    diff = diff_texts("quota:\n- key: a\n", "这不是: [合法")

    assert diff.parse_error
    assert diff.added == () and diff.removed == () and diff.changed == ()
