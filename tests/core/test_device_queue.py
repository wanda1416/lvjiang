"""设备端动态执行组队列协议、BatchRunSpec 参数覆写与手机队列执行器测试。"""
from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest

from lvjiang import constants
from lvjiang.core.config.users import SessionManager
from lvjiang.runtime.batch.models import (
    ST_RUNNING,
    ST_SKIPPED,
    ST_STOPPED,
    ST_SUCCESS,
    BatchContext,
    BatchEvent,
    BatchRunSpec,
    BatchScript,
)
from lvjiang.runtime.batch.scheduler import BatchScheduler
from lvjiang.runtime.device_queue import (
    DeviceQueuePackage,
    DeviceQueuePlan,
    unit_slot_key,
)
from lvjiang.runtime.ondevice import queue as ondevice_queue
from lvjiang.runtime.ondevice import task_runner


def test_device_queue_plan_roundtrip_with_attr_unit_and_overrides():
    slot = unit_slot_key(0, 0, "daily_sign")
    plan = DeviceQueuePlan(
        queue_id="q-001",
        name="多组队列",
        packages=(
            DeviceQueuePackage(
                package_id="pkg-1",
                name="单任务包",
                execution_unit_key="user",
                entries=("alice",),
                candidate_usernames=("alice",),
                script_ids=("daily_sign",),
                rounds=1,
                param_overrides={"alice": {"daily_sign": {"count": 5}}},
                unit_ids={slot: "u-1"},
            ),
            DeviceQueuePackage(
                package_id="pkg-2",
                name="属性单元包",
                execution_unit_key="account",
                entries=("acc-1", "acc-2"),
                candidate_usernames=("alice", "bob"),
                script_ids=("daily_sign", "weekly_boss"),
                rounds=2,
                workflows={"select_user": "sys/select.wf"},
                unattended=True,
            ),
        ),
    )
    restored = DeviceQueuePlan.from_dict(plan.to_dict())
    assert restored == plan
    assert restored.packages[0].param_overrides["alice"]["daily_sign"]["count"] == 5
    assert restored.packages[1].execution_unit_key == "account"
    assert restored.packages[1].candidate_usernames == ("alice", "bob")


def test_batch_scheduler_merges_spec_param_overrides(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "lvjiang.core.config.wf_configs.get_wf_config",
        lambda _sid: {"count": 1, "mode": "base"},
    )
    monkeypatch.setattr(
        "lvjiang.core.users.document.load_user_metadata",
        lambda _u, _d=None: SimpleNamespace(
            attributes={},
            workflow_params={"daily_sign": {"mode": "user_disk"}},
        ),
    )
    script = BatchScript(
        id="daily_sign",
        name="每日签到",
        parameters=[
            {"name": "count", "type": "int", "default": 1},
            {"name": "mode", "type": "str", "default": "base"},
        ],
    )
    spec = BatchRunSpec(
        group_id="g1",
        name="测试",
        entries=("alice", "bob"),
        candidate_usernames=("alice", "bob"),
        scripts=(script,),
        param_overrides={
            "*": {"daily_sign": {"count": 3}},
            "alice": {"daily_sign": {"count": 9, "mode": "override"}},
        },
    )
    ctx = BatchContext(capture=None, ocr=None, input_ctrl=None, layout=None)
    scheduler = BatchScheduler(spec, ctx, SessionManager(tmp_path), lambda: False)
    plan = scheduler.task_plan_snapshot()
    assert plan[(0, "daily_sign")].params == {"count": 9, "mode": "override"}
    assert plan[(0, "daily_sign")].parameter_source == "override"
    assert plan[(1, "daily_sign")].params == {"count": 3, "mode": "user_disk"}
    assert plan[(1, "daily_sign")].parameter_source == "override"


