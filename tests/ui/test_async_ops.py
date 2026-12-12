"""lvjiang.ui.async_ops Qt 桥接层测试。"""
from __future__ import annotations

import threading

import pytest
from PyQt6.QtWidgets import QDialog

from lvjiang.core.tasks import TaskCancelledError, TaskExecutor
from lvjiang.ui.async_ops import AsyncTaskScope, CancelToken, active_worker_count


def test_run_cancellable_cancels_token_on_dialog_close(qtbot):
    """关闭对话框时 AsyncTaskScope 触发协作取消且不再回调 UI。"""
    started = threading.Event()
    observed_cancel = threading.Event()
    called_ui: list[object] = []

    def work(token: CancelToken) -> str:
        started.set()
        if token.wait(timeout=5.0):
            observed_cancel.set()
            token.raise_if_cancelled()
        return "done"

    dlg = QDialog()
    scope = AsyncTaskScope(dlg)
    scope.run_cancellable(
        work,
        on_success=called_ui.append,
        on_error=called_ui.append,
        key="fetch",
    )
    assert started.wait(timeout=3.0)

    dlg.reject()
    dlg.deleteLater()
    qtbot.wait(30)

    assert observed_cancel.wait(timeout=3.0)
    qtbot.waitUntil(lambda: active_worker_count() == 0, timeout=3000)
    qtbot.wait(30)
    assert called_ui == []


def test_same_key_re_run_cancels_previous_token_and_drops_stale(qtbot):
    """同一 key 发起新请求时，前一次任务收到取消信号且结果不会覆盖新结果。"""
    first_started = threading.Event()
    first_cancelled = threading.Event()
    results: list[str] = []

    def first(token: CancelToken) -> str:
        first_started.set()
        if token.wait(timeout=5.0):
            first_cancelled.set()
        return "stale"

    dlg = QDialog()
    qtbot.addWidget(dlg)
    scope = AsyncTaskScope(dlg)
    scope.run_cancellable(first, on_success=results.append, key="detail")
    assert first_started.wait(timeout=3.0)

    scope.run(lambda: "fresh", on_success=results.append, key="detail")
    assert first_cancelled.wait(timeout=3.0)
    qtbot.waitUntil(lambda: results == ["fresh"], timeout=3000)
    qtbot.waitUntil(lambda: active_worker_count() == 0, timeout=3000)
    qtbot.wait(30)
    assert results == ["fresh"]


def test_dedup_key_is_isolated_across_scopes(qtbot):
    """不同作用域使用相同 dedup_key 时互不取消，关闭对话框不会打断主窗口任务。"""
    main_started = threading.Event()
    release_main = threading.Event()
    main_results: list[str] = []

    def main_work(token: CancelToken) -> str:
        main_started.set()
        assert release_main.wait(timeout=3.0)
        token.raise_if_cancelled()
        return "main-ok"

    def dialog_work(token: CancelToken) -> str:
        token.wait(timeout=3.0)
        token.raise_if_cancelled()
        return "dialog-ok"

    main_host = QDialog()
    other_dlg = QDialog()
    qtbot.addWidget(main_host)
    qtbot.addWidget(other_dlg)
    main_scope = AsyncTaskScope(main_host)
    dialog_scope = AsyncTaskScope(other_dlg)

    main_scope.run_cancellable(
        main_work,
        on_success=main_results.append,
        key="manifest",
        dedup_key="announcement:manifest",
    )
    assert main_started.wait(timeout=3.0)

    dialog_scope.run_cancellable(
        dialog_work,
        key="manifest",
        dedup_key="announcement:manifest",
    )
    # 关闭对话框只能取消它自己的句柄，绝不能波及 main_scope。
    other_dlg.reject()
    release_main.set()

    qtbot.waitUntil(lambda: main_results == ["main-ok"], timeout=3000)
    qtbot.waitUntil(lambda: active_worker_count() == 0, timeout=3000)


def test_on_done_runs_when_task_raises_cancelled_while_scope_alive(qtbot):
    """宿主存活且未换代时，任务抛出 TaskCancelledError 仍应触发 on_done 清理 UI 状态。"""
    done_calls: list[str] = []
    err_calls: list[Exception] = []

    def raise_cancelled() -> str:
        raise TaskCancelledError("aborted")

    dlg = QDialog()
    qtbot.addWidget(dlg)
    scope = AsyncTaskScope(dlg)
    scope.run(
        raise_cancelled,
        on_error=err_calls.append,
        on_done=lambda: done_calls.append("done"),
        key="op",
    )

    qtbot.waitUntil(lambda: done_calls == ["done"], timeout=3000)
    assert err_calls == []


def test_task_executor_rejects_submit_after_shutdown():
    """TaskExecutor.shutdown() 后再提交任务必须抛错，避免复活无人收线的线程池。"""
    executor = TaskExecutor("test-closed", max_workers=1)
    executor.shutdown(wait=True)
    with pytest.raises(RuntimeError, match="already shut down"):
        executor.submit(lambda: 1)
