"""公共告警通知面板

在主页面右侧 Tab 下方展示告警信息，支持：
- 栈式展示（最新优先）
- 持久化存储（session.json 的 alert_info 节点）
- 可关闭的告警标签
- 无告警时自动隐藏
"""
from __future__ import annotations

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from ...core.config.interface import clear_alerts, dismiss_alert, get_alerts
from ...i18n import tr


class AlertPanel(QWidget):
    """告警展示面板

    显示最新的告警（栈顶），带关闭按钮。
    关闭当前告警后自动显示下一条。
    无告警时隐藏整个面板。
    """

    # 告警样式：颜色由全局 warning 语义令牌提供。
    ALERT_STYLE = """
        QWidget {
            border-radius: 4px;
            padding: 8px;
        }
        QLabel {
            font-size: 13px;
        }
        QPushButton {
            background-color: transparent;
            border: none;
            font-size: 16px;
            font-weight: bold;
            padding: 0 4px;
        }
        QPushButton:hover {
            background-color: palette(midlight);
            border-radius: 3px;
        }
        QPushButton#clearAllAlertsButton {
            font-size: 12px;
            font-weight: normal;
            padding: 2px 6px;
        }
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._current_alert_id: str | None = None
        self._setup_ui()
        self._load_initial_alerts()

    def _setup_ui(self) -> None:
        """初始化 UI 组件"""
        self.setProperty("status", "warning")
        self.setStyleSheet(self.ALERT_STYLE)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(0)

        # 告警内容行
        content_row = QHBoxLayout()
        content_row.setSpacing(8)

        self._close_btn = QPushButton("×")
        self._close_btn.setFixedSize(24, 24)
        self._close_btn.setToolTip(tr("关闭此告警"))
        self._close_btn.clicked.connect(self._on_close_clicked)
        content_row.addWidget(self._close_btn)

        self._message_label = QLabel()
        self._message_label.setWordWrap(True)
        self._message_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        content_row.addWidget(self._message_label, stretch=1)

        self._clear_all_btn = QPushButton()
        self._clear_all_btn.setObjectName("clearAllAlertsButton")
        self._clear_all_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._clear_all_btn.setToolTip(tr("清除全部告警"))
        self._clear_all_btn.clicked.connect(self.clear_all)
        self._clear_all_btn.hide()
        content_row.addWidget(self._clear_all_btn)

        layout.addLayout(content_row)

    def _load_initial_alerts(self) -> None:
        """从 session.json 加载持久化的告警，显示最新一条"""
        self._sync_view(get_alerts())

    def _sync_view(self, alerts: list[dict]) -> None:
        """按当前告警列表刷新展示文本、剩余数量与面板可见性。"""
        if not alerts:
            self._current_alert_id = None
            self._clear_all_btn.setVisible(False)
            self.setVisible(False)
            return
        top = alerts[0]
        self._current_alert_id = top.get("id")
        self._message_label.setText(top.get("message", ""))
        total = len(alerts)
        if total > 1:
            self._clear_all_btn.setText(tr("全部清除 ({count})").format(count=total))
            self._clear_all_btn.setVisible(True)
        else:
            self._clear_all_btn.setVisible(False)
        if self.parentWidget() is not None:
            self.setVisible(True)

    def push_alert(self, alert_id: str, message: str, timestamp: str) -> None:
        """推送新告警到栈顶并显示

        Args:
            alert_id: 告警唯一标识
            message: 告警文本
            timestamp: 时间戳（ISO 格式）
        """
        from ...core.config.interface import add_alert

        if add_alert(alert_id, message, timestamp):
            # 新增成功，刷新展示与积压计数
            self.refresh()

    def _on_close_clicked(self) -> None:
        """关闭按钮点击事件：移除当前告警，显示下一条"""
        if self._current_alert_id:
            dismiss_alert(self._current_alert_id)
            self._current_alert_id = None

        self._sync_view(get_alerts())

    def clear_all(self) -> None:
        """一键清空所有告警并隐藏面板。"""
        clear_alerts()
        self._sync_view([])

    def dismiss_current(self) -> None:
        """手动关闭当前告警（供外部调用）"""
        self._on_close_clicked()

    def refresh(self) -> None:
        """从 session.json 重新加载告警并刷新显示（供信号触发）"""
        self._sync_view(get_alerts())
