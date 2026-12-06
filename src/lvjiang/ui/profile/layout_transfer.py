"""用户总览「云端排版 / 创建快照」的界面流程。

页面结构**不进常规同步**：只有用户点按钮才联网。云端排版在一个对话框里
完成下载、更新已有版本、新建并上传；更新他机写入的槽位前必须确认覆盖。

界面文案集中在这里，方便与用户指南逐句对照。
"""

from __future__ import annotations

import sys

from loguru import logger
from PyQt6.QtCore import QThread, pyqtSignal
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from ...core.profile import layout
from ...core.sync import layout_sync
from ...core.sync.client import SyncError
from ...i18n import tr
from ..widgets.combo_box import AutoWidthComboBox
from ..widgets.layout_helpers import add_dialog_footer, dialog_hint, set_status_tone

#: 账号能力一律走进程内唯一会话：自己 new 一个 AccountSession 会与服务端的
#: 「单行会话 + 轮换令牌」打架——两边各自 refresh 就把对方的 access 令牌顶掉。


def is_android() -> bool:
    """Android 只允许下载：页面结构以 PC 为准。"""
    return hasattr(sys, "getandroidapilevel")


def access_token() -> str:
    """当前登录的 access 令牌；未登录或换不到时返回空串。"""
    from ...core.account.service import AccountError, get_session

    session = get_session()
    if session.access_token:
        return session.access_token
    if not session.has_stored_session():
        return ""
    try:
        if session.restore(fetch_summary=False) is None:
            return ""
    except AccountError:
        return ""
    return session.access_token or ""


def _summary(doc: layout.ProfileLayout) -> str:
    groups = doc.overview.groups
    columns = sum(len(group.columns) for group in groups.values())
    return tr("{} 个分组 / {} 列").format(len(groups), columns)


def _local_summary() -> str:
    return _summary(layout.load())


def _remote_summary(remote: layout_sync.RemoteLayout) -> str:
    try:
        return _summary(layout.parse_bytes(remote.decode()))
    except Exception:  # noqa: BLE001 - 远端内容坏了不该挡住「是否下载」的判断
        return tr("无法解析")


def _ask_overwrite(parent: QWidget, remote: layout_sync.RemoteLayout) -> bool:
    """远端由别的设备写入时的覆盖确认；默认不覆盖。"""
    text = tr(
        "远端已有页面结构，且不是本机写入的：\n"
        "{remote}\n"
        "远端结构：{remote_size}\n"
        "本机结构：{local_size}\n"
        "覆盖后，其它设备下载将得到本机结构。"
    ).format(
        remote=remote.describe(),
        remote_size=_remote_summary(remote),
        local_size=_local_summary(),
    )
    answer = QMessageBox.warning(
        parent,
        tr("覆盖远端页面结构？"),
        text,
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
    )
    return answer == QMessageBox.StandardButton.Yes


def _preferred_version_index(versions: list[layout_sync.RemoteLayout]) -> int:
    """列表按 updated_at DESC：优先第一个本机写入，否则 0。"""
    return next(
        (idx for idx, item in enumerate(versions) if item.is_from_this_instance()),
        0,
    )


def _ensure_remote_payload(
    token: str, remote: layout_sync.RemoteLayout,
) -> layout_sync.RemoteLayout:
    """列表项没有正文时按版本号再取一次，供覆盖确认摘要使用。"""
    if remote.payload_base64 or remote.version is None:
        return remote
    try:
        detailed = layout_sync.fetch_version(token, remote.version)
    except SyncError:
        return remote
    return detailed if detailed is not None else remote


class CloudLayoutDialog(QDialog):
    """云端排版对话框（版本列表模式）。"""

    version_combo: AutoWidthComboBox
    name_input: QLineEdit
    download_radio: QRadioButton
    update_radio: QRadioButton
    create_radio: QRadioButton
    confirm_button: QPushButton | None
    cancel_button: QPushButton | None
    chosen_action: str
    chosen_version: int | None
    chosen_name: str


