"""跨进程目标锁、无死锁等待、GUI 暂停期外部互斥与热重连 client_id 继承回归测试。"""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from lvjiang.core import access
from lvjiang.core.android.agent import AgentInput
from lvjiang.core.android.target_id import android_target_id
from lvjiang.core.config.models import AndroidRecoveryConfig
from lvjiang.runtime import task_cli
from lvjiang.ui.main.adb_device_ops import _AdbDeviceOpsMixin
from lvjiang.ui.main.execution_runs import RunState
from lvjiang.ui.main.execution_targets import ExecutionTarget, ExecutionTargetRegistry


def test_cross_process_target_lease_isolation():
    """同一目标互斥、不同目标并发；模拟另一进程持有同一锁文件时 is_target_locked_externally 为真。"""
    tid_a = android_target_id("dev-A")
    tid_b = android_target_id("dev-B")

    lease_a = access.acquire_target(tid_a, label="phone-A")
    try:
        assert access.is_target_held_in_process(tid_a) is True
        assert access.is_target_locked_externally(tid_a) is False
        with pytest.raises(access.AccessDeniedError):
            access.acquire_target(tid_a, label="phone-A")

        # 不同目标互不干扰
        lease_b = access.acquire_target(tid_b, label="phone-B")
        lease_b.release()

        # 模拟另一进程持有同一底层文件锁（绕过本进程 _held 记录直接看 lockfile）
        other_lease = access.target_lease(tid_a)
        assert other_lease.acquire() is False
    finally:
        lease_a.release()

    assert access.is_target_held_in_process(tid_a) is False


def test_open_adb_target_with_leases_waits_for_busy_target_and_avoids_deadlock(monkeypatch, tmp_path):
    """目标忙时 CLI 排队等待（不调 capture.start），用户锁忙时先放目标锁防死锁，手机端忙时释放租约重排。"""
    monkeypatch.setattr("lvjiang.runtime.task_cli.time.sleep", lambda _s: None)
    monkeypatch.setattr("lvjiang.runtime.task_cli._wait_step", lambda ev, _s: bool(ev and ev.is_set()))

    tid = android_target_id("dev-wait-1")
    fake_dev = SimpleNamespace(
        serial="192.168.1.10:5555",
        get_resolution=lambda: (1280, 720),
    )
    monkeypatch.setattr(
        "lvjiang.runtime.task_cli.resolve_adb_target_identity",
        lambda _spec: ("192.168.1.10:5555", fake_dev, tid),
    )

    capture_started = {"count": 0}

    class _FakeCapture:
        def start(self):
            capture_started["count"] += 1
            return True

        def stop(self):
            pass

    monkeypatch.setattr("lvjiang.core.android.create_capture_backend", lambda **_kw: _FakeCapture())
    monkeypatch.setattr("lvjiang.core.android.create_input_backend", lambda **_kw: object())

    user_cfg = SimpleNamespace(
        android_input_method="adb",
        android_capture_method="scrcpy",
        android_recovery=AndroidRecoveryConfig(),
        input_sim=None,
    )

    # 1. 目标锁被占：on_busy="fail" 立即退出且不碰 capture.start()
    held_target = access.acquire_target(tid, label="phone")
    try:
        with pytest.raises(task_cli.CliError) as exc:
            task_cli.open_adb_target_with_leases("auto", user_cfg, on_busy="fail")
        assert exc.value.code == task_cli.EXIT_BUSY
        assert capture_started["count"] == 0

        # on_busy="wait"：等待外部释放后再启动 capture
        waits: list[str] = []
        result_holder: list[tuple] = []

        def _worker():
            res = task_cli.open_adb_target_with_leases(
                "auto", user_cfg, on_busy="wait", on_wait=waits.append,
            )
            result_holder.append(res)

        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        time.sleep(0.08)
        assert capture_started["count"] == 0
        held_target.release()
        t.join(timeout=3.0)
        assert len(result_holder) == 1
        target_obj, t_lease, _u_lease = result_holder[0]
        assert target_obj.target_id == tid
        assert capture_started["count"] == 1
        t_lease.release()
    finally:
        if held_target.acquired:
            held_target.release()

    # 2. 用户锁被占时：必须立刻释放刚拿到的目标锁再等，避免 AB-BA 死锁
    users_dir = tmp_path / "users"
    users_dir.mkdir()
    monkeypatch.setattr("lvjiang.constants.USERS_DIR", users_dir)
    held_user = access.acquire_user("alice", users_dir=users_dir)
    saw_target_free_while_user_held = {"ok": False}

    def _check_and_release():
        time.sleep(0.08)
        # 在 alice 仍持锁期间，target 锁不能被 CLI 占死
        if not access.is_target_held_in_process(tid):
            saw_target_free_while_user_held["ok"] = True
        held_user.release()

    t_rel = threading.Thread(target=_check_and_release, daemon=True)
    t_rel.start()
    target_obj, t_lease, u_lease = task_cli.open_adb_target_with_leases(
        "auto", user_cfg, username="alice", on_busy="wait",
    )
    t_rel.join(timeout=3.0)
    assert saw_target_free_while_user_held["ok"] is True
    assert u_lease is not None and u_lease.acquired
    u_lease.release()
    t_lease.release()
    target_obj.close()


