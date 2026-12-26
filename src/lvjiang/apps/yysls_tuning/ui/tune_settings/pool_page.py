"""词条库设置页（规则顶层）

可用词条库与转律词条库均为「已选词条纯展示 + 编辑
（AffixSelectSortDialog）」，两库左右分列、编辑按钮落在各列最底下。
可用词条库候选为标准词条全集；转律词条库候选 = 可用词条库已选 ∩
各流派转律词条库并集（动态类四个词条只要在可用词条库里就直接
允许，不做并集推算），平铺勾选，避免写进游戏里实际转不出来的词条。
选择与排序均在对话框内完成。编辑共享 raw dict 顶层字段，变更即回调保存。
"""

from __future__ import annotations

from typing import Callable

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from lvjiang.apps.yysls.core.config import get_game_config
from lvjiang.apps.yysls.core.loadout.transmute import transmute_pool_union
from lvjiang.ui.widgets.button_styles import apply_button_style

from .....i18n import tr
from ...core.tuning_rules import DYNAMIC_AFFIXES
from .affix_picker import AffixSelectSortDialog

CandidateSource = list[str] | Callable[[], list[str]]


class _AffixListBox(QWidget):
    """已选词条纯展示 + 编辑（选择与排序均在对话框内完成）

    fill=False 时高度按 rows 行数固定；fill=True 时 rows 仅作最小
    高度，列表随页面剩余空间拉伸（填满到底部）。
    编辑按钮不在本控件里：由页面接在列表与说明之后（列的最底下），
    用 make_edit_button() 取已接好线、套好样式的那个按钮。
    """

    #: 行的上下内边距。这一页要逐条扫几十个词条名，默认行高贴着看很累。
    _ITEM_PADDING_VERTICAL = 4
    _ITEM_PADDING_HORIZONTAL = 8

    def __init__(self, candidates: CandidateSource,
                 on_changed: Callable[[], None],
                 title: str, rows: int = 7, fill: bool = False,
                 flat: bool = False, parent=None):
        super().__init__(parent)
        self._candidates = candidates
        self._on_changed = on_changed
        self._title = title
        self._flat = flat

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        # 纯展示：禁用选中/编辑交互
        self._list = QListWidget()
        self._list.setSelectionMode(
            QAbstractItemView.SelectionMode.NoSelection)
        self._list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        # 词条名放大一档并加行内边距：词条名是这一页唯一要逐条读的内容
        self._list.setStyleSheet(
            f"QListWidget::item {{ padding: {self._ITEM_PADDING_VERTICAL}px "
            f"{self._ITEM_PADDING_HORIZONTAL}px; }}")
        font = self._list.font()
        if font.pointSizeF() > 0:
            font.setPointSizeF(font.pointSizeF() + 1)
        else:
            font.setPixelSize(max(1, font.pixelSize()) + 2)
        self._list.setFont(font)
        # 展示高度按行数折算（fill 时为最小值，否则固定，超出滚动）；
        # 用临时项测真实行高（fontMetrics 估算偏小，会导致实际
        # 可见行数不足 rows）。字体与内边距必须在这之前设好，
        # 否则量到的是旧行高。
        self._list.addItem(tr("测高"))
        row_h = self._list.sizeHintForRow(0)
        self._list.takeItem(0)
        height = rows * row_h + 2 * self._list.frameWidth()
        if fill:
            self._list.setMinimumHeight(height)
        else:
            self._list.setFixedHeight(height)
        layout.addWidget(self._list, 1)

    def make_edit_button(self) -> QPushButton:
        """编辑按钮（已接线、已套样式），摆在哪里由页面决定。"""
        button = QPushButton(tr("编辑"))
        button.clicked.connect(self._edit)
        apply_button_style(button, variant="neutral")
        return button

    # ── 数据往返 ──

    def set_names(self, names: list[str]):
        self._list.clear()
        self._list.addItems(list(names or []))

    def get_names(self) -> list[str]:
        result = []
        for i in range(self._list.count()):
            it = self._list.item(i)
            if it is not None:
                result.append(it.text())
        return result

    # ── 操作 ──

    def candidates(self) -> list[str]:
        source = self._candidates
        return list(source() if callable(source) else source)

    def _edit(self):
        dlg = AffixSelectSortDialog(
            self.candidates(), self.get_names(),
            tr("选择{title}词条").format(title=self._title), self,
            flat=self._flat)
        if dlg.exec():
            # 对话框内已完成选择与拖拽排序，直接采用其返回顺序写回
            self._list.clear()
            self._list.addItems(dlg.selected())
            self._on_changed()


