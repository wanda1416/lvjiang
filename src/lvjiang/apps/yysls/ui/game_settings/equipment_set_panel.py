"""装备配置中的套装定义表。

数据仍使用 ``equipment_sets.left/right`` 的稳定 key；界面分别称为
“攻具套装”和“防具套装”。防具页的“关联套装”
是 ``left.recommended_right`` 的反向编辑视图，不另存一份平行关系。

新增套装时由用户同时录入稳定 ``key`` 与展示名称：``key`` 是配装方案、
装备记录和跨语言协议引用的唯一身份（须以小写字母开头，仅含小写字母、数字和下划线），
入表后只读，不可再改；名称用于界面展示与 OCR 匹配。
"""

from __future__ import annotations

import re
from collections.abc import Callable

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from lvjiang.ui.widgets.button_styles import apply_button_style

from .....i18n import tr

_COL_KEY = 0
_COL_NAME = 1
_COL_SCHOOL = 2
_COL_EXTRA = 3

_SET_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*$")


class _AddEquipmentSetDialog(QDialog):
    """新增套装弹窗：同时录入稳定 key 与展示名称并做内联校验。"""

    def __init__(
        self,
        raw: dict,
        side: str,
        side_label: str,
        parent=None,
    ):
        super().__init__(parent)
        self._raw = raw
        self._side = side
        self.setWindowTitle(tr("添加{side}套装").format(side=side_label))
        self.setMinimumWidth(360)

        layout = QVBoxLayout(self)
        form = QFormLayout()
        self._key_edit = QLineEdit()
        self._key_edit.setPlaceholderText(tr("例如 liuhuo / mingyun"))
        form.addRow(tr("套装 Key"), self._key_edit)

        self._name_edit = QLineEdit()
        self._name_edit.setPlaceholderText(tr("例如 流火 / 瞑云"))
        form.addRow(tr("套装名称"), self._name_edit)
        layout.addLayout(form)

        self._error_label = QLabel("")
        self._error_label.setStyleSheet("color: #DC2626;")
        self._error_label.setWordWrap(True)
        self._error_label.setVisible(False)
        layout.addWidget(self._error_label)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        ok_btn = buttons.button(QDialogButtonBox.StandardButton.Ok)
        cancel_btn = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        if ok_btn is not None:
            ok_btn.setText(tr("确定"))
        if cancel_btn is not None:
            cancel_btn.setText(tr("取消"))
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._key_edit.textChanged.connect(self._clear_error)
        self._name_edit.textChanged.connect(self._clear_error)

    def _clear_error(self) -> None:
        if self._error_label.isVisible():
            self._error_label.clear()
            self._error_label.setVisible(False)

    def values(self) -> tuple[str, str]:
        """返回去除首尾空白后的 ``(key, name)``。"""
        return self._key_edit.text().strip(), self._name_edit.text().strip()

    def validate_inputs(self) -> str | None:
        """校验当前输入的 key 与名称；合法返回 None，否则返回错误文案。"""
        key, name = self.values()
        err = EquipmentSetEditor.validate_new_set(
            self._raw, self._side, key, name
        )
        self._error_label.setText(err or "")
        self._error_label.setVisible(bool(err))
        return err

    def _on_accept(self) -> None:
        if self.validate_inputs() is None:
            self.accept()