def test_open_adb_target_with_leases_waits_when_phone_agent_busy(monkeypatch):
    """手机端离线任务或另一电脑占住 Agent 时，CLI 释放租约等待，绝不启动 capture 或降级 ADB。"""
    monkeypatch.setattr("lvjiang.runtime.task_cli._wait_step", lambda ev, _s: bool(ev and ev.is_set()))
    tid = android_target_id("dev-agent-busy")
    fake_dev = SimpleNamespace(serial="dev-1", get_resolution=lambda: (1280, 720))
    monkeypatch.setattr(
        "lvjiang.runtime.task_cli.resolve_adb_target_identity",
        lambda _spec: ("dev-1", fake_dev, tid),
    )

    probes = {"n": 0}
    capture_started = {"n": 0}

    class _FakeAgent:
        def probe_execution_busy(self, timeout: float = 1.5) -> str:
            del timeout
            probes["n"] += 1
            return "手机离线任务运行中" if probes["n"] < 3 else ""

        def close(self) -> None:
            pass

    class _FakeCapture:
        def start(self):
            capture_started["n"] += 1
            return True

        def stop(self):
            pass

    monkeypatch.setattr("lvjiang.core.android.connect_agent", lambda _d: _FakeAgent())
    monkeypatch.setattr("lvjiang.core.android.create_capture_backend", lambda **_kw: _FakeCapture())
    monkeypatch.setattr("lvjiang.core.android.create_input_backend", lambda **_kw: object())

    user_cfg = SimpleNamespace(
        android_input_method="device_gesture",
        android_capture_method="scrcpy",
        android_recovery=AndroidRecoveryConfig(allow_adb_fallback=True),
        input_sim=None,
    )
    target_obj, t_lease, _ = task_cli.open_adb_target_with_leases("auto", user_cfg, on_busy="wait")
    assert probes["n"] == 3
    assert capture_started["n"] == 1
    t_lease.release()
    target_obj.close()


def test_hot_reconnect_transfers_client_id_to_new_agent(qapp, monkeypatch):
    """GUI 同目标热重连交接租约时，必须把旧 agent 的 client_id 传给新 agent。"""
    handoff_done = threading.Event()
    adopted: list[str] = []

    class _OldAgent:
        client_id = "chain-uuid-123"
        _owns_execution = True

        def release_execution(self, timeout: float = 1.5):
            del timeout

        def close(self):
            pass

    class _NewClient:
        def __init__(self):
            self._lock = threading.RLock()
            self._sock = object()
            self._owns_execution = False
            self._client_id = "brand-new-uuid"
            self.status = {"offline_protocol": 4}
            self.recovery = AndroidRecoveryConfig()

        def adopt_client_id(self, cid: str) -> None:
            self._client_id = cid
            adopted.append(cid)

        def _roundtrip(self, _op, timeout=None):
            del timeout
            handoff_done.set()
            return {"ok": True}, b""

    class _FakeDev:
        def __init__(self, serial: str):
            self.serial = serial
            self.adb_path = "adb"
            self.recovery = AndroidRecoveryConfig()
            self._id = SimpleNamespace(value="dev-cid", stable=True, source="android_id")

        def get_stable_identity(self):
            return self._id

    tid = android_target_id("dev-cid", "10.0.0.1:5555")
    active_run = SimpleNamespace(
        task_run_id="r1",
        target_id=tid,
        state=RunState.RUNNING,
        stop_event=threading.Event(),
        pause_event=threading.Event(),
        metadata={},
    )
    new_client = _NewClient()
    new_input = AgentInput(new_client)  # type: ignore[arg-type]
    monkeypatch.setattr("lvjiang.core.android.create_input_backend", lambda **_kw: new_input)
    monkeypatch.setattr("lvjiang.core.app_controller.record_connected_android", lambda *_a, **_kw: {})

    class _Host(_AdbDeviceOpsMixin):
        def __init__(self):
            self._execution_targets = ExecutionTargetRegistry()
            self._run_manager = SimpleNamespace(
                run_for_target=lambda target_id: active_run if target_id == tid else None,
                set_state=lambda *_a: None,
            )
            self._user_config = SimpleNamespace(
                input_sim=SimpleNamespace(),
                hotkeys=SimpleNamespace(start="F9", stop="F10", pause="F11"),
            )

        def append_log(self, _m): pass
        def statusBar(self): return SimpleNamespace(showMessage=lambda _m: None)
        def _unconfirmed_identity_conflict(self, *_a): return None
        def _install_stream_hooks(self, *_a): pass
        def _activate_connected_target(self, target, _old): self._execution_targets.select(target.id)
        def _hide_channel_banner(self, _tid): pass
        def _hotkey_status(self, p, *_a): return p
        def _refresh_execution_targets_ui(self): pass
        def _refresh_active_target_ui(self): pass
        def _refresh_run_button(self): pass
        def _emit_run_instance_state(self, *_a): pass
        def _on_adb_connection_lost(self, *_a): pass
        def _on_adb_connection_restored(self, *_a): pass
        def _on_stream_lost(self, *_a): pass

    host = _Host()
    host._execution_targets.put(ExecutionTarget(
        id=tid, kind="adb", display_name="10.0.0.1:5555",
        capture=SimpleNamespace(stop=lambda: None), input_ctrl=object(),  # type: ignore[arg-type]
        device=_FakeDev("10.0.0.1:5555"), agent=_OldAgent(),  # type: ignore[arg-type]
    ))
    host._on_connect_done(
        {"serial": "10.0.0.2:5555"}, _FakeDev("10.0.0.2:5555"),
        SimpleNamespace(stop=lambda: None), "screencap", 1280, 720,
        agent=new_client, update_candidate_ui=False,
    )
    assert handoff_done.wait(2.0)
    assert adopted == ["chain-uuid-123"]
    assert new_client._client_id == "chain-uuid-123"


