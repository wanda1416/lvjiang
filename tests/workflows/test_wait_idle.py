"""等待空闲时间任务：元数据校验与纯 1 秒步进等待循环测试。"""

from lvjiang.workflows.metadata import parse_metadata_file
from tests._wf_paths import wf_path
from tests.workflows.conftest import make_engine

_WORKFLOW = wf_path("wait_idle")


def test_wait_idle_metadata() -> None:
    meta = parse_metadata_file(_WORKFLOW)
    assert meta["id"] == "wait_idle"
    assert meta["name"] == "等待空闲时间"
    assert meta["runnable"] is True
    assert meta["batchable"] is False
    params = meta["parameters"]
    assert len(params) == 1
    assert params[0]["name"] == "wait_seconds"
    assert params[0]["default"] == 900
    assert params[0]["min"] == 0


def test_wait_idle_loops_one_second_without_any_scan(monkeypatch) -> None:
    engine = make_engine()
    waits: list[float] = []
    wf = engine._ensure_workflow()
    monkeypatch.setattr(wf, "wait_seconds", lambda seconds: waits.append(seconds))

    engine.execute(_WORKFLOW, initial_variables={"wait_seconds": 3})

    assert waits == [1, 1, 1]
    assert engine.return_value["status"] == "success"


def test_wait_idle_zero_seconds_finishes_immediately(monkeypatch) -> None:
    engine = make_engine()
    waits: list[float] = []
    wf = engine._ensure_workflow()
    monkeypatch.setattr(wf, "wait_seconds", lambda seconds: waits.append(seconds))

    engine.execute(_WORKFLOW, initial_variables={"wait_seconds": 0})

    assert waits == []
    assert engine.return_value["status"] == "success"


def test_wait_idle_breaks_early_when_exit_requested(monkeypatch) -> None:
    """收到软退出（如任务调度「跳过当前」）时立即跳出等待并返回 skipped。"""
    soft_exit = False
    engine = make_engine()
    monkeypatch.setattr(engine, "_soft_stop_check", lambda: soft_exit)
    waits: list[float] = []
    wf = engine._ensure_workflow()

    def _wait_and_exit(seconds: float) -> None:
        nonlocal soft_exit
        waits.append(seconds)
        if len(waits) >= 2:
            soft_exit = True

    monkeypatch.setattr(wf, "wait_seconds", _wait_and_exit)

    engine.execute(_WORKFLOW, initial_variables={"wait_seconds": 10})

    assert waits == [1, 1]
    assert engine.return_value["status"] == "skipped"
    assert "2 / 10" in engine.return_value["message"]


def test_wait_idle_skips_immediately_if_exit_already_requested(monkeypatch) -> None:
    """进入循环前已存在退出请求时一次也不等待，直接 skipped。"""
    engine = make_engine()
    monkeypatch.setattr(engine, "_soft_stop_check", lambda: True)
    waits: list[float] = []
    wf = engine._ensure_workflow()
    monkeypatch.setattr(wf, "wait_seconds", lambda seconds: waits.append(seconds))

    engine.execute(_WORKFLOW, initial_variables={"wait_seconds": 10})

    assert waits == []
    assert engine.return_value["status"] == "skipped"
