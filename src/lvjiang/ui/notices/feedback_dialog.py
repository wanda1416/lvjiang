"""反馈与建议对话框。

三件事一起做，缺一条这套渠道就不成立：

1. **反馈 ≠ Bug**：缺陷、功能建议、文档问题、性能、账号同步都走同一条通道，
   类型只是分类标签；类型专属的「复现细节」永远可选，且只对需要它的类型显示。
2. **门槛是邮箱**：邮箱必填，便于补充通知；官方回复也可在「帮助 → 我的反馈」里查看。
   登录与否只影响作者能不能顺手在控制台里看到账号，不影响能不能提交。
3. **证据随手上传**：Ctrl+V 直接贴图（最多 10 张，自动缩边压缩），日志默认勾选
   并自动脱敏、可预览——「让用户自己去两千行日志里遮盖隐私」等于不遮盖。

提交流程两段式（正文 → 逐张附件），失败只影响那一张，见
``lvjiang.core.feedback.client``。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from loguru import logger
from PyQt6.QtCore import QSize, Qt, QThread, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices, QIcon, QImage, QPixmap
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from ...core.feedback import (
    DEFAULT_KIND,
    FEEDBACK_KINDS,
    KIND_BY_KEY,
    MAX_SCREENSHOTS,
    collect_environment,
    is_valid_email,
    logtail,
    normalize_email,
)
from ...core.feedback import client as feedback_client
from ...core.feedback import draft as feedback_draft
from ...core.feedback import receipts as feedback_receipts
from ...core.feedback.client import OutgoingAttachment
from ...core.qrcode import group as group_qrcode
from ...core.updates.release import GITHUB_REPO
from ...i18n import tr
from ...runtime.task_diagnostics_bundle import (
    MAX_UPLOAD_BYTES,
    DiagnosticSessionInfo,
    format_byte_size,
    inspect_session,
    pack_diagnostic_session,
    write_thin_session,
)
from ...runtime.task_diagnostics_dump import default_diagnostics_dump_root
from ..widgets.button_styles import apply_button_style
from ..widgets.combo_box import AutoWidthComboBox, ComboWidthMode
from .diagnostic_picker import DiagnosticBundlePickerDialog
from .diagnostic_preview import DiagnosticBundlePreviewDialog
from .feedback_attachments import (
    AttachmentError,
    attachment_from_image,
    image_from_mime,
)
from .qrcode_refresher import QrCodeRefresher

ISSUE_GUIDE_URL = (
    f"https://github.com/{GITHUB_REPO}/blob/master/"
    "docs/60-guide/04-desktop/09-faq-and-feedback.md"
)
NEW_ISSUE_URL = f"https://github.com/{GITHUB_REPO}/issues/new"

#: 出现频率的可选值；空串表示「没说」，不强制。
FREQUENCY_CHOICES: tuple[tuple[str, str], ...] = (
    ("", "未说明"),
    ("must", "必现"),
    ("often", "经常"),
    ("rare", "偶发"),
    ("once", "仅一次"),
)

_BODY_PLACEHOLDER = (
    "发生了什么、你原本期望什么。\n"
    "如果是功能建议，直接写你的想法和使用场景就够了。"
)


class GroupQrDialog(QDialog):
    """按需展示交流群二维码的子对话框；支持从 GitHub Pages 刷新最新二维码。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("扫码加群"))
        self.setFixedSize(420, 500)
        self._refresher: QrCodeRefresher | None = None

        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        desc_label = QLabel(tr("使用交流和一般咨询请优先在群内讨论"))
        desc_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        desc_label.setWordWrap(True)
        layout.addWidget(desc_label)

        self._image_label = QLabel()
        self._image_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._reload_pixmap()
        layout.addWidget(self._image_label, 1)

        self._status_label = QLabel()
        self._status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._status_label.setWordWrap(True)
        self._status_label.setStyleSheet("color: gray; font-size: 11px;")
        layout.addWidget(self._status_label)

        btn_layout = QHBoxLayout()
        btn_layout.addStretch()
        self._refresh_btn = QPushButton(tr("刷新二维码"))
        self._refresh_btn.clicked.connect(self._refresh_qrcode)
        btn_layout.addWidget(self._refresh_btn)
        close_btn = QPushButton(tr("关闭"))
        close_btn.clicked.connect(self.accept)
        btn_layout.addWidget(close_btn)
        apply_button_style(self._refresh_btn)
        apply_button_style(close_btn, variant="neutral")
        btn_layout.addStretch()
        layout.addLayout(btn_layout)

        if not group_qrcode.qrcode_path().is_file():
            self._refresh_qrcode()

    def _reload_pixmap(self) -> None:
        """从本地磁盘（重新）加载二维码图片。"""
        pixmap = QPixmap(str(group_qrcode.qrcode_path()))
        if pixmap.isNull():
            self._image_label.setText(tr("暂无二维码，请获取最新二维码"))
        else:
            self._image_label.setPixmap(pixmap.scaled(
                360,
                360,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            ))

    def _refresh_qrcode(self) -> None:
        """从 GitHub Pages 拉取最新二维码并覆盖本地文件；失败保留原图。"""
        if self._refresher is not None and self._refresher.isRunning():
            return
        self._refresh_btn.setEnabled(False)
        self._refresh_btn.setText(tr("刷新中..."))
        self._status_label.setText(tr("正在获取最新二维码..."))

        # 对话框关闭不销毁尚在下载的线程，线程结束后自行释放。
        refresher = QrCodeRefresher(QApplication.instance())
        refresher.succeeded.connect(self._on_refresh_finished)
        refresher.error.connect(self._on_refresh_error)
        # deleteLater 只挂在 QThread.finished（线程真正退出后）上，成功与
        # 失败两条路都会走到它；挂在 succeeded/error 上等于销毁还在跑的线程。
        refresher.finished.connect(refresher.deleteLater)
        refresher.finished.connect(self._on_worker_finished)
        self._refresher = refresher
        refresher.start()

    def _on_refresh_finished(self, _data: bytes) -> None:
        self._refresh_btn.setEnabled(True)
        self._refresh_btn.setText(tr("刷新二维码"))
        self._status_label.setText(tr("二维码已更新"))
        self._reload_pixmap()

    def _on_refresh_error(self, message: str) -> None:
        self._refresh_btn.setEnabled(True)
        self._refresh_btn.setText(tr("刷新二维码"))
        if group_qrcode.qrcode_path().is_file():
            message = tr("刷新失败，已保留当前二维码：{error}").format(error=message)
        self._status_label.setText(message)

    def _on_worker_finished(self) -> None:
        self._refresher = None


