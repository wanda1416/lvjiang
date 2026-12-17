"""主窗口内部状态到插件公开运行接口的适配器。"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from pathlib import Path
from typing import Any, Literal

from ...core.config.models import HotkeyConfig
from ...runtime.plugins.runtime import (
    BatchDraftSnapshot,
    RunEventListener,
    RunSnapshot,
    RuntimeRun,
    RuntimeTarget,
    SubmissionRouter,
)
from .run_constants import STATE_PAUSING


class PluginRuntime:
    def __init__(self, host: Any):
        self._host = host

    def hotkeys(self) -> HotkeyConfig:
        return deepcopy(self._host._user_config.hotkeys)

    @property
    def current_target_id(self) -> str:
        return self._host._execution_targets.active_target_id

    def _describe(self, target) -> RuntimeTarget:
        return RuntimeTarget(
            target.id,
            target.display_name,
            str(target.kind),
            target.ready,
            target.id == self.current_target_id,
            self._host._run_manager.run_for_target(target.id) is not None,
            device_execution=bool(
                target.kind == "adb" and getattr(target, "agent", None) is not None
            ),
        )

    def targets(self) -> tuple[RuntimeTarget, ...]:
        return tuple(self._describe(target) for target in self._host._execution_targets.all())

    def resolve_target(self, target_id: str = "", *, require_ready: bool = True) -> RuntimeTarget:
        target = self._host._execution_targets.get(target_id or self.current_target_id)
        if target is None or (require_ready and not target.ready):
            raise ValueError("执行目标未连接或不可用，请查看窗口和设备状态")
        return self._describe(target)

    def select_target(self, target_id: str, *, require_ready: bool = True) -> None:
        target = self.resolve_target(target_id, require_ready=require_ready)
        if self.current_target_id != target.id:
            self._host._capture_launch_draft(self.current_target_id)
            self._host._execution_targets.select(target.id)
            self._host._restore_active_target_view()

    def prepare_start(self, target_id: str, username: str) -> None:
        target = self.resolve_target(target_id)
        decision = self._host._run_manager.can_start(target_id=target.id, username=username)
        if not decision.allowed:
            raise ValueError(decision.reason)
        self.select_target(target.id)
        if not self._host._backend_ready() or not self._host._plan_allows_backend():
            raise ValueError("当前连接方案或执行环境不可用")

    def run(self, task_run_id: str) -> RuntimeRun | None:
        return self._host._run_manager.run(task_run_id)

    def current_run(self) -> RuntimeRun | None:
        return self._host._current_run_context

    def pending_prompt(self, task_run_id: str) -> str | None:
        run = self._host._run_manager.run(task_run_id)
        dialog = getattr(run.ui_helper, "_active_dialog", None) if run is not None else None
        if dialog is None:
            return None
        return dialog.text() if hasattr(dialog, "text") else dialog.windowTitle()

    def control_run(self, task_run_id: str, action: Literal["stop", "pause", "resume"]) -> None:
        run = self.run(task_run_id)
        if run is None:
            raise ValueError("任务已经结束")
        self.select_target(run.target_id, require_ready=action != "stop")
        if action == "stop":
            self._host._request_stop(stop_confirmed=True)
        elif action == "pause":
            self._host._request_pause()
        elif action == "resume":
            if self.pending_prompt(task_run_id) is not None:
                raise ValueError("请先在律匠处理人工提示")
            if str(run.state) != "paused":
                raise ValueError("任务当前未暂停")
            self._host._on_pause_resume()
        else:
            raise ValueError("不支持的任务控制操作")

    def start_workflow(self, config: Any, username: str, overrides: dict) -> None:
        submit = getattr(self._host, "submit_execution", None)
        if callable(submit):
            from ...runtime.execution import ExecutionRequest
            submit(ExecutionRequest(
                kind="task",
                target_id=self.current_target_id,
                username=username,
                flow_config=config,
                params_override=dict(overrides or {}),
                mode="production",
                source="mcp",
                busy_policy="reject",
            ))
            return
        self._host._on_run_workflow(flow_config=config, execution_username=username,
                                    parameter_overrides=overrides)

    def submit_execution_ex(self, req: Any) -> tuple[bool, str]:
        return self._host.submit_execution_ex(req)

    def set_submission_router(self, router: SubmissionRouter | None) -> None:
        self._host._submission_router = router
        self._host.notify_submission_router_changed()

    def subscribe_run_events(self, listener: RunEventListener) -> Callable[[], None]:
        listeners = self._host._run_event_listeners
        listeners.append(listener)

        def unsubscribe() -> None:
            if listener in listeners:
                listeners.remove(listener)

        return unsubscribe

    def find_workflow_config(self, task_id: str) -> dict[str, Any] | None:
        return self._host._find_workflow_config(task_id)

    def users_dir(self) -> Path:
        return Path(self._host._session_manager._users_dir)

    def current_batch_draft(self) -> BatchDraftSnapshot | None:
        tab = getattr(self._host, "_batch_tab", None)
        if tab is None:
            return None
        return BatchDraftSnapshot(
            group_id=str(getattr(tab, "_group_id", "") or ""),
            group=getattr(tab, "_item", None),
            draft=deepcopy(getattr(tab, "_draft", None)),
        )

    def show_status_message(self, text: str, timeout_ms: int = 4000) -> None:
        bar = self._host.statusBar()
        if bar is not None:
            bar.showMessage(text, timeout_ms)

    def open_task_history(self, task_run_id: str = "") -> bool:
        opener = getattr(self._host, "_open_task_history", None)
        if not callable(opener):
            return False
        return bool(opener(task_run_id=task_run_id))

    def current_run_snapshot(self) -> RunSnapshot | None:
        host = self._host
        run = host._current_run_context
        run_state = str(getattr(host, "_run_state", "idle"))
        lifecycle_active = run is None and run_state in ("running", STATE_PAUSING, "paused")
        if run is None and not lifecycle_active:
            return None
        metadata = dict(getattr(run, "metadata", {}) or {}) if run is not None else {}
        progress_view = (
            run.progress_view()
            if run is not None and callable(getattr(run, "progress_view", None))
            else None
        )
        return RunSnapshot(
            owner_id=str(metadata.get("owner_id", "") or ""),
            task_run_id=str(getattr(run, "task_run_id", "") or ""),
            target_id=str(getattr(run, "target_id", "") or ""),
            username=str(getattr(run, "username", "") or ""),
            run_state=run_state,
            lifecycle_active=lifecycle_active,
            metadata=metadata,
            progress=progress_view.to_dict() if progress_view is not None else None,
        )

    def control_current(
        self,
        action: Literal["stop", "soft_stop", "pause", "resume"],
        *,
        pause_dispatch: bool = True,
        target_id: str | None = None,
    ) -> bool | None:
        host = self._host
        if action == "stop":
            host._request_stop(
                stop_confirmed=True,
                pause_dispatch=pause_dispatch,
                target_id=target_id,
            )
            return True
        elif action == "soft_stop":
            return bool(host._request_soft_stop(target_id=target_id))
        elif action == "pause":
            host._request_pause()
            return True
        elif action == "resume":
            if str(getattr(host, "_run_state", "idle")) != "paused":
                raise ValueError("任务当前未暂停")
            host._on_pause_resume()
            return True
        else:
            raise ValueError("不支持的任务控制操作")

    def resolve_lane_target(self, preferred: str) -> str:
        target = str(preferred or "").strip()
        if target in {"", "window", "auto", "default"}:
            return self.current_target_id or "window"
        return target

    def is_user_conflicting(
        self,
        username: str,
        *,
        frozen_attributes: Mapping[str, Any] | None = None,
        exclusive_attrs: tuple[str, ...] = (),
    ) -> tuple[bool, str]:
        return self._host._get_execution_gate().is_user_conflicting(
            username,
            users_dir=self.users_dir(),
            frozen_attributes=frozen_attributes,
            exclusive_attrs=exclusive_attrs,
        )

    def pages(self) -> tuple[Any, ...]:
        tabs = self._host._left_tabs
        return tuple(tabs.widget(index) for index in range(tabs.count()))
    # 允许经由设备通道透传的离线查询、运行控制与动态队列指令白名单
    _DEVICE_OFFLINE_OPS = frozenset({
        "offline_tasks",
        "offline_users",
        "offline_status",
        "offline_pause",
        "offline_resume",
        "offline_queue_push",
        "offline_queue_start",
        "offline_queue_status",
        "offline_queue_skip",
        "offline_queue_stop",
        "offline_queue_cancel_all",
    })

    def device_queue_call(
        self,
        target_id: str,
        op: str,
        *,
        timeout: float | None = None,
        **params: Any,
    ) -> dict[str, Any]:
        """向启用设备手势的 Android 目标透传设备离线查询与队列控制指令。"""
        if op not in self._DEVICE_OFFLINE_OPS:
            raise ValueError(f"不支持的设备离线/队列操作：{op}")
        target = self._host._execution_targets.get(target_id or self.current_target_id)
        if target is None or target.kind != "adb":
            raise ValueError("当前目标不是已连接的 Android 设备")
        agent = getattr(target, "agent", None)
        if agent is None:
            raise ValueError("当前 Android 设备未启用设备手势（Agent 未连接）")
        payload, _ = agent.call(op, timeout=timeout, **params)
        if not isinstance(payload, dict):
            raise ValueError("设备返回格式无效")
        return dict(payload)
