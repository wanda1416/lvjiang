"""lvjiang.core.tasks 纯 Python 异步执行器测试（零 Qt 依赖）。"""
from __future__ import annotations

import threading
import time

import pytest

from lvjiang.core.tasks import (
    CancelToken,
    TaskCancelledError,
    TaskExecutor,
    active_task_count,
    shutdown_all,
    submit_task,
)


def test_executor_runs_and_tracks_active_count():
    executor = TaskExecutor("test-basic", max_workers=2)
    gate = threading.Event()
    started = threading.Event()

    def work() -> int:
        started.set()
        assert gate.wait(timeout=5.0)
        return 42

    handle = executor.submit(work)
    try:
        assert started.wait(timeout=3.0)
        assert executor.active_count() == 1
    finally:
        gate.set()

    assert handle.result(timeout=3.0) == 42
    deadline = time.monotonic() + 2.0
    while executor.active_count() != 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert executor.active_count() == 0
    executor.shutdown(wait=True)


def test_dedup_key_reuses_inflight_task_and_releases_after_done():
    executor = TaskExecutor("test-dedup", max_workers=2)
    gate = threading.Event()
    started = threading.Event()
    calls = {"n": 0}

    def work() -> str:
        calls["n"] += 1
        started.set()
        assert gate.wait(timeout=5.0)
        return f"v{calls['n']}"

    h1 = executor.submit(work, dedup_key="catalog")
    h2 = executor.submit(work, dedup_key="catalog")
    assert h1 is h2

    try:
        assert started.wait(timeout=3.0)
    finally:
        gate.set()

    assert h1.result(timeout=3.0) == "v1"
    assert calls["n"] == 1

    # 完成后再次提交同一 dedup_key 会发起新任务
    deadline = time.monotonic() + 2.0
    while executor.active_count() != 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    h3 = executor.submit(work, dedup_key="catalog")
    assert h3 is not h1
    assert h3.result(timeout=3.0) == "v2"
    executor.shutdown(wait=True)


def test_cancel_token_aborts_before_or_during_execution():
    token = CancelToken()
    token.cancel()
    assert token.is_cancelled
    with pytest.raises(TaskCancelledError):
        token.raise_if_cancelled()

    executor = TaskExecutor("test-cancel", max_workers=1)
    ran = {"flag": False}

    def work() -> int:
        ran["flag"] = True
        return 1

    handle = executor.submit(work, cancel_token=token)
    with pytest.raises(TaskCancelledError):
        handle.result(timeout=3.0)
    assert not ran["flag"]
    executor.shutdown(wait=True)


def test_process_wide_submit_and_shutdown_all():
    handle = submit_task(lambda: "ok", lane="network")
    assert handle.result(timeout=3.0) == "ok"
    deadline = time.monotonic() + 2.0
    while active_task_count("network") != 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert active_task_count("network") == 0
    shutdown_all(wait=True)
    with pytest.raises(RuntimeError, match="shut down"):
        submit_task(lambda: "late", lane="io")
