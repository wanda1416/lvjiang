"""属性单元选人键：勾选阶段只合并候选，开始运行才定值或报错。

触发这条规矩的真实场景：把任务从 A 换成 B 时会短暂出现两个都勾着的一瞬间，
那时候选是多个键的并集，不该把草稿里的选择写死，也不该拦住用户。
排序数据项是有序列表，旧版单字符串草稿按单元素列表兼容读取。
"""
from __future__ import annotations

from types import SimpleNamespace

from PyQt6.QtCore import QPoint
from PyQt6.QtWidgets import QGroupBox, QVBoxLayout, QWidget

from lvjiang.runtime.batch.config import BatchWorkflows
from lvjiang.runtime.batch.models import BatchScript
from lvjiang.ui.batch.batch_tab import BatchTab
from lvjiang.ui.batch.lifecycle_params import LifecycleParamsPanel
from lvjiang.ui.widgets.task_param_form import (
    OrderedListWidget,
    ParameterLayoutGroup,
    TaskParamForm,
)


def _script(task_id: str, *keys: str) -> BatchScript:
    return BatchScript(id=task_id, name=task_id, unit_profile_keys=tuple(keys))


class _Stub:
    _unit_profile_key_candidates = BatchTab._unit_profile_key_candidates

    def __init__(self, *, unit: str, scripts, profile_key, extra=None):
        self._item = SimpleNamespace()
        self._scripts = list(scripts)
        phase = {"profile_key": profile_key}
        if extra:
            phase.update(extra)
        self._draft = SimpleNamespace(
            execution_unit_key=unit,
            workflow_params={"select_user": phase},
        )
        self._host = None
        self.saved = 0

    def _checked_scripts(self):
        return self._scripts

    def _save_draft(self):
        self.saved += 1


def test_candidates_merge_while_two_tasks_are_momentarily_checked():
    """两个任务都勾着时候选是并集，控件能同时列出三个键。"""
    stub = _Stub(
        unit="account",
        scripts=[
            _script("weekly_duchenxu", "zhige_of_week", "huaruizhi_of_week"),
            _script("weekly_jianghuyi", "wulujuan_level"),
        ],
        profile_key=["zhige_of_week"],
    )

    assert stub._unit_profile_key_candidates() == [
        "zhige_of_week", "huaruizhi_of_week", "wulujuan_level"]


def test_start_switches_to_first_candidate_when_saved_key_is_gone():
    """开始时才发现保存的键都不在候选里：换成第一个候选并落草稿，不报错。"""
    stub = _Stub(
        unit="account",
        scripts=[_script("weekly_jianghuyi", "wulujuan_level")],
        profile_key=["zhige_of_week"],
    )

    assert BatchTab._ensure_unit_profile_key(stub) == ""
    assert stub._draft.workflow_params["select_user"]["profile_key"] == [
        "wulujuan_level"]
    assert stub.saved == 1


def test_start_keeps_ordered_saved_keys_when_still_candidates():
    stub = _Stub(
        unit="account",
        scripts=[_script("weekly_duchenxu", "zhige_of_week", "huaruizhi_of_week")],
        profile_key=["huaruizhi_of_week", "zhige_of_week"],
    )

    assert BatchTab._ensure_unit_profile_key(stub) == ""
    assert stub._draft.workflow_params["select_user"]["profile_key"] == [
        "huaruizhi_of_week", "zhige_of_week"]
    assert stub.saved == 0


def test_start_drops_stale_keys_and_keeps_remaining_order():
    stub = _Stub(
        unit="account",
        scripts=[_script("weekly_duchenxu", "zhige_of_week", "huaruizhi_of_week")],
        profile_key=["zhige_of_week", "removed_key", "huaruizhi_of_week"],
    )

    assert BatchTab._ensure_unit_profile_key(stub) == ""
    assert stub._draft.workflow_params["select_user"]["profile_key"] == [
        "zhige_of_week", "huaruizhi_of_week"]
    assert stub.saved == 1


def test_legacy_scalar_key_is_read_as_single_item_list():
    stub = _Stub(
        unit="account",
        scripts=[_script("weekly_duchenxu", "zhige_of_week", "huaruizhi_of_week")],
        profile_key="huaruizhi_of_week",
    )

    assert BatchTab._ensure_unit_profile_key(stub) == ""
    assert stub._draft.workflow_params["select_user"]["profile_key"] == [
        "huaruizhi_of_week"]
    assert stub.saved == 1


