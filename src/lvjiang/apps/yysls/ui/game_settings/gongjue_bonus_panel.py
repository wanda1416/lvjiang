"""弓玦加成编辑器（隶属「装备配置」面板）

维护 equipment.yaml 中的 ``gongjue_bonuses``（基础弓玦：会意 / 精准 / 会心 的
等级或区间实测加成百分比）。双属性套装拂沙（精准+会心）、照霜（会心+会意）
按对应基础弓玦各取一半（满值 1/4）自动派生，无需重复维护。
"""

from __future__ import annotations

from collections.abc import Callable

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from lvjiang.ui.widgets.button_styles import apply_button_style
from lvjiang.ui.widgets.combo_box import AutoWidthComboBox

from .....i18n import tr
from ...core.combat.combat_attrs import GONGJUE_BASE_TYPES
from .level_combo import LevelCombo

_KIND_TO_AFFIX = {
    "会意": "会意率",
    "会心": "会心率",
    "精准": "精准率",
}


def _parse_level_range(key: object) -> tuple[int, int] | None:
    parts = str(key).split("-", 1)
    try:
        low = int(parts[0])
        high = int(parts[-1])
    except ValueError:
        return None
    if low <= 0 or high < low:
        return None
    return low, high


def _default_half_cap(data: dict, kind: str, low: int, high: int) -> float | None:
    """按 affix_caps 计算对应等级（或区间）的默认满值一半参考值。"""
    affix_name = _KIND_TO_AFFIX.get(kind)
    if not affix_name:
        return None
    entry = (data.get("affix_caps") or {}).get(affix_name)
    if not isinstance(entry, dict):
        return None
    caps: dict[int, float] = {}
    for k, v in entry.items():
        if str(k).startswith("_") or not isinstance(v, dict) or "cap" not in v:
            continue
        try:
            caps[int(k)] = float(v["cap"])
        except (TypeError, ValueError):
            continue
    if not caps:
        return None

    def _for_level(level: int) -> float | None:
        if level in caps:
            return caps[level] / 2.0
        levels = sorted(caps)
        lower = max((lv for lv in levels if lv < level), default=None)
        upper = min((lv for lv in levels if lv > level), default=None)
        if lower is None or upper is None:
            return None
        return (caps[lower] + caps[upper]) / 4.0

    if low == high:
        return _for_level(low)
    mid_val = _for_level((low + high) // 2)
    return mid_val


class GongjueBonusEditor(QWidget):
    """弓玦实测加成表格编辑器。"""

    def __init__(
        self,
        data: dict,
        *,
        on_changed: Callable[[], None] | None = None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self._data = data
        self._on_changed = on_changed
        self._loading = False
        self._init_ui()
        self.refresh_from_data()

    def _init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)

        hint = QLabel(tr(
            "配置基础弓玦（会意 / 精准 / 会心）的等级实测加成（%）；"
            "未配置等级自动按对应词条满值一半回退（跨档取相邻两档中点）。\n"
            "双属性套装 拂沙（精准+会心）、照霜（会心+会意）自动按对应基础弓玦各取一半（满值 1/4）。"
        ))
        hint.setStyleSheet("color: palette(mid);")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self._table = QTableWidget(0, 5)
        self._table.setHorizontalHeaderLabels([
            tr("弓玦类型"),
            tr("起始等级"),
            tr("截止等级"),
            tr("加成 (%)"),
            tr("默认参考 (满值/2)"),
        ])
        v_header = self._table.verticalHeader()
        if v_header is not None:
            v_header.setVisible(False)
        header = self._table.horizontalHeader()
        if header is not None:
            for col in range(5):
                header.setSectionResizeMode(col, QHeaderView.ResizeMode.Stretch)
        self._table.setMinimumHeight(180)
        layout.addWidget(self._table, 1)

        self._status_label = QLabel("")
        self._status_label.setStyleSheet("color: #DC2626;")
        self._status_label.setWordWrap(True)
        self._status_label.setVisible(False)
        layout.addWidget(self._status_label)

        btn_layout = QHBoxLayout()
        self._btn_fill_level = QPushButton(tr("按满值一半补齐等级"))
        self._btn_fill_level.clicked.connect(self._on_fill_level)
        apply_button_style(self._btn_fill_level, variant="neutral")
        btn_layout.addWidget(self._btn_fill_level)
        btn_layout.addStretch()

        self._btn_add = QPushButton(tr("添加"))
        self._btn_add.clicked.connect(self._on_add_row)
        apply_button_style(self._btn_add)
        btn_layout.addWidget(self._btn_add)

        self._btn_del = QPushButton(tr("删除"))
        self._btn_del.clicked.connect(self._on_del_row)
        apply_button_style(self._btn_del, variant="danger")
        btn_layout.addWidget(self._btn_del)
        layout.addLayout(btn_layout)

    def set_data(self, data: dict) -> None:
        """重新绑定共享配置字典并刷新表格。"""
        self._data = data
        self.refresh_from_data()

    def refresh_from_data(self) -> None:
        """从共享配置字典重建表格。"""
        self._loading = True
        self._table.setRowCount(0)
        raw = self._data.get("gongjue_bonuses") or {}
        rows: list[tuple[str, int, int, float]] = []
        if isinstance(raw, dict):
            order = {kind: idx for idx, kind in enumerate(GONGJUE_BASE_TYPES)}
            for kind, levels in sorted(
                raw.items(),
                key=lambda item: (order.get(str(item[0]), 99), str(item[0])),
            ):
                if not isinstance(levels, dict):
                    continue
                parsed_entries: list[tuple[int, int, float]] = []
                for key, value in levels.items():
                    bounds = _parse_level_range(key)
                    if bounds is None:
                        continue
                    try:
                        bonus = float(value)
                    except (TypeError, ValueError):
                        continue
                    parsed_entries.append((bounds[0], bounds[1], bonus))
                for low, high, bonus in sorted(
                    parsed_entries, key=lambda item: (item[0], item[1]), reverse=True
                ):
                    rows.append((str(kind), low, high, bonus))

        for kind, low, high, bonus in rows:
            self._append_row(kind, low, high, bonus)

        self._loading = False
        self._update_status()

    def _append_row(self, kind: str, low: int, high: int, bonus: float) -> int:
        row = self._table.rowCount()
        self._table.insertRow(row)

        combo = AutoWidthComboBox()
        for item in GONGJUE_BASE_TYPES:
            combo.addItem(item, item)
        idx = combo.findData(kind)
        if idx < 0:
            combo.addItem(kind, kind)
            idx = combo.count() - 1
        combo.setCurrentIndex(idx)
        combo.currentIndexChanged.connect(lambda _v: self._on_row_edited())
        self._table.setCellWidget(row, 0, combo)

        low_sb = QSpinBox()
        low_sb.setRange(1, 999)
        low_sb.setKeyboardTracking(False)
        low_sb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        low_sb.setValue(low)
        low_sb.valueChanged.connect(lambda _v: self._on_row_edited())
        self._table.setCellWidget(row, 1, low_sb)

        high_sb = QSpinBox()
        high_sb.setRange(1, 999)
        high_sb.setKeyboardTracking(False)
        high_sb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        high_sb.setValue(high)
        high_sb.valueChanged.connect(lambda _v: self._on_row_edited())
        self._table.setCellWidget(row, 2, high_sb)

        bonus_sb = QDoubleSpinBox()
        bonus_sb.setRange(0.0, 100.0)
        bonus_sb.setDecimals(2)
        bonus_sb.setSingleStep(0.05)
        bonus_sb.setKeyboardTracking(False)
        bonus_sb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        bonus_sb.setValue(bonus)
        bonus_sb.valueChanged.connect(lambda _v: self._on_row_edited())
        self._table.setCellWidget(row, 3, bonus_sb)

        ref_item = QTableWidgetItem("")
        ref_item.setFlags(ref_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        ref_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self._table.setItem(row, 4, ref_item)
        self._refresh_reference_cell(row)
        return row

    def _row_values(self, row: int) -> tuple[str, int, int, float] | None:
        combo = self._table.cellWidget(row, 0)
        low_sb = self._table.cellWidget(row, 1)
        high_sb = self._table.cellWidget(row, 2)
        bonus_sb = self._table.cellWidget(row, 3)
        if not (
            isinstance(combo, AutoWidthComboBox)
            and isinstance(low_sb, QSpinBox)
            and isinstance(high_sb, QSpinBox)
            and isinstance(bonus_sb, QDoubleSpinBox)
        ):
            return None
        kind = str(combo.currentData() or combo.currentText()).strip()
        return kind, low_sb.value(), high_sb.value(), round(bonus_sb.value(), 4)

    def _refresh_reference_cell(self, row: int) -> None:
        values = self._row_values(row)
        item = self._table.item(row, 4)
        if values is None or item is None:
            return
        kind, low, high, _bonus = values
        if low > high:
            item.setText("—")
            return
        ref = _default_half_cap(self._data, kind, low, high)
        item.setText(f"{ref:.2f}%" if ref is not None else "—")

    def validate(self) -> str | None:
        """校验当前表格中的区间合法性与重叠情况。"""
        seen: dict[str, list[tuple[int, int, int]]] = {}
        for row in range(self._table.rowCount()):
            values = self._row_values(row)
            if values is None:
                continue
            kind, low, high, _bonus = values
            if low > high:
                return tr("弓玦配置第 {row} 行起始等级（{low}）大于截止等级（{high}）").format(
                    row=row + 1, low=low, high=high,
                )
            for prev_low, prev_high, prev_row in seen.get(kind, []):
                if not (high < prev_low or low > prev_high):
                    return tr(
                        "弓玦「{kind}」第 {r1} 行与第 {r2} 行等级区间重叠"
                    ).format(kind=kind, r1=prev_row + 1, r2=row + 1)
            seen.setdefault(kind, []).append((low, high, row))
        return None

    def _update_status(self) -> str | None:
        error = self.validate()
        self._status_label.setText(error or "")
        self._status_label.setVisible(bool(error))
        return error

    def _sync_to_data(self) -> None:
        if self._update_status() is not None:
            return
        result: dict[str, dict[int | str, float]] = {}
        entries_by_kind: dict[str, list[tuple[int, int, float]]] = {}
        for row in range(self._table.rowCount()):
            values = self._row_values(row)
            if values is None:
                continue
            kind, low, high, bonus = values
            entries_by_kind.setdefault(kind, []).append((low, high, bonus))

        order = {kind: idx for idx, kind in enumerate(GONGJUE_BASE_TYPES)}
        for kind in sorted(entries_by_kind, key=lambda k: (order.get(k, 99), k)):
            level_map: dict[int | str, float] = {}
            for low, high, bonus in sorted(
                entries_by_kind[kind], key=lambda item: (item[0], item[1])
            ):
                key: int | str = low if low == high else f"{low}-{high}"
                level_map[key] = round(bonus, 4)
            if level_map:
                result[kind] = level_map
        self._data["gongjue_bonuses"] = result
        if self._on_changed is not None:
            self._on_changed()

    def _on_row_edited(self) -> None:
        if self._loading:
            return
        for row in range(self._table.rowCount()):
            self._refresh_reference_cell(row)
        self._sync_to_data()

    def _latest_known_level(self) -> int:
        level_cfgs = self._data.get("level_configs") or []
        levels = [
            int(item["level"]) for item in level_cfgs
            if isinstance(item, dict) and item.get("level")
        ]
        return max(levels) if levels else 120

    def _on_add_row(self) -> None:
        level = self._latest_known_level()
        default_bonus = _default_half_cap(self._data, "会意", level, level) or 0.0
        self._loading = True
        row = self._append_row("会意", level, level, round(default_bonus, 2))
        self._loading = False
        self._table.selectRow(row)
        self._sync_to_data()

    def _on_del_row(self) -> None:
        row = self._table.currentRow()
        if row < 0:
            QMessageBox.information(self, tr("提示"), tr("请先选择要删除的弓玦记录"))
            return
        self._table.removeRow(row)
        self._sync_to_data()

    def _on_fill_level(self) -> None:
        dialog = QDialog(self)
        dialog.setWindowTitle(tr("按满值一半补齐等级"))
        vbox = QVBoxLayout(dialog)
        vbox.addWidget(QLabel(tr("选择要按对应词条满值一半补齐的弓玦等级：")))
        combo = LevelCombo(allow_empty=False, parent=dialog)
        latest = self._latest_known_level()
        combo.set_level(latest)
        vbox.addWidget(combo)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        vbox.addWidget(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        level = combo.get_level()
        if level is None:
            return

        existing_kinds: set[str] = set()
        for row in range(self._table.rowCount()):
            values = self._row_values(row)
            if values is None:
                continue
            kind, low, high, _bonus = values
            if low <= level <= high:
                existing_kinds.add(kind)

        added = 0
        self._loading = True
        for kind in GONGJUE_BASE_TYPES:
            if kind in existing_kinds:
                continue
            ref = _default_half_cap(self._data, kind, level, level)
            if ref is None:
                continue
            self._append_row(kind, level, level, round(ref, 2))
            added += 1
        self._loading = False

        if added == 0:
            QMessageBox.information(
                self,
                tr("提示"),
                tr("{level} 级基础弓玦均已有配置，或词条上限尚未录入。").format(level=level),
            )
            return
        self._sync_to_data()
