"""清单 UI 的确定行为：声明目标不能被回显改写，排序和进度不改变业务语义。"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml
from PyQt6.QtCore import QPointF, Qt
from PyQt6.QtWidgets import QDialog, QMessageBox, QWidget

from lvjiang.apps.yysls.core.linger import overrides
from lvjiang.apps.yysls.core.linger.models import catalog_from_doc
from lvjiang.apps.yysls.ui.linger.dialog import COL_DONE, COL_ITEM, LingerDialog
from lvjiang.apps.yysls.ui.linger.item_dialog import LingerItemDialog, candidate_targets
from lvjiang.core.config.resolver import get_resolver
from lvjiang.core.profile import schema
from lvjiang.core.profile.service import profile_read


class _Host(QWidget):
    def active_user_name(self) -> str:
        return "test-user"


@pytest.fixture
def dialog(qtbot, tmp_path: Path, monkeypatch):
    from lvjiang import constants

    # 全局夹具隔离 system/local/session；用户文档还有自己的动态路径。
    monkeypatch.setattr(constants, "USERS_DIR", tmp_path / "session" / "users")
    path = tmp_path / "profile.yaml"
    path.write_text(yaml.safe_dump({"stock": [
        {"key": "niaoniao", "label": "库存甲"},
        {"key": "other", "label": "库存乙"},
    ]}, allow_unicode=True), encoding="utf-8")
    monkeypatch.setattr(schema, "_PROFILE_PATH", path)
    schema._config = None
    host = _Host()
    qtbot.addWidget(host)
    window = LingerDialog(host)
    qtbot.addWidget(window)
    window.show()
    return window


def _row(dialog, key: str) -> int:
    return next(row for row, ref in dialog._rows.items()
                if ref.item.id == key and ref.slot is None)


def _item(key: str):
    return overrides.load_effective_catalog().item(key)[1]


def _edit(dialog, key: str, monkeypatch, change) -> None:
    def accept(editor):
        change(editor)
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(LingerItemDialog, "exec", accept)
    dialog._select_item(key)
    dialog.edit_button.click()


@pytest.mark.parametrize("old,new", [
    ("stock:other", "stock:niaoniao"),
    ("stock:niaoniao", "stock:other"),
])
def test_edit_preserves_follow_default_and_books_to_new_target(dialog, monkeypatch, old, new):
    """内置默认与自选默认都不能被普通编辑变成显式绑定，更不能写进旧库存。"""
    overrides.set_target_candidates([old, new], old)
    key = overrides.add_item("qinghe", {"label": "测试来源", "count": 1, "target": ""})
    dialog._refresh_data()

    def rename(editor):
        editor.label_edit.setText("测试改名")
        editor.detail_edit.setPlainText("只修改说明，不改变目标")

    _edit(dialog, key, monkeypatch, rename)
    local = get_resolver().load_local(overrides.LINGER_FILE)
    entry = next(item for item in local["qinghe"]["items"]["__added__"] if item["id"] == key)
    assert "target" not in entry
    overrides.set_target_candidates([old, new], new)
    dialog._refresh_data()
    assert _item(key).target == new
    monkeypatch.setattr(
        QMessageBox, "question", lambda *_a, **_kw: QMessageBox.StandardButton.Yes,
    )
    dialog.booking_switch.setChecked(True)
    dialog.table.item(_row(dialog, key), COL_ITEM).setCheckState(Qt.CheckState.Checked)
    assert profile_read("test-user", new.partition(":")[2]) == 1
    assert profile_read("test-user", old.partition(":")[2]) is None


def test_booking_only_writes_current_delta_after_confirm_and_never_reverses(
    dialog, monkeypatch,
):
    """开启同步记账前已勾过的子项不得被补记；新增前需二次确认；取消勾选不做冲销。"""
    key = overrides.add_item(
        "qinghe",
        {"label": "四海豪客", "kind": "roster", "count": 3, "names": ["甲", "乙", "丙"]},
    )
    dialog._refresh_data()
    dialog._expanded.add(key)
    dialog._fill_table()

    def _slot_row(slot_index: int) -> int:
        return next(
            row for row, ref in dialog._rows.items()
            if ref.item.id == key and ref.slot == slot_index
        )

    # 1) 关闭同步记账时勾选第 1 位：只记清单，不写档案
    dialog.table.item(_slot_row(0), COL_DONE).setCheckState(Qt.CheckState.Checked)
    assert profile_read("test-user", "niaoniao") is None

    # 2) 开启同步记账后再勾选第 2 位，确认写入 → 只记 +1，不把第 1 位补进去
    prompts: list[str] = []

    def _confirm_yes(_parent, _title, text, *_a, **_kw):
        prompts.append(text)
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", _confirm_yes)
    dialog.booking_switch.setChecked(True)
    dialog.table.item(_slot_row(1), COL_DONE).setCheckState(Qt.CheckState.Checked)
    assert len(prompts) == 1
    assert "+1" in prompts[0]
    assert profile_read("test-user", "niaoniao") == 1

    # 3) 勾选第 3 位时点「否」→ 清单保留已勾，但档案不写入
    monkeypatch.setattr(
        QMessageBox, "question", lambda *_a, **_kw: QMessageBox.StandardButton.No,
    )
    dialog.table.item(_slot_row(2), COL_DONE).setCheckState(Qt.CheckState.Checked)
    assert dialog._state.resolve_done(key, _item(key)) == 3
    assert profile_read("test-user", "niaoniao") == 1

    # 4) 取消勾选第 2 位或整体减小时，不做任何冲销
    dialog.table.item(_slot_row(1), COL_DONE).setCheckState(Qt.CheckState.Unchecked)
    assert dialog._state.resolve_done(key, _item(key)) == 2
    assert profile_read("test-user", "niaoniao") == 1


def test_editor_preserves_explicit_targets_and_can_return_to_follow(dialog, monkeypatch):
    """none、显式等于默认和继承不能混淆；非目标字段编辑与主动切换分别处理。"""
    default = "stock:niaoniao"
    overrides.set_target_candidates([default, "stock:other", "none"], default)
    inherited = overrides.add_item("qinghe", {"label": "跟随", "count": 1})
    explicit = overrides.add_item("qinghe", {"label": "显式默认", "count": 1, "target": default})
    none = overrides.add_item("qinghe", {"label": "不入账", "count": 1, "target": "none"})
    dialog._refresh_data()
    for key, expected in ((inherited, ""), (explicit, default), (none, "none")):
        def change_kind(editor, expected=expected):
            assert editor.target_combo.currentData() == expected
            editor.kind_combo.setCurrentIndex(editor.kind_combo.findData("roster"))
            assert editor.target_combo.currentData() == expected
        _edit(dialog, key, monkeypatch, change_kind)
    overrides.set_default_target("stock:other")
    assert _item(inherited).target == "stock:other"
    assert _item(explicit).target == default
    assert _item(none).target == "none"

    def follow(editor):
        editor.target_combo.setCurrentIndex(editor.target_combo.findData(""))
    _edit(dialog, explicit, monkeypatch, follow)
    assert _item(explicit).target == "stock:other"

    def bind(editor):
        editor.target_combo.setCurrentIndex(editor.target_combo.findData(default))
    _edit(dialog, inherited, monkeypatch, bind)
    assert _item(inherited).target == default


def test_new_editor_starts_following_default(dialog, qtbot):
    editor = LingerItemDialog(list(dialog._catalog.regions))
    qtbot.addWidget(editor)
    editor.label_edit.setText("新来源")
    assert editor.target_combo.currentData() == ""
    key = overrides.add_item(editor.region_id(), editor.values())
    overrides.set_default_target("stock:other")
    assert _item(key).target == "stock:other"


@dataclass
class _DropEvent:
    """Qt 的 source() 无公共 setter；只适配事件外壳，生产落点/排序逻辑照常运行。"""
    table: object
    pos: QPointF
    accepted: bool = False

    def source(self):
        return self.table

    def position(self):
        return self.pos

    def acceptProposedAction(self):
        self.accepted = True

    def ignore(self):
        self.accepted = False


def _drop(dialog, source: str, target: str, *, below: bool = False):
    dialog.table.setCurrentCell(_row(dialog, source), COL_ITEM)
    cell = dialog.table.item(_row(dialog, target), COL_ITEM)
    dialog.table.scrollToItem(cell)
    rect = dialog.table.visualItemRect(cell)
    position = rect.center()
    position.setY(rect.bottom() - 2 if below else rect.top() + 2)
    event = _DropEvent(dialog.table, QPointF(position))
    dialog.table.dropEvent(event)
    return event


@pytest.mark.parametrize("filtered", [False, True])
def test_drag_to_region_end_uses_same_region_anchor(dialog, filtered):
    region = dialog._catalog.regions[0]
    if filtered:
        dialog.region_list.setCurrentRow(1)
    source = region.items[0].id
    assert _drop(dialog, source, region.items[-1].id, below=True).accepted
    assert overrides.load_effective_catalog().region(region.id).items[-1].id == source


@pytest.mark.parametrize("below", [False, True])
def test_drop_onto_itself_keeps_order_and_configuration(dialog, below):
    region = dialog._catalog.regions[0]
    before = get_resolver().load_local(overrides.LINGER_FILE)
    order = [item.id for item in region.items]
    assert not _drop(dialog, order[0], order[0], below=below).accepted
    assert [item.id for item in overrides.load_effective_catalog().region(region.id).items] == order
    assert get_resolver().load_local(overrides.LINGER_FILE) == before


def test_drag_normal_and_cross_region(dialog):
    first, second = dialog._catalog.regions[:2]
    a, b = first.items[:2]
    assert _drop(dialog, b.id, a.id).accepted
    assert overrides.load_effective_catalog().region(first.id).items[0].id == b.id
    before = get_resolver().load_local(overrides.LINGER_FILE)
    assert not _drop(dialog, b.id, second.items[-1].id, below=True).accepted
    assert get_resolver().load_local(overrides.LINGER_FILE) == before


def test_move_up_and_down_buttons_reorder_within_region(dialog):
    """上移/下移按钮在所属分组内逐位调整顺序，并在首尾自动禁用。"""
    region = dialog._catalog.regions[0]
    first_id, second_id, third_id = (item.id for item in region.items[:3])
    last_id = region.items[-1].id

    # 选中首条：上移禁用，下移可用
    dialog._select_item(first_id)
    assert not dialog.move_up_button.isEnabled()
    assert dialog.move_down_button.isEnabled()

    # 首条下移一次 → 与第二条互换，且焦点跟随移动后的条目
    dialog.move_down_button.click()
    order_after_down = [
        item.id for item in overrides.load_effective_catalog().region(region.id).items
    ]
    assert order_after_down[:3] == [second_id, first_id, third_id]
    assert dialog._current_ref().item.id == first_id
    assert dialog.move_up_button.isEnabled()
    assert dialog.move_down_button.isEnabled()

    # 再上移一次 → 回到首位，上移重新禁用
    dialog.move_up_button.click()
    order_after_up = [
        item.id for item in overrides.load_effective_catalog().region(region.id).items
    ]
    assert order_after_up[:3] == [first_id, second_id, third_id]
    assert dialog._current_ref().item.id == first_id
    assert not dialog.move_up_button.isEnabled()

    # 选中末尾条：下移禁用，上移可用
    dialog._select_item(last_id)
    assert dialog.move_up_button.isEnabled()
    assert not dialog.move_down_button.isEnabled()

def test_region_progress_excludes_periodic_entries_on_reload_and_refresh(dialog):
    """固定进度的分子分母必须同域；周期分组不显示 0/0，混合分组也不把周期计数混入左栏。"""
    periodic_region = dialog._catalog.region("periodic")
    periodic = next(i for i in periodic_region.items if i.periodic)
    dialog._state.set_done(periodic.id, 1, periodic.count)
    dialog._refresh_region_list()
    periodic_entry = next(
        dialog.region_list.item(i) for i in range(dialog.region_list.count())
        if dialog.region_list.item(i).data(Qt.ItemDataRole.UserRole) == periodic_region.id
    )
    assert periodic_entry.text() == periodic_region.label
    dialog._refresh_region_labels(periodic_region)
    assert periodic_entry.text() == periodic_region.label

    # 往固定地区追加一条周期项，验证混合地区仍只统计固定进度
    extra_id = overrides.add_item("qinghe", {
        "label": "临时周期", "count": 2, "kind": "periodic", "target": "quota:nn_bugan_of_week",
    })
    dialog._refresh_data()
    qinghe = dialog._catalog.region("qinghe")
    fixed = next(i for i in qinghe.items if not i.periodic and not i.named)
    dialog._state.set_done(extra_id, 1, 2)
    dialog._state.set_done(fixed.id, 1, fixed.count)
    official = catalog_from_doc(get_resolver().load_system(overrides.LINGER_FILE), overrides.LINGER_FILE)
    total = official.region("qinghe").fixed_total
    dialog._refresh_region_list()
    entry = next(dialog.region_list.item(i) for i in range(dialog.region_list.count())
                 if dialog.region_list.item(i).data(Qt.ItemDataRole.UserRole) == "qinghe")
    assert entry.text() == f"{qinghe.label}  1/{total}"
    dialog._refresh_region_labels(qinghe)
    assert entry.text() == f"{qinghe.label}  1/{total}"


def test_none_candidate_is_listed_once_in_editor(dialog, qtbot):
    overrides.set_target_candidates(["stock:niaoniao", "none"], "stock:niaoniao")
    assert [value for value, _ in candidate_targets()].count("none") == 1
    editor = LingerItemDialog(list(dialog._catalog.regions))
    qtbot.addWidget(editor)
    assert [editor.target_combo.itemData(i) for i in range(editor.target_combo.count())].count("none") == 1


def test_sync_model_dialog_rejects_unchecked_default_and_realigns_on_uncheck(dialog, qtbot):
    from lvjiang.apps.yysls.ui.linger.sync_model_dialog import LingerSyncModelDialog

    overrides.set_target_candidates(["stock:niaoniao"], "stock:niaoniao")
    sync_dlg = LingerSyncModelDialog(dialog)
    qtbot.addWidget(sync_dlg)
    sync_dlg.show()

    # 1) 勾 A 后取消 A：设为默认必须禁用且默认值保持不变
    other_box = sync_dlg._checkboxes["stock:other"]
    other_box.setChecked(True)
    assert sync_dlg.use_default_button.isEnabled()
    other_box.setChecked(False)
    assert not sync_dlg.use_default_button.isEnabled()
    sync_dlg._set_default_from_selection()
    assert overrides.read_default_target() == "stock:niaoniao"

    # 2) 勾 A 并存为候选后取消当前默认项：默认自动切到剩余已勾选项且文本框同步刷新
    other_box.setChecked(True)
    sync_dlg._checkboxes["stock:niaoniao"].setChecked(False)
    assert overrides.read_default_target() == "stock:other"
    assert sync_dlg.default_edit.text() == "stock:other"


def test_roster_slot_check_preserves_default_names_and_custom_override(dialog):
    """勾选逐位子项时不能把所有默认位名刷空；用户手动覆盖名在重展开后也应保留。"""
    region = dialog._catalog.region("qinghe")
    roster = next(i for i in region.items if i.named and i.names)
    dialog._expanded.add(roster.id)
    dialog._fill_table()

    slot_rows = sorted(
        (ref.slot, row) for row, ref in dialog._rows.items()
        if ref.item.id == roster.id and ref.slot is not None
    )
    assert len(slot_rows) == roster.count
    assert [dialog.table.item(r, COL_ITEM).text() for _, r in slot_rows] == list(roster.names)

    # 勾选第 1 位：全部子项的默认名必须保持原样
    first_row = slot_rows[0][1]
    dialog.table.item(first_row, COL_DONE).setCheckState(Qt.CheckState.Checked)
    assert [dialog.table.item(r, COL_ITEM).text() for _, r in slot_rows] == list(roster.names)

    # 手动改第 2 位名字：局部刷新与整表重建后都应显示覆盖名
    second_row = slot_rows[1][1]
    dialog.table.item(second_row, COL_ITEM).setText("自定义对手")
    assert dialog.table.item(second_row, COL_ITEM).text() == "自定义对手"
    dialog._fill_table()
    rebuilt_second = next(
        row for row, ref in dialog._rows.items()
        if ref.item.id == roster.id and ref.slot == 1
    )
    assert dialog.table.item(rebuilt_second, COL_ITEM).text() == "自定义对手"
