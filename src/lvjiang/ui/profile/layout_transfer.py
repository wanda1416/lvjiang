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
from PyQt6.QtWidgets import QMessageBox, QWidget

from ...core.profile import layout
from ...core.sync import layout_sync
from ...core.sync.client import SyncError
from ...i18n import tr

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
        try:
            outcome = layout_sync.upload(token)
        except layout_sync.LayoutConflict as conflict:
            remote = conflict.remote
            if remote is None:
                QMessageBox.information(
                    parent, tr("上传排版"),
                    tr("云端页面结构在你确认期间被其它设备改写，请先下载或稍后重试。"))
                return False
            if not _ask_overwrite(parent, remote):
                return False
            try:
                outcome = layout_sync.upload(token, force=True)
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


def download_page_structure(parent: QWidget) -> bool:
    """下载云端页面结构；返回 True 表示本机结构已变，调用方需要重建界面。"""
    token = access_token()
    if not token:
        QMessageBox.information(
            parent, tr("下载排版"), tr("请先在「账号」里登录后再下载页面结构。"))
        return False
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

    # 一次性确认：把来源、云端与本机结构摊开，看清了就替换。不再二次追问，
    # 也不再留备份副本——每次下载都建一个目录只会污染 config/session。
    # 排版一律单换行：标题、每条结构、结论各占一行，不插空行（空行只出现在段与段
    # 之间才不会让「云端结构」看起来被挤进上一段）。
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