class LegacyLayoutDialog(QDialog):
    """云端排版对话框（老服务端模式）。"""

    upload_radio: QRadioButton
    download_radio: QRadioButton
    confirm_button: QPushButton | None
    cancel_button: QPushButton | None
    chosen_action: str


def build_cloud_layout_dialog(
    parent: QWidget | None,
    versions: list[layout_sync.RemoteLayout],
    local_summary: str,
    *,
    allow_upload: bool = True,
) -> CloudLayoutDialog:
    """云端排版对话框：版本列表 + 下载 / 更新 / 新建。测试不调用 ``exec``。"""
    dialog = CloudLayoutDialog(parent)
    dialog.setWindowTitle(tr("云端排版"))
    dialog.setModal(True)
    dialog.setMinimumWidth(520)
    root = QVBoxLayout(dialog)
    root.setSpacing(10)
    root.addWidget(dialog_hint(
        tr("本机结构：{local_size}").format(local_size=local_summary)))
    root.addWidget(dialog_hint(
        tr("上传只改云端；下载会替换本机结构。其他设备按版本取用。")))

    combo = AutoWidthComboBox()
    for item in versions:
        combo.addItem(item.describe(), item.version)
    if versions:
        combo.setCurrentIndex(_preferred_version_index(versions))
    else:
        combo.setEnabled(False)

    name_label = QLabel(tr("版本名称（可选）："))
    name_input = QLineEdit()
    name_input.setPlaceholderText(tr("例如：书房大屏 / 笔记本"))

    download_radio = QRadioButton(tr("下载所选"))
    update_radio = QRadioButton(tr("用本机更新所选"))
    create_radio = QRadioButton(tr("新建并上传"))

    action_box = QGroupBox(tr("要做的事"))
    action_layout = QVBoxLayout(action_box)
    action_layout.setContentsMargins(12, 8, 12, 12)
    action_layout.setSpacing(8)
    action_layout.addWidget(QLabel(tr("云端版本：")))
    action_layout.addWidget(combo)
    action_layout.addWidget(download_radio)
    action_layout.addWidget(update_radio)
    action_layout.addWidget(create_radio)
    name_row = QHBoxLayout()
    name_row.setSpacing(8)
    name_row.addWidget(name_label)
    name_row.addWidget(name_input, stretch=1)
    action_layout.addLayout(name_row)
    root.addWidget(action_box)

    has_versions = bool(versions)
    download_radio.setEnabled(has_versions)
    update_radio.setEnabled(has_versions and allow_upload)
    create_radio.setEnabled(allow_upload)
    if not allow_upload:
        # 手机端只下载：没有可下载版本时仍保留提示路径。
        if has_versions:
            download_radio.setChecked(True)
        create_radio.setEnabled(False)
        update_radio.setEnabled(False)
    elif has_versions:
        update_radio.setChecked(True)
    else:
        create_radio.setChecked(True)

    def _sync_action() -> None:
        creating = create_radio.isChecked()
        updating = update_radio.isChecked()
        # 名称只在新建时用；更新沿用槽位已有名称，不在这里改。
        name_input.setEnabled(creating)
        combo.setEnabled(has_versions and not creating)
        if creating:
            name_input.clear()
        elif updating:
            name_input.clear()

    download_radio.toggled.connect(lambda _=False: _sync_action())
    update_radio.toggled.connect(lambda _=False: _sync_action())
    create_radio.toggled.connect(lambda _=False: _sync_action())
    _sync_action()

    status = QLabel()
    if not has_versions:
        set_status_tone(
            status, tr("云端还没有页面结构，可以新建并上传本机结构。"))
    else:
        set_status_tone(status, tr("共 {n} 个云端版本").format(n=len(versions)))
    box = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    confirm = box.button(QDialogButtonBox.StandardButton.Ok)
    cancel = box.button(QDialogButtonBox.StandardButton.Cancel)
    if confirm is not None:
        confirm.setText(tr("确定"))
    if cancel is not None:
        cancel.setText(tr("取消"))
    add_dialog_footer(root, box, status_label=status)

    dialog.version_combo = combo
    dialog.name_input = name_input
    dialog.download_radio = download_radio
    dialog.update_radio = update_radio
    dialog.create_radio = create_radio
    dialog.confirm_button = confirm
    dialog.cancel_button = cancel
    dialog.chosen_action = ""
    dialog.chosen_version = None
    dialog.chosen_name = ""

    def accept() -> None:
        if create_radio.isChecked():
            dialog.chosen_action = "create"
        elif update_radio.isChecked():
            dialog.chosen_action = "update"
        else:
            dialog.chosen_action = "download"
        data = combo.currentData()
        dialog.chosen_version = data if isinstance(data, int) else None
        dialog.chosen_name = name_input.text().strip()
        dialog.accept()

    box.accepted.connect(accept)
    box.rejected.connect(dialog.reject)
    return dialog


