"""插件使用的宿主运行契约；不依赖 Qt 或具体游戏。"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

from ...core.config.models import HotkeyConfig


@dataclass(frozen=True)
class RuntimeTarget:
    id: str
    name: str
    kind: str
    ready: bool
    selected: bool
    busy: bool
    device_execution: bool = False


@dataclass(frozen=True)
class DailySubmission:
    """日常入口交给投递路由器的通用载荷；不含调度领域字段。"""
    task_id: str
    workflow_config: Any
    username: str
    params_override: dict[str, Any]
    target_id: str
    launch_draft: Any = None


@dataclass(frozen=True)
class BatchSubmission:
    """批量入口交给投递路由器的通用载荷。"""
    batch_group: Any
    draft_snapshot: Any
    users: Any
    units: Any
    rounds: int
    target_id: str
    launch_draft: Any = None


class SubmissionRouter(Protocol):
    """插件接管日常/批量提交的路由器；宿主不感知入队还是直跑。"""
    def is_intercepting(self) -> bool: ...
    def start_action_label(self) -> str: ...
    def requires_connected_target(self) -> bool: ...
    def submit_daily(self, payload: DailySubmission) -> bool: ...
    def submit_batch(self, payload: BatchSubmission) -> bool: ...


@dataclass(frozen=True)
class BatchDraftSnapshot:
    """批量页当前活动配置组与本次草稿的只读副本。"""
    group_id: str
    group: Any
    draft: Any


@dataclass(frozen=True)
class RunSnapshot:
    """宿主当前运行的只读快照；metadata 为只读副本。"""
    owner_id: str
    task_run_id: str
    target_id: str
    username: str
    run_state: str
    lifecycle_active: bool
    metadata: dict[str, Any] = field(default_factory=dict)
    progress: dict[str, Any] | None = None


@dataclass(frozen=True)
class RunStartedEvent:
    owner_id: str
    task_run_id: str
    target_id: str
    username: str
    owner_meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RunFinishedEvent:
    owner_id: str
    task_run_id: str
    target_id: str
    username: str
    status: str
    error: str = ""
    final_user: str = ""
    owner_meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class StopRequestedEvent:
    owner_id: str
    task_run_id: str
    pause_dispatch: bool = True
    owner_meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RunControlChangedEvent:
    owner_id: str
    task_run_id: str
    run_state: str
    lifecycle_active: bool
    owner_meta: dict[str, Any] = field(default_factory=dict)

@dataclass(frozen=True)
class RunProgressEvent:
    owner_id: str
    task_run_id: str
    target_id: str
    username: str
    progress: dict[str, Any] = field(default_factory=dict)
    owner_meta: dict[str, Any] = field(default_factory=dict)


class RunEventListener(Protocol):
    """插件订阅宿主运行事件；所有回调都在 UI 线程执行。

    可选实现 ``on_run_progress(self, event: RunProgressEvent) -> None`` 以接收单任务进度更新。
    """
    def on_run_started(self, event: RunStartedEvent) -> None: ...
    def on_run_finished(self, event: RunFinishedEvent) -> None: ...
    def on_stop_requested(self, event: StopRequestedEvent) -> None: ...
    def on_run_control_changed(self, event: RunControlChangedEvent) -> None: ...


class RuntimeRun(Protocol):
    """现有运行对象的最小访问协议；engine/worker 仍是原对象引用，并非隔离快照。"""
    @property
    def task_run_id(self) -> str: ...
    @property
    def target_id(self) -> str: ...
    @property
    def state(self) -> str: ...
    @property
    def engine(self) -> Any: ...
    @property
    def worker(self) -> Any: ...


class PluginRuntimePort(Protocol):
    """桌面运行接口由 UI 线程调用；外部请求先通过宿主桥转入 UI 线程。"""
    def hotkeys(self) -> HotkeyConfig: ...
    @property
    def current_target_id(self) -> str: ...
    def targets(self) -> tuple[RuntimeTarget, ...]: ...
    def resolve_target(self, target_id: str = "", *, require_ready: bool = True) -> RuntimeTarget: ...
    def prepare_start(self, target_id: str, username: str) -> None: ...
    def select_target(self, target_id: str, *, require_ready: bool = True) -> None: ...
    def run(self, task_run_id: str) -> RuntimeRun | None: ...
    def current_run(self) -> RuntimeRun | None: ...
    def control_run(self, task_run_id: str, action: Literal["stop", "pause", "resume"]) -> None: ...
    def pending_prompt(self, task_run_id: str) -> str | None: ...
    def start_workflow(self, config: Any, username: str, overrides: dict) -> None: ...
    def submit_execution_ex(self, req: Any) -> tuple[bool, str]:
        """提交一次执行并返回 ``(是否成功, 拒绝类别)``。"""
        ...
    def set_submission_router(self, router: SubmissionRouter | None) -> None: ...
    def subscribe_run_events(self, listener: RunEventListener) -> Callable[[], None]:
        """订阅运行事件，返回取消订阅回调。"""
        ...
    def find_workflow_config(self, task_id: str) -> dict[str, Any] | None: ...
    def users_dir(self) -> Path: ...
    def current_batch_draft(self) -> BatchDraftSnapshot | None: ...
    def show_status_message(self, text: str, timeout_ms: int = 4000) -> None: ...
    def open_task_history(self, task_run_id: str = "") -> bool:
        """打开「工具 → 任务历史」；给出 ``task_run_id`` 时定位到该条记录。"""
        ...
    def device_queue_call(
        self,
        target_id: str,
        op: str,
        *,
        timeout: float | None = None,
        **params: Any,
    ) -> dict[str, Any]:
        """向启用设备手势的 Android 目标透传设备离线查询与队列控制指令。

        通信或远端执行失败时抛出 ``AgentOpError`` / ``ValueError`` / ``OSError``；
        成功返回远端 JSON 字典。
        """
        ...
    def current_run_snapshot(self) -> RunSnapshot | None: ...
    def control_current(
        self,
        action: Literal["stop", "soft_stop", "pause", "resume"],
        *,
        pause_dispatch: bool = True,
        target_id: str | None = None,
    ) -> bool | None:
        """控制当前或指定目标运行；``stop`` 时由调用方决定是否同时暂停投递派发。"""
        ...
    def resolve_lane_target(self, preferred: str) -> str: ...
    def is_user_conflicting(
        self,
        username: str,
        *,
        frozen_attributes: Mapping[str, Any] | None = None,
        exclusive_attrs: tuple[str, ...] = (),
    ) -> tuple[bool, str]:
        """探测用户及其展开互斥资源是否正被执行门禁或外部进程占用。"""
        ...
    def pages(self) -> tuple[Any, ...]:
        """桌面左栏的全部页面控件，可能包含其他插件页面；由调用方筛选。"""
        ...
