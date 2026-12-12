"""用户总览「云端排版 / 创建快照」的界面流程。

页面结构**不进常规同步**：只有用户点按钮才联网。云端排版在一个对话框里
完成下载、更新已有版本、新建并上传；更新他机写入的槽位前必须确认覆盖。

界面文案集中在这里，方便与用户指南逐句对照。
"""

from __future__ import annotations

import sys
from typing import Callable

from loguru import logger
from PyQt6.QtGui import QCloseEvent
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
from ..widgets.async_task import AsyncTaskScope
from ..widgets.button_styles import apply_button_style
from ..widgets.combo_box import AutoWidthComboBox
from ..widgets.layout_helpers import add_dialog_footer, dialog_hint, set_status_tone

#: 账号能力一律走进程内唯一会话：自己 new 一个 AccountSession 会与服务端的
#: 「单行会话 + 轮换令牌」打架——两边各自 refresh 就把对方的 access 令牌顶掉。


def is_android() -> bool:
    """Android 只允许下载：页面结构以 PC 为准。"""
    return hasattr(sys, "getandroidapilevel")


def has_local_session() -> bool:
    """纯本地 O(1) 登录态检查（不触发网络 restore）。"""
    from ...core.account.service import get_session

    session = get_session()
    return bool(session.access_token or session.has_stored_session())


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
    """云端排版对话框（支持同步构造或异步加载版本列表与传输）。"""

    version_combo: AutoWidthComboBox
    name_input: QLineEdit
    download_radio: QRadioButton
    update_radio: QRadioButton
    create_radio: QRadioButton
    confirm_button: QPushButton | None
    cancel_button: QPushButton | None
    retry_button: QPushButton
    status_label: QLabel
    chosen_action: str
    chosen_version: int | None
    chosen_name: str
    local_changed: bool
    async_scope: AsyncTaskScope
    _block_close: Callable[[], bool] | None

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._block_close = None

    def reject(self) -> None:
        if self._block_close is not None and self._block_close():
            return
        super().reject()

    def closeEvent(self, event: QCloseEvent | None) -> None:
        if self._block_close is not None and self._block_close():
            if event is not None:
                event.ignore()
            return
        super().closeEvent(event)


class LegacyLayoutDialog(QDialog):
    """云端排版对话框（老服务端模式）。"""

    upload_radio: QRadioButton
    download_radio: QRadioButton
    confirm_button: QPushButton | None
    cancel_button: QPushButton | None
    chosen_action: str


