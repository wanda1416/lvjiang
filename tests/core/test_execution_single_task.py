"""SingleTaskExecutor 与底层执行原语单元测试（08.1 Phase A）。"""
from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from lvjiang.core.config.wf_configs import TRANSIENT_ID_PREFIX
from lvjiang.runtime.execution import (
    SingleTaskExecutor,
    finish_history_safely,
    normalize_script_failure,
    resolve_effective_params,
    resolve_window_offset,
    save_task_result,
    to_serializable,
)


def test_resolve_window_offset_adb_and_windows() -> None:
    assert resolve_window_offset("adb", None, None) == (0, 0)

    inp = SimpleNamespace(target_hwnd=None)
    offset = resolve_window_offset(
        "windows",
        {"hwnd": 12345, "left": 100, "top": 200},
        inp,
    )
    assert offset == (100, 200)
    assert inp.target_hwnd == 12345

    with pytest.raises(ValueError, match="Windows 目标缺少窗口信息"):
        resolve_window_offset("windows", None, None)


def test_resolve_effective_params_scopes_and_overrides(monkeypatch) -> None:
    defs = [
        {"name": "count", "type": "number", "default": 1},
        {"name": "mode", "type": "text", "default": "normal"},
    ]

    temp_params, temp_src = resolve_effective_params(
        f"{TRANSIENT_ID_PREFIX}abc",
        "alice",
        defs,
        saved_params={"count": 5},
        overrides={"mode": "fast"},
    )
    assert temp_src == "global"
    assert temp_params == {"count": 5, "mode": "fast"}

    merged_params, merged_src = resolve_effective_params(
        "daily_task",
        "alice",
        defs,
        shared_config={"count": 10},
        user_override={"count": 20},
        overrides={"mode": "turbo"},
    )
    assert merged_src == "user"
    assert merged_params == {"count": 20, "mode": "turbo"}

    monkeypatch.setattr(
        "lvjiang.runtime.execution.single_task.get_wf_config",
        lambda wf_id: {"threshold": 99} if wf_id == "auto_tuning" else {},
    )
    ded_params, ded_src = resolve_effective_params(
        "auto_tuning",
        "alice",
        defs,
        scope="dedicated",
        overrides={"extra": True},
    )
    assert ded_src == "global"
    assert ded_params == {"threshold": 99, "extra": True}


def test_save_task_result_and_to_serializable(tmp_path, monkeypatch) -> None:
    class _Item:
        def to_dict(self):
            return {"中文": 42}

    assert to_serializable([_Item()]) == [{"中文": 42}]

    monkeypatch.setattr(
        "lvjiang.runtime.execution.single_task.task_result_path",
        lambda user, flow_id, started_at, task_run_id="", interrupted=False: (
            tmp_path / f"{user}_{flow_id}_{task_run_id}_{int(interrupted)}.json"
        ),
    )

    assert save_task_result("alice", "f1", "not_json_container") is None

    out = save_task_result(
        "alice",
        "f1",
        {"items": [_Item()]},
        started_at=datetime(2026, 12, 8, 10, 0, 0),
        task_run_id="run1",
        interrupted=True,
    )
    assert out is not None
    raw = out.read_text(encoding="utf-8")
    assert raw.endswith("\n")
    assert '"中文": 42' in raw
    assert json.loads(raw) == {"items": [{"中文": 42}]}


def test_finish_history_safely_swallows_exceptions() -> None:
    calls: list[dict] = []

    class _BadRun:
        def finish(self, **kwargs):
            calls.append(kwargs)
            raise RuntimeError("db locked")

    finish_history_safely(_BadRun(), context="测试", status="completed")
    finish_history_safely(None, context="测试", status="completed")
    assert calls == [{"status": "completed"}]


def test_normalize_script_failure_and_executor_execute() -> None:
    res, err = normalize_script_failure({"ok": True}, {"status": "failed", "message": "失败原因"})
    assert err == "失败原因"
    assert res == {"ok": True, "error": "失败原因"}

    res_stopped, err_stopped = normalize_script_failure({"ok": True}, -1, stopped=True)
    assert err_stopped is None
    assert res_stopped == {"ok": True}

    fake_engine = SimpleNamespace(
        return_value=-2,
        execute=lambda target, initial_variables=None: {"vars": initial_variables},
    )
    out, fail_msg = SingleTaskExecutor().execute(
        fake_engine,
        wf_path=object(),  # type: ignore[arg-type]
        initial_variables={"a": 1},
    )
    assert fail_msg is not None and "-2" in fail_msg
    assert out["vars"] == {"a": 1}
