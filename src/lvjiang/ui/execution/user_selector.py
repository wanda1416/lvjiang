"""Per-tab, process-local workflow execution user selector."""

from __future__ import annotations

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import QComboBox, QHBoxLayout, QLabel, QWidget

from lvjiang.ui.widgets.combo_box import AutoWidthComboBox

from ...i18n import tr


def execution_context_label(text: str) -> QLabel:
    """执行入口共用标签列尺寸，避免独立布局的选择框起点错位。"""
    label = QLabel(text)
    fm = label.fontMetrics()
    label.setFixedWidth(max(
        fm.horizontalAdvance(text),
        *(fm.horizontalAdvance(tr(name)) for name in ("执行用户", "当前配置", "执行轮数")),
    ))
    return label


class ExecutionUserSelector(QWidget):
    """Select a fixed execution user or resolve the active user at start time.

    The selection intentionally lives only in the widget.  It never reads from or
    writes to session/config storage, so every application start defaults to
    ``follow current user``.
    """

    resolved_user_changed = pyqtSignal(str)

    def __init__(self, user_manager, parent=None):
        super().__init__(parent)
        self._user_manager = user_manager
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        layout.addWidget(execution_context_label(tr("执行用户")))
        self.combo = AutoWidthComboBox()
        self.combo.setObjectName("execution_user_combo")
        self.combo.setMinimumHeight(32)
        self.combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.combo.setMinimumContentsLength(12)
        layout.addWidget(self.combo, 1)
        self.combo.currentIndexChanged.connect(
            lambda _index: self.resolved_user_changed.emit(self.resolve_username())
        )
        self.refresh_users()

    def refresh_users(self) -> None:
        """Refresh available users while preserving a valid fixed selection."""
        selected = self.combo.currentData() if self.combo.count() else None
        users = list(self._user_manager.list_users())
        self.combo.blockSignals(True)
        self.combo.clear()
        self.combo.addItem(tr("跟随当前用户"), None)
        for username in users:
            self.combo.addItem(str(username), str(username))
        if selected in users:
            self.combo.setCurrentIndex(self.combo.findData(selected))
        else:
            self.combo.setCurrentIndex(0)
        self.combo.blockSignals(False)

    def resolve_username(self) -> str:
        """Resolve the launch-time username; empty means no valid user exists."""
        fixed = self.combo.currentData()
        if fixed is None:
            return str(self._user_manager.get_active_user_name() or "")
        username = str(fixed)
        return username if username in self._user_manager.list_users() else ""


__all__ = ["ExecutionUserSelector"]
