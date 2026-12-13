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
