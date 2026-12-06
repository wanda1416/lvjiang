"""用户数据模型定义的历史版本查看与切换对话框。

右区展示的是「这一版比上一版改了什么」，不是整份 YAML：定义有一万六千多字符，
两版之间通常只差一两个字段，摊开全文等于让人自己找不同。差异由
:mod:`lvjiang.core.profile.definition_diff` 算，正文按 sha 缓存，点来点去不重复下载。
"""

from __future__ import annotations

import html
import json
from typing import Any, Callable

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from ...core.profile.definition_diff import DefinitionDiff
from ...core.sync import definition_sync
from ...core.sync.client import SyncError
from ...i18n import tr
from ..widgets.button_styles import apply_button_style
from ..widgets.layout_helpers import (
    DEFINITION_DIALOG_MIN,
    DEFINITION_DIALOG_SIZE,
    add_dialog_footer,
    dialog_hint,
    set_status_tone,
)
from ..widgets.theme import current_tokens

#: 单个值在差异行里的最大展示长度，超了截断——这里要的是「改了什么」不是全文。
_VALUE_LIMIT = 60


def _format_value(value: Any) -> str:
    if value is None:
        return tr("（未设置）")
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        text = value
    elif isinstance(value, list):
        if all(isinstance(item, (str, int, float)) for item in value):
            text = "、".join(str(item) for item in value)
        else:
            text = tr("{n} 条").format(n=len(value))
    elif isinstance(value, dict):
        text = json.dumps(value, ensure_ascii=False)
    else:
        text = str(value)
    if len(text) > _VALUE_LIMIT:
        return text[:_VALUE_LIMIT - 1] + "…"
    return text


def _counts_line(counts: dict[str, int]) -> str:
    parts = [f"{section} {count}" for section, count in counts.items()]
    return " · ".join(parts)


def _tone_color(tone: str) -> str:
    """语义色调 → 主题色值。``muted`` 在 tokens 里叫 ``text_muted``，别硬套名字。"""
    tokens = current_tokens()
    name = "text_muted" if tone == "muted" else tone
    return getattr(tokens, name, tokens.text_muted)


def _version_head(item: definition_sync.DefinitionVersion) -> str:
    parts = [tr("版本 {v}").format(v=item.version)]
    if item.updated_at:
        parts.append(item.updated_at)
    if item.origin_name:
        parts.append(f"{item.origin_name} / {item.platform}" if item.platform else item.origin_name)
    if item.restored_from is not None:
        parts.append(tr("恢复自 v{src}").format(src=item.restored_from))
    return " · ".join(parts)


def render_diff_html(
    diff: DefinitionDiff,
    *,
    current: definition_sync.DefinitionVersion,
    previous: definition_sync.DefinitionVersion | None,
) -> str:
    """把差异渲染成右区 HTML。颜色取主题语义色，不写死色值。"""
    tokens = current_tokens()
    head: list[str] = [
        f'<p style="margin:0 0 2px 0"><b>{html.escape(_version_head(current))}</b></p>'
    ]
    if previous is None:
        head.append(
            f'<p style="margin:0 0 10px 0;color:{tokens.text_muted}">'
            f'{html.escape(tr("这是第一个版本，没有可对比的上一版"))}</p>')
    else:
        head.append(
            f'<p style="margin:0 0 10px 0;color:{tokens.text_muted}">'
            f'{html.escape(tr("对比 {head}").format(head=_version_head(previous)))}</p>')
    return "".join(head) + _diff_body(diff, tokens)


def render_same_content_html(
    *,
    current: definition_sync.DefinitionVersion,
    previous: definition_sync.DefinitionVersion,
) -> str:
    """两版 sha 相同时的说明：连正文都不用下载就能断定「一模一样」。"""
    tokens = current_tokens()
    return (
        f'<p style="margin:0 0 2px 0"><b>{html.escape(_version_head(current))}</b></p>'
        f'<p style="margin:0 0 10px 0;color:{tokens.text_muted}">'
        f'{html.escape(tr("对比 {head}").format(head=_version_head(previous)))}</p>'
        f'<p style="color:{tokens.warning}">'
        f'{html.escape(tr("这一版与上一版完全相同（内容 sha 一致）"))}</p>')


