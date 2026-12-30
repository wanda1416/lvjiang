"""账户管理对话框 —— 登录、注销、改密码、账号信息与数据同步。

**线程归属**：所有网络操作（登录/恢复/改密/同步）都经由应用级 ``AccountHolder``
持有的 ``AsyncTaskScope`` 提交到 ``core.tasks`` 线程池，对话框只订阅它的信号。
关闭对话框时后台同步继续跑完，结果留在 ``holder`` 里，重新打开即可看到。
"""
from __future__ import annotations

import html
import threading
from datetime import datetime
from typing import Any, Protocol

from loguru import logger
from PyQt6.QtCore import QObject, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QColor, QDesktopServices, QIcon, QPainter, QPen, QPixmap
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ...core.account import ACCOUNT_SERVICE, AccountError, get_session
from ...core.account.service import (
    AUTH_REJECTED_CODES,
    current_instance_id,
    load_profile,
    session_rejection_message,
    set_sync_paused,
    sync_paused,
)
from ...i18n import tr
from ..async_ops import AsyncTaskScope
from ..widgets.button_styles import apply_button_style, apply_dialog_button_box_style
from ..widgets.theme import current_tokens


def _eye_icon(visible: bool) -> QIcon:
    """密码框的小眼睛图标：睁眼（可见）/ 闭眼（隐藏）。

    QStyle 没有内置眼睛图标，字体图标又依赖系统字体，直接画两枚位图最稳。
    """
    pixmap = QPixmap(20, 20)
    pixmap.fill(QColor(0, 0, 0, 0))
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(painter.pen())
    pen.setWidthF(1.4)
    painter.setPen(pen)
    if visible:
        # 睁眼：眼眶椭圆 + 瞳孔
        painter.drawEllipse(2, 5, 16, 10)
        painter.setBrush(painter.pen().brush())
        painter.drawEllipse(8, 8, 4, 4)
    else:
        # 闭眼：一条弯弧
        painter.drawArc(2, 6, 16, 10, 30 * 16, 120 * 16)
    painter.end()
    return QIcon(pixmap)


class PasswordField:
    """密码输入框 + 眼睛图标切换按钮；widget() 返回可直接进表单的容器。"""

    def __init__(self, parent=None):
        self.editor = QLineEdit()
        self.editor.setEchoMode(QLineEdit.EchoMode.Password)
        self.toggle = QToolButton(self.editor)
        self.toggle.setIcon(_eye_icon(False))
        self.toggle.setCheckable(True)
        self.toggle.setAutoRaise(True)
        self.toggle.setFixedWidth(28)
        self.toggle.setToolTip(tr("显示密码"))
        self.toggle.toggled.connect(self._toggle_echo)
        self.host = QWidget(parent)
        row = QHBoxLayout(self.host)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)
        row.addWidget(self.editor, stretch=1)
        row.addWidget(self.toggle)

    def _toggle_echo(self, visible: bool) -> None:
        self.editor.setEchoMode(
            QLineEdit.EchoMode.Normal if visible else QLineEdit.EchoMode.Password)
        self.toggle.setIcon(_eye_icon(visible))
        self.toggle.setToolTip(tr("隐藏密码") if visible else tr("显示密码"))

    def widget(self) -> QWidget:
        return self.host


def readonly_instance() -> bool:
    """只读实例不做任何账号操作（登录态与同步数据只归主实例）。"""
    from ...core.access import is_readonly

    return is_readonly()


def _open_in_browser(url: str) -> None:
    """用系统浏览器打开网页端页面；Qt 失败时退回标准库 webbrowser。"""
    if QDesktopServices.openUrl(QUrl(url)):
        return
    # 兜底：Qt 的 ShellExecute 失败时（如权限上下文不一致），用标准库再试
    import webbrowser

    logger.warning("QDesktopServices.openUrl 失败，改用 webbrowser 打开：{}", url)
    webbrowser.open(url)


#: 只读实例的账户页仍然可看、可手动同步，只是不自动同步、不做账户操作。
READONLY_SYNC_HINT = (
    "只读实例：不会每分钟自动同步，可点「立即同步」；"
    "登录状态与账户操作请在主实例进行")


class _CombinedReport:
    """用户表 + 文档通道 + 总览账本的合并结果。

    界面按「通道 / 上行 / 下行 / 失败」四列展示，不再拼一段长文案：
    多通道拼句既读不出哪一项失败，也把提示、结果、错误混成一坨。
    """

    def __init__(self, documents, profile, users=None, definition=None):
        self.documents = documents
        self.profile = profile
        self.users = users
        self.definition = definition
        self.errors = [*documents.errors, *profile.errors,
                       *(users.errors if users else []),
                       *(definition.errors if definition else [])]

    @staticmethod
    def _count(value) -> int:
        return len(value) if isinstance(value, (list, tuple)) else int(value or 0)

    def rows(self) -> list[tuple[str, int, int, int]]:
        """各通道 ``(名称, 上行, 下行, 失败)``。"""
        definition = self.definition
        if definition is None:
            rows = [(tr("定义"), 0, 0, 0)]
        else:
            rows = [(tr("定义"), self._count(definition.pushed),
                     self._count(definition.pulled), len(definition.errors))]
        if self.users is not None:
            rows.append((tr("用户"), self._count(self.users.pushed),
                         self._count(self.users.pulled), len(self.users.errors)))
        rows.append((tr("文档"), self._count(self.documents.pushed),
                     self._count(self.documents.pulled), len(self.documents.errors)))
        rows.append((tr("总览"), self._count(self.profile.pushed),
                     self._count(self.profile.pulled), len(self.profile.errors)))
        return rows

    def distinct_errors(self) -> list[str]:
        seen: list[str] = []
        for error in self.errors:
            text = str(error).strip()
            if text and text not in seen:
                seen.append(text)
        return seen

    def describe(self) -> str:
        """日志用一行摘要：各通道 上行/下行/失败。"""
        parts = [f"{name} 上行{up} 下行{down}" + (f" 失败{fail}" if fail else "")
                 for name, up, down, fail in self.rows()]
        text = "，".join(parts)
        distinct = self.distinct_errors()
        if distinct:
            text += f"；失败 {len(distinct)} 项（{distinct[0]}…）"
        return text


_RESTORE_RETRY_DELAYS_MS = (15_000, 30_000, 60_000)


def _local_account_snapshot() -> dict:
    profile = load_profile()
    return {
        "login": str(profile.get("login") or ""),
        "display_name": str(profile.get("display_name") or ""),
        "instance_id": str(profile.get("instance_id") or current_instance_id()),
    }


def _split_feedback_unread(
    data: object,
    receipt_ids: set[str],
    *,
    has_token: bool,
) -> tuple[int, int]:
    """把 /api/feedback/mine/unread 返回拆分出总未读数与本机回执未读数。"""
    if not isinstance(data, dict):
        return 0, 0
    total = max(0, int(data.get("count") or 0))
    items = data.get("items")
    if isinstance(items, list) and items:
        receipt_unread = 0
        for entry in items:
            if not isinstance(entry, dict):
                continue
            fid = str(entry.get("id") or "")
            if fid and fid in receipt_ids:
                receipt_unread += max(0, int(entry.get("unread_replies") or 0))
    elif not has_token and receipt_ids:
        receipt_unread = total
    else:
        receipt_unread = 0
    return max(total, receipt_unread), receipt_unread


