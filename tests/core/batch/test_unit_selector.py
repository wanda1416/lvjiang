"""编排层选人（select_user）、TOCTOU 排除重选与锁冲突延期回归测试。"""
from __future__ import annotations

from types import SimpleNamespace

from lvjiang.core.access import acquire_user_resources
from lvjiang.core.users.document import User, save_user_metadata
from lvjiang.runtime.batch import scheduler as sched_mod
from lvjiang.runtime.batch.config import (
    BatchWorkflows,
    validate_unit_workflows,
)
from lvjiang.runtime.batch.models import (
    ST_SKIPPED,
    BatchContext,
    BatchRunSpec,
    BatchScript,
    BatchStageResult,
)
from lvjiang.runtime.batch.stages import SelectUserResult


def test_validate_unit_workflows_requires_select_user_for_attr_mode() -> None:
    msg = validate_unit_workflows(
        "account",
        BatchWorkflows(prepare_item="batch/prepare_item.wf"),
        group_name="测试组",
    )
    assert "用户选择" in msg
    assert validate_unit_workflows(
        "account",
        BatchWorkflows(
            select_user="batch/select_user_by_attr.wf",
            prepare_item="batch/prepare_item.wf",
        ),
    ) == ""
    assert validate_unit_workflows("user", BatchWorkflows()) == ""

def test_batch_scheduler_select_user_toctou_and_all_conflict_deferral(
    tmp_path, monkeypatch,
) -> None:
    users_dir = tmp_path / "users"
    save_user_metadata(User("u1", attributes={"account": "acc1"}), users_dir)
    save_user_metadata(User("u2", attributes={"account": "acc2"}), users_dir)
    save_user_metadata(User("u3", attributes={"account": "acc3"}), users_dir)

    monkeypatch.setattr(
        "lvjiang.core.history.daily.try_create_batch_run", lambda **kw: None,
    )
    monkeypatch.setattr(
        sched_mod.BatchScheduler, "_needs_portrait_recovery", lambda self: False,
    )

    spec = BatchRunSpec(
        group_id="g1",
        name="属性选人测试",
        entries=("acc_unit",),
        candidate_usernames=("u1", "u2", "u3"),
        scripts=(BatchScript(id="s1", name="任务1", wf_file="a.wf", scope="daily"),),
        execution_unit_key="team",
        workflows=BatchWorkflows(
            select_user="batch/select_user_by_attr.wf",
            prepare_item="batch/prepare_item.wf",
        ),
    )
    # 覆写 _unit_members 方便构造同一单元下的三个候选用户
    ctx = BatchContext(None, None, None, None, record_history=False)
    sm = SimpleNamespace(_users_dir=users_dir, load=lambda u: {}, save=lambda u, s: None)
    sched = sched_mod.BatchScheduler(spec, ctx, sm, lambda: False)
    sched._unit_members = {"acc_unit": ["u1", "u2", "u3"]}
    sched._user_attributes = {
        "u1": {"account": "acc1", "team": "acc_unit"},
        "u2": {"account": "acc2", "team": "acc_unit"},
        "u3": {"account": "acc3", "team": "acc_unit"},
    }
    for u in ("u1", "u2", "u3"):
        sched._member_task_plan[(u, "s1")] = SimpleNamespace(
            run_idx=0, username=u, script=spec.scripts[0], params={}, parameter_source="global",
        )

    # 场景 A：u1 在选人后加锁瞬间发生 TOCTOU 抢占，重选 u2 并成功执行
    held_u1 = acquire_user_resources("u1", users_dir=users_dir)
    # 模拟探测阶段未发现 u1 冲突，加锁瞬间被抢占
    select_calls: list[list[str]] = []
    real_is_held = __import__("lvjiang.core.access", fromlist=["is_user_resources_held"]).is_user_resources_held

    def fake_select(self, run_idx, unit, available_members, batch_state, round_number):
        select_calls.append(list(available_members))
        return SelectUserResult(status="success", username=available_members[0], state=batch_state)

    monkeypatch.setattr(sched_mod.BatchScheduler, "_run_select_user", fake_select)
    monkeypatch.setattr(
        "lvjiang.core.access.is_user_resources_held",
        lambda name, **kw: (False, "") if name == "u1" and len(select_calls) == 0 else real_is_held(name, **kw),
    )
    monkeypatch.setattr(
        sched_mod.BatchScheduler,
        "_run_stage",
        lambda self, phase, wf, run_idx, username, state, *a, **kw: BatchStageResult(
            status="success", state=state,
        ),
    )
    monkeypatch.setattr(
        sched_mod.BatchScheduler,
        "_run_script",
        lambda self, script, session, username, *, params=None: {"ok": True},
    )

    try:
        sched._run_locked()
    finally:
        held_u1.release()

    assert select_calls == [["u1", "u2", "u3"], ["u2", "u3"]]
    entries = list(sched._last_summary["entries"].values())
    assert entries[0]["username"] == "u2"
    assert sched._last_summary["status"] == "completed"