def build_legacy_layout_dialog(
    parent: QWidget | None,
    local_summary: str,
    *,
    allow_upload: bool = True,
) -> LegacyLayoutDialog:
    """老服务端（无版本列表）：上传本机 / 下载最新。测试不调用 ``exec``。"""
    dialog = LegacyLayoutDialog(parent)
    dialog.setWindowTitle(tr("云端排版"))
    dialog.setModal(True)
    dialog.setMinimumWidth(480)
    root = QVBoxLayout(dialog)
    root.setSpacing(10)
    root.addWidget(dialog_hint(
        tr("本机结构：{local_size}").format(local_size=local_summary)))
    root.addWidget(dialog_hint(
        tr("当前云端尚未提供版本列表，只能上传本机或下载最新一份。")))

    upload_radio = QRadioButton(tr("上传本机"))
    download_radio = QRadioButton(tr("下载最新"))
    upload_radio.setEnabled(allow_upload)
    if allow_upload:
        upload_radio.setChecked(True)
    else:
        download_radio.setChecked(True)

    mode_box = QGroupBox(tr("要做的事"))
    mode_layout = QVBoxLayout(mode_box)
    mode_layout.setContentsMargins(12, 8, 12, 12)
    mode_layout.setSpacing(8)
    mode_layout.addWidget(upload_radio)
    mode_layout.addWidget(download_radio)
    root.addWidget(mode_box)

    status = QLabel()
    set_status_tone(status, tr("本机结构：{local}").format(local=local_summary))
    box = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    confirm = box.button(QDialogButtonBox.StandardButton.Ok)
    cancel = box.button(QDialogButtonBox.StandardButton.Cancel)
    if confirm is not None:
        confirm.setText(tr("确定"))
    if cancel is not None:
        cancel.setText(tr("取消"))
    add_dialog_footer(root, box, status_label=status)

    dialog.upload_radio = upload_radio
    dialog.download_radio = download_radio
    dialog.confirm_button = confirm
    dialog.cancel_button = cancel
    dialog.chosen_action = ""

    def accept() -> None:
        dialog.chosen_action = (
            "upload_legacy" if upload_radio.isChecked() else "download_legacy")
        dialog.accept()

    box.accepted.connect(accept)
    box.rejected.connect(dialog.reject)
    return dialog


