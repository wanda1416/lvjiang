"""属性单元用户选择工作流：按有序 Profile 键列表选角色与并列策略。"""
import random
from pathlib import Path

from lvjiang.workflows.engine.signals import _ReturnSignal
from lvjiang.workflows.grammar import parse_text
from tests.workflows.conftest import make_engine

_SELECTOR_PATH = Path("config/system/workflows/batch/select_user_by_attr.wf")


def _run_selector(
    *,
    members: list[str],
    profiles: dict[str, dict[str, object]],
    profile_key: object = None,
    tie_mode: str = "order",
    candidate_keys: list[str] | None = None,
    models: dict[str, str] | None = None,
    rng: random.Random | None = None,
):
    program = parse_text(_SELECTOR_PATH.read_text(encoding="utf-8"))
    engine = make_engine(run_env="android", rng=rng)
    workflow = engine._ensure_workflow()
    original = workflow.call_function

    def call_function(name, args, engine=None):
        if name == "profile_model":
            key = args[0]
            if models is not None:
                return models.get(key)
            return "quota" if key in profiles else ""
        if name == "profile_get":
            key, username = args[0], args[1]
            return profiles.get(key, {}).get(username)
        return original(name, args, engine=engine)

    workflow.call_function = call_function
    engine._procs = dict(program.procs)
    engine.variables = {
        "profile_key": [] if profile_key is None else profile_key,
        "tie_mode": tie_mode,
        "batch_unit_profile_keys": (
            ["weekly"] if candidate_keys is None else candidate_keys
        ),
        "batch_unit_members": [{"username": name} for name in members],
        "batch_state": {"k": 1},
    }
    try:
        engine._exec_body(program.body)
    except _ReturnSignal as signal:
        return signal.value
    raise AssertionError("select_user_by_attr.wf 必须 return 结果")


def test_select_user_by_attr_standalone_and_metadata():
    from lvjiang.runtime.batch.config import declares_user_selector

    assert declares_user_selector("batch/select_user_by_attr.wf") is True
    assert declares_user_selector("batch/prepare_item.wf") is False


def test_single_key_falls_back_to_first_candidate_and_keeps_state():
    result = _run_selector(
        members=["u1", "u2"],
        profiles={"weekly": {"u1": 15, "u2": 3}},
    )

    assert result["status"] == "success"
    assert result["username"] == "u2"
    assert result["state"] == {"k": 1}


def test_ordered_keys_use_later_key_only_after_primary_tie():
    result = _run_selector(
        members=["u1", "u2", "u3"],
        profiles={
            "first": {"u1": 1, "u2": 1, "u3": 2},
            "second": {"u1": 5, "u2": 2, "u3": 0},
        },
        profile_key=["first", "second"],
    )

    assert result["status"] == "success"
    assert result["username"] == "u2"


def test_three_keys_filter_in_declared_priority_order():
    result = _run_selector(
        members=["u1", "u2", "u3"],
        profiles={
            "a": {"u1": 0, "u2": 0, "u3": 0},
            "b": {"u1": 0, "u2": 0, "u3": 0},
            "c": {"u1": 9, "u2": 1, "u3": 1},
        },
        profile_key=["a", "b", "c"],
    )

    assert result["status"] == "success"
    assert result["username"] == "u2"


def test_all_keys_equal_order_keeps_member_order():
    result = _run_selector(
        members=["u2", "u1"],
        profiles={
            "a": {"u1": 1, "u2": 1},
            "b": {"u1": 2, "u2": 2},
        },
        profile_key=["a", "b"],
        tie_mode="order",
    )

    assert result["status"] == "success"
    assert result["username"] == "u2"


def test_all_keys_equal_random_uses_engine_rng():
    profiles = {
        "a": {"u1": 1, "u2": 1},
        "b": {"u1": 2, "u2": 2},
    }
    expected = random.Random(7).choice(["u1", "u2"])
    result = _run_selector(
        members=["u1", "u2"],
        profiles=profiles,
        profile_key=["a", "b"],
        tie_mode="random",
        rng=random.Random(7),
    )

    assert result["status"] == "success"
    assert result["username"] == expected


def test_missing_profile_record_counts_as_zero():
    result = _run_selector(
        members=["u1", "u2"],
        profiles={"a": {"u1": 5, "u2": None}},
        profile_key=["a"],
    )

    assert result["status"] == "success"
    assert result["username"] == "u2"


def test_invalid_non_numeric_key_is_reported_by_name():
    result = _run_selector(
        members=["u1", "u2"],
        profiles={"a": {"u1": 1, "u2": 1}, "note": {}},
        profile_key=["a", "note"],
        models={"a": "quota", "note": "note"},
    )

    assert result["status"] == "failed"
    assert "note" in result["message"]


def test_empty_members_returns_skipped():
    result = _run_selector(
        members=[],
        profiles={"a": {}},
        profile_key=["a"],
    )

    assert result["status"] == "skipped"
