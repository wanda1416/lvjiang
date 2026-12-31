"""任务参数表单：按参数定义绘制一组可复用控件。

日常页参数面板、批量「任务」页与「工具 → 任务参数」对话框共用这一份绘制与
取值逻辑。三处此前各写一套（两套可编辑、一套只读打印 JSON），控件类型、
``checkgroup`` 容器、数字参数读成字符串、``require`` 逐行显隐这些细节迟早
会走偏，因此统一到这里。

控件与定义类型的对应关系（与历史行为一致）：

- ``number`` → ``QSpinBox``，取值读成字符串（配置里本来就是字符串）；
- ``bool`` → ``QCheckBox``，定义默认值可能是字符串，按 ``to_bool`` 解释；
- ``text`` → ``QLineEdit``；``multiline`` → ``QPlainTextEdit``；
- ``checkgroup`` → ``FlowContainer`` + 每个候选一个 ``QCheckBox``，值为 dict；
- ``list`` → ``OrderedListWidget``，值为 ``list[str]``；
- 其它（含 ``select``）→ ``AutoWidthComboBox``，取值优先 ``currentData``。

布局只有两种模式，由调用方显式传入的 ``compact`` 决定，不再按控件类型写死：

- ``compact=True``（窄屏）：每个参数标签单独一行（允许换行），控件另起一行占满宽度；
- ``compact=False``（宽屏）：标签列 + 值列两列，同组多个表单共享同一标签列宽，
  值列左边缘对齐；宽度不足时统一切回 ``compact`` 形态。

只读形态用 ``setEnabled(False)`` 表达（禁用而非隐藏）：控件、值都还在，
取消禁用后立刻可编辑。
"""

from __future__ import annotations

import weakref
from dataclasses import dataclass
from typing import Any

from loguru import logger
from PyQt6.QtCore import QObject, Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ...i18n import tr
from ...workflows.builtins._coerce import to_bool
from ...workflows.param_require import RequireError, visible_parameter_names
from .button_styles import apply_compact_button_style
from .combo_box import AutoWidthComboBox, ComboWidthMode
from .misc import FlowContainer, FlowLayout

_FIELD_HSPACING = 8
_FIELD_VSPACING = 6
#: 宽屏判断使用的最小值列宽度：按字体测 18 个汉字，随 DPI/字号缩放。
_MIN_VALUE_CHARS = "测" * 18


@dataclass
class _Field:
    """一个参数对应的控件和它自己的定义。"""

    definition: dict
    widget: QWidget


@dataclass
class _LayoutField:
    """参数布局中的一行：标签与控件。"""

    name: str
    label: QLabel
    widget: QWidget
    visible: bool = True


class ParameterLayoutGroup(QObject):
    """同一参数面板内多个表单的共享对齐协调器。

    ``compact=False`` 的表单共享同一个标签列宽；宽度不足时统一降级为
    ``compact=True`` 的标签在上形态，避免同一面板里一部分对齐、一部分折行。
    """

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._layouts: weakref.WeakSet[ParameterFieldsLayout] = weakref.WeakSet()
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(0)
        self._timer.timeout.connect(self.reflow)
        self._reflowing = False

    def register(self, layout: ParameterFieldsLayout) -> None:
        self._layouts.add(layout)
        self.schedule()

    def schedule(self) -> None:
        if self._reflowing:
            return
        if not self._timer.isActive():
            self._timer.start()

    def reflow(self) -> None:
        """立即重算并应用所有已注册表单的对齐状态。"""
        if self._reflowing:
            return
        self._timer.stop()
        self._reflowing = True
        try:
            self._apply_reflow()
        finally:
            self._reflowing = False

    def _apply_reflow(self) -> None:
        layouts = list(self._layouts)
        if not layouts:
            return
        wide_layouts = [layout for layout in layouts if not layout.compact_fixed]
        if not wide_layouts:
            for layout in layouts:
                layout.apply_layout(compact=True, label_width=0)
            return

        label_width = 0
        for layout in wide_layouts:
            for field in layout.visible_fields():
                label_width = max(
                    label_width,
                    field.label.fontMetrics().horizontalAdvance(
                        field.label.text()) + 2,
                )

        value_floor = max(
            0, wide_layouts[0].fontMetrics().horizontalAdvance(_MIN_VALUE_CHARS))
        control_min = 0
        for layout in wide_layouts:
            for field in layout.visible_fields():
                control_min = max(
                    control_min,
                    field.widget.minimumWidth(),
                    field.widget.minimumSizeHint().width(),
                    value_floor,
                )
        required = label_width + _FIELD_HSPACING + control_min
        widths = [
            layout.width() for layout in wide_layouts
            if layout.isVisible() and layout.width() > 0
        ]
        available = min(widths) if widths else 0
        wide_enough = available <= 0 or available >= required
        for layout in layouts:
            if layout.compact_fixed or not wide_enough:
                layout.apply_layout(compact=True, label_width=0)
            else:
                layout.apply_layout(compact=False, label_width=label_width)


