"""购买袅袅之音·绑的数量决策与批量跳过条件回归测试。"""


import pytest

from lvjiang.workflows.builtins._registry import _FUNCTION_REGISTRY
from lvjiang.workflows.grammar import parse_file, parse_text
from tests._wf_paths import wf_path
from tests.workflows.conftest import make_engine

_WORKFLOW = wf_path("purchase_niaoniao")


@pytest.mark.parametrize(
    ("bought_week", "changmingyu", "expected"),
    [
        (0, 199, 0),
        (0, 364, 1),
        (0, 400, 2),
        (1, 200, 1),
        (2, 1000, 0),
        (0, None, 2),
    ],
)
def test_purchase_count_uses_affordable_quantity(
    bought_week: int,
    changmingyu: int | None,
    expected: int,
) -> None:
    program = parse_file(_WORKFLOW)
    engine = make_engine()
    engine._procs = dict(program.procs)

    result, _output = engine._run_proc(
        program.procs["niaoniao_purchase_count"],
        [bought_week, changmingyu],
    )

    assert result == expected


def test_purchase_still_uses_max_button() -> None:
    source = _WORKFLOW.read_text(encoding="utf-8")

    assert "click [general_purchase].[add_max]" in source
    assert "click [general_purchase].[add_one]" not in source
    assert 'profile_inc("niaoniao_of_week", $want, "百珍商店")' in source


@pytest.mark.parametrize(
    ("bought_week", "taohua_week", "expected"),
    [
        (2, 1, "skipped"),
        (2, 0, "success"),
        (1, 1, "success"),
        (0, 0, "success"),
    ],
)
def test_batch_check_needs_both_quotas(
    monkeypatch: pytest.MonkeyPatch,
    bought_week: int,
    taohua_week: int,
    expected: str,
) -> None:
    """桃花枝没领就不能跳过：只看袅袅之音额度会让桃花枝这周永远领不到。"""
    program = parse_file(_WORKFLOW)
    engine = make_engine()
    engine._procs = dict(program.procs)
    engine._procs.update(
        parse_text("def declare_profiles($keys)\nreturn 0\nend\n").procs)
    values = {"niaoniao_of_week": bought_week, "taohuazhi_of_week": taohua_week}
    monkeypatch.setitem(_FUNCTION_REGISTRY, "profile_get", values.get)

    result, _output = engine._run_proc(
        program.procs["check_niaoniao_batch"], [{}])

    assert result["status"] == expected
