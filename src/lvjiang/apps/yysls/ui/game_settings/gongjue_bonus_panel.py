"""弓玦套装编辑器（隶属「装备配置」面板）

只维护 equipment.yaml 中的 ``gongjue_sets``（套装名称、扫描关键词与词条满值比例），
不登记任何等级数值；各等级实际加成统一按词条满值乘比例计算（中间等级取相邻两档均值）。
"""

from __future__ import annotations

from collections.abc import Callable

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QCheckBox,
    QDoubleSpinBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from lvjiang.ui.widgets.button_styles import apply_button_style
from lvjiang.ui.widgets.combo_box import AutoWidthComboBox

from .....i18n import tr
from ...core.combat.combat_attrs import DEFAULT_GONGJUE_SETS, GONGJUE_AFFIX_TO_FIELD
from .level_combo import LevelCombo

_GONGJUE_AFFIX_OPTIONS: tuple[str, ...] = tuple(GONGJUE_AFFIX_TO_FIELD.keys())


def _affix_cap_at(data: dict, affix: str, level: int) -> float | None:
    """按 affix_caps 计算给定等级的词条满值（中间等级取相邻两档均值）。"""
    entry = (data.get("affix_caps") or {}).get(affix)
    if not isinstance(entry, dict):
        return None
    caps: dict[int, float] = {}
    for key, val in entry.items():
        if str(key).startswith("_") or not isinstance(val, dict) or "cap" not in val:
            continue
        try:
            caps[int(key)] = float(val["cap"])
        except (TypeError, ValueError):
            continue
    if not caps:
        return None
    if level in caps:
        return caps[level]
    levels = sorted(caps)
    lower = max((lv for lv in levels if lv < level), default=None)
    upper = min((lv for lv in levels if lv > level), default=None)
    if lower is None or upper is None:
        return None
    return (caps[lower] + caps[upper]) / 2.0


class _EffectsCell(QWidget):
    """弓玦套装效果单元格：支持 1~2 条「词条 × 满值比例」配置。"""

    def __init__(self, effects: dict[str, float], on_change: Callable[[], None], parent=None):
        super().__init__(parent)
        self._on_change = on_change
        self._loading = True

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 3, 4, 3)
        layout.setSpacing(3)

        items = list(effects.items()) or [("会意率", 0.5)]
        first_affix, first_ratio = items[0]
        has_second = len(items) >= 2
        second_affix, second_ratio = items[1] if has_second else ("会心率", 0.25)

        row1 = QHBoxLayout()
        row1.setContentsMargins(0, 0, 0, 0)
        row1.setSpacing(4)
        self._affix1 = self._make_affix_combo(first_affix)
        self._ratio1 = self._make_ratio_spin(first_ratio)
        self._dual_check = QCheckBox(tr("双属性"))
        self._dual_check.setChecked(has_second)
        self._dual_check.toggled.connect(self._on_dual_toggled)
        row1.addWidget(self._affix1, 1)
        row1.addWidget(QLabel("×"))
        row1.addWidget(self._ratio1)
        row1.addWidget(self._dual_check)
        layout.addLayout(row1)

        self._row2_widget = QWidget(self)
        row2 = QHBoxLayout(self._row2_widget)
        row2.setContentsMargins(0, 0, 0, 0)
        row2.setSpacing(4)
        self._affix2 = self._make_affix_combo(second_affix)
        self._ratio2 = self._make_ratio_spin(second_ratio)
        row2.addWidget(self._affix2, 1)
        row2.addWidget(QLabel("×"))
        row2.addWidget(self._ratio2)
        self._row2_widget.setVisible(has_second)
        layout.addWidget(self._row2_widget)

        self._loading = False

    def _make_affix_combo(self, current: str) -> AutoWidthComboBox:
        combo = AutoWidthComboBox()
        for name in _GONGJUE_AFFIX_OPTIONS:
            combo.addItem(name, name)
        idx = combo.findData(current)
        if idx < 0:
            combo.addItem(current, current)
            idx = combo.count() - 1
        combo.setCurrentIndex(idx)
        combo.currentIndexChanged.connect(lambda _v: self._notify())
        return combo

    def _make_ratio_spin(self, value: float) -> QDoubleSpinBox:
        sb = QDoubleSpinBox()
        sb.setRange(0.05, 2.0)
        sb.setDecimals(2)
        sb.setSingleStep(0.05)
        sb.setKeyboardTracking(False)
        sb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        sb.setToolTip(tr("对应等级词条满值的倍率（如 0.50 = 一半，0.25 = 四分之一）"))
        sb.setValue(value)
        sb.valueChanged.connect(lambda _v: self._notify())
        return sb

    def _on_dual_toggled(self, checked: bool) -> None:
        self._row2_widget.setVisible(checked)
        if not self._loading:
            if checked and self._ratio1.value() == 0.5:
                self._ratio1.blockSignals(True)
                self._ratio1.setValue(0.25)
                self._ratio1.blockSignals(False)
                self._ratio2.blockSignals(True)
                self._ratio2.setValue(0.25)
                self._ratio2.blockSignals(False)
            elif not checked and self._ratio1.value() == 0.25:
                self._ratio1.blockSignals(True)
                self._ratio1.setValue(0.5)
                self._ratio1.blockSignals(False)
            self._notify()

    def _notify(self) -> None:
        if not self._loading:
            self._on_change()

    def effect_pairs(self) -> list[tuple[str, float]]:
        pairs = [
            (str(self._affix1.currentData() or self._affix1.currentText()),
             round(self._ratio1.value(), 4)),
        ]
        if self._dual_check.isChecked():
            pairs.append((
                str(self._affix2.currentData() or self._affix2.currentText()),
                round(self._ratio2.value(), 4),
            ))
        return pairs


