"""无 UI 统一并发拦截层（ExecutionRequest 与 ExecutionGate）。"""
from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Literal

from ...core.access import (
    AccessDeniedError,
    acquire_target,
    acquire_user_resources,
    is_user_resources_held,
    user_resource_lock_keys,
)


def windows_target_lock_key(
    *,
    background_mode: bool,
    pid: int | None = None,
    hwnd: int | None = None,
) -> str:
    """计算 Windows 目标的跨进程锁键：后台锁进程，前台锁机器桌面。"""
    if not background_mode:
        return "windows:desktop"
    if pid:
        return f"windows:pid:{int(pid)}"
    if hwnd:
        return f"windows:hwnd:{int(hwnd)}"
    return "windows:desktop"


def resolve_target_lock_key(
    target_kind: str,
    target_id: str,
    *,
    background_mode: bool = False,
    window: dict[str, Any] | None = None,
) -> str:
    """将逻辑执行目标映射为跨进程 ``target_lease`` 锁键。"""
    if target_kind == "adb":
        return target_id
    if target_kind == "windows":
        win = window or {}
        return windows_target_lock_key(
            background_mode=background_mode,
            pid=win.get("pid"),
            hwnd=win.get("hwnd"),
        )
    return target_id


@dataclass(frozen=True)
class ExecutionRequest:
    """全仓唯一自动化执行提交契约。"""

    kind: Literal["task", "batch", "implementation", "auxiliary", "hook"]
    target_id: str
    username: str = ""
    task_id: str = ""
    batch_spec: Any = None
    params_override: dict[str, Any] = field(default_factory=dict)
    unattended: bool = False
    allow_portrait: bool = False
    mode: Literal["production", "debug_test"] = "production"
    source: Literal["direct", "flow", "cli", "debug", "mcp"] = "direct"
    busy_policy: Literal["reject", "wait"] = "reject"
    target_kind: str = ""
    target_label: str = ""
    target_lock_key: str = ""
    users_dir: Path | None = None
    frozen_attributes: dict[str, str] | None = None
    exclusive_attrs: tuple[str, ...] = ()
    label: str = ""
    flow_config: Any = None
    impl_name: str = ""
    configure: Any = None
    history_params: Any = None
    prechecked_device_busy: bool = False
    lifecycle: Any = None
    #: 生命周期 hook：直接按工作流名执行一次 DSL 工作流（不写任务历史）。
    hook_wf: str = ""
    # 通用运行属主：空或 "direct" 表示左区直跑，插件派发时传插件 ID。
    owner_id: str = ""
    owner_running_label: str = ""
    owner_control_hint: str = ""
    owner_meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RunOwner:
    """通用运行属主：宿主只搬运，不解析插件内部结构。"""

    owner_id: str = ""
    running_label: str = ""
    control_hint: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def is_direct(self) -> bool:
        return not self.owner_id or self.owner_id == "direct"

    @classmethod
    def from_request(cls, req: ExecutionRequest) -> "RunOwner":
        return cls(
            owner_id=str(getattr(req, "owner_id", "") or ""),
            running_label=str(getattr(req, "owner_running_label", "") or ""),
            control_hint=str(getattr(req, "owner_control_hint", "") or ""),
            meta=dict(getattr(req, "owner_meta", {}) or {}),
        )


class GateDenial(str, Enum):
    NONE = ""
    TARGET_BUSY = "target_busy"
    USER_BUSY = "user_busy"
    PARALLEL_DISABLED = "parallel_disabled"
    LV1_REQUIRED = "lv1_required"
    RESUME_BLOCKED = "resume_blocked"

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True)
class GateDecision:
    allowed: bool
    denial_code: GateDenial = GateDenial.NONE
    reason: str = ""
    conflict_source: str = ""
    conflicting_lease_id: str = ""
    conflicting_target_id: str = ""


@dataclass
class GateLease:
    lease_id: str
    target_id: str
    target_lock_key: str
    username: str
    mode: str
    source: str
    label: str = ""
    users_dir: Path | None = None
    paused: bool = False
    target_lease: Any = None
    user_lease: Any = None
    borrowed_target_from: str = ""
    borrowed_user_from: str = ""
    preempted_during_pause: bool = False
    resource_keys: frozenset[str] = field(default_factory=frozenset)


