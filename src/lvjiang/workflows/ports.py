"""工作流实现可依赖的通用结构化能力接口。"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from lvjiang.core.layout.models import Region


class SubcallEnginePort(Protocol):
    """调用已加载 DSL 子流程所需的最小引擎能力。"""

    run_env: str

    def load_subcalls(self, wf_path: Any, *, validate_refs: bool = True) -> None: ...

    def call_subcall(self, name: str, args: list | None = None) -> Any: ...


class SceneAutomationPort(Protocol):
    """场景型工作流常用的输入、等待和识别能力。"""

    def click_region(self, scene_key: str, field_key: str, **kwargs) -> Any: ...

    def wait_stable(self, timeout: float | str) -> Any: ...

    def wait_delay(self, delay_name: str) -> Any: ...

    def ocr_scene_by(
        self,
        scene_key: str,
        field_keys: list[str],
        target_value: Any,
        mode: str,
        min_confidence: float | None = None,
    ) -> str: ...

    def ocr_scene(
        self,
        scene_key: str,
        field_keys: list[str] | None = None,
        min_confidence: float | None = None,
        regions_override: list[Region] | None = None,
        cleaning_group: str | None = None,
    ) -> dict[str, str]: ...

    def press(self, key: str, wait: str | None = "step_interval") -> Any: ...


class ProfilePort(Protocol):
    """工作流读写用户 Profile 与历史聚合的统一拦截端口。

    未注入（None）时内置函数直通 core.profile 默认实现；录制模式可包一层
    RecordingProfilePort 记录启动快照与历史聚合返回值，离线模拟可注入
    隔离内存/临时库实现而不触碰真实用户数据。
    """

    def get(self, username: str, key: str) -> float | str | None: ...

    def is_locked(self, username: str, key: str) -> bool: ...

    def set_value(
        self, username: str, key: str, value: Any, source: str,
    ) -> float | str: ...

    def observe(
        self, username: str, key: str, value: Any, source: str,
    ) -> dict[str, Any]: ...

    def inc(
        self, username: str, key: str, delta: float, source: str,
    ) -> float: ...

    def model_type(self, key: str) -> str: ...

    def declare(
        self, model_type: str, key: str, definition: dict[str, Any],
    ) -> dict[str, Any]: ...

    def read_all(self, username: str) -> dict[str, Any]: ...

    def cap(self, key: str) -> int | float: ...

    def history_aggregate(
        self,
        username: str,
        key: str,
        operation: str = "sum",
        source: str | None = None,
        change_types: Any = None,
        direction: str = "all",
        period: str | None = None,
    ) -> float: ...
