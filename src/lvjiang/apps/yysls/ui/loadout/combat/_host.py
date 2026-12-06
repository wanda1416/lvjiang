"""CombatAttrsTab Mixin 宿主类型契约（仅用于静态类型检查）。"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import (
        QComboBox,
        QFrame,
        QGridLayout,
        QHBoxLayout,
        QLabel,
        QWidget,
    )

    from ....core.combat.combat_attrs import CombatAttributes
    from .layout_strategies import CardLayoutStrategy

    class _CombatAttrsHost:
        _host: Any
        _preview: bool
        _toolbar_widget: QWidget
        _select_group: QWidget
        _attrs_scroll: QWidget
        _main_layout: QHBoxLayout
        _display_mode: str
        _strategy: CardLayoutStrategy
        _attack_card: QFrame
        _judgment_card: QFrame
        _gain_card: QFrame
        _damage_card: QFrame
        _attack_grid: QGridLayout
        _judgment_grid: QGridLayout
        _gain_grid: QGridLayout
        _damage_grid: QGridLayout
        _attack_grid_items: list[tuple[QWidget, int, int]]
        _judgment_grid_items: list[tuple[QWidget, int, int]]
        _gain_grid_items: list[tuple[QWidget, int, int]]
        _damage_grid_items: list[tuple[QWidget, int, int]]
        _weapon_bonus_slots: list[tuple[QWidget, QLabel, QLabel]]
        _skill_bonus_slots: list[tuple[QWidget, QLabel, QLabel]]
        _attr_labels: dict[str, QLabel]
        _combo_play_style: QComboBox
        _combo_scheme: QComboBox
        _graduation_generation: int
        _graduation_timer: QTimer
        _pending_graduation: Any

        def setMinimumWidth(self, minw: int) -> None: ...
        def setMinimumHeight(self, minh: int) -> None: ...
        def width(self) -> int: ...
        def _apply_attribute_controls_mode(self) -> None: ...
        def _show_attribute_sources(self) -> None: ...
        def _show_judgment_outcomes(self) -> None: ...
        def _get_current_school(self) -> str | None: ...
        def _equipped_snapshot(self) -> dict[str, Any] | None: ...
        def _compute_gongjue_attrs(self) -> CombatAttributes: ...
        def _refresh_play_styles(self) -> None: ...
        def _effective_world_level(self) -> int: ...
        def _get_base_attrs(self) -> CombatAttributes: ...
        def _get_current_gongjue(self) -> str: ...

    _CombatMixinBase = _CombatAttrsHost
else:
    _CombatMixinBase = object
