"""补足花蕊织的元数据声明与批量前置跳过判定。"""

import pytest

from lvjiang.workflows.builtins._registry import _FUNCTION_REGISTRY
from lvjiang.workflows.engine.signals import _ReturnSignal
from lvjiang.workflows.grammar import parse_file, parse_text
from lvjiang.workflows.metadata import parse_metadata_file
from tests._wf_paths import wf_path
from tests.workflows.conftest import make_engine

_WORKFLOW = wf_path("refill_huaruizhi")


def test_refill_huaruizhi_declares_batch_check() -> None:
    meta = parse_metadata_file(_WORKFLOW)
    assert meta["batch_check"] == "check_refill_huaruizhi_batch"


@pytest.mark.parametrize(
    ("week_progress", "expected"),
    [
        (4000, "skipped"),
        (4200, "skipped"),
        (3999, "success"),
        (0, "success"),
        (None, "success"),
    ],
)
def test_batch_check_skips_when_weekly_huaruizhi_is_full(
    monkeypatch: pytest.MonkeyPatch,
    week_progress: int | None,
    expected: str,
) -> None:
    program = parse_file(_WORKFLOW)
    engine = make_engine()
    engine._procs = dict(program.procs)
    engine._procs.update(
        parse_text("def declare_profiles($keys)\nreturn 0\nend\n").procs
    )
    values = {"huaruizhi_of_week": week_progress}
    monkeypatch.setitem(_FUNCTION_REGISTRY, "profile_get", values.get)

    result, _output = engine._run_proc(
        program.procs["check_refill_huaruizhi_batch"], [{}]
    )

    assert result["status"] == expected


def test_batch_check_falls_back_to_success_when_profile_declare_fails() -> None:
    program = parse_file(_WORKFLOW)
    engine = make_engine()
    engine._procs = dict(program.procs)
    engine._procs.update(
        parse_text("def declare_profiles($keys)\nreturn -1\nend\n").procs
    )

    result, _output = engine._run_proc(
        program.procs["check_refill_huaruizhi_batch"], [{}]
    )

    assert result["status"] == "success"


def test_no_box_returns_skipped_instead_of_failed() -> None:
    """背包前两行无礼盒且已安全退回主页时，返回 skipped 避免触发调度重建会话。"""
    program = parse_file(_WORKFLOW)
    engine = make_engine()
    engine._procs = dict(program.procs)
    engine._procs.update(parse_file(wf_path("subcall/result_records")).procs)
    engine._procs.update(
        parse_text(
            "def declare_profiles($keys)\nreturn 0\nend\n"
            "def read_huaruizhi_week($last)\nreturn 2693\nend\n"
            "def open_all_boxes()\nreturn -1\nend\n"
            "def nav_back_to_main()\nreturn 0\nend\n"
        ).procs
    )

    with pytest.raises(_ReturnSignal) as returned:
        engine._exec_body(program.body)

    assert returned.value.value["status"] == "skipped"
    record = engine.output["refill_huaruizhi"]
    assert record["status"] == "skipped"
    assert record["items"]["huaruizhi_box"]["records"][0]["status"] == "not_found"


def test_insufficient_boxes_returns_skipped_instead_of_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """礼盒全部开完仍未满 4000 时，返回 skipped 而非 failed。"""
    program = parse_file(_WORKFLOW)
    engine = make_engine()
    engine._procs = dict(program.procs)
    engine._procs.update(parse_file(wf_path("subcall/result_records")).procs)
    readings = iter([2693, 3500])
    monkeypatch.setitem(_FUNCTION_REGISTRY, "_next_week", lambda: next(readings))
    engine._procs.update(
        parse_text(
            "def declare_profiles($keys)\nreturn 0\nend\n"
            "def read_huaruizhi_week($last)\neval $v = _next_week()\nreturn $v\nend\n"
            "def open_all_boxes()\nreturn 1\nend\n"
            "def nav_back_to_main()\nreturn 0\nend\n"
        ).procs
    )

    with pytest.raises(_ReturnSignal) as returned:
        engine._exec_body(program.body)

    assert returned.value.value["status"] == "skipped"
    record = engine.output["refill_huaruizhi"]
    assert record["status"] == "skipped"
    assert record["items"]["huaruizhi_box"]["records"][0]["status"] == "insufficient"
