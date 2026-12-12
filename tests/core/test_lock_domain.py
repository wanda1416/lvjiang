"""资源互斥锁域（CompositeLease / app.yaml 配置 / 暂停借用 / user_write_access 边界）测试。"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from lvjiang.core import access
from lvjiang.core.users.document import User, save_user_metadata
from lvjiang.runtime.execution import ExecutionGate, ExecutionRequest, GateDenial


def _child(code: str, root: Path) -> str:
    env = {
        **dict(__import__("os").environ),
        "LVJIANG_ROOT": str(root),
        "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"),
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
    }
    res = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    assert res.returncode == 0, res.stderr
    return res.stdout.strip()


def test_default_lock_is_username_only_without_hardcoded_account(tmp_path) -> None:
    users_dir = tmp_path / "users"
    save_user_metadata(User("u1", attributes={"account": "acc_shared"}), users_dir)
    save_user_metadata(User("u2", attributes={"account": "acc_shared"}), users_dir)

    # 未传 exclusive_attrs 时，框架不预设 account 互斥
    lease1 = access.acquire_user_resources("u1", users_dir=users_dir)
    try:
        assert access.is_user_resources_held("u2", users_dir=users_dir) == (False, "")
        lease2 = access.acquire_user_resources("u2", users_dir=users_dir)
        lease2.release()
    finally:
        lease1.release()


def test_same_exclusive_attr_blocks_concurrent_users_and_empty_attr_degrades(tmp_path) -> None:
    users_dir = tmp_path / "users"
    save_user_metadata(User("u1", attributes={"account": "acc_shared", "phone": "p1"}), users_dir)
    save_user_metadata(User("u2", attributes={"account": "acc_shared", "phone": "p1"}), users_dir)
    save_user_metadata(User("u3", attributes={"account": "acc_other", "phone": "p2"}), users_dir)
    save_user_metadata(User("u_empty1", attributes={}), users_dir)
    save_user_metadata(User("u_empty2", attributes={"account": ""}), users_dir)

    lease1 = access.acquire_user_resources("u1", users_dir=users_dir, exclusive_attrs=("phone",))
    try:
        # 同互斥属性（任意属性名，如 phone）另一用户被阻塞
        with pytest.raises(access.AccessDeniedError):
            access.acquire_user_resources("u2", users_dir=users_dir, exclusive_attrs=("phone",))

        held, label = access.is_user_resources_held("u2", users_dir=users_dir, exclusive_attrs=("phone",))
        assert held is True
        assert "attr:phone:p1" in label

        # 不同属性值可并发
        lease3 = access.acquire_user_resources("u3", users_dir=users_dir, exclusive_attrs=("phone",))
        lease3.release()

        # 编辑同资源另一用户的资料（user_write_access 仅锁用户名）不被阻塞
        with access.user_write_access("u2", users_dir):
            pass

        # 空属性退化为仅锁用户名，互不阻塞
        le1 = access.acquire_user_resources("u_empty1", users_dir=users_dir, exclusive_attrs=("phone",))
        le2 = access.acquire_user_resources("u_empty2", users_dir=users_dir, exclusive_attrs=("phone",))
        le1.release()
        le2.release()
    finally:
        lease1.release()

    # 释放后 u2 可正常获取，且 is_user_resources_held 探测不保留锁
    assert access.is_user_resources_held("u2", users_dir=users_dir, exclusive_attrs=("phone",)) == (False, "")
    lease2 = access.acquire_user_resources("u2", users_dir=users_dir, exclusive_attrs=("phone",))
    lease2.release()


def test_custom_lock_key_resolver_and_cross_process_probe(tmp_path, monkeypatch) -> None:
    from lvjiang import constants

    monkeypatch.setattr(constants, "SESSION_CONFIG_DIR", tmp_path / "config/session")
    users = tmp_path / "config/session/users"
    save_user_metadata(User("a1", attributes={"phone": "p1"}), users)
    save_user_metadata(User("a2", attributes={"phone": "p1"}), users)

    access.register_lock_key_resolver(
        lambda uname, _ud, _fa: [("custom", "slotA")] if uname.startswith("a") else [],
    )
    assert access.user_resource_lock_keys("a1", users_dir=users) == ("custom:slotA", "user:a1")
    access.register_lock_key_resolver(None)

    lease = access.acquire_user_resources("a1", users_dir=users, exclusive_attrs=("phone",))
    try:
        out = _child(
            """
