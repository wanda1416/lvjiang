"""AutoTuningWorkflow Mixin 宿主类型契约（仅用于静态类型检查）。"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from lvjiang.apps.yysls.core.equip_parser import EquipmentData

    class _AutoTuningHost:
        MAX_AFFIX: int
        WEAPON_SLOTS: list[str]
        ARMOR_SLOTS: list[str]

        equipment_session: Any
        judge: Any
        ctx: Any
        engine: Any
        recorder: Any
        resetter: Any
        stone_stock: Any
        executor: Any
        route_strategy: Any

        @property
        def is_stopped(self) -> bool: ...

        def _workflow_config(self) -> dict[str, Any]: ...
        def emit_operation(self, phase: str, message: str, **details: Any) -> None: ...
        def emit_progress(self, signal_name: str, *args: Any) -> None: ...
        def _emit_operation(self, phase: str, message: str, **details: Any) -> None: ...
        def _emit_progress(self, signal_name: str, *args: Any) -> None: ...
        def _emit_assessment(
            self,
            potential: dict[str, Any],
            expect: str | None,
            stage: str = ...,
        ) -> None: ...
        def _recycle_current(
            self,
            equip_data: EquipmentData,
            detail_scene: str,
            stage: str,
            reason: str,
            report: dict[str, Any] | None = ...,
            current_affix_count: int | None = ...,
        ) -> Any: ...

    _AutoTuningMixinBase = _AutoTuningHost
else:
    _AutoTuningMixinBase = object
