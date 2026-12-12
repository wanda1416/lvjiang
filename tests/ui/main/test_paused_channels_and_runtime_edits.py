"""暂停放行辅助渠道、恢复拦截、运行时参数/草稿自由编辑与租约重入回归测试。"""
from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest
from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QGroupBox,
    QPushButton,
    QTextEdit,
    QWidget,
)

from lvjiang.core.access import acquire_user, authorize_held_user, user_execution
from lvjiang.core.android.agent import AgentInput
from lvjiang.runtime.batch.scheduler import BatchScheduler
from lvjiang.ui.execution.hotkeys import hotkey_label, hotkey_status
from lvjiang.ui.execution.user_selector import ExecutionUserSelector
from lvjiang.ui.main.execution_runs import ExecutionRunManager, RunState
from lvjiang.ui.main.execution_targets import (
    WINDOW_TARGET_ID,
    ExecutionTarget,
    ExecutionTargetRegistry,
)
from lvjiang.ui.main.run_control import RunControlMixin
from lvjiang.ui.main.window_ops import WindowOpsMixin
from lvjiang.ui.scene_editor.script_ops import ScriptOpsMixin
from lvjiang.ui.scripts.record_dialog import ScriptRecordDialog
from lvjiang.ui.scripts.workbench import DebugPanel


class _RunHost(QWidget, RunControlMixin, WindowOpsMixin):
    automation_state_changed = pyqtSignal(str)
    run_instance_state_changed = pyqtSignal(str, str, str)
    concurrency_changed = pyqtSignal(int)

    def __init__(self, qtbot):
        super().__init__()
        qtbot.addWidget(self)
        self._execution_targets = ExecutionTargetRegistry()
        self._run_manager = ExecutionRunManager(lv1_check=lambda: True, parallel_enabled=True)
        self._current_run_context = None
        self._run_state = "idle"
        self._pause_event = threading.Event()
        self._pause_event.set()
        self._user_config = SimpleNamespace(hotkeys=SimpleNamespace(start="F9", pause="F11", stop="F10"))
        self._backend = "windows"
        self._candidate_backend = "windows"
        self._window_connection_draft = SimpleNamespace(background_input=False, background_capture=False)
        self._android_connection_draft = SimpleNamespace(capture_method="screencap", device_execution=False)
        self.logs: list[str] = []
        self.status_messages: list[str] = []

        self.btn_run_workflow = QPushButton(self)
        self.btn_pause_resume = QPushButton(self)
        self.btn_locate = QPushButton(self)
        self.window_combo = QComboBox(self)
        self.plan_combo = QComboBox(self)
        self.reference_space_combo = QComboBox(self)
        self._env_combo = QComboBox(self)
        self.layout_combo = QComboBox(self)
        self.workflow_combo = QComboBox(self)
        self.workflow_group_combo = QComboBox(self)
        self.btn_refresh_workflows = QPushButton(self)
        self.btn_load_workflow = QPushButton(self)
        self._param_panel = QGroupBox(self)
        self.chk_scrcpy = QCheckBox(self)
        self.chk_agent = QCheckBox(self)
        self.chk_bg_mode = QCheckBox(self)
        self.chk_bg_capture = QCheckBox(self)
        self.chk_red_box = QCheckBox(self)
        self._user_manager = SimpleNamespace(
            _users_dir=None, list_users=lambda: ["alice"], get_active_user_name=lambda: "alice",
        )
        self._user_selector = ExecutionUserSelector(self._user_manager, self)

    _hotkey_label = staticmethod(hotkey_label)
    _hotkey_status = staticmethod(hotkey_status)

    def append_log(self, msg: str) -> None:
        self.logs.append(msg)

    def statusBar(self):
        return SimpleNamespace(showMessage=self.status_messages.append)

    def _selected_plan(self):
        return None


