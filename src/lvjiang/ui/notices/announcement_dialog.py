"""公告中心：展示缓存/远程公告，并支持手动刷新。"""
from __future__ import annotations

from datetime import datetime

from loguru import logger
from PyQt6.QtCore import QRect, QRectF, QSize, Qt, QUrl
from PyQt6.QtGui import (
    QColor,
    QDesktopServices,
    QFont,
    QFontMetrics,
    QPainter,
    QPen,
)
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSplitter,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from ...core.updates import announcement
from ...core.updates.announcement import (
    Announcement,
    AnnouncementFetchResult,
    AnnouncementManifest,
    cache_manifest,
)
from ...i18n import tr
from ..async_ops import AsyncTaskScope
from ..widgets.button_styles import apply_button_style
from ..widgets.theme import current_tokens

_LEVEL_LABELS = {
    "critical": "严重",
    "warning": "警告",
    "info": "通知",
}


class _NoticeListDelegate(QStyledItemDelegate):
    """公告左侧列表的双行圆角卡片委托。"""

    _CARD_HEIGHT = 60

    def sizeHint(self, option: QStyleOptionViewItem, index) -> QSize:  # noqa: N802
        return QSize(0, self._CARD_HEIGHT)

    def paint(self, painter: QPainter | None, option: QStyleOptionViewItem, index) -> None:  # noqa: N802
        if painter is None:
            return
        notice = index.data(0x0100)
        if not isinstance(notice, Announcement):
            super().paint(painter, option, index)
            return

        t = current_tokens()
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        card = QRectF(option.rect.adjusted(2, 2, -2, -2))
        if selected:
            fill = QColor(t.accent)
            fill.setAlpha(28 if not t.is_dark else 48)
            border_color = QColor(t.accent)
            border_width = 1.5
        elif hovered:
            fill = QColor(t.surface_hover)
            border_color = QColor(t.border_strong)
            border_width = 1.0
        else:
            fill = QColor(t.surface)
            border_color = QColor(t.border)
            border_color.setAlpha(140)
            border_width = 1.0

        painter.setPen(QPen(border_color, border_width))
        painter.setBrush(fill)
        painter.drawRoundedRect(card, 6.0, 6.0)

        inner = option.rect.adjusted(12, 9, -12, -9)
        top_h = 20
        bot_h = 20

        # 级别胶囊
        level_key = str(notice.level or "")
        level_text = tr(_LEVEL_LABELS.get(level_key, "通知"))
        pill_font = QFont(option.font)
        pill_font.setPointSizeF(8.0)
        pill_fm = QFontMetrics(pill_font)
        pill_w = pill_fm.horizontalAdvance(level_text) + 12
        pill_rect = QRectF(inner.left(), inner.top(), pill_w, 18)
        if level_key == "critical":
            bg, fg = t.danger_surface, t.danger
        elif level_key == "warning":
            bg, fg = t.warning_surface, t.warning
        else:
            bg, fg = t.info_surface, t.info
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(bg))
        painter.drawRoundedRect(pill_rect, 4.0, 4.0)
        painter.setFont(pill_font)
        painter.setPen(QColor(fg))
        painter.drawText(pill_rect, int(Qt.AlignmentFlag.AlignCenter), level_text)

        # 日期靠右
        date_text = AnnouncementDialog._format_date(notice.published_at)
        if date_text:
            date_font = QFont(option.font)
            date_font.setPointSizeF(8.5)
            date_fm = QFontMetrics(date_font)
            date_w = date_fm.horizontalAdvance(date_text)
            painter.setFont(date_font)
            painter.setPen(QColor(t.text_muted))
            painter.drawText(
                QRect(inner.right() - date_w, inner.top(), date_w, top_h),
                int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                date_text,
            )

        # 标题
        title_font = QFont(option.font)
        title_font.setPointSizeF(9.5)
        if selected:
            title_font.setWeight(QFont.Weight.DemiBold)
        title_fm = QFontMetrics(title_font)
        elided_title = title_fm.elidedText(
            notice.title, Qt.TextElideMode.ElideRight, inner.width()
        )
        painter.setFont(title_font)
        painter.setPen(QColor(t.text))
        painter.drawText(
            QRect(inner.left(), inner.bottom() - bot_h, inner.width(), bot_h),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            elided_title,
        )
        painter.restore()