class EquipmentSetEditor(QFrame):
    """嵌入装备配置“攻具/防具”页的套装表。"""

    def __init__(
        self,
        parent=None,
        *,
        data: dict,
        on_changed: Callable[[], None] | None = None,
    ):
        super().__init__(parent)
        self._data = data
        self._on_changed = on_changed
        self._series = "output"
        self._loading = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 4, 8, 4)
        header = QHBoxLayout()
        self._title = QLabel()
        self._title.setStyleSheet("font-weight: 600;")
        header.addWidget(self._title)
        header.addStretch()
        self._btn_add = QPushButton(tr("添加套装"))
        self._btn_add.clicked.connect(self._on_add)
        apply_button_style(self._btn_add)
        header.addWidget(self._btn_add)
        self._btn_delete = QPushButton(tr("删除套装"))
        self._btn_delete.clicked.connect(self._on_delete)
        apply_button_style(self._btn_delete, variant="danger")
        header.addWidget(self._btn_delete)
        layout.addLayout(header)

        self._table = QTableWidget()
        vertical_header = self._table.verticalHeader()
        horizontal_header = self._table.horizontalHeader()
        assert vertical_header is not None
        assert horizontal_header is not None
        vertical_header.setVisible(False)
        self._table.setAlternatingRowColors(True)
        self._table.setSelectionBehavior(
            QTableWidget.SelectionBehavior.SelectRows)
        horizontal_header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self._table.itemChanged.connect(self._save)
        layout.addWidget(self._table)

        self.set_series("output")

    def set_series(self, series: str) -> None:
        """切换攻具/防具视图并从共享数据重新加载。"""
        if series not in {"output", "armor"}:
            self.setVisible(False)
            return
        self._series = series
        if self.parentWidget() is not None:
            self.setVisible(True)
        if series == "output":
            self._title.setText(tr("攻具套装定义"))
            headers = [
                tr("套装 Key"), tr("套装名称"), tr("推荐流派"), tr("基础属性"),
            ]
        else:
            self._title.setText(tr("防具套装定义"))
            headers = [
                tr("套装 Key"), tr("套装名称"), tr("推荐流派"), tr("关联套装"),
            ]
        self._loading = True
        self._table.clear()
        self._table.setColumnCount(4)
        self._table.setHorizontalHeaderLabels(headers)
        self._reload_rows()
        self._loading = False

    def _reload_rows(self) -> None:
        raw = self._data.get("equipment_sets") or {}
        left = raw.get("left") or {}
        right = raw.get("right") or {}
        entries = left if self._series == "output" else right
        self._table.setRowCount(len(entries))

        if self._series == "output":
            for row, (key, entry) in enumerate(entries.items()):
                self._set_row(row, key, (
                    str(entry.get("name") or ""),
                    str(entry.get("recommended_school") or ""),
                    str(entry.get("two_piece_affix") or ""),
                ))
            return

        left_for_right = {
            str(entry.get("recommended_right") or ""): (key, entry)
            for key, entry in left.items()
            if isinstance(entry, dict) and entry.get("recommended_right")
        }
        for row, (key, entry) in enumerate(entries.items()):
            left_key, linked = left_for_right.get(key, ("", {}))
            linked_name = str((left.get(left_key) or {}).get("name") or "")
            self._set_row(row, key, (
                str(entry.get("name") or ""),
                str(linked.get("recommended_school") or ""),
                linked_name,
            ))

    def _reload(self) -> None:
        """按当前页重建行；期间阻断 itemChanged，避免刷新触发保存。"""
        self._loading = True
        try:
            self._table.setRowCount(0)
            self._reload_rows()
        finally:
            self._loading = False

    @staticmethod
    def validate_new_set(raw: dict, side: str, key: str, name: str) -> str | None:
        """校验新增套装的稳定 key 与展示名称。"""
        clean_key = (key or "").strip()
        clean_name = (name or "").strip()
        if not clean_key:
            return tr("套装 Key 不能为空。")
        if not _SET_KEY_RE.match(clean_key):
            return tr("套装 Key 须以小写字母开头，仅含小写字母、数字和下划线。")
        used_keys = {
            str(k)
            for s in ("left", "right")
            for k in (raw.get(s) or {})
        }
        if clean_key in used_keys:
            return tr("套装 Key「{key}」已被占用。").format(key=clean_key)
        if not clean_name:
            return tr("套装名称不能为空。")
        entries = raw.get(side) or {}
        if any(
            str(entry.get("name") or "").strip() == clean_name
            for entry in entries.values()
            if isinstance(entry, dict)
        ):
            return tr("「{name}」套装已存在。").format(name=clean_name)
        return None

    def add_set(self, key: str, name: str) -> str | None:
        """校验并添加一条套装定义；成功返回 None，失败返回错误文案。"""
        if self._series not in {"output", "armor"}:
            return tr("当前页不支持添加套装。")
        side = "left" if self._series == "output" else "right"
        clean_key = (key or "").strip()
        clean_name = (name or "").strip()
        raw = self._data.setdefault("equipment_sets", {})
        err = self.validate_new_set(raw, side, clean_key, clean_name)
        if err is not None:
            return err
        entries = raw.setdefault(side, {})
        entries[clean_key] = {"name": clean_name}
        self._reload()
        for row in range(self._table.rowCount()):
            item = self._table.item(row, _COL_KEY)
            if item is not None and item.text() == clean_key:
                self._table.setCurrentCell(row, _COL_NAME)
                break
        if self._on_changed is not None:
            self._on_changed()
        return None

    def _prompt_new_set(self, side_label: str) -> tuple[str, str] | None:
        """弹出新增套装对话框，返回 ``(key, name)`` 或 None。"""
        if self._series not in {"output", "armor"}:
            return None
        side = "left" if self._series == "output" else "right"
        raw = self._data.get("equipment_sets") or {}
        dlg = _AddEquipmentSetDialog(raw, side, side_label, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None
        return dlg.values()

    def _on_add(self) -> None:
        """新增一条套装定义：弹窗同时录入稳定 key 与展示名称。"""
        if self._series not in {"output", "armor"}:
            return
        side = "left" if self._series == "output" else "right"
        side_label = tr("攻具") if side == "left" else tr("防具")
        result = self._prompt_new_set(side_label)
        if result is None:
            return
        key, name = result
        err = self.add_set(key, name)
        if err is not None:
            QMessageBox.warning(self, tr("无法添加"), err)

    def _on_delete(self) -> None:
        """删除选中的套装定义，被引用时先列出引用者并二次确认。"""
        if self._series not in {"output", "armor"}:
            return
        row = self._table.currentRow()
        key_item = self._table.item(row, _COL_KEY) if row >= 0 else None
        name_item = self._table.item(row, _COL_NAME) if row >= 0 else None
        key = str(
            (key_item.data(Qt.ItemDataRole.UserRole) if key_item else "")
            or (key_item.text().strip() if key_item else "")
        )
        if key_item is None or not key:
            QMessageBox.information(
                self, tr("无法删除"), tr("先在表格里选中要删除的套装。"))
            return
        name = (name_item.text().strip() if name_item else "") or key
        side = "left" if self._series == "output" else "right"
        raw = self._data.get("equipment_sets") or {}
        references = self._references(raw, side, key)
        detail = ""
        if references:
            detail = tr("\n\n同一份配置里有引用，删除后会显示为未知套装：\n{items}").format(
                items="\n".join(f"· {item}" for item in references))
        answer = QMessageBox.question(
            self, tr("删除套装"),
            tr("删除套装「{name}」？\n\n"
               "备战方案和装备记录里引用它的部位，删除后会按未知套装处理，"
               "不会自动清空。{detail}").format(name=name, detail=detail),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return
        entries = dict(raw.get(side) or {})
        entries.pop(key, None)
        raw[side] = entries
        if side == "right":
            # 关联关系存在攻具一侧，删掉防具套装时要顺手解开，避免悬空引用。
            for entry in (raw.get("left") or {}).values():
                if isinstance(entry, dict) and entry.get("recommended_right") == key:
                    entry["recommended_right"] = ""
        self._data["equipment_sets"] = raw
        self._reload()
        if self._on_changed is not None:
            self._on_changed()

    @staticmethod
    def _references(raw: dict, side: str, key: str) -> list[str]:
        """列出同一份配置里引用该套装的条目（跨文件的方案与记录在确认文案里统一提示）。"""
        if side != "right":
            return []
        return [
            tr("攻具套装「{name}」把它登记为关联防具").format(
                name=str(entry.get("name") or left_key))
            for left_key, entry in (raw.get("left") or {}).items()
            if isinstance(entry, dict) and entry.get("recommended_right") == key
        ]

    def _set_row(self, row: int, key: str, values: tuple[str, str, str]) -> None:
        key_item = QTableWidgetItem(key)
        key_item.setData(Qt.ItemDataRole.UserRole, key)
        key_item.setFlags(key_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        self._table.setItem(row, _COL_KEY, key_item)
        for offset, value in enumerate(values, start=1):
            self._table.setItem(row, offset, QTableWidgetItem(value))

    def _save(self, _item: QTableWidgetItem | None = None) -> None:
        if self._loading:
            return
        if self._series == "output":
            self._save_output()
        else:
            self._save_armor()
        if self._on_changed is not None:
            self._on_changed()

    def _save_output(self) -> None:
        raw = self._data.setdefault("equipment_sets", {})
        old_left = raw.get("left") or {}
        new_left: dict[str, dict] = {}
        for row in range(self._table.rowCount()):
            key_item = self._table.item(row, _COL_KEY)
            name_item = self._table.item(row, _COL_NAME)
            if key_item is None or name_item is None:
                continue
            key = str(
                key_item.data(Qt.ItemDataRole.UserRole)
                or key_item.text().strip()
            )
            name = name_item.text().strip()
            if not key or not name:
                continue
            school_item = self._table.item(row, _COL_SCHOOL)
            affix_item = self._table.item(row, _COL_EXTRA)
            new_left[key] = {
                **(old_left.get(key) or {}),
                "name": name,
                "recommended_school": (
                    school_item.text().strip() if school_item else ""),
                "two_piece_affix": (
                    affix_item.text().strip() if affix_item else ""),
            }
        raw["left"] = new_left

    def _save_armor(self) -> None:
        raw = self._data.setdefault("equipment_sets", {})
        left = raw.get("left") or {}
        old_right = raw.get("right") or {}
        left_by_name = {
            str(entry.get("name") or "").strip(): key
            for key, entry in left.items()
            if isinstance(entry, dict) and str(entry.get("name") or "").strip()
        }
        new_right: dict[str, dict] = {}
        relations: list[tuple[str, str, str]] = []
        for row in range(self._table.rowCount()):
            key_item = self._table.item(row, _COL_KEY)
            name_item = self._table.item(row, _COL_NAME)
            if key_item is None or name_item is None:
                continue
            key = str(
                key_item.data(Qt.ItemDataRole.UserRole)
                or key_item.text().strip()
            )
            name = name_item.text().strip()
            if not key or not name:
                continue
            school_item = self._table.item(row, _COL_SCHOOL)
            linked_item = self._table.item(row, _COL_EXTRA)
            linked_name = linked_item.text().strip() if linked_item else ""
            linked_key = str(left_by_name.get(linked_name) or "")
            new_right[key] = {**(old_right.get(key) or {}), "name": name}
            # 未知名称可能是正在编辑的中间态，不因此清空旧关系。
            if linked_key:
                relations.append((key, linked_key, (
                    school_item.text().strip() if school_item else "")))

        new_left = {
            key: dict(entry) for key, entry in left.items()
            if isinstance(entry, dict)
        }
        for right_key, linked_key, school in relations:
            for key, entry in new_left.items():
                if key != linked_key and entry.get("recommended_right") == right_key:
                    entry["recommended_right"] = ""
            linked = new_left.get(linked_key)
            if linked is not None:
                linked["recommended_right"] = right_key
                linked["recommended_school"] = school
        raw["left"] = new_left
        raw["right"] = new_right
