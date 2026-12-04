"""用户总览「上传排版 / 下载排版 / 创建快照」的界面流程。

这两个动作**不进常规同步**：只有用户点按钮才联网。上传在「远端存在且不是本
实例写的」时必须先问是否覆盖；下载只问一次——把来源、云端与本机结构摘要摊开
让用户看清楚，确认即替换。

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


def build_layout_upload_dialog(
    parent: QWidget | None,
    versions: list[layout_sync.RemoteLayout],
    local_summary: str,
) -> QDialog:
    """上传页面结构对话框：选择更新已有版本或新建一个版本。测试不调用 ``exec``。"""
    dialog = QDialog(parent)
    dialog.setWindowTitle(tr("上传页面结构"))
    dialog.setModal(True)
    dialog.setMinimumWidth(480)
    root = QVBoxLayout(dialog)
    root.setSpacing(10)
    root.addWidget(dialog_hint(tr("本机结构：{local_size}").format(local_size=local_summary)))
    root.addWidget(dialog_hint(tr("上传只改云端，不动本机结构；其他设备按版本下载。")))

    update_radio = QRadioButton(tr("更新已有版本"))
    combo = AutoWidthComboBox()
    for item in versions:
        combo.addItem(item.describe(), item.version)
    if versions:
        preferred_index = next(
            (idx for idx, item in enumerate(versions) if item.is_from_this_instance()),
            0,
        )
        combo.setCurrentIndex(preferred_index)
    create_radio = QRadioButton(tr("新建一个版本"))

    name_label = QLabel(tr("版本名称（可选）："))
    name_input = QLineEdit()
    name_input.setPlaceholderText(tr("例如：书房大屏 / 笔记本"))

    if versions:
        update_radio.setChecked(True)
    else:
        update_radio.setEnabled(False)
        combo.setEnabled(False)
        create_radio.setChecked(True)

    mode_box = QGroupBox(tr("上传方式"))
    mode_layout = QVBoxLayout(mode_box)
    mode_layout.setContentsMargins(12, 8, 12, 12)
    mode_layout.setSpacing(8)
    mode_layout.addWidget(update_radio)
    mode_layout.addWidget(combo)
    mode_layout.addWidget(create_radio)
    name_row = QHBoxLayout()
    name_row.setSpacing(8)
    name_row.addWidget(name_label)
    name_row.addWidget(name_input, stretch=1)
    mode_layout.addLayout(name_row)
    root.addWidget(mode_box)

    def _sync_mode() -> None:
        updating = update_radio.isChecked() and bool(versions)
        combo.setEnabled(updating)
        if updating:
            idx = combo.currentIndex()
            if 0 <= idx < len(versions):
                name_input.setText(versions[idx].name)
        else:
            name_input.clear()

    update_radio.toggled.connect(_sync_mode)
    combo.currentIndexChanged.connect(lambda _idx: _sync_mode() if update_radio.isChecked() else None)
    _sync_mode()

    status = QLabel()
    set_status_tone(status, tr("本机结构不会被上传流程修改"))
    box = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    confirm = box.button(QDialogButtonBox.StandardButton.Ok)
    cancel = box.button(QDialogButtonBox.StandardButton.Cancel)
    if confirm is not None:
        confirm.setText(tr("上传"))
    if cancel is not None:
        cancel.setText(tr("取消"))
    add_dialog_footer(root, box, status_label=status)

    dialog.update_radio = update_radio
    dialog.create_radio = create_radio
    dialog.version_combo = combo
    dialog.name_input = name_input
    dialog.confirm_button = confirm
    dialog.cancel_button = cancel
    dialog.chosen_mode = ""
    dialog.chosen_version = None
    dialog.chosen_name = ""

    def accept() -> None:
        dialog.chosen_mode = "create" if create_radio.isChecked() else "update"
        data = combo.currentData()
        dialog.chosen_version = data if isinstance(data, int) else None
        dialog.chosen_name = name_input.text().strip()
        dialog.accept()

    box.accepted.connect(accept)
    box.rejected.connect(dialog.reject)
    return dialog


def upload_page_structure(parent: QWidget) -> bool:
    """上传本机页面结构；返回是否需要刷新界面（上传不改本机，故恒为 False）。"""
    if is_android():
        QMessageBox.information(
            parent, tr("上传排版"),
            tr("页面结构以 PC 为准，手机端只支持下载。"))
        return False
    token = access_token()
    if not token:
        QMessageBox.information(
            parent, tr("上传排版"), tr("请先在「账号」里登录后再上传页面结构。"))
        return False

    try:
        catalog = layout_sync.fetch_version_catalog(token)
    except SyncError as error:
        QMessageBox.warning(parent, tr("上传排版"), str(error))
        return False

    target_version: int | None = None
    target_remote: layout_sync.RemoteLayout | None = None
    create_new = False
    chosen_name: str | None = None

    if catalog is not None:
        try:
            local_sum = _local_summary()
        except Exception:  # noqa: BLE001
            local_sum = tr("当前本机结构")
        dialog = build_layout_upload_dialog(parent, catalog, local_sum)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return False
        create_new = dialog.chosen_mode == "create"
        chosen_name = dialog.chosen_name or None
        if not create_new:
            target_version = dialog.chosen_version
            target_remote = next(
                (item for item in catalog if item.version == target_version), None)

    try:
        try:
            outcome = layout_sync.upload(
                token,
                target_version=target_version,
                create_new=create_new,
                name=chosen_name,
                target_remote=target_remote,
            )
        except layout_sync.LayoutConflict as conflict:
            remote = conflict.remote
            if remote is None:
                QMessageBox.information(
                    parent, tr("上传排版"),
                    tr("云端页面结构在你确认期间被其它设备改写，请先下载或稍后重试。"))
                return False
            if not remote.payload_base64 and remote.version is not None:
                try:
                    detailed = layout_sync.fetch_version(token, remote.version)
                except SyncError:
                    detailed = None
                if detailed is not None:
                    remote = detailed
            if not _ask_overwrite(parent, remote):
                return False
            try:
                outcome = layout_sync.upload(
                    token,
                    force=True,
                    target_version=target_version,
                    create_new=create_new,
                    name=chosen_name,
                    target_remote=remote,
                )
            except layout_sync.LayoutConflict:
                QMessageBox.information(
                    parent, tr("上传排版"),
                    tr("云端页面结构在你确认期间被其它设备改写，请先下载或稍后重试。"))
                return False
    except SyncError as error:
        QMessageBox.warning(parent, tr("上传排版"), str(error))
        return False
    except OSError as error:
        QMessageBox.warning(
            parent, tr("上传排版"), tr("读取本机页面结构失败：{error}").format(error=error))
        return False

    if outcome.status == "unchanged":
        QMessageBox.information(
            parent, tr("上传排版"), tr("云端与本机一致，无需上传。"))
    else:
        detail = outcome.remote.describe() if outcome.remote else ""
        QMessageBox.information(
            parent, tr("上传排版"),
            tr("已上传页面结构。\n{detail}").format(detail=detail))
    return False


def build_layout_version_dialog(
    parent: QWidget | None,
    versions: list[layout_sync.RemoteLayout],
    local_summary: str = "",
) -> QDialog:
    """下载页面结构版本选择框。测试只构造它，不调用 ``exec``。"""
    dialog = QDialog(parent)
    dialog.setWindowTitle(tr("下载页面结构"))
    dialog.setModal(True)
    dialog.setMinimumWidth(480)
    root = QVBoxLayout(dialog)
    root.setSpacing(10)
    root.addWidget(dialog_hint(tr("选择要下载的云端页面结构版本：")))
    combo = AutoWidthComboBox()
    for item in versions:
        combo.addItem(item.describe(), item.version)
    root.addWidget(combo)
    if local_summary:
        root.addWidget(dialog_hint(tr("本机结构：{local}").format(local=local_summary)))
    root.addWidget(dialog_hint(
        tr("确认后本机页面结构将被所选版本替换。"), tone="warning"))

    status = QLabel()
    set_status_tone(status, tr("共 {n} 个可下载版本").format(n=len(versions)))
    box = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    confirm = box.button(QDialogButtonBox.StandardButton.Ok)
    cancel = box.button(QDialogButtonBox.StandardButton.Cancel)
    if confirm is not None:
        confirm.setText(tr("下载所选版本"))
    if cancel is not None:
        cancel.setText(tr("取消"))
    add_dialog_footer(root, box, status_label=status)

    dialog.version_combo = combo
    dialog.confirm_button = confirm
    dialog.cancel_button = cancel
    dialog.chosen_version = None

    def accept() -> None:
        dialog.chosen_version = combo.currentData()
        dialog.accept()

    box.accepted.connect(accept)
    box.rejected.connect(dialog.reject)
    return dialog


def choose_layout_version(
    parent: QWidget,
    versions: list[layout_sync.RemoteLayout],
    local_summary: str = "",
) -> int | None:
    """让用户选一个版本号。取消时返回 ``None``。"""
    dialog = build_layout_version_dialog(parent, versions, local_summary)
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return None
    version = dialog.chosen_version
    return version if isinstance(version, int) else None


def download_page_structure(parent: QWidget) -> bool:
    """下载云端页面结构；返回 True 表示本机结构已变，调用方需要重建界面。"""
    token = access_token()
    if not token:
        QMessageBox.information(
            parent, tr("下载排版"), tr("请先在「账号」里登录后再下载页面结构。"))
        return False

    try:
        catalog = layout_sync.fetch_version_catalog(token)
    except SyncError as error:
        QMessageBox.warning(parent, tr("下载排版"), str(error))
        return False

    if catalog is None:
        # 兼容老服务端（没有版本列表路由）：单版本直接确认下载
        try:
            remote = layout_sync.fetch_remote(token)
        except SyncError as error:
            QMessageBox.warning(parent, tr("下载排版"), str(error))
            return False
        if remote is None:
            QMessageBox.information(
                parent, tr("下载排版"),
                tr("云端还没有页面结构，先在编辑端点一次「上传排版」。"))
            return False
        answer = QMessageBox.question(
            parent,
            tr("下载排版"),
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
    else:
        if not catalog:
            QMessageBox.information(
                parent, tr("下载排版"),
                tr("云端还没有页面结构，先在编辑端点一次「上传排版」。"))
            return False
        chosen = choose_layout_version(parent, catalog, _local_summary())
        if chosen is None:
            return False
        try:
            remote = layout_sync.fetch_version(token, chosen)
        except SyncError as error:
            QMessageBox.warning(parent, tr("下载排版"), str(error))
            return False
        if remote is None:
            QMessageBox.information(
                parent, tr("下载排版"), tr("所选云端页面结构版本不存在。"))
            return False

    try:
        remote = layout_sync.download(token, remote=remote)
    except (ValueError, SyncError) as error:
        QMessageBox.warning(
            parent, tr("下载排版"),
            tr("下载失败，本机结构未改变：{error}").format(error=error))
        return False
    except OSError as error:
        logger.error("页面结构下载写盘失败: {}", error)
        QMessageBox.warning(
            parent, tr("下载排版"),
            tr("写入本机页面结构失败：{error}").format(error=error))
        return False

    QMessageBox.information(
        parent,
        tr("下载排版"),
        tr("已下载页面结构。\n{detail}").format(detail=remote.describe()),
    )
    return True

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