def test_batch_scheduler_attr_unit_merges_entry_param_overrides(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "lvjiang.core.config.wf_configs.get_wf_config",
        lambda _sid: {"count": 1},
    )
    monkeypatch.setattr(
        "lvjiang.core.users.document.load_user_metadata",
        lambda u, _d=None: SimpleNamespace(
            attributes={"account": "acc_1" if u == "alice" else "acc_2"},
            workflow_params={},
        ),
    )
    script = BatchScript(
        id="daily_sign",
        name="每日签到",
        parameters=[{"name": "count", "type": "int", "default": 1}],
    )
    spec = BatchRunSpec(
        group_id="g_attr",
        name="属性测试",
        execution_unit_key="account",
        entries=("acc_1", "acc_2"),
        candidate_usernames=("alice", "bob"),
        scripts=(script,),
        param_overrides={
            "*": {"daily_sign": {"count": 2}},
            "acc_1": {"daily_sign": {"count": 7}},
        },
    )
    ctx = BatchContext(capture=None, ocr=None, input_ctrl=None, layout=None)
    scheduler = BatchScheduler(spec, ctx, SessionManager(tmp_path), lambda: False)
    assert scheduler._member_task_plan[("alice", "daily_sign")].params == {"count": 7}
    assert scheduler._member_task_plan[("alice", "daily_sign")].parameter_source == "override"
    assert scheduler._member_task_plan[("bob", "daily_sign")].params == {"count": 2}

