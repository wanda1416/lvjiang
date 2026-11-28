"""任务启动时把冻结的 step_interval 交给输入后端，供手势取消重试使用。"""
from lvjiang.core.config.models import DelayParam
from tests.workflows.conftest import make_engine


def test_engine_binds_frozen_step_interval(tmp_path):
    seen: dict = {}

    class Input:
        stop_check = None

        def bind_delay_params(self, delay_params, pause_check=None):
            seen["params"] = delay_params
            seen["pause"] = pause_check

    params = {"step_interval": DelayParam(label="操作间隔", range=(1.5, 1.7))}
    workflow = tmp_path / "task.wf"
    workflow.write_text('log "ok"\n', encoding="utf-8")
    engine = make_engine(input_ctrl=Input(), delay_params=params)
    engine._execute_unlocked(workflow)

    assert seen["params"]["step_interval"].range == (1.5, 1.7)
    assert seen["pause"] == engine._wait_if_paused
    assert engine._input.stop_check == engine._stop_check
