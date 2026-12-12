"""「我的反馈」独立对话框：查看自己的工单、官方回复，并向原工单补传或补充说明。"""
from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from loguru import logger
from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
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
from ..background import dialog_thread_host
from ..widgets.button_styles import apply_button_style, apply_compact_button_style
from .diagnostic_picker import DiagnosticBundlePickerDialog

STATUS_LABELS = {
    "new": "已提交，等待处理",
    "triaged": "处理中（含已确认并进入排期）",
    "need_info": "待你补充信息",
    "fixed": "已处理",
    "declined": "已关闭",
}


class _LoadThread(QThread):
    finished_ok = pyqtSignal(object, object)  # items, unread
    failed = pyqtSignal(str)

    def run(self):
        try:
            receipts = feedback_receipts.receipt_payloads()
            items = feedback_client.list_my_feedback(receipts=receipts)
            unread = feedback_client.unread_my_feedback(receipts=receipts)
            self.finished_ok.emit(items, unread)
        except feedback_client.FeedbackError as error:
            self.failed.emit(str(error))
        except Exception as error:  # noqa: BLE001 — 线程边界
            logger.exception("加载我的反馈失败")
            self.failed.emit(tr("加载失败：{error}").format(error=error))


class _DetailThread(QThread):
    finished_ok = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, feedback_id: str, ticket: str, parent=None):
        super().__init__(parent)
        self._feedback_id = feedback_id
        self._ticket = ticket

    def run(self):
        try:
            data = feedback_client.get_my_feedback(self._feedback_id, ticket=self._ticket)
            self.finished_ok.emit(data)
        except feedback_client.FeedbackError as error:
            self.failed.emit(str(error))
        except Exception as error:  # noqa: BLE001
            logger.exception("读取反馈详情失败")
            self.failed.emit(tr("加载失败：{error}").format(error=error))


class _WorkThread(QThread):
    finished_ok = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, worker, parent=None):
        super().__init__(parent)
        self._worker = worker

    def run(self):
        try:
            self.finished_ok.emit(self._worker())
        except feedback_client.FeedbackError as error:
            self.failed.emit(str(error))
        except Exception as error:  # noqa: BLE001
            logger.exception("反馈操作失败")
            self.failed.emit(tr("操作失败：{error}").format(error=error))