def _wait_idle(timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while task_runner.is_running() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not task_runner.is_running()


def _setup_queue_env(tmp_path, monkeypatch):
    session_dir = tmp_path / "session"
    session_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(constants, "SESSION_CONFIG_DIR", session_dir)
    monkeypatch.setattr(constants, "USERS_DIR", tmp_path / "users")
    ondevice_queue.reset_queue_state()

    catalog = {
        "task_a": {"id": "task_a", "name": "任务A", "env": ["android"], "batchable": True},
        "task_b": {"id": "task_b", "name": "任务B", "env": ["android"], "batchable": True},
    }
    monkeypatch.setattr(
        "lvjiang.runtime.ondevice.batch.android_batch_catalog",
        lambda: catalog,
    )
    monkeypatch.setattr(
        "lvjiang.runtime.ondevice.task_settings.validate_for_run",
        lambda *_a, **_kw: None,
    )
    recovered: list[bool] = []
    monkeypatch.setattr(
        "lvjiang.runtime.ondevice.batch.recover_interrupted_history",
        lambda: recovered.append(True),
    )
    monkeypatch.setattr(task_runner, "local_user_names", lambda: ["alice", "bob"])
    monkeypatch.setattr(
        "lvjiang.runtime.ondevice.a11y.is_ready",
        lambda: True,
    )
    fake_engine = SimpleNamespace(
        _capture=None,
        _ocr=None,
        _input=None,
        _layout=SimpleNamespace(key="android"),
        _input_sim=None,
        _delay_params=None,
        _android_apps=None,
        _android_device=None,
    )
    monkeypatch.setattr(task_runner, "acquire_engine", lambda: fake_engine)
    monkeypatch.setattr(task_runner, "reset_engine_state", lambda _e: None)
    return recovered


def test_ondevice_queue_executes_packages_persists_ledger_and_supports_since_seq(
    tmp_path, monkeypatch,
):
    recovered = _setup_queue_env(tmp_path, monkeypatch)
    executed: list[tuple[str, tuple[str, ...]]] = []

    class _FakeScheduler:
        def __init__(self, spec, _ctx, _sm, stop_check, *, task_stop_check=None, task_stop_clear=None):
            self._spec = spec
            self._stop_check = stop_check
            self._task_stop_check = task_stop_check
            self.selected_task_plan = BatchEvent()
            self.progress = BatchEvent()
            self.progress_detail = None
            self.log = BatchEvent()
            self.finished_all = BatchEvent()

        def run(self):
            executed.append((self._spec.group_id, tuple(s.id for s in self._spec.scripts)))
            for r in range(1, self._spec.rounds + 1):
                for idx, entry in enumerate(self._spec.entries):
                    for sc in self._spec.scripts:
                        self.progress.emit(r, idx, entry, sc.id, ST_RUNNING)
                        self.progress.emit(r, idx, entry, sc.id, ST_SUCCESS)
            self.finished_all.emit({"stopped": False, "error": ""})

    monkeypatch.setattr(ondevice_queue, "BatchScheduler", _FakeScheduler)

    plan = DeviceQueuePlan(
        queue_id="q-run-1",
        name="双包队列",
        packages=(
            DeviceQueuePackage(
                package_id="p1",
                name="包1",
                entries=("alice",),
                candidate_usernames=("alice",),
                script_ids=("task_a",),
                unit_ids={unit_slot_key(0, 0, "task_a"): "u-1"},
            ),
            DeviceQueuePackage(
                package_id="p2",
                name="包2",
                entries=("bob",),
                candidate_usernames=("bob",),
                script_ids=("task_b",),
                unit_ids={unit_slot_key(0, 0, "task_b"): "u-2"},
            ),
        ),
    )

    res_push = json.loads(ondevice_queue.push(json.dumps(plan.to_dict())))
    assert res_push["ok"] is True
    assert res_push["packages"] == 2

    res_start = json.loads(ondevice_queue.start("q-run-1"))
    assert res_start["ok"] is True
    _wait_idle()

    assert executed == [("p1", ("task_a",)), ("p2", ("task_b",))]
    assert recovered == [True]

    # 计划文件与状态账本独立落盘，且均为带末尾换行的 formatted_json
    plan_text = (tmp_path / "session" / "device_queue_plan.json").read_text(encoding="utf-8")
    ledger_text = (tmp_path / "session" / "device_queue.json").read_text(encoding="utf-8")
    assert plan_text.endswith("\n") and ledger_text.endswith("\n")
    assert "plan" not in json.loads(ledger_text)

    # 模拟重启：清空内存缓存后，仍可从磁盘读取终态账单供 PC 对账
    ondevice_queue.reset_queue_state()
    st = json.loads(ondevice_queue.status("q-run-1"))
    assert st["ok"] is True
    assert st["matched"] is True
    assert st["state"] == "completed"
    assert st["packages"][0]["state"] == "completed"
    assert st["packages"][0]["units"]["0:0:task_a"]["status"] == "completed"
    assert st["packages"][0]["units"]["0:0:task_a"]["unit_id"] == "u-1"
    assert st["packages"][1]["units"]["0:0:task_b"]["status"] == "completed"

    # 已完成的终态队列调用 cancel_all 不得被改写为 cancelled
    res_cancel_done = json.loads(ondevice_queue.cancel_all())
    assert res_cancel_done["ok"] is True
    assert json.loads(ondevice_queue.status("q-run-1"))["state"] == "completed"

    # since_seq 命中无变更快速路径
    st_same = json.loads(ondevice_queue.status("q-run-1", since_seq=st["seq"]))
    assert st_same["unchanged"] is True

    # 不匹配的 queue_id 明确返回 matched=False
    st_other = json.loads(ondevice_queue.status("q-other"))
    assert st_other["matched"] is False


def test_ondevice_queue_skip_stop_and_cancel_all(tmp_path, monkeypatch):
    _setup_queue_env(tmp_path, monkeypatch)
    gate = threading.Event()
    started_p1 = threading.Event()

    class _InteractiveScheduler:
        def __init__(self, spec, _ctx, _sm, stop_check, *, task_stop_check=None, task_stop_clear=None):
            self._spec = spec
            self._stop_check = stop_check
            self._task_stop_check = task_stop_check
            self._task_stop_clear = task_stop_clear
            self.selected_task_plan = BatchEvent()
            self.progress = BatchEvent()
            self.progress_detail = None
            self.log = BatchEvent()
            self.finished_all = BatchEvent()

        def run(self):
            for idx, entry in enumerate(self._spec.entries):
                for sc in self._spec.scripts:
                    self.progress.emit(1, idx, entry, sc.id, ST_RUNNING)
                    started_p1.set()
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        if self._task_stop_check and self._task_stop_check():
                            if self._task_stop_clear:
                                self._task_stop_clear()
                            self.progress.emit(1, idx, entry, sc.id, ST_SKIPPED)
                            break
                        if self._stop_check():
                            self.progress.emit(1, idx, entry, sc.id, ST_STOPPED)
                            self.finished_all.emit({"stopped": True, "error": ""})
                            return
                        if gate.is_set():
                            self.progress.emit(1, idx, entry, sc.id, ST_SUCCESS)
                            break
                        time.sleep(0.01)
            self.finished_all.emit({"stopped": False, "error": ""})

    monkeypatch.setattr(ondevice_queue, "BatchScheduler", _InteractiveScheduler)

    plan = DeviceQueuePlan(
        queue_id="q-ctrl-1",
        packages=(
            DeviceQueuePackage(
                package_id="p1",
                name="包1",
                entries=("alice",),
                candidate_usernames=("alice",),
                script_ids=("task_a", "task_b"),
            ),
            DeviceQueuePackage(
                package_id="p2",
                name="包2",
                entries=("bob",),
                candidate_usernames=("bob",),
                script_ids=("task_a",),
            ),
        ),
    )

    assert json.loads(ondevice_queue.push(json.dumps(plan.to_dict())))["ok"] is True
    assert json.loads(ondevice_queue.start("q-ctrl-1"))["ok"] is True
    assert started_p1.wait(timeout=3)

    # 1) 跳过当前任务（task_a -> skipped），随后继续 task_b，再按 stop 停止当前包并保留 p2
    assert json.loads(ondevice_queue.skip_current())["ok"] is True
    time.sleep(0.08)
    assert json.loads(ondevice_queue.stop())["ok"] is True
    _wait_idle()

    st = json.loads(ondevice_queue.status("q-ctrl-1"))
    assert st["state"] == "stopped"
    assert st["packages"][0]["units"]["0:0:task_a"]["status"] == "skipped"
    assert st["packages"][0]["state"] == "stopped"
    assert st["packages"][1]["state"] == "pending"

    # 2) 空闲态调用 cancel_all，应撤销剩余 pending 的 p2
    res_cancel = json.loads(ondevice_queue.cancel_all())
    assert res_cancel["ok"] is True
    st2 = json.loads(ondevice_queue.status("q-ctrl-1"))
    assert st2["state"] == "cancelled"
    assert st2["packages"][1]["state"] == "cancelled"


def test_device_queue_rejects_empty_packages():
    with pytest.raises(ValueError, match="至少需要包含一个动态执行组"):
        DeviceQueuePlan.from_dict({"queue_id": "q-empty", "packages": []})


def test_ondevice_queue_aborts_all_packages_on_channel_fault(tmp_path, monkeypatch):
    _setup_queue_env(tmp_path, monkeypatch)
    executed: list[str] = []

    class _FaultScheduler:
        def __init__(self, spec, *_a, **_kw):
            self._spec = spec
            self.selected_task_plan = BatchEvent()
            self.progress = BatchEvent()
            self.progress_detail = None
            self.log = BatchEvent()
            self.finished_all = BatchEvent()

        def run(self):
            executed.append(self._spec.group_id)
            self.finished_all.emit({"stopped": False, "error": "", "channel_fault": "ADB 断连"})

    monkeypatch.setattr(ondevice_queue, "BatchScheduler", _FaultScheduler)
    plan = DeviceQueuePlan(
        queue_id="q-fault",
        packages=(
            DeviceQueuePackage(package_id="p1", name="包1", entries=("alice",), script_ids=("task_a",)),
            DeviceQueuePackage(package_id="p2", name="包2", entries=("bob",), script_ids=("task_b",)),
        ),
    )
    assert json.loads(ondevice_queue.push(json.dumps(plan.to_dict())))["ok"] is True
    assert json.loads(ondevice_queue.start("q-fault"))["ok"] is True
    _wait_idle()

    assert executed == ["p1"]
    st = json.loads(ondevice_queue.status("q-fault"))
    assert st["state"] == "failed"
    assert "ADB 断连" in st["message"]
    assert st["packages"][0]["state"] == "failed"
    assert st["packages"][1]["state"] == "pending"


def test_ondevice_queue_stopped_then_resumed_does_not_claim_completed(tmp_path, monkeypatch):
    _setup_queue_env(tmp_path, monkeypatch)
    started_p1 = threading.Event()

    class _StopOnceScheduler:
        def __init__(self, spec, _ctx, _sm, stop_check, **_kw):
            self._spec = spec
            self._stop_check = stop_check
            self.selected_task_plan = BatchEvent()
            self.progress = BatchEvent()
            self.progress_detail = None
            self.log = BatchEvent()
            self.finished_all = BatchEvent()

        def run(self):
            if self._spec.group_id == "p1":
                started_p1.set()
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    if self._stop_check():
                        self.finished_all.emit({"stopped": True, "error": ""})
                        return
                    time.sleep(0.01)
            self.progress.emit(1, 0, "bob", "task_b", ST_SUCCESS)
            self.finished_all.emit({"stopped": False, "error": ""})

    monkeypatch.setattr(ondevice_queue, "BatchScheduler", _StopOnceScheduler)
    plan = DeviceQueuePlan(
        queue_id="q-resume",
        packages=(
            DeviceQueuePackage(package_id="p1", name="包1", entries=("alice",), script_ids=("task_a",)),
            DeviceQueuePackage(package_id="p2", name="包2", entries=("bob",), script_ids=("task_b",)),
        ),
    )
    assert json.loads(ondevice_queue.push(json.dumps(plan.to_dict())))["ok"] is True
    assert json.loads(ondevice_queue.start("q-resume"))["ok"] is True
    assert started_p1.wait(timeout=3)
    assert json.loads(ondevice_queue.stop())["ok"] is True
    _wait_idle()

    # 继续执行剩余包 p2，最终队列含 stopped 包 p1，不得误报 completed
    assert json.loads(ondevice_queue.start("q-resume"))["ok"] is True
    _wait_idle()
    st = json.loads(ondevice_queue.status("q-resume"))
    assert st["state"] == "stopped"
    assert st["packages"][0]["state"] == "stopped"
    assert st["packages"][1]["state"] == "completed"


def _setup_real_scheduler_env(tmp_path, monkeypatch):
    _setup_queue_env(tmp_path, monkeypatch)
    users_dir = tmp_path / "users"
    users_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        "lvjiang.core.config.wf_configs.get_wf_config",
        lambda _sid: {},
    )
    monkeypatch.setattr(
        "lvjiang.core.users.document.load_user_metadata",
        lambda _u, _d=None: SimpleNamespace(attributes={}, workflow_params={}),
    )
    monkeypatch.setattr(
        "lvjiang.core.history.daily.try_create_batch_run",
        lambda **_kw: None,
    )
    monkeypatch.setattr(
        "lvjiang.core.history.daily.try_create_task_run",
        lambda **_kw: None,
    )
    monkeypatch.setattr(
        "lvjiang.runtime.ondevice.batch.bind_engine_to_batch_context",
        lambda _engine, ctx: setattr(ctx, "record_history", False),
    )
    monkeypatch.setattr(
        "lvjiang.runtime.batch.report.BatchReport.write",
        lambda _self: None,
    )


