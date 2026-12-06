"""定义冲突裁决。自动同步不打开这个框，只在账号页由用户点开。"""

from __future__ import annotations

import json

from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFrame,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ...core.sync.definition_sync import (
    load_definition_conflicts,
    load_definition_resolutions,
    save_definition_resolutions,
)
from ...i18n import tr
from ..widgets.combo_box import AutoWidthComboBox
from ..widgets.layout_helpers import (
    add_dialog_footer,
    card_frame,
    dialog_hint,
    set_status_tone,
)

_HINT = (
    "下面这些定义，本机和云端都改过，或云端删了本机没改过的条目。"
    "选择后在下一轮同步生效；同步进行中不会再弹出这个窗口。"
)


def _brief(value: object) -> str:
    if value is None:
        return "（无）"
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    if len(text) > 80:
        return text[:77] + "…"
    return text


def _line(item: dict) -> str:
    section = str(item.get("section") or "")
    key = str(item.get("key") or "")
    field = str(item.get("field") or "")
    kind = str(item.get("kind") or "")
    where = f"{section}:{key}" if key else section
    if kind == "remote_delete" and not key:
        return tr("{section}：云端删除了这一节，本机没有改过").format(section=section)
    if kind == "remote_delete":
        return tr("{where}：云端已删除，本机仍保留").format(where=where)
    if kind == "local_delete":
        return tr("{where}：本机已删除，云端仍有改动").format(where=where)
    return tr("{where} 的 {field}：本机 {local}；云端 {remote}").format(
        where=where, field=field or tr("内容"),
        local=_brief(item.get("local")), remote=_brief(item.get("remote")))


def _conflict_card(text: str, combo: AutoWidthComboBox) -> QFrame:
    """一条待裁决项：说明在上、选择在下，用交替底色把这一组框在一起。"""
    card = card_frame()
    rows = QVBoxLayout(card)
    rows.setContentsMargins(12, 10, 12, 10)
    rows.setSpacing(6)
    label = QLabel(text)
    label.setWordWrap(True)
    rows.addWidget(label)
    rows.addWidget(combo)
    return card


class DefinitionConflictsDialog(QDialog):
    """定义冲突裁决对话框。"""

    conflict_combos: list[tuple[str, AutoWidthComboBox]]
    confirm_button: QPushButton | None
    cancel_button: QPushButton | None


def build_definition_conflicts_dialog(
    parent: QWidget | None,
) -> DefinitionConflictsDialog | None:
    """构造裁决框。没有待裁决项时返回 ``None``。测试不调用 ``exec``。"""
    conflicts = load_definition_conflicts()
    if not conflicts:
        return None
    dialog = DefinitionConflictsDialog(parent)
    dialog.setWindowTitle(tr("裁决定义冲突"))
    dialog.setModal(True)
    dialog.setMinimumWidth(560)
    root = QVBoxLayout(dialog)
    root.setSpacing(10)
    root.addWidget(dialog_hint(tr(_HINT)))

    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.Shape.NoFrame)
    host = QWidget()
    rows = QVBoxLayout(host)
    rows.setContentsMargins(0, 0, 0, 0)
    rows.setSpacing(8)
    combos: list[tuple[str, AutoWidthComboBox]] = []
    chosen = load_definition_resolutions()
    for item in conflicts:
        conflict_id = str(item.get("id") or "")
        if not conflict_id:
            continue
        combo = AutoWidthComboBox()
        combo.addItem(tr("保留本机"), "local")
        combo.addItem(tr("采用云端"), "remote")
        if chosen.get(conflict_id) == "remote":
            combo.setCurrentIndex(1)
        rows.addWidget(_conflict_card(_line(item), combo))
        combos.append((conflict_id, combo))
    rows.addStretch(1)
    scroll.setWidget(host)
    root.addWidget(scroll, stretch=1)

    status = QLabel()
    set_status_tone(status, tr("{n} 处待裁决").format(n=len(combos)))
    box = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    confirm = box.button(QDialogButtonBox.StandardButton.Ok)
    cancel = box.button(QDialogButtonBox.StandardButton.Cancel)
    if confirm is not None:
        confirm.setText(tr("记下裁决"))
    if cancel is not None:
        cancel.setText(tr("取消"))
    add_dialog_footer(root, box, status_label=status)

    dialog.conflict_combos = combos
    dialog.confirm_button = confirm
    dialog.cancel_button = cancel

    def accept() -> None:
        save_definition_resolutions({
            conflict_id: str(combo.currentData() or "local")
            for conflict_id, combo in combos
        })
        dialog.accept()

    box.accepted.connect(accept)
    box.rejected.connect(dialog.reject)
    return dialog


def prompt_definition_conflicts(parent: QWidget | None) -> bool:
    """打开裁决框。用户记下选择时返回 True。"""
    dialog = build_definition_conflicts_dialog(parent)
    if dialog is None:
        return False
    return dialog.exec() == QDialog.DialogCode.Accepted
