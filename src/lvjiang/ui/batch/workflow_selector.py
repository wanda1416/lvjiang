"""批量与 Flow 调度共用的工作流路径选择控件（候选扫描 + 相对路径浏览）。"""
from __future__ import annotations

from pathlib import Path

from PyQt6.QtWidgets import QFileDialog, QHBoxLayout, QMessageBox, QPushButton, QWidget

from ...core.config import get_resolver
from ...i18n import tr
from ..widgets.button_styles import apply_button_style
from ..widgets.combo_box import AutoWidthComboBox


def list_lifecycle_workflow_candidates() -> list[str]:
    """扫描 ``workflows/batch/*.wf``，返回去重排序后的相对 POSIX 路径列表。"""
    try:
        resolver = get_resolver()
    except Exception:  # noqa: BLE001
        return []
    seen: set[str] = set()
    for layer_root in (resolver.local_dir, resolver.system_dir):
        wf_root = layer_root / "workflows"
        batch_dir = wf_root / "batch"
        if not batch_dir.is_dir():
            continue
        for wf_path in batch_dir.glob("*.wf"):
            if wf_path.is_file():
                seen.add(wf_path.relative_to(wf_root).as_posix())
    return sorted(seen)


def browse_workflow_file(parent: QWidget, combo: AutoWidthComboBox) -> str | None:
    """打开文件选择框并将所选 ``.wf`` 规范化为相对 ``workflows/`` 根目录的路径。"""
    resolver = get_resolver()
    root = resolver.system_dir / "workflows"
    path, _ = QFileDialog.getOpenFileName(
        parent, tr("选择工作流文件"), str(root), tr("工作流文件 (*.wf)"),
    )
    if not path:
        return None
    chosen = Path(path).resolve()
    for layer_root in (resolver.local_dir, resolver.system_dir):
        base = (layer_root / "workflows").resolve()
        try:
            value = chosen.relative_to(base).as_posix()
        except ValueError:
            continue
        combo.setCurrentText(value)
        return value
    QMessageBox.warning(
        parent,
        tr("选择工作流文件"),
        tr("请选择 workflows 目录下的 .wf 文件"),
    )
    return None


def create_workflow_selector(
    parent: QWidget,
    *,
    populate_candidates: bool = True,
) -> tuple[QWidget, AutoWidthComboBox]:
    """创建可编辑下拉框 +「浏览...」按钮的工作流选择器。"""
    container = QWidget(parent)
    row = QHBoxLayout(container)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(6)
    combo = AutoWidthComboBox()
    combo.setEditable(True)
    if populate_candidates:
        combo.addItem("", "")
        for rel in list_lifecycle_workflow_candidates():
            combo.addItem(rel, rel)
    row.addWidget(combo, 1)

    browse = QPushButton(tr("浏览..."))
    apply_button_style(browse, variant="neutral")
    browse.clicked.connect(lambda: browse_workflow_file(parent, combo))
    row.addWidget(browse)
    return container, combo
