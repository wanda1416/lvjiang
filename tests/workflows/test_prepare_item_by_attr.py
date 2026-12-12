"""属性单元用户选择工作流按指定 Profile 值选角色。"""
from pathlib import Path

from lvjiang.workflows.engine.signals import _ReturnSignal
from lvjiang.workflows.grammar import parse_text
from tests.workflows.conftest import make_engine

_SELECTOR_PATH = Path("config/system/workflows/batch/select_user_by_attr.wf")


def test_select_user_by_attr_standalone_and_metadata():
    from lvjiang.runtime.batch.config import declares_user_selector

    assert declares_user_selector("batch/select_user_by_attr.wf") is True
    assert declares_user_selector("batch/prepare_item.wf") is False

    program = parse_text(_SELECTOR_PATH.read_text(encoding="utf-8"))
    engine = make_engine(run_env="android")
    workflow = engine._ensure_workflow()
    original = workflow.call_function

    def call_function(name, args, engine=None):
        if name == "profile_model":
            return "quota"
        if name == "profile_get":
            return {"u1": 15, "u2": 3}[args[1]]
        return original(name, args, engine=engine)

    workflow.call_function = call_function
    engine._procs = dict(program.procs)
    engine.variables = {
        "profile_key": "",
        "batch_unit_profile_keys": ["weekly"],
        "batch_unit_members": [{"username": "u1"}, {"username": "u2"}],
        "batch_state": {"k": 1},
    }
    try:
        engine._exec_body(program.body)
        raise AssertionError("select_user_by_attr.wf 必须 return 结果")
    except _ReturnSignal as signal:
        assert signal.value["status"] == "success"
        assert signal.value["username"] == "u2"
        assert signal.value["state"] == {"k": 1}