class AnnouncementDialog(QDialog):
    """专用公告查看窗口；手动入口可刷新，启动提示只展示匹配项。"""

    def __init__(
        self,
        manifest: AnnouncementManifest | None = None,
        notices: tuple[Announcement, ...] | None = None,
        parent=None,
        *,
        allow_refresh: bool = True,
    ):
        super().__init__(parent)
        self._manifest = manifest
        self._notices_override = notices
        self._async_scope = AsyncTaskScope(self)
        self._setup_ui(allow_refresh)
        self.set_manifest(manifest, notices)
        self._update_refresh_access()

    @property
    def manifest(self) -> AnnouncementManifest | None:
        return self._manifest

    def _setup_ui(self, allow_refresh: bool) -> None:
        self.setWindowTitle(tr("公告"))
        self.setMinimumSize(820, 560)
        self.resize(1060, 720)

        layout = QVBoxLayout(self)
        self._status_label = QLabel()
        self._status_label.setWordWrap(True)
        self._status_label.setStyleSheet("color: gray;")
        layout.addWidget(self._status_label)

        splitter = QSplitter()
        self._list = QListWidget()
        self._list.setItemDelegate(_NoticeListDelegate(self._list))
        self._list.setFrameShape(QFrame.Shape.NoFrame)
        self._list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self._list.setMouseTracking(True)
        self._list.setSpacing(2)
        self._list.setStyleSheet(
            "QListWidget { background: transparent; border: none; outline: none; }"
            "QListWidget::item { background: transparent; border: none; padding: 0px; }"
            "QListWidget::item:selected { background: transparent; }"
            "QListWidget::item:hover { background: transparent; }"
        )
        self._list.setMinimumWidth(300)
        self._list.currentRowChanged.connect(self._show_notice)
        splitter.addWidget(self._list)

        detail = QWidget()
        detail_layout = QVBoxLayout(detail)
        detail_layout.setContentsMargins(8, 0, 0, 0)
        self._title_label = QLabel()
        self._title_label.setWordWrap(True)
        self._title_label.setStyleSheet("font-size: 16px; font-weight: 600;")
        detail_layout.addWidget(self._title_label)
        self._meta_label = QLabel()
        self._meta_label.setStyleSheet("color: gray;")
        detail_layout.addWidget(self._meta_label)
        self._body = QTextBrowser()
        self._body.setOpenExternalLinks(False)
        self._body.anchorClicked.connect(self._open_body_link)
        detail_layout.addWidget(self._body, 1)
        splitter.addWidget(detail)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        layout.addWidget(splitter, 1)

        buttons = QHBoxLayout()
        self._refresh_btn = QPushButton(tr("重新获取"))
        self._refresh_btn.clicked.connect(self.refresh)
        self._refresh_btn.setVisible(allow_refresh)
        buttons.addWidget(self._refresh_btn)
        self._details_btn = QPushButton(tr("查看详情"))
        self._details_btn.clicked.connect(self._open_details)
        buttons.addWidget(self._details_btn)
        buttons.addStretch()
        close_btn = QPushButton(tr("关闭"))
        close_btn.clicked.connect(self.accept)
        buttons.addWidget(close_btn)
        apply_button_style(self._refresh_btn, self._details_btn)
        apply_button_style(close_btn, variant="neutral")
        layout.addLayout(buttons)

    def set_manifest(
        self,
        manifest: AnnouncementManifest | None,
        notices: tuple[Announcement, ...] | None = None,
    ) -> None:
        """替换窗口内容；``notices`` 用于启动时只展示匹配公告。"""
        self._manifest = manifest
        self._notices_override = notices
        self._list.clear()

        if manifest is None:
            self._status_label.setText(tr("尚未获取到公告，点击“重新获取”进行同步。"))
            self._clear_detail(tr("暂无公告"))
            return

        shown = notices if notices is not None else tuple(
            notice for notice in manifest.notices if notice.active)
        updated = self._format_date(manifest.updated_at)
        status = tr("公告版本 {version}").format(version=manifest.notice_version)
        if updated:
            status += " · " + tr("更新于 {date}").format(date=updated)
        self._status_label.setText(status)

        for notice in shown:
            level = tr(_LEVEL_LABELS.get(notice.level, "通知"))
            item = QListWidgetItem(f"[{level}] {notice.title}")
            item.setData(0x0100, notice)
            self._list.addItem(item)

        if self._list.count():
            self._list.setCurrentRow(0)
        else:
            self._clear_detail(tr("暂无公告"))

    def _clear_detail(self, message: str) -> None:
        self._title_label.setText(message)
        self._meta_label.clear()
        self._body.clear()
        self._details_btn.setEnabled(False)

    def _show_notice(self, row: int) -> None:
        item = self._list.item(row)
        if item is None:
            self._clear_detail(tr("暂无公告"))
            return
        notice = item.data(0x0100)
        if not isinstance(notice, Announcement):
            self._clear_detail(tr("暂无公告"))
            return
        self._title_label.setText(notice.title)
        level = tr(_LEVEL_LABELS.get(notice.level, "通知"))
        date = self._format_date(notice.published_at)
        self._meta_label.setText(" · ".join(part for part in (level, date) if part))
        self._body.setMarkdown(notice.body)
        self._details_btn.setEnabled(bool(notice.url))

    def _selected_notice(self) -> Announcement | None:
        item = self._list.currentItem()
        if item is None:
            return None
        notice = item.data(0x0100)
        return notice if isinstance(notice, Announcement) else None

    def _open_details(self) -> None:
        notice = self._selected_notice()
        if notice is not None and notice.url:
            QDesktopServices.openUrl(QUrl(notice.url))

    @staticmethod
    def _open_body_link(url: QUrl) -> None:
        """正文中的链接也只允许用户主动打开 HTTPS 地址。"""
        if url.scheme().lower() == "https" and url.host():
            QDesktopServices.openUrl(url)

    def _update_refresh_access(self) -> bool:
        from ...core.telemetry.consent import is_offline_mode
        allowed = not is_offline_mode()
        self._refresh_btn.setEnabled(allowed)
        self._refresh_btn.setToolTip("" if allowed else tr("离线模式下可查看缓存，暂不联网刷新"))
        return allowed

    def refresh(self) -> None:
        """异步刷新公告；失败时保留现有缓存内容。"""
        if not self._async_scope.is_alive() or self._async_scope.has_active("refresh"):
            return
        if not self._update_refresh_access():
            self._status_label.setText(tr("当前为离线模式，仅显示本地公告缓存"))
            return
        self._refresh_btn.setEnabled(False)
        self._refresh_btn.setText(tr("获取中..."))
        self._status_label.setText(tr("正在获取公告..."))
        cached = announcement.load_cached_manifest()
        etag = announcement.get_cached_etag()

        def _fetch() -> AnnouncementFetchResult:
            return announcement.fetch_announcement_manifest(etag=etag, cached=cached)

        def _on_error(exc: Exception) -> None:
            if isinstance(exc, announcement.AnnouncementNetworkError):
                logger.warning(str(exc))
                self._on_refresh_error(str(exc))
            else:
                logger.warning(f"[公告] 获取失败: {exc}")
                self._on_refresh_error(tr("获取公告失败: {error}").format(error=exc))

        self._async_scope.run(
            _fetch,
            on_success=self._on_refresh_finished,
            on_error=_on_error,
            key="refresh",
            lane="network",
            dedup_key="announcement:manifest",
        )

    def _on_refresh_finished(self, result: AnnouncementFetchResult) -> None:
        cache_manifest(result.manifest, result.etag)
        self._update_refresh_access()
        self._refresh_btn.setText(tr("重新获取"))
        self.set_manifest(result.manifest)

    def _on_refresh_error(self, message: str) -> None:
        self._update_refresh_access()
        self._refresh_btn.setText(tr("重新获取"))
        if self._manifest is None:
            self._status_label.setText(message)
        else:
            self._status_label.setText(tr("获取失败，当前显示上次缓存：{error}").format(
                error=message))
    @staticmethod
    def _format_date(value: str) -> str:
        if not value:
            return ""
        try:
            return datetime.fromisoformat(
                value.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M")
        except ValueError:
            return value