def test_real_scheduler_stop_and_cancel_all_trigger_task_stop_check(tmp_path, monkeypatch):
    _setup_real_scheduler_env(tmp_path, monkeypatch)
    started_task = threading.Event()
    saw_stop_check: list[bool] = []

    def _blocking_run_script(self, script, _session, _username, **_kw):
        started_task.set()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if self._task_stop_check():
                saw_stop_check.append(True)
                return {}
            time.sleep(0.01)
        saw_stop_check.append(False)
        return {}

    monkeypatch.setattr(BatchScheduler, "_run_script", _blocking_run_script)

    plan = DeviceQueuePlan(
        queue_id="q-real-stop",
        packages=(
            DeviceQueuePackage(
                package_id="p1",
                name="包1",
                entries=("alice",),
                candidate_usernames=("alice",),
                script_ids=("task_a",),
            ),
            DeviceQueuePackage(
                package_id="p2",
                name="包2",
                entries=("bob",),
                candidate_usernames=("bob",),
                script_ids=("task_b",),
            ),
        ),
    )
    assert json.loads(ondevice_queue.push(json.dumps(plan.to_dict())))["ok"] is True
    assert json.loads(ondevice_queue.start("q-real-stop"))["ok"] is True
    assert started_task.wait(timeout=3.0)

    assert json.loads(ondevice_queue.stop())["ok"] is True
    _wait_idle()
    assert saw_stop_check == [True]

    st = json.loads(ondevice_queue.status("q-real-stop"))
    assert st["state"] == "stopped"
    assert st["packages"][0]["state"] == "stopped"
    assert st["packages"][1]["state"] == "pending"

    # 再测 cancel_all：重新推包后在途立即响应 stop_check 并撤销全部
    started_task.clear()
    saw_stop_check.clear()
    plan2 = DeviceQueuePlan(
        queue_id="q-real-cancel",
        packages=plan.packages,
    )
    assert json.loads(ondevice_queue.push(json.dumps(plan2.to_dict())))["ok"] is True
    assert json.loads(ondevice_queue.start("q-real-cancel"))["ok"] is True
    assert started_task.wait(timeout=3.0)

    assert json.loads(ondevice_queue.cancel_all())["ok"] is True
    _wait_idle()
    assert saw_stop_check == [True]

    st2 = json.loads(ondevice_queue.status("q-real-cancel"))
    assert st2["state"] == "cancelled"
    assert st2["packages"][0]["state"] == "cancelled"
    assert st2["packages"][1]["state"] == "cancelled"


