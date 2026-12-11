"""运行级控制按目标定位：软退出与停止不得落到当前查看目标之外。"""
import threading
from types import SimpleNamespace

from lvjiang.ui.main.execution_runs import ExecutionRunContext, RunState
from lvjiang.ui.main.run_control import RunControlMixin


class _Host(SimpleNamespace):
    """借用 RunControlMixin 的目标定位实现，不构造真实主窗口。"""

    _request_soft_stop = RunControlMixin._request_soft_stop
    _request_stop = RunControlMixin._request_stop
    _resolve_target_run_context = RunControlMixin._resolve_target_run_context
    _is_active_target = RunControlMixin._is_active_target
    _run_resume_event = RunControlMixin._run_resume_event

    def append_log(self, text: str) -> None:
        self.logs.append(text)

    def _emit_run_instance_state(self, context, state: str) -> None:
        self.instance_states.append((context.task_run_id, state))

    # RunControlMixin 经 MRO 必有这些方法；本替身只借了定位/停止实现，补空实现。
    def _clear_target_recovery_state(self, target_id: str) -> None:
        return None

    def _dismiss_connection_recovery_question(self, target_id: str) -> None:
        return None

    def _hide_channel_banner(self, target_id: str) -> None:
        return None


class _RunManager:
    """只实现按目标取实例与状态写入，避免把真实线程与目标注册表拖进用例。"""

    def __init__(self, runs: dict[str, ExecutionRunContext]) -> None:
        self._runs = runs
        self.states: list[tuple[str, RunState]] = []

    def run_for_target(self, target_id: str | None) -> ExecutionRunContext | None:
        return self._runs.get(target_id or "")

    def set_state(self, task_run_id: str, state: RunState) -> None:
        self.states.append((task_run_id, state))


def _context(target_id: str, username: str) -> ExecutionRunContext:
    return ExecutionRunContext(
        task_run_id=f"run-{username}",
        target_id=target_id,
        target_snapshot=SimpleNamespace(resume_event=None),
        username=username,
        name=username,
        state=RunState.RUNNING,
        pause_event=threading.Event(),
    )


def _host() -> _Host:
    active = _context("window", "alice")
    background = _context("adb-2", "bob")
    return _Host(
        _run_manager=_RunManager({"window": active, "adb-2": background}),
        _execution_targets=SimpleNamespace(active_target_id="window"),
        _current_run_context=active,
        _run_event_listeners=[],
        _run_state="running",
        _stop_requested=False,
        _ui_helper=None,
        _pause_event=threading.Event(),
        logs=[],
        instance_states=[],
        active_run=active,
        background_run=background,
    )


def test_soft_stop_targets_requested_run_only():
    host = _host()
    assert host._request_soft_stop(target_id="adb-2") is True
    assert host.background_run.soft_stop_event.is_set()
    assert not host.active_run.soft_stop_event.is_set()


def test_soft_stop_unknown_target_does_not_fall_back():
    host = _host()
    assert host._request_soft_stop(target_id="adb-missing") is False
    assert not host.active_run.soft_stop_event.is_set()
    assert not host.background_run.soft_stop_event.is_set()


def test_stop_targets_background_run_without_touching_viewed_target():
    host = _host()
    host._request_stop(target_id="adb-2")
    assert host.background_run.stop_event.is_set()
    assert not host.active_run.stop_event.is_set()
    assert host._run_manager.states == [("run-bob", RunState.STOPPING)]
    assert host.instance_states == [("run-bob", "stopping")]
    assert host._stop_requested is False
    assert host._run_state == "running"