class ParameterFieldsLayout(QWidget):
    """参数字段网格：负责标签/值列排布、显隐与共享列宽。"""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        compact: bool = False,
        alignment_group: ParameterLayoutGroup | None = None,
    ) -> None:
        super().__init__(parent)
        self._compact_fixed = bool(compact)
        self._group = alignment_group or ParameterLayoutGroup(self)
        self._fields: dict[str, _LayoutField] = {}
        self._order: list[str] = []
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setHorizontalSpacing(_FIELD_HSPACING)
        self._grid.setVerticalSpacing(_FIELD_VSPACING)
        self._grid.setColumnStretch(1, 1)
        self.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self._version = 0
        self._applied_key: tuple[Any, ...] | None = None
        self._group.register(self)

    @property
    def compact_fixed(self) -> bool:
        return self._compact_fixed

    def add_field(self, name: str, label_text: str, widget: QWidget) -> None:
        label = QLabel(label_text, self)
        label.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        widget.setParent(self)
        self._fields[name] = _LayoutField(name=name, label=label, widget=widget)
        self._order.append(name)
        self._version += 1
        self._group.schedule()

    def clear(self) -> None:
        while self._grid.count():
            self._grid.takeAt(0)
        for field in self._fields.values():
            field.label.setParent(None)
            field.label.deleteLater()
            field.widget.setParent(None)
            field.widget.deleteLater()
        self._fields.clear()
        self._order.clear()
        self._version += 1
        self._applied_key = None
        self._group.schedule()

    def visible_fields(self) -> list[_LayoutField]:
        return [
            self._fields[name] for name in self._order
            if self._fields[name].visible
        ]

    def set_visible(self, name: str, visible: bool) -> bool:
        field = self._fields.get(name)
        if field is None or field.visible == visible:
            return False
        field.visible = visible
        field.label.setVisible(visible)
        field.widget.setVisible(visible)
        self._version += 1
        self._group.schedule()
        return True

    def label_for(self, name: str) -> QLabel | None:
        field = self._fields.get(name)
        return field.label if field is not None else None

    def apply_layout(self, *, compact: bool, label_width: int) -> None:
        key = (compact, label_width, self._version)
        if self._applied_key == key:
            return
        self._applied_key = key
        while self._grid.count():
            self._grid.takeAt(0)
        self._grid.setColumnMinimumWidth(0, 0 if compact else label_width)
        self._grid.setColumnStretch(0, 0)
        self._grid.setColumnStretch(1, 1)
        row = 0
        for name in self._order:
            field = self._fields[name]
            if not field.visible:
                continue
            label = field.label
            label.setAlignment(
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            if compact:
                label.setWordWrap(True)
                label.setSizePolicy(
                    QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
                self._grid.addWidget(label, row, 0, 1, 2)
                row += 1
                self._grid.addWidget(field.widget, row, 0, 1, 2)
                row += 1
            else:
                label.setWordWrap(False)
                label.setSizePolicy(
                    QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
                self._grid.addWidget(label, row, 0)
                self._grid.addWidget(field.widget, row, 1)
                row += 1
        for index in range(self._grid.rowCount()):
            self._grid.setRowStretch(index, 1 if index == row else 0)
        self.updateGeometry()

    def reflow(self) -> None:
        self._group.reflow()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        if not self._compact_fixed:
            self._group.schedule()

    def showEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().showEvent(event)
        if not self._compact_fixed:
            self._group.schedule()


class OrderedListWidget(QWidget):
    """有序字符串列表编辑器：候选下拉/文本框 + 新增 + 上移/下移/删除。

    列表顺序就是参数值顺序。有候选时从候选里选，没有候选时自由输入；
    同一个值不会重复添加。任务参数与生命周期参数共用这一份控件。
    """

    changed = pyqtSignal()

    def __init__(
        self,
        choices: list[tuple[str, str]] | None = None,
        *,
        placeholder: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._choices = [(str(value), str(label)) for value, label in (choices or [])]
        self._items: list[str] = []
        self._loading = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(4)
        self._combo: AutoWidthComboBox | None = None
        self._edit: QLineEdit | None = None
        if self._choices:
            combo = AutoWidthComboBox(width_mode=ComboWidthMode.STRETCH)
            for value, label in self._choices:
                combo.addItem(label, value)
            self._combo = combo
            top.addWidget(combo, 1)
        else:
            edit = QLineEdit()
            if placeholder:
                edit.setPlaceholderText(placeholder)
            edit.returnPressed.connect(self._add_current)
            self._edit = edit
            top.addWidget(edit, 1)
        add_button = QPushButton(tr("新增"))
        apply_compact_button_style(add_button, variant="action")
        add_button.clicked.connect(self._add_current)
        top.addWidget(add_button)

        self._list = QListWidget()
        self._list.setMinimumHeight(54)
        self._list.setMaximumHeight(96)
        self._list.currentRowChanged.connect(self._sync_buttons)
        layout.addWidget(self._list)
        layout.addLayout(top)

        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(4)
        self._up_button = QPushButton(tr("上移"))
        self._down_button = QPushButton(tr("下移"))
        self._remove_button = QPushButton(tr("删除"))
        for button, slot, variant in (
            (self._up_button, lambda: self._move(-1), "neutral"),
            (self._down_button, lambda: self._move(1), "neutral"),
            (self._remove_button, self._remove_current, "danger"),
        ):
            apply_compact_button_style(button, variant=variant)
            button.clicked.connect(slot)
            actions.addWidget(button)
        actions.addStretch(1)
        layout.addLayout(actions)
        layout.addStretch(1)
        self.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self._sync_buttons()

    def value(self) -> list[str]:
        return list(self._items)

    def set_value(self, value: Any) -> None:
        if isinstance(value, str):
            items = [value] if value else []
        elif isinstance(value, (list, tuple)):
            items = [str(item) for item in value if isinstance(item, str) and item]
        else:
            items = []
        self._items = list(dict.fromkeys(items))
        self._refresh()

    def _add_current(self) -> None:
        if self._combo is not None:
            text = str(self._combo.currentData() or self._combo.currentText()).strip()
        elif self._edit is not None:
            text = self._edit.text().strip()
            if text:
                self._edit.clear()
        else:
            return
        if not text:
            return
        if text in self._items:
            self._list.setCurrentRow(self._items.index(text))
            return
        self._items.append(text)
        self._refresh(select_row=len(self._items) - 1)
        self._emit_changed()

    def _move(self, step: int) -> None:
        index = self._list.currentRow()
        other = index + step
        if not (0 <= index < len(self._items) and 0 <= other < len(self._items)):
            return
        self._items[index], self._items[other] = self._items[other], self._items[index]
        self._refresh(select_row=other)
        self._emit_changed()

    def _remove_current(self) -> None:
        index = self._list.currentRow()
        if not 0 <= index < len(self._items):
            return
        self._items.pop(index)
        self._refresh(select_row=min(index, len(self._items) - 1))
        self._emit_changed()

    def _refresh(self, *, select_row: int = -1) -> None:
        self._loading = True
        try:
            self._list.clear()
            for item in self._items:
                self._list.addItem(item)
            if 0 <= select_row < len(self._items):
                self._list.setCurrentRow(select_row)
            else:
                self._list.setCurrentRow(-1)
        finally:
            self._loading = False
        self._sync_buttons()

    def _sync_buttons(self, *_args: object) -> None:
        row = self._list.currentRow()
        count = len(self._items)
        self._up_button.setEnabled(0 < row < count)
        self._down_button.setEnabled(0 <= row < count - 1)
        self._remove_button.setEnabled(0 <= row < count)

    def _emit_changed(self) -> None:
        if not self._loading:
            self.changed.emit()


class TaskParamForm(QWidget):
    """按参数定义绘制参数控件，并负责取值与依赖显隐。

    调用方只关心三件事：``set_parameters`` 重建、``collect`` 取值、
    ``values_changed`` 表示"控件变了，请按自己的归属去保存"。
    """

    #: 非文本控件（勾选、下拉、数字）变化后携带完整取值，调用方应立即保存。
    value_changed = pyqtSignal(dict)
    #: 文本输入变化；调用方负责防抖，避免每敲一个字都写盘。
    text_edited = pyqtSignal(dict)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        compact: bool = False,
        alignment_group: ParameterLayoutGroup | None = None,
    ) -> None:
        super().__init__(parent)
        self._definitions: list[dict] = []
        self._fields: dict[str, _Field] = {}
        self._editable = True
        self._fields_layout = ParameterFieldsLayout(
            self, compact=compact, alignment_group=alignment_group,
        )
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self._fields_layout)
        outer.addStretch(1)

    @property
    def alignment_group(self) -> ParameterLayoutGroup:
        return self._fields_layout._group

    # ─── 对外接口 ─────────────────────────────────────────

    def set_parameters(
        self,
        definitions: list[dict],
        values: dict[str, Any] | None = None,
        *,
        editable: bool = True,
    ) -> None:
        """按定义重建全部控件；``values`` 为 None 时用定义默认值。"""
        self._clear()
        self._definitions = [
            item for item in definitions
            if isinstance(item, dict) and item.get("name")
        ]
        current = dict(values or {})
        for definition in self._definitions:
            name = str(definition["name"])
            item = self._build_field(definition, current)
            self._fields[name] = item
            label = str(definition.get("label") or name)
            self._fields_layout.add_field(name, label + ":", item.widget)
        self._editable = bool(editable)
        self.setEnabled(self._editable)
        self._refresh_visibility()
        self._fields_layout.reflow()

    def collect(self) -> dict[str, Any]:
        """按定义顺序读出当前所有参数的取值。"""
        values: dict[str, Any] = {}
        for name, item in self._fields.items():
            values[name] = self._collect_field(item)
        return values

    def set_values(self, values: dict[str, Any], *, names: list[str] | None = None) -> None:
        """写回控件且不发信号；``names`` 限定只写哪些参数。

        外部改动（例如全局参数被编辑）同步到本表单时用它，避免把同步误当成
        用户编辑再保存一轮。
        """
        targets = self._fields.keys() if names is None else names
        for name in targets:
            item = self._fields.get(name)
            if item is None or name not in values:
                continue
            self._apply_value(item, values[name])
        self._refresh_visibility()

    def set_editable(self, editable: bool) -> None:
        """整体禁用/启用（禁用保留控件与值，取消禁用即可继续编辑）。"""
        self._editable = bool(editable)
        self.setEnabled(self._editable)

    def is_editable(self) -> bool:
        return self._editable

    def has_fields(self) -> bool:
        return bool(self._fields)

    def widget_for(self, name: str) -> QWidget | None:
        item = self._fields.get(name)
        return item.widget if item is not None else None

    def label_for(self, name: str) -> QLabel | None:
        return self._fields_layout.label_for(name)

    def refresh_visibility(self) -> None:
        """公开的依赖显隐入口，供调用方在外部改值后同步。"""
        self._refresh_visibility()

    # ─── 绘制 ─────────────────────────────────────────────

    def _clear(self) -> None:
        self._fields_layout.clear()
        self._fields = {}
        self._definitions = []

    def _build_field(self, definition: dict, values: dict[str, Any]) -> _Field:
        name = str(definition["name"])
        param_type = definition.get("type", "select")
        default = values.get(name, definition.get("default"))
        options = definition.get("options", [])

        if param_type == "number":
            spin = QSpinBox()
            spin.setObjectName(name)
            spin.setRange(definition.get("min", 0), definition.get("max", 999999))
            spin.setValue(int(default) if default is not None else 1)
            # 连续输入只在编辑结束时提交，避免把 1、12 这样的中间值写盘。
            spin.setKeyboardTracking(False)
            spin.valueChanged.connect(self._on_field_changed)
            widget: QWidget = spin
        elif param_type == "bool":
            check = QCheckBox()
            check.setObjectName(name)
            if isinstance(default, str):
                check.setChecked(to_bool(default))
            else:
                check.setChecked(bool(default))
            check.toggled.connect(self._on_field_changed)
            widget = check
        elif param_type == "text":
            placeholder = str(definition.get("placeholder", ""))
            if definition.get("multiline", False):
                multiline = QPlainTextEdit()
                multiline.setMaximumHeight(120)
                multiline.setPlainText(str(default) if default is not None else "")
                multiline.setObjectName(name)
                if placeholder:
                    multiline.setPlaceholderText(placeholder)
                multiline.textChanged.connect(self._on_field_changed)
                widget = multiline
            else:
                line = QLineEdit()
                line.setText(str(default) if default is not None else "")
                line.setObjectName(name)
                if placeholder:
                    line.setPlaceholderText(placeholder)
                line.textChanged.connect(self._on_field_changed)
                widget = line
        elif param_type == "list":
            choices: list[tuple[str, str]] = []
            for option in options or []:
                if isinstance(option, dict):
                    value = str(option["value"])
                    choices.append((value, str(option.get("label", value))))
                else:
                    value = str(option)
                    choices.append((value, value))
            list_widget = OrderedListWidget(
                choices, placeholder=str(definition.get("placeholder", "")),
            )
            list_widget.setObjectName(name)
            list_widget.set_value(default if default is not None else [])
            list_widget.changed.connect(self._on_field_changed)
            widget = list_widget
        elif param_type == "checkgroup":
            container = FlowContainer()
            container.setObjectName(name)
            flow = FlowLayout(container, spacing=6)
            flow.setContentsMargins(0, 0, 0, 0)
            container.set_flow_layout(flow)
            saved = default if isinstance(default, dict) else {}
            for option in options:
                if isinstance(option, dict):
                    key = str(option["value"])
                    option_label = str(option.get("label", option["value"]))
                else:
                    key = option_label = str(option)
                check = QCheckBox(option_label)
                check.setObjectName(key)
                # 未保存过的候选默认勾选，与历史行为一致。
                check.setChecked(bool(saved.get(key, True)))
                check.toggled.connect(self._on_field_changed)
                flow.addWidget(check)
            widget = container
        else:
            combo = AutoWidthComboBox()
            combo.setObjectName(name)
            if options:
                for option in options:
                    if isinstance(option, dict):
                        combo.addItem(str(option["label"]), option["value"])
                    else:
                        combo.addItem(str(option), str(option))
                if default is not None:
                    index = combo.findData(str(default))
                    if index >= 0:
                        combo.setCurrentIndex(index)
            combo.currentIndexChanged.connect(self._on_field_changed)
            widget = combo

        return _Field(definition=definition, widget=widget)

    # ─── 取值 / 写值 ──────────────────────────────────────

    @staticmethod
    def _collect_field(item: _Field) -> Any:
        widget = item.widget
        if item.definition.get("type") == "list" and isinstance(
                widget, OrderedListWidget):
            return widget.value()
        if item.definition.get("type") == "checkgroup":
            group: dict[str, bool] = {}
            for check in widget.findChildren(QCheckBox):
                group[check.objectName()] = check.isChecked()
            return group
        if isinstance(widget, QSpinBox):
            blocked = widget.blockSignals(True)
            try:
                widget.interpretText()
            finally:
                widget.blockSignals(blocked)
            return str(widget.value())
        if isinstance(widget, QCheckBox):
            return widget.isChecked()
        if isinstance(widget, QComboBox):
            data = widget.currentData()
            return data if data is not None else widget.currentText()
        if isinstance(widget, QLineEdit):
            return widget.text()
        if isinstance(widget, QPlainTextEdit):
            return widget.toPlainText()
        return None

    @staticmethod
    def _apply_value(item: _Field, value: Any) -> None:
        widget = item.widget
        if item.definition.get("type") == "list" and isinstance(
                widget, OrderedListWidget):
            widget.set_value(value)
            return
        if item.definition.get("type") == "checkgroup":
            if not isinstance(value, dict):
                return
            for check in widget.findChildren(QCheckBox):
                blocked = check.blockSignals(True)
                try:
                    check.setChecked(bool(value.get(check.objectName(), False)))
                finally:
                    check.blockSignals(blocked)
            return
        if isinstance(widget, QSpinBox):
            blocked = widget.blockSignals(True)
            try:
                widget.setValue(int(value))
            finally:
                widget.blockSignals(blocked)
            return
        if isinstance(widget, QCheckBox):
            blocked = widget.blockSignals(True)
            try:
                widget.setChecked(bool(value))
            finally:
                widget.blockSignals(blocked)
            return
        if isinstance(widget, QComboBox):
            blocked = widget.blockSignals(True)
            try:
                index = widget.findData(value)
                if index < 0:
                    index = widget.findText(str(value))
                if index >= 0:
                    widget.setCurrentIndex(index)
            finally:
                widget.blockSignals(blocked)
            return
        if isinstance(widget, QLineEdit):
            blocked = widget.blockSignals(True)
            try:
                widget.setText(str(value))
            finally:
                widget.blockSignals(blocked)
            return
        if isinstance(widget, QPlainTextEdit):
            blocked = widget.blockSignals(True)
            try:
                widget.setPlainText(str(value))
            finally:
                widget.blockSignals(blocked)

    def _on_field_changed(self, *_args) -> None:
        self._refresh_visibility()
        values = self.collect()
        if isinstance(self.sender(), (QLineEdit, QPlainTextEdit)):
            self.text_edited.emit(values)
        else:
            self.value_changed.emit(values)

    # ─── require 显隐 ─────────────────────────────────────

    def _refresh_visibility(self) -> None:
        """按 ``require`` 依赖隐藏当前取值下不适用的行。

        只改显隐：控件和值都留着，运行时快照照旧包含这些参数，wf 引用它们
        不会未定义。隐藏字段不参与共享列宽计算。
        """
        names = set(self._fields)
        if any(item.get("require") for item in self._definitions):
            try:
                names = visible_parameter_names(
                    self._definitions, self.collect())
            except RequireError as exc:
                # 元数据校验期已挡住非法 require；真走到这里说明定义绕过了校验，
                # 此时全部展示，不能让表单变成空白。
                logger.warning(f"参数依赖求值失败，本次全部展示: {exc}")
                names = set(self._fields)
        changed = False
        for name in self._fields:
            changed = self._fields_layout.set_visible(
                name, name in names) or changed
        if changed:
            self._fields_layout.reflow()


__all__ = [
    "OrderedListWidget",
    "ParameterFieldsLayout",
    "ParameterLayoutGroup",
    "TaskParamForm",
]
