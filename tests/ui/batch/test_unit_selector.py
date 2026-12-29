"""BatchUnitSelectorPanel 与动态调度单元回归测试。"""
from __future__ import annotations

from PyQt6.QtCore import Qt

from lvjiang.runtime.batch.config import BatchConfigItem, BatchWorkflows
from lvjiang.runtime.batch.preflight import build_batch_run_spec_prune_only
from lvjiang.runtime.batch.run import BatchRunDraft
from lvjiang.ui.batch.unit_selector import BatchUnitSelectorPanel


def _make_item(*, select_user: str = "batch/select_user.wf") -> BatchConfigItem:
    return BatchConfigItem(
        id="grp1",
        name="测试组",
        task_ids=["t1"],
        usernames=["u1", "u2", "u3"],
        default_task_ids=["t1"],
        default_usernames=["u1", "u2", "u3"],
        workflows=BatchWorkflows(select_user=select_user),
    )


def _attrs() -> dict[str, dict[str, str]]:
    return {
        "u1": {"account": "acc1"},
        "u2": {"account": "acc1"},
        "u3": {"account": "acc2"},
    }


def test_attr_mode_default_collapsed_and_tristate_sync(qtbot):
    panel = BatchUnitSelectorPanel()
    qtbot.addWidget(panel)
    item = _make_item()
    draft = BatchRunDraft.from_dict({
        "execution_unit_key": "account",
        "users": {"order": ["u1", "u2", "u3"], "checked": ["u1", "u2", "u3"]},
        "units": {"account": {"order": ["acc1", "acc2"], "checked": ["acc1", "acc2"]}},
    })

    panel.load(item, draft, user_attrs=_attrs())

    assert panel.unit_key() == "account"
    assert panel.tree.topLevelItemCount() == 2
    acc1 = panel.tree.topLevelItem(0)
    acc2 = panel.tree.topLevelItem(1)
    assert acc1 is not None and acc2 is not None
    assert not acc1.isExpanded()
    assert not acc2.isExpanded()
    assert acc1.checkState(0) == Qt.CheckState.Checked
    assert acc1.childCount() == 2
    assert acc1.text(0) == "acc1（2/2 用户） [u1,u2]"

    # 取消勾选 u2 -> acc1 变为半选，仍参与调度，但 u2 不在 checked_usernames 中
    u2_item = acc1.child(1)
    assert u2_item is not None
    u2_item.setCheckState(0, Qt.CheckState.Unchecked)
    assert acc1.checkState(0) == Qt.CheckState.PartiallyChecked
    assert acc1.text(0) == "acc1（1/2 用户） [u1]"
    assert panel.checked_entries() == ["acc1", "acc2"]
    assert panel.checked_usernames() == ["u1", "u3"]

    # 取消勾选 u1 -> acc1 变为未选，不再参与调度
    u1_item = acc1.child(0)
    assert u1_item is not None
    u1_item.setCheckState(0, Qt.CheckState.Unchecked)
    assert acc1.checkState(0) == Qt.CheckState.Unchecked
    assert acc1.text(0) == "acc1（0/2 用户）"
    assert panel.checked_entries() == ["acc2"]
    assert panel.checked_usernames() == ["u3"]

    # 点击父节点 acc1 -> 全选其下所有子用户
    acc1.setCheckState(0, Qt.CheckState.Checked)
    assert acc1.checkState(0) == Qt.CheckState.Checked
    assert u1_item.checkState(0) == Qt.CheckState.Checked
    assert u2_item.checkState(0) == Qt.CheckState.Checked
    assert panel.checked_usernames() == ["u1", "u2", "u3"]

    # 再次点击父节点 acc1 -> 全不选
    acc1.setCheckState(0, Qt.CheckState.Unchecked)
    assert u1_item.checkState(0) == Qt.CheckState.Unchecked
    assert u2_item.checkState(0) == Qt.CheckState.Unchecked
    assert panel.checked_entries() == ["acc2"]


