"""Batch user leases cover preparation, execution, persistence and cleanup."""
from types import SimpleNamespace

import pytest

from lvjiang.core.access import AccessDeniedError, acquire_user
from lvjiang.core.config.session import reset_session_store
from lvjiang.core.config.users import SessionManager
from lvjiang.core.config.wf_configs import set_wf_config
from lvjiang.core.users.document import (
    User,
    save_user_metadata,
    set_user_workflow_params,
)
from lvjiang.runtime.batch.config import BatchConfigItem, BatchWorkflows
from lvjiang.runtime.batch.run import BatchRunDraft
from lvjiang.ui.batch.batch_report import BatchReport
from lvjiang.ui.batch.batch_runner import (
    ST_NOT_RUN,
    ST_PENDING,
    ST_SKIPPED,
    BatchCheckResult,
    BatchContext,
    BatchRunSpec,
    BatchScript,
    BatchStageResult,
    BatchWorker,
)
from lvjiang.ui.main.window import MainWindow


def test_batch_ui_waits_for_thread_exit_before_releasing_worker():
    order = []
    worker = SimpleNamespace(wait=lambda: order.append("thread exited"))
    tab = SimpleNamespace(
        on_batch_finished=lambda summary: order.append("tab unlocked"))
    host = SimpleNamespace(
        _current_worker=worker,
        _batch_tab=tab,
        _end_automation=lambda name: order.append("worker released"),
    )

    MainWindow._on_batch_worker_finished(host)

    assert order == ["thread exited", "tab unlocked", "worker released"]


def make_worker(tmp_path, monkeypatch, *, rounds=1):
    import lvjiang.core.history.daily as history
    monkeypatch.setattr(history, "try_create_batch_run", lambda **kw: None)
    monkeypatch.setattr(history, "try_create_task_run", lambda **kw: None)
    monkeypatch.setattr(BatchReport, "write", lambda self: None)
    worker = BatchWorker(
        BatchRunSpec(
            name="test",
            entries=("alice", "bob"),
            candidate_usernames=("alice", "bob"),
            scripts=(BatchScript("test", "test"),),
            rounds=rounds,
        ),
        BatchContext(None, None, None, None), SessionManager(tmp_path), lambda: False,
    )
    monkeypatch.setattr(worker, "_save_result", lambda *a: None)
    return worker


def test_batch_repeats_complete_user_sequence_by_round(tmp_path, monkeypatch, qapp):
    import lvjiang.core.history.daily as history

    worker = make_worker(tmp_path, monkeypatch, rounds=2)
    visits = []
    task_history = []
    progress = []
    monkeypatch.setattr(
        history, "try_create_task_run",
        lambda **kwargs: task_history.append(kwargs) or None,
    )
    worker.progress.connect(
        lambda round_number, index, user, script, status: progress.append(
            (round_number, index, user, script, status)))

    def stage(stage_name, wf, index=-1, username="", *args, **kwargs):
        if stage_name in ("prepare_item", "finish_item"):
            visits.append((kwargs["round_number"], stage_name, username))
        return BatchStageResult(state={})

    monkeypatch.setattr(worker, "_run_stage", stage)
    monkeypatch.setattr(worker, "_run_script", lambda *args, **kwargs: {})
    worker.run()

    assert visits == [
        (round_number, stage, username)
        for round_number in (1, 2)
        for username in ("alice", "bob")
        for stage in ("prepare_item", "finish_item")
    ]
    assert len(task_history) == 4
    assert [item["username"] for item in task_history] == [
        "alice", "bob", "alice", "bob",
    ]
    # 轮次边界先把整轮复位成「未执行」，轮到某个条目时才把它推进到「待执行」。
    resets = [(item[0], item[1]) for item in progress if item[4] == ST_NOT_RUN]
    assert resets == [(1, 0), (1, 1), (2, 0), (2, 1)]
    assert [item for item in progress if item[4] == ST_PENDING] == [
        (1, 0, "第 1 轮 · alice", "test", ST_PENDING),
        (1, 1, "第 1 轮 · bob", "test", ST_PENDING),
        (2, 0, "第 2 轮 · alice", "test", ST_PENDING),
        (2, 1, "第 2 轮 · bob", "test", ST_PENDING),
    ]


