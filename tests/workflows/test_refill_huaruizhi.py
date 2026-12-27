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


@pytest.mark.parametrize(
    ("raw", "stored", "expected_val", "expected_writes"),
    [
        ("持有6,389", 6389, 6389, []),
        ("持有6.389", 6500, 6389, [("huaruizhi", 6389, "日常消耗")]),
        ("持有 6,472", None, 6472, [("huaruizhi", 6472, "日常消耗")]),
        ("持有98,278", 98278, 98278, []),
        ("持有0", 200, 0, [("huaruizhi", 0, "日常消耗")]),
        ("无法识别", 6000, -1, []),
    ],
)
def test_reconcile_stock_balance_parses_and_calibrates(
    monkeypatch: pytest.MonkeyPatch,
    raw: str,
    stored: int | None,
    expected_val: int,
    expected_writes: list[tuple[str, int, str]],
) -> None:
    helpers = parse_file(wf_path("subcall/game_profile"))
    engine = make_engine()
    engine._procs = dict(helpers.procs)
    writes: list[tuple[str, int, str]] = []
    monkeypatch.setitem(_FUNCTION_REGISTRY, "profile_model", lambda key: "stock")
    monkeypatch.setitem(_FUNCTION_REGISTRY, "profile_get", lambda key: stored)
    monkeypatch.setitem(
        _FUNCTION_REGISTRY,
        "profile_set",
        lambda key, val, source: writes.append((key, int(val), source)) or val,
    )

    body = parse_text(
        f'call $res = reconcile_stock_balance("{raw}", "huaruizhi", "花蕊织持有", "日常消耗")\n'
        "return $res\n"
    ).body
    with pytest.raises(_ReturnSignal) as returned:
        engine._exec_body(body)

    assert returned.value.value == expected_val
    assert writes == expected_writes


def test_read_huaruizhi_week_strict_returns_minus_one_on_bad_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """严格模式下周进度识别失败时，应返回 -1 且不扫描持有，仍安全退回主页。"""
    program = parse_file(_WORKFLOW)
    engine = make_engine()
    engine._procs = dict(program.procs)
    engine._procs.update(parse_file(wf_path("subcall/game_profile")).procs)
    engine._procs.update(parse_file(wf_path("subcall/result_records")).procs)
    engine._procs.update(
        parse_text("def nav_main_to_menu()\nreturn 0\nend\n").procs
    )
    scanned: list[str] = []
    clicks: list[str] = []
    monkeypatch.setattr(engine, "_exec_click", lambda node: clicks.append(node.target.entity))
    monkeypatch.setattr(engine, "_exec_wait", lambda node: None)
    monkeypatch.setattr(engine, "_exec_screenshot", lambda node: None)
    monkeypatch.setattr(engine, "_exec_screenshot", lambda **kwargs: None)
    def scan(node):
        field = engine._resolve(node.fields[0])
        scanned.append(field)
        engine.variables[node.target.name] = {field: "乱码"}

    monkeypatch.setattr(engine, "_exec_scan", scan)
    result, _output = engine._run_proc(program.procs["read_huaruizhi_week"], [-1])

    assert result == -1
    assert scanned == ["huaruizhi_jindu"]
    assert clicks[-3:] == ["blank_area", "back", "back"]