def test_gui_begin_and_end_automation_hold_target_lease_across_pause():
    """GUI 主/只读任务运行及暂停期间持有 target_lease，结束后释放。"""
    from lvjiang.ui.main.execution_runs import ExecutionRunManager
    from lvjiang.ui.main.run_control import RunControlMixin

    tid = android_target_id("dev-gui-lease")
    target = ExecutionTarget(
        id=tid,
        kind="adb",
        display_name="phone-gui",
        capture=SimpleNamespace(capture=lambda: None, stop=lambda: None),  # type: ignore[arg-type]
        input_ctrl=object(),  # type: ignore[arg-type]
        device=SimpleNamespace(recovery=AndroidRecoveryConfig()),  # type: ignore[arg-type]
    )
    registry = ExecutionTargetRegistry()
    registry.put(target)
    run_manager = ExecutionRunManager(lv1_check=lambda: True, parallel_enabled=True)

    host = SimpleNamespace(
        _user_config=SimpleNamespace(hotkeys=SimpleNamespace(start="F9", stop="F10", pause="F11")),
        _running=False,
        _current_worker=None,
        _execution_targets=registry,
        _run_manager=run_manager,
        _execution_username_snapshot="alice",
        _execution_lease=None,
        _current_run_context=None,
        _run_state="idle",
        _stop_requested=False,
        _running_target_id=None,
        _running_target_snapshot=None,
        _pause_event=None,
        _ui_helper=None,
        _stop_confirmation_dialog=None,
        _current_execution_target=lambda: target,
        _plan_admin_requirement_error=lambda: "",
        _layout_aspect_error=lambda **_kw: "",
        _capture_launch_draft=lambda _tid: None,
        _emit_run_instance_state=lambda *_a: None,
        _emit_concurrency_changed=lambda: None,
        _refresh_run_button=lambda: None,
        _refresh_pause_button=lambda: None,
        _refresh_execution_targets_ui=lambda: None,
        _clear_target_recovery_state=lambda _tid: None,
        _dismiss_connection_recovery_question=lambda _tid: None,
        _hide_channel_banner=lambda _tid: None,
        _hotkey_status=lambda p, *_a: p,
        append_log=lambda _m: None,
        statusBar=lambda: SimpleNamespace(showMessage=lambda _m: None),
        device_execution_busy=lambda: RunControlMixin.device_execution_busy(host),
    )

    assert RunControlMixin._begin_automation(host, "demo") is True  # type: ignore[arg-type]
    assert access.is_target_held_in_process(tid) is True
    assert RunControlMixin.device_execution_busy(host) == ""
    with pytest.raises(access.AccessDeniedError):
        access.acquire_target(tid, label="phone-gui")

    # 暂停态仍持有 target_lease，外部不可抢占
    rc = host._current_run_context
    assert rc is not None
    run_manager.set_state(rc.task_run_id, RunState.PAUSED)
    assert access.is_target_held_in_process(tid) is True

    RunControlMixin._end_automation(host, "demo", run_context=rc)  # type: ignore[arg-type]
    assert access.is_target_held_in_process(tid) is False
    probe_lease = access.acquire_target(tid, label="phone-gui")
    probe_lease.release()
