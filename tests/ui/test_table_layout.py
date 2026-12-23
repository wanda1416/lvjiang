"""表格列宽自适应加权分配算法单测。"""
from __future__ import annotations

import os

from lvjiang.ui.widgets.table_layout import (
    ColumnSpec,
    compute_column_widths,
    configure_balanced_table_header,
    distribute_table_columns,
)


def test_surplus_distributed_by_weight_and_fixed_cols_preserved() -> None:
    specs = (
        ColumnSpec(weight=0.0, min_width=48, padding=12),
        ColumnSpec(weight=1.0, min_width=80, padding=20),
        ColumnSpec(weight=3.0, min_width=100, padding=20),
        ColumnSpec(weight=0.0, min_width=100, padding=10),
    )
    # base = [48, 100, 120, 110] -> sum = 378; surplus = 400 -> +100, +300
    widths = compute_column_widths(778, specs, [30, 80, 100, 100])
    assert widths == [48, 200, 420, 110]
    assert sum(widths) == 778


def test_tight_viewport_shrinks_only_flexible_slack() -> None:
    specs = (
        ColumnSpec(weight=0.0, min_width=48, padding=10),
        ColumnSpec(weight=1.0, min_width=80, padding=20),
        ColumnSpec(weight=2.0, min_width=100, padding=20),
    )
    # base = [50, 180, 220] -> sum = 450; slacks = {1: 100, 2: 120}
    widths = compute_column_widths(340, specs, [40, 160, 200])
    assert widths[0] == 50  # 固定列不被压缩
    assert widths[1] >= 80
    assert widths[2] >= 100
    assert sum(widths) == 340


def test_max_natural_caps_initial_width_before_surplus_split() -> None:
    specs = (
        ColumnSpec(weight=2.0, min_width=150, max_natural=250, padding=20),
        ColumnSpec(weight=1.0, min_width=100, max_natural=180, padding=20),
    )
    # 第 0 列实测 600，被 max_natural=250 封顶；第 1 列 base=120；total_base=370
    # 可用 670 -> surplus=300 按 2:1 分配 (+200, +100)
    widths = compute_column_widths(670, specs, [600, 100])
    assert widths == [450, 220]


def test_distribute_table_columns_recomputes_wrapped_row_height() -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication, QTableWidget, QTableWidgetItem

    app = QApplication.instance() or QApplication([])
    assert app is not None

    table = QTableWidget(1, 2)
    table.resize(700, 300)
    configure_balanced_table_header(table)
    table.setItem(
        0,
        0,
        QTableWidgetItem("答题助手 (yysls_quiz)\n燕云十六声题库识别与自动答题辅助"),
    )
    table.setItem(0, 1, QTableWidgetItem("公开"))

    # 模拟列宽仍为默认窄宽时先算行高，再放宽列宽后重算行高
    table.setColumnWidth(0, 100)
    table.resizeRowsToContents()
    narrow_height = table.rowHeight(0)

    specs = (
        ColumnSpec(weight=3.0, min_width=200, max_natural=360, padding=24),
        ColumnSpec(weight=1.0, min_width=80, max_natural=140, padding=22),
    )
    distribute_table_columns(table, specs)
    wide_height = table.rowHeight(0)

    assert wide_height < narrow_height
    assert wide_height >= 34