def _diff_body(diff: DefinitionDiff, tokens) -> str:
    if diff.parse_error:
        return (f'<p style="color:{tokens.danger}">'
                f'{html.escape(tr("这一版内容无法解析，未做比较。"))}</p>')
    if diff.is_empty:
        if diff.total:
            same = [
                f'<p style="color:{tokens.warning}">'
                f'{html.escape(tr("这一版与上一版内容相同（只有排版差异）"))}</p>',
                _unchanged_line(diff, tokens),
            ]
            return "".join(same)
        return f'<p style="color:{tokens.text_muted}">{html.escape(tr("两版都没有定义"))}</p>'

    body: list[str] = []
    if diff.added:
        body.append(f'<p style="margin:10px 0 2px 0;color:{tokens.success}">'
                    f'<b>{html.escape(tr("新增 {n}").format(n=len(diff.added)))}</b></p>')
        for section, key, label in diff.added:
            body.append(_key_line(section, key, label, tokens.success, "+"))
    if diff.removed:
        body.append(f'<p style="margin:10px 0 2px 0;color:{tokens.danger}">'
                    f'<b>{html.escape(tr("删除 {n}").format(n=len(diff.removed)))}</b></p>')
        for section, key, label in diff.removed:
            body.append(_key_line(section, key, label, tokens.danger, "-"))
    if diff.changed:
        body.append(f'<p style="margin:10px 0 2px 0;color:{tokens.warning}">'
                    f'<b>{html.escape(tr("修改 {n}").format(n=len(diff.changed)))}</b></p>')
        for change in diff.changed:
            body.append(_key_line(change.section, change.key, change.label, tokens.warning, "~"))
            for field in change.fields:
                body.append(
                    f'<p style="margin:0 0 0 20px">'
                    f'{html.escape(field.name)}'
                    f'&nbsp;&nbsp;<span style="color:{tokens.danger}">'
                    f'{html.escape(_format_value(field.before))}</span>'
                    f' → <span style="color:{tokens.success}">'
                    f'{html.escape(_format_value(field.after))}</span></p>')
                for item in field.removed_items:
                    body.append(f'<p style="margin:0 0 0 36px;color:{tokens.danger}">'
                                f'- {html.escape(item)}</p>')
                for item in field.added_items:
                    body.append(f'<p style="margin:0 0 0 36px;color:{tokens.success}">'
                                f'+ {html.escape(item)}</p>')
    body.append(_unchanged_line(diff, tokens))
    return "".join(body)


def _key_line(section: str, key: str, label: str, color: str, marker: str) -> str:
    name = f"{section} · {label}" if label else f"{section} · {key}"
    detail = f"（{key}）" if label else ""
    return (
        f'<p style="margin:6px 0 0 0"><span style="color:{color}">{marker}</span> '
        f'<b>{html.escape(name)}</b>'
        f'<span style="color:{color}">{html.escape(detail)}</span></p>')


def _unchanged_line(diff: DefinitionDiff, tokens) -> str:
    if not diff.unchanged:
        return ""
    detail = _counts_line(diff.section_counts)
    suffix = f"（{detail}）" if detail else ""
    return (f'<p style="margin:12px 0 0 0;color:{tokens.text_muted}">'
            f'{html.escape(tr("未变化 {n} 条{suffix}").format(n=diff.unchanged, suffix=suffix))}</p>')


def _row_label(
    item: definition_sync.DefinitionVersion,
    *,
    is_latest: bool,
    is_current: bool,
    same_as: definition_sync.DefinitionVersion | None,
) -> str:
    """列表行只放「版本 + 来源 + 标记」。

    修改时间、字节数、恢复来源这些"选版本时偶尔要确认"的信息全部进 tooltip：
    塞进行里既挤掉了设备名，又让每一行都在念同一串数字。
    """
    parts = [tr("版本 {v}").format(v=item.version)]
    if item.origin_name:
        parts.append(item.origin_name)
    tags: list[str] = []
    if is_latest:
        tags.append(tr("最新"))
    if is_current:
        tags.append(tr("当前"))
    if same_as is not None:
        tags.append(tr("与 v{v} 内容相同").format(v=same_as.version))
    label = " · ".join(parts)
    return f"{label}（{' / '.join(tags)}）" if tags else label