def test_start_reports_error_only_when_nothing_declares_a_key():
    """任务没声明、参数也没填：只在开始时给出可行动的报错。"""
    stub = _Stub(unit="account", scripts=[_script("scan_wallet")],
                 profile_key=[])

    message = BatchTab._ensure_unit_profile_key(stub)

    assert "batch_unit_profile_keys" in message
    assert stub.saved == 0


def test_free_typed_keys_are_kept_when_no_task_declares_candidates():
    stub = _Stub(unit="account", scripts=[_script("scan_wallet")],
                 profile_key=["key_b", "key_a"])

    assert BatchTab._ensure_unit_profile_key(stub) == ""
    assert stub._draft.workflow_params["select_user"]["profile_key"] == [
        "key_b", "key_a"]
    assert stub.saved == 0


def test_user_unit_mode_is_untouched():
    stub = _Stub(unit="user", scripts=[_script("weekly_duchenxu")],
                 profile_key=[])

    assert BatchTab._ensure_unit_profile_key(stub) == ""
    assert stub.saved == 0


def test_lifecycle_panel_builds_ordered_list_with_candidates_and_defaults(qtbot):
    panel = LifecycleParamsPanel()
    qtbot.addWidget(panel)
    panel.set_workflows(
        BatchWorkflows(select_user="batch/select_user_by_attr.wf"),
        {"select_user": {"profile_key": "legacy_key"}},
        option_overrides={
            ("select_user", "profile_key"): ["legacy_key", "k2"],
        },
    )

    values = panel.values()["select_user"]
    assert values["profile_key"] == ["legacy_key"]
    assert values["tie_mode"] == "order"


def test_lifecycle_panel_defaults_to_first_candidate_when_saved_list_empty(qtbot):
    panel = LifecycleParamsPanel()
    qtbot.addWidget(panel)
    panel.set_workflows(
        BatchWorkflows(select_user="batch/select_user_by_attr.wf"),
        {"select_user": {"profile_key": []}},
        option_overrides={
            ("select_user", "profile_key"): ["k1", "k2"],
        },
    )

    values = panel.values()["select_user"]
    assert values["profile_key"] == ["k1"]


def test_ordered_list_widget_adds_reorders_and_removes_keys(qtbot):
    widget = OrderedListWidget(
        [("k1", "k1"), ("k2", "k2"), ("k3", "k3")])
    qtbot.addWidget(widget)
    widget.set_value([])
    assert widget.value() == []

    widget._combo.setCurrentIndex(2)
    widget._add_current()
    widget._combo.setCurrentIndex(0)
    widget._add_current()
    assert widget.value() == ["k3", "k1"]

    widget._list.setCurrentRow(1)
    widget._move(-1)
    assert widget.value() == ["k1", "k3"]

    widget._list.setCurrentRow(1)
    widget._remove_current()
    assert widget.value() == ["k1"]


def test_ordered_list_widget_accepts_free_text_without_candidates(qtbot):
    widget = OrderedListWidget([])
    qtbot.addWidget(widget)
    widget.set_value("legacy_key")
    assert widget.value() == ["legacy_key"]

    widget._edit.setText("new_key")
    widget._add_current()
    assert widget.value() == ["legacy_key", "new_key"]


_LAYOUT_DEFS = [
    {"name": "short", "label": "短标签", "type": "text", "default": "x"},
    {"name": "multi", "label": "多行文本", "type": "text", "multiline": True,
     "default": "y"},
    {"name": "items", "label": "选项组", "type": "checkgroup",
     "options": ["a", "b"], "default": {}},
    {"name": "keys", "label": "排序数据项", "type": "list", "default": []},
]


def _geometry(window, form, name):
    label = form.label_for(name)
    widget = form.widget_for(name)
    assert label is not None and widget is not None
    lp = label.mapTo(window, QPoint(0, 0))
    wp = widget.mapTo(window, QPoint(0, 0))
    return label, widget, lp, wp


def test_compact_form_stacks_all_field_types_and_wraps_labels(qtbot):
    window = QWidget()
    qtbot.addWidget(window)
    layout = QVBoxLayout(window)
    form = TaskParamForm(window, compact=True)
    layout.addWidget(form)
    form.set_parameters(_LAYOUT_DEFS, {})
    window.resize(320, 700)
    window.show()
    qtbot.wait(40)
    form.alignment_group.reflow()
    qtbot.wait(20)

    xs = set()
    for definition in _LAYOUT_DEFS:
        label, widget, lp, wp = _geometry(window, form, definition["name"])
        assert label.wordWrap() is True
        assert lp.x() == wp.x()
        assert lp.y() < wp.y()
        assert wp.y() - (lp.y() + label.height()) <= 12
        if definition["name"] == "keys":
            assert widget.height() <= widget.sizeHint().height() + 2
        xs.add(wp.x())
    assert len(xs) == 1