class PoolPage(QWidget):
    """词条库设置页"""

    def __init__(self, candidates: list[str],
                 on_changed: Callable[[], None], parent=None):
        super().__init__(parent)
        self._candidates = candidates
        self._on_changed = on_changed
        self._data: dict = {}
        self._loading = True
        self._init_ui()
        self._loading = False

    def _init_ui(self):
        layout = QVBoxLayout(self)

        # 两库左右分列：一屏能同时看到可用库与转律库，比上下堆叠省一半高度；
        # 编辑按钮各自接在列底（列表与说明之后），不再占列表宽度。
        columns = QHBoxLayout()
        columns.setSpacing(12)

        # ── 可用词条库（左列，列表填满剩余高度）──
        pool_box = QGroupBox(tr("可用词条库（全局，各部位词条混放）"))
        pool_layout = QVBoxLayout(pool_box)
        self._pool_list = _AffixListBox(
            self._candidates, self._on_pool_changed, tr("可用词条库"),
            rows=7, fill=True)
        pool_layout.addWidget(self._pool_list, 1)
        note = QLabel(
            tr("可用词条库为全局价值序（越靠前越优先保留与填充）；"
               "武学增伤不在此填写——玩法指定武器的武学增伤自动视为"
               "最高优先级，未指定时按垃圾词条处理。"))
        note.setWordWrap(True)
        note.setStyleSheet("color: gray; font-size: 12px;")
        pool_layout.addWidget(note)
        pool_layout.addLayout(self._edit_row(self._pool_list))
        columns.addWidget(pool_box, 1)

        # ── 转律词条库（右列，候选收窄为可用词条库 ∩ 可转律词条）──
        prio_box = QGroupBox(tr("转律词条库（全局，优先级从高到低）"))
        prio_layout = QVBoxLayout(prio_box)
        self._prio_list = _AffixListBox(
            self.transmute_candidates, self._apply, tr("转律词条库"),
            rows=7, flat=True, fill=True)
        prio_layout.addWidget(self._prio_list, 1)
        prio_note = QLabel(
            tr("只能从可用词条库里、且各流派转律词条库允许转出的词条中选择；"
               "动态类四个词条只要在可用词条库中即可选。"))
        prio_note.setWordWrap(True)
        prio_note.setStyleSheet("color: gray; font-size: 12px;")
        prio_layout.addWidget(prio_note)
        prio_layout.addLayout(self._edit_row(self._prio_list))
        columns.addWidget(prio_box, 1)

        layout.addLayout(columns, 1)

    @staticmethod
    def _edit_row(affix_list: _AffixListBox) -> QHBoxLayout:
        """列底操作行：编辑按钮靠左，其余留白（与其它页的按钮行一致）。"""
        row = QHBoxLayout()
        row.addWidget(affix_list.make_edit_button())
        row.addStretch(1)
        return row

    def transmute_candidates(self) -> list[str]:
        """转律词条库候选：可用词条库已选 ∩ 转律库并集，动态类直接放行。

        顺序沿用可用词条库的价值序。
        """
        transmutable = set(transmute_pool_union(get_game_config()))
        return [
            name for name in self._pool_list.get_names()
            if name in DYNAMIC_AFFIXES or name in transmutable
        ]

    def _on_pool_changed(self) -> None:
        """可用词条库改动后，转律词条库里已不再可选的词条一并剔除。"""
        if self._loading:
            return
        allowed = set(self.transmute_candidates())
        kept = [name for name in self._prio_list.get_names() if name in allowed]
        if kept != self._prio_list.get_names():
            self._prio_list.set_names(kept)
        self._apply()

    # ── 数据往返 ──

    def load(self, data: dict):
        """回填规则顶层 raw dict 引用"""
        self._loading = True
        self._data = data
        self._prio_list.set_names(list(data.get("transmute_priority") or []))
        self._pool_list.set_names(list(data.get("affix_pool") or []))
        self._loading = False

    def _apply(self):
        if self._loading:
            return
        d = self._data
        d["transmute_priority"] = self._prio_list.get_names()
        d["affix_pool"] = self._pool_list.get_names()
        self._on_changed()
