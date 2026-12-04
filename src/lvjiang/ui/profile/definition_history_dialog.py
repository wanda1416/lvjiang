"""用户数据模型定义的历史版本查看与切换对话框。"""

from __future__ import annotations

from typing import Callable

import yaml
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)

from ...core.sync import definition_sync
from ...core.sync.client import SyncError
from ...i18n import tr
from ..widgets.layout_helpers import add_dialog_footer, dialog_hint, set_status_tone


def _summarize_yaml(raw: bytes) -> str:
    """把定义 YAML 字节转成可读预览。"""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return tr("（无法按 UTF-8 解码）")
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError:
        return text
    if not isinstance(doc, dict):
        return text
    lines: list[str] = []
    for section, items in doc.items():
        if isinstance(items, list):
            keys = [
                str(item.get("key"))
                for item in items
                if isinstance(item, dict) and item.get("key")
            ]
            lines.append(f"[{section}] ({len(items)}): {', '.join(keys)}" if keys else f"[{section}] ({len(items)})")
        else:
            lines.append(f"[{section}]")
    if lines:
        lines.append("")
        lines.append(text.rstrip())
    return "\n".join(lines) if lines else text


def build_definition_history_dialog(
    parent: QWidget | None,
    versions: list[definition_sync.DefinitionVersion],
    *,
    current_version: int | None = None,
    fetch_detail: Callable[[int], definition_sync.DefinitionVersion | None] | None = None,
) -> QDialog:
    """构造定义历史版本对话框。测试只构造它，不调用 ``exec``。"""
    dialog = QDialog(parent)
    dialog.setWindowTitle(tr("定义历史版本"))
    dialog.setModal(True)
    dialog.setMinimumSize(720, 460)
    root = QVBoxLayout(dialog)
    root.setSpacing(10)
    root.addWidget(dialog_hint(tr("左边选一个云端历史版本，右边看它的内容。")))
    root.addWidget(dialog_hint(
        tr("点「切换到此版本」后，所选内容会作为新版本保存到云端，并覆盖本机定义。"),
        tone="warning"))

    body = QHBoxLayout()
    body.setSpacing(10)
    version_list = QListWidget()
    version_list.setSpacing(2)
    version_list.setMinimumWidth(280)
    preview_edit = QPlainTextEdit()
    preview_edit.setReadOnly(True)
    preview_edit.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
    body.addWidget(version_list, stretch=2)
    body.addWidget(preview_edit, stretch=3)
    root.addLayout(body, stretch=1)

    latest_version = versions[0].version if versions else None
    for item in versions:
        tags: list[str] = []
        if item.version == latest_version:
            tags.append(tr("最新"))
        if current_version is not None and item.version == current_version:
            tags.append(tr("当前"))
        label = item.describe()
        if tags:
            label = f"{label}（{' / '.join(tags)}）"
        row = QListWidgetItem(label)
        row.setData(Qt.ItemDataRole.UserRole, item.version)
        version_list.addItem(row)

    status = QLabel()
    set_status_tone(status, tr("共 {n} 个版本").format(n=len(versions)))
    box = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    confirm_btn = box.button(QDialogButtonBox.StandardButton.Ok)
    cancel_btn = box.button(QDialogButtonBox.StandardButton.Cancel)
    if confirm_btn is not None:
        confirm_btn.setText(tr("切换到此版本"))
        confirm_btn.setEnabled(False)
    if cancel_btn is not None:
        cancel_btn.setText(tr("取消"))
    add_dialog_footer(root, box, status_label=status)

    cache: dict[int, str] = {}

    def _on_select(row_idx: int) -> None:
        if row_idx < 0:
            if confirm_btn is not None:
                confirm_btn.setEnabled(False)
            preview_edit.clear()
            return
        item_widget = version_list.item(row_idx)
        ver = item_widget.data(Qt.ItemDataRole.UserRole) if item_widget is not None else None
        if not isinstance(ver, int):
            if confirm_btn is not None:
                confirm_btn.setEnabled(False)
            return
        if confirm_btn is not None:
            confirm_btn.setEnabled(True)
        if ver in cache:
            preview_edit.setPlainText(cache[ver])
            return
        if fetch_detail is None:
            preview_edit.setPlainText(tr("（无预览）"))
            return
        try:
            detail = fetch_detail(ver)
            if detail is None:
                text = tr("云端不存在该版本。")
            else:
                text = _summarize_yaml(detail.decode())
        except Exception as exc:  # noqa: BLE001
            text = tr("加载版本内容失败：{err}").format(err=exc)
        cache[ver] = text
        preview_edit.setPlainText(text)

    version_list.currentRowChanged.connect(_on_select)
    if versions:
        version_list.setCurrentRow(0)

    dialog.version_list = version_list
    dialog.preview_edit = preview_edit
    dialog.confirm_button = confirm_btn
    dialog.cancel_button = cancel_btn
    dialog.chosen_version = None

    def accept() -> None:
        item_widget = version_list.currentItem()
        ver = item_widget.data(Qt.ItemDataRole.UserRole) if item_widget is not None else None
        dialog.chosen_version = ver if isinstance(ver, int) else None
        if dialog.chosen_version is not None:
            dialog.accept()

    box.accepted.connect(accept)
    box.rejected.connect(dialog.reject)
    return dialog


def prompt_definition_history(
    parent: QWidget | None,
    token: str,
    *,
    has_unsaved_drafts: bool = False,
) -> definition_sync.DefinitionVersion | None:
    """打开定义历史版本对话框并按用户选择恢复。"""
    try:
        versions = definition_sync.list_definition_versions(token)
    except SyncError as error:
        QMessageBox.warning(parent, tr("历史版本"), str(error))
        return None
    if not versions:
        QMessageBox.information(parent, tr("历史版本"), tr("云端还没有保存过定义版本。"))
        return None

    from ...core.account.service import profile_sync_state

    raw_cur = profile_sync_state().get("definition_version")
    current_version = raw_cur if isinstance(raw_cur, int) and not isinstance(raw_cur, bool) else None

    dialog = build_definition_history_dialog(
        parent,
        versions,
        current_version=current_version,
        fetch_detail=lambda ver: definition_sync.fetch_definition_version(token, ver),
    )
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return None
    chosen = dialog.chosen_version
    if not isinstance(chosen, int):
        return None

    if has_unsaved_drafts:
        answer = QMessageBox.question(
            parent,
            tr("放弃未保存修改？"),
            tr("切换历史版本会丢弃当前编辑框里未保存的修改，是否继续？"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return None

    try:
        restored = definition_sync.restore_definition_version(token, chosen)
    except (SyncError, ValueError, OSError) as error:
        QMessageBox.warning(
            parent, tr("历史版本"), tr("切换版本失败：{error}").format(error=error))
        return None

    QMessageBox.information(
        parent,
        tr("历史版本"),
        tr("已切换到版本 {old}（已作为新版本 {new} 保存到云端）。").format(
            old=chosen, new=restored.version),
    )
    return restored
