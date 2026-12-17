"""按执行目标管理并发自动化运行实例与 Lv1 启动门禁。"""
from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Callable

from .execution_targets import ExecutionTargetSnapshot


class RunState(StrEnum):
    STARTING = "starting"
    RUNNING = "running"
    PAUSING = "pausing"
    PAUSED = "paused"
    WAITING_TARGET = "waiting_target"
    STOPPING = "stopping"
    COMPLETED = "completed"
    INTERRUPTED = "interrupted"
    FAILED = "failed"


class StartDenial(StrEnum):
    NONE = ""
    TARGET_BUSY = "target_busy"
    USER_BUSY = "user_busy"
    PARALLEL_DISABLED = "parallel_disabled"
    LV1_REQUIRED = "lv1_required"


@dataclass(frozen=True)
class StartDecision:
    allowed: bool
    denial_code: StartDenial = StartDenial.NONE
    reason: str = ""
    conflicting_task_run_id: str = ""
    conflicting_target_id: str = ""


@dataclass
class ExecutionRunContext:
    task_run_id: str
    target_id: str
    target_snapshot: ExecutionTargetSnapshot
    username: str
    name: str
    state: RunState = RunState.STARTING
    engine: object | None = None
    ocr: Any = None
    worker: Any = None
    ui_helper: object | None = None
    lease: object | None = None
    target_lease: object | None = None
    gate_lease: object | None = None
    pause_event: object | None = None
    stop_event: threading.Event = field(default_factory=threading.Event)
    # 批量里「弹窗停止任务」只结束当前这一条，不置 stop_event；整批停止仍走 stop_event。
    task_stop_event: threading.Event = field(default_factory=threading.Event)
    # 协作式软退出信号（如调度器「跳过当前」）：置位后不触发硬中断，由脚本通过 is_exit() 主动收尾退出。
    soft_stop_event: threading.Event = field(default_factory=threading.Event)
    metadata: dict[str, object] = field(default_factory=dict)
    progress_provides: frozenset[str] = field(default_factory=frozenset)
    progress_started_monotonic: float = 0.0
    progress_estimate: Any = None
    latest_progress: Any = None
    progress_paused_monotonic: float | None = None

    def progress_view(self, now_monotonic: float | None = None) -> Any:
        """基于当前运行上下文生成两层 + 兜底的 ProgressView；未初始化时返回 None。"""
        paused = self.state in (RunState.PAUSING, RunState.PAUSED)
        batch_worker = self.metadata.get("batch_worker")
        progress_getter = getattr(batch_worker, "current_task_progress", None)
        if callable(progress_getter):
            effective_now = (
                self.progress_paused_monotonic
                if paused and self.progress_paused_monotonic is not None
                else now_monotonic
            )
            _, _, _, _, b_view = progress_getter(
                now_monotonic=effective_now, paused=paused,
            )
            return b_view
        if self.progress_started_monotonic <= 0.0 and self.latest_progress is None:
            return None
        from ...workflows.progress import build_progress_view
        if paused and self.progress_paused_monotonic is not None:
            effective_now = self.progress_paused_monotonic
        else:
            effective_now = time.monotonic() if now_monotonic is None else now_monotonic
        started = (
            self.progress_started_monotonic
            if self.progress_started_monotonic > 0.0
            else effective_now
        )
        return build_progress_view(
            provides_progress="progress" in self.progress_provides,
            started_monotonic=started,
            now_monotonic=effective_now,
            progress=self.latest_progress,
            estimate=self.progress_estimate,
            paused=paused,
        )