def test_batch_scheduler_all_members_locked_defers_without_calling_select_user(
    tmp_path, monkeypatch,
) -> None:
    users_dir = tmp_path / "users"
    save_user_metadata(User("u1", attributes={"account": "acc1"}), users_dir)

    monkeypatch.setattr(
        "lvjiang.core.history.daily.try_create_batch_run", lambda **kw: None,
    )
    monkeypatch.setattr(
        sched_mod.BatchScheduler, "_needs_portrait_recovery", lambda self: False,
    )

    spec = BatchRunSpec(
        group_id="g1",
        name="全锁冲突延期测试",
        entries=("acc1",),
        candidate_usernames=("u1",),
        scripts=(BatchScript(id="s1", name="任务1", wf_file="a.wf", scope="daily"),),
        execution_unit_key="account",
        workflows=BatchWorkflows(
            select_user="batch/select_user_by_attr.wf",
            prepare_item="batch/prepare_item.wf",
        ),
    )
    ctx = BatchContext(None, None, None, None, record_history=False)
    sm = SimpleNamespace(_users_dir=users_dir, load=lambda u: {}, save=lambda u, s: None)
    stop_after_one = [False]
    sched = sched_mod.BatchScheduler(spec, ctx, sm, lambda: stop_after_one[0])

    select_called = []
    monkeypatch.setattr(
        sched_mod.BatchScheduler,
        "_run_select_user",
        lambda *a, **kw: select_called.append(1),
    )
    monkeypatch.setattr(
        sched_mod.BatchScheduler,
        "_run_stage",
        lambda self, phase, wf, run_idx, username, state, *a, **kw: BatchStageResult(
            status="success", state=state,
        ),
    )

    held = acquire_user_resources("u1", users_dir=users_dir)
    # 第一次冲突记延期后停止循环，验证未调用 select_user 且未记业务 skipped
    orig_emit = sched._emit_progress

    def _stop_on_defer(*a, **kw):
        orig_emit(*a, **kw)

    orig_log = sched._log

    def _log_hook(msg, level="info"):
        orig_log(msg, level)
        if "暂不可执行" in msg:
            stop_after_one[0] = True

    sched._log = _log_hook  # type: ignore[method-assign]
    try:
        sched._run_locked()
    finally:
        held.release()

    assert select_called == []
    entry = next(iter(sched._last_summary["entries"].values()))
    assert entry["prepare"] == ST_SKIPPED
    assert entry["scripts"] == {}  # 未进入终态 skipped，保持待延期重试


def test_batch_run_spec_auto_derives_exclusive_attrs_from_unit_key(tmp_path, monkeypatch) -> None:
    assert BatchRunSpec(execution_unit_key="user").exclusive_attrs == ()
    assert BatchRunSpec(execution_unit_key="account").exclusive_attrs == ("account",)
    assert BatchRunSpec(execution_unit_key="phone").exclusive_attrs == ("phone",)

    users_dir = tmp_path / "users"
    save_user_metadata(User("u1", attributes={"phone": "1380000"}), users_dir)
    save_user_metadata(User("u2", attributes={"phone": "1380000"}), users_dir)

    spec = BatchRunSpec(
        name="phone-unit",
        entries=("1380000",),
        candidate_usernames=("u1", "u2"),
        scripts=(BatchScript(id="s1", name="任务1", wf_file="a.wf", scope="daily"),),
        execution_unit_key="phone",
        workflows=BatchWorkflows(
            select_user="batch/select_user_by_attr.wf",
            prepare_item="batch/prepare_item.wf",
        ),
    )
    ctx = BatchContext(None, None, None, None, record_history=False)
    sm = SimpleNamespace(_users_dir=users_dir, load=lambda u: {}, save=lambda u, s: None)
    stop_after_one = [False]
    sched = sched_mod.BatchScheduler(spec, ctx, sm, lambda: stop_after_one[0])

    # 仅持有 u1 的 phone 资源锁，u2 共享同一 phone 应自动被推导出并拦截
    held = acquire_user_resources("u1", users_dir=users_dir, exclusive_attrs=("phone",))
    select_called = []
    monkeypatch.setattr(
        sched_mod.BatchScheduler,
        "_run_select_user",
        lambda *a, **kw: select_called.append(1),
    )
    orig_log = sched._log

    def _log_hook(msg, level="info"):
        orig_log(msg, level)
        if "暂不可执行" in msg:
            stop_after_one[0] = True

    sched._log = _log_hook  # type: ignore[method-assign]
    try:
        sched._run_locked()
    finally:
        held.release()

    assert select_called == []