def test_runtime_controls_and_connection_drafts_never_lock_while_running(qtbot, monkeypatch):
    monkeypatch.setattr("lvjiang.core.desktop.wgc_available", lambda: (True, ""))
    host = _RunHost(qtbot)
    target = ExecutionTarget(
        id=WINDOW_TARGET_ID, kind="windows", display_name="游戏窗口",
        capture=object(), input_ctrl=object(),
        window={"hwnd": 1, "left": 0, "top": 0, "width": 100, "height": 100},
    )
    host._execution_targets.put(target)
    host._target_window = target.window
    _decision, ctx = host._run_manager.try_begin(target=target.snapshot(), username="alice", name="日常")
    ctx.state = RunState.RUNNING
    host._current_run_context = ctx
    host._run_state = "running"

    host._refresh_run_button()
    host._window_connection_draft.background_input = True
    host._refresh_connection_draft_ui("windows")

    for widget in (
        host.plan_combo, host.reference_space_combo, host._env_combo, host.layout_combo,
        host.workflow_combo, host.workflow_group_combo, host.btn_refresh_workflows,
        host.btn_load_workflow, host._param_panel, host._user_selector,
        host.chk_scrcpy, host.chk_agent, host.chk_bg_mode, host.chk_bg_capture,
    ):
        assert widget.isEnabled()


def test_resume_blocked_when_auxiliary_task_is_active(qtbot):
    host = _RunHost(qtbot)
    target = ExecutionTarget(
        id=WINDOW_TARGET_ID, kind="windows", display_name="游戏窗口",
        capture=object(), input_ctrl=object(),
        window={"hwnd": 1, "left": 0, "top": 0, "width": 100, "height": 100},
    )
    host._execution_targets.put(target)
    host._target_window = target.window
    _decision, ctx = host._run_manager.try_begin(target=target.snapshot(), username="alice", name="日常")
    ctx.state = RunState.PAUSED
    pause_ev = threading.Event()
    pause_ev.clear()
    ctx.pause_event = pause_ev
    host._current_run_context = ctx
    host._run_state = "paused"
    host._pause_event = pause_ev

    aux_running = [True]
    owner = object()
    host.register_auxiliary_activity_probe(owner, lambda: aux_running[0])

    host._resume_execution()
    assert host._run_state == "paused"
    assert not pause_ev.is_set()
    assert any("请先结束正在运行的任务" in msg for msg in host.logs)
    assert host.status_messages[-1] == "请先结束正在运行的任务"
    if host._resume_blocked_dialog is not None:
        host._resume_blocked_dialog.close()

    aux_running[0] = False
    host._resume_execution()
    assert host._run_state == "running"
    assert pause_ev.is_set()


def test_scene_editor_and_workbench_allowed_while_paused_and_blocked_while_running(qtbot):
    host = _RunHost(qtbot)
    target = ExecutionTarget(
        id=WINDOW_TARGET_ID, kind="windows", display_name="游戏窗口",
        capture=object(), input_ctrl=object(),
        window={"hwnd": 1, "left": 0, "top": 0, "width": 100, "height": 100},
    )
    host._execution_targets.put(target)
    host._target_window = target.window
    _decision, ctx = host._run_manager.try_begin(target=target.snapshot(), username="alice", name="日常")
    host._current_run_context = ctx

    class _SceneHost(QWidget, ScriptOpsMixin):
        def __init__(self, main_win):
            super().__init__()
            self._owner_window = main_win
            self._script_text = QTextEdit("wait 1")
            self._result_text = QTextEdit()
            self._status_bar = SimpleNamespace(showMessage=lambda _m: None)
            self._current_layout = None
            self._btn_run_script = QPushButton()

    scene_editor = _SceneHost(host)
    qtbot.addWidget(scene_editor)

    # 运行中阻止
    ctx.state = RunState.RUNNING
    host._run_state = "running"
    scene_editor._start_script_test()
    assert "主窗口正在执行任务" in scene_editor._result_text.toPlainText()

    # 暂停后放行环境校验（继续到布局检查说明已越过运行中拦截）
    ctx.state = RunState.PAUSED
    host._run_state = "paused"
    scene_editor._result_text.clear()
    scene_editor._start_script_test()
    assert "主窗口正在执行任务" not in scene_editor._result_text.toPlainText()
    assert "没有已加载的布局" in scene_editor._result_text.toPlainText()

    # DebugPanel（脚本工作台）同理
    panel = DebugPanel(host, SimpleNamespace(
        insert_text=lambda _t: None, script_text=lambda: "wait 1",
        highlight_line=lambda _l: None, set_locked=lambda _v: None,
    ))
    qtbot.addWidget(panel)
    ctx.state = RunState.RUNNING
    assert panel._check_env() is not None
    ctx.state = RunState.PAUSED
    assert panel._check_env() is None
    panel.shutdown()