class AccountHolder(QObject):
    """应用级登录态与后台任务持有者：共享一个 AccountSession，缓存状态。

    主窗口启动时 restore_async() 后台恢复并预取；对话框直接渲染缓存状态。
    所有线程归它所有，因此对话框开合不影响在跑的任务。
    """

    changed = pyqtSignal(object)              # summary dict 或 None
    operation_finished = pyqtSignal(bool, object)   # 登录/登出/改密
    sync_finished = pyqtSignal(bool, object)        # 数据同步
    sync_progress = pyqtSignal(dict)                # 分步进度
    avatars_finished = pyqtSignal(bool, object)     # 手动「同步全部头像」
    admin_feedback_changed = pyqtSignal(int)        # 管理员待确认反馈数（未关闭且尚未确认；非管理员为 0）
    user_feedback_changed = pyqtSignal(int)         # 当前登录账号自己提交的反馈未读官方回复数（与管理员计数独立）
    session_invalidated = pyqtSignal(str)           # 服务端明确拒绝/下线后的提示文案
    _session_rejected_signal = pyqtSignal(str, str)  # 跨线程接收底层 AccountSession 拒签通知

    def __init__(self):
        super().__init__()
        self.session = get_session()
        self.summary: dict | None = None
        self.done = False
        self.local_account: dict | None = None
        self.offline_error: str = ""
        self.session_invalid_notice: str = ""
        self._operation_tag: str = ""
        self._restore_retry_attempts: int = 0
        self._restore_retry_timer = QTimer(self)
        self._restore_retry_timer.setSingleShot(True)
        self._restore_retry_timer.timeout.connect(self._on_restore_retry)
        self.admin_new_feedback: int = 0
        self.admin_urgent_feedback: int = 0
        self.user_feedback_unread: int = 0
        self._user_feedback_generation: int = 0
        self._receipt_feedback_unread: int = 0
        self._user_feedback_checked_once: bool = False
        self._legacy_user_feedback_checked: bool = False
        self.sync_attempted = False
        self.last_sync_report = None
        #: 最近一次同步**成功**的时刻——对话框跨开关期间保留，落「最近同步时间」
        self.last_sync_at: str = ""
        #: 最近一轮同步是否由分钟节拍自动触发——抑制覆盖确认弹窗与红字报错
        self.last_sync_auto = False
        self._async_scope = AsyncTaskScope(self)
        self._sync_cancel = threading.Event()
        # 登录期间两条独立节拍：每分钟自动同步一轮上推新数据；每 10 分钟
        # 心跳一次刷新设备在线（在线窗口 20 分钟，容错两跳，避免无谓消耗）。
        self._sync_timer = QTimer(self)
        self._sync_timer.setInterval(60_000)
        self._sync_timer.timeout.connect(lambda: self.sync_async(auto=True))
        #: 恢复登录态后是否已经补过一次「立即同步」。只补一次：之后交给分钟节拍，
        #: 避免每次 apply()（登录、刷新摘要）都多跑一轮。
        self._startup_sync_done = False
        self._heartbeat_timer = QTimer(self)
        self._heartbeat_timer.setInterval(600_000)
        self._heartbeat_timer.timeout.connect(self._on_heartbeat)
        self._session_rejected_signal.connect(self._handle_session_invalidated)
        self._unobserve_auth_rejected = self.session.observe_auth_rejected(
            self._on_session_rejected
        )
        self.destroyed.connect(self._detach_auth_observer)

    def _detach_auth_observer(self, *_args: object) -> None:
        self._unobserve_auth_rejected()

    def _on_session_rejected(self, code: str, message: str) -> None:
        try:
            self._session_rejected_signal.emit(code, message)
        except RuntimeError:
            pass

    # ─── 状态 ───────────────────────────────────────────

    @property
    def is_logged_in(self) -> bool:
        return self.summary is not None or self.local_account is not None

    @property
    def busy(self) -> bool:
        return self._async_scope.has_active("operation")

    @property
    def syncing_avatars(self) -> bool:
        return self._async_scope.has_active("avatars")

    @property
    def syncing(self) -> bool:
        return self._async_scope.has_active("sync")

    def _stop_restore_retry(self) -> None:
        self._restore_retry_timer.stop()
        self._restore_retry_attempts = 0

    def _schedule_restore_retry(self) -> None:
        delay = _RESTORE_RETRY_DELAYS_MS[
            min(self._restore_retry_attempts, len(_RESTORE_RETRY_DELAYS_MS) - 1)
        ]
        self._restore_retry_attempts += 1
        self._restore_retry_timer.start(delay)

    def _on_restore_retry(self) -> None:
        if (readonly_instance() or self.summary is not None
                or self.local_account is None or self.busy):
            return
        self.restore_async(manual=True)

    def handle_session_invalidated(self, code: str, message: str) -> None:
        """同步服务端会话失效到 UI 持有层（供账户对话框与后台信号共用）。"""
        self._handle_session_invalidated(code, message)

    def _handle_session_invalidated(self, code: str, message: str) -> None:
        text = message or session_rejection_message(code)
        if (
            self.summary is None
            and self.local_account is None
            and self.session_invalid_notice == text
        ):
            return
        self.local_account = None
        self.offline_error = ""
        self._stop_restore_retry()
        self.session_invalid_notice = text
        logger.warning("[account] 登录态已失效（{}）：{}", code or "unknown", text)
        self.apply(None)
        self.session_invalidated.emit(text)

    def apply(self, summary: dict | None) -> None:
        self.done = True
        self.summary = summary
        if summary is not None:
            self._stop_restore_retry()
            self.offline_error = ""
            self.session_invalid_notice = ""
            account = summary.get("account")
            if isinstance(account, dict):
                self.local_account = {
                    "login": str(account.get("login") or ""),
                    "display_name": str(account.get("display_name") or ""),
                    "instance_id": str(summary.get("instance_id") or current_instance_id()),
                }
            else:
                self.local_account = _local_account_snapshot()
        paused = sync_paused()
        readonly = readonly_instance()
        triggered_startup_sync = False
        for timer in (self._sync_timer, self._heartbeat_timer):
            # 暂停同步只停分钟同步节拍；心跳照常（在线状态与同步开关无关）。
            # 只读实例两个节拍都不起：它的节拍与主实例同时跑会让 account.json 的
            # 水位与脏标记互相覆盖。手动「立即同步」不走节拍，不受这里影响。
            run = (summary is not None and not readonly
                   and not (timer is self._sync_timer and paused))
            if run:
                timer.start()
                if timer is self._sync_timer and not self._startup_sync_done:
                    # 启动/恢复登录态后立刻同步一轮：分钟节拍要等满 60 秒才首次
                    # 触发，刚打开客户端的人会以为没在同步。只补这一次。
                    self._startup_sync_done = True
                    triggered_startup_sync = True
                    QTimer.singleShot(0, lambda: self.sync_async(auto=True))
            else:
                timer.stop()
        if summary is not None and not self._user_feedback_checked_once:
            from ...core.sync.initial import sync_established
            will_sync_now = (
                not readonly
                and not paused
                and sync_established()
                and triggered_startup_sync
            )
            self._user_feedback_checked_once = True
            if not will_sync_now:
                # 未建立云同步、暂停同步、只读实例或同账号重登跳过首轮立即同步时，单独拉一次未读回复。
                QTimer.singleShot(0, self.refresh_user_feedback_async)
        if summary is None:
            self._user_feedback_checked_once = False
            self._legacy_user_feedback_checked = False
            if self._receipt_feedback_unread > 0:
                from ...core.feedback import receipts as feedback_receipts
                if not feedback_receipts.load_receipts():
                    self._receipt_feedback_unread = 0
            self._user_feedback_generation += 1
        if summary is None and (self.admin_new_feedback != 0 or self.admin_urgent_feedback != 0):
            self.admin_new_feedback = 0
            self.admin_urgent_feedback = 0
            self.admin_feedback_changed.emit(0)
        if summary is None:
            target_unread = self._receipt_feedback_unread
            if self.user_feedback_unread != target_unread:
                self.user_feedback_unread = target_unread
                self.user_feedback_changed.emit(target_unread)
        self.changed.emit(summary)

    def set_user_feedback_unread(
        self,
        count: int,
        *,
        bump_generation: bool = True,
        clear_receipt: bool = True,
        receipt_unread: int | None = None,
    ) -> None:
        """更新当前账号的用户侧反馈未读回复数（与管理员待确认计数独立）。"""
        normalized = max(0, int(count))
        if bump_generation:
            self._user_feedback_generation += 1
        if clear_receipt:
            if receipt_unread is not None:
                self._receipt_feedback_unread = max(0, int(receipt_unread))
            elif normalized == 0:
                self._receipt_feedback_unread = 0
            elif self._receipt_feedback_unread > 0:
                from ...core.feedback import receipts as feedback_receipts
                has_receipts = bool(feedback_receipts.load_receipts())
                self._receipt_feedback_unread = (
                    min(self._receipt_feedback_unread, normalized)
                    if has_receipts
                    else 0
                )
            else:
                self._receipt_feedback_unread = 0
        if normalized != self.user_feedback_unread:
            self.user_feedback_unread = normalized
            self.user_feedback_changed.emit(normalized)

    def set_receipt_feedback_unread(self, count: int) -> None:
        """记录启动兜底查到的本机回执未读数，避免后续账号 sync/state 误清匿名回执红点。"""
        normalized = max(0, int(count))
        self._receipt_feedback_unread = normalized
        if normalized > self.user_feedback_unread:
            self.user_feedback_unread = normalized
            self.user_feedback_changed.emit(normalized)

    def apply_startup_feedback_unread(
        self,
        total: int,
        *,
        receipt_unread: int | None = None,
        generation: int | None = None,
    ) -> int:
        """合入启动期反馈未读检查结果：只升不降，避免覆盖同步已拉回的更大计数。"""
        if generation is not None and generation != self._user_feedback_generation:
            return self.user_feedback_unread
        norm_total = max(0, int(total))
        if receipt_unread is not None:
            norm_receipt = max(0, int(receipt_unread))
            self._receipt_feedback_unread = norm_receipt
            norm_total = max(norm_total, norm_receipt)
        if norm_total > self.user_feedback_unread:
            self.user_feedback_unread = norm_total
            self.user_feedback_changed.emit(norm_total)
        return self.user_feedback_unread

    def refresh_user_feedback_async(self) -> None:
        """轻量拉取当前账号 + 本机回执的未读官方回复数（覆盖未建同步/暂停同步/旧服务端）。"""
        token = self.session.access_token
        if not token or self._async_scope.has_active("user_feedback_unread"):
            return
        gen = self._user_feedback_generation

        def _work() -> tuple[int, int]:
            from ...core.feedback import client as feedback_client
            from ...core.feedback import receipts as feedback_receipts
            receipts = feedback_receipts.receipt_payloads()
            receipt_ids = {str(r["id"]) for r in receipts if r.get("id")}
            data = feedback_client.unread_my_feedback(
                receipts=receipts,
                token=token,
            )
            return _split_feedback_unread(data, receipt_ids, has_token=True)

        def _on_ok(result: tuple[int, int]) -> None:
            if gen != self._user_feedback_generation:
                return
            total, receipt_unread = result
            self.set_user_feedback_unread(
                total,
                bump_generation=False,
                clear_receipt=True,
                receipt_unread=receipt_unread,
            )

        self._async_scope.run(
            _work,
            on_success=_on_ok,
            on_error=lambda exc: logger.debug("[account] 轻量检查反馈未读失败：{}", exc),
            key="user_feedback_unread",
            lane="network",
            dedup_key="feedback:user_unread",
        )

    def mark_feedback_read_async(
        self,
        feedback_id: str,
        *,
        ticket: str = "",
        reply_ids: list[str] | None = None,
    ) -> None:
        """在应用级作用域异步上报已读，避免用户快速关闭「我的反馈」窗口时取消请求。"""
        if not feedback_id:
            return
        from ...core.feedback import client as feedback_client
        self._async_scope.run(
            lambda: feedback_client.mark_my_feedback_read(
                feedback_id, ticket=ticket, reply_ids=reply_ids,
            ),
            on_error=lambda exc: logger.debug("[account] 标记反馈已读失败：{}", exc),
            key=f"mark_read:{feedback_id}",
            lane="network",
        )
    # ─── 心跳 ─────────────────────────────────────────

    def _on_heartbeat(self) -> None:
        """每 10 分钟一跳：仅刷新设备活跃与探测会话健康（同步由独立分钟节拍负责）。"""
        if (readonly_instance() or self.summary is None
                or self._async_scope.has_active("heartbeat")):
            return

        def on_error(exc: Exception) -> None:
            if isinstance(exc, AccountError) and (
                exc.code in AUTH_REJECTED_CODES
                or bool(self.session.last_auth_rejection_code)
            ):
                code = self.session.last_auth_rejection_code or exc.code
                message = (
                    self.session.last_auth_rejection_message
                    or session_rejection_message(code, str(exc))
                )
                self._handle_session_invalidated(code, message)

        def on_success(_result=None) -> None:
            from ...core.sync.initial import sync_established
            if sync_paused() or not sync_established():
                self.refresh_user_feedback_async()

        self._async_scope.run(
            self.session.heartbeat,
            on_success=on_success,
            on_error=on_error,
            key="heartbeat",
            lane="network",
            dedup_key="account:heartbeat",
        )

    # ─── 后台任务 ───────────────────────────────────────

    def _start(self, action, kind: str) -> bool:
        """启动一个后台动作；同类任务已在跑时拒绝并返回 False。"""
        if self._async_scope.has_active(kind):
            return False

        def _work():
            try:
                return action()
            except AccountError:
                raise
            except Exception as error:   # 凭据库异常等非协议错误也要落到界面
                # 界面只显示一句话；真实原因必须进日志，否则线上只剩
                # 「操作未完成：'id'」这种没有任何定位价值的告警。
                logger.exception("[account] 后台任务失败：{}", error)
                raise AccountError(f"{tr('操作未完成')}：{error}") from error

        self._async_scope.run(
            _work,
            on_success=lambda result: self._finished(kind, True, result),
            on_error=lambda error: self._finished(kind, False, error),
            key=kind,
            lane="network",
        )
        return True

    def _finished(self, kind: str, ok: bool, result) -> None:
        if kind == "avatars":
            text = result.describe() if ok else str(result)
            (logger.info if ok else logger.warning)("[account] 头像同步：{}", text)
            self.avatars_finished.emit(ok, result)
            if self.session.last_auth_rejection_code:
                self._handle_session_invalidated(
                    self.session.last_auth_rejection_code,
                    self.session.last_auth_rejection_message,
                )
            return
        if kind == "sync":
            if ok:
                self.last_sync_report = result
                self.last_sync_at = datetime.now().strftime("%H:%M:%S")
                new_fb = getattr(result, "admin_new_feedback", None)
                new_urgent = getattr(result, "admin_urgent_feedback", None)
                if isinstance(new_urgent, int):
                    self.admin_urgent_feedback = max(0, new_urgent)
                if isinstance(new_fb, int):
                    fb_count = max(0, new_fb)
                    if fb_count != self.admin_new_feedback:
                        self.admin_new_feedback = fb_count
                        self.admin_feedback_changed.emit(fb_count)
                    elif isinstance(new_urgent, int):
                        self.admin_feedback_changed.emit(fb_count)
                report_gen = getattr(result, "user_feedback_generation", None)
                if report_gen is None or report_gen == self._user_feedback_generation:
                    new_user_fb = getattr(result, "user_feedback_unread", None)
                    if isinstance(new_user_fb, int) and not isinstance(new_user_fb, bool):
                        effective = max(0, new_user_fb)
                        if self._receipt_feedback_unread > 0:
                            from ...core.feedback import receipts as feedback_receipts
                            if feedback_receipts.load_receipts():
                                effective = max(effective, self._receipt_feedback_unread)
                            else:
                                self._receipt_feedback_unread = 0
                        self.set_user_feedback_unread(
                            effective, bump_generation=False, clear_receipt=False,
                        )
                    elif (
                        new_user_fb is None
                        and not self._legacy_user_feedback_checked
                        and getattr(result, "admin_new_feedback", None) is not None
                    ):
                        # 服务端正常响应了 sync/state 但未带 user_unread_feedback_replies（旧服务端）：
                        # 兜底用 /api/feedback/mine/unread 拉一次，消除启动期 token 竞态。
                        self._legacy_user_feedback_checked = True
                        self.refresh_user_feedback_async()
                describe = getattr(result, "describe", None)
                text = describe() if describe else str(result)
                # 分钟节拍下零变更是常态（全 0 无失败）：INFO 一天刷几百行
                # 噪音，降 debug；有实际动作才值得进 INFO。
                rows_method = getattr(result, "rows", None)
                rows = rows_method() if callable(rows_method) else (rows_method or [])
                changed = bool(getattr(result, "errors", None)) or any(
                    up or down for _name, up, down, _fail in rows)
                (logger.info if changed else logger.debug)(
                    "[account] 同步完成：{}", text)
            else:
                logger.warning("[account] 同步未完成：{}", result)
            self.sync_finished.emit(ok, result)
            if self.session.last_auth_rejection_code:
                self._handle_session_invalidated(
                    self.session.last_auth_rejection_code,
                    self.session.last_auth_rejection_message,
                )
            return
        op_tag = self._operation_tag
        self._operation_tag = ""
        if ok:
            if result is None:
                if self.session.last_auth_rejection_code:
                    self._handle_session_invalidated(
                        self.session.last_auth_rejection_code,
                        self.session.last_auth_rejection_message,
                    )
                else:
                    self.local_account = None
                    self.offline_error = ""
                    self.session_invalid_notice = ""
                    self._stop_restore_retry()
                    self.apply(None)
            else:
                self.apply(result)
                # 登录成功不再自动同步：同步必须先经「初始同步」建立状态
        else:
            if op_tag != "login" and self.session.last_auth_rejection_code:
                self._handle_session_invalidated(
                    self.session.last_auth_rejection_code,
                    self.session.last_auth_rejection_message,
                )
            elif op_tag == "restore":
                self.done = True
                self.offline_error = str(result)
                logger.warning("[account] 恢复登录态暂未连上账号服务，保留本地登录态：{}", result)
                if not readonly_instance() and self.local_account is not None:
                    self._schedule_restore_retry()
                self.changed.emit(self.summary)
            else:
                logger.warning("[account] 操作失败（{}）：{}", op_tag or "unknown", result)
                self.operation_finished.emit(False, result)

    # ─── 对外入口 ───────────────────────────────────────

    def restore_async(self, *, manual: bool = False) -> None:
        """启动时后台恢复登录态；只在第一次调用时真正执行。

        只读实例**不自动登录**：登录态与同步数据只归主实例，否则两个进程会
        交叉覆盖 account.json 的水位与脏标记。``manual=True`` 是用户在只读窗口
        里打开账户管理时的一次只读恢复——只换令牌、不写任何水位，用来让
        「立即同步」可用。
        """
        if readonly_instance() and not manual:
            self.apply(None)
            return
        if self.busy:
            return
        if not manual and self.done:
            return
        if not self.session.has_stored_session():
            self.local_account = None
            self.offline_error = ""
            self._stop_restore_retry()
            self.apply(None)                   # 无本地登录态：不联网
            return
        self.local_account = _local_account_snapshot()
        self._restore_retry_timer.stop()
        self._operation_tag = "restore"
        if not self._start(self.session.restore, "operation"):
            self._operation_tag = ""

    def login_async(self, login_name: str, password: str) -> bool:
        if readonly_instance() or self.busy:
            return False
        self.session.clear_auth_rejection()
        self.session_invalid_notice = ""
        self.offline_error = ""
        self._operation_tag = "login"
        started = self._start(lambda: self.session.login(login_name, password), "operation")
        if not started:
            self._operation_tag = ""
        return started

    def logout_async(self) -> bool:
        if readonly_instance() or self.busy:
            return False            # 登出会清凭据库，等于把主实例也踢下线
        self._stop_restore_retry()
        self._operation_tag = "logout"
        started = self._start(self.session.logout, "operation")
        if not started:
            self._operation_tag = ""
        return started

    def logout_all_async(self) -> bool:
        if readonly_instance() or self.busy:
            return False
        self._stop_restore_retry()
        self._operation_tag = "logout_all"
        def action():
            self.session.logout_all()
            return None
        started = self._start(action, "operation")
        if not started:
            self._operation_tag = ""
        return started

    def change_password_async(self, old_password: str, new_password: str) -> bool:
        if readonly_instance() or self.busy:
            return False
        def action():
            self.session.change_password(old_password, new_password)
            return self.session.summary()
        self._operation_tag = "change_password"
        started = self._start(action, "operation")
        if not started:
            self._operation_tag = ""
        return started

    def revoke_device_async(self, device_id: str) -> bool:
        """下线单台设备；成功后刷新 summary（设备列表随之更新）。"""
        if self.busy:
            return False
        def action():
            res = self.session.revoke_device(device_id)
            if isinstance(res, dict) and res.get("self"):
                self.session.mark_auth_rejected("device_revoked")
                return None
            return self.session.summary()
        self._operation_tag = "revoke_device"
        started = self._start(action, "operation")
        if not started:
            self._operation_tag = ""
        return started

    def sync_async(self, allow_overwrite: bool = False, *, auto: bool = False) -> bool:
        """一轮完整同步（用户表 + 文档通道 + 总览账本）；同一时刻只跑一份。

        ``auto=True`` 表示由分钟节拍自动触发：覆盖确认弹窗与红字报错被抑制
        （半夜的例行同步不该弹窗吵人），结果仍进表格与日志。
        未建立同步状态（没做过初始同步）时不执行——这是硬门禁。

        只读实例也允许跑这一轮：它不起分钟节拍（见 ``apply``），只有用户手动
        「立即同步」能走到这里。会话由打开账户管理时的只读恢复提供。
        """
        from ...core.sync.initial import sync_established
        if not sync_established():
            return False
        from ...core.sync.engine import sync_documents
        token = self.session.access_token
        if not token:
            return False
        self.sync_attempted = True
        self.last_sync_auto = auto

        self._sync_cancel.clear()
        sync_fb_gen = self._user_feedback_generation

        def action():
            from ...core.sync.round_state import sync_round

            # 一轮只取一次云端版本行（/api/sync/state）：各通道据此跳过没变化的拉取，
            # 空闲轮只有这一个请求。
            with sync_round():
                return _round()

        def _round():
            from ...core.profile.snapshot_sync import sync_all
            from ...core.sync.definition_sync import sync_definition
            from ...core.sync.initial import (
                CloudClearedNotice,
                cloud_not_inited,
                reset_local_after_cloud_clear,
            )
            from ...core.sync.users_sync import sync_users
            def progress(data):
                self.sync_progress.emit(dict(data))

            # 云端被清空（网页或另一台设备）时本机自动退回「未建立」。
            # 只认服务端明确的 not_inited；问不到（None）绝不当成空。
            if cloud_not_inited(token) is True:
                reset_local_after_cloud_clear()
                return CloudClearedNotice()

            stop = self._sync_cancel.is_set
            definition_report = sync_definition(token, on_progress=progress)
            users_report = sync_users(token, on_progress=progress, stop=stop)
            document_report = sync_documents(token, on_progress=progress, stop=stop)
            profile_report = sync_all(token, allow_overwrite=allow_overwrite,
                                      on_progress=progress, stop=stop)
            report = _CombinedReport(
                document_report, profile_report, users_report, definition_report)
            try:
                from ...core.sync.client import post
                from ...core.sync.round_state import cloud_state
                state = cloud_state(token, post)
                raw_fb = state.get("owner_pending_count")
                if not isinstance(raw_fb, int):
                    raw_fb = state.get("admin_new_feedback")
                report.admin_new_feedback = int(raw_fb) if isinstance(raw_fb, int) else 0
                raw_urgent = state.get("urgent_feedback_count")
                report.admin_urgent_feedback = int(raw_urgent) if isinstance(raw_urgent, int) else 0
                report.user_feedback_generation = sync_fb_gen
                raw_user_fb = state.get("user_unread_feedback_replies")
                report.user_feedback_unread = (
                    int(raw_user_fb)
                    if isinstance(raw_user_fb, int) and not isinstance(raw_user_fb, bool)
                    else None
                )
            except Exception:
                report.admin_new_feedback = None
                report.admin_urgent_feedback = None
                report.user_feedback_unread = None
                report.user_feedback_generation = sync_fb_gen
            return report

        return self._start(action, "sync")

    def initial_sync_async(self, confirmed: str = "seed") -> bool:
        """初始同步。``confirmed`` 是用户刚刚确认的动作，跟随必须带 follow。"""
        from ...core.sync.initial import initial_sync
        token = self.session.access_token
        if readonly_instance() or not token:
            return False
        self.sync_attempted = True
        self.last_sync_auto = False
        self._sync_cancel.clear()

        def action():
            def progress(data):
                self.sync_progress.emit(dict(data))
            return initial_sync(token, on_progress=progress,
                                stop=self._sync_cancel.is_set,
                                confirmed=confirmed)

        return self._start(action, "sync")

    def sync_avatars_async(self) -> bool:
        """手动「同步全部头像」：双向合并一次，不参与常规同步。

        头像体积大、变化少，放进每分钟节拍只会白耗流量，所以单独做成按钮。
        """
        from ...core.sync.users_sync import sync_all_avatars
        token = self.session.access_token
        if readonly_instance() or not token or self.summary is None:
            return False

        def action():
            return sync_all_avatars(token)

        return self._start(action, "avatars")

    def clear_sync_async(self, password: str) -> bool:
        """清除同步：清空云端同步数据 + 本机水位与状态，回到未建立。"""
        from ...core.sync.initial import clear_local_sync_state, set_sync_established
        if readonly_instance() or self.busy:
            return False
        def action():
            self.session.clear_sync(password)
            clear_local_sync_state()
            set_sync_established(False)
            self.last_sync_report = None
            self.last_sync_at = ""
            return self.session.summary()

        self._operation_tag = "clear_sync"
        started = self._start(action, "operation")
        if not started:
            self._operation_tag = ""
        return started

    def cancel_sync(self) -> None:
        """请求停止当前同步：步骤间与批次间协作式检查。"""
        self._sync_cancel.set()