def _row_tooltip(
    item: definition_sync.DefinitionVersion,
    *,
    is_latest: bool,
    is_current: bool,
    same_as: definition_sync.DefinitionVersion | None,
) -> str:
    """悬停提示：行里省掉的元信息按"一眼能对照"的顺序排开，一行一项。"""
    lines = [tr("版本 {v}").format(v=item.version)]
    if item.updated_at:
        lines.append(item.updated_at)
    origin = " · ".join(part for part in (item.origin_name, item.platform) if part)
    if origin:
        lines.append(origin)
    if item.size:
        lines.append(f"{item.size} 字节")
    if item.restored_from is not None:
        lines.append(tr("恢复自 v{src}").format(src=item.restored_from))
    elif item.summary:
        lines.append(item.summary)
    if same_as is not None:
        lines.append(tr("与 v{v} 内容相同").format(v=same_as.version))
    marks = []
    if is_latest:
        marks.append(tr("最新"))
    if is_current:
        marks.append(tr("当前"))
    if marks:
        lines.append(" / ".join(marks))
    return "\n".join(lines)


class DefinitionHistoryDialog(QDialog):
    """定义历史版本查看与切换对话框。"""

    version_list: QListWidget
    preview_edit: QTextBrowser
    confirm_button: QPushButton | None
    cancel_button: QPushButton | None
    copy_button: QPushButton
    chosen_version: int | None


