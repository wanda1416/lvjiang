"""「我的反馈」独立对话框：查看自己的工单、官方回复，并向原工单补传或补充说明。"""
from __future__ import annotations

import tempfile
from pathlib import Path

from loguru import logger
from PyQt6.QtCore import QRect, QRectF, QSize, Qt
from PyQt6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from ...core.feedback import KIND_BY_KEY
from ...core.feedback import client as feedback_client
from ...core.feedback import receipts as feedback_receipts
from ...i18n import tr
from ...runtime.task_diagnostics_bundle import (
    inspect_session,
    pack_diagnostic_session,
)
from ...runtime.task_diagnostics_dump import default_diagnostics_dump_root
from ..async_ops import AsyncTaskScope
from ..widgets.button_styles import apply_button_style, apply_compact_button_style
from ..widgets.theme import current_tokens
from .diagnostic_picker import DiagnosticBundlePickerDialog

STATUS_LABELS = {
    "new": "已提交，等待处理",
    "triaged": "处理中（含已确认并进入排期）",
    "need_info": "待你补充信息",
    "fixed": "已处理",
    "declined": "已关闭",
}


class _FeedbackListDelegate(QStyledItemDelegate):
    """「我的反馈」左侧列表的双行圆角卡片委托。"""

    _CARD_HEIGHT = 62
    _META_ROLE = Qt.ItemDataRole.UserRole + 1

    def sizeHint(self, option: QStyleOptionViewItem, index) -> QSize:  # noqa: N802
        return QSize(0, self._CARD_HEIGHT)

    def paint(self, painter: QPainter | None, option: QStyleOptionViewItem, index) -> None:  # noqa: N802
        if painter is None:
            return
        meta = index.data(self._META_ROLE)
        if not isinstance(meta, dict):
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
        top_h = 22
        bot_h = 19

        # 第一行右侧：未读徽章
        unread_n = int(meta.get("unread") or 0)
        right_edge = inner.right()
        if unread_n > 0:
            badge_text = tr("{n} 未读").format(n=unread_n)
            badge_font = QFont(option.font)
            badge_font.setPointSizeF(8.0)
            badge_fm = QFontMetrics(badge_font)
            badge_w = badge_fm.horizontalAdvance(badge_text) + 12
            badge_rect = QRectF(right_edge - badge_w, inner.top() + 2, badge_w, 18)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(t.danger_surface))
            painter.drawRoundedRect(badge_rect, 9.0, 9.0)
            painter.setFont(badge_font)
            painter.setPen(QColor(t.danger))
            painter.drawText(badge_rect, int(Qt.AlignmentFlag.AlignCenter), badge_text)
            right_edge = int(badge_rect.left() - 8)

        # 第一行左侧：反馈标题
        title_text = str(meta.get("title") or meta.get("id") or "")
        title_font = QFont(option.font)
        title_font.setPointSizeF(9.5)
        title_font.setWeight(
            QFont.Weight.DemiBold if (selected or unread_n > 0) else QFont.Weight.Normal
        )
        title_fm = QFontMetrics(title_font)
        max_title_w = max(40, right_edge - inner.left())
        elided_title = title_fm.elidedText(
            title_text, Qt.TextElideMode.ElideRight, max_title_w
        )
        painter.setFont(title_font)
        painter.setPen(QColor(t.text))
        painter.drawText(
            QRect(inner.left(), inner.top(), max_title_w, top_h),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            elided_title,
        )

        # 第二行右侧：状态胶囊
        status_text = str(meta.get("status") or "")
        status_key = str(meta.get("status_key") or "")
        bot_right = inner.right()
        if status_text:
            st_font = QFont(option.font)
            st_font.setPointSizeF(8.0)
            st_fm = QFontMetrics(st_font)
            st_w = st_fm.horizontalAdvance(status_text) + 12
            st_rect = QRectF(bot_right - st_w, inner.bottom() - bot_h + 1, st_w, 18)
            if status_key in ("resolved", "closed"):
                bg, fg = t.success_surface, t.success
            elif status_key in ("in_progress", "triaged", "replied"):
                bg, fg = t.info_surface, t.info
            else:
                bg, fg = t.surface_alt, t.text_muted
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(bg))
            painter.drawRoundedRect(st_rect, 4.0, 4.0)
            painter.setFont(st_font)
            painter.setPen(QColor(fg))
            painter.drawText(st_rect, int(Qt.AlignmentFlag.AlignCenter), status_text)
            bot_right = int(st_rect.left() - 8)

        # 第二行左侧：工单 ID
        fid_text = str(meta.get("id") or "")
        id_font = QFont(option.font)
        id_font.setPointSizeF(8.5)
        id_fm = QFontMetrics(id_font)
        max_id_w = max(40, bot_right - inner.left())
        elided_id = id_fm.elidedText(fid_text, Qt.TextElideMode.ElideRight, max_id_w)
        painter.setFont(id_font)
        painter.setPen(QColor(t.text_muted))
        painter.drawText(
            QRect(inner.left(), inner.bottom() - bot_h, max_id_w, bot_h),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            elided_id,
        )
        painter.restore()


