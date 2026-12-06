"""布局策略 —— 每种显示模式一个类，消除模式分支散落。

职责：
- CardLayoutStrategy：策略基类，定义卡片排列 / 配置栏重排 / resize 响应接口
- FullCardLayout：全屏 2×2 网格 + 配置栏 1×6
- HalfCardLayout：半屏垂直堆叠 + 配置栏 2×3 + resize 退化监听
- HalfCompactCardLayout：半屏退化（单列 + 零值行过滤 + 标签对齐）

每个策略类独立封装一种模式的全部布局逻辑，修改一个模式不影响其他模式。
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Protocol

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import (
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

# 显示模式常量
DISPLAY_MODE_FULL = "full"
DISPLAY_MODE_HALF = "half"
DISPLAY_MODE_HALF_COMPACT = "half_compact"

# 退化模式阈值
_COMPACT_THRESHOLD_PX = 532   # 38 字 × 14px
_COMPACT_HYSTERESIS_PX = 36   # 退出退化模式需多 36px


class CombatCardLayoutHost(Protocol):
    """布局策略消费的宿主公开接口。"""

    @property
    def display_mode(self) -> str: ...

    @property
    def cards_layout(self) -> QHBoxLayout: ...

    @property
    def attack_grid_items(self) -> list[tuple[QWidget, int, int]]: ...

    def width(self) -> int: ...

    def transition_layout(self, mode: str, strategy: CardLayoutStrategy) -> None: ...

    def card_grids(
        self,
    ) -> Sequence[tuple[QGridLayout, list[tuple[QWidget, int, int]]]]: ...

    def dynamic_bonus_slots(self) -> Sequence[tuple[QWidget, QLabel, QLabel]]: ...

    def attr_value_label(self, field: str) -> QLabel | None: ...


class CardLayoutStrategy:
    """布局策略基类。

    所有策略方法接收 ``tab``（CombatCardLayoutHost）作为上下文，
    通过公开接口访问卡片网格、动态槽位与布局容器。
    """

    def arrange_cards(self, tab: CombatCardLayoutHost, cards: Sequence[QWidget]) -> None:
        """将四张卡片排列到 tab.cards_layout。"""
        raise NotImplementedError

    def on_resize(self, tab: CombatCardLayoutHost) -> None:
        """resizeEvent 回调。默认 no-op。"""

    def on_refresh_display(self, tab: CombatCardLayoutHost) -> None:
        """仅全屏保留空的动态增益槽，半屏按实际内容展示。"""
        self.update_dynamic_slots(tab)

    @staticmethod
    def update_dynamic_slots(tab: CombatCardLayoutHost) -> None:
        for widget, name_label, _ in tab.dynamic_bonus_slots():
            widget.setVisible(
                tab.display_mode == DISPLAY_MODE_FULL or bool(name_label.text()))

    def deactivate(self, tab: CombatCardLayoutHost) -> None:
        """离开当前策略前清理其专属布局状态。默认 no-op。"""

    @staticmethod
    def defer_resize_check(tab, callback: Callable[[], None]) -> None:
        """随页面管理延迟检查，页面销毁时取消尚未执行的回调。"""
        timer = QTimer(tab)
        timer.setSingleShot(True)
        timer.timeout.connect(callback)
        timer.timeout.connect(timer.deleteLater)
        timer.start(0)

    # ── 公共工具 ──

    @staticmethod
    def drain_layout(layout) -> None:
        """递归清空布局中的所有子布局。"""
        while layout.count():
            item = layout.takeAt(0)
            if item.layout() is not None:
                CardLayoutStrategy.drain_layout(item.layout())


class FullCardLayout(CardLayoutStrategy):
    """全屏模式：2×2 网格。"""

    def arrange_cards(self, tab: CombatCardLayoutHost, cards: Sequence[QWidget]) -> None:
        self.update_dynamic_slots(tab)
        self.drain_layout(tab.cards_layout)
        for card in cards:
            card.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        attack_card, judgment_card, gain_card, damage_card = cards
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(12)
        grid.addWidget(attack_card, 0, 0)
        grid.addWidget(judgment_card, 1, 0)
        grid.addWidget(gain_card, 0, 1)
        grid.addWidget(damage_card, 1, 1)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        # 卡片以 sizeHint 高度紧凑展示；虚拟行 2 吸收多余空间，
        # 使两行卡片整体靠上，而非按 1:1 拉伸撑高内部行间距。
        grid.setRowStretch(2, 1)
        tab.cards_layout.addLayout(grid)


class HalfCardLayout(CardLayoutStrategy):
    """半屏模式：垂直堆叠 + resize 退化监听。"""

    def arrange_cards(self, tab: CombatCardLayoutHost, cards: Sequence[QWidget]) -> None:
        self.update_dynamic_slots(tab)
        self.drain_layout(tab.cards_layout)
        for card in cards:
            card.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        flow = QVBoxLayout()
        flow.setContentsMargins(0, 0, 0, 0)
        flow.setSpacing(12)
        for card in cards:
            flow.addWidget(card)
        flow.addStretch(1)
        tab.cards_layout.addLayout(flow)

    def on_resize(self, tab: CombatCardLayoutHost) -> None:
        """检查宽度，决定是否切换到退化模式。"""
        self.defer_resize_check(tab, lambda: self._check_compact(tab))

    @staticmethod
    def _check_compact(tab: CombatCardLayoutHost) -> None:
        width = tab.width()
        if width < _COMPACT_THRESHOLD_PX and tab.display_mode == DISPLAY_MODE_HALF:
            compact = HalfCompactCardLayout()
            tab.transition_layout(DISPLAY_MODE_HALF_COMPACT, compact)
            compact._apply(tab)


class HalfCompactCardLayout(CardLayoutStrategy):
    """半屏退化模式：单列网格 + 零值行过滤 + 名称标签对齐。

    仅在 tab.display_mode == "half_compact" 时激活，
    由 HalfCardLayout.on_resize 切换而来。
    """

    def arrange_cards(self, tab: CombatCardLayoutHost, cards: Sequence[QWidget]) -> None:
        # 退化模式不重建卡片外布局，由 HalfCardLayout 负责
        pass

    def on_resize(self, tab: CombatCardLayoutHost) -> None:
        """检查宽度，决定是否从退化模式恢复到半屏完整模式。"""
        self.defer_resize_check(tab, lambda: self._check_recover(tab))

    def on_refresh_display(self, tab: CombatCardLayoutHost) -> None:
        """刷新显示后重新应用退化布局（恢复 + 重应用）。"""
        self.update_dynamic_slots(tab)
        HalfCompactCardLayout._restore_zero_attack_rows(tab)
        HalfCompactCardLayout._restore_grid_normal(tab)
        HalfCompactCardLayout._reset_name_label_widths(tab)
        HalfCompactCardLayout._filter_zero_attack_rows(tab)
        HalfCompactCardLayout._rearrange_grid_compact(tab)
        HalfCompactCardLayout._align_name_labels(tab)

    @staticmethod
    def _check_recover(tab: CombatCardLayoutHost) -> None:
        # resize 使用 singleShot 延迟检查；回调执行前用户可能已切到 full。
        # 过期回调不得把新策略重新覆盖成 half。
        if tab.display_mode != DISPLAY_MODE_HALF_COMPACT:
            return
        width = tab.width()
        if width >= _COMPACT_THRESHOLD_PX + _COMPACT_HYSTERESIS_PX:
            tab.transition_layout(DISPLAY_MODE_HALF, HalfCardLayout())
            HalfCompactCardLayout._restore_zero_attack_rows(tab)
            HalfCompactCardLayout._restore_grid_normal(tab)
            HalfCompactCardLayout._reset_name_label_widths(tab)

    # ── 退化模式专属操作 ──

    def _apply(self, tab: CombatCardLayoutHost) -> None:
        """应用退化布局：过滤零值 + 网格单列 + 标签对齐。"""
        self.update_dynamic_slots(tab)
        self._filter_zero_attack_rows(tab)
        self._rearrange_grid_compact(tab)
        self._align_name_labels(tab)

    def deactivate(self, tab: CombatCardLayoutHost) -> None:
        """离开紧凑策略：恢复标准网格，供 half/full 接管。"""
        self._restore_zero_attack_rows(tab)
        self._restore_grid_normal(tab)
        self._reset_name_label_widths(tab)

    # ── 内部网格重排 ──

    @staticmethod
    def _rearrange_grid_compact(tab: CombatCardLayoutHost) -> None:
        """将所有网格项重排为单列（跳过不可见 widget）。"""
        for grid, items in tab.card_grids():
            for widget, _, _ in items:
                grid.removeWidget(widget)
            grid.setColumnStretch(0, 0)
            grid.setColumnStretch(1, 0)
            new_row = 0
            for widget, _, _ in sorted(items, key=lambda item: (item[1], item[2])):
                # isVisible() 会把祖先容器的隐藏状态算进去：在其它顶层 Tab
                # 切换用户时，所有属性行都会被误判为不可见并永久移出网格。
                # 此处只跳过零值过滤明确 hide 的行，不受祖先显隐影响。
                if widget.isHidden():
                    continue
                grid.addWidget(widget, new_row, 0)
                new_row += 1
            grid.setColumnStretch(0, 1)

    @staticmethod
    def _restore_grid_normal(tab: CombatCardLayoutHost) -> None:
        """恢复所有网格到原始多列布局。"""
        for grid, items in tab.card_grids():
            for widget, _, _ in items:
                grid.removeWidget(widget)
            for widget, row, col in items:
                grid.addWidget(widget, row, col)
            grid.setColumnStretch(0, 1)
            grid.setColumnStretch(1, 1)

    # ── 标签对齐 ──

    @staticmethod
    def _align_name_labels(tab: CombatCardLayoutHost) -> None:
        """对齐所有属性名称标签的宽度以实现右侧数值对齐。"""
        name_labels: list[QLabel] = []
        for _, items in tab.card_grids():
            for widget, _, _ in items:
                name_label = widget.findChild(QLabel, "attrName")
                if name_label is not None:
                    name_labels.append(name_label)
        if not name_labels:
            return
        max_width = max(label.sizeHint().width() for label in name_labels)
        for label in name_labels:
            label.setFixedWidth(max_width)

    @staticmethod
    def _reset_name_label_widths(tab: CombatCardLayoutHost) -> None:
        """恢复所有属性名称标签的自动宽度。"""
        for _, items in tab.card_grids():
            for widget, _, _ in items:
                name_label = widget.findChild(QLabel, "attrName")
                if name_label is not None:
                    name_label.setMinimumWidth(0)
                    name_label.setMaximumWidth(16777215)

    # ── 零值行过滤 ──

    @staticmethod
    def _filter_zero_attack_rows(tab: CombatCardLayoutHost) -> None:
        """隐藏攻击属性中 min 和 max 值都为 0 的行。"""
        items = tab.attack_grid_items
        attack_pairs = [
            ("min_outer", "max_outer"),
            ("min_mingjin", "max_mingjin"),
            ("min_lieshi", "max_lieshi"),
            ("min_pozhu", "max_pozhu"),
            ("min_qiansi", "max_qiansi"),
            ("min_wuxiang", "max_wuxiang"),
        ]
        for i, (min_field, max_field) in enumerate(attack_pairs):
            min_idx = i * 2
            max_idx = i * 2 + 1
            if min_idx >= len(items) or max_idx >= len(items):
                break
            min_widget = items[min_idx][0]
            max_widget = items[max_idx][0]
            min_val = tab.attr_value_label(min_field)
            max_val = tab.attr_value_label(max_field)
            if min_val and max_val:
                try:
                    if float(min_val.text().replace('%', '').replace(',', '')) == 0 and \
                       float(max_val.text().replace('%', '').replace(',', '')) == 0:
                        min_widget.setVisible(False)
                        max_widget.setVisible(False)
                except (ValueError, AttributeError):
                    pass

    @staticmethod
    def _restore_zero_attack_rows(tab: CombatCardLayoutHost) -> None:
        """恢复被隐藏的攻击属性行。"""
        for widget, _, _ in tab.attack_grid_items:
            widget.setVisible(True)
