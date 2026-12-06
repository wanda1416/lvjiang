"""主窗口连接目标注册表。

连接和执行是两个正交状态：注册表可以同时保留一个窗口与多台 Android
设备，``active_target_id`` 只表示下一次自动化使用哪一个目标。
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast

from ...core.android.target_id import (
    android_target_id as android_target_id,
)
from ...core.android.target_id import (
    is_local_emulator_transport as is_local_emulator_transport,
)
from ...i18n import tr

if TYPE_CHECKING:
    import numpy as np

    from ...core.android.agent import AgentClient
    from ...core.android.device import AdbDevice
    from ...core.input.base import InputBackend
    from ...core.input.capture_base import CaptureBackend


class ConnectionBridge(Protocol):
    """主窗口 ADB/画面流重连信号桥的最小契约。"""

    def notify_lost(self, error_msg: str, device: Any = None) -> None: ...

    def notify_restored(self) -> None: ...

    def notify_stream_lost(self, kind: str, detail: str) -> None: ...

    def deleteLater(self) -> None: ...

TargetKind = Literal["windows", "adb"]
WINDOW_TARGET_ID = "window"


def window_target_label(window: dict[str, Any] | None) -> str:
    """窗口目标的默认名称：`WINDOWS:<pid>`。

    PID 与 Android 展示的 transport serial 一样，是用户可以直接核对的当前连接端；
    HWND 仍保留在窗口绑定中供截图、输入和有效性检查使用，不暴露为目标名称。
    """
    pid = (window or {}).get("pid")
    return f"WINDOWS:{int(pid)}" if pid else tr("游戏窗口")


@dataclass
class WindowConnectionDraft:
    """下一次定位窗口采用的连接参数。"""

    background_input: bool = False
    background_capture: bool = False


@dataclass
class AndroidConnectionDraft:
    """下一次连接 Android 设备采用的连接参数。"""

    capture_method: str = "screencap"
    device_execution: bool = False


@dataclass
class LaunchDraft:
    """某个执行目标在当前连接会话中的待运行编辑态。"""

    username: str | None = None
    workflow_id: str = ""
    environment: str = ""
    layout: str = ""
    plan_id: str = ""
    reference_space: str = ""
    parameters: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ResourceBinding:
    generation: int
    capture: CaptureBackend | None
    input_ctrl: InputBackend | None
    device: AdbDevice | None
    window: dict[str, Any] | None
    resume_event: threading.Event | None


class TargetHandle:
    """任务持有的稳定 I/O 句柄，重连只替换内部绑定。"""

    def __init__(self, target: "ExecutionTarget") -> None:
        self._lock = threading.RLock()
        self._binding = ResourceBinding(
            1, target.capture, target.input_ctrl, target.device,
            dict(target.window) if target.window is not None else None,
            target.resume_event,
        )
        self._bind_target_resources(target)

    def _bind_target_resources(self, target: "ExecutionTarget") -> None:
        for resource in (target.input_ctrl, target.capture):
            bind = getattr(resource, "bind_target_handle", None)
            if callable(bind):
                bind(self)

    def binding(self) -> ResourceBinding:
        with self._lock:
            return self._binding

    def rebind(self, target: "ExecutionTarget") -> ResourceBinding:
        with self._lock:
            self._binding = ResourceBinding(
                self._binding.generation + 1,
                target.capture, target.input_ctrl, target.device,
                dict(target.window) if target.window is not None else None,
                target.resume_event,
            )
            self._bind_target_resources(target)
            return self._binding

    def update_window(self, window: dict[str, Any]) -> ResourceBinding:
        """更新同一窗口目标的几何信息，不改变资源代际。"""
        with self._lock:
            current = dict(self._binding.window or {})
            current.update(window)
            self._binding = ResourceBinding(
                self._binding.generation,
                self._binding.capture,
                self._binding.input_ctrl,
                self._binding.device,
                current,
                self._binding.resume_event,
            )
            return self._binding


class _ResourceProxy:
    """在每次属性/方法访问边界解析当前资源。"""

    def __init__(self, handle: TargetHandle, field_name: str) -> None:
        object.__setattr__(self, "_handle", handle)
        object.__setattr__(self, "_field_name", field_name)

    def _resource(self):
        resource = getattr(
            object.__getattribute__(self, "_handle").binding(),
            object.__getattribute__(self, "_field_name"),
        )
        if resource is None:
            raise RuntimeError("执行目标当前没有可用资源")
        return resource

    def __getattr__(self, name: str):
        return getattr(self._resource(), name)

    def __setattr__(self, name: str, value) -> None:
        setattr(self._resource(), name, value)


@dataclass(frozen=True)
class ExecutionTargetSnapshot:
    """一次自动化冻结的目标资源；UI 后续状态变化不能替换这些引用。"""

    id: str
    kind: TargetKind
    display_name: str
    capture: CaptureBackend
    input_ctrl: InputBackend
    input_kind: str
    window: dict[str, Any] | None
    device: AdbDevice | None
    resume_event: threading.Event | None
    handle: TargetHandle


@dataclass
class ExecutionTarget:
    """一个已经建立、可供执行选择的目标。"""

    id: str
    kind: TargetKind
    display_name: str
    status: str = "connected"
    capture: CaptureBackend | None = None
    input_ctrl: InputBackend | None = None
    input_kind: str = ""
    window: dict[str, Any] | None = None
    device: AdbDevice | None = None
    agent: AgentClient | None = None
    serial: str = ""
    width: int = 0
    height: int = 0
    capture_method: str = ""
    streaming: bool = False
    resume_event: threading.Event | None = None
    connection_bridge: ConnectionBridge | None = None
    last_capture: np.ndarray | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    launch_draft: LaunchDraft | None = None
    handle: TargetHandle | None = None

    @property
    def ready(self) -> bool:
        return self.status == "connected" and self.capture is not None \
            and self.input_ctrl is not None

    def snapshot(self) -> ExecutionTargetSnapshot:
        handle = self.handle or TargetHandle(self)
        self.handle = handle
        binding = handle.binding()
        return ExecutionTargetSnapshot(
            id=self.id,
            kind=self.kind,
            display_name=self.display_name,
            capture=cast("CaptureBackend", _ResourceProxy(handle, "capture")),
            input_ctrl=cast("InputBackend", _ResourceProxy(handle, "input_ctrl")),
            input_kind=self.input_kind,
            window=dict(self.window) if self.window is not None else None,
            device=cast("AdbDevice", _ResourceProxy(handle, "device")) if binding.device is not None else None,
            resume_event=binding.resume_event,
            handle=handle,
        )


class ExecutionTargetRegistry:
    """保存一个窗口目标和任意数量的 Android 目标。"""

    def __init__(self) -> None:
        self._targets: dict[str, ExecutionTarget] = {}
        self.active_target_id: str | None = None

    def all(self) -> list[ExecutionTarget]:
        window = self._targets.get(WINDOW_TARGET_ID)
        devices = sorted(
            (target for target in self._targets.values()
             if target.kind == "adb"),
            key=lambda target: (target.display_name.casefold(), target.id),
        )
        return ([window] if window is not None else []) + devices

    def get(self, target_id: str | None) -> ExecutionTarget | None:
        if not target_id:
            return None
        return self._targets.get(target_id)

    def active(self) -> ExecutionTarget | None:
        return self.get(self.active_target_id)

    def put(self, target: ExecutionTarget) -> ExecutionTarget | None:
        """登记目标，返回同 ID 的旧目标；首个目标自动成为执行目标。"""
        if target.kind == "windows" and target.id != WINDOW_TARGET_ID:
            raise ValueError("窗口目标必须使用固定 ID")
        old = self._targets.get(target.id)
        if old is not None and target.launch_draft is None:
            target.launch_draft = old.launch_draft
        if old is not None and old.handle is not None:
            target.handle = old.handle
            target.handle.rebind(target)
        elif target.handle is None:
            target.handle = TargetHandle(target)
        self._targets[target.id] = target
        if self.active_target_id is None:
            self.active_target_id = target.id
        return old

    def select(self, target_id: str) -> ExecutionTarget:
        target = self._targets.get(target_id)
        if target is None:
            raise KeyError(target_id)
        self.active_target_id = target_id
        return target

    def remove(self, target_id: str) -> ExecutionTarget | None:
        removed = self._targets.pop(target_id, None)
        if self.active_target_id == target_id:
            remaining = self.all()
            self.active_target_id = remaining[0].id if remaining else None
        return removed

    def device(self, serial: str) -> ExecutionTarget | None:
        """按当前 transport serial 查找已连接目标。"""
        return next(
            (target for target in self._targets.values()
             if target.kind == "adb" and target.serial == serial),
            None,
        )