def test_single_user_direct_mode_skips_lifecycle_across_rounds(
    tmp_path, monkeypatch, qapp,
):
    import lvjiang.core.history.daily as history

    monkeypatch.setattr(history, "try_create_batch_run", lambda **kw: None)
    monkeypatch.setattr(history, "try_create_task_run", lambda **kw: None)
    monkeypatch.setattr(BatchReport, "write", lambda self: None)
    worker = BatchWorker(
        BatchRunSpec(
            name="test",
            entries=("alice",),
            candidate_usernames=("alice",),
            scripts=(BatchScript("test", "test"),),
            rounds=2,
            skip_lifecycle_for_single_item=True,
        ),
        BatchContext(None, None, None, None),
        SessionManager(tmp_path),
        lambda: False,
    )
    stages = []
    scripts = []
    logs = []
    monkeypatch.setattr(
        worker, "_run_stage",
        lambda stage, *args, **kwargs: (
            stages.append(stage) or BatchStageResult(state={})),
    )
    monkeypatch.setattr(
        worker, "_run_script",
        lambda script, session, username, **kwargs: (
            scripts.append(username) or {}),
    )
    monkeypatch.setattr(worker, "_save_result", lambda *args: None)
    worker.log.connect(logs.append)

    worker.run()

    assert stages == []
    assert scripts == ["alice", "alice"]
    assert "[批量] 单用户直通：跳过批量生命周期工作流" in logs


def test_single_user_can_force_lifecycle(tmp_path, monkeypatch, qapp):
    import lvjiang.core.history.daily as history

    monkeypatch.setattr(history, "try_create_batch_run", lambda **kw: None)
    monkeypatch.setattr(history, "try_create_task_run", lambda **kw: None)
    monkeypatch.setattr(BatchReport, "write", lambda self: None)
    worker = BatchWorker(
        BatchRunSpec(
            name="test",
            entries=("alice",),
            candidate_usernames=("alice",),
            scripts=(BatchScript("test", "test"),),
            skip_lifecycle_for_single_item=False,
        ),
        BatchContext(None, None, None, None),
        SessionManager(tmp_path),
        lambda: False,
    )
    stages = []
    monkeypatch.setattr(
        worker, "_run_stage",
        lambda stage, *args, **kwargs: (
            stages.append(stage) or BatchStageResult(state={})),
    )
    monkeypatch.setattr(worker, "_run_script", lambda *args, **kwargs: {})
    monkeypatch.setattr(worker, "_save_result", lambda *args: None)

    worker.run()

    assert stages == [
        "batch_setup", "prepare_item", "finish_item", "batch_teardown",
    ]


def test_batch_user_lock_covers_each_stage_and_saved_session(tmp_path, monkeypatch, qapp):
    worker = make_worker(tmp_path, monkeypatch)
    visits = []

    def stage(stage_name, wf, index=-1, username="", *args, **kwargs):
        if stage_name in ("prepare_item", "finish_item"):
            user = username
            with pytest.raises(AccessDeniedError):
                acquire_user(user, tmp_path)
            other = "bob" if user == "alice" else "alice"
            lease = acquire_user(other, tmp_path)
            lease.release()
            visits.append((stage_name, user))
        return BatchStageResult(state={})

    def run_script(script, session, username, *, params=None):
        with pytest.raises(AccessDeniedError):
            acquire_user(username, tmp_path)
        session["done"] = True
        return {}

    monkeypatch.setattr(worker, "_run_stage", stage)
    monkeypatch.setattr(worker, "_run_script", run_script)
    worker.run()
    assert visits == [(stage, user) for user in ("alice", "bob")
                      for stage in ("prepare_item", "finish_item")]
    for user in ("alice", "bob"):
        assert worker._session_manager.load(user)["done"] is True
        lease = acquire_user(user, tmp_path)
        lease.release()


def test_busy_user_is_skipped_without_failing_the_batch(tmp_path, monkeypatch, qapp):
    worker = make_worker(tmp_path, monkeypatch)
    stages = []
    executed = []
    logs = []
    monkeypatch.setattr(worker, "_run_stage", lambda stage, *args, **kwargs: (
        stages.append(stage) or BatchStageResult(state={})))
    monkeypatch.setattr(
        worker, "_run_script",
        lambda script, session, username, **kwargs: executed.append(username) or {},
    )
    worker.log.connect(logs.append)
    result = []
    worker.finished_all.connect(result.append)
    lease = acquire_user("alice", tmp_path)
    try:
        worker.run()
    finally:
        lease.release()

    assert executed == ["bob"]
    assert stages == ["batch_setup", "prepare_item", "finish_item",
                      "batch_teardown"]
    assert any("alice 跳过" in message and "正在执行任务" in message
               for message in logs)
    assert result[-1]["entries"]["alice"]["prepare"] == ST_SKIPPED
    assert result[-1]["entries"]["alice"]["finish"] == ST_SKIPPED
    assert "error" not in result[-1]