def test_macro_recorder_live_updates_on_pause_and_resume(qtbot):
    host = _RunHost(qtbot)
    target = ExecutionTarget(
        id=WINDOW_TARGET_ID, kind="windows", display_name="游戏窗口",
        capture=object(), input_ctrl=object(),
        window={"hwnd": 1, "left": 0, "top": 0, "width": 100, "height": 100},
    )
    host._execution_targets.put(target)
    host._target_window = target.window
    _decision, ctx = host._run_manager.try_begin(target=target.snapshot(), username="alice", name="日常")
    ctx.state = RunState.RUNNING
    host._current_run_context = ctx
    host._run_state = "running"

    dlg = ScriptRecordDialog(host)
    qtbot.addWidget(dlg)
    assert not dlg.btn_record.isEnabled()

    ctx.state = RunState.PAUSED
    host._run_state = "paused"
    host.automation_state_changed.emit("paused")
    assert dlg.btn_record.isEnabled()

    ctx.state = RunState.RUNNING
    host._run_state = "running"
    host.automation_state_changed.emit("running")
    assert not dlg.btn_record.isEnabled()
    dlg.cleanup_host_hooks()


def test_paused_same_user_borrowing_and_agent_lease_reentrancy(tmp_path):
    users_dir = tmp_path / "users"
    lease = acquire_user("alice", users_dir)
    try:
        class _DummyEngine:
            def __init__(self, users_dir):
                self.run_username = "alice"
                self.session = SimpleNamespace(users_dir=users_dir)

            @user_execution
            def execute(self):
                return "ok"

        eng = _DummyEngine(users_dir)
        # 未借用时同用户重入会撞锁
        with pytest.raises(Exception, match="正在执行任务"):
            eng.execute()
        # 暂停期调试借用同进程已持有的占用后顺利执行
        with authorize_held_user("alice", users_dir):
            assert eng.execute() == "ok"
    finally:
        lease.release()

    # AgentInput 租约引用计数：内层结束不发 control_end，外层结束才释放
    calls: list[str] = []
    client = SimpleNamespace(
        status={"offline_protocol": 4},
        timeout=10.0,
        _owns_execution=False,
        _ensure_connected=lambda: None,
        call=lambda op, **_kw: calls.append(op) or {"ok": True},
        release_execution=lambda: calls.append("control_end"),
        close=lambda: calls.append("close"),
    )
    inp = AgentInput(client)  # type: ignore[arg-type]
    inp.begin_execution()
    inp.begin_execution()
    inp.end_execution()
    assert calls == ["control_begin"]
    inp.end_execution()
    assert calls == ["control_begin", "control_end"]


def test_batch_worker_rebind_target_window_updates_ctx_and_active_engine():
    rebound: list[dict] = []
    worker = BatchScheduler.__new__(BatchScheduler)
    worker._ctx = SimpleNamespace(window_left=0, window_top=0)
    worker._active_engine = SimpleNamespace(rebind_target_window=rebound.append)

    new_win = {"hwnd": 99, "left": 120, "top": 240, "width": 800, "height": 600}
    worker.rebind_target_window(new_win)
    assert (worker._ctx.window_left, worker._ctx.window_top) == (120, 240)
    assert rebound == [new_win]
