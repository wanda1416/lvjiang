"""08.1 Phase C：ExecutionGate 无 UI 并发拦截、Windows 前后台锁、暂停放行与恢复抢占测试。"""
from __future__ import annotations

import threading

from lvjiang.core.access import AccessDeniedError, acquire_target, acquire_user
from lvjiang.runtime.execution import (
    ExecutionGate,
    ExecutionRequest,
    GateDenial,
    resolve_target_lock_key,
    windows_target_lock_key,
)


def test_windows_target_lock_keys_and_rebind(tmp_path) -> None:
    assert windows_target_lock_key(background_mode=False, pid=100, hwnd=1) == "windows:desktop"
    assert windows_target_lock_key(background_mode=True, pid=100, hwnd=1) == "windows:pid:100"
    assert resolve_target_lock_key("adb", "android:abc") == "android:abc"

    gate = ExecutionGate(parallel_enabled=True, lv1_check=lambda: True, lock_dir=tmp_path)

    # 前台模式锁整机：不同 pid 也冲突
    fg_req_1 = ExecutionRequest(
        kind="task", target_id="window", username="", mode="production",
        target_kind="windows", target_lock_key="windows:desktop", label="前台1",
    )
    fg_req_2 = ExecutionRequest(
        kind="task", target_id="window_b", username="", mode="production",
        target_kind="windows", target_lock_key="windows:desktop", label="前台2",
    )
    d1, l1 = gate.try_acquire(fg_req_1, acquire_user_lock=False)
    assert d1.allowed and l1 is not None
    d2, l2 = gate.try_acquire(fg_req_2, acquire_user_lock=False)
    assert not d2.allowed and d2.denial_code == GateDenial.TARGET_BUSY and l2 is None
    gate.release(l1.lease_id)

    # 后台模式锁进程：不同 pid 可并发，且 rebind_target_lock 迁移 pid 锁
    bg_req_1 = ExecutionRequest(
        kind="task", target_id="win1", username="", mode="production",
        target_kind="windows", target_lock_key="windows:pid:101", label="后台101",
    )
    bg_req_2 = ExecutionRequest(
        kind="task", target_id="win2", username="", mode="production",
        target_kind="windows", target_lock_key="windows:pid:202", label="后台202",
    )
    d1, l1 = gate.try_acquire(bg_req_1, acquire_user_lock=False)
    d2, l2 = gate.try_acquire(bg_req_2, acquire_user_lock=False)
    assert d1.allowed and l1 is not None
    assert d2.allowed and l2 is not None

    assert gate.rebind_target_lock(l1.lease_id, "windows:pid:303", label="后台303") is True
    # 原 pid:101 锁已释放，外部可拿；新 pid:303 锁已持有，外部不可拿
    old_os = acquire_target("windows:pid:101", lock_dir=tmp_path)
    old_os.release()
    try:
        acquire_target("windows:pid:303", lock_dir=tmp_path)
        raise AssertionError("windows:pid:303 应当仍在持有")
    except AccessDeniedError:
        pass
    gate.release(l1.lease_id)
    gate.release(l2.lease_id)


def test_target_to_user_lock_rollback_on_busy_user(tmp_path) -> None:
    users_dir = tmp_path / "users"
    users_dir.mkdir()
    gate = ExecutionGate(parallel_enabled=True, lv1_check=lambda: True, lock_dir=tmp_path)

    held_user = acquire_user("alice", users_dir)
    try:
        req = ExecutionRequest(
            kind="task",
            target_id="android:dev1",
            target_lock_key="android:dev1",
            username="alice",
            users_dir=users_dir,
            mode="production",
        )
        decision, lease = gate.try_acquire(req, acquire_user_lock=True)
        assert not decision.allowed
        assert decision.denial_code == GateDenial.USER_BUSY
        assert lease is None

        # target_lease 必须已回滚释放，绝不能泄漏
        t_check = acquire_target("android:dev1", lock_dir=tmp_path)
        t_check.release()
    finally:
        held_user.release()