def test_skipped_prepare_does_not_run_scripts_or_finish(tmp_path, monkeypatch, qapp):
    worker = make_worker(tmp_path, monkeypatch)
    stages = []
    scripts = []

    def stage(stage_name, wf, index=-1, username="", *args, **kwargs):
        stages.append((stage_name, username))
        if stage_name == "prepare_item" and username == "alice":
            return BatchStageResult(status="skipped", state={})
        return BatchStageResult(state={})

    monkeypatch.setattr(worker, "_run_stage", stage)
    monkeypatch.setattr(
        worker, "_run_script",
        lambda script, session, username, **kwargs: scripts.append(username) or {},
    )
    worker.run()

    assert ("finish_item", "alice") not in stages
    assert ("finish_item", "bob") in stages
    assert scripts == ["bob"]


def test_batch_check_runs_for_every_user_and_round_before_prepare(
    tmp_path, monkeypatch, qapp,
):
    worker = make_worker(tmp_path, monkeypatch, rounds=2)
    checks = []
    stages = []
    scripts = []

    monkeypatch.setattr(
        worker, "_check_script",
        lambda script, username, **kwargs: (
            checks.append(username)
            or BatchCheckResult(status="skipped", message="额度已满")
        ),
    )
    monkeypatch.setattr(
        worker, "_run_stage",
        lambda stage, *args, **kwargs: (
            stages.append(stage) or BatchStageResult(state={})
        ),
    )
    monkeypatch.setattr(
        worker, "_run_script",
        lambda *args, **kwargs: scripts.append(args[2]) or {},
    )

    worker.run()

    assert checks == ["alice", "bob", "alice", "bob"]
    assert stages == ["batch_setup", "batch_teardown"]
    assert scripts == []


def test_any_executable_task_makes_the_user_run_all_tasks(
    tmp_path, monkeypatch, qapp,
):
    import lvjiang.core.history.daily as history

    monkeypatch.setattr(history, "try_create_batch_run", lambda **kw: None)
    monkeypatch.setattr(history, "try_create_task_run", lambda **kw: None)
    monkeypatch.setattr(BatchReport, "write", lambda self: None)
    worker = BatchWorker(
        BatchRunSpec(
            name="test",
            entries=("alice",),
            candidate_usernames=("alice",),
            scripts=(BatchScript("skip", "skip"), BatchScript("run", "run")),
            skip_lifecycle_for_single_item=False,
        ),
        BatchContext(None, None, None, None),
        SessionManager(tmp_path), lambda: False,
    )
    stages = []
    executed = []
    monkeypatch.setattr(
        worker, "_check_script",
        lambda script, username, **kwargs: (
            BatchCheckResult(status="skipped", message="无需执行")
            if script.id == "skip" else BatchCheckResult()
        ),
    )
    monkeypatch.setattr(
        worker, "_run_stage",
        lambda stage, *args, **kwargs: (
            stages.append(stage) or BatchStageResult(state={})
        ),
    )
    monkeypatch.setattr(
        worker, "_run_script",
        lambda script, *args, **kwargs: executed.append(script.id) or {},
    )
    monkeypatch.setattr(worker, "_save_result", lambda *args: None)

    worker.run()

    assert stages == [
        "batch_setup", "prepare_item", "finish_item", "batch_teardown",
    ]
    assert executed == ["skip", "run"]


def test_task_engine_uses_session_manager_users_dir(tmp_path, monkeypatch, qapp):
    worker = make_worker(tmp_path, monkeypatch)

    class Engine:
        users_dir = None
        session = None
        run_username = ""
        _save_callback = None

        def execute(self, workflow, initial_variables=None):
            assert self.users_dir == tmp_path
            assert initial_variables == {}
            return {}

    monkeypatch.setattr(worker, "_create_engine", lambda **kwargs: Engine())
    monkeypatch.setattr(
        "lvjiang.workflows.discovery.resolve_workflow_path",
        lambda wf_file, script_id: (tmp_path / "test.wf", True),
    )

    worker._run_script(
        BatchScript("test", "test", wf_file="test.wf"),
        {},
        "alice",
        params={},
    )