class FeedbackTextEdit(QPlainTextEdit):
    """描述框：Ctrl+V 贴图时把图片交给对话框当附件，而不是往正文里插一段乱码。"""

    imagePasted = pyqtSignal(QImage)

    def canInsertFromMimeData(self, source) -> bool:  # noqa: N802 - Qt API
        return image_from_mime(source) is not None or super().canInsertFromMimeData(source)

    def insertFromMimeData(self, source) -> None:  # noqa: N802 - Qt API
        image = image_from_mime(source)
        if image is not None:
            self.imagePasted.emit(image)
            return
        super().insertFromMimeData(source)


class FeedbackSubmitThread(QThread):
    """后台打包与提交（正文 + 逐张附件 + 诊断包），信号里不带任何 UI 对象。"""

    # 不能叫 finished：那会遮蔽 QThread.finished（线程真正退出唯一的可靠信号），
    # 而 deleteLater 必须挂在后者上，见 QrCodeRefresher 的同款注释。
    status = pyqtSignal(str)
    packed = pyqtSignal(object)
    progress = pyqtSignal(int, int, str)
    succeeded = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(
        self,
        kwargs: dict[str, Any],
        parent=None,
        *,
        pack_session: Path | None = None,
        pack_dest: Path | None = None,
    ):
        super().__init__(parent)
        self._kwargs = dict(kwargs)
        self._pack_session = pack_session
        self._pack_dest = pack_dest

    def run(self) -> None:
        try:
            if self._pack_session is not None and self._pack_dest is not None:
                self.status.emit(tr("正在打包诊断包…"))
                try:
                    self._pack_dest.parent.mkdir(parents=True, exist_ok=True)
                    pack_diagnostic_session(
                        self._pack_session,
                        self._pack_dest,
                        thin=False,
                        max_bytes=MAX_UPLOAD_BYTES,
                    )
                except (OSError, ValueError) as exc:
                    self.failed.emit(tr("打包诊断包失败：{error}").format(error=exc))
                    return
                self._kwargs["package"] = self._pack_dest
                self._kwargs["package_name"] = self._pack_dest.name
                self.packed.emit(self._pack_dest)
            self.status.emit(tr("正在提交…"))
            result = feedback_client.submit_feedback(
                **self._kwargs, on_progress=self.progress.emit)
        except feedback_client.FeedbackError as error:
            logger.warning("[反馈] 提交失败：{}", error)
            self.failed.emit(str(error))
        except Exception as error:  # noqa: BLE001 - 线程边界统一转成信号
            logger.exception("[反馈] 提交异常")
            self.failed.emit(tr("提交失败：{error}").format(error=error))
        else:
            self.succeeded.emit(result)


class FeedbackAttachThread(QThread):
    """补传失败的附件（seq 幂等，重跑同一份序列不会堆行）。"""

    progress = pyqtSignal(int, int, str)
    succeeded = pyqtSignal(int, object)
    failed = pyqtSignal(str)

    def __init__(self, feedback_id: str, ticket: str,
                 attachments: list[OutgoingAttachment], parent=None, *,
                 package=None, package_seq: int = 0, package_name: str = "",
                 package_type: str = ""):
        super().__init__(parent)
        self._feedback_id = feedback_id
        self._ticket = ticket
        self._attachments = attachments
        self._package = package
        self._package_seq = package_seq
        self._package_name = package_name or "diagnostic_bundle.zip"
        self._package_type = package_type

    def run(self) -> None:
        try:
            has_package = self._package is not None and bool(self._package_seq)
            total = len(self._attachments) + (1 if has_package else 0)
            uploaded, failures = feedback_client.upload_attachments(
                self._feedback_id, self._ticket, self._attachments,
                on_progress=self.progress.emit,
                progress_total=total, emit_done=not has_package)
            if has_package:
                try:
                    feedback_client.upload_diagnostic_package(
                        self._feedback_id, self._ticket, self._package,
                        seq=self._package_seq, name=self._package_name,
                        package_type=self._package_type,
                        on_progress=self.progress.emit,
                        progress_offset=len(self._attachments),
                        progress_total=total)
                    uploaded += 1
                except feedback_client.FeedbackError as error:
                    failures = (*failures, feedback_client.AttachmentFailure(
                        seq=self._package_seq, name=self._package_name,
                        message=str(error)))
                    self.progress.emit(uploaded, total, "")
        except Exception as error:  # noqa: BLE001 - 线程边界统一转成信号
            logger.exception("[反馈] 附件补传异常")
            self.failed.emit(tr("补传失败：{error}").format(error=error))
        else:
            self.succeeded.emit(uploaded, failures)