def test_pause_allows_pass_and_resume_blocks_if_preempted(tmp_path) -> None:
    users_dir = tmp_path / "users"
    users_dir.mkdir()
    gate = ExecutionGate(parallel_enabled=True, lv1_check=lambda: True, lock_dir=tmp_path)

    prod_req = ExecutionRequest(
        kind="task",
        target_id="android:dev1",
        target_lock_key="android:dev1",
        username="alice",
        users_dir=users_dir,
        mode="production",
        source="direct",
        label="日常任务",
    )
    d_prod, l_prod = gate.try_acquire(prod_req, acquire_user_lock=True)
    assert d_prod.allowed and l_prod is not None

    # 运行中：辅助调试与新任务均被拒绝
    aux_req = ExecutionRequest(
        kind="auxiliary",
        target_id="android:dev1",
        target_lock_key="android:dev1",
        username="alice",
        users_dir=users_dir,
        mode="debug_test",
        source="debug",
        label="脚本调试",
    )
    d_aux, _ = gate.try_acquire(aux_req, acquire_user_lock=True)
    assert not d_aux.allowed and d_aux.denial_code == GateDenial.TARGET_BUSY

    # 暂停主任务：允许暂停期其他任务/调试通过
    gate.mark_paused(l_prod.lease_id)
    d_aux2, l_aux2 = gate.try_acquire(aux_req, acquire_user_lock=True)
    assert d_aux2.allowed and l_aux2 is not None
    assert l_prod.preempted_during_pause is True

    # 暂停期抢占尚未结束时，主任务 F11 恢复必须被拦截
    resume_denied = gate.try_resume(l_prod.lease_id)
    assert not resume_denied.allowed
    assert resume_denied.denial_code == GateDenial.RESUME_BLOCKED
    assert "脚本调试" in resume_denied.reason

    # 即使原暂停方提前结束释放，借用者仍安全接管底层跨进程锁，不提前放空
    gate.release(l_prod.lease_id)
    try:
        acquire_target("android:dev1", lock_dir=tmp_path)
        raise AssertionError("借用者仍运行时不应提前释放目标锁")
    except AccessDeniedError:
        pass
    gate.release(l_aux2.lease_id)
    t_free = acquire_target("android:dev1", lock_dir=tmp_path)
    t_free.release()


def test_idle_auxiliary_blocks_new_production_and_acquire_wait_polls(tmp_path) -> None:
    gate = ExecutionGate(parallel_enabled=True, lv1_check=lambda: True, lock_dir=tmp_path)

    aux_req = ExecutionRequest(
        kind="auxiliary", target_id="window", target_lock_key="windows:desktop",
        mode="debug_test", source="debug", label="宏录制",
    )
    d_aux, l_aux = gate.try_acquire(aux_req, acquire_user_lock=False)
    assert d_aux.allowed and l_aux is not None
    assert gate.has_active_auxiliary("window") is True

    prod_req = ExecutionRequest(
        kind="task", target_id="window", target_lock_key="windows:desktop",
        mode="production", source="direct", busy_policy="reject", label="日常",
    )
    d_prod, _ = gate.try_acquire(prod_req, acquire_user_lock=False)
    assert not d_prod.allowed and d_prod.denial_code == GateDenial.TARGET_BUSY

    # busy_policy="wait" 在释放后自动放行
    wait_req = ExecutionRequest(
        kind="task", target_id="window", target_lock_key="windows:desktop",
        mode="production", source="cli", busy_policy="wait", label="CLI",
    )
    waited_msgs: list[str] = []
    release_timer = threading.Timer(0.05, lambda: gate.release(l_aux.lease_id))
    release_timer.start()
    try:
        d_wait, l_wait = gate.acquire_wait(
            wait_req,
            acquire_user_lock=False,
            poll_interval=0.02,
            wait_timeout=2.0,
            on_wait=waited_msgs.append,
        )
    finally:
        release_timer.cancel()
    assert d_wait.allowed and l_wait is not None
    assert waited_msgs
    gate.release(l_wait.lease_id)