def test_batch_check_loads_only_subcalls_and_passes_frozen_params(
    tmp_path, monkeypatch, qapp,
):
    worker = make_worker(tmp_path, monkeypatch)
    wf_path = tmp_path / "test.wf"
    seen = {}

    class Engine:
        session = None
        run_username = ""
        users_dir = None
        user_attributes_snapshot = None
        workflow_config_snapshot = None
        _layout = None

        def load_subcalls(self, path):
            seen["loaded"] = path

        def call_subcall(self, name, args):
            seen["called"] = (name, args)
            return {"status": "skipped", "message": "已完成"}

    monkeypatch.setattr(worker, "_create_engine", lambda **kwargs: Engine())
    monkeypatch.setattr(
        "lvjiang.workflows.discovery.resolve_workflow_path",
        lambda wf_file, script_id: (wf_path, True),
    )

    result = worker._check_script(
        BatchScript(
            "test", "test", wf_file="test.wf", batch_check="check_batch"),
        "alice", params={"count": 2},
    )

    assert result == BatchCheckResult(status="skipped", message="已完成")
    assert seen == {
        "loaded": wf_path,
        "called": ("check_batch", [{"count": 2}]),
    }


def test_lifecycle_stage_receives_saved_workflow_parameters(
    tmp_path, monkeypatch, qapp,
):
    import lvjiang.core.history.daily as history

    monkeypatch.setattr(history, "try_create_batch_run", lambda **kw: None)
    monkeypatch.setattr(history, "try_create_task_run", lambda **kw: None)
    config = BatchConfigItem(
        name="test",
        usernames=["alice"],
        workflows=BatchWorkflows(prepare_item="batch/prepare_item.wf"),
    )
    worker = BatchWorker(
        BatchRunSpec.build(
            config,
            BatchRunDraft(workflow_params={"prepare_item": {
                "skip_online_role": False,
                "online_role_max_wait": 120,
            }}),
            entries=["alice"], scripts=[BatchScript("test", "test")]),
        BatchContext(None, None, None, None), SessionManager(tmp_path), lambda: False,
    )
    received = {}

    class Engine:
        return_value = {"status": "success", "state": {}}

        def execute(self, workflow, initial_variables=None):
            received.update(initial_variables)

    monkeypatch.setattr(worker, "_create_engine", lambda **kwargs: Engine())
    result = worker._run_stage(
        "prepare_item", "batch/prepare_item.wf", 0, "alice", {},
        round_number=1,
    )

    assert result.status == "success"
    assert received["skip_online_role"] is False
    assert received["online_role_max_wait"] == 120
    assert received["batch_round"] == 1


def test_batch_freezes_all_user_task_params_before_start(tmp_path, monkeypatch, qapp):
    import lvjiang.core.history.daily as history
    from lvjiang import constants

    monkeypatch.setattr(constants, "SESSION_PATH", tmp_path / "session.json")
    reset_session_store()
    users_dir = tmp_path / "users"
    save_user_metadata(User("alice", attributes={"account": "A"}), users_dir)
    save_user_metadata(User("bob", attributes={"account": "B"}), users_dir)
    set_wf_config("test", {"count": "5"})
    set_user_workflow_params("alice", "test", {"count": "2"}, users_dir)
    worker = BatchWorker(
        BatchRunSpec(
            name="test",
            entries=("alice", "bob"),
            candidate_usernames=("alice", "bob"),
            scripts=(BatchScript(
                "test", "test",
                parameters=[{"name": "count", "type": "number",
                             "default": 1}],
            ),),
        ),
        BatchContext(None, None, None, None), SessionManager(users_dir), lambda: False,
    )

    set_user_workflow_params("alice", "test", {"count": "88"}, users_dir)
    plan = worker.task_plan_snapshot()

    assert plan[(0, "test")].params == {"count": "2"}
    assert plan[(0, "test")].parameter_source == "user"
    assert plan[(1, "test")].params == {"count": "5"}
    assert plan[(1, "test")].parameter_source == "global"

    logs = []
    worker.log.connect(logs.append)
    monkeypatch.setattr(history, "try_create_batch_run", lambda **kw: None)
    monkeypatch.setattr(history, "try_create_task_run", lambda **kw: None)
    monkeypatch.setattr(BatchReport, "write", lambda self: None)
    monkeypatch.setattr(
        worker, "_run_stage", lambda *args, **kwargs: BatchStageResult(state={}))
    monkeypatch.setattr(worker, "_run_script", lambda *args, **kwargs: {})
    monkeypatch.setattr(worker, "_save_result", lambda *args: None)
    worker.run()

    assert "[批量] 执行用户：alice、bob" in logs
    assert "[批量] 执行任务：test" in logs
    assert any(
        "用户=alice 任务=test 参数来源=用户独立 输入参数={\"count\": \"2\"}"
        in message for message in logs
    )
    assert any(
        "用户=bob 任务=test 参数来源=全局任务 输入参数={\"count\": \"5\"}"
        in message for message in logs
    )
    reset_session_store()