def build_cloud_layout_dialog(
    parent: QWidget | None,
    versions: list[layout_sync.RemoteLayout] | None = None,
    local_summary: str = "",
    *,
    allow_upload: bool = True,
    load_catalog: Callable[[], list[layout_sync.RemoteLayout] | None] | None = None,
    on_submit: Callable[[CloudLayoutDialog, str, int | None, str, list[layout_sync.RemoteLayout] | None], None] | None = None,
) -> CloudLayoutDialog:
    """云端排版对话框：版本列表 + 下载 / 更新 / 新建。测试不调用 ``exec``。

    传入 ``load_catalog`` 时对话框会立即打开并在后台线程拉取版本列表；
    传入 ``on_submit`` 时点「确定」后由调用方在对话框内异步完成上传/下载。
    """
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

    version_label = QLabel(tr("云端版本："))
    combo = AutoWidthComboBox()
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
    action_layout.addWidget(version_label)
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

    status = QLabel()
    retry_button = QPushButton(tr("重试"))
    apply_button_style(retry_button, variant="neutral")
    retry_button.setVisible(False)
    box = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    confirm = box.button(QDialogButtonBox.StandardButton.Ok)
    cancel = box.button(QDialogButtonBox.StandardButton.Cancel)
    if confirm is not None:
        confirm.setText(tr("确定"))
    if cancel is not None:
        cancel.setText(tr("取消"))
    add_dialog_footer(root, box, leading_widgets=[retry_button], status_label=status)

    scope = AsyncTaskScope(dialog)
    state: dict[str, object] = {
        "catalog": None,
        "legacy": False,
        "ready": False,
    }

    def _sync_action() -> None:
        if not state["ready"] or scope.has_active("transfer"):
            return
        if state["legacy"]:
            name_input.setEnabled(False)
            combo.setEnabled(False)
            return
        catalog = state["catalog"]
        has_versions = bool(catalog)
        creating = create_radio.isChecked()
        updating = update_radio.isChecked()
        # 名称只在新建时用；更新沿用槽位已有名称，不在这里改。
        name_input.setEnabled(creating)
        combo.setEnabled(has_versions and not creating)
        if creating or updating:
            name_input.clear()

    download_radio.toggled.connect(lambda _=False: _sync_action())
    update_radio.toggled.connect(lambda _=False: _sync_action())
    create_radio.toggled.connect(lambda _=False: _sync_action())

    def _set_controls_enabled(enabled: bool) -> None:
        action_box.setEnabled(enabled)
        if confirm is not None:
            confirm.setEnabled(enabled)

    def _apply_catalog(catalog: list[layout_sync.RemoteLayout] | None) -> None:
        state["catalog"] = catalog
        state["ready"] = True
        retry_button.setVisible(False)
        action_box.setEnabled(True)

        if catalog is None:
            state["legacy"] = True
            version_label.setVisible(False)
            combo.setVisible(False)
            update_radio.setVisible(False)
            name_label.setVisible(False)
            name_input.setVisible(False)
            download_radio.setText(tr("下载最新"))
            create_radio.setText(tr("上传本机"))
            download_radio.setEnabled(True)
            create_radio.setEnabled(allow_upload)
            if allow_upload:
                create_radio.setChecked(True)
            else:
                download_radio.setChecked(True)
            set_status_tone(
                status, tr("当前云端尚未提供版本列表，只能上传本机或下载最新一份。"))
            if confirm is not None:
                confirm.setEnabled(True)
            _sync_action()
            return

        state["legacy"] = False
        version_label.setVisible(True)
        combo.setVisible(True)
        update_radio.setVisible(True)
        name_label.setVisible(True)
        name_input.setVisible(True)
        download_radio.setText(tr("下载所选"))
        create_radio.setText(tr("新建并上传"))
        combo.clear()
        for item in catalog:
            combo.addItem(item.describe(), item.version)
        has_versions = bool(catalog)
        if has_versions:
            combo.setCurrentIndex(_preferred_version_index(catalog))
        else:
            combo.setEnabled(False)

        download_radio.setEnabled(has_versions)
        update_radio.setEnabled(has_versions and allow_upload)
        create_radio.setEnabled(allow_upload)
        if not allow_upload:
            if has_versions:
                download_radio.setChecked(True)
            create_radio.setEnabled(False)
            update_radio.setEnabled(False)
        elif has_versions:
            update_radio.setChecked(True)
        else:
            create_radio.setChecked(True)

        if not has_versions and not allow_upload:
            set_status_tone(
                status, tr("云端还没有页面结构，先在编辑端点一次「上传排版」。"))
            if confirm is not None:
                confirm.setEnabled(False)
        elif not has_versions:
            set_status_tone(
                status, tr("云端还没有页面结构，可以新建并上传本机结构。"))
            if confirm is not None:
                confirm.setEnabled(True)
        else:
            set_status_tone(status, tr("共 {n} 个云端版本").format(n=len(catalog)))
            if confirm is not None:
                confirm.setEnabled(True)
        _sync_action()

    def _start_catalog_load() -> None:
        assert load_catalog is not None
        state["ready"] = False
        retry_button.setVisible(False)
        _set_controls_enabled(False)
        set_status_tone(status, tr("正在从云端加载排版版本…"))

        def _on_ok(catalog: list[layout_sync.RemoteLayout] | None) -> None:
            _apply_catalog(catalog)

        def _on_err(error: Exception) -> None:
            set_status_tone(status, str(error), "danger")
            retry_button.setVisible(True)
            retry_button.setEnabled(True)

        scope.run(
            load_catalog,
            on_success=_on_ok,
            on_error=_on_err,
            key="catalog",
        )

    retry_button.clicked.connect(_start_catalog_load)

    if load_catalog is not None:
        _start_catalog_load()
    else:
        _apply_catalog(list(versions or []))

    def _block_close_if_transferring() -> bool:
        if not scope.has_active("transfer"):
            return False
        set_status_tone(status, tr("正在同步云端排版，请稍候…"), "warning")
        return True

    dialog._block_close = _block_close_if_transferring
    dialog.version_combo = combo
    dialog.name_input = name_input
    dialog.download_radio = download_radio
    dialog.update_radio = update_radio
    dialog.create_radio = create_radio
    dialog.confirm_button = confirm
    dialog.cancel_button = cancel
    dialog.retry_button = retry_button
    dialog.status_label = status
    dialog.chosen_action = ""
    dialog.chosen_version = None
    dialog.chosen_name = ""
    dialog.local_changed = False
    dialog.async_scope = scope

    def accept() -> None:
        if not state["ready"] or scope.has_active("transfer"):
            return
        if state["legacy"]:
            action = "upload_legacy" if create_radio.isChecked() else "download_legacy"
            ver = None
            name = ""
        else:
            if create_radio.isChecked():
                action = "create"
            elif update_radio.isChecked():
                action = "update"
            else:
                action = "download"
            data = combo.currentData()
            ver = data if isinstance(data, int) else None
            name = name_input.text().strip()
        dialog.chosen_action = action
        dialog.chosen_version = ver
        dialog.chosen_name = name
        if on_submit is not None:
            catalog = state["catalog"]
            on_submit(
                dialog,
                action,
                ver,
                name,
                catalog if isinstance(catalog, list) else None,
            )
            return
        QDialog.accept(dialog)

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