from lvjiang.core.access import is_user_resources_held, acquire_user_resources, AccessDeniedError
held, _ = is_user_resources_held('a2', exclusive_attrs=('phone',))
print(held)
try:
    acquire_user_resources('a2', exclusive_attrs=('phone',))
    print('unexpected')
except AccessDeniedError:
    print('blocked')
""",
            tmp_path,
        )
        assert out.splitlines() == ["True", "blocked"]
    finally:
        lease.release()

    # 释放后跨进程探测为 False 且不保留锁
    out_free = _child(
        """
from lvjiang.core.access import is_user_resources_held, acquire_user_resources
print(is_user_resources_held('a2', exclusive_attrs=('phone',))[0])
l = acquire_user_resources('a2', exclusive_attrs=('phone',))
l.release()
print('ok')
""",
        tmp_path,
    )
    assert out_free.splitlines() == ["False", "ok"]


def test_execution_gate_paused_borrow_keeps_attr_occupied(tmp_path) -> None:
    users_dir = tmp_path / "users"
    save_user_metadata(User("u1", attributes={"account": "acc1"}), users_dir)
    save_user_metadata(User("u2", attributes={"account": "acc1"}), users_dir)
    gate = ExecutionGate(parallel_enabled=True, lv1_check=lambda: True, lock_dir=tmp_path)

    d1, l1 = gate.try_acquire(
        ExecutionRequest(
            kind="task",
            target_id="dev1",
            target_lock_key="dev1",
            username="u1",
            users_dir=users_dir,
            exclusive_attrs=("account",),
            mode="production",
            label="主任务",
        )
    )
    assert d1.allowed and l1 is not None

    # 同属性 u2 在 dev2 上被门禁 USER_BUSY 拦截且不持目标锁
    d2, l2 = gate.try_acquire(
        ExecutionRequest(
            kind="task",
            target_id="dev2",
            target_lock_key="dev2",
            username="u2",
            users_dir=users_dir,
            exclusive_attrs=("account",),
            mode="production",
            label="并发任务",
        )
    )
    assert not d2.allowed and d2.denial_code == GateDenial.USER_BUSY and l2 is None

    # 暂停 l1，同进程借用者获取 dev1 + u1
    gate.mark_paused(l1.lease_id)
    d_aux, l_aux = gate.try_acquire(
        ExecutionRequest(
            kind="auxiliary",
            target_id="dev1",
            target_lock_key="dev1",
            username="u1",
            users_dir=users_dir,
            exclusive_attrs=("account",),
            mode="debug_test",
            label="调试",
        )
    )
    assert d_aux.allowed and l_aux is not None

    # 主任务先释放时，借用者接管整份 CompositeLease（含 attr:account:acc1）
    gate.release(l1.lease_id)
    assert gate.is_user_conflicting("u2", users_dir=users_dir, exclusive_attrs=("account",))[0] is True

    gate.release(l_aux.lease_id)
    assert gate.is_user_conflicting("u2", users_dir=users_dir, exclusive_attrs=("account",))[0] is False


def test_execution_gate_paused_borrow_requires_covering_resource_keys(tmp_path) -> None:
    users_dir = tmp_path / "users"
    save_user_metadata(User("u1", attributes={"account": "acc1"}), users_dir)
    gate = ExecutionGate(parallel_enabled=True, lv1_check=lambda: True, lock_dir=tmp_path)

    # 主任务未持有 attr:account:acc1，仅锁 user:u1
    d1, l1 = gate.try_acquire(
        ExecutionRequest(
            kind="task",
            target_id="dev1",
            target_lock_key="dev1",
            username="u1",
            users_dir=users_dir,
            exclusive_attrs=(),
            mode="production",
        )
    )
    assert d1.allowed and l1 is not None
    gate.mark_paused(l1.lease_id)

    # 借用方要求额外互斥属性 account 时，不能绕过加锁假装已持有 attr:account:acc1
    d2, l2 = gate.try_acquire(
        ExecutionRequest(
            kind="auxiliary",
            target_id="dev1",
            target_lock_key="dev1",
            username="u1",
            users_dir=users_dir,
            exclusive_attrs=("account",),
            mode="debug_test",
        )
    )
    assert not d2.allowed and d2.denial_code == GateDenial.USER_BUSY and l2 is None
    gate.release(l1.lease_id)