def build_definition_history_dialog(
    parent: QWidget | None,
    versions: list[definition_sync.DefinitionVersion],
    *,
    current_version: int | None = None,
    fetch_detail: Callable[[int], definition_sync.DefinitionVersion | None] | None = None,
) -> DefinitionHistoryDialog:
    """构造定义历史版本对话框。测试只构造它，不调用 ``exec``。"""
    dialog = DefinitionHistoryDialog(parent)
    dialog.setWindowTitle(tr("定义历史版本"))
    dialog.setModal(True)
    dialog.setMinimumSize(*DEFINITION_DIALOG_MIN)
    dialog.resize(*DEFINITION_DIALOG_SIZE)
    root = QVBoxLayout(dialog)
    root.setSpacing(10)
    root.addWidget(dialog_hint(tr("左边选一个云端历史版本，右边看它比上一版改了什么。")))
    root.addWidget(dialog_hint(
        tr("点「切换到此版本」后，所选内容会作为新版本保存到云端，并覆盖本机定义。"),
        tone="warning"))

    body = QHBoxLayout()
    body.setSpacing(10)
    version_list = QListWidget()
    # 行高、字号、内边距由主题的 versionList 规则给（原生样式那套小字太挤）；
    # 这里只补行间距，让一列版本之间有呼吸。
    version_list.setProperty("versionList", True)
    version_list.setSpacing(4)
    # 最小宽度只保「版本 + 设备名 + 标记」排得下；布局按 0.382 : 0.618 的黄金
    # 分割分，右区（差异）才是要看的地方。
    version_list.setMinimumWidth(400)
    # 设备名或标记再长也不出横向滚动条：超出的部分省略号，全文在 tooltip 里。
    version_list.setTextElideMode(Qt.TextElideMode.ElideRight)
    version_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    preview = QTextBrowser()
    preview.setOpenExternalLinks(False)
    # 字号与留白由主题的 diffPreview 规则给（比默认大 2 号）：差异区是拿来读的。
    preview.setProperty("diffPreview", True)
    body.addWidget(version_list, stretch=382)
    body.addWidget(preview, stretch=618)
    root.addLayout(body, stretch=1)

    latest_version = versions[0].version if versions else None
    # 同一份内容可能出现在不相邻的版本上（恢复一次又推回旧内容就是这样）。只在
    # 「更早有同一份内容」时打标：那正是「这版为什么看起来是回退」的答案。
    sha_versions: dict[str, list[int]] = {}
    for item in versions:
        sha_versions.setdefault(item.sha256, []).append(item.version)
    for item in versions:
        older = [v for v in sha_versions.get(item.sha256, []) if v < item.version]
        same_as = None
        if older:
            same_as = next(v for v in versions if v.version == min(older))
        is_latest = item.version == latest_version
        is_current = current_version is not None and item.version == current_version
        row = QListWidgetItem(_row_label(
            item, is_latest=is_latest, is_current=is_current, same_as=same_as))
        row.setData(Qt.ItemDataRole.UserRole, item.version)
        row.setToolTip(_row_tooltip(
            item, is_latest=is_latest, is_current=is_current, same_as=same_as))
        version_list.addItem(row)

    status = QLabel()
    set_status_tone(status, tr("共 {n} 个版本").format(n=len(versions)))
    copy_button = QPushButton(tr("复制本版 YAML"))
    # 它不是 QDialogButtonBox 的成员，add_dialog_footer 只会样式化标准按钮；
    # 不在这里显式套共享样式，就会退回主题里最泛的 QPushButton 规则，看着像系统默认按钮。
    apply_button_style(copy_button, variant="neutral")
    copy_button.setEnabled(False)
    box = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    confirm_btn = box.button(QDialogButtonBox.StandardButton.Ok)
    cancel_btn = box.button(QDialogButtonBox.StandardButton.Cancel)
    if confirm_btn is not None:
        confirm_btn.setText(tr("切换到此版本"))
        confirm_btn.setEnabled(False)
    if cancel_btn is not None:
        cancel_btn.setText(tr("取消"))
    add_dialog_footer(root, box, leading_widgets=[copy_button], status_label=status)

    by_version = {item.version: item for item in versions}
    selected_text: dict[str, str] = {}

    def _show(message: str, tone: str = "muted") -> None:
        preview.clear()
        preview.setHtml(
            f'<p style="color:{_tone_color(tone)}">{html.escape(message)}</p>')

    def _on_select(row_idx: int) -> None:
        copy_button.setEnabled(False)
        if row_idx < 0:
            if confirm_btn is not None:
                confirm_btn.setEnabled(False)
            preview.clear()
            return
        widget_item = version_list.item(row_idx)
        ver = widget_item.data(Qt.ItemDataRole.UserRole) if widget_item is not None else None
        current = by_version.get(ver) if isinstance(ver, int) else None
        if current is None:
            if confirm_btn is not None:
                confirm_btn.setEnabled(False)
            return
        if confirm_btn is not None:
            confirm_btn.setEnabled(True)
        previous = versions[row_idx + 1] if row_idx + 1 < len(versions) else None

        if fetch_detail is None:
            _show(tr("（无预览）"))
            return
        if previous is not None and previous.sha256 == current.sha256:
            # 内容完全相同（例如恢复后又被推回旧内容）：连正文都不用取。
            preview.setHtml(render_same_content_html(current=current, previous=previous))
            return
        try:
            text = definition_sync.load_version_text(
                current.sha256, lambda: fetch_detail(current.version))
            old_text = None
            if previous is not None:
                old_text = definition_sync.load_version_text(
                    previous.sha256, lambda: fetch_detail(previous.version))
        except (SyncError, ValueError, OSError) as error:
            _show(tr("加载版本内容失败：{err}").format(err=error), "danger")
            return
        if text is None:
            _show(tr("云端不存在该版本。"), "danger")
            return
        selected_text["text"] = text
        copy_button.setEnabled(True)
        diff = definition_sync.diff_version_texts(
            previous.sha256 if previous is not None else None, current.sha256, old_text, text)
        preview.setHtml(render_diff_html(diff, current=current, previous=previous))

    version_list.currentRowChanged.connect(_on_select)
    if versions:
        version_list.setCurrentRow(0)

    def _copy_current() -> None:
        text = selected_text.get("text")
        if text is None:
            return
        clipboard = QGuiApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(text)

    copy_button.clicked.connect(_copy_current)

    dialog.version_list = version_list
    dialog.preview_edit = preview
    dialog.confirm_button = confirm_btn
    dialog.cancel_button = cancel_btn
    dialog.copy_button = copy_button
    dialog.chosen_version = None

    def accept() -> None:
        widget_item = version_list.currentItem()
        ver = widget_item.data(Qt.ItemDataRole.UserRole) if widget_item is not None else None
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