class MyFeedbackDialog(QDialog):
    """帮助菜单下的独立「我的反馈」窗口，不塞进提交对话框。"""

    def __init__(self, parent=None, *, attach_session: Path | None = None,
                 focus_id: str = "", diagnostics=None, dump_root: Path | None = None):
        super().__init__(parent)
        self.setWindowTitle(tr("我的反馈"))
        self.resize(900, 560)
        self.setMinimumSize(720, 460)
        self._attach_session = Path(attach_session) if attach_session else None
        self._focus_id = focus_id
        self._diagnostics = diagnostics
        self._dump_root = Path(dump_root) if dump_root else default_diagnostics_dump_root()
        self._items: list[dict] = []
        self._detail: dict | None = None
        self._current_id = ""
        self._closing = False
        self._thread: QThread | None = None
        self._threads: set[QThread] = set()
        self._thread_slots: dict[QThread, list[tuple[Any, Any]]] = {}
        # 兜底：若未经 done() 直接被父窗口或 sip.delete 销毁，仍必须在析构时断开回调。
        self.destroyed.connect(
            lambda _obj=None, slots=self._thread_slots, threads=self._threads: _disconnect_all_threads(
                slots, threads
            )
        )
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

    def _start_thread(
        self,
        thread: _LoadThread | _DetailThread | _WorkThread,
        *,
        primary: bool = True,
        on_ok=None,
        on_fail=None,
    ) -> None:
        """统一托管后台线程：挂在长生命周期宿主下，关闭时只断回调不杀线程。"""
        slots: list[tuple[Any, Any]] = []
        if on_ok is not None:
            sig_ok = thread.finished_ok
            sig_ok.connect(on_ok)
            slots.append((sig_ok, on_ok))
        if on_fail is not None:
            sig_fail = thread.failed
            sig_fail.connect(on_fail)
            slots.append((sig_fail, on_fail))

        def on_done() -> None:
            self._on_thread_finished(thread)

        thread.finished.connect(on_done)
        slots.append((thread.finished, on_done))
        # deleteLater 不进断开列表：对话框先关掉后，线程仍需在真正退出时自删。
        thread.finished.connect(thread.deleteLater)
        self._threads.add(thread)
        self._thread_slots[thread] = slots
        if primary:
            self._thread = thread
        thread.start()

    def _on_error(self, message: str) -> None:
        if self._closing:
            return
        self._set_status(message, error=True)

    def _detach_threads(self) -> None:
        self._closing = True
        _disconnect_all_threads(self._thread_slots, self._threads)
        self._thread = None

    def done(self, result: int) -> None:  # noqa: N802 - Qt API
        self._detach_threads()
        super().done(result)

    def refresh(self) -> None:
        if self._closing:
            return
        if self._thread is not None and self._thread.isRunning():
            return
        self._set_status(tr("正在加载…"))
        thread = _LoadThread(dialog_thread_host(self))
        self._start_thread(
            thread,
            primary=True,
            on_ok=lambda items, unread, _t=thread: self._on_loaded(
                items, unread, source_thread=_t
            ),
            on_fail=self._on_error,
        )

    def _on_thread_finished(self, thread: QThread | None = None) -> None:
        if thread is not None:
            self._threads.discard(thread)
            self._thread_slots.pop(thread, None)
            if self._thread is thread:
                self._thread = None
            return
        self._thread = None

    def _on_loaded(self, items, unread, *, source_thread: QThread | None = None) -> None:
        if self._closing:
            return
        self._items = items if isinstance(items, list) else []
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
            title = str(item.get("title") or "")
            status = STATUS_LABELS.get(str(item.get("status") or ""), str(item.get("status") or ""))
            unread_n = int(item.get("unread_replies") or unread_map.get(fid) or 0)
            label = f"{fid}  {title}"
            if unread_n:
                label = tr("● {label}（{n} 条未读）").format(label=label, n=unread_n)
            label = f"{label}\n{tr(status)}"
            entry = QListWidgetItem(label)
            entry.setData(Qt.ItemDataRole.UserRole, fid)
            self._list.addItem(entry)
            if fid == focus:
                focus_row = index
        self._set_status(tr("共 {n} 条反馈").format(n=len(self._items)) if self._items else tr("还没有可查看的反馈"))
        if self._items:
            # 列表已出结果，先让位给随后的详情请求，避免 _LoadThread.finished 尚未到达时被误判为仍在忙。
            if source_thread is not None and self._thread is source_thread:
                self._thread = None
            self._list.setCurrentRow(focus_row)
        if self._attach_session is not None and self._items:
            # 从任务诊断「补传到已有反馈」进来时，提示用户选一条再补传。
            self._set_status(tr("已准备诊断包，请选择要补传的反馈后点击「补传诊断包」。"))

    def _on_select(self, current: QListWidgetItem | None, _previous=None) -> None:
        if self._closing:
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
        if self._closing or not self._current_id:
            return
        if self._thread is not None and self._thread.isRunning():
            return
        ticket = self._current_ticket()
        self._set_status(tr("正在加载详情…"))
        thread = _DetailThread(self._current_id, ticket, dialog_thread_host(self))
        self._start_thread(
            thread,
            primary=True,
            on_ok=self._on_detail,
            on_fail=self._on_error,
        )

    def _on_detail(self, data) -> None:
        if self._closing:
            return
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
        if self._closing:
            return
        fb = data.get("feedback") or {}
        fid = str(fb.get("id") or self._current_id)
        replies = [item.get("id") for item in (data.get("replies") or []) if isinstance(item, dict) and item.get("id") and not item.get("withdrawn")]
        last = str(replies[-1] if replies else "")
        if fid:
            feedback_receipts.mark_local_read(fid, last)
        ticket = self._current_ticket()
        if not fid:
            return

        def work():
            return feedback_client.mark_my_feedback_read(fid, ticket=ticket, reply_ids=replies)

        thread = _WorkThread(work, dialog_thread_host(self))
        self._start_thread(thread, primary=False)

    def _add_receipt(self) -> None:
        if self._closing:
            return
        if self._thread is not None and self._thread.isRunning():
            return
        fid = self._id_edit.text().strip()
        ticket = self._ticket_edit.text().strip()
        if not fid or not ticket:
            self._set_status(tr("请同时填写编号和凭据"), error=True)
            return

        def work():
            return feedback_client.get_my_feedback(fid, ticket=ticket)

        self._set_status(tr("正在校验凭据…"))
        thread = _WorkThread(work, dialog_thread_host(self))
        self._start_thread(
            thread,
            primary=True,
            on_ok=lambda data, _t=thread: self._on_receipt_added(
                fid, ticket, data, source_thread=_t
            ),
            on_fail=self._on_error,
        )

    def _on_receipt_added(
        self,
        fid: str,
        ticket: str,
        data,
        *,
        source_thread: QThread | None = None,
    ) -> None:
        if self._closing:
            return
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
        if source_thread is not None and self._thread is source_thread:
            self._thread = None
        self.refresh()

    def _submit_supplement(self) -> None:
        if self._closing:
            return
        if self._thread is not None and self._thread.isRunning():
            return
        text = self._supplement_edit.toPlainText().strip()
        if not self._current_id or not text:
            self._set_status(tr("请先填写补充说明"), error=True)
            return
        fid = self._current_id
        ticket = self._current_ticket()

        def work():
            return feedback_client.add_my_supplement(fid, text, ticket=ticket)

        self._set_status(tr("正在提交补充说明…"))
        thread = _WorkThread(work, dialog_thread_host(self))
        self._start_thread(
            thread,
            primary=True,
            on_ok=lambda data, _t=thread: self._on_supplement_done(
                data, source_thread=_t
            ),
            on_fail=self._on_error,
        )

    def _on_supplement_done(
        self,
        _data,
        *,
        source_thread: QThread | None = None,
    ) -> None:
        if self._closing:
            return
        self._supplement_edit.clear()
        self._set_status(tr("补充说明已提交"))
        if source_thread is not None and self._thread is source_thread:
            self._thread = None
        self._load_detail()

    def _claim(self) -> None:
        if self._closing:
            return
        fid = self._current_id
        ticket = self._current_ticket()
        if not fid or not ticket:
            self._set_status(tr("这条反馈没有保存在本机的凭据，无法归户"), error=True)
            return

        def work():
            return feedback_client.claim_my_feedback(fid, ticket)

        thread = _WorkThread(work, dialog_thread_host(self))
        self._start_thread(
            thread,
            primary=False,
            on_ok=self._on_claimed,
            on_fail=self._on_error,
        )

    def _on_claimed(self, _data) -> None:
        if self._closing:
            return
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
        if self._closing or not self._current_id:
            return
        if self._thread is not None and self._thread.isRunning():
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
        thread = _WorkThread(work, dialog_thread_host(self))
        self._start_thread(
            thread,
            primary=True,
            on_ok=lambda _data, _t=thread: self._on_attached(source_thread=_t),
            on_fail=self._on_error,
        )

    def _on_attached(self, *, source_thread: QThread | None = None) -> None:
        if self._closing:
            return
        self._set_status(tr("诊断包已补传到 {id}").format(id=self._current_id))
        if source_thread is not None and self._thread is source_thread:
            self._thread = None
        self._load_detail()


def _disconnect_all_threads(
    thread_slots: dict[QThread, list[tuple[Any, Any]]],
    threads: set[QThread],
) -> None:
    for thread in tuple(threads):
        for signal, slot in thread_slots.pop(thread, ()):
            try:
                signal.disconnect(slot)
            except (RuntimeError, TypeError):
                pass
    threads.clear()
    thread_slots.clear()


def _escape(value: object) -> str:
    text = "" if value is None else str(value)
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