class ExecutionRunManager:
    """运行实例与目标占用的唯一进程内真源。"""

    def __init__(
        self, *, lv1_check: Callable[[], bool], parallel_enabled: bool = False,
    ) -> None:
        self._lv1_check = lv1_check
        self._parallel_enabled = parallel_enabled
        self._runs: dict[str, ExecutionRunContext] = {}
        self._occupied: dict[str, str] = {}
        self._lock = threading.RLock()

    def can_start(self, *, target_id: str, username: str) -> StartDecision:
        with self._lock:
            occupying = self._occupied.get(target_id, "")
            if occupying:
                return StartDecision(
                    False, StartDenial.TARGET_BUSY, "该执行目标已有任务运行",
                    occupying, target_id,
                )
            for run in self._runs.values():
                if username and run.username == username:
                    return StartDecision(
                        False, StartDenial.USER_BUSY,
                        f"用户「{username}」正在其他目标执行任务",
                        run.task_run_id, run.target_id,
                    )
            if self._runs and not self._parallel_enabled:
                run = next(iter(self._runs.values()))
                return StartDecision(
                    False, StartDenial.PARALLEL_DISABLED,
                    "多目标运行尚未开放，当前仍保持单任务限制",
                    run.task_run_id, run.target_id,
                )
            if self._runs and not self._lv1_check():
                run = next(iter(self._runs.values()))
                return StartDecision(
                    False, StartDenial.LV1_REQUIRED,
                    "同时运行多个执行目标需要激活 Lv1，请在设置的「功能激活」中激活",
                    run.task_run_id, run.target_id,
                )
            return StartDecision(True)

    def try_begin(
        self, *, target: ExecutionTargetSnapshot, username: str, name: str,
    ) -> tuple[StartDecision, ExecutionRunContext | None]:
        with self._lock:
            decision = self.can_start(target_id=target.id, username=username)
            if not decision.allowed:
                return decision, None
            context = ExecutionRunContext(
                task_run_id=uuid.uuid4().hex,
                target_id=target.id,
                target_snapshot=target,
                username=username,
                name=name,
            )
            self._runs[context.task_run_id] = context
            self._occupied[target.id] = context.task_run_id
            return decision, context

    def set_state(self, task_run_id: str, state: RunState) -> None:
        with self._lock:
            run = self._runs.get(task_run_id)
            if run is not None:
                run.state = state

    def finish(self, task_run_id: str, state: RunState) -> ExecutionRunContext | None:
        if state not in {
            RunState.COMPLETED, RunState.INTERRUPTED, RunState.FAILED,
        }:
            raise ValueError(f"运行终态无效: {state}")
        with self._lock:
            run = self._runs.pop(task_run_id, None)
            if run is None:
                return None
            run.state = state
            if self._occupied.get(run.target_id) == task_run_id:
                self._occupied.pop(run.target_id, None)
            return run

    def run(self, task_run_id: str) -> ExecutionRunContext | None:
        with self._lock:
            return self._runs.get(task_run_id)

    def run_for_target(self, target_id: str) -> ExecutionRunContext | None:
        with self._lock:
            return self._runs.get(self._occupied.get(target_id, ""))

    def all_runs(self) -> tuple[ExecutionRunContext, ...]:
        with self._lock:
            return tuple(self._runs.values())

    def is_any_running(self) -> bool:
        with self._lock:
            return bool(self._runs)

    def active_count(self) -> int:
        with self._lock:
            return len(self._runs)

    def summary_state(self) -> RunState | None:
        """返回用于全局状态的最高优先级运行态。"""
        priority = (
            RunState.STOPPING, RunState.WAITING_TARGET, RunState.PAUSING,
            RunState.RUNNING, RunState.PAUSED, RunState.STARTING,
        )
        with self._lock:
            states = {run.state for run in self._runs.values()}
        return next((state for state in priority if state in states), None)

    def request_stop_all(self) -> tuple[ExecutionRunContext, ...]:
        """向全部运行实例发出停止请求，并保留占用直到线程真正结束。"""
        with self._lock:
            runs = tuple(self._runs.values())
            for run in runs:
                run.stop_event.set()
                run.state = RunState.STOPPING
            return runs

    def unfinished_workers(self) -> tuple[ExecutionRunContext, ...]:
        """返回仍持有活动线程的上下文，供退出协议等待与报告。"""
        with self._lock:
            return tuple(
                run for run in self._runs.values()
                if run.worker is not None
                and bool(getattr(run.worker, "isRunning", lambda: False)())
            )
