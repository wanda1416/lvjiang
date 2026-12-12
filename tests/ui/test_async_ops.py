"""lvjiang.ui.async_ops Qt 桥接层测试。"""
from __future__ import annotations

import threading

from PyQt6.QtWidgets import QDialog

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
