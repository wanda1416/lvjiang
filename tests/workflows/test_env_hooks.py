"""Phase A: WorkflowEngine 外部可变环境 Hook 点回归测试。

覆盖 04-wf-simulation-hardening 补齐的四类环境注入点：
1. ProfilePort 拦截全部 10 个 profile_* 内置函数（不触碰真实磁盘/全局 profile）。
2. app_controller / android_app_controller 离线注入（无需真实 _android_device）。
3. runtime_clock.wall_time() 驱动 clock() / datetime()，且保持位置参数兼容。
4. rng 注入透传至 BaseWorkflow，同种子产生确定性偏移。
"""

from __future__ import annotations

import random
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

from lvjiang.core.layout.models import Layout, Point
from lvjiang.workflows.base.core import BaseWorkflow
from lvjiang.workflows.builtins import get_function
from lvjiang.workflows.engine import WorkflowEngine
from lvjiang.workflows.ports import ProfilePort


class _StubProfilePort:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def get(self, username: str, key: str) -> float | str | None:
        self.calls.append(("get", (username, key)))
        return f"val:{username}:{key}"

    def is_locked(self, username: str, key: str) -> bool:
        self.calls.append(("is_locked", (username, key)))
        return key == "locked_key"

    def set_value(
        self, username: str, key: str, value: Any, source: str,
    ) -> float | str:
        self.calls.append(("set_value", (username, key, value, source)))
        return value

    def observe(
        self, username: str, key: str, value: Any, source: str,
    ) -> dict[str, Any]:
        self.calls.append(("observe", (username, key, value, source)))
        return {"value": value}

    def inc(
        self, username: str, key: str, delta: float, source: str,
    ) -> float:
        self.calls.append(("inc", (username, key, delta, source)))
        return 10.0 + delta

    def model_type(self, key: str) -> str:
        self.calls.append(("model_type", (key,)))
        return "counter"

    def declare(
        self, model_type: str, key: str, definition: dict[str, Any],
    ) -> dict[str, Any]:
        self.calls.append(("declare", (model_type, key, definition)))
        return {"key": key, "model": model_type}

    def read_all(self, username: str) -> dict[str, Any]:
        self.calls.append(("read_all", (username,)))
        return {"a": 1}

    def cap(self, key: str) -> int | float:
        self.calls.append(("cap", (key,)))
        return 100

    def history_aggregate(
        self,
        username: str,
        key: str,
        operation: str = "sum",
        source: str | None = None,
        change_types: Any = None,
        direction: str = "all",
        period: str | None = None,
    ) -> float:
        self.calls.append(
            ("history_aggregate", (username, key, operation, source, period))
        )
        return 42.0


def _fn(name: str):
    fn = get_function(name)
    assert fn is not None, f"内置函数 {name} 未注册"
    return fn


def test_profile_port_intercepts_all_ten_builtins():
    port: ProfilePort = _StubProfilePort()
    engine = SimpleNamespace(profile_port=port, run_username="u1", current_task_id="t1")

    assert _fn("profile_get")(engine, "stamina") == "val:u1:stamina"
    assert _fn("profile_locked")(engine, "locked_key") is True
    assert _fn("profile_set")(engine, "stamina", 50) == 50
    assert _fn("profile_observe")(engine, "stamina", 60) == {"value": 60}
    assert _fn("profile_inc")(engine, "runs", 2) == 12.0
    assert _fn("profile_model")(engine, "runs") == "counter"
    assert _fn("profile_declare")(engine, "counter", "runs", {"label": "次数"}) == {
        "key": "runs",
        "model": "counter",
    }
    assert _fn("profile_all")(engine) == {"a": 1}
    assert _fn("profile_cap")(engine, "runs") == 100
    assert _fn("profile_history_aggregate")(engine, "runs", "sum") == 42.0

    called_methods = [name for name, _ in port.calls]  # type: ignore[attr-defined]
    assert called_methods == [
        "get",
        "is_locked",
        "set_value",
        "observe",
        "inc",
        "model_type",
        "declare",
        "read_all",
        "cap",
        "history_aggregate",
    ]


def test_app_and_android_app_controller_injection_offline():
    pc_ctrl = MagicMock()
    pc_ctrl.is_running.return_value = True
    android_ctrl = MagicMock()
    android_ctrl.wait_stable_frame.return_value = True

    engine = SimpleNamespace(
        _app_controller=pc_ctrl,
        _android_app_controller=android_ctrl,
        _android_device=None,
    )
    assert _fn("app_is_running")(engine, "demo_app") is True
    assert _fn("android_wait_stable_frame")(engine, "demo_app", 10, 0.5) is True
    pc_ctrl.is_running.assert_called_once_with("demo_app")
    android_ctrl.wait_stable_frame.assert_called_once_with("demo_app", 10.0, 0.5)


def test_clock_and_datetime_use_runtime_clock_wall_time():
    fixed_ts = 1700000000.0  # 2023-11-14 UTC
    fake_clock = SimpleNamespace(
        monotonic=lambda: 12.5,
        sleep=lambda _s: None,
        wall_time=lambda: fixed_ts,
    )
    engine = SimpleNamespace(runtime_clock=fake_clock)

    assert _fn("clock")(engine) == fixed_ts
    assert _fn("datetime")(engine, "%Y") == "2023"
    # 位置参数直调（不传 engine）仍保持向后兼容
    assert _fn("datetime")(fixed_ts, "%Y") == "2023"


def test_engine_injects_hooks_and_rng_is_deterministic():
    layout = Layout(key="test", name="test")
    pt = Point(key="btn", cx_ratio=0.5, cy_ratio=0.5, r_ratio=0.05)

    def _sample_points(seed: int) -> list[tuple[int, int]]:
        cap = MagicMock()
        cap.get_size.return_value = (1920, 1080)
        wf = BaseWorkflow(
            capture=cap,
            ocr=MagicMock(),
            input_ctrl=MagicMock(),
            layout=layout,
            rng=random.Random(seed),
        )
        wf._capture_size = lambda: (1920, 1080)  # type: ignore[method-assign]
        return [wf._point_to_screen(pt) for _ in range(5)]

    assert _sample_points(2026) == _sample_points(2026)

    port = _StubProfilePort()
    pc_ctrl = MagicMock()
    android_ctrl = MagicMock()
    rng = random.Random(7)
    engine = WorkflowEngine(
        capture=MagicMock(),
        ocr=MagicMock(),
        input_ctrl=MagicMock(),
        layout=layout,
        profile_port=port,
        app_controller=pc_ctrl,
        android_app_controller=android_ctrl,
        rng=rng,
    )
    assert engine.profile_port is port
    assert engine._app_controller is pc_ctrl
    assert engine._android_app_controller is android_ctrl
    assert engine._rng is rng
