"""自适应布局 Mix-in —— 委托策略对象处理模式差异。

职责：
- 持有当前 CardLayoutStrategy 实例（self._strategy）
- set_embedded_mode：创建对应策略 + 可见性控制
- resizeEvent：委托策略处理
- 对外暴露的方法全部委托给 self._strategy

模式分支集中在策略类中，修改一个模式不影响其他模式。
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from ._host import _CombatMixinBase
from .layout_strategies import (
    DISPLAY_MODE_FULL,
    DISPLAY_MODE_HALF,
    DISPLAY_MODE_HALF_COMPACT,
    CardLayoutStrategy,
    FullCardLayout,
    HalfCardLayout,
)

if TYPE_CHECKING:
    from PyQt6.QtWidgets import QGridLayout, QHBoxLayout, QLabel, QWidget

__all__ = [
    "CombatLayoutMixin",
    "DISPLAY_MODE_FULL",
    "DISPLAY_MODE_HALF",
    "DISPLAY_MODE_HALF_COMPACT",
]


class CombatLayoutMixin(_CombatMixinBase):
    """自适应布局 Mix-in（薄委托层）。

    需要主类提供：
    - self._display_mode: str
    - self._strategy: CardLayoutStrategy
    - self._main_layout: QHBoxLayout
    - self._attack_card, self._judgment_card, self._gain_card, self._damage_card
    - self._attack_grid_items, self._judgment_grid_items, etc.
    - self._attr_labels: dict[str, QLabel]
    - self._toolbar_widget, self._attrs_scroll, self._select_group（可见性控制）
    """

    _strategy: CardLayoutStrategy  # 主类 __init__ 中初始化

    # ── 模式切换 ─────────────────────────────────────────────

    def set_embedded_mode(self, mode: str) -> None:
        """Adapt the reusable content for loadout sidebar/half/full modes.

        Args:
            mode: "sidebar" / "half" / "full"
        """
        # sidebar 仅控制可见性，不改变 _display_mode 也不重排布局
        self._toolbar_widget.setVisible(False)
        collapsed = mode == "sidebar"
        # preview 实例只负责展示四组战斗属性卡片；“当前属性”、编辑和
        # 新建属于备战方案编辑上下文。构造时虽已隐藏，随后切换 full/half
        # 不能再把这组控件显示出来。
        self._select_group.setVisible(
            not collapsed and not getattr(self, "_preview", False))
        self._attrs_scroll.setVisible(not collapsed)
        self.setMinimumWidth(0)
        self.setMinimumHeight(0)

        if collapsed:
            return

        old_strategy = self._strategy

        # 创建新策略
        if mode == "full":
            self._display_mode = DISPLAY_MODE_FULL
            self._strategy = FullCardLayout()
        else:
            self._display_mode = DISPLAY_MODE_HALF
            self._strategy = HalfCardLayout()

        # 由旧策略自行清理专属状态；控制层不感知 compact 内部细节。
        old_strategy.deactivate(self)

        # 排列卡片
        cards = (
            self._attack_card, self._judgment_card,
            self._gain_card, self._damage_card,
        )
        self._strategy.arrange_cards(self, cards)
        self._apply_attribute_controls_mode()

    # ── 供策略对象消费的公开布局接口 ────────────────────────

    @property
    def display_mode(self) -> str:
        return self._display_mode

    def transition_layout(self, mode: str, strategy: CardLayoutStrategy) -> None:
        """由布局策略触发的状态切换入口，避免策略直接写私有成员。"""
        self._display_mode = mode
        self._strategy = strategy

    @property
    def cards_layout(self) -> QHBoxLayout:
        return self._main_layout

    def card_grids(
        self,
    ) -> tuple[tuple[QGridLayout, list[tuple[QWidget, int, int]]], ...]:
        return (
            (self._attack_grid, self._attack_grid_items),
            (self._judgment_grid, self._judgment_grid_items),
            (self._gain_grid, self._gain_grid_items),
            (self._damage_grid, self._damage_grid_items),
        )

    def dynamic_bonus_slots(self) -> tuple[tuple[QWidget, QLabel, QLabel], ...]:
        return (*self._weapon_bonus_slots, *self._skill_bonus_slots)

    @property
    def attack_grid_items(self) -> list[tuple[QWidget, int, int]]:
        return self._attack_grid_items

    def attr_value_label(self, field: str) -> QLabel | None:
        return self._attr_labels.get(field)

    # ── resizeEvent：委托策略 ────────────────────────────────

    def resizeEvent(self, event) -> None:
        """响应宽度变化，委托策略处理。"""
        super().resizeEvent(event)  # type: ignore[misc]
        self._strategy.on_resize(self)