class FeedbackDialog(QDialog):
    """提交一条反馈/建议。"""

    def __init__(
        self,
        parent=None,
        *,
        diagnostics=None,
        preselect_session=None,
        task_run_id: str = "",
        dump_root=None,
    ):
        super().__init__(parent)
        self.setWindowTitle(tr("反馈与建议"))
        self.resize(780, 740)
        self.setMinimumSize(720, 640)

        self._shots: list[OutgoingAttachment] = []
        self._excerpt: logtail.LogExcerpt | None = None
        self._thread: QThread | None = None
        self._submitted: feedback_client.SubmitResult | None = None
        self._pending: list[OutgoingAttachment] = []
        self._dirty_hint = ""
        self._diagnostics = diagnostics
        self._task_run_id = task_run_id
        self._dump_root = dump_root
        self._preselect_session = Path(preselect_session) if preselect_session else None
        self._selected_bundle_session: Path | None = None
        self._bundle_zip: Path | None = None
        self._thin_session: Path | None = None
        self._draft_bundle_path: Path | None = None
        self._submission_key = ""
        self._package_seq = 0
        self._package_type = ""

        self._build_ui()
        self._wire_submission_key_invalidation()
        self._load_draft()
        self._reload_log_days()
        self._on_kind_changed()
        self._refresh_bundle_summary()
        self._apply_bundle_preselect()

    # ─── 界面 ───────────────────────────────────────────

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)

        subtitle = QLabel(tr(
            "缺陷、功能建议、文档问题、账号同步问题都可以在这里提交；"
            "可在「帮助 → 我的反馈」查看回复，同时仍可能发到你填写的邮箱。"))
        subtitle.setWordWrap(True)
        layout.addWidget(subtitle)

        form = QFormLayout()
        form.setSpacing(10)
        form.setContentsMargins(0, 4, 0, 0)

        self._kind_combo = AutoWidthComboBox(width_mode=ComboWidthMode.FULL)
        for kind in FEEDBACK_KINDS:
            self._kind_combo.addItem(tr(kind.label), kind.key)
        self._kind_combo.setCurrentIndex(
            max(0, self._kind_combo.findData(DEFAULT_KIND)))
        self._kind_combo.currentIndexChanged.connect(self._on_kind_changed)
        form.addRow(tr("类型"), self._kind_combo)

        self._email_edit = QLineEdit()
        self._email_edit.setPlaceholderText(tr("必填：用于联系，回复也可在「我的反馈」中查看"))
        self._email_edit.setMaxLength(254)
        form.addRow(tr("邮箱"), self._email_edit)

        self._title_edit = QLineEdit()
        self._title_edit.setPlaceholderText(tr("一句话说清问题或建议"))
        self._title_edit.setMaxLength(120)
        form.addRow(tr("标题"), self._title_edit)
        layout.addLayout(form)

        self._hint_label = QLabel()
        self._hint_label.setWordWrap(True)
        self._hint_label.setStyleSheet("color: palette(mid); font-size: 12px;")
        layout.addWidget(self._hint_label)

        body_group = QGroupBox(tr("详细描述"))
        body_layout = QVBoxLayout(body_group)
        self._body_edit = FeedbackTextEdit()
        self._body_edit.setPlaceholderText(_BODY_PLACEHOLDER)
        self._body_edit.setMinimumHeight(130)
        self._body_edit.imagePasted.connect(self._add_pasted_image)
        body_layout.addWidget(self._body_edit)
        layout.addWidget(body_group, 1)

        # 复现细节：只对需要它的类型显示，且**全部可选**——不填也能提交。
        self._detail_group = QGroupBox(tr("复现细节（可选，填了更容易定位）"))
        detail_form = QFormLayout(self._detail_group)
        detail_form.setSpacing(8)
        self._steps_edit = QPlainTextEdit()
        self._steps_edit.setPlaceholderText(tr("依次做了什么，点哪个按钮"))
        self._steps_edit.setFixedHeight(64)
        detail_form.addRow(tr("复现步骤"), self._steps_edit)
        self._expect_edit = QLineEdit()
        self._expect_edit.setPlaceholderText(tr("本来应该是什么样"))
        detail_form.addRow(tr("预期结果"), self._expect_edit)
        self._actual_edit = QLineEdit()
        self._actual_edit.setPlaceholderText(tr("实际是什么样"))
        detail_form.addRow(tr("实际结果"), self._actual_edit)
        self._freq_combo = AutoWidthComboBox(width_mode=ComboWidthMode.FULL)
        for value, label in FREQUENCY_CHOICES:
            self._freq_combo.addItem(tr(label), value)
        detail_form.addRow(tr("出现频率"), self._freq_combo)
        layout.addWidget(self._detail_group)

        layout.addWidget(self._build_attachment_group())
        layout.addWidget(self._build_bundle_group())
        layout.addWidget(self._build_privacy_label())

        self._status_label = QLabel()
        self._status_label.setWordWrap(True)
        self._status_label.setMinimumHeight(34)
        self._status_label.setStyleSheet("color: palette(mid);")
        layout.addWidget(self._status_label)

        layout.addLayout(self._build_button_row())

    def _build_attachment_group(self) -> QGroupBox:
        group = QGroupBox(tr("截图与日志"))
        box = QVBoxLayout(group)
        box.setSpacing(8)

        shot_row = QHBoxLayout()
        self._paste_btn = QPushButton(tr("粘贴截图 (Ctrl+V)"))
        self._paste_btn.clicked.connect(self._paste_from_clipboard)
        self._pick_btn = QPushButton(tr("选择图片…"))
        self._pick_btn.clicked.connect(self._pick_images)
        self._remove_btn = QPushButton(tr("移除所选"))
        self._remove_btn.clicked.connect(self._remove_selected_shot)
        apply_button_style(self._paste_btn, self._pick_btn)
        apply_button_style(self._remove_btn, variant="neutral")
        shot_row.addWidget(self._paste_btn)
        shot_row.addWidget(self._pick_btn)
        shot_row.addWidget(self._remove_btn)
        shot_row.addStretch()
        self._shot_count_label = QLabel()
        self._shot_count_label.setStyleSheet("color: palette(mid); font-size: 12px;")
        shot_row.addWidget(self._shot_count_label)
        box.addLayout(shot_row)

        self._shot_list = QListWidget()
        self._shot_list.setViewMode(QListWidget.ViewMode.IconMode)
        self._shot_list.setIconSize(QSize(96, 54))
        self._shot_list.setResizeMode(QListWidget.ResizeMode.Adjust)
        self._shot_list.setMovement(QListWidget.Movement.Static)
        self._shot_list.setFixedHeight(104)
        self._shot_list.itemDoubleClicked.connect(lambda _item: self._view_selected_shot())
        box.addWidget(self._shot_list)

        log_row = QHBoxLayout()
        self._log_check = QCheckBox(tr("附加最近日志"))
        self._log_check.setChecked(True)
        self._log_check.toggled.connect(self._refresh_log_state)
        self._log_day_combo = AutoWidthComboBox(width_mode=ComboWidthMode.POPUP)
        self._log_day_combo.currentIndexChanged.connect(self._refresh_log_state)
        self._log_preview_btn = QPushButton(tr("预览日志"))
        self._log_preview_btn.clicked.connect(self._preview_log)
        apply_button_style(self._log_preview_btn)
        self._log_size_label = QLabel()
        self._log_size_label.setStyleSheet("color: palette(mid); font-size: 12px;")
        log_row.addWidget(self._log_check)
        log_row.addWidget(self._log_day_combo)
        log_row.addWidget(self._log_preview_btn)
        log_row.addWidget(self._log_size_label)
        log_row.addStretch()
        box.addLayout(log_row)
        return group

    def _build_bundle_group(self) -> QGroupBox:
        group = QGroupBox(tr("诊断包"))
        layout = QVBoxLayout(group)
        layout.setSpacing(6)

        row = QHBoxLayout()
        row.setSpacing(8)
        self._bundle_pick_btn = QPushButton(tr("选择诊断包…"))
        self._bundle_pick_btn.clicked.connect(self._pick_bundle)
        self._bundle_preview_btn = QPushButton(tr("预览画面"))
        self._bundle_preview_btn.setEnabled(False)
        self._bundle_preview_btn.clicked.connect(self._preview_bundle_frames)
        self._bundle_thin_btn = QPushButton(tr("改为只提交最后一段"))
        self._bundle_thin_btn.setVisible(False)
        self._bundle_thin_btn.clicked.connect(self._thin_selected_bundle)
        self._bundle_clear_btn = QPushButton(tr("移除"))
        self._bundle_clear_btn.setVisible(False)
        self._bundle_clear_btn.clicked.connect(self._clear_bundle_selection)
        apply_button_style(self._bundle_pick_btn, self._bundle_preview_btn)
        apply_button_style(self._bundle_thin_btn, self._bundle_clear_btn, variant="neutral")
        row.addWidget(self._bundle_pick_btn)
        row.addWidget(self._bundle_preview_btn)
        row.addWidget(self._bundle_thin_btn)
        row.addWidget(self._bundle_clear_btn)
        row.addStretch()
        layout.addLayout(row)

        self._bundle_summary = QLabel(tr("未附带"))
        self._bundle_summary.setWordWrap(True)
        self._bundle_summary.setStyleSheet("color: palette(mid); font-size: 12px;")
        layout.addWidget(self._bundle_summary)

        self._bundle_log_note = QLabel(tr("将同时上传诊断包与日志，二者都会附上"))
        self._bundle_log_note.setStyleSheet("color: palette(mid); font-size: 12px;")
        self._bundle_log_note.setVisible(False)
        layout.addWidget(self._bundle_log_note)
        return group

    def _build_privacy_label(self) -> QLabel:
        label = QLabel(tr(
            "日志会自动遮盖本机用户目录、令牌、设备序号与匿名标识；截图里的账号、"
            "角色名、ADB 序列号需要你自己确认遮挡。提交前可以用「预览」核对全部内容。"
            "诊断包里是任务识别画面，不会自动打码，提交前请用「预览画面」看过。"))
        label.setWordWrap(True)
        label.setStyleSheet("color: #b06a00; font-size: 12px;")
        return label

    def _build_button_row(self) -> QHBoxLayout:
        row = QHBoxLayout()
        self._guide_btn = QPushButton(tr("详细规范"))
        self._guide_btn.clicked.connect(self._open_issue_guide)
        self._group_btn = QPushButton(tr("扫码加群"))
        self._group_btn.clicked.connect(self._open_group_qr)
        self._github_btn = QPushButton(tr("GitHub 反馈"))
        self._github_btn.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl(NEW_ISSUE_URL)))
        apply_button_style(self._guide_btn, self._group_btn, self._github_btn,
                           variant="neutral")
        row.addWidget(self._guide_btn)
        row.addWidget(self._group_btn)
        row.addWidget(self._github_btn)
        row.addStretch()

        self._preview_btn = QPushButton(tr("预览"))
        self._preview_btn.clicked.connect(self._preview_payload)
        self._retry_btn = QPushButton(tr("补传附件"))
        self._retry_btn.clicked.connect(self._retry_attachments)
        self._retry_btn.setVisible(False)
        self._submit_btn = QPushButton(tr("提交"))
        self._submit_btn.setDefault(True)
        self._submit_btn.clicked.connect(self._submit)
        self._close_btn = QPushButton(tr("关闭"))
        self._close_btn.clicked.connect(self.reject)
        apply_button_style(self._preview_btn, self._retry_btn, self._submit_btn)
        apply_button_style(self._close_btn, variant="neutral")
        row.addWidget(self._preview_btn)
        row.addWidget(self._retry_btn)
        row.addWidget(self._submit_btn)
        row.addWidget(self._close_btn)
        return row

    # ─── 类型 ───────────────────────────────────────────

    def _kind_key(self) -> str:
        value = self._kind_combo.currentData()
        return value if isinstance(value, str) and value in KIND_BY_KEY else DEFAULT_KIND

    def _on_kind_changed(self, *_args) -> None:
        kind = KIND_BY_KEY[self._kind_key()]
        # 建议类不显示复现细节：不能用 Bug 的表格把「提建议」变成填表。
        self._detail_group.setVisible(kind.detail_fields)
        self._hint_label.setText(tr(kind.evidence_hint))

    # ─── 诊断包 ─────────────────────────────────────────

    def _bundle_root(self) -> Path:
        if self._dump_root is not None:
            return Path(self._dump_root)
        diagnostics = self._diagnostics
        if diagnostics is not None:
            return Path(diagnostics.dump_root)
        return default_diagnostics_dump_root()

    def _active_writing_dir(self) -> Path | None:
        diagnostics = self._diagnostics
        if diagnostics is None:
            return None
        dumper = getattr(diagnostics, "dumper", None)
        if dumper is None or not getattr(dumper, "active", False):
            return None
        return getattr(dumper, "session_dir", None)

    def _wire_submission_key_invalidation(self) -> None:
        for sig in (
            self._kind_combo.currentIndexChanged,
            self._email_edit.textChanged,
            self._title_edit.textChanged,
            self._body_edit.textChanged,
            self._steps_edit.textChanged,
            self._expect_edit.textChanged,
            self._actual_edit.textChanged,
            self._freq_combo.currentIndexChanged,
            self._log_check.toggled,
            self._log_day_combo.currentIndexChanged,
        ):
            sig.connect(self._invalidate_submission_key)

    def _invalidate_submission_key(self, *_args) -> None:
        if self._submitted is None:
            self._submission_key = ""

    def _cleanup_bundle_zip(self) -> None:
        if self._bundle_zip is not None:
            try:
                self._bundle_zip.unlink(missing_ok=True)
            except OSError:
                pass
            self._bundle_zip = None

    def _info_by_path(self, path: str | Path | None) -> DiagnosticSessionInfo | None:
        if not path:
            return None
        return inspect_session(Path(path), writing_dir=self._active_writing_dir())

    def _selected_bundle_path(self) -> Path | None:
        return self._selected_bundle_session

    def _selected_bundle(self) -> DiagnosticSessionInfo | None:
        return self._info_by_path(self._selected_bundle_session)

    def _select_bundle_path(self, path: Path | None) -> None:
        self._selected_bundle_session = Path(path) if path is not None else None
        self._thin_session = None
        self._cleanup_bundle_zip()
        self._package_seq = 0
        self._package_type = ""
        self._invalidate_submission_key()
        self._refresh_bundle_summary()

    def _pick_bundle(self) -> None:
        dialog = DiagnosticBundlePickerDialog(
            dump_root=self._bundle_root(),
            diagnostics=self._diagnostics,
            current_selection=self._selected_bundle_session,
            parent=self,
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            chosen = dialog.selected_path()
            if chosen is not None:
                self._select_bundle_path(chosen)

    def _refresh_bundle_summary(self) -> None:
        info = self._selected_bundle()
        if info is None:
            self._bundle_summary.setText(tr("未附带"))
            self._bundle_summary.setToolTip("")
            self._bundle_pick_btn.setText(tr("选择诊断包…"))
        else:
            marks = []
            if info.over_upload_limit:
                marks.append(tr("超过 64MB"))
            if info.truncated:
                marks.append(tr("已截断"))
            if info.mid_start:
                marks.append(tr("中途开启"))
            if info.writing:
                marks.append(tr("仍在写入，结束后或停止落盘后再附上"))
            suffix = (" · " + " · ".join(marks)) if marks else ""
            self._bundle_summary.setText(
                tr("已选：{source} · {n} 帧 · {size} · 目录 {dir_name}").format(
                    source=info.label,
                    n=info.frame_count,
                    size=format_byte_size(info.nbytes),
                    dir_name=info.path.name,
                )
                + suffix
            )
            self._bundle_summary.setToolTip(str(info.path))
            self._bundle_pick_btn.setText(tr("更换诊断包…"))
        can_preview = bool(
            info is not None and not info.old_format and info.frame_count > 0
        )
        self._bundle_preview_btn.setEnabled(can_preview)
        self._bundle_clear_btn.setVisible(self._selected_bundle_session is not None)
        log_on = bool(self._excerpt is not None and self._log_check.isChecked())
        self._bundle_log_note.setVisible(info is not None and log_on)
        self._bundle_thin_btn.setVisible(bool(info is not None and info.over_upload_limit))

    def _preview_bundle_frames(self) -> None:
        path = self._selected_bundle_path()
        if path is None:
            return
        if not path.exists():
            self._set_status(tr("所选诊断包已不可用"), error=True)
            self._clear_bundle_selection()
            return
        dialog = DiagnosticBundlePreviewDialog(path, self)
        dialog.exec()

    def _thin_selected_bundle(self) -> None:
        info = self._selected_bundle()
        if info is None:
            return
        try:
            path = write_thin_session(info.path, max_bytes=MAX_UPLOAD_BYTES)
        except (OSError, ValueError) as exc:
            self._set_status(tr("瘦包失败：{error}").format(error=exc), error=True)
            return
        self._select_bundle_path(path)
        self._thin_session = path
        self._set_status(tr("已改为只提交最后一段瘦包"))

    def _clear_bundle_selection(self) -> None:
        self._select_bundle_path(None)

    def _apply_bundle_preselect(self) -> None:
        if self._preselect_session is not None:
            path = self._preselect_session
            info = self._info_by_path(path)
            if info is None or info.old_format or not path.exists():
                self._set_status(tr("预选的诊断包不可用（旧格式或不存在）"))
                return
            if info.writing:
                self._set_status(tr("预选的诊断包仍在写入，结束后或停止落盘后再附上"))
                return
            self._select_bundle_path(path)
            self._set_status(
                tr("已预选诊断包：{source} · {n} 帧").format(
                    source=info.label, n=info.frame_count,
                )
            )
            return
        if self._draft_bundle_path is None:
            return
        path = self._draft_bundle_path
        info = self._info_by_path(path)
        if info is None or not info.selectable or not path.exists():
            self._set_status(tr("草稿里的诊断包已不可用"))
            return
        self._select_bundle_path(path)

    def _validate_bundle(self) -> str:
        path = self._selected_bundle_path()
        if path is None:
            return ""
        if not path.exists():
            self._clear_bundle_selection()
            return tr("所选诊断包已不可用")
        info = inspect_session(
            path,
            writing_dir=self._active_writing_dir(),
        )
        if info is None or info.old_format:
            self._clear_bundle_selection()
            return tr("所选诊断包已不可用")
        if info.writing:
            return tr("诊断包仍在写入，结束后或停止落盘后再附上")
        if info.over_upload_limit:
            return tr("诊断包超过 64MB，请改为只提交最后一段或取消勾选")
        return ""

    def _pack_selected_bundle(self) -> Path | None:
        info = self._selected_bundle()
        if info is None:
            self._bundle_zip = None
            return None
        dest = Path(self._bundle_root()) / ".tmp" / f"{info.path.name}.zip"
        dest.parent.mkdir(parents=True, exist_ok=True)
        pack_diagnostic_session(info.path, dest, thin=False, max_bytes=MAX_UPLOAD_BYTES)
        self._bundle_zip = dest
        return dest

    # ─── 截图 ───────────────────────────────────────────

    def _add_pasted_image(self, image: QImage) -> None:
        self._append_image(image)

    def _paste_from_clipboard(self) -> None:
        clipboard = QApplication.clipboard()
        image = clipboard.image() if clipboard is not None else QImage()
        if image.isNull():
            self._set_status(tr("剪贴板里没有图片"), error=True)
            return
        self._append_image(image)

    def _pick_images(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(
            self, tr("选择图片"), "", tr("图片 (*.png *.jpg *.jpeg *.webp)"))
        for path in paths:
            image = QImage(path)
            if image.isNull():
                self._set_status(tr("无法读取图片：{name}").format(
                    name=path.replace("\\", "/").rsplit("/", 1)[-1]), error=True)
                continue
            self._append_image(image)

    def _append_image(self, image: QImage) -> None:
        if len(self._shots) >= MAX_SCREENSHOTS:
            self._set_status(tr("最多附加 {n} 张截图").format(n=MAX_SCREENSHOTS),
                             error=True)
            return
        try:
            attachment = attachment_from_image(image, index=len(self._shots) + 1)
        except AttachmentError as error:
            self._set_status(str(error), error=True)
            return
        self._shots.append(attachment)
        self._invalidate_submission_key()
        self._refresh_shot_list()
        self._set_status(tr("已附加 1 张截图（已压缩到 {kb} KB）").format(
            kb=max(1, len(attachment.data) // 1024)))

    def _refresh_shot_list(self) -> None:
        self._shot_list.clear()
        for attachment in self._shots:
            pixmap = QPixmap()
            pixmap.loadFromData(attachment.data)
            text = f"{attachment.name}\n{max(1, len(attachment.data) // 1024)} KB"
            if pixmap.isNull():
                item = QListWidgetItem(text)
            else:
                icon = QIcon(pixmap.scaled(
                    96, 54, Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation))
                item = QListWidgetItem(icon, text)
            item.setData(Qt.ItemDataRole.UserRole, attachment.name)
            self._shot_list.addItem(item)
        self._shot_count_label.setText(
            tr("{n}/{limit} 张").format(n=len(self._shots), limit=MAX_SCREENSHOTS))

    def _remove_selected_shot(self) -> None:
        row = self._shot_list.currentRow()
        if row < 0 or row >= len(self._shots):
            return
        del self._shots[row]
        self._invalidate_submission_key()
        self._refresh_shot_list()

    def _view_selected_shot(self) -> None:
        row = self._shot_list.currentRow()
        if row < 0 or row >= len(self._shots):
            return
        pixmap = QPixmap()
        pixmap.loadFromData(self._shots[row].data)
        if pixmap.isNull():
            return
        viewer = QDialog(self)
        viewer.setWindowTitle(tr("截图预览"))
        box = QVBoxLayout(viewer)
        label = QLabel()
        label.setPixmap(pixmap.scaled(
            820, 620, Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation))
        box.addWidget(label)
        viewer.exec()

    # ─── 日志 ───────────────────────────────────────────

    def _reload_log_days(self) -> None:
        self._log_day_combo.blockSignals(True)
        self._log_day_combo.clear()
        days = logtail.available_days()
        for day in days:
            self._log_day_combo.addItem(f"{day:%Y-%m-%d}", day)
        self._log_day_combo.blockSignals(False)
        if not days:
            self._log_check.setChecked(False)
            self._log_check.setEnabled(False)
            self._log_size_label.setText(tr("没有找到日志文件"))
            return
        # 选项装好后必须自己算一次：combo 的 currentIndexChanged 在装配期被
        # blockSignals 挡掉了，不主动刷新会让「附加最近日志」勾着却什么都没附。
        self._refresh_log_state()

    def _selected_log_day(self):
        value = self._log_day_combo.currentData()
        return value if hasattr(value, "year") else None

    def _refresh_log_state(self, *_args) -> None:
        if not self._log_check.isChecked() or not self._log_check.isEnabled():
            self._excerpt = None
            self._log_preview_btn.setEnabled(False)
            if self._log_check.isEnabled():
                self._log_size_label.setText("")
            if getattr(self, "_bundle_log_note", None) is not None:
                self._refresh_bundle_summary()
            return
        self._excerpt = logtail.read_excerpt(self._selected_log_day())
        self._log_preview_btn.setEnabled(self._excerpt is not None)
        if self._excerpt is None:
            self._log_check.setChecked(False)
            self._set_status(tr("这一天没有可用的日志文件"), error=True)
            if getattr(self, "_bundle_log_note", None) is not None:
                self._refresh_bundle_summary()
            return
        size_kb = max(1, len(self._excerpt.text.encode("utf-8")) // 1024)
        suffix = tr("，已截断") if self._excerpt.truncated else ""
        self._log_size_label.setText(tr("约 {kb} KB（已脱敏{suffix}）").format(
            kb=size_kb, suffix=suffix))
        if getattr(self, "_bundle_log_note", None) is not None:
            self._refresh_bundle_summary()

    def _preview_log(self) -> None:
        if self._excerpt is None:
            return
        self._show_text_dialog(tr("日志预览（将随反馈提交）"), self._excerpt.text)

    # ─── 校验与提交 ─────────────────────────────────────

    def _fields(self) -> dict:
        fields: dict[str, str] = {}
        # 按类型元数据判断，不看控件可见性：可见性是展示问题，对话框尚未 show
        # 时 isVisible() 恒为 False，用它做判断会把用户填好的细节静默丢掉。
        if KIND_BY_KEY[self._kind_key()].detail_fields:
            steps = self._steps_edit.toPlainText().strip()
            expect = self._expect_edit.text().strip()
            actual = self._actual_edit.text().strip()
            frequency = self._freq_combo.currentData()
            if steps:
                fields["steps"] = steps
            if expect:
                fields["expected"] = expect
            if actual:
                fields["actual"] = actual
            if isinstance(frequency, str) and frequency:
                fields["frequency"] = frequency
        return fields

    def _attachments(self) -> list[OutgoingAttachment]:
        items = list(self._shots)
        if self._excerpt is not None and self._log_check.isChecked():
            items.append(OutgoingAttachment(
                name=self._excerpt.name, kind="log", mime="text/plain",
                data=self._excerpt.text.encode("utf-8")))
        return items

    def _host_extras(self) -> dict:
        """主窗口愿意提供的定位信息（布局名）。取不到就算了，不逼宿主实现接口。"""
        extra: dict[str, str] = {}
        host = self.parent()
        manager = getattr(host, "_layout_manager", None)
        if manager is not None:
            try:
                key = manager.get_active_layout_key()
            except Exception:  # noqa: BLE001 - 环境信息缺失不影响提交
                key = ""
            if isinstance(key, str) and key:
                extra["layout"] = key
        return extra

    def _validate(self) -> str:
        if not is_valid_email(normalize_email(self._email_edit.text())):
            return tr("请填写用于联系的邮箱")
        if not self._title_edit.text().strip():
            return tr("请填写标题")
        if not self._body_edit.toPlainText().strip():
            return tr("请填写详细描述")
        return self._validate_bundle()

    def _submit(self) -> None:
        if self._thread is not None and self._thread.isRunning():
            return
        if self._submitted is not None:
            return
        problem = self._validate()
        if problem:
            self._set_status(problem, error=True)
            return
        self._pending = self._attachments()
        bundle_info = self._selected_bundle()
        self._cleanup_bundle_zip()
        self._package_seq = 0
        self._package_type = ""
        pack_session: Path | None = None
        pack_dest: Path | None = None
        if not self._submission_key:
            self._submission_key = feedback_client.new_submission_key()
        kwargs: dict[str, Any] = {
            "kind": self._kind_key(),
            "title": self._title_edit.text().strip(),
            "body": self._body_edit.toPlainText().strip(),
            "email": normalize_email(self._email_edit.text()),
            "fields": self._fields(),
            "env": collect_environment(extra=self._host_extras()),
            "attachments": list(self._pending),
            "submission_key": self._submission_key,
        }
        if bundle_info is not None:
            pack_session = bundle_info.path
            pack_dest = Path(self._bundle_root()) / ".tmp" / f"{bundle_info.path.name}.zip"
            kwargs["package_type"] = bundle_info.package_type
            self._package_seq = len(self._pending) + 1
            self._package_type = bundle_info.package_type
        self._set_busy(True)
        self._set_status(tr("正在打包诊断包…") if pack_session is not None else tr("正在提交…"))
        thread = FeedbackSubmitThread(
            kwargs, self, pack_session=pack_session, pack_dest=pack_dest,
        )
        thread.status.connect(self._set_status)
        thread.packed.connect(self._on_bundle_packed)
        thread.progress.connect(self._on_progress)
        thread.succeeded.connect(self._on_submitted)
        thread.failed.connect(self._on_failure)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(self._on_thread_finished)
        self._thread = thread
        thread.start()

    def _on_bundle_packed(self, dest: Path) -> None:
        self._bundle_zip = Path(dest)

    def _on_progress(self, done: int, total: int, name: str) -> None:
        if total <= 0:
            return
        if name:
            self._set_status(tr("正在上传附件 {done}/{total}：{name}").format(
                done=done + 1, total=total, name=name))
        else:
            self._set_status(tr("正文已提交，附件完成 {done}/{total}").format(
                done=done, total=total))


    def _remember_receipt(self, result: feedback_client.SubmitResult) -> None:
        feedback_receipts.save_receipt(
            feedback_id=result.id,
            ticket=result.ticket,
            title=self._title_edit.text().strip(),
            kind=self._kind_key(),
        )

    def _on_submitted(self, result: feedback_client.SubmitResult) -> None:
        self._submitted = result
        self._remember_receipt(result)
        feedback_draft.clear_draft()
        self._set_busy(False)
        self._submit_btn.setEnabled(False)
        if result.complete:
            email = normalize_email(self._email_edit.text())
            self._retry_btn.setVisible(False)
            self._set_status(tr("已提交，编号 {id}。可在「帮助 → 我的反馈」查看回复，同时仍可能发到 {email}。").format(
                id=result.id, email=email))
            self._show_submitted_confirmation(result.id, email)
            return
        failed = "、".join(item.name for item in result.failures)
        self._retry_btn.setVisible(True)
        self._set_status(tr(
            "正文已提交，编号 {id}；{n} 个附件没传上去（{names}）。"
            "可以点「补传附件」重试，正文不会重复提交；诊断包仍留在本机。").format(
            id=result.id, n=len(result.failures), names=failed), error=True)

    def _retry_attachments(self) -> None:
        if self._submitted is None:
            return
        if not self._pending and self._bundle_zip is None:
            return
        if self._thread is not None and self._thread.isRunning():
            return
        self._set_busy(True)
        self._retry_btn.setEnabled(False)
        self._set_status(tr("正在补传附件…"))
        thread = FeedbackAttachThread(
            self._submitted.id, self._submitted.ticket,
            list(self._pending), self,
            package=self._bundle_zip, package_seq=self._package_seq,
            package_name=self._bundle_zip.name if self._bundle_zip is not None else "",
            package_type=self._package_type)
        thread.progress.connect(self._on_progress)
        thread.succeeded.connect(self._on_retried)
        thread.failed.connect(self._on_failure)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(self._on_thread_finished)
        self._thread = thread
        thread.start()

    def _on_retried(self, uploaded: int, failures: tuple) -> None:
        self._set_busy(False)
        self._retry_btn.setEnabled(True)
        if not failures and self._submitted is not None:
            email = normalize_email(self._email_edit.text())
            self._submitted = feedback_client.SubmitResult(
                id=self._submitted.id, ticket=self._submitted.ticket,
                uploaded=uploaded, declared=self._submitted.declared, failures=())
            self._retry_btn.setVisible(False)
            self._set_status(tr("附件已全部传上去，编号 {id}。").format(
                id=self._submitted.id))
            self._show_submitted_confirmation(self._submitted.id, email)
            return
        names = "、".join(item.name for item in failures)
        self._set_status(tr("还有 {n} 个附件没传上去：{names}").format(
            n=len(failures), names=names), error=True)

    def _on_failure(self, message: str) -> None:
        self._set_busy(False)
        self._retry_btn.setEnabled(True)
        self._set_status(message, error=True)

    def _on_thread_finished(self) -> None:
        self._thread = None
        if self._submitted is None:
            self._submit_btn.setEnabled(True)

    def _set_busy(self, busy: bool) -> None:
        for widget in (self._submit_btn, self._preview_btn, self._paste_btn,
                       self._pick_btn, self._remove_btn, self._log_check,
                       self._log_day_combo, self._kind_combo,
                       self._bundle_pick_btn, self._bundle_preview_btn,
                       self._bundle_thin_btn, self._bundle_clear_btn):
            widget.setEnabled(not busy)
        if not busy:
            self._refresh_bundle_summary()
            self._submit_btn.setEnabled(self._submitted is None)

    def _set_status(self, text: str, *, error: bool = False) -> None:
        self._status_label.setText(text)
        self._status_label.setStyleSheet(
            "color: #c0392b;" if error else "color: palette(mid);")

    def _build_submitted_dialog(self, feedback_id: str, email: str) -> QDialog:
        popup = QDialog(self)
        popup.setWindowTitle(tr("反馈已提交"))
        popup.setMinimumWidth(420)
        box = QVBoxLayout(popup)
        box.setContentsMargins(20, 18, 20, 16)
        box.setSpacing(10)

        heading = QLabel(tr("反馈已提交，请等待回复"))
        heading.setWordWrap(True)
        heading.setStyleSheet("font-size: 16px; font-weight: 700; color: #1f7a3f;")
        box.addWidget(heading)

        detail = QLabel(
            tr("反馈编号：{id}\n请保存编号；可在「帮助 → 我的反馈」查看回复，同时仍可能发到 {email}。").format(
                id=feedback_id, email=email,
            )
        )
        detail.setWordWrap(True)
        detail.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        box.addWidget(detail)

        notice = QLabel(tr("作者精力有限，不承诺 SLA 时间，还请谅解。"))
        notice.setWordWrap(True)
        notice.setStyleSheet("color: #b06a00; font-size: 12px;")
        box.addWidget(notice)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        ok_btn = QPushButton(tr("知道了"))
        ok_btn.setDefault(True)
        ok_btn.clicked.connect(popup.accept)
        apply_button_style(ok_btn, variant="action")
        btn_row.addWidget(ok_btn)
        box.addLayout(btn_row)
        return popup

    def _show_submitted_confirmation(self, feedback_id: str, email: str) -> None:
        self._build_submitted_dialog(feedback_id, email).exec()

    # ─── 预览 ───────────────────────────────────────────

    def _preview_payload(self) -> None:
        """把「将要上传的全部内容」摊开给用户看——这是这套渠道的信任基础。"""
        self._show_text_dialog(tr("将要提交的内容"), self._payload_preview_text())

    def _payload_preview_text(self) -> str:
        """预览正文。独立成函数，测试才能核对「到底会发出去什么」。"""
        kind = KIND_BY_KEY[self._kind_key()]
        lines = [
            tr("类型：{label}（{key}）").format(label=tr(kind.label), key=kind.key),
            tr("标题：{text}").format(text=self._title_edit.text().strip() or tr("（空）")),
            tr("邮箱：{text}").format(
                text=normalize_email(self._email_edit.text()) or tr("（空）")),
            "",
            tr("详细描述："),
            self._body_edit.toPlainText().strip() or tr("（空）"),
            "",
            tr("复现细节："),
        ]
        fields = self._fields()
        if fields:
            lines.extend(f"  {key}: {value}" for key, value in fields.items())
        else:
            lines.append(tr("  （无）"))
        lines.extend([
            "",
            tr("环境信息（自动采集，不含用户名/角色名/路径）："),
            *(f"  {key}: {value}" for key, value
              in collect_environment(extra=self._host_extras()).items()),
            "",
            tr("附件："),
        ])
        attachments = self._attachments()
        if not attachments:
            lines.append(tr("  （无）"))
        for attachment in attachments:
            lines.append(f"  {attachment.name}（{attachment.kind}, "
                         f"{max(1, len(attachment.data) // 1024)} KB）")
        lines.extend(["", tr("诊断包：")])
        info = self._selected_bundle()
        if info is None:
            lines.append(tr("（无）"))
        else:
            marks = []
            if info.truncated:
                marks.append(tr("已截断"))
            if info.mid_start:
                marks.append(tr("中途开启"))
            extra = ("，" + "，".join(marks)) if marks else ""
            lines.append(
                tr("{name}（{source}，{n} 帧，{size}{extra}）").format(
                    name=info.path.name, source=info.label,
                    n=info.frame_count, size=format_byte_size(info.nbytes),
                    extra=extra,
                )
            )
            if info.over_upload_limit:
                lines.append(tr("当前无法作为完整包提交"))
            else:
                lines.append(tr("将在点提交时打包上传"))
        if self._excerpt is not None and self._log_check.isChecked():
            lines.extend(["", tr("日志片段（前 40 行，已脱敏）："),
                          *self._excerpt.text.splitlines()[:40]])
        return "\n".join(lines)

    def _show_text_dialog(self, title: str, text: str) -> None:
        viewer = QDialog(self)
        viewer.setWindowTitle(title)
        viewer.resize(720, 560)
        box = QVBoxLayout(viewer)
        view = QPlainTextEdit()
        view.setReadOnly(True)
        view.setPlainText(text)
        box.addWidget(view)
        row = QHBoxLayout()
        row.addStretch()
        close_btn = QPushButton(tr("关闭"))
        close_btn.clicked.connect(viewer.accept)
        apply_button_style(close_btn, variant="neutral")
        row.addWidget(close_btn)
        box.addLayout(row)
        viewer.exec()

    # ─── 草稿 ───────────────────────────────────────────

    def _dirty(self) -> bool:
        return any((
            self._title_edit.text().strip(),
            self._body_edit.toPlainText().strip(),
            self._email_edit.text().strip(),
            self._steps_edit.toPlainText().strip(),
            self._expect_edit.text().strip(),
            self._actual_edit.text().strip(),
        ))

    def _save_draft(self) -> None:
        if self._submitted is not None or not self._dirty():
            return
        data = {
            "kind": self._kind_key(),
            "email": self._email_edit.text().strip(),
            "title": self._title_edit.text(),
            "body": self._body_edit.toPlainText(),
            "steps": self._steps_edit.toPlainText(),
            "expected": self._expect_edit.text(),
            "actual": self._actual_edit.text(),
            "frequency": self._freq_combo.currentData() or "",
        }
        path = self._selected_bundle_path()
        if path is not None:
            data["diagnostic_session"] = str(path)
        feedback_draft.save_draft(data)

    def _load_draft(self) -> None:
        data = feedback_draft.load_draft()
        if not data:
            return
        index = self._kind_combo.findData(data.get("kind") or DEFAULT_KIND)
        if index >= 0:
            self._kind_combo.setCurrentIndex(index)
        self._email_edit.setText(str(data.get("email") or ""))
        self._title_edit.setText(str(data.get("title") or ""))
        self._body_edit.setPlainText(str(data.get("body") or ""))
        self._steps_edit.setPlainText(str(data.get("steps") or ""))
        self._expect_edit.setText(str(data.get("expected") or ""))
        self._actual_edit.setText(str(data.get("actual") or ""))
        freq_index = self._freq_combo.findData(data.get("frequency") or "")
        if freq_index >= 0:
            self._freq_combo.setCurrentIndex(freq_index)
        raw_session = data.get("diagnostic_session") or ""
        if raw_session:
            self._draft_bundle_path = Path(str(raw_session))
        self._dirty_hint = tr("已恢复上次未提交的草稿（截图需要重新粘贴），"
                              "提交成功后草稿自动清除。")

    def showEvent(self, event) -> None:  # noqa: N802 - Qt API
        super().showEvent(event)
        if self._dirty_hint:
            if not self._status_label.text():
                self._set_status(self._dirty_hint)
            self._dirty_hint = ""

    def reject(self) -> None:
        if self._thread is not None and self._thread.isRunning():
            self._set_status(tr("正在提交，请稍候…"))
            return
        self._save_draft()
        self._cleanup_bundle_zip()
        super().reject()

    def done(self, result: int) -> None:
        self._cleanup_bundle_zip()
        super().done(result)

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt API
        if self._thread is not None and self._thread.isRunning():
            self._set_status(tr("正在提交，请稍候…"))
            event.ignore()
            return
        self._cleanup_bundle_zip()
        super().closeEvent(event)

    # ─── 其它渠道 ───────────────────────────────────────

    def _open_group_qr(self) -> None:
        """用户主动请求时展示交流群二维码。"""
        GroupQrDialog(self).exec()

    @staticmethod
    def _open_issue_guide() -> None:
        """打开用户指南里的反馈规范（本对话框唯一的规范入口）。"""
        QDesktopServices.openUrl(QUrl(ISSUE_GUIDE_URL))
