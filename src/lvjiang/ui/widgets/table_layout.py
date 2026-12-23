"""表格列宽的自适应加权分配算法。

避免 Qt 默认 ``ResizeToContents + 单列 Stretch`` 导致的「其余列挤在一起、
多余空间全部堆给最后一列」问题：每列先按表头与内容（含单元格控件）计算
带留白的自然宽度，再把富余空间按权重分摊给弹性列，空间不足时仅在弹性列
的富余余量内按比例收缩，固定列（复选框、操作按钮）始终保持可用宽度。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from PyQt6.QtWidgets import QHeaderView, QTableWidget


@dataclass(frozen=True)
class ColumnSpec:
    """单列表格宽度分配约束。"""

    weight: float = 1.0
    min_width: int = 60
    max_natural: int | None = None
    padding: int = 20


def compute_column_widths(
    available_width: int,
    specs: Sequence[ColumnSpec],
    measured_widths: Sequence[int],
) -> list[int]:
    """根据可用宽度、列约束与实测内容宽度计算各列像素宽（纯算法，便于单测）。"""
    if len(specs) != len(measured_widths):
        raise ValueError("specs and measured_widths must have the same length")
    if not specs:
        return []

    base: list[int] = []
    for spec, measured in zip(specs, measured_widths, strict=True):
        natural = max(0, int(measured)) + max(0, int(spec.padding))
        if spec.max_natural is not None:
            natural = min(natural, max(spec.min_width, int(spec.max_natural)))
        base.append(max(int(spec.min_width), natural))

    if available_width <= 0:
        return base

    widths = list(base)
    flex_indices = [i for i, spec in enumerate(specs) if spec.weight > 0]
    if not flex_indices:
        return widths

    total_base = sum(widths)
    if available_width > total_base:
        surplus = available_width - total_base
        total_weight = sum(specs[i].weight for i in flex_indices)
        raw_extras = {
            i: surplus * specs[i].weight / total_weight for i in flex_indices
        }
        for i, val in raw_extras.items():
            widths[i] += int(val)
        rem = available_width - sum(widths)
        if rem > 0:
            order = sorted(
                flex_indices,
                key=lambda i: (raw_extras[i] - int(raw_extras[i]), specs[i].weight),
                reverse=True,
            )
            for idx in order[:rem]:
                widths[idx] += 1
        return widths

    if available_width < total_base:
        deficit = total_base - available_width
        slacks = {
            i: max(0, widths[i] - int(specs[i].min_width)) for i in flex_indices
        }
        total_slack = sum(slacks.values())
        if total_slack <= 0:
            return widths
        to_shrink = min(deficit, total_slack)
        raw_cuts = {
            i: to_shrink * slacks[i] / total_slack for i in flex_indices
        }
        for i, cut in raw_cuts.items():
            widths[i] -= min(slacks[i], int(cut))
        rem = to_shrink - (total_base - sum(widths))
        if rem > 0:
            order = sorted(
                flex_indices,
                key=lambda i: (raw_cuts[i] - int(raw_cuts[i]), slacks[i]),
                reverse=True,
            )
            for idx in order:
                if rem <= 0:
                    break
                if widths[idx] > int(specs[idx].min_width):
                    widths[idx] -= 1
                    rem -= 1
    return widths


def configure_balanced_table_header(table: QTableWidget) -> None:
    """将表格水平表头配置为 Interactive 模式，交由加权算法统一分配列宽。"""
    header = table.horizontalHeader()
    if header is None:
        return
    header.setStretchLastSection(False)
    for col in range(table.columnCount()):
        header.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)


def measure_table_column_widths(table: QTableWidget) -> list[int]:
    """测量每列在当前内容（表头、文本项、单元格控件）下的自然像素宽度。"""
    col_count = table.columnCount()
    row_count = table.rowCount()
    header = table.horizontalHeader()
    measured: list[int] = []

    for col in range(col_count):
        width = 0
        if header is not None:
            width = max(width, header.sectionSizeFromContents(col).width())
        item_hint = table.sizeHintForColumn(col)
        if item_hint > 0:
            width = max(width, item_hint)
        for row in range(row_count):
            widget = table.cellWidget(row, col)
            if widget is not None:
                width = max(
                    width,
                    widget.sizeHint().width(),
                    widget.minimumSizeHint().width(),
                )
        measured.append(width)
    return measured

def distribute_table_columns(
    table: QTableWidget,
    specs: Sequence[ColumnSpec],
    *,
    resize_rows: bool = True,
    min_row_height: int = 34,
) -> list[int]:
    """按当前视口宽度与内容尺寸重新分配 ``table`` 的各列宽度，并按新列宽重算行高。"""
    measured = measure_table_column_widths(table)
    viewport = table.viewport()
    available = viewport.width() if viewport is not None else table.width()
    if available <= 0:
        available = table.width()
    widths = compute_column_widths(available, specs, measured)
    for col, width in enumerate(widths):
        table.setColumnWidth(col, width)
    if resize_rows and table.rowCount() > 0:
        table.resizeRowsToContents()
        if min_row_height > 0:
            for row in range(table.rowCount()):
                if table.rowHeight(row) < min_row_height:
                    table.setRowHeight(row, min_row_height)
        # 行高变化可能引起垂直滚动条显隐，若视口宽度变化则补齐一次列宽
        if viewport is not None and viewport.width() > 0 and viewport.width() != available:
            widths = compute_column_widths(viewport.width(), specs, measured)
            for col, width in enumerate(widths):
                table.setColumnWidth(col, width)
    return widths
