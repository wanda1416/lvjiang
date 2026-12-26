"""弓玦套装编辑器（隶属「装备配置」面板）

只维护 equipment.yaml 中的 ``gongjue_sets``（套装名称、扫描关键词与词条满值倍率），
不登记任何等级数值；各等级实际加成统一按词条满值乘倍率计算（中间等级取相邻两档均值）。
"""

from __future__ import annotations

from collections.abc import Callable

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QAbstractSpinBox,
    QDoubleSpinBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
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

_COL_NAME = 0
_COL_KEYWORDS = 1
_COL_AFFIX_1 = 2
_COL_RATIO_1 = 3
_COL_AFFIX_2 = 4
_COL_RATIO_2 = 5
_COL_PREVIEW = 6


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


def _make_affix_combo(current: str, *, allow_empty: bool) -> AutoWidthComboBox:
    combo = AutoWidthComboBox()
    if allow_empty:
        combo.addItem(tr("（无）"), "")
    for name in _GONGJUE_AFFIX_OPTIONS:
        combo.addItem(name, name)
    idx = combo.findData(current)
    if idx < 0 and current:
        combo.addItem(current, current)
        idx = combo.count() - 1
    combo.setCurrentIndex(max(0, idx))
    return combo


def _make_ratio_spin(value: float, *, allow_zero: bool = False) -> QDoubleSpinBox:
    sb = QDoubleSpinBox()
    sb.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
    sb.setRange(0.0 if allow_zero else 0.05, 2.0)
    sb.setDecimals(2)
    sb.setSingleStep(0.05)
    sb.setKeyboardTracking(False)
    sb.setAlignment(Qt.AlignmentFlag.AlignCenter)
    if allow_zero:
        sb.setSpecialValueText(" ")
    sb.setToolTip(tr("对应等级词条满值的倍率（0.50 = 一半，0.25 = 四分之一）"))
    sb.setValue(value)
    return sb