def test_non_user_unit_disabled_with_tooltip_without_select_user(qtbot):
    panel = BatchUnitSelectorPanel()
    qtbot.addWidget(panel)
    item = _make_item(select_user="")
    draft = BatchRunDraft.from_dict({"execution_unit_key": "account"})

    panel.load(item, draft, user_attrs=_attrs())

    # 未配置 select_user 时回退到 user
    assert panel.unit_key() == "user"
    idx = panel.unit_combo.findData("account")
    assert idx >= 0
    model = panel.unit_combo.model()
    assert not model.item(idx).isEnabled()
    assert panel.unit_combo.itemData(idx, Qt.ItemDataRole.ToolTipRole)


def test_read_only_allows_expand_and_marks_resolved_user(qtbot):
    panel = BatchUnitSelectorPanel()
    qtbot.addWidget(panel)
    item = _make_item()
    draft = BatchRunDraft.from_dict({
        "execution_unit_key": "account",
        "users": {"order": ["u1", "u2", "u3"], "checked": ["u1", "u3"]},
        "units": {"account": {"order": ["acc1", "acc2"], "checked": ["acc1", "acc2"]}},
    })

    panel.load(
        item,
        draft,
        user_attrs=_attrs(),
        read_only=True,
        resolved_users={"0:acc1": "u1"},
        plan_unit_key="account",
        plan_entries=["acc1", "acc2"],
        plan_candidate_users=["u1", "u2", "u3"],
    )

    assert not panel.unit_combo.isEnabled()
    acc1 = panel.tree.topLevelItem(0)
    assert acc1 is not None
    assert not acc1.isExpanded()
    acc1.setExpanded(True)
    assert acc1.isExpanded()
    u1_item = acc1.child(0)
    assert u1_item is not None
    assert u1_item.text(1) == "已命中"


def test_preflight_filters_candidate_usernames_from_draft_users(tmp_path):
    from lvjiang.core.users.document import User, save_user_metadata

    for uname, acc in (("u1", "acc1"), ("u2", "acc1"), ("u3", "acc2")):
        save_user_metadata(User(name=uname, attributes={"account": acc}), tmp_path)

    item = _make_item()
    cfg = type("Cfg", (), {"configs": {"grp1": item}})()
    catalog = {"t1": {"id": "t1", "name": "任务1", "wf_file": "t1.wf"}}
    draft = BatchRunDraft.from_dict({
        "execution_unit_key": "account",
        "tasks": {"order": ["t1"], "checked": ["t1"]},
        "users": {"order": ["u1", "u2", "u3"], "checked": ["u1", "u3"]},
        "units": {"account": {"order": ["acc1", "acc2"], "checked": ["acc1", "acc2"]}},
    })

    spec, warnings = build_batch_run_spec_prune_only(
        "grp1",
        draft,
        users_dir=tmp_path,
        config_loader=lambda: cfg,
        script_catalog=catalog,
        available_users={"u1", "u2", "u3"},
    )
    assert warnings == []
    assert spec.execution_unit_key == "account"
    assert spec.entries == ("acc1", "acc2")
    assert spec.candidate_usernames == ("u1", "u3")


def test_attr_mode_parent_preview_truncates_after_six_users(qtbot):
    panel = BatchUnitSelectorPanel()
    qtbot.addWidget(panel)
    names = [f"u{i}" for i in range(1, 9)]
    item = BatchConfigItem(
        id="grp1",
        name="测试组",
        task_ids=["t1"],
        usernames=names,
        default_task_ids=["t1"],
        default_usernames=names,
        workflows=BatchWorkflows(select_user="batch/select_user.wf"),
    )
    attrs = {u: {"account": "acc1"} for u in names}
    draft = BatchRunDraft.from_dict({
        "execution_unit_key": "account",
        "users": {"order": names, "checked": names},
        "units": {"account": {"order": ["acc1"], "checked": ["acc1"]}},
    })

    panel.load(item, draft, user_attrs=attrs)

    acc1 = panel.tree.topLevelItem(0)
    assert acc1 is not None
    assert acc1.text(0) == "acc1（8/8 用户） [u1,u2,u3,u4,u5,u6,...]"
    assert acc1.toolTip(0) == ", ".join(names)


