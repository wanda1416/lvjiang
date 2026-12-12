"""无人值守运行（任务与生命周期 hook）共用的 pause 拦截回调。"""
from types import SimpleNamespace

import pytest

from lvjiang.runtime.batch.models import UnattendedInterrupt
from lvjiang.ui.main.run_control import RunControlMixin


def _make_callback():
    host = SimpleNamespace(
        _create_ui_callback=lambda run_context=None: (
            lambda action, **kwargs: f"normal:{action}"
        ),
    )
    return RunControlMixin._make_unattended_ui_callback(host, None)


def test_pause_raises_unattended_interrupt() -> None:
    callback = _make_callback()
    with pytest.raises(UnattendedInterrupt, match="脚本请求暂停"):
        callback("pause", message="脚本请求暂停")


def test_other_interactions_pass_through() -> None:
    assert _make_callback()("notify", message="请处理") == "normal:notify"