_holder: AccountHolder | None = None


def account_holder() -> AccountHolder:
    global _holder
    if _holder is None:
        _holder = AccountHolder()
    return _holder


def ensure_account_restored() -> None:
    """主窗口启动时调用：后台恢复登录态并预取数据。"""
    account_holder().restore_async()


def _tune_table(table: QTableWidget, *, fixed: dict[int, int], row_height: int,
                stretch_column: int | None = None) -> None:
    """统一表格外观：去竖表头、定宽列、紧凑行高。

    默认的 ResizeToContents 会随内容长度反复跳动（按钮列尤其难看）。
    给定宽后列宽稳定；``stretch_column`` 为 None 时表格宽度收成各列之和，
    不会把短内容列拉成一大片空白。
    """
    side = table.verticalHeader()
    assert side is not None                   # Qt 的桩把访问器标成可能为 None
    side.setVisible(False)
    side.setDefaultSectionSize(row_height)
    table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
    table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    table.setShowGrid(False)
    table.setAlternatingRowColors(False)
    table.setWordWrap(False)
    table.setTextElideMode(Qt.TextElideMode.ElideRight)
    table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

    header = table.horizontalHeader()
    assert header is not None                 # Qt 的桩把访问器标成可能为 None
    header.setStretchLastSection(False)
    header.setHighlightSections(False)
    header.setMinimumSectionSize(48)
    for column, width in fixed.items():
        header.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
        table.setColumnWidth(column, width)
    if stretch_column is not None:
        header.setSectionResizeMode(stretch_column, QHeaderView.ResizeMode.Stretch)
    else:
        table.setFixedWidth(sum(fixed.values()) + 2 * len(fixed) + 2)