def test_compact_panel_fits_narrow_sidebar(qtbot):
    panel = BatchUnitSelectorPanel(compact=True)
    qtbot.addWidget(panel)
    item = _make_item()
    draft = BatchRunDraft.from_dict({
        "execution_unit_key": "account",
        "users": {"order": ["u1", "u2", "u3"], "checked": ["u1", "u2", "u3"]},
        "units": {"account": {"order": ["acc1", "acc2"], "checked": ["acc1", "acc2"]}},
    })
    panel.load(item, draft, user_attrs=_attrs())
    assert panel.minimumSizeHint().width() <= 290


def test_context_menu_restores_defaults_and_inverts(qtbot):
    panel = BatchUnitSelectorPanel()
    qtbot.addWidget(panel)
    item = BatchConfigItem(
        id="grp1",
        name="测试组",
        task_ids=["t1"],
        usernames=["u1", "u2", "u3"],
        default_task_ids=["t1"],
        default_usernames=["u1", "u3"],
        workflows=BatchWorkflows(select_user="batch/select_user.wf"),
    )
    draft = BatchRunDraft.from_dict({
        "execution_unit_key": "user",
        "users": {"order": ["u3", "u2", "u1"], "checked": ["u2"]},
    })
    panel.load(item, draft, user_attrs=_attrs())

    menu = panel._build_context_menu()
    assert menu is not None
    actions = {a.text(): a for a in menu.actions() if a.text()}
    assert "恢复默认顺序" in actions
    assert "随机打乱顺序" in actions
    assert "反选" in actions

    actions["恢复默认顺序"].trigger()
    assert panel.user_selection().order == ["u1", "u2", "u3"]
    assert panel.checked_usernames() == ["u1", "u3"]

    actions["反选"].trigger()
    assert panel.checked_usernames() == ["u2"]

    # 只读模式下不展示修改类菜单项，仅在聚合模式下提供展开/折叠
    panel.load(
        item,
        BatchRunDraft.from_dict({
            "execution_unit_key": "account",
            "users": {"order": ["u1", "u2", "u3"], "checked": ["u1", "u3"]},
            "units": {"account": {"order": ["acc1", "acc2"], "checked": ["acc1", "acc2"]}},
        }),
        user_attrs=_attrs(),
        read_only=True,
        plan_unit_key="account",
        plan_entries=["acc1", "acc2"],
        plan_candidate_users=["u1", "u2", "u3"],
    )
    ro_menu = panel._build_context_menu()
    assert ro_menu is not None
    ro_texts = [a.text() for a in ro_menu.actions() if a.text()]
    assert ro_texts == ["展开全部", "折叠全部"]


def test_shift_range_check_updates_contiguous_rows(qtbot):
    panel = BatchUnitSelectorPanel()
    qtbot.addWidget(panel)
    item = _make_item()
    draft = BatchRunDraft.from_dict({
        "execution_unit_key": "user",
        "users": {"order": ["u1", "u2", "u3"], "checked": []},
    })
    panel.load(item, draft, user_attrs=_attrs())

    first = panel.tree.topLevelItem(0)
    last = panel.tree.topLevelItem(2)
    assert first is not None and last is not None
    panel._apply_range_check(first, last, Qt.CheckState.Checked.value)
    assert panel.checked_usernames() == ["u1", "u2", "u3"]

    panel._apply_range_check(last, first, Qt.CheckState.Unchecked.value)
    assert panel.checked_usernames() == []