class ExecutionGate:
    """无 UI 统一执行门禁：协调进程内槽位、跨进程锁、暂停放行与恢复抢占复检。"""

    def __init__(
        self,
        *,
        parallel_enabled: bool = True,
        lv1_check: Callable[[], bool] | None = None,
        lock_dir: Path | None = None,
    ) -> None:
        self._parallel_enabled = parallel_enabled
        self._lv1_check = lv1_check
        self._lock_dir = lock_dir
        self._leases: dict[str, GateLease] = {}
        self._lock = threading.RLock()

    def _active_conflict(
        self,
        *,
        target_id: str,
        target_lock_key: str,
        username: str,
        resource_keys: frozenset[str] = frozenset(),
        exclude_lease_id: str = "",
    ) -> tuple[GateDenial, str, GateLease] | None:
        for other in self._leases.values():
            if other.lease_id == exclude_lease_id or other.paused:
                continue
            if target_id and other.target_id == target_id:
                return (
                    GateDenial.TARGET_BUSY,
                    f"执行目标正在被「{other.label or other.source}」占用",
                    other,
                )
            if target_lock_key and other.target_lock_key == target_lock_key:
                return (
                    GateDenial.TARGET_BUSY,
                    f"执行目标正在被「{other.label or other.source}」占用",
                    other,
                )
            if username and other.username == username:
                return (
                    GateDenial.USER_BUSY,
                    f"用户「{username}」正在执行任务，请稍后重试",
                    other,
                )
            if resource_keys and other.resource_keys and (other.resource_keys & resource_keys):
                return (
                    GateDenial.USER_BUSY,
                    f"用户「{username}」关联的互斥资源正在被「{other.label or other.source}」占用",
                    other,
                )
        return None

    def try_acquire(
        self,
        req: ExecutionRequest,
        *,
        acquire_user_lock: bool = True,
    ) -> tuple[GateDecision, GateLease | None]:
        """非阻塞尝试获取门禁槽位与跨进程锁（固定 ``target -> user`` 无死锁顺序）。"""
        lock_key = req.target_lock_key or req.target_id
        req_resource_keys = (
            frozenset(user_resource_lock_keys(
                req.username,
                users_dir=req.users_dir,
                frozen_attributes=req.frozen_attributes,
                exclusive_attrs=req.exclusive_attrs,
            ))
            if req.username
            else frozenset()
        )
        with self._lock:
            conflict = self._active_conflict(
                target_id=req.target_id,
                target_lock_key=lock_key,
                username=req.username,
                resource_keys=req_resource_keys,
            )
            if conflict is not None:
                code, reason, other = conflict
                return (
                    GateDecision(
                        allowed=False,
                        denial_code=code,
                        reason=reason,
                        conflict_source=other.source,
                        conflicting_lease_id=other.lease_id,
                        conflicting_target_id=other.target_id,
                    ),
                    None,
                )

            if req.mode == "production":
                other_prod = next(
                    (
                        other
                        for other in self._leases.values()
                        if not other.paused and other.mode == "production"
                    ),
                    None,
                )
                if other_prod is not None:
                    if not self._parallel_enabled:
                        return (
                            GateDecision(
                                allowed=False,
                                denial_code=GateDenial.PARALLEL_DISABLED,
                                reason="多目标运行尚未开放，当前仍保持单任务限制",
                                conflict_source=other_prod.source,
                                conflicting_lease_id=other_prod.lease_id,
                                conflicting_target_id=other_prod.target_id,
                            ),
                            None,
                        )
                    if self._lv1_check is not None and not self._lv1_check():
                        return (
                            GateDecision(
                                allowed=False,
                                denial_code=GateDenial.LV1_REQUIRED,
                                reason="同时运行多个执行目标需要激活 Lv1，请在设置的「功能激活」中激活",
                                conflict_source=other_prod.source,
                                conflicting_lease_id=other_prod.lease_id,
                                conflicting_target_id=other_prod.target_id,
                            ),
                            None,
                        )

            paused_target_owner = next(
                (
                    other
                    for other in self._leases.values()
                    if other.paused
                    and lock_key
                    and other.target_lock_key == lock_key
                    and other.target_lease is not None
                ),
                None,
            )
            paused_user_owner = (
                next(
                    (
                        other
                        for other in self._leases.values()
                        if other.paused
                        and req.username
                        and other.username == req.username
                        and other.user_lease is not None
                        and req_resource_keys <= other.resource_keys
                    ),
                    None,
                )
                if acquire_user_lock and req.username
                else None
            )

            t_lease: Any = None
            borrowed_target_from = ""
            if lock_key:
                if paused_target_owner is not None:
                    borrowed_target_from = paused_target_owner.lease_id
                else:
                    try:
                        t_lease = acquire_target(
                            lock_key,
                            label=req.target_label or req.target_id or lock_key,
                            lock_dir=self._lock_dir,
                        )
                    except AccessDeniedError as exc:
                        return (
                            GateDecision(
                                allowed=False,
                                denial_code=GateDenial.TARGET_BUSY,
                                reason=str(exc),
                                conflict_source="external",
                                conflicting_target_id=req.target_id,
                            ),
                            None,
                        )

            u_lease: Any = None
            borrowed_user_from = ""
            if acquire_user_lock and req.username:
                if paused_user_owner is not None:
                    borrowed_user_from = paused_user_owner.lease_id
                else:
                    try:
                        u_lease = acquire_user_resources(
                            req.username,
                            users_dir=req.users_dir,
                            frozen_attributes=req.frozen_attributes,
                            exclusive_attrs=req.exclusive_attrs,
                        )
                    except AccessDeniedError as exc:
                        if t_lease is not None:
                            t_lease.release()
                        return (
                            GateDecision(
                                allowed=False,
                                denial_code=GateDenial.USER_BUSY,
                                reason=str(exc),
                                conflict_source="external",
                            ),
                            None,
                        )

            for other in self._leases.values():
                if not other.paused:
                    continue
                if (
                    (req.target_id and other.target_id == req.target_id)
                    or (lock_key and other.target_lock_key == lock_key)
                    or (req.username and other.username == req.username)
                    or bool(req_resource_keys and other.resource_keys and (other.resource_keys & req_resource_keys))
                ):
                    other.preempted_during_pause = True

            lease = GateLease(
                lease_id=uuid.uuid4().hex,
                target_id=req.target_id,
                target_lock_key=lock_key,
                username=req.username,
                mode=req.mode,
                source=req.source,
                label=req.label or req.task_id or req.impl_name or req.source,
                users_dir=req.users_dir,
                target_lease=t_lease,
                user_lease=u_lease,
                borrowed_target_from=borrowed_target_from,
                borrowed_user_from=borrowed_user_from,
                resource_keys=req_resource_keys,
            )
            self._leases[lease.lease_id] = lease
            return GateDecision(allowed=True), lease

    def acquire_wait(
        self,
        req: ExecutionRequest,
        *,
        acquire_user_lock: bool = True,
        wait_timeout: float = 0.0,
        poll_interval: float = 0.5,
        stop_event: threading.Event | None = None,
        on_wait: Callable[[str], None] | None = None,
        wait_step: Callable[[threading.Event | None, float], bool] | None = None,
    ) -> tuple[GateDecision, GateLease | None]:
        """按 ``busy_policy`` 获取门禁：``wait`` 时轮询等待直到空闲、取消或超时。"""
        deadline = time.monotonic() + wait_timeout if wait_timeout > 0 else 0.0
        announced = ""

        def _sleep(seconds: float) -> bool:
            if wait_step is not None:
                return bool(wait_step(stop_event, seconds))
            if stop_event is None:
                time.sleep(seconds)
                return False
            return stop_event.wait(timeout=seconds)

        while True:
            if stop_event is not None and stop_event.is_set():
                return (
                    GateDecision(
                        allowed=False,
                        denial_code=GateDenial.TARGET_BUSY,
                        reason="运行已中断",
                        conflict_source="interrupted",
                    ),
                    None,
                )
            decision, lease = self.try_acquire(
                req, acquire_user_lock=acquire_user_lock,
            )
            if decision.allowed or lease is not None:
                return decision, lease
            if req.busy_policy != "wait" or decision.denial_code not in {
                GateDenial.TARGET_BUSY,
                GateDenial.USER_BUSY,
            }:
                return decision, None
            if deadline and time.monotonic() >= deadline:
                return (
                    GateDecision(
                        allowed=False,
                        denial_code=decision.denial_code,
                        reason="等待设备或用户空闲超时",
                        conflict_source="timeout",
                        conflicting_lease_id=decision.conflicting_lease_id,
                        conflicting_target_id=decision.conflicting_target_id,
                    ),
                    None,
                )
            if on_wait is not None and decision.reason and decision.reason != announced:
                announced = decision.reason
                on_wait(decision.reason)
            if _sleep(poll_interval):
                return (
                    GateDecision(
                        allowed=False,
                        denial_code=GateDenial.TARGET_BUSY,
                        reason="运行已中断",
                        conflict_source="interrupted",
                    ),
                    None,
                )

    def mark_paused(self, lease_id: str) -> None:
        """将租约标记为已暂停（保留底层跨进程锁，允许同进程暂停期其他任务通过）。"""
        with self._lock:
            lease = self._leases.get(lease_id)
            if lease is not None:
                lease.paused = True

    def try_resume(self, lease_id: str) -> GateDecision:
        """恢复前复检：若暂停期间启动的新任务/辅助操作仍在占用，阻断恢复。"""
        with self._lock:
            lease = self._leases.get(lease_id)
            if lease is None:
                return GateDecision(allowed=True)
            conflict = self._active_conflict(
                target_id=lease.target_id,
                target_lock_key=lease.target_lock_key,
                username=lease.username,
                resource_keys=lease.resource_keys,
                exclude_lease_id=lease_id,
            )
            if conflict is not None:
                _code, _reason, other = conflict
                return GateDecision(
                    allowed=False,
                    denial_code=GateDenial.RESUME_BLOCKED,
                    reason=f"请先结束正在运行的任务（{other.label or other.source}）",
                    conflict_source=other.source,
                    conflicting_lease_id=other.lease_id,
                    conflicting_target_id=other.target_id,
                )
            lease.paused = False
            return GateDecision(allowed=True)

    def rebind_target_lock(
        self,
        lease_id: str,
        new_lock_key: str,
        *,
        label: str = "",
    ) -> bool:
        """Windows 后台模式客户端重启换 pid 时迁移跨进程锁。"""
        with self._lock:
            lease = self._leases.get(lease_id)
            if lease is None or not new_lock_key or new_lock_key == lease.target_lock_key:
                return False
            old_lease = lease.target_lease
            if old_lease is None:
                lease.target_lock_key = new_lock_key
                return True
            try:
                new_lease = acquire_target(
                    new_lock_key,
                    label=label or lease.label or new_lock_key,
                    lock_dir=self._lock_dir,
                )
            except AccessDeniedError:
                return False
            lease.target_lease = new_lease
            lease.target_lock_key = new_lock_key
            try:
                old_lease.release()
            except Exception:  # noqa: BLE001
                pass
            return True

    def release(self, lease_id: str) -> None:
        """释放门禁槽位；若存在暂停期借用者，安全移交底层锁所有权避免提前释放。"""
        with self._lock:
            lease = self._leases.pop(lease_id, None)
            if lease is None:
                return
            if lease.target_lease is not None:
                borrower = next(
                    (
                        other
                        for other in self._leases.values()
                        if other.borrowed_target_from == lease_id
                    ),
                    None,
                )
                if borrower is not None:
                    borrower.target_lease = lease.target_lease
                    borrower.borrowed_target_from = ""
                    for other in self._leases.values():
                        if other.borrowed_target_from == lease_id:
                            other.borrowed_target_from = borrower.lease_id
                    lease.target_lease = None
            if lease.user_lease is not None:
                user_borrower = next(
                    (
                        other
                        for other in self._leases.values()
                        if other.borrowed_user_from == lease_id
                    ),
                    None,
                )
                if user_borrower is not None:
                    user_borrower.user_lease = lease.user_lease
                    user_borrower.borrowed_user_from = ""
                    user_borrower.resource_keys = user_borrower.resource_keys | lease.resource_keys
                    for other in self._leases.values():
                        if other.borrowed_user_from == lease_id:
                            other.borrowed_user_from = user_borrower.lease_id
                    lease.user_lease = None
            t_lease = lease.target_lease
            u_lease = lease.user_lease
        if u_lease is not None:
            try:
                u_lease.release()
            except Exception:  # noqa: BLE001
                pass
        if t_lease is not None:
            try:
                t_lease.release()
            except Exception:  # noqa: BLE001
                pass

    def has_active_auxiliary(self, target_id: str | None = None) -> bool:
        with self._lock:
            return any(
                not lease.paused
                and lease.mode == "debug_test"
                and (target_id is None or lease.target_id == target_id)
                for lease in self._leases.values()
            )

    def active_leases(self) -> tuple[GateLease, ...]:
        with self._lock:
            return tuple(self._leases.values())

    def is_user_conflicting(
        self,
        username: str,
        *,
        users_dir: Path | None = None,
        frozen_attributes: Mapping[str, Any] | None = None,
        exclusive_attrs: tuple[str, ...] = (),
    ) -> tuple[bool, str]:
        """探测用户及其展开互斥资源是否正被本进程或外部进程占用。"""
        name = str(username or "").strip()
        if not name:
            return False, ""
        req_keys = frozenset(
            user_resource_lock_keys(
                name,
                users_dir=users_dir,
                frozen_attributes=frozen_attributes,
                exclusive_attrs=exclusive_attrs,
            )
        )
        with self._lock:
            for other in self._leases.values():
                if not (
                    other.username == name
                    or (req_keys and other.resource_keys and (other.resource_keys & req_keys))
                ):
                    continue
                if not other.paused or other.user_lease is not None or bool(other.borrowed_user_from):
                    return True, f"用户「{name}」关联的执行资源正被「{other.label or other.source}」占用"
        return is_user_resources_held(
            name,
            users_dir=users_dir,
            frozen_attributes=frozen_attributes,
            exclusive_attrs=exclusive_attrs,
        )