def _run_upload(
    parent: QWidget,
    token: str,
    *,
    target_version: int | None = None,
    create_new: bool = False,
    name: str | None = None,
    target_remote: layout_sync.RemoteLayout | None = None,
) -> bool:
    """执行一次上传；成功返回 True（上传不改本机，调用方无需重建）。"""
    try:
        try:
            outcome = layout_sync.upload(
                token,
                target_version=target_version,
                create_new=create_new,
                name=name,
                target_remote=target_remote,
            )
        except layout_sync.LayoutConflict as conflict:
            remote = conflict.remote
            if remote is None:
                QMessageBox.information(
                    parent, tr("云端排版"),
                    tr("云端页面结构在你确认期间被其它设备改写，请先下载或稍后重试。"))
                return False
            remote = _ensure_remote_payload(token, remote)
            if not _ask_overwrite(parent, remote):
                return False
            try:
                outcome = layout_sync.upload(
                    token,
                    force=True,
                    target_version=target_version,
                    create_new=create_new,
                    name=name,
                    target_remote=remote,
                )
            except layout_sync.LayoutConflict:
                QMessageBox.information(
                    parent, tr("云端排版"),
                    tr("云端页面结构在你确认期间被其它设备改写，请先下载或稍后重试。"))
                return False
    except SyncError as error:
        QMessageBox.warning(parent, tr("云端排版"), str(error))
        return False
    except OSError as error:
        QMessageBox.warning(
            parent, tr("云端排版"),
            tr("读取本机页面结构失败：{error}").format(error=error))
        return False

    if outcome.status == "unchanged":
        QMessageBox.information(
            parent, tr("云端排版"), tr("云端与本机一致，无需上传。"))
    else:
        detail = outcome.remote.describe() if outcome.remote else ""
        QMessageBox.information(
            parent, tr("云端排版"),
            tr("已上传页面结构。\n{detail}").format(detail=detail))
    return False


