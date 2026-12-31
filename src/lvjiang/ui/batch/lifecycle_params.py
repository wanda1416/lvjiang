"""生命周期参数编辑面板。

参数定义实时读工作流文件头，值属于本次运行草稿：主页面改这里，绝不写配置组。
"""
from __future__ import annotations

from typing import Any, cast

from loguru import logger
from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QGroupBox,
    QHBoxLayout,
    QLineEdit,
    QPlainTextEdit,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ...i18n import tr
from ...runtime.batch.config import BatchWorkflows, lifecycle_parameter_definitions
from ...workflows.builtins._coerce import to_bool
from ..widgets.combo_box import AutoWidthComboBox, ComboWidthMode
from ..widgets.task_param_form import (
    OrderedListWidget,
    ParameterFieldsLayout,
    ParameterLayoutGroup,
)


class LifecycleParamsPanel(QWidget):
    """按阶段分组编辑生命周期参数。

    只负责取值与展示；参数有哪些仍由工作流文件头决定。``values()`` 返回当前
    控件读出的全部值，调用方直接写运行草稿。
    """

    changed = pyqtSignal()

    def __init__(self, parent=None, *, compact: bool = False):
        super().__init__(parent)
        self._compact = bool(compact)
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._alignment_group: ParameterLayoutGroup | None = None
        self._groups: list[QGroupBox] = []
        self._forms: dict[str, ParameterFieldsLayout] = {}
        self._widgets: dict[tuple[str, str], QWidget] = {}
        self._types: dict[tuple[str, str], str] = {}
        self._defs: dict[str, list[dict]] = {}

    def has_content(self) -> bool:
        return bool(self._groups)

    def set_workflows(
        self,
        workflows: BatchWorkflows,
        values: dict[str, dict],
        option_overrides: dict[tuple[str, str], list[str]] | None = None,
    ) -> None:
        """按当前工作流重建面板；``values`` 是本次运行的已存参数。

        ``option_overrides`` 给「候选由外部决定」的参数提供候选：键是
        ``(阶段, 参数名)``，值是按顺序排好的候选。属性单元的排序数据项就是
        这样——候选来自本次勾选任务在文件头声明的 ``batch_unit_profile_keys``，
        选哪些/怎么排序属于本次运行，所以放草稿不放配置组。
        """
        self._clear()
        if not isinstance(values, dict):
            values = {}
        overrides = option_overrides or {}
        self._alignment_group = ParameterLayoutGroup(self)
        phase_labels = {
            "batch_setup": tr("批次准备"),
            "batch_teardown": tr("批次收尾"),
            "prepare_item": tr("用户准备"),
            "finish_item": tr("用户收尾"),
            "select_user": tr("用户选择"),
            # 异常恢复也可声明参数，不能遗漏这个阶段的编辑入口。
            "recover_unattended": tr("异常恢复"),
        }
        definitions = lifecycle_parameter_definitions(workflows)
        for phase, params in definitions.items():
            if not params:
                continue
            group = QGroupBox(phase_labels[phase])
            group.setSizePolicy(
                QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
            group_layout = QVBoxLayout(group)
            group_layout.setContentsMargins(10, 8, 10, 8)
            group_layout.setSpacing(6)
            form = ParameterFieldsLayout(
                group, compact=self._compact,
                alignment_group=self._alignment_group,
            )
            group_layout.addWidget(form)
            self._groups.append(group)
            self._forms[phase] = form
            self._defs[phase] = list(params)
            saved = values.get(phase, {})
            if not isinstance(saved, dict):
                saved = {}
            for definition in params:
                name = str(definition["name"])
                label = str(definition.get("label") or name)
                value = saved.get(name, definition.get("default"))
                param_type = definition.get("type", "select")
                candidates = list(overrides.get((phase, name)) or [])
                widget: QWidget
                if param_type == "list":
                    choices = [(str(key), str(key)) for key in candidates]
                    if not choices:
                        for option in definition.get("options", []):
                            if isinstance(option, dict):
                                option_value = str(option["value"])
                                choices.append(
                                    (option_value,
                                     str(option.get("label", option_value))))
                            else:
                                option_value = str(option)
                                choices.append((option_value, option_value))
                    list_widget = OrderedListWidget(
                        choices,
                        placeholder=str(definition.get("placeholder") or ""),
                    )
                    list_widget.set_value(value)
                    if candidates:
                        # 候选由任务声明决定：展示时同样过滤失效键，全失效/未填
                        # 时默认选中第一个候选，与旧版下拉框行为保持一致。
                        kept = [
                            key for key in list_widget.value()
                            if key in candidates
                        ]
                        list_widget.set_value(kept or [candidates[0]])
                    list_widget.changed.connect(self._on_changed)
                    widget = list_widget
                elif candidates:
                    # 候选由任务声明给出：有候选就一定是下拉框，即使文件头把
                    # 参数声明成 text（这样命令行/手机端的自由文本输入不受影响）。
                    combo = AutoWidthComboBox(width_mode=ComboWidthMode.STRETCH)
                    for key in candidates:
                        combo.addItem(str(key), str(key))
                    selected = combo.findData(value)
                    combo.setCurrentIndex(selected if selected >= 0 else 0)
                    combo.currentIndexChanged.connect(self._on_changed)
                    widget = combo
                    param_type = "select"
                elif param_type == "bool":
                    checkbox = QCheckBox()
                    checkbox.setChecked(to_bool(value))
                    checkbox.toggled.connect(self._on_changed)
                    widget = checkbox
                elif param_type == "number":
                    spin = QSpinBox()
                    spin.setRange(
                        int(definition.get("min", 0)),
                        int(definition.get("max", 999999)),
                    )
                    spin.setValue(int(value) if value is not None else 0)
                    spin.valueChanged.connect(self._on_changed)
                    widget = spin
                elif param_type == "select":
                    combo = AutoWidthComboBox(width_mode=ComboWidthMode.FULL)
                    for option in definition.get("options", []):
                        if isinstance(option, dict):
                            combo.addItem(
                                str(option.get("label", option["value"])),
                                option["value"])
                        else:
                            combo.addItem(str(option), str(option))
                    selected = combo.findData(value)
                    if selected >= 0:
                        combo.setCurrentIndex(selected)
                    combo.currentIndexChanged.connect(self._on_changed)
                    widget = combo
                elif param_type == "checkgroup":
                    container = QWidget()
                    options_layout = QHBoxLayout(container)
                    options_layout.setContentsMargins(0, 0, 0, 0)
                    selected_values = value if isinstance(value, dict) else {}
                    for option in definition.get("options", []):
                        if isinstance(option, dict):
                            option_name = str(option["value"])
                            option_label = str(option.get("label", option_name))
                        else:
                            option_name = option_label = str(option)
                        checkbox = QCheckBox(option_label)
                        checkbox.setObjectName(option_name)
                        checkbox.setChecked(
                            bool(selected_values.get(option_name, True)))
                        checkbox.toggled.connect(self._on_changed)
                        options_layout.addWidget(checkbox)
                    options_layout.addStretch()
                    widget = container
                else:
                    edit = (QPlainTextEdit() if definition.get("multiline")
                            else QLineEdit())
                    if isinstance(edit, QPlainTextEdit):
                        edit.setMaximumHeight(100)
                        edit.setPlainText(str(value or ""))
                        edit.textChanged.connect(self._on_changed)
                    else:
                        edit.setText(str(value or ""))
                        edit.textChanged.connect(self._on_changed)
                    widget = edit
                widget.setObjectName(name)
                self._widgets[(phase, name)] = widget
                self._types[(phase, name)] = str(param_type)
                form.add_field(name, f"{label}：", widget)
            self._layout.addWidget(group)
        if self._groups:
            self._layout.addStretch(1)
        self.setVisible(bool(self._groups))
        self._refresh_visibility()
        if self._alignment_group is not None:
            self._alignment_group.reflow()

    def values(self) -> dict[str, dict]:
        """读出各阶段参数值；写草稿与计算 require 可见性共用这一份。"""
        result: dict[str, dict] = {}
        for key, widget in self._widgets.items():
            phase, name = key
            param_type = self._types[key]
            value: Any
            if isinstance(widget, QCheckBox):
                value = widget.isChecked()
            elif isinstance(widget, QSpinBox):
                value = widget.value()
            elif isinstance(widget, AutoWidthComboBox):
                value = widget.currentData()
            elif isinstance(widget, OrderedListWidget):
                value = widget.value()
            elif isinstance(widget, QPlainTextEdit):
                value = widget.toPlainText()
            elif param_type == "checkgroup":
                value = {
                    checkbox.objectName(): checkbox.isChecked()
                    for checkbox in widget.findChildren(QCheckBox)
                }
            else:
                value = cast(QLineEdit, widget).text()
            result.setdefault(phase, {})[name] = value
        return result

    def _on_changed(self, *_args) -> None:
        """只刷新 require 显隐并通知外部；落盘由调用方决定节奏。"""
        self._refresh_visibility()
        self.changed.emit()

    def _refresh_visibility(self) -> None:
        """按 require 依赖隐藏当前取值下不适用的参数行。

        只改显隐：控件和值都留着，本次运行的参数快照照旧包含它们。
        """
        from ...workflows.param_require import RequireError, visible_parameter_names

        has_require = any(
            item.get("require")
            for params in self._defs.values() for item in params)
        collected = self.values() if has_require else {}
        changed = False
        for phase, params in self._defs.items():
            form = self._forms.get(phase)
            if form is None:
                continue
            visible = {str(item.get("name")) for item in params}
            if has_require:
                try:
                    visible = visible_parameter_names(
                        params, collected.get(phase, {}))
                except RequireError as exc:
                    logger.warning(f"生命周期参数依赖求值失败，本次全部展示: {exc}")
            for (row_phase, name) in list(self._widgets):
                if row_phase == phase:
                    changed = form.set_visible(name, name in visible) or changed
        if changed and self._alignment_group is not None:
            self._alignment_group.reflow()

    def _clear(self) -> None:
        while self._layout.count():
            layout_item = self._layout.takeAt(0)
            old_widget = layout_item.widget() if layout_item is not None else None
            if old_widget is not None:
                old_widget.hide()
                old_widget.setParent(None)
                old_widget.deleteLater()
        self._groups.clear()
        self._forms.clear()
        self._widgets.clear()
        self._types.clear()
        self._defs.clear()
        if self._alignment_group is not None:
            self._alignment_group.deleteLater()
            self._alignment_group = None