class _Disconnectable(Protocol):
    def disconnect(self, slot: Any) -> None: ...


class AccountManagerDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.holder = account_holder()
        self.setWindowTitle(tr("账户管理"))
        self.setMinimumSize(800, 580)
        self.resize(880, 640)
        self._connections: list[tuple[_Disconnectable, object]] = []
        #: 只读实例：可看账户与手动同步，不做账户操作、不起自动同步节拍
        self._readonly = readonly_instance()
        layout = QVBoxLayout(self)

        # ════ 顶部第一行：**当前设备ID**（+ 复制），登录前后都在 ════
        # 忘了密码的人正是来到这一页求助的人：管理员重置前要凭设备 ID 确认
        # 「来者就是这个账号的人」。已登录的人同样可能要把它交给管理员（本地
        # 登录态还在、但要用别的设备或网页重置），所以不随登录态收起——复制
        # 入口只有这一处，藏起来就等于没有。
        self.instance_id = current_instance_id()
        self.device_id_row = QWidget()
        device_row = QVBoxLayout(self.device_id_row)
        device_row.setContentsMargins(0, 0, 0, 0)
        device_row.setSpacing(2)
        device_line = QHBoxLayout()
        device_line.setSpacing(8)
        self.device_id_label = QLabel(tr("当前设备ID：{id}").format(id=self.instance_id))
        self.device_id_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        self.device_id_label.setStyleSheet("font-size: 13px;")
        self.copy_device_button = QPushButton(tr("复制"))
        apply_button_style(self.copy_device_button, variant="neutral")
        self.copy_device_button.setFixedWidth(72)
        self.copy_device_button.clicked.connect(self._copy_device_id)
        device_line.addWidget(self.device_id_label)
        device_line.addWidget(self.copy_device_button)
        device_line.addStretch()
        device_row.addLayout(device_line)
        device_hint = QLabel(tr("（请勿随意向他人泄露该 id，这是重置密码的唯一凭据）"))
        device_hint.setWordWrap(True)
        device_hint.setStyleSheet("color: palette(mid); font-size: 12px;")
        device_row.addWidget(device_hint)
        self.device_hint = device_hint
        #: 复制成功的短暂反馈：按钮文案回退，避免把一次性提示留在界面上
        self._copied_button: tuple[QPushButton, str] | None = None
        self._copy_timer = QTimer(self)
        self._copy_timer.setSingleShot(True)
        self._copy_timer.setInterval(1500)
        self._copy_timer.timeout.connect(self._reset_copy_label)
        layout.addWidget(self.device_id_row)

        # ════ 第一行：左侧账户身份 + 右侧「自助服务 / 修改密码 / 退出登录」 ════
        head_row = QHBoxLayout()
        self.account_label = QLabel()
        self.account_label.setStyleSheet("font-size: 15px; font-weight: 600;")
        head_row.addWidget(self.account_label, stretch=1)
        self.reconnect_button = QPushButton(tr("重新连接"))
        apply_button_style(self.reconnect_button, variant="neutral")
        self.reconnect_button.clicked.connect(self._reconnect)
        self.reconnect_button.setVisible(False)
        head_row.addWidget(self.reconnect_button)
        self.self_service_button = QPushButton(tr("自助服务…"))
        apply_button_style(self.self_service_button, variant="neutral")
        self.self_service_button.setToolTip(tr(
            "在浏览器打开自助操作页：修改密码、导出数据、清除云端数据、注销账号"))
        self.self_service_button.clicked.connect(self._open_self_service)
        head_row.addWidget(self.self_service_button)
        self.change_password_button = QPushButton(tr("修改密码…"))
        apply_button_style(self.change_password_button, variant="neutral")
        self.change_password_button.clicked.connect(self._change_password)
        self.logout_button = QPushButton(tr("退出登录"))
        apply_button_style(self.logout_button, variant="neutral")
        self.logout_button.clicked.connect(self._logout)
        head_row.addWidget(self.change_password_button)
        head_row.addWidget(self.logout_button)
        layout.addLayout(head_row)

        # 只读实例的常驻说明：这里能看、能手动同步，只是不自动同步、不能做账户操作。
        self.readonly_hint = QLabel()
        self.readonly_hint.setWordWrap(True)
        self.readonly_hint.setStyleSheet("color: palette(mid); font-size: 12px;")
        self.readonly_hint.setVisible(False)
        layout.addWidget(self.readonly_hint)

        # 一行临时反馈（正在登录…／登录失败）：固定高度常驻，空文本不占额外空间，
        # 避免登录时从无到有把整个对话框顶跳一下。
        self.status = QLabel()
        self.status.setFixedHeight(20)
        self.status.setProperty("tone", "danger")
        self.status.setStyleSheet("font-size: 12px;")

        # ════ 未登录：居中的紧凑登录卡（不摊满整个对话框） ════
        # 对话框标题已是「账户管理」，卡内不再重复「账户登录」标题。
        self.form_host = QWidget()
        outer = QVBoxLayout(self.form_host)
        outer.addStretch(2)
        card = QVBoxLayout()
        card.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        subtitle = QLabel(tr("登录后可同步用户名册、文档与总览数据"))
        subtitle.setStyleSheet("color: palette(mid); font-size: 12px;")
        subtitle.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        card.addWidget(subtitle)
        card.addSpacing(12)

        form_body = QWidget()
        form_body.setMaximumWidth(340)
        form = QFormLayout(form_body)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.login_input = QLineEdit()
        self.login_input.setPlaceholderText(tr("账户"))
        self.password_field = PasswordField()
        self.password_field.editor.setPlaceholderText(tr("密码"))
        self.password_field.editor.returnPressed.connect(self._login)
        form.addRow(tr("账户"), self.login_input)
        form.addRow(tr("密码"), self.password_field.widget())
        self.login_button = QPushButton(tr("登录"))
        apply_button_style(self.login_button)
        self.login_button.setMinimumWidth(120)
        self.login_button.clicked.connect(self._login)
        register_button = QPushButton(tr("注册"))
        apply_button_style(register_button)
        register_button.setMinimumWidth(120)
        register_button.setToolTip(tr("在浏览器中打开注册页面"))
        register_button.clicked.connect(self._open_register_page)
        button_row = QHBoxLayout()
        button_row.addStretch()
        button_row.addWidget(self.login_button)
        button_row.addWidget(register_button)
        button_row.addStretch()
        form.addRow(button_row)
        card.addWidget(form_body)
        outer.addLayout(card)
        outer.addStretch(3)
        layout.addWidget(self.form_host, stretch=1)

        # ════ 已登录：两个页签（数据同步 / 设备管理） ════
        self.tabs = QTabWidget()
        self.tabs.setVisible(False)
        layout.addWidget(self.tabs, stretch=1)

        # ── Tab 1：数据同步（更常用，放第一） ──
        # 结构与设备管理一致：表格常驻并撑满，操作按钮放底部一行。
        # 三个通道行固定存在（同步前显示 —），不做「点同步表格消失」这种跳动。
        sync_tab = QWidget()
        sync_layout = QVBoxLayout(sync_tab)

        self.sync_table = QTableWidget(4, 5)
        self.sync_table.setHorizontalHeaderLabels(
            [tr("通道"), tr("进度"), tr("上行"), tr("下行"), tr("失败")])
        _tune_table(self.sync_table, fixed={2: 72, 3: 72, 4: 72},
                    row_height=36, stretch_column=1)
        for row, name in enumerate((tr("定义"), tr("用户"), tr("文档"), tr("总览"))):
            item = QTableWidgetItem(name)
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.sync_table.setItem(row, 0, item)
            for column in (1, 2, 3, 4):
                cell = QTableWidgetItem("")
                cell.setFlags(cell.flags() & ~Qt.ItemFlag.ItemIsEditable)
                cell.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.sync_table.setItem(row, column, cell)
        sync_layout.addWidget(self.sync_table, stretch=1)

        # 错误行：固定高度常驻，只换文字，不随失败出现/消失顶跳布局。
        self.sync_error = QLabel()
        self.sync_error.setFixedHeight(20)
        self.sync_error.setProperty("tone", "danger")
        self.sync_error.setStyleSheet("font-size: 12px;")
        sync_layout.addWidget(self.sync_error)

        self._step_rows = {tr("定义"): 0, tr("用户"): 1, tr("文档"): 2, tr("总览"): 3}
        # 同步层发的 step 是英文键（definition/roster/documents/overview），
        # 表格行键是中文通道名——不映射的话进度列永远对不上行
        self._step_key_rows = {"definition": self._step_rows[tr("定义")],
                               "roster": self._step_rows[tr("用户")],
                               "documents": self._step_rows[tr("文档")],
                               "overview": self._step_rows[tr("总览")]}

        # 行内状态（正在同步…／最近同步时间）
        self.sync_status = QLabel()
        self.sync_status.setStyleSheet("color: palette(mid); font-size: 12px;")

        sync_actions = QHBoxLayout()
        # 同一个按钮位：未建立 → 初始同步；已建立 → 清除同步（危险红）
        self.initial_clear_button = QPushButton(tr("初始同步"))
        apply_button_style(self.initial_clear_button)
        self.initial_clear_button.setToolTip(tr(
            "首次使用：建立本机与云端的同步状态。云端已有数据时，会先把本地\n"
            "用户、总览定义与总览数据备份到 config/session/_backup-* 再拉取云端。"))
        self.initial_clear_button.clicked.connect(self._initial_or_clear)
        sync_actions.addWidget(self.initial_clear_button)
        sync_actions.addSpacing(12)
        sync_actions.addWidget(self.sync_status)
        sync_actions.addStretch()
        self.stop_sync_button = QPushButton(tr("停止"))
        apply_button_style(self.stop_sync_button, variant="neutral")
        self.stop_sync_button.setFixedWidth(72)
        # 隐藏时保留占位，避免同步开始/结束时「立即同步」左右跳。
        stop_policy = self.stop_sync_button.sizePolicy()
        stop_policy.setRetainSizeWhenHidden(True)
        self.stop_sync_button.setSizePolicy(stop_policy)
        self.stop_sync_button.clicked.connect(self.holder.cancel_sync)
        self.stop_sync_button.setVisible(False)
        self.sync_button = QPushButton(tr("立即同步"))
        apply_button_style(self.sync_button)
        self.sync_button.clicked.connect(self._sync_now)
        self.pause_sync_button = QPushButton(tr("暂停同步"))
        apply_button_style(self.pause_sync_button, variant="neutral")
        self.pause_sync_button.setToolTip(tr(
            "暂停后不再每分钟自动同步（心跳与在线状态不受影响）。"
            "手动「立即同步」仍可用；重启后保持暂停状态。"))
        self.pause_sync_button.clicked.connect(self._toggle_sync_pause)
        sync_actions.addWidget(self.stop_sync_button)
        sync_actions.addWidget(self.sync_button)
        sync_actions.addWidget(self.pause_sync_button)
        self._render_sync_pause()
        sync_layout.addLayout(sync_actions)
        self.tabs.addTab(sync_tab, tr("数据同步"))

        # ── Tab 2：设备管理（列表 + 逐行登出 + 底部退出所有设备） ──
        device_tab = QWidget()
        device_layout = QVBoxLayout(device_tab)
        self.devices = QTableWidget(0, 4)
        self.devices.setHorizontalHeaderLabels(
            [tr("设备"), tr("平台"), tr("最近活跃"), tr("操作")])
        _tune_table(self.devices, fixed={1: 84, 2: 168, 3: 160},
                    row_height=40, stretch_column=0)
        device_layout.addWidget(self.devices, stretch=1)

        device_actions = QHBoxLayout()
        self.logout_all_button = QPushButton(tr("退出所有设备"))
        apply_button_style(self.logout_all_button, variant="neutral")
        self.logout_all_button.clicked.connect(self._logout_all)
        device_actions.addWidget(self.logout_all_button)
        device_actions.addStretch()
        device_layout.addLayout(device_actions)
        self.tabs.addTab(device_tab, tr("设备管理"))

        # 临时反馈固定在对话框最底部一行（左下角），不插在内容中间漂移
        layout.addWidget(self.status)

        self._connect(self.holder.changed, self._on_holder_changed)
        self._connect(self.holder.operation_finished, self._on_operation_failed)
        self._connect(self.holder.sync_finished, self._on_sync_finished)
        self._connect(self.holder.sync_progress, self._on_sync_progress)

        self._render(self.holder.summary)
        if self.holder.summary is None and not self.holder.busy:
            if self._readonly or self.holder.local_account is not None:
                # 只读实例不自动登录，打开账户管理时允许一次只读恢复；
                # 主实例若处于本地已登录但启动尚未连网恢复的状态，也顺便触发重连。
                self.holder.restore_async(manual=True)
                self._render(self.holder.summary)

    def _apply_readonly_mode(self) -> None:
        """只读实例的账户页：可看、可手动同步，账户操作一律禁用并给出原因。"""
        if not self._readonly:
            return
        hint = tr(READONLY_SYNC_HINT)
        self.readonly_hint.setText(hint)
        self.readonly_hint.setVisible(True)
        for widget in (self.login_button, self.change_password_button,
                       self.logout_button, self.logout_all_button,
                       self.initial_clear_button, self.pause_sync_button):
            widget.setEnabled(False)
            widget.setToolTip(hint)

    # ─── 信号连接（关闭时统一断开） ─────────────────────

    def _connect(self, signal, slot) -> None:
        signal.connect(slot)
        self._connections.append((signal, slot))

    def done(self, result: int) -> None:
        # 只断开订阅，**不等待线程**：后台任务由 holder 拥有，对话框先走即可。
        for signal, slot in self._connections:
            try:
                signal.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
        self._connections.clear()
        super().done(result)

    # ─── 渲染 ───────────────────────────────────────────

    def _alive(self) -> bool:
        """槽函数可能在对话框销毁后才收到已排队的信号。"""
        try:
            return self.isVisible() or self.parent() is not None
        except RuntimeError:
            return False

    def _on_holder_changed(self, summary) -> None:
        if not self._alive():
            return
        self._render(summary)

    def _set_status(self, text: str) -> None:
        """一行临时反馈（正在登录…／失败原因）：固定高度常驻，只换文字。"""
        self.status.setText(text)

    def _copy_device_id(self) -> None:
        """复制本机设备 ID（未登录时的顶部行）。"""
        self._copy_to_clipboard(self.instance_id, self.copy_device_button, tr("复制"))

    def _copy_to_clipboard(self, value: str, button: QPushButton, default_text: str) -> None:
        """把设备 ID 写进剪贴板：它是管理员重置密码时唯一的身份凭据。

        反馈放在**按钮自己身上**（短暂显示「已复制」）而不是底部状态行——那一行
        是红字错误提示，用来报「已复制」既误导又容易被下一条错误顶掉。
        """
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(value)
        button.setText(tr("已复制"))
        self._copied_button = (button, default_text)
        self._copy_timer.start()

    def _reset_copy_label(self) -> None:
        if self._copied_button is None:
            return
        button, text = self._copied_button
        self._copied_button = None
        try:
            button.setText(text)
        except RuntimeError:        # 对话框或该行已销毁，定时器的最后一跳可以忽略
            pass

    def _on_operation_failed(self, ok: bool, result) -> None:
        if ok or not self._alive():
            return
        self._render(self.holder.summary)
        self._set_status(str(result))

    def _render(self, summary: dict | None) -> None:
        online = summary is not None
        local = self.holder.local_account
        logged_in = online or local is not None
        self._set_busy(self.holder.busy)
        if summary is not None:
            # 登录成功即清掉「正在登录…」——临时反馈不留在已就绪的界面上
            self._set_status("")
            self._show_logged_in(summary)
        elif local is not None:
            self._show_offline_logged_in(local)
        else:
            # 未登录时头部不占位：登录卡本身就是状态，不写「未登录」占位文字
            self.account_label.setText("")
            if self.holder.session_invalid_notice and not self.holder.busy:
                self._set_status(self.holder.session_invalid_notice)
        self.reconnect_button.setVisible(logged_in and not online)
        self.self_service_button.setVisible(logged_in)
        self.change_password_button.setVisible(logged_in)
        self.logout_button.setVisible(logged_in)
        # 设备 ID 顶部行只在未登录时出现：那是「忘了密码来求助」的人唯一能拿到
        # 它的地方；登录后它在「设备管理」每行的「复制ID」里，不占头条位置。
        self.device_id_row.setVisible(not logged_in)
        self.tabs.setVisible(logged_in)
        self.form_host.setVisible(not logged_in)
        self._render_sync()
        self._apply_offline_mode(offline=logged_in and not online)
        self._apply_readonly_mode()

    def _show_offline_logged_in(self, local: dict) -> None:
        login = str(local.get("login") or "")
        display = str(local.get("display_name") or "")
        if login:
            self.account_label.setText(login + (f"（{display}）" if display else ""))
        else:
            self.account_label.setText(tr("已登录（待连网恢复）"))
        self.devices.setRowCount(0)
        if self.holder.busy:
            self._set_status(tr("正在连接账号服务恢复登录态…"))
        elif self.holder.offline_error:
            self._set_status(
                tr("无法连接账号服务（{error}）；本地登录态已保留，将自动重试").format(
                    error=self.holder.offline_error
                )
            )
        else:
            self._set_status("")

    def _apply_offline_mode(self, *, offline: bool) -> None:
        self.reconnect_button.setEnabled(not self.holder.busy)
        if offline:
            hint = tr("当前暂未连上账号服务，网络恢复后将自动重连")
            for widget in (self.change_password_button, self.logout_all_button,
                           self.sync_button, self.initial_clear_button):
                widget.setEnabled(False)
                widget.setToolTip(hint)
        else:
            for widget in (self.change_password_button, self.logout_all_button):
                widget.setToolTip("")

    def _reconnect(self) -> None:
        if self.holder.busy:
            return
        self._set_status(tr("正在连接账号服务恢复登录态…"))
        self.holder.restore_async(manual=True)
        self._render(self.holder.summary)

    def _show_logged_in(self, summary: dict) -> None:
        account = summary["account"]
        display = account.get("display_name") or ""
        self.account_label.setText(account["login"] + (f"（{display}）" if display else ""))
        self._render_devices(summary)

    def _render_devices(self, summary: dict) -> None:
        """设备列表：每行「复制ID」+「登出」。

        「复制ID」是找回密码那条链路的登录后入口：用户把本机（或另一台自己设备）
        的设备 ID 发给管理员，管理员据此核对身份后才重置密码。放在行内而不是
        对话框顶部，是为了不让一行技术标识压在账号信息上面。
        """
        devices = summary.get("devices") or []
        mine = summary.get("instance_id") or ""
        self.devices.setRowCount(len(devices))
        for row, device in enumerate(devices):
            name = device.get("name") or device["id"][:8]
            if device.get("id") == mine:
                name = f"{name}（本机）"
            values = (name, device.get("platform") or "—", device.get("last_seen") or "—")
            for column, text in enumerate(values):
                item = QTableWidgetItem(str(text))
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                # 除设备名外都居中，数字/短文本列看起来才齐。
                if column:
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.devices.setItem(row, column, item)

            host = QWidget()
            cell = QHBoxLayout(host)
            cell.setContentsMargins(6, 0, 6, 0)
            cell.setSpacing(6)
            device_id = device.get("id")
            copy = QPushButton(tr("复制ID"))
            apply_button_style(copy, variant="neutral")
            copy.setFixedWidth(76)          # 固定宽度：不让按钮把列撑变形
            copy.setToolTip(tr("复制这台设备的 ID；重置密码时管理员凭它核对身份，不要随意泄露"))
            copy.clicked.connect(
                lambda _=False, did=device_id, button=copy:
                self._copy_to_clipboard(did, button, tr("复制ID")))
            cell.addWidget(copy)
            kick = QPushButton(tr("登出"))
            apply_button_style(kick, variant="neutral")
            kick.setFixedWidth(64)
            if self._readonly:
                kick.setEnabled(False)
                kick.setToolTip(tr(READONLY_SYNC_HINT))
            kick.clicked.connect(
                lambda _=False, did=device_id: self._revoke_device(did))
            cell.addWidget(kick)
            self.devices.setCellWidget(row, 3, host)

    def _set_sync_note(self, text: str, *, error: bool = False) -> None:
        """同步页反馈：失败原因进固定红字行；其余进按钮行的状态标签。"""
        if error:
            self.sync_error.setText(text)
            self.sync_error.setToolTip(text)
            return
        self.sync_error.setText("")
        self.sync_status.setText(text)

    def _on_sync_progress(self, data: dict) -> None:
        """分步进度：进度列实时显示细节，上行/下行随批累加。"""
        if not self._alive():
            return
        if data.get("reload_users"):
            self._reload_users()
        row = self._step_key_rows.get(data.get("step"))
        if row is None:
            return
        cell = self.sync_table.item(row, 1)
        if cell is not None:
            cell.setText(str(data.get("detail") or ""))
        for column, key in ((2, "pushed"), (3, "pulled")):
            if key in data:
                item = self.sync_table.item(row, column)
                if item is not None:
                    item.setText(str(data[key] or 0))

    def _render_sync(self) -> None:
        from ...core.sync.initial import sync_established
        established = sync_established()
        report = self.holder.last_sync_report
        if self.holder.syncing:
            self._set_sync_note(tr("正在同步…"))
        elif report is not None:
            # 结果在表格里；状态标签固定显示最近同步时间，确认点过就跑过
            self._set_sync_note(
                tr("最近同步时间：{}").format(self.holder.last_sync_at)
                if self.holder.last_sync_at else "")
            self._render_report(report)
        else:
            self._set_sync_note(
                tr("最近同步时间：{}").format(self.holder.last_sync_at)
                if self.holder.last_sync_at else "")
            self._fill_sync_table(None)
        running = self.holder.syncing or self.holder.busy
        self.sync_button.setEnabled(established and not running)
        self.sync_button.setToolTip(
            "" if established else tr("请先点「初始同步」建立同步状态"))
        self.initial_clear_button.setEnabled(not running
                                             and self.holder.summary is not None
                                             and not self._readonly)
        apply_button_style(self.initial_clear_button,
                           variant="danger" if established else "action")
        self.initial_clear_button.setText(
            tr("清除同步") if established else tr("初始同步"))
        self.stop_sync_button.setVisible(self.holder.syncing)

    def _fill_sync_table(self, rows: list[tuple[str, int | None, int | None, int | None]] | None) -> None:
        """四个通道行固定存在；没有结果时数值列留空。

        行按**通道名**对号入座，不按列表下标——刷新快照的报告只有单行
        「总览」，按下标写会把第 0 行「定义」的通道名覆盖成「总览」闪一下。
        """
        if not rows:
            rows = [(name, None, None, None)
                    for name in (tr("定义"), tr("用户"), tr("文档"), tr("总览"))]
        for name, pushed, pulled, failed in rows:
            row = self._step_rows.get(name)
            if row is None:
                continue
            def cell_text(value, failed_count=False):
                if value is None:
                    return ""
                if failed_count and not value:
                    return ""
                return str(value)

            for column, value in enumerate((
                    name, "", cell_text(pushed), cell_text(pulled),
                    cell_text(failed, failed_count=True))):
                item = QTableWidgetItem(value)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                if column != 1:
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.sync_table.setItem(row, column, item)

    def _render_report(self, report) -> None:
        """统一渲染报告：完整同步是 _CombinedReport（rows() 方法），初始同步
        是 InitialSyncReport（rows 属性），刷新快照是裸 ProfileSyncReport。"""
        rows_method = getattr(report, "rows", None)
        if callable(rows_method):
            rows = rows_method()
            errors = report.distinct_errors()
        else:
            rows = getattr(report, "rows", None) or [
                (tr("总览"), report.pushed, report.pulled, len(report.errors))]
            errors = [str(e) for e in getattr(report, "errors", [])
                      if str(e).strip()]
        self._fill_sync_table(rows)
        if errors:
            shown = errors[:2]
            text = "；".join(shown)
            if len(errors) > len(shown):
                text += tr("；等 {} 项").format(len(errors))
            self.sync_error.setText(text)
            self.sync_error.setToolTip(text)
        else:
            self.sync_error.setText("")

    def _set_busy(self, busy: bool) -> None:
        for widget in (self.login_button, self.reconnect_button,
                       self.change_password_button,
                       self.logout_button, self.logout_all_button):
            widget.setEnabled(not busy)

    # ─── 动作 ───────────────────────────────────────────

    def _login(self) -> None:
        login_name = self.login_input.text().strip()
        password = self.password_field.editor.text()
        if not login_name:
            self._set_status(tr("请输入账户"))
            return
        if not password:
            self._set_status(tr("请输入密码"))
            return
        self._set_status(tr("正在登录…"))
        self.password_field.editor.clear()
        self.holder.session_invalid_notice = ""
        self.holder.login_async(login_name, password)

    def _open_register_page(self) -> None:
        """注册在网页端完成（自助注册），PC 只负责打开浏览器。"""
        _open_in_browser(f"{ACCOUNT_SERVICE}/#/register")

    def _open_self_service(self) -> None:
        """自助操作页（导出数据 / 清除数据 / 注销账号）在网页端完成。"""
        _open_in_browser(f"{ACCOUNT_SERVICE}/#/selfservice")

    def _logout(self) -> None:
        self.holder.logout_async()

    def _revoke_device(self, device_id: str) -> None:
        """单独下线某台设备（会话鉴权，服务端只允许踢自己账号下的设备）。"""
        if not device_id:
            return
        mine = (self.holder.summary or {}).get("instance_id") or ""
        note = (tr("这是本机：下线后需要重新登录。") if device_id == mine else "")
        if QMessageBox.question(
                self, tr("设备登出"),
                tr("确定让该设备下线？该设备上的全部会话会立即失效。") + note,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        self.holder.revoke_device_async(device_id)

    def _logout_all(self) -> None:
        self.holder.logout_all_async()

    def _change_password(self) -> None:
        old_field = PasswordField(self)
        new_field = PasswordField(self)
        dialog = QDialog(self)
        dialog.setWindowTitle(tr("修改密码"))
        form = QFormLayout(dialog)
        form.addRow(tr("当前密码"), old_field.widget())
        form.addRow(tr("新密码（至少 8 位）"), new_field.widget())
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        apply_dialog_button_box_style(buttons)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        old_password, new_password = old_field.editor.text(), new_field.editor.text()
        if len(new_password) < 8:
            self._set_status(tr("新密码至少 8 位"))
            return
        self._set_status(tr("正在修改密码…"))
        self.holder.change_password_async(old_password, new_password)

    def _sync_now(self) -> None:
        from ...core.sync.initial import sync_established
        if not sync_established():
            self._set_sync_note(tr("请先点「初始同步」建立同步状态"))
            return
        if self.holder.sync_async():
            self._render_sync()
            return
        if self.holder.session.last_auth_rejection_code:
            self.holder.handle_session_invalidated(
                self.holder.session.last_auth_rejection_code,
                self.holder.session.last_auth_rejection_message,
            )
        elif not self.holder.session.access_token:
            self._set_sync_note(tr("当前未登录或登录态尚未就绪，请先重新登录"))

    def _render_sync_pause(self) -> None:
        """按钮文案反映当前暂停状态（account.json 持久化，重启保持）。"""
        paused = sync_paused()
        self.pause_sync_button.setText(tr("恢复同步") if paused else tr("暂停同步"))

    def _toggle_sync_pause(self) -> None:
        paused = not sync_paused()
        set_sync_paused(paused)
        self.holder.apply(self.holder.summary)   # 重新套用分钟节拍的启停
        self._render_sync_pause()
        if paused:
            self._set_sync_note(tr("已暂停自动同步；手动「立即同步」仍可用"))
        else:
            self._set_sync_note(tr("已恢复每分钟自动同步"))

    def _initial_or_clear(self) -> None:
        from ...core.sync.initial import sync_established
        if sync_established():
            self._clear_sync()
            return
        # 只有「已有快照、改跟云端」和「空基线改由本机补上」需要确认。
        # 播种和只补快照不剪切本地文件。
        try:
            state = self.holder.session.sync_state()
        except AccountError as error:
            self._set_sync_note(str(error), error=True)
            return
        from ...core.sync.initial import (
            classify_initial_action,
            local_profile_has_entries,
        )
        try:
            has_entries = local_profile_has_entries()
        except Exception as error:  # noqa: BLE001 - 读总览失败不能当成「没有数据」去跟随
            self._set_sync_note(tr("读取本机总览失败：{error}").format(error=error), error=True)
            return
        action = classify_initial_action(state, local_has_entries=has_entries)
        if action in ("follow", "replace_empty") and not self._confirm_initial(state, action):
            return
        if self.holder.initial_sync_async(action):
            self._render_sync()

    def _confirm_initial(self, state: dict, action: str) -> bool:
        # 先取值再窄化：同一表达式调两次 .get() 时 mypy 无法收窄成 dict。
        raw_snapshot = state.get("snapshot")
        snapshot: dict = raw_snapshot if isinstance(raw_snapshot, dict) else {}
        origin = html.escape(str(snapshot.get("origin_name") or tr("未知设备")))
        created = html.escape(str(snapshot.get("created_at") or tr("未知")))
        entry_count = snapshot.get("entry_count")
        count_text = str(entry_count) if isinstance(entry_count, int) else tr("未知")
        empty_baseline = entry_count == 0
        if action == "replace_empty":
            text = tr(
                "云端基线是空的。<br>来源：{origin}<br>时间：{created}<br>条目：0"
                "<br><br>继续将用本机当前总览补上基线，不会备份或替换本地用户。"
            ).format(origin=origin, created=created)
        else:
            warning = (
                f"<br><span style=\"color:{current_tokens().danger}\">云端基线是空的。</span>"
                if empty_baseline else "")
            text = tr(
                "云端已有快照。<br>来源：{origin}<br>时间：{created}<br>条目：{count}"
                "{warning}<br><br>继续将先把本地用户、总览定义与总览数据备份到 "
                "config/session/_backup-*，再拉取云端数据。"
            ).format(origin=origin, created=created, count=count_text, warning=warning)
        box = QMessageBox(self)
        box.setWindowTitle(tr("初始同步"))
        box.setTextFormat(Qt.TextFormat.RichText)
        box.setText(text)
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        box.setDefaultButton(QMessageBox.StandardButton.No)
        return box.exec() == QMessageBox.StandardButton.Yes

    def _clear_sync(self) -> None:
        """清空云端同步数据 + 本机同步状态；红色警告 + 密码确认。"""
        field = PasswordField(self)
        dialog = QDialog(self)
        dialog.setWindowTitle(tr("清除同步"))
        form = QFormLayout(dialog)
        warning = QLabel(tr(
            "将清空云端的定义、用户、文档与总览数据（账号与登录态保留）。\n"
            "此操作不可恢复；本地数据不会被删除。"))
        warning.setProperty("tone", "danger")
        form.addRow(warning)
        form.addRow(tr("密码"), field.widget())
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        apply_dialog_button_box_style(buttons)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        password = field.editor.text()
        if not password:
            self._set_sync_note(tr("请输入密码"))
            return
        self._set_sync_note(tr("正在清除同步…"))
        self.holder.clear_sync_async(password)

    def _on_sync_finished(self, ok: bool, result) -> None:
        if not self._alive():
            return
        self._render_sync()
        auto = self.holder.last_sync_auto
        if not ok:
            # 自动同步的失败只进日志，不刷红字（夜间断网不该满屏报错）
            if not auto:
                self._set_sync_note(str(result), error=True)
            return
        self._reload_users()
        if getattr(result, "cloud_cleared", False):
            # 云端已被清空：本机已复位为未建立，同步表清空，只留一句提示。
            self.holder.last_sync_report = None
            self._fill_sync_table(None)
            self._set_sync_note(str(result))
            return
        pending = getattr(getattr(result, "profile", result), "pending", None) or []
        if pending:
            if auto:
                # 心跳自动同步不弹确认窗：提示用户手动处理即可
                self._set_sync_note(
                    tr("检测到云端覆盖待确认；点「立即同步」处理。"))
            else:
                self._confirm_overwrite(pending)

    def _reload_users(self) -> None:
        """同步拉回用户后让主窗口的用户管理器重读名册并刷新用户选择器。"""
        parent = self.parent()
        manager = getattr(parent, "user_manager", None)
        if manager is not None and hasattr(manager, "reload"):
            try:
                manager.reload()
                refresh = getattr(parent, "_refresh_user_combo", None)
                if callable(refresh):
                    refresh()
                profile_tab = getattr(parent, "_profile_tab", None)
                tab_refresh = getattr(profile_tab, "refresh", None)
                if callable(tab_refresh):
                    tab_refresh()
            except Exception:  # noqa: BLE001 - 刷新失败不能把同步结果判死
                logger.warning("同步后刷新用户管理器失败", exc_info=True)

    def _confirm_overwrite(self, pending: list[dict]) -> None:
        """非初始设备：必须显式确认才会覆盖本地数据（覆盖前自动整份备份）。"""
        lines = [
            f"{row['username']}　本地 profile {row['entries']} 条 / 历史 {row['history']} 条"
            f"　（云端来自 {row['origin_name']}）"
            for row in pending
        ]
        detail = "\n".join(lines)
        answer = QMessageBox.question(
            self, tr("当前设备不是初始同步设备"),
            tr("下列用户的数据将以云端快照为准，本机数据会被覆盖：") + "\n\n"
            + detail + "\n\n"
            + tr("确认后会先把本机 profile 数据备份到 config/session/_sync-backup-<时间戳>/，"
                 "再应用云端快照；可在该目录恢复。"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            self._set_sync_note(
                tr("已取消覆盖：本机数据未改动，profile 同步未启用。"))
            return
        self._set_sync_note(tr("正在备份并应用云端快照…"))
        self.holder.sync_async(allow_overwrite=True)

