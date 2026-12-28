"""词条选择 + 排序对话框（燕云 UI 公共组件，供游戏配置与调律设置复用）

上区展示已选词条，支持拖拽排序；下区两种形态：
- 默认（两级）：左列为词条归属分类（固定 5 类，来自
  GameConfigManager.get_affix_categories；动态词条归入「动态类」桶，
  插在属攻类之后），右列为该分类下且在候选集内的词条复选框网格；
- flat=True（平铺，供判定区等候选已收窄到可用词条库的场景）：
  无分类列，全部候选按归类顺序摊平为单一复选框网格。
勾选即追加到上区末尾，取消勾选即从上区移除。
候选中无归属者归入末尾「未归类」桶。

selected() 按上区当前顺序返回，供转律词条库 / 词条库 / 首词条 /
条件词条等场景统一复用。
"""

from __future__ import annotations

from PyQt6.QtCore import QEvent, QRect, Qt
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QSplitter,
    QStyledItemDelegate,
    QVBoxLayout,
    QWidget,
)

from lvjiang.ui.widgets.button_styles import (
    apply_button_style,
    apply_dialog_button_box_style,
)
from lvjiang.ui.widgets.theme import current_tokens

from ....i18n import tr
from ..core.config import get_game_config
from ..core.config.dynamic_affixes import DYNAMIC_AFFIXES, DYNAMIC_CATEGORY
from .domain_labels import domain_label

# 候选无归属时归入的兜底桶名
_UNCATEGORIZED = "未归类"

# 动态类展示位置锚点：插在该分类之后
_DYNAMIC_ANCHOR = "属攻类"

# 右列复选网格列数
_COLS = 3

# 已选列表项右侧 ✕ 点击热区宽度（px）
_X_ZONE = 28


class _RemoveXDelegate(QStyledItemDelegate):
    """已选列表项右侧绘制 ✕（快速移除入口，点击判定在对话框
    viewport 事件过滤器中）。用 delegate 绘制而非 item widget：
    InternalMove 拖拽会重建 item，item widget 会丢失"""

    def paint(self, painter, option, index):
        super().paint(painter, option, index)
        r = option.rect
        painter.save()
        painter.setPen(QColor(current_tokens().danger))
        painter.drawText(
            QRect(r.right() - _X_ZONE, r.top(), _X_ZONE - 10, r.height()),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight,
            "✕")
        painter.restore()


