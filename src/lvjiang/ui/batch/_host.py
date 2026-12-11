"""BatchTab Mixin 宿主类型契约（仅用于静态类型检查）。"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from PyQt6.QtWidgets import (
        QCheckBox,
        QComboBox,
        QFrame,
        QLabel,
        QPushButton,
        QSpinBox,
        QTableWidget,
    )

    class _BatchTabHost:
        _host: Any
        _running: bool
        _draft: Any
        _item: Any
        _params_popup: QFrame | None
        _progress_build: tuple[list[str], list[tuple[str, str]], int, bool]
        _progress_row_index: dict[Any, Any]
        _progress_row_context: dict[Any, Any]
        _progress_task_plan: dict[tuple[int, str], Any]
        _visible_run_id: str | None
        _script_order: list[str]
        _user_order: list[str]
        _run_progress: Any
        _start_feedback: Any

        _progress_table: QTableWidget
        _round_prev_btn: QPushButton
        _round_label: QLabel
        _round_next_btn: QPushButton
        _round_latest_btn: QPushButton
        _btn_run: QPushButton
        _btn_pause_resume: QPushButton
        _script_list: Any
        _btn_script_all: QPushButton
        _btn_script_invert: QPushButton
        _config_combo: QComboBox
        _btn_user_all: QPushButton
        _btn_user_invert: QPushButton
        _user_list: Any
        _rounds_spin: QSpinBox
        _unattended_check: QCheckBox
        _allow_portrait_check: QCheckBox
        _lifecycle_panel: Any

        def _set_progress_column_widths(self) -> None: ...
        def _checked_scripts(self) -> list[Any]: ...
        def _ensure_unit_profile_key(self) -> str: ...
        def _flush_lifecycle_params(self) -> None: ...
        def _get_enabled_usernames(self) -> list[str]: ...
        def _refresh_config_combo(self) -> None: ...
        def _refresh_group_contents(self) -> None: ...
        def _refresh_script_list(self) -> None: ...
        def _refresh_task_params_page(self) -> None: ...
        def current_rounds(self) -> int: ...

    _BatchTabMixinBase = _BatchTabHost
else:
    _BatchTabMixinBase = object