class MyFeedbackDialog(QDialog):
    """帮助菜单下的独立「我的反馈」窗口，不塞进提交对话框。"""

    def __init__(self, parent=None, *, attach_session: Path | None = None,
                 focus_id: str = "", diagnostics=None, dump_root: Path | None = None):
        super().__init__(parent)
        self.setWindowTitle(tr("我的反馈"))
        self.resize(1080, 720)
        self.setMinimumSize(840, 580)
        self._attach_session = Path(attach_session) if attach_session else None
        self._focus_id = focus_id
        self._diagnostics = diagnostics
        self._dump_root = Path(dump_root) if dump_root else default_diagnostics_dump_root()
        self._items: list[dict] = []
        self._detail: dict | None = None
        self._current_id = ""
        self._unread_by_id: dict[str, int] = {}
        self._list_loaded = False
        self._async_scope = AsyncTaskScope(self)
        self._build_ui()
        self.refresh()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(8)

        hint = QLabel(tr(
            "登录后可查看账号名下的反馈；本机提交过的也会出现在这里。"
            "跨设备匿名查阅请填写编号和提交凭据。请妥善保存凭据，丢失后无法仅凭邮箱找回。"
        ))
        hint.setWordWrap(True)
        layout.addWidget(hint)

        cred = QHBoxLayout()
        self._id_edit = QLineEdit()
        self._id_edit.setPlaceholderText(tr("反馈编号，例如 F-20260101-abcd1234"))
        self._ticket_edit = QLineEdit()
        self._ticket_edit.setPlaceholderText(tr("提交时得到的凭据"))
        self._ticket_edit.setEchoMode(QLineEdit.EchoMode.Password)
        add_btn = QPushButton(tr("添加凭据"))
        add_btn.clicked.connect(self._add_receipt)
        apply_compact_button_style(add_btn, variant="action")
        refresh_btn = QPushButton(tr("刷新"))
        refresh_btn.clicked.connect(self.refresh)
        apply_compact_button_style(refresh_btn, variant="neutral")
        cred.addWidget(self._id_edit, 2)
        cred.addWidget(self._ticket_edit, 2)
        cred.addWidget(add_btn)
        cred.addWidget(refresh_btn)
        layout.addLayout(cred)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        self._list = QListWidget()
        self._list.setItemDelegate(_FeedbackListDelegate(self._list))
        self._list.setFrameShape(QFrame.Shape.NoFrame)
        self._list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._list.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self._list.setMouseTracking(True)
        self._list.setSpacing(2)
        self._list.setMinimumWidth(290)
        self._list.setStyleSheet(
            "QListWidget { background: transparent; border: none; outline: none; }"
            "QListWidget::item { background: transparent; border: none; padding: 0px; }"
            "QListWidget::item:selected { background: transparent; }"
            "QListWidget::item:hover { background: transparent; }"
        )
        self._list.currentItemChanged.connect(self._on_select)
        splitter.addWidget(self._list)

        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(8, 0, 0, 0)
        self._detail_view = QTextBrowser()
        self._detail_view.setOpenExternalLinks(False)
        right_layout.addWidget(self._detail_view, 1)

        self._supplement_edit = QPlainTextEdit()
        self._supplement_edit.setPlaceholderText(tr("补充说明（每条最多 1000 字，每票最多 5 条）"))
        self._supplement_edit.setFixedHeight(70)
        right_layout.addWidget(self._supplement_edit)

        buttons = QHBoxLayout()
        self._attach_btn = QPushButton(tr("补传诊断包"))
        self._attach_btn.clicked.connect(self._attach_package)
        apply_button_style(self._attach_btn, variant="action")
        self._supplement_btn = QPushButton(tr("提交补充说明"))
        self._supplement_btn.clicked.connect(self._submit_supplement)
        apply_button_style(self._supplement_btn, variant="neutral")
        self._claim_btn = QPushButton(tr("归到当前账号"))
        self._claim_btn.clicked.connect(self._claim)
        apply_button_style(self._claim_btn, variant="neutral")
        buttons.addWidget(self._attach_btn)
        buttons.addWidget(self._supplement_btn)
        buttons.addWidget(self._claim_btn)
        buttons.addStretch()
        right_layout.addLayout(buttons)

        self._status = QLabel("")
        self._status.setWordWrap(True)
        right_layout.addWidget(self._status)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 2)
        layout.addWidget(splitter, 1)

        self._set_actions_enabled(False)

    def _set_actions_enabled(self, enabled: bool) -> None:
        self._attach_btn.setEnabled(enabled)
        self._supplement_btn.setEnabled(enabled)
        self._claim_btn.setEnabled(enabled and bool(self._current_ticket()))

    def _current_ticket(self) -> str:
        if not self._current_id:
            return ""
        return feedback_receipts.ticket_for(self._current_id)

    def _set_status(self, text: str, *, error: bool = False) -> None:
        self._status.setText(text)
        self._status.setStyleSheet("color: #c0392b;" if error else "color: palette(mid);")

    def _on_error(self, exc: Exception, *, fallback_prefix: str = "操作失败") -> None:
        if isinstance(exc, feedback_client.FeedbackError):
            self._set_status(str(exc), error=True)
        else:
            logger.warning("{}: {}", fallback_prefix, exc)
            self._set_status(
                tr(f"{fallback_prefix}：{{error}}").format(error=exc),
                error=True,
            )

    def refresh(self) -> None:
        if not self._async_scope.is_alive() or self._async_scope.has_active("list"):
            return
        self._set_status(tr("正在加载…"))

        def _work():
            receipts = feedback_receipts.receipt_payloads()
            items = feedback_client.list_my_feedback(receipts=receipts)
            unread = feedback_client.unread_my_feedback(receipts=receipts)
            return items, unread

        self._async_scope.run(
            _work,
            on_success=lambda res: self._on_loaded(res[0], res[1]),
            on_error=lambda exc: self._on_error(exc, fallback_prefix="加载失败"),
            key="list",
            lane="network",
        )

    def remaining_unread(self) -> int | None:
        """返回列表加载后剩余未读回复总数；未完成加载时返回 None。"""
        if not self._list_loaded:
            return None
        return sum(max(0, int(v)) for v in self._unread_by_id.values())

    def remaining_receipt_unread(self) -> int | None:
        """返回列表加载后本机回执对应的剩余未读回复数；未完成加载时返回 None。"""
        if not self._list_loaded:
            return None
        receipt_ids = {
            str(item.get("id") or "")
            for item in feedback_receipts.load_receipts()
            if item.get("id")
        }
        if not receipt_ids:
            return 0
        return sum(
            max(0, int(count))
            for fid, count in self._unread_by_id.items()
            if fid in receipt_ids
        )

    def _format_list_label(self, item: dict, unread_n: int) -> str:
        fid = str(item.get("id") or "")
        title = str(item.get("title") or "")
        status = STATUS_LABELS.get(str(item.get("status") or ""), str(item.get("status") or ""))
        label = f"{fid}  {title}"
        if unread_n:
            label = tr("● {label}（{n} 条未读）").format(label=label, n=unread_n)
        return f"{label}\n{tr(status)}"

    def _on_loaded(self, items, unread) -> None:
        self._items = items if isinstance(items, list) else []
        self._unread_by_id = {}
        self._list_loaded = True
        unread_map = {}
        if isinstance(unread, dict):
            for entry in unread.get("items") or []:
                if isinstance(entry, dict) and entry.get("id"):
                    unread_map[entry["id"]] = int(entry.get("unread_replies") or 0)
        self._list.clear()
        focus = self._focus_id
        focus_row = 0
        for index, item in enumerate(self._items):
            fid = str(item.get("id") or "")
            unread_n = int(item.get("unread_replies") or unread_map.get(fid) or 0)
            self._unread_by_id[fid] = max(0, unread_n)
            status_key = str(item.get("status") or "")
            status_text = tr(STATUS_LABELS.get(status_key, status_key))
            title_text = str(item.get("title") or "")
            entry = QListWidgetItem(self._format_list_label(item, unread_n))
            entry.setData(Qt.ItemDataRole.UserRole, fid)
            entry.setData(
                _FeedbackListDelegate._META_ROLE,
                {
                    "id": fid,
                    "title": title_text,
                    "status": status_text,
                    "status_key": status_key,
                    "unread": unread_n,
                },
            )
            entry.setToolTip(f"{fid}  {title_text}\n{status_text}")
            self._list.addItem(entry)
            if fid == focus:
                focus_row = index
        self._set_status(tr("共 {n} 条反馈").format(n=len(self._items)) if self._items else tr("还没有可查看的反馈"))
        if self._items:
            self._list.setCurrentRow(focus_row)
        if self._attach_session is not None and self._items:
            # 从任务诊断「补传到已有反馈」进来时，提示用户选一条再补传。
            self._set_status(tr("已准备诊断包，请选择要补传的反馈后点击「补传诊断包」。"))

    def _on_select(self, current: QListWidgetItem | None, _previous=None) -> None:
        if not self._async_scope.is_alive():
            return
        if current is None:
            self._current_id = ""
            self._detail = None
            self._detail_view.clear()
            self._set_actions_enabled(False)
            return
        self._current_id = str(current.data(Qt.ItemDataRole.UserRole) or "")
        self._load_detail()

    def _load_detail(self) -> None:
        if not self._async_scope.is_alive() or not self._current_id:
            return
        fid = self._current_id
        ticket = self._current_ticket()
        self._set_status(tr("正在加载详情…"))
        self._async_scope.run(
            lambda: feedback_client.get_my_feedback(fid, ticket=ticket),
            on_success=self._on_detail,
            on_error=lambda exc: self._on_error(exc, fallback_prefix="加载失败"),
            key="detail",
            lane="network",
        )

    def _on_detail(self, data) -> None:
        if not isinstance(data, dict):
            self._set_status(tr("详情格式不正确"), error=True)
            return
        self._detail = data
        fb = data.get("feedback") or {}
        kind_key = str(fb.get("kind") or "")
        kind = KIND_BY_KEY.get(kind_key)
        kind_label = tr(kind.label) if kind is not None else kind_key
        status_key = str(fb.get("status") or "")
        status = STATUS_LABELS.get(status_key, status_key)
        lines = [
            f"<h3>{_escape(fb.get('id', ''))}  {_escape(fb.get('title', ''))}</h3>",
            f"<p>{tr('类型')}：{_escape(kind_label)}　{tr('状态')}：{_escape(tr(status))}<br/>"
            f"{tr('提交时间')}：{_escape(fb.get('created_at', ''))}</p>",
            f"<p><b>{tr('描述')}</b><br/>{_escape(fb.get('body', '')).replace(chr(10), '<br/>')}</p>",
        ]
        attachments = data.get("attachments") or []
        if attachments:
            rows = []
            for att in attachments:
                if not isinstance(att, dict):
                    continue
                extra = []
                if att.get("kind") == "diagnostic_bundle":
                    if att.get("package_complete"):
                        extra.append(tr("已完整"))
                    elif att.get("package_expired"):
                        extra.append(tr("已过期"))
                    else:
                        extra.append(tr("未传完"))
                    if att.get("package_type"):
                        extra.append(str(att["package_type"]))
                rows.append(f"{att.get('kind', '')} {_escape(att.get('name', ''))} {' '.join(extra)}")
            lines.append(f"<p><b>{tr('附件')}</b><br/>" + "<br/>".join(rows) + "</p>")
        else:
            declared = int(fb.get("attachment_declared") or 0)
            lines.append(f"<p><b>{tr('附件')}</b>：{tr('无') if not declared else tr('尚未传完')}</p>")

        replies = data.get("replies") or []
        lines.append(f"<p><b>{tr('官方回复')}</b></p>")
        if not replies:
            lines.append(f"<p>{tr('暂无官方回复')}</p>")
        for reply in replies:
            if not isinstance(reply, dict):
                continue
            source = reply.get("source") or ("自动回复" if reply.get("author_type") == "agent" else "人工")
            if reply.get("withdrawn"):
                lines.append(
                    f"<p><i>{_escape(reply.get('created_at', ''))} · {tr(source)} · {tr('已撤回')}</i><br/>"
                    f"{tr('这条回复已撤回，不再作为有效答复。')}</p>"
                )
            else:
                body = _escape(reply.get("body") or "").replace(chr(10), "<br/>")
                lines.append(
                    f"<p>{_escape(reply.get('created_at', ''))} · {tr(source)}<br/>{body}</p>"
                )

        supplements = data.get("supplements") or []
        if supplements:
            lines.append(f"<p><b>{tr('补充说明')}</b></p>")
            for item in supplements:
                if isinstance(item, dict):
                    lines.append(
                        f"<p>{_escape(item.get('created_at', ''))}<br/>"
                        f"{_escape(item.get('body', '')).replace(chr(10), '<br/>')}</p>"
                    )
        self._detail_view.setHtml("\n".join(lines))
        can_supplement = bool(data.get("can_supplement", True))
        self._set_actions_enabled(True)
        self._supplement_btn.setEnabled(can_supplement)
        self._set_status(tr("已加载 {id}").format(id=fb.get("id", "")))
        self._mark_read(data)

    def _mark_read(self, data: dict) -> None:
        if not self._async_scope.is_alive():
            return
        fb = data.get("feedback") or {}
        fid = str(fb.get("id") or self._current_id)
        replies: list[str] = [
            str(item.get("id"))
            for item in (data.get("replies") or [])
            if isinstance(item, dict) and item.get("id") and not item.get("withdrawn")
        ]
        last = str(replies[-1] if replies else "")
        if fid:
            feedback_receipts.mark_local_read(fid, last)
            self._unread_by_id[fid] = 0
            for index, item in enumerate(self._items):
                if str(item.get("id") or "") == fid:
                    item["unread_replies"] = 0
                    list_item = self._list.item(index)
                    if list_item is not None:
                        list_item.setText(self._format_list_label(item, 0))
                    break
        ticket = self._current_ticket()
        if not fid:
            return

        try:
            from ..users.account_dialog import account_holder
            account_holder().mark_feedback_read_async(fid, ticket=ticket, reply_ids=replies)
        except Exception:  # noqa: BLE001 — 独立单测未初始化账户服务时回落到对话框作用域
            self._async_scope.run(
                lambda: feedback_client.mark_my_feedback_read(fid, ticket=ticket, reply_ids=replies),
                key=f"mark_read:{fid}",
                lane="network",
            )

    def _add_receipt(self) -> None:
        if not self._async_scope.is_alive() or self._async_scope.has_active("action"):
            return
        fid = self._id_edit.text().strip()
        ticket = self._ticket_edit.text().strip()
        if not fid or not ticket:
            self._set_status(tr("请同时填写编号和凭据"), error=True)
            return

        self._set_status(tr("正在校验凭据…"))
        self._async_scope.run(
            lambda: feedback_client.get_my_feedback(fid, ticket=ticket),
            on_success=lambda data: self._on_receipt_added(fid, ticket, data),
            on_error=self._on_error,
            key="action",
            lane="network",
        )

    def _on_receipt_added(self, fid: str, ticket: str, data) -> None:
        title = ""
        if isinstance(data, dict):
            title = str((data.get("feedback") or {}).get("title") or "")
        feedback_receipts.save_receipt(feedback_id=fid, ticket=ticket, title=title)
        self._ticket_edit.clear()
        self._focus_id = fid
        try:
            feedback_client.claim_my_feedback(fid, ticket)
        except feedback_client.FeedbackError:
            pass
        self.refresh()

    def _submit_supplement(self) -> None:
        if not self._async_scope.is_alive() or self._async_scope.has_active("action"):
            return
        text = self._supplement_edit.toPlainText().strip()
        if not self._current_id or not text:
            self._set_status(tr("请先填写补充说明"), error=True)
            return
        fid = self._current_id
        ticket = self._current_ticket()

        self._set_status(tr("正在提交补充说明…"))
        self._async_scope.run(
            lambda: feedback_client.add_my_supplement(fid, text, ticket=ticket),
            on_success=self._on_supplement_done,
            on_error=self._on_error,
            key="action",
            lane="network",
        )

    def _on_supplement_done(self, _data) -> None:
        self._supplement_edit.clear()
        self._set_status(tr("补充说明已提交"))
        self._load_detail()

    def _claim(self) -> None:
        if not self._async_scope.is_alive():
            return
        fid = self._current_id
        ticket = self._current_ticket()
        if not fid or not ticket:
            self._set_status(tr("这条反馈没有保存在本机的凭据，无法归户"), error=True)
            return

        self._async_scope.run(
            lambda: feedback_client.claim_my_feedback(fid, ticket),
            on_success=self._on_claimed,
            on_error=self._on_error,
            key="claim",
            lane="network",
        )

    def _on_claimed(self, _data) -> None:
        self._set_status(tr("已归到当前账号"))

    def _writing_dir(self) -> Path | None:
        diagnostics = self._diagnostics
        if diagnostics is None:
            return None
        dumper = getattr(diagnostics, "dumper", None)
        if dumper is None or not getattr(dumper, "active", False):
            return None
        session = getattr(dumper, "session_dir", None)
        return Path(session) if session is not None else None

    def _attach_package(self) -> None:
        if not self._async_scope.is_alive() or not self._current_id:
            return
        if self._async_scope.has_active("action"):
            return
        session = self._attach_session
        if session is None:
            picker = DiagnosticBundlePickerDialog(
                dump_root=self._dump_root,
                diagnostics=self._diagnostics,
                parent=self,
            )
            if picker.exec() != QDialog.DialogCode.Accepted:
                return
            session = picker.selected_path()
        if session is None:
            self._set_status(tr("请选择要补传的诊断包"), error=True)
            return
        info = inspect_session(session, writing_dir=self._writing_dir())
        if info is None or info.old_format:
            self._set_status(tr("这是旧格式诊断包，已不再支持上传"), error=True)
            return
        if info.writing or not info.selectable:
            self._set_status(tr("该诊断包仍在写入或无法选择，请待会话结束后再补传"), error=True)
            return
        fid = self._current_id
        ticket = self._current_ticket()
        package_type = info.package_type or ""
        name = f"{session.name}.zip"

        def work():
            with tempfile.TemporaryDirectory(prefix="lvjiang-fb-pack-") as tmp:
                dest = Path(tmp) / name
                pack_diagnostic_session(session, dest)
                feedback_client.upload_diagnostic_package(
                    fid, ticket, dest, seq=0, name=name, package_type=package_type)
            return True

        self._set_status(tr("正在补传诊断包…"))
        self._attach_session = None
        self._async_scope.run(
            work,
            on_success=lambda _data: self._on_attached(),
            on_error=self._on_error,
            key="action",
            lane="network",
        )

    def _on_attached(self) -> None:
        self._set_status(tr("诊断包已补传到 {id}").format(id=self._current_id))
        self._load_detail()

def _escape(value: object) -> str:
    text = "" if value is None else str(value)
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