def _run_download(
    parent: QWidget,
    token: str,
    *,
    remote: layout_sync.RemoteLayout | None = None,
    confirm_latest: bool = False,
) -> bool:
    """下载一份结构到本机；成功返回 True，调用方需重建总览。"""
    if remote is None:
        try:
            remote = layout_sync.fetch_remote(token)
        except SyncError as error:
            QMessageBox.warning(parent, tr("云端排版"), str(error))
            return False
        if remote is None:
            QMessageBox.information(
                parent, tr("云端排版"),
                tr("云端还没有页面结构，先在编辑端点一次「上传排版」。"))
            return False
        confirm_latest = True

    if confirm_latest:
        answer = QMessageBox.question(
            parent,
            tr("云端排版"),
            tr(
                "将使用云端的页面结构：\n{remote}\n云端结构：{size}\n本机结构：{local}\n"
                "确认后本机结构立即被替换。"
            ).format(
                remote=remote.describe(),
                size=_remote_summary(remote),
                local=_local_summary(),
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return False

    try:
        remote = layout_sync.download(token, remote=remote)
    except (ValueError, SyncError) as error:
        QMessageBox.warning(
            parent, tr("云端排版"),
            tr("下载失败，本机结构未改变：{error}").format(error=error))
        return False
    except OSError as error:
        logger.error("页面结构下载写盘失败: {}", error)
        QMessageBox.warning(
            parent, tr("云端排版"),
            tr("写入本机页面结构失败：{error}").format(error=error))
        return False

    QMessageBox.information(
        parent,
        tr("云端排版"),
        tr("已下载页面结构。\n{detail}").format(detail=remote.describe()),
    )
    return True


def manage_page_structure(parent: QWidget) -> bool:
    """云端排版入口：下载 / 更新 / 新建。返回 True 表示本机结构已变，需重建界面。"""
    allow_upload = not is_android()
    token = access_token()
    if not token:
        QMessageBox.information(
            parent, tr("云端排版"),
            tr("请先在「账号」里登录后再管理云端排版。"))
        return False

    try:
        catalog = layout_sync.fetch_version_catalog(token)
    except SyncError as error:
        QMessageBox.warning(parent, tr("云端排版"), str(error))
        return False

    try:
        local_sum = _local_summary()
    except Exception:  # noqa: BLE001
        local_sum = tr("当前本机结构")

    if catalog is None:
        legacy_dialog = build_legacy_layout_dialog(
            parent, local_sum, allow_upload=allow_upload)
        if legacy_dialog.exec() != QDialog.DialogCode.Accepted:
            return False
        if legacy_dialog.chosen_action == "upload_legacy":
            return _run_upload(parent, token, create_new=False)
        return _run_download(parent, token, confirm_latest=True)

    if not catalog and not allow_upload:
        QMessageBox.information(
            parent, tr("云端排版"),
            tr("云端还没有页面结构，先在编辑端点一次「上传排版」。"))
        return False

    cloud_dialog = build_cloud_layout_dialog(
        parent, catalog, local_sum, allow_upload=allow_upload)
    if cloud_dialog.exec() != QDialog.DialogCode.Accepted:
        return False

    action = cloud_dialog.chosen_action
    if action == "download":
        if cloud_dialog.chosen_version is None:
            return False
        try:
            remote = layout_sync.fetch_version(token, cloud_dialog.chosen_version)
        except SyncError as error:
            QMessageBox.warning(parent, tr("云端排版"), str(error))
            return False
        if remote is None:
            QMessageBox.information(
                parent, tr("云端排版"), tr("所选云端页面结构版本不存在。"))
            return False
        return _run_download(parent, token, remote=remote, confirm_latest=False)

    if action == "create":
        return _run_upload(
            parent, token,
            create_new=True,
            name=cloud_dialog.chosen_name or None,
        )

    # update
    target_version = cloud_dialog.chosen_version
    target_remote = next(
        (item for item in catalog if item.version == target_version), None)
    return _run_upload(
        parent, token,
        target_version=target_version,
        create_new=False,
        target_remote=target_remote,
    )


# ─── 创建快照（原「账户管理 → 创建快照」，2026-11-11 挪到用户总览）───────

class _SnapshotWorker(QThread):
    """一次性快照上传：不设 parent（QThread 被父对象连带销毁会 abort 进程）。"""

    completed = pyqtSignal(bool, object)      # (成功与否, 报告或异常)

    def __init__(self, token: str):
        super().__init__()
        self._token = token

    def run(self) -> None:
        from ...core.profile.snapshot_sync import refresh_snapshot

        try:
            self.completed.emit(True, refresh_snapshot(self._token))
        except Exception as error:  # noqa: BLE001 - 网络/写盘异常统一提示给用户
            self.completed.emit(False, error)


def create_snapshot(parent: QWidget) -> None:
    """把本机当前全部角色数据上传为云端总览基线。

    初始同步会自动建一次；之后总览结构变化（新增分组/列）时需要手动补一份，
    否则新设备拿到的基线是旧的。
    """
    if is_android():
        QMessageBox.information(parent, tr("创建快照"), tr("快照只支持在 PC 端创建。"))
        return
    token = access_token()
    if not token:
        QMessageBox.information(
            parent, tr("创建快照"), tr("请先在「账号」里登录后再创建快照。"))
        return

    worker = _SnapshotWorker(token)

    def done(ok: bool, result) -> None:
        if getattr(parent, "_snapshot_worker", None) is worker:
            parent._snapshot_worker = None      # type: ignore[attr-defined]
        if not ok:
            QMessageBox.warning(
                parent, tr("创建快照"),
                tr("创建快照失败：{error}").format(error=result))
            return
        errors = [str(e) for e in (getattr(result, "errors", None) or []) if str(e).strip()]
        detail = result.describe() if hasattr(result, "describe") else str(result)
        if errors:
            QMessageBox.warning(
                parent, tr("创建快照"),
                tr("创建快照失败：{error}").format(error="；".join(errors)))
            return
        QMessageBox.information(
            parent, tr("创建快照"), tr("已创建快照。\n{detail}").format(detail=detail))

    worker.completed.connect(done)
    worker.finished.connect(worker.deleteLater)
    parent._snapshot_worker = worker            # type: ignore[attr-defined]
    worker.start()