class GongjueBonusEditor(QWidget):
    """弓玦套装配置编辑器（单行平铺表，无需逐级登记）。"""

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
            "配置弓玦套装名称、扫描关键词与满值倍率（词条 2 选「无」即为单属性）；"
            "各等级加成按词条满值自动计算，中间等级取相邻两档均值。"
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

        self._table = QTableWidget(0, 7)
        self._table.setHorizontalHeaderLabels([
            tr("套装名称"),
            tr("扫描关键词"),
            tr("词条 1"),
            tr("倍率 1"),
            tr("词条 2"),
            tr("倍率 2"),
            tr("预览加成"),
        ])
        self._table.setAlternatingRowColors(True)
        self._table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        v_header = self._table.verticalHeader()
        if v_header is not None:
            v_header.setVisible(False)
            v_header.setDefaultSectionSize(34)
        header = self._table.horizontalHeader()
        if header is not None:
            header.setSectionResizeMode(_COL_NAME, QHeaderView.ResizeMode.Interactive)
            header.setSectionResizeMode(_COL_KEYWORDS, QHeaderView.ResizeMode.Interactive)
            header.setSectionResizeMode(_COL_AFFIX_1, QHeaderView.ResizeMode.ResizeToContents)
            header.setSectionResizeMode(_COL_RATIO_1, QHeaderView.ResizeMode.Fixed)
            header.setSectionResizeMode(_COL_AFFIX_2, QHeaderView.ResizeMode.ResizeToContents)
            header.setSectionResizeMode(_COL_RATIO_2, QHeaderView.ResizeMode.Fixed)
            header.setSectionResizeMode(_COL_PREVIEW, QHeaderView.ResizeMode.Stretch)
        self._table.setColumnWidth(_COL_NAME, 86)
        self._table.setColumnWidth(_COL_KEYWORDS, 100)
        self._table.setColumnWidth(_COL_RATIO_1, 64)
        self._table.setColumnWidth(_COL_RATIO_2, 64)
        self._table.setMinimumHeight(200)
        self._table.itemChanged.connect(self._on_item_changed)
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

    def refresh_level_combos(self) -> None:
        """等级配置变更后刷新预览等级下拉并重算预览。"""
        self._loading = True
        self._preview_level.refresh()
        if self._preview_level.get_level() is None:
            self._preview_level.set_level(self._latest_known_level())
        self._loading = False
        self._refresh_all_previews()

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
            kw_list = (
                [str(k).strip() for k in keywords if str(k).strip()]
                if isinstance(keywords, list) else []
            )
            raw_effects = entry.get("effects") or {}
            effects = (
                {str(k).strip(): float(v) for k, v in raw_effects.items() if str(k).strip()}
                if isinstance(raw_effects, dict) else {}
            )
            self._append_row(str(name), kw_list, effects)

        self._loading = False
        self._refresh_all_previews()
        self._update_status()

    def _append_row(self, name: str, keywords: list[str], effects: dict[str, float]) -> int:
        row = self._table.rowCount()
        self._table.insertRow(row)

        name_item = QTableWidgetItem(name)
        name_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self._table.setItem(row, _COL_NAME, name_item)

        kw_item = QTableWidgetItem("、".join(keywords))
        kw_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self._table.setItem(row, _COL_KEYWORDS, kw_item)

        items = list(effects.items()) or [("会意率", 0.5)]
        affix1, ratio1 = items[0]
        affix2, ratio2 = items[1] if len(items) >= 2 else ("", 0.0)

        combo1 = _make_affix_combo(affix1, allow_empty=False)
        spin1 = _make_ratio_spin(ratio1, allow_zero=False)
        combo2 = _make_affix_combo(affix2, allow_empty=True)
        spin2 = _make_ratio_spin(ratio2 if affix2 else 0.0, allow_zero=True)
        spin2.setEnabled(bool(affix2))

        combo1.currentIndexChanged.connect(lambda _v: self._on_widget_edited())
        spin1.valueChanged.connect(lambda _v: self._on_widget_edited())
        combo2.currentIndexChanged.connect(
            lambda _v, c2=combo2, s1=spin1, s2=spin2: self._on_affix2_changed(c2, s1, s2)
        )
        spin2.valueChanged.connect(lambda _v: self._on_widget_edited())

        self._table.setCellWidget(row, _COL_AFFIX_1, combo1)
        self._table.setCellWidget(row, _COL_RATIO_1, spin1)
        self._table.setCellWidget(row, _COL_AFFIX_2, combo2)
        self._table.setCellWidget(row, _COL_RATIO_2, spin2)

        preview_item = QTableWidgetItem("")
        preview_item.setFlags(preview_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        preview_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self._table.setItem(row, _COL_PREVIEW, preview_item)
        return row

    def _on_affix2_changed(
        self, combo2: AutoWidthComboBox, spin1: QDoubleSpinBox, spin2: QDoubleSpinBox,
    ) -> None:
        has_second = bool(combo2.currentData())
        spin2.setEnabled(has_second)
        if not self._loading:
            spin1.blockSignals(True)
            spin2.blockSignals(True)
            if has_second:
                if spin1.value() == 0.5:
                    spin1.setValue(0.25)
                if spin2.value() == 0.0:
                    spin2.setValue(0.25)
            else:
                spin2.setValue(0.0)
                if spin1.value() == 0.25:
                    spin1.setValue(0.5)
            spin1.blockSignals(False)
            spin2.blockSignals(False)
            self._on_widget_edited()

    def _row_data(self, row: int) -> tuple[str, list[str], list[tuple[str, float]]] | None:
        name_item = self._table.item(row, _COL_NAME)
        kw_item = self._table.item(row, _COL_KEYWORDS)
        combo1 = self._table.cellWidget(row, _COL_AFFIX_1)
        spin1 = self._table.cellWidget(row, _COL_RATIO_1)
        combo2 = self._table.cellWidget(row, _COL_AFFIX_2)
        spin2 = self._table.cellWidget(row, _COL_RATIO_2)
        if not (
            name_item is not None
            and kw_item is not None
            and isinstance(combo1, AutoWidthComboBox)
            and isinstance(spin1, QDoubleSpinBox)
            and isinstance(combo2, AutoWidthComboBox)
            and isinstance(spin2, QDoubleSpinBox)
        ):
            return None
        name = name_item.text().strip()
        raw_kw = kw_item.text().replace("，", ",").replace("、", ",")
        keywords = [part.strip() for part in raw_kw.split(",") if part.strip()]
        pairs = [
            (str(combo1.currentData() or combo1.currentText()), round(spin1.value(), 4)),
        ]
        affix2 = str(combo2.currentData() or "").strip()
        if affix2:
            pairs.append((affix2, round(spin2.value(), 4)))
        return name, keywords, pairs

    def _refresh_all_previews(self) -> None:
        level = self._preview_level.get_level() or self._latest_known_level()
        self._loading = True
        for row in range(self._table.rowCount()):
            parsed = self._row_data(row)
            item = self._table.item(row, _COL_PREVIEW)
            if parsed is None or item is None:
                continue
            _name, _keywords, pairs = parsed
            parts: list[str] = []
            for affix, ratio in pairs:
                cap = _affix_cap_at(self._data, affix, level)
                if cap is None or ratio <= 0:
                    parts.append(f"{affix} —")
                else:
                    parts.append(f"{affix} +{cap * ratio:.2f}%")
            item.setText("、".join(parts))
        self._loading = False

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
            if any(ratio <= 0 for _affix, ratio in pairs):
                return tr("弓玦套装「{name}」倍率必须大于 0").format(name=name)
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

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if self._loading or item.column() == _COL_PREVIEW:
            return
        self._sync_to_data()

    def _on_widget_edited(self) -> None:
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
        item = self._table.item(row, _COL_NAME)
        if item is not None:
            self._table.editItem(item)
        self._update_status()

    def _on_del_row(self) -> None:
        row = self._table.currentRow()
        if row < 0:
            QMessageBox.information(self, tr("提示"), tr("请先选择要删除的弓玦套装"))
            return
        self._table.removeRow(row)
        self._sync_to_data()