class AffixSelectSortDialog(QDialog):
    """词条选择 + 排序对话框（上区拖拽排序，下区按归属勾选，
    flat=True 时下区按归类顺序平铺）"""

    def __init__(self, candidates: list[str], selected: list[str],
                 title: str | None = None, parent=None, *,
                 flat: bool = False):
        super().__init__(parent)
        self.setWindowTitle(title or tr("选择词条"))
        self.setMinimumSize(660, 560)
        self.resize(760, 640)
        self._candidates = list(candidates)
        # 词条名 → 复选框（构建右列时按分类填充，故用单一映射便于同步）
        self._checks: dict[str, QCheckBox] = {}
        # 分类名 → 该分类下的候选词条（保持候选声明序）
        self._by_category = self._group_candidates()

        layout = QVBoxLayout(self)

        splitter = QSplitter(Qt.Orientation.Vertical)
        layout.addWidget(splitter, 1)

        # ── 上区：已选词条（拖拽排序）──
        top_widget = QWidget()
        top_layout = QVBoxLayout(top_widget)
        top_layout.setContentsMargins(0, 0, 0, 0)
        top_header = QHBoxLayout()
        top_header.addWidget(QLabel(tr("已选词条（可拖拽调整顺序）")))
        top_header.addStretch()
        btn_remove = QPushButton(tr("移除选中"))
        btn_remove.clicked.connect(self._remove_selected)
        apply_button_style(btn_remove, variant="danger")
        top_header.addWidget(btn_remove)
        top_layout.addLayout(top_header)

        self._selected_list = QListWidget()
        self._selected_list.setDragDropMode(
            QAbstractItemView.DragDropMode.InternalMove)
        self._selected_list.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection)
        self._selected_list.setItemDelegate(
            _RemoveXDelegate(self._selected_list))
        vp = self._selected_list.viewport()
        assert vp is not None
        vp.installEventFilter(self)
        for name in selected:
            self._selected_list.addItem(name)
        top_layout.addWidget(self._selected_list, 1)
        splitter.addWidget(top_widget)

        # ── 下区：两级（左列分类 + 右列复选）或平铺（单网格）──
        bottom_widget = QWidget()
        bottom_layout = QHBoxLayout(bottom_widget)
        bottom_layout.setContentsMargins(0, 0, 0, 0)

        self._cat_list: QListWidget | None = None
        if not flat:
            self._cat_list = QListWidget()
            self._cat_list.setFixedWidth(120)
            self._cat_list.currentItemChanged.connect(
                lambda current, _previous: self._show_category(
                    str(current.data(Qt.ItemDataRole.UserRole))
                    if current is not None else ""
                )
            )
            for cat in self._by_category:
                item = QListWidgetItem(domain_label(cat))
                item.setData(Qt.ItemDataRole.UserRole, cat)
                self._cat_list.addItem(item)
            bottom_layout.addWidget(self._cat_list)

        self._grid_host = QWidget()
        self._grid = QGridLayout(self._grid_host)
        self._grid.setSpacing(6)
        self._grid.setAlignment(Qt.AlignmentFlag.AlignTop)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self._grid_host)
        bottom_layout.addWidget(scroll, 1)
        splitter.addWidget(bottom_widget)

        splitter.setSizes([280, 440])

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        apply_dialog_button_box_style(buttons)
        layout.addWidget(buttons)

        if flat:
            # 平铺：全部候选按归类顺序摊平为单一网格
            self._fill_grid([n for names in self._by_category.values()
                             for n in names])
        elif self._cat_list is not None and self._cat_list.count() > 0:
            self._cat_list.setCurrentRow(0)

    # ── 候选分类 ──

    def _group_candidates(self) -> dict[str, list[str]]:
        """按归属把候选归类（保持候选声明序），无归属者入「未归类」

        动态词条（规则层词汇，不在游戏配置归属体系）特判归入
        「动态类」桶，插在属攻类之后展示。
        """
        cfg = get_game_config()
        buckets: dict[str, list[str]] = {}
        for name in self._candidates:
            if name in DYNAMIC_AFFIXES:
                cat = DYNAMIC_CATEGORY
            else:
                cat = cfg.get_affix_category(name) or _UNCATEGORIZED
            buckets.setdefault(cat, []).append(name)
        # 按 5 类固定顺序排列（动态类紧随属攻类），未归类置末尾
        ordered: dict[str, list[str]] = {}
        for cat in cfg.get_affix_categories():
            if cat in buckets:
                ordered[cat] = buckets[cat]
            if cat == _DYNAMIC_ANCHOR and DYNAMIC_CATEGORY in buckets:
                ordered[DYNAMIC_CATEGORY] = buckets[DYNAMIC_CATEGORY]
        if DYNAMIC_CATEGORY in buckets and DYNAMIC_CATEGORY not in ordered:
            ordered[DYNAMIC_CATEGORY] = buckets[DYNAMIC_CATEGORY]
        if _UNCATEGORIZED in buckets:
            ordered[_UNCATEGORIZED] = buckets[_UNCATEGORIZED]
        return ordered

    # ── 右列渲染 ──

    def _show_category(self, category: str):
        """切换分类：重建右列复选网格（两级形态）"""
        self._fill_grid(self._by_category.get(category, []))

    def _fill_grid(self, names: list[str]):
        """重建复选网格，勾选态与上区当前选择同步"""
        while self._grid.count():
            item = self._grid.takeAt(0)
            assert item is not None
            w = item.widget()
            if w is not None:
                w.deleteLater()
        self._checks.clear()
        chosen = set(self._current_selected())
        for i, name in enumerate(names):
            cb = QCheckBox(name)
            cb.setChecked(name in chosen)
            cb.toggled.connect(lambda checked, n=name: self._on_toggled(n, checked))
            self._grid.addWidget(cb, i // _COLS, i % _COLS)
            self._checks[name] = cb

    # ── 交互 ──

    def eventFilter(self, obj, event):
        """已选列表 ✕ 热区点击 → 移除该行（吃掉事件，不触发选中/拖拽）"""
        if (obj is self._selected_list.viewport()
                and event.type() == QEvent.Type.MouseButtonPress):
            pos = event.position().toPoint()
            index = self._selected_list.indexAt(pos)
            if (index.isValid() and pos.x()
                    >= self._selected_list.visualRect(index).right() - _X_ZONE):
                self._remove_row(index.row())
                return True
        return super().eventFilter(obj, event)

    def _on_toggled(self, name: str, checked: bool):
        if checked:
            if name not in self._current_selected():
                self._selected_list.addItem(name)
        else:
            for row in range(self._selected_list.count()):
                it = self._selected_list.item(row)
                if it is not None and it.text() == name:
                    self._selected_list.takeItem(row)
                    break

    def _remove_selected(self):
        row = self._selected_list.currentRow()
        if row >= 0:
            self._remove_row(row)

    def _remove_row(self, row: int):
        """移除已选行并同步取消下区复选（池外遗留词条无复选框，
        直接移除）"""
        it = self._selected_list.item(row)
        assert it is not None
        name = it.text()
        self._selected_list.takeItem(row)
        cb = self._checks.get(name)
        if cb is not None:
            cb.blockSignals(True)
            cb.setChecked(False)
            cb.blockSignals(False)

    def _current_selected(self) -> list[str]:
        result = []
        for i in range(self._selected_list.count()):
            it = self._selected_list.item(i)
            if it is not None:
                result.append(it.text())
        return result

    # ── 结果 ──

    def selected(self) -> list[str]:
        """按上区当前顺序返回已选词条"""
        return self._current_selected()
