"""EquipStatusTab Mixin 宿主类型契约（仅用于静态类型检查）。"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from PyQt6.QtWidgets import (
        QComboBox,
        QGridLayout,
        QLabel,
        QMenu,
        QPushButton,
        QToolButton,
        QWidget,
    )

    class _EquipStatusHost:
        _host: Any
        _inv: Any
        _equipped: dict[str, Any]
        _bag_items: dict[Any, Any]
        _mock_items: dict[Any, Any]
        _slot_cards: dict[str, Any]
        _grid: QGridLayout
        _display_params: dict[str, Any]
        _batch_copy_mode: bool
        _batch_selected_fps: set[str]
        _batch_target_users: set[str]
        _selected_slot: str | None
        _filters_collapsed: bool
        _user_filters_stale: bool

        _source_filter: QComboBox
        _type_filter: QComboBox
        _quality_filter: QComboBox
        _status_filter: QComboBox
        _sort_filter: QComboBox
        _scan_time_filter: QComboBox
        _level_filter: Any
        _affix_filter: Any
        _filter_widget: QWidget
        _advanced_filter_widget: QWidget
        _filter_collapse_button: QToolButton
        _batch_copy_widget: QWidget
        _slot_container: QWidget
        _slot_separator: QWidget
        _copy_targets_menu: QMenu
        _batch_selected_label: QLabel
        _btn_batch_select_all: QPushButton
        _btn_copy_targets: QPushButton
        _btn_confirm_batch_copy: QPushButton
        _btn_batch_copy: QPushButton
        _btn_delete_filtered: QPushButton

        def _rebuild_grid(self) -> None: ...
        def _update_source_actions(self) -> None: ...
        def _collect_filtered_cards(self) -> list[Any]: ...
        def _exit_batch_copy_mode(self, *, rebuild: bool = True) -> None: ...
        def _require_inventory(self) -> Any: ...
        def _sync_inv(self, *, notify: bool = False) -> None: ...
        def _get_current_school(self) -> str: ...
        def _get_plan_weapon_type(self, slot_key: str) -> str | None: ...
        def _toggle_batch_card(self, fp: str, selected: bool) -> None: ...
        def _on_equip_requested(
            self, equip_data: dict[str, Any], group_key: str
        ) -> Any: ...
        def _on_edit_requested(
            self, equip_data: dict[str, Any], group_key: str
        ) -> Any: ...
        def _on_delete_requested(
            self, equip_data: dict[str, Any], group_key: str
        ) -> Any: ...
        def _on_copy_requested(
            self, equip_data: dict[str, Any], group_key: str
        ) -> Any: ...
        def _on_lock_requested(self, item: Any, locked: bool) -> None: ...
        def _on_properties_requested(self, item: Any) -> None: ...
        def _on_bag_dingyin_requested(
            self, equip_data: dict[str, Any], kind: str
        ) -> None: ...

    _EquipMixinBase = _EquipStatusHost
else:
    _EquipMixinBase = object