class GongjueBonusEditor(QWidget):
    """弓玦套装配置编辑器（只维护套装与满值比例，等级数值按词条上限自动计算）。"""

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

        top_bar = QHBoxLayout()
        hint = QLabel(tr(
            "只维护弓玦套装名称、扫描关键词与满值倍率；"
            "各等级加成按词条满值自动计算，中间等级取相邻两档均值，无需逐级登记。"
        ))
        hint.setStyleSheet("color: palette(mid);")
        hint.setWordWrap(True)
        top_bar.addWidget(hint, 1)

        top_bar.addWidget(QLabel(tr("预览等级")))
        self._preview_level = LevelCombo(allow_empty=False, parent=self)
        self._preview_level.currentIndexChanged.connect(
            lambda _v: self._refresh_all_previews()
        )
        top_bar.addWidget(self._preview_level)
        layout.addLayout(top_bar)

        self._table = QTableWidget(0, 4)
        self._table.setHorizontalHeaderLabels([
            tr("套装名称"),
            tr("扫描关键词（逗号分隔）"),
            tr("属性效果（词条 × 满值倍率）"),
            tr("当前预览等级加成"),
        ])
        v_header = self._table.verticalHeader()
        if v_header is not None:
            v_header.setVisible(False)
        header = self._table.horizontalHeader()
        if header is not None:
            header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
            header.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
            header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
            header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self._table.setColumnWidth(1, 150)
        self._table.setMinimumHeight(220)
        layout.addWidget(self._table, 1)

        self._status_label = QLabel("")
        self._status_label.setStyleSheet("color: #DC2626;")
        self._status_label.setWordWrap(True)
        self._status_label.setVisible(False)
        layout.addWidget(self._status_label)

        btn_layout = QHBoxLayout()
        btn_layout.addStretch()
        self._btn_add = QPushButton(tr("添加套装"))
        self._btn_add.clicked.connect(self._on_add_row)
        apply_button_style(self._btn_add)
        btn_layout.addWidget(self._btn_add)

        self._btn_del = QPushButton(tr("删除套装"))
        self._btn_del.clicked.connect(self._on_del_row)
        apply_button_style(self._btn_del, variant="danger")
        btn_layout.addWidget(self._btn_del)
        layout.addLayout(btn_layout)

    def set_data(self, data: dict) -> None:
        """重新绑定共享配置字典并刷新表格。"""
        self._data = data
        self.refresh_from_data()

    def _latest_known_level(self) -> int:
        level_cfgs = self._data.get("level_configs") or []
        levels = [
            int(item["level"]) for item in level_cfgs
            if isinstance(item, dict) and item.get("level")
        ]
        return max(levels) if levels else 120

    def refresh_from_data(self) -> None:
        """从共享配置字典重建弓玦套装表格。"""
        self._loading = True
        self._preview_level.refresh()
        if self._preview_level.get_level() is None:
            self._preview_level.set_level(self._latest_known_level())

        self._table.setRowCount(0)
        raw = self._data.get("gongjue_sets")
        if not isinstance(raw, dict) or not raw:
            raw = DEFAULT_GONGJUE_SETS
        for name, entry in raw.items():
            if not isinstance(entry, dict):
                continue
            keywords = entry.get("keywords") or []
            kw_list = [str(k).strip() for k in keywords if str(k).strip()] if isinstance(keywords, list) else []
            raw_effects = entry.get("effects") or {}
            effects = {
                str(k).strip(): float(v)
                for k, v in raw_effects.items()
                if str(k).strip()
            } if isinstance(raw_effects, dict) else {}
            self._append_row(str(name), kw_list, effects)

        self._loading = False
        self._refresh_all_previews()
        self._update_status()

    def _append_row(self, name: str, keywords: list[str], effects: dict[str, float]) -> int:
        row = self._table.rowCount()
        self._table.insertRow(row)

        name_edit = QLineEdit(name)
        name_edit.setPlaceholderText(tr("如：拂沙"))
        name_edit.editingFinished.connect(self._on_edited)
        self._table.setCellWidget(row, 0, name_edit)

        kw_edit = QLineEdit("、".join(keywords))
        kw_edit.setPlaceholderText(tr("如：拂沙"))
        kw_edit.editingFinished.connect(self._on_edited)
        self._table.setCellWidget(row, 1, kw_edit)

        effects_cell = _EffectsCell(effects, self._on_edited, parent=self._table)
        self._table.setCellWidget(row, 2, effects_cell)

        preview_item = QTableWidgetItem("")
        preview_item.setFlags(preview_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        preview_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self._table.setItem(row, 3, preview_item)

        self._table.setRowHeight(row, 68 if len(effects) >= 2 else 42)
        return row

    def _row_data(self, row: int) -> tuple[str, list[str], list[tuple[str, float]]] | None:
        name_edit = self._table.cellWidget(row, 0)
        kw_edit = self._table.cellWidget(row, 1)
        effects_cell = self._table.cellWidget(row, 2)
        if not (
            isinstance(name_edit, QLineEdit)
            and isinstance(kw_edit, QLineEdit)
            and isinstance(effects_cell, _EffectsCell)
        ):
            return None
        name = name_edit.text().strip()
        raw_kw = kw_edit.text().replace("，", ",").replace("、", ",")
        keywords = [part.strip() for part in raw_kw.split(",") if part.strip()]
        return name, keywords, effects_cell.effect_pairs()

    def _refresh_all_previews(self) -> None:
        level = self._preview_level.get_level() or self._latest_known_level()
        for row in range(self._table.rowCount()):
            parsed = self._row_data(row)
            item = self._table.item(row, 3)
            if parsed is None or item is None:
                continue
            _name, _keywords, pairs = parsed
            self._table.setRowHeight(row, 68 if len(pairs) >= 2 else 42)
            parts: list[str] = []
            for affix, ratio in pairs:
                cap = _affix_cap_at(self._data, affix, level)
                if cap is None:
                    parts.append(f"{affix} —")
                else:
                    parts.append(f"{affix} +{cap * ratio:.2f}%")
            item.setText("、".join(parts))

    def validate(self) -> str | None:
        """校验套装名称唯一性与词条效果合法性。"""
        seen_names: set[str] = set()
        for row in range(self._table.rowCount()):
            parsed = self._row_data(row)
            if parsed is None:
                continue
            name, _keywords, pairs = parsed
            if not name:
                return tr("弓玦配置第 {row} 行套装名称不能为空").format(row=row + 1)
            if name in seen_names:
                return tr("弓玦套装名称「{name}」重复").format(name=name)
            seen_names.add(name)
            affixes = [affix for affix, _ratio in pairs]
            if len(affixes) != len(set(affixes)):
                return tr("弓玦套装「{name}」包含重复词条").format(name=name)
        return None

    def _update_status(self) -> str | None:
        error = self.validate()
        self._status_label.setText(error or "")
        self._status_label.setVisible(bool(error))
        return error

    def _sync_to_data(self) -> None:
        if self._update_status() is not None:
            return
        result: dict[str, dict] = {}
        for row in range(self._table.rowCount()):
            parsed = self._row_data(row)
            if parsed is None:
                continue
            name, keywords, pairs = parsed
            result[name] = {
                "keywords": keywords or [name],
                "effects": {affix: ratio for affix, ratio in pairs},
            }
        self._data["gongjue_sets"] = result
        self._data.pop("gongjue_bonuses", None)
        if self._on_changed is not None:
            self._on_changed()

    def _on_edited(self) -> None:
        if self._loading:
            return
        self._refresh_all_previews()
        self._sync_to_data()

    def _on_add_row(self) -> None:
        self._loading = True
        row = self._append_row("", [], {"精准率": 0.25, "会意率": 0.25})
        self._loading = False
        self._refresh_all_previews()
        self._table.selectRow(row)
        name_edit = self._table.cellWidget(row, 0)
        if isinstance(name_edit, QLineEdit):
            name_edit.setFocus()
        self._update_status()

    def _on_del_row(self) -> None:
        row = self._table.currentRow()
        if row < 0:
            QMessageBox.information(self, tr("提示"), tr("请先选择要删除的弓玦套装"))
            return
        self._table.removeRow(row)
        self._sync_to_data()