def manage_page_structure(parent: QWidget) -> bool:
    """云端排版入口：下载 / 更新 / 新建（全链路异步，不阻塞主线程）。返回 True 表示本机结构已变。"""
    allow_upload = not is_android()
    if not has_local_session():
        QMessageBox.information(
            parent, tr("云端排版"),
            tr("请先在「账号」里登录后再管理云端排版。"))
        return False

    try:
        local_sum = _local_summary()
    except Exception:  # noqa: BLE001
        local_sum = tr("当前本机结构")

    token_holder: list[str] = [""]

    def _resolve_token() -> str:
        if token_holder[0]:
            return token_holder[0]
        fresh = access_token()
        if not fresh:
            raise SyncError(tr("请先在「账号」里登录后再管理云端排版。"))
        token_holder[0] = fresh
        return fresh

    def _set_busy(dialog: CloudLayoutDialog, busy: bool, message: str = "") -> None:
        if dialog.confirm_button is not None:
            dialog.confirm_button.setEnabled(not busy)
        if dialog.cancel_button is not None:
            dialog.cancel_button.setEnabled(not busy)
        dialog.version_combo.setEnabled(not busy and dialog.version_combo.count() > 0)
        dialog.download_radio.setEnabled(not busy)
        dialog.update_radio.setEnabled(not busy and allow_upload and dialog.version_combo.count() > 0)
        dialog.create_radio.setEnabled(not busy and allow_upload)
        dialog.name_input.setEnabled(not busy and dialog.create_radio.isChecked())
        if busy and message:
            set_status_tone(dialog.status_label, message)

    def _run_upload_async(
        dialog: CloudLayoutDialog,
        *,
        target_version: int | None = None,
        create_new: bool = False,
        name: str | None = None,
        target_remote: layout_sync.RemoteLayout | None = None,
        force: bool = False,
    ) -> None:
        _set_busy(dialog, True, tr("正在上传页面结构…"))

        def _work():
            tok = _resolve_token()
            try:
                outcome = layout_sync.upload(
                    tok,
                    force=force,
                    target_version=target_version,
                    create_new=create_new,
                    name=name,
                    target_remote=target_remote,
                )
                return ("ok", outcome)
            except layout_sync.LayoutConflict as conflict:
                remote = conflict.remote
                if remote is not None and not force:
                    remote = _ensure_remote_payload(tok, remote)
                return ("conflict", remote)

        def _on_ok(result) -> None:
            kind, payload = result
            if kind == "conflict":
                if payload is None or force:
                    _set_busy(dialog, False)
                    QMessageBox.information(
                        dialog, tr("云端排版"),
                        tr("云端页面结构在你确认期间被其它设备改写，请先下载或稍后重试。"))
                    return
                if not _ask_overwrite(dialog, payload):
                    _set_busy(dialog, False)
                    return
                _run_upload_async(
                    dialog,
                    target_version=target_version,
                    create_new=create_new,
                    name=name,
                    target_remote=payload,
                    force=True,
                )
                return

            outcome = payload
            if outcome.status == "unchanged":
                QMessageBox.information(
                    dialog, tr("云端排版"), tr("云端与本机一致，无需上传。"))
            else:
                detail = outcome.remote.describe() if outcome.remote else ""
                QMessageBox.information(
                    dialog, tr("云端排版"),
                    tr("已上传页面结构。\n{detail}").format(detail=detail))
            dialog.local_changed = False
            QDialog.accept(dialog)

        def _on_err(error: Exception) -> None:
            _set_busy(dialog, False)
            if isinstance(error, OSError):
                msg = tr("读取本机页面结构失败：{error}").format(error=error)
            else:
                msg = str(error)
            set_status_tone(dialog.status_label, msg, "danger")
            QMessageBox.warning(dialog, tr("云端排版"), msg)

        dialog.async_scope.run(
            _work, on_success=_on_ok, on_error=_on_err, key="transfer")

    def _run_download_async(
        dialog: CloudLayoutDialog,
        *,
        version: int | None = None,
        remote: layout_sync.RemoteLayout | None = None,
        legacy: bool = False,
    ) -> None:
        _set_busy(dialog, True, tr("正在下载页面结构…"))

        def _work():
            tok = _resolve_token()
            if legacy and remote is None:
                fetched = layout_sync.fetch_remote(tok)
                return ("confirm_legacy", fetched)
            target = remote
            if target is None and version is not None:
                target = layout_sync.fetch_version(tok, version)
                if target is None:
                    return ("missing", None)
            downloaded = layout_sync.download(tok, remote=target)
            return ("downloaded", downloaded)

        def _on_ok(result) -> None:
            kind, payload = result
            if kind == "missing":
                _set_busy(dialog, False)
                QMessageBox.information(
                    dialog, tr("云端排版"), tr("所选云端页面结构版本不存在。"))
                return
            if kind == "confirm_legacy":
                if payload is None:
                    _set_busy(dialog, False)
                    QMessageBox.information(
                        dialog, tr("云端排版"),
                        tr("云端还没有页面结构，先在编辑端点一次「上传排版」。"))
                    return
                answer = QMessageBox.question(
                    dialog,
                    tr("云端排版"),
                    tr(
                        "将使用云端的页面结构：\n{remote}\n云端结构：{size}\n本机结构：{local}\n"
                        "确认后本机结构立即被替换。"
                    ).format(
                        remote=payload.describe(),
                        size=_remote_summary(payload),
                        local=_local_summary(),
                    ),
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if answer != QMessageBox.StandardButton.Yes:
                    _set_busy(dialog, False)
                    return
                _run_download_async(dialog, remote=payload, legacy=False)
                return

            QMessageBox.information(
                dialog,
                tr("云端排版"),
                tr("已下载页面结构。\n{detail}").format(detail=payload.describe()),
            )
            dialog.local_changed = True
            QDialog.accept(dialog)

        def _on_err(error: Exception) -> None:
            _set_busy(dialog, False)
            if isinstance(error, OSError):
                logger.error("页面结构下载写盘失败: {}", error)
                msg = tr("写入本机页面结构失败：{error}").format(error=error)
            else:
                msg = tr("下载失败，本机结构未改变：{error}").format(error=error)
            set_status_tone(dialog.status_label, msg, "danger")
            QMessageBox.warning(dialog, tr("云端排版"), msg)

        dialog.async_scope.run(
            _work, on_success=_on_ok, on_error=_on_err, key="transfer")

    def _on_submit(
        dialog: CloudLayoutDialog,
        action: str,
        version: int | None,
        name: str,
        catalog: list[layout_sync.RemoteLayout] | None,
    ) -> None:
        if action == "upload_legacy":
            _run_upload_async(dialog, create_new=False)
            return
        if action == "download_legacy":
            _run_download_async(dialog, legacy=True)
            return
        if action == "download":
            if version is None:
                return
            _run_download_async(dialog, version=version)
            return
        if action == "create":
            _run_upload_async(dialog, create_new=True, name=name or None)
            return
        target_remote = next(
            (item for item in (catalog or []) if item.version == version), None)
        _run_upload_async(
            dialog,
            target_version=version,
            create_new=False,
            target_remote=target_remote,
        )

    dialog = build_cloud_layout_dialog(
        parent,
        local_summary=local_sum,
        allow_upload=allow_upload,
        load_catalog=lambda: layout_sync.fetch_version_catalog(_resolve_token()),
        on_submit=_on_submit,
    )
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return False
    return dialog.local_changed


# ─── 创建快照（原「账户管理 → 创建快照」，2026-11-11 挪到用户总览）───────

def create_snapshot(parent: QWidget) -> None:
    """把本机当前全部用户数据上传为云端总览基线（全链路异步，不阻塞主线程）。

    初始同步会自动建一次；之后总览结构变化（新增分组/列）时需要手动补一份，
    否则新设备拿到的基线是旧的。
    """
    if is_android():
        QMessageBox.information(parent, tr("创建快照"), tr("快照只支持在 PC 端创建。"))
        return
    if not has_local_session():
        QMessageBox.information(
            parent, tr("创建快照"), tr("请先在「账号」里登录后再创建快照。"))
        return

    scope = getattr(parent, "_snapshot_async_scope", None)
    if not isinstance(scope, AsyncTaskScope) or not scope.is_alive():
        scope = AsyncTaskScope(parent)
        parent._snapshot_async_scope = scope  # type: ignore[attr-defined]
    if scope.has_active("snapshot"):
        return

    def _work():
        from ...core.profile.snapshot_sync import refresh_snapshot

        token = access_token()
        if not token:
            raise SyncError(tr("请先在「账号」里登录后再创建快照。"))
        return refresh_snapshot(token)

    def _on_ok(result) -> None:
        errors = [str(e) for e in (getattr(result, "errors", None) or []) if str(e).strip()]
        detail = result.describe() if hasattr(result, "describe") else str(result)
        if errors:
            QMessageBox.warning(
                parent, tr("创建快照"),
                tr("创建快照失败：{error}").format(error="；".join(errors)))
            return
        QMessageBox.information(
            parent, tr("创建快照"), tr("已创建快照。\n{detail}").format(detail=detail))

    def _on_err(error: Exception) -> None:
        QMessageBox.warning(
            parent, tr("创建快照"),
            tr("创建快照失败：{error}").format(error=error))

    scope.run(_work, on_success=_on_ok, on_error=_on_err, key="snapshot")