def test_real_scheduler_skip_current_records_skipped_and_completes_package(tmp_path, monkeypatch):
    _setup_real_scheduler_env(tmp_path, monkeypatch)
    started_a = threading.Event()
    executed: list[str] = []

    def _run_script(self, script, _session, _username, **_kw):
        executed.append(script.id)
        if script.id == "task_a":
            started_a.set()
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if self._task_stop_check():
                    return {}
                time.sleep(0.01)
            raise AssertionError("task_a 未收到 skip_current 触发的 task_stop_check")
        return {"ok": True}

    monkeypatch.setattr(BatchScheduler, "_run_script", _run_script)

    plan = DeviceQueuePlan(
        queue_id="q-real-skip",
        packages=(
            DeviceQueuePackage(
                package_id="p1",
                name="包1",
                entries=("alice",),
                candidate_usernames=("alice",),
                script_ids=("task_a", "task_b"),
            ),
        ),
    )
    assert json.loads(ondevice_queue.push(json.dumps(plan.to_dict())))["ok"] is True
    assert json.loads(ondevice_queue.start("q-real-skip"))["ok"] is True
    assert started_a.wait(timeout=3.0)

    assert json.loads(ondevice_queue.skip_current())["ok"] is True
    _wait_idle()

    assert executed == ["task_a", "task_b"]
    st = json.loads(ondevice_queue.status("q-real-skip"))
    assert st["state"] == "completed"
    assert st["packages"][0]["state"] == "completed"
    assert st["packages"][0]["units"]["0:0:task_a"]["status"] == "skipped"
    assert st["packages"][0]["units"]["0:0:task_a"]["reason"]
    assert st["packages"][0]["units"]["0:0:task_b"]["status"] == "completed"