def test_wide_form_keeps_label_and_value_columns_aligned(qtbot):
    window = QWidget()
    qtbot.addWidget(window)
    layout = QVBoxLayout(window)
    form = TaskParamForm(window, compact=False)
    layout.addWidget(form)
    form.set_parameters(_LAYOUT_DEFS, {})
    window.resize(900, 700)
    window.show()
    qtbot.wait(40)
    form.alignment_group.reflow()
    qtbot.wait(20)

    label_xs = set()
    widget_xs = set()
    for definition in _LAYOUT_DEFS:
        label, widget, lp, wp = _geometry(window, form, definition["name"])
        assert label.wordWrap() is False
        label_xs.add(lp.x())
        widget_xs.add(wp.x())
        assert lp.x() < wp.x()
        assert widget.y() <= lp.y() <= widget.y() + widget.height()
    assert len(label_xs) == 1
    assert len(widget_xs) == 1


def test_wide_alignment_is_shared_across_multiple_forms_and_falls_back(qtbot):
    window = QWidget()
    qtbot.addWidget(window)
    root = QVBoxLayout(window)
    group = ParameterLayoutGroup(window)
    forms = []
    for index, label in enumerate(("短键", "一个明显更长的参数标签")):
        box = QGroupBox(f"wf{index}")
        box_layout = QVBoxLayout(box)
        box_layout.setContentsMargins(10, 8, 10, 8)
        form = TaskParamForm(box, compact=False, alignment_group=group)
        box_layout.addWidget(form)
        form.set_parameters([
            {"name": "f", "label": label, "type": "text", "default": ""},
        ], {})
        root.addWidget(box)
        forms.append(form)

    window.resize(900, 500)
    window.show()
    qtbot.wait(40)
    group.reflow()
    qtbot.wait(20)
    wide_x = [
        _geometry(window, form, "f")[3].x() for form in forms
    ]
    assert len(set(wide_x)) == 1
    assert all(not form.label_for("f").wordWrap() for form in forms)

    window.resize(360, 500)
    qtbot.wait(40)
    group.reflow()
    qtbot.wait(20)
    for form in forms:
        label, _widget, lp, wp = _geometry(window, form, "f")
        assert label.wordWrap() is True
        assert lp.x() == wp.x()
        assert lp.y() < wp.y()


def test_lifecycle_panel_shares_value_column_across_phases(qtbot):
    panel = LifecycleParamsPanel(compact=False)
    qtbot.addWidget(panel)
    panel.set_workflows(
        BatchWorkflows(
            select_user="batch/select_user_by_attr.wf",
            prepare_item="batch/prepare_item.wf",
        ),
        {},
    )
    panel.resize(900, 900)
    panel.show()
    qtbot.wait(50)
    if panel._alignment_group is not None:
        panel._alignment_group.reflow()
    qtbot.wait(20)

    value_xs: list[int] = []
    for (phase, name), widget in panel._widgets.items():
        if not widget.isVisible():
            continue
        label = panel._forms[phase].label_for(name)
        assert label is not None
        assert not label.wordWrap()
        value_xs.append(widget.mapTo(panel, QPoint(0, 0)).x())
    assert len(value_xs) >= 2
    assert len(set(value_xs)) == 1


def test_compact_lifecycle_groups_hug_content_when_viewport_is_tall(qtbot):
    from PyQt6.QtWidgets import QScrollArea

    panel = LifecycleParamsPanel(compact=True)
    panel.set_workflows(
        BatchWorkflows(select_user="batch/select_user_by_attr.wf"),
        {},
    )
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setWidget(panel)
    qtbot.addWidget(scroll)
    scroll.resize(360, 700)
    scroll.show()
    qtbot.wait(50)
    if panel._alignment_group is not None:
        panel._alignment_group.reflow()
    qtbot.wait(20)

    list_widget = panel._widgets[("select_user", "profile_key")]
    assert list_widget.height() <= list_widget.sizeHint().height() + 2
    label = panel._forms["select_user"].label_for("profile_key")
    assert label is not None
    assert list_widget.y() - (label.y() + label.height()) <= 12
