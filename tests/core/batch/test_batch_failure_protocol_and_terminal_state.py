"""08.1 Phase B：批量返回协议失败判定、RunManager 终态同步与无头批量结论回归测试。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from lvjiang.core.config.users import SessionManager
from lvjiang.runtime.batch.config import BatchConfigItem, BatchWorkflows
from lvjiang.runtime.batch.models import (
    ST_FAILED,
    BatchContext,
    BatchRunSpec,
    BatchScript,
    BatchStageResult,
)
from lvjiang.runtime.batch.run import BatchRunDraft
from lvjiang.runtime.batch.scheduler import BatchScheduler
from lvjiang.runtime.control import runner as control_runner
from lvjiang.runtime.task_cli import EXIT_RUNTIME
from lvjiang.ui.main.execution_runs import ExecutionRunManager, RunState
from lvjiang.ui.main.execution_targets import ExecutionTarget
from lvjiang.ui.main.window import MainWindow


@pytest.mark.parametrize("execution_unit_key", ["user", "account"])
def test_batch_script_return_value_failure_marks_failed_and_skips_session_save(
    tmp_path, monkeypatch, execution_unit_key: str,
) -> None:
    import lvjiang.core.history.daily as history
    from lvjiang.core.users.document import User, save_user_metadata

    users_dir = tmp_path / "users"
    save_user_metadata(User("alice", attributes={"account": "accA"}), users_dir)

    batch_finishes: list[dict] = []
    task_finishes: list[dict] = []
    monkeypatch.setattr(
        history,
        "try_create_batch_run",
        lambda **kw: SimpleNamespace(
            batch_run_id="batch-1",
            repository=None,
            finish=lambda **fkw: batch_finishes.append(fkw),
        ),
    )
    monkeypatch.setattr(
        history,
        "try_create_task_run",
        lambda **kw: SimpleNamespace(
            task_run_id="task-1",
            capture_logs=lambda: __import__("contextlib").nullcontext(),
            finish=lambda **fkw: task_finishes.append(fkw),
        ),
    )
    monkeypatch.setattr("lvjiang.runtime.batch.scheduler.BatchReport.write", lambda self: None)

    session_mgr = SessionManager(users_dir)
    saved_sessions: list[str] = []
    monkeypatch.setattr(session_mgr, "save", lambda u, s: saved_sessions.append(u))

    entries = ("alice",) if execution_unit_key == "user" else ("accA",)
    select_wf = "" if execution_unit_key == "user" else "batch/select_user_by_attr.wf"
    spec = BatchRunSpec(
        name="test-batch",
        entries=entries,
        candidate_usernames=("alice",),
        scripts=(BatchScript("s1", "脚本一"),),
        workflows=BatchWorkflows(select_user=select_wf, prepare_item="batch/prepare_item.wf"),
        execution_unit_key=execution_unit_key,
        skip_lifecycle_for_single_item=False,
    )
    scheduler = BatchScheduler(spec, BatchContext(None, None, None, None), session_mgr, lambda: False)
    if execution_unit_key != "user":
        from lvjiang.runtime.batch.stages import SelectUserResult

        monkeypatch.setattr(
            scheduler,
            "_run_select_user",
            lambda *a, **kw: SelectUserResult(status="success", username="alice", state={}),
        )
    monkeypatch.setattr(
        scheduler,
        "_run_stage",
        lambda stage, *a, **kw: BatchStageResult(state={}),
    )
    monkeypatch.setattr(scheduler, "_save_result", lambda *a, **kw: None)

    def _fake_run_script(script, session, username, *, params=None):
        scheduler._last_script_return_value = {"status": "failed", "message": "业务返回失败"}
        return {"items": [1]}

    monkeypatch.setattr(scheduler, "_run_script", _fake_run_script)

    summaries: list[dict] = []
    scheduler.finished_all.connect(summaries.append)
    scheduler.run()

    assert saved_sessions == []
    assert task_finishes and task_finishes[-1]["status"] == "failed"
    assert "业务返回失败" in task_finishes[-1]["error_message"]
    assert summaries and summaries[-1]["failed"] == 1
    assert summaries[-1]["status"] == "failed"
    entry_summary = next(iter(summaries[-1]["entries"].values()))
    assert entry_summary["scripts"]["s1"] == ST_FAILED
    assert batch_finishes and batch_finishes[-1]["status"] == "failed"
    assert scheduler._terminal_status == "failed"


@pytest.mark.parametrize(
    ("worker_status", "expected_run_state"),
    [
        ("completed", RunState.COMPLETED),
        ("failed", RunState.FAILED),
        ("channel_fault", RunState.FAILED),
        ("interrupted", RunState.INTERRUPTED),
    ],
)
def test_on_batch_worker_finished_propagates_terminal_state_to_run_manager(
    worker_status: str, expected_run_state: RunState,
) -> None:
    manager = ExecutionRunManager(lv1_check=lambda: True, parallel_enabled=True)
    target = ExecutionTarget(
        id="window", kind="windows", display_name="窗口",
        capture=object(), input_ctrl=object(),
        window={"hwnd": 1, "left": 0, "top": 0},
    )
    _dec, ctx = manager.try_begin(target=target.snapshot(), username="", name="批量执行")
    assert ctx is not None
    worker = SimpleNamespace(wait=lambda: None, _terminal_status=worker_status)
    ctx.worker = worker

    ended: list[RunState] = []

    def _end(_name: str, *, run_context=None) -> None:
        state_map = {
            "failed": RunState.FAILED,
            "interrupted": RunState.INTERRUPTED,
            "completed": RunState.COMPLETED,
        }
        ended.append(state_map[str(run_context.metadata["terminal_state"])])

    host = SimpleNamespace(
        _run_manager=manager,
        _batch_tab=SimpleNamespace(finish_run=lambda _tid: None),
        _end_automation=_end,
    )
    MainWindow._on_batch_worker_finished(host, ctx.task_run_id)
    assert ended == [expected_run_state]


def test_headless_execute_batch_reports_failure_when_scheduler_fails_or_aborts(
    tmp_path, monkeypatch,
) -> None:
    class _FakeScheduler:
        def __init__(self, spec, ctx, session_mgr, stop_check):
            self.log = SimpleNamespace(connect=lambda cb: None)
            self.progress = SimpleNamespace(connect=lambda cb: None)
            self.finished_all = SimpleNamespace(connect=lambda cb: self._cbs.append(cb))
            self._cbs: list = []

        def run(self):
            for cb in self._cbs:
                cb({"entries": {"alice": {"scripts": {"s1": "failed"}}}, "failed": 1, "status": "failed"})

    item = BatchConfigItem(
        id="g1",
        name="日常",
        usernames=["alice"],
        default_usernames=["alice"],
        task_ids=["s1"],
        default_task_ids=["s1"],
    )
    monkeypatch.setattr(
        "lvjiang.runtime.batch.config.load_batch_config",
        lambda: SimpleNamespace(configs={"g1": item}),
    )
    monkeypatch.setattr(
        "lvjiang.workflows.discovery.discover_scripts",
        lambda: [{"id": "s1", "name": "脚本", "wf_file": "s1.wf"}],
    )
    monkeypatch.setattr("lvjiang.core.users.document.list_user_names", lambda: ["alice"])
    monkeypatch.setattr("lvjiang.runtime.batch.run.load_draft", lambda gid: BatchRunDraft())
    monkeypatch.setattr("lvjiang.constants.USERS_DIR", tmp_path / "users")
    monkeypatch.setattr("lvjiang.runtime.batch.exclusions.collect_exclusions", lambda *a, **kw: {})
    monkeypatch.setattr("lvjiang.core.layout.storage.load_layout_by_key", lambda k: object())
    monkeypatch.setattr("lvjiang.core.config.load_user_config", lambda: SimpleNamespace(
        input_sim=None, delay_params=None, android_apps=None,
    ))
    fake_target = SimpleNamespace(
        target_id="android:123", serial="127.0.0.1:5555",
        capture=object(), input_ctrl=object(), device=object(), input_kind="adb",
        close=lambda: None,
    )
    fake_lease = SimpleNamespace(acquired=True, release=lambda: None)
    monkeypatch.setattr(
        control_runner,
        "open_adb_target_with_leases",
        lambda *a, **kw: (fake_target, fake_lease, None),
    )
    monkeypatch.setattr("lvjiang.core.ocr.engine.OCREngine", lambda: object())
    monkeypatch.setattr("lvjiang.runtime.batch.scheduler.BatchScheduler", _FakeScheduler)

    out = control_runner._execute_batch(
        {"group_id": "g1", "layout": "android"},
        stop_event=__import__("threading").Event(),
        emit=lambda *a: None,
    )
    assert out["ok"] is False
    assert out["code"] == EXIT_RUNTIME
    assert "失败" in out["error"]
