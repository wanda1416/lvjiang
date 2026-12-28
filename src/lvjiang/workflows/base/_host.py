"""BaseWorkflow Mixin 的宿主类型契约（仅用于静态检查，运行期退化为 object）。"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ...core.config import DelayParam, InputSimConfig
    from ...core.input.base import InputBackend
    from ...core.input.capture_base import CaptureBackend
    from ...core.layout.models import Layout, Point, Region
    from ...core.ocr.engine import OCREngine
    from ...core.recognizers import ReferenceRecognizer

    class _BaseWorkflowHost:
        _capture: CaptureBackend
        _ocr: OCREngine
        _input: InputBackend
        _layout: Layout
        _input_sim: InputSimConfig
        _delay_params: dict[str, DelayParam]
        _window_left: int
        _window_top: int
        _stop_check: Callable[[], bool]
        _rng: Any
        @property
        def reference_recognizer(self) -> ReferenceRecognizer: ...

        def _region_to_screen(self, region: Region, jitter: bool = True) -> tuple[int, int]: ...
        def _point_to_screen(self, point: Point, jitter: bool = True) -> tuple[int, int]: ...
        def _ratio_point_to_screen(
            self,
            cx_ratio: float,
            cy_ratio: float,
            r_ratio: float,
            *,
            jitter: bool = True,
            clamp_to_canvas: bool = False,
        ) -> tuple[int, int]: ...
        def _ratio_to_screen(self, cx_ratio: float, cy_ratio: float) -> tuple[int, int]: ...
        def _invalidate_align(self, scene_key: str, panel_key: str) -> None: ...
        def _find_panel(self, scene_key: str, panel_key: str) -> Any: ...

    _BaseWorkflowMixinBase = _BaseWorkflowHost
else:
    _BaseWorkflowMixinBase = object
