"""补足花蕊织的元数据声明与批量前置跳过判定。"""

import pytest

from lvjiang.workflows.builtins._registry import _FUNCTION_REGISTRY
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
