"""轻量分段切换控件（SegmentedControl）：用于 2~4 个互斥选项的紧凑切换。"""
from __future__ import annotations

from collections.abc import Sequence

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QPushButton,
    QSizePolicy,
    QWidget,
)


class SegmentedControl(QFrame):
    """互斥分段切换器：选中态由主题样式表驱动，避免自绘或手写色值。"""

    current_changed = pyqtSignal(object)

    def __init__(
        self,
        options: Sequence[tuple[object, str]] = (),
        *,
        current: object = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setProperty("segmentedTrack", "true")
        self.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )

        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(2, 2, 2, 2)
        self._layout.setSpacing(2)

        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._group.buttonToggled.connect(self._on_button_toggled)

        self._entries: list[tuple[object, QPushButton]] = []

        for val, label in options:
            self.add_option(val, label)

        if current is not None:
            self.set_value(current, emit=False)
        elif self._entries:
            self.set_value(self._entries[0][0], emit=False)

    def add_option(
        self,
        value: object,
        label: str,
        *,
        tooltip: str = "",
    ) -> QPushButton:
        """添加一个互斥选项按钮并返回该按钮。"""
        btn = QPushButton(label, self)
        btn.setCheckable(True)
        btn.setProperty("segmentedItem", "true")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        btn.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        if tooltip:
            btn.setToolTip(tooltip)
        self._group.addButton(btn)
        self._layout.addWidget(btn, 1)
        self._entries.append((value, btn))
        return btn

    def value(self) -> object:
        """返回当前选中项的值；无选中项时返回 None。"""
        checked = self._group.checkedButton()
        if checked is None:
            return None
        for val, btn in self._entries:
            if btn is checked:
                return val
        return None

    def set_value(self, value: object, *, emit: bool = False) -> None:
        """程序化切换选中项；emit=False 时阻断信号，避免误写配置。"""
        target = self.button(value)
        if target is None:
            return
        if target.isChecked():
            return
        if emit:
            target.setChecked(True)
            return
        was_blocked = self._group.blockSignals(True)
        try:
            target.setChecked(True)
        finally:
            self._group.blockSignals(was_blocked)

    def button(self, value: object) -> QPushButton | None:
        """按选项值查找对应的 QPushButton。"""
        for val, btn in self._entries:
            if val == value and type(val) is type(value):
                return btn
        for val, btn in self._entries:
            if val == value:
                return btn
        return None

    def _on_button_toggled(self, button: object, checked: bool) -> None:
        if not checked:
            return
        for val, btn in self._entries:
            if btn is button:
                self.current_changed.emit(val)
                return
