"""云端排版对话框与创建快照的异步加载及关窗安全性测试。"""
from __future__ import annotations

import threading
from types import SimpleNamespace

from PyQt6.QtWidgets import QMessageBox, QWidget

from lvjiang.core.sync.client import SyncError
from lvjiang.core.sync.layout_sync import RemoteLayout
from lvjiang.ui.profile import layout_transfer
from lvjiang.ui.widgets.async_task import active_worker_count


def _remote(version: int, name: str = "默认") -> RemoteLayout:
    return RemoteLayout(
        version=version,
        name=name,
        sha256=f"{version:064d}",
        updated_at="2026-12-11 10:00:00",
        origin_name="DESKTOP-A",
        platform="windows",
    )

def test_cloud_layout_dialog_async_load_populates_and_enables_actions(qtbot):
    """弱网下云端排版对话框立即打开，拉完版本目录后解锁操作区。"""
    gate = threading.Event()

    def slow_catalog():
        assert gate.wait(timeout=5.0)
        return [_remote(2, "新版"), _remote(1, "旧版")]

    dialog = layout_transfer.build_cloud_layout_dialog(
        None,
        local_summary="2 个分组 / 6 列",
        allow_upload=True,
        load_catalog=slow_catalog,
    )
    qtbot.addWidget(dialog)
    try:
        assert dialog.confirm_button is not None
        assert not dialog.confirm_button.isEnabled()
        assert "正在从云端加载" in dialog.status_label.text()
    finally:
        gate.set()
    qtbot.waitUntil(lambda: dialog.version_combo.count() == 2, timeout=3000)
    assert dialog.confirm_button.isEnabled()
    assert dialog.update_radio.isChecked()
    qtbot.waitUntil(lambda: active_worker_count() == 0, timeout=3000)


def test_cloud_layout_dialog_close_mid_load_does_not_crash(qtbot):
    """加载排版版本期间关闭并销毁对话框，后台线程结束后不崩溃且释放引用。"""
    started = threading.Event()
    gate = threading.Event()
    finished = threading.Event()

    def slow_catalog():
        started.set()
        gate.wait(timeout=5.0)
        finished.set()
        return [_remote(1)]

    dialog = layout_transfer.build_cloud_layout_dialog(
        None,
        local_summary="1 个分组 / 2 列",
        allow_upload=True,
        load_catalog=slow_catalog,
    )
    try:
        assert started.wait(timeout=3.0)
        dialog.reject()
        dialog.deleteLater()
        qtbot.wait(30)
    finally:
        gate.set()

    assert finished.wait(timeout=3.0)
    qtbot.waitUntil(lambda: active_worker_count() == 0, timeout=3000)
    qtbot.waitUntil(lambda: active_worker_count() == 0, timeout=3000)


def test_cloud_layout_dialog_error_and_retry_to_legacy_mode(qtbot):
    """拉取目录失败后显示重试按钮，点击重试切到旧版单槽位模式。"""
    attempts = {"n": 0}

    def flaky_catalog():
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise SyncError("upstream timeout")
        return None

    dialog = layout_transfer.build_cloud_layout_dialog(
        None,
        local_summary="1 个分组 / 2 列",
        allow_upload=True,
        load_catalog=flaky_catalog,
    )
    qtbot.addWidget(dialog)

    qtbot.waitUntil(lambda: not dialog.retry_button.isHidden(), timeout=3000)
    assert "upstream timeout" in dialog.status_label.text()

    dialog.retry_button.click()
    qtbot.waitUntil(
        lambda: dialog.confirm_button is not None and dialog.confirm_button.isEnabled(),
        timeout=3000,
    )
    assert dialog.retry_button.isHidden()
    assert dialog.version_combo.isHidden()
    assert dialog.create_radio.isChecked()
    qtbot.waitUntil(lambda: active_worker_count() == 0, timeout=3000)


def test_cloud_layout_dialog_blocks_close_during_submit(qtbot):
    """上传/下载进行中阻止误关对话框，完成后再关闭。"""
    started = threading.Event()
    gate = threading.Event()

    def on_submit(dlg, _action: str, _version: int | None, _name: str, _catalog) -> None:
        dlg.async_scope.run(
            lambda: (started.set(), gate.wait(timeout=5.0)),
            on_success=lambda _res: dlg.accept(),
            key="transfer",
        )

    dialog = layout_transfer.build_cloud_layout_dialog(
        None,
        [_remote(1)],
        local_summary="1 个分组 / 2 列",
        allow_upload=True,
        on_submit=on_submit,
    )
    qtbot.addWidget(dialog)

    dialog.confirm_button.click()
    assert started.wait(timeout=3.0)

    dialog.reject()
    assert dialog.result() == 0
    assert dialog.async_scope.has_active("transfer")

    gate.set()
    qtbot.waitUntil(lambda: dialog.result() != 0, timeout=3000)
    qtbot.waitUntil(lambda: active_worker_count() == 0, timeout=3000)


def test_create_snapshot_async_and_parent_closed_safely(qtbot, monkeypatch):
    """创建快照走 AsyncTaskScope 异步执行；宿主关闭后返回不弹框、不崩溃。"""
    started = threading.Event()
    gate = threading.Event()
    finished = threading.Event()
    popups: list[str] = []

    monkeypatch.setattr(layout_transfer, "is_android", lambda: False)
    monkeypatch.setattr(layout_transfer, "has_local_session", lambda: True)
    monkeypatch.setattr(layout_transfer, "access_token", lambda: "tok-123")
    monkeypatch.setattr(
        QMessageBox,
        "information",
        lambda *_args, **_kwargs: popups.append("info"),
    )
    monkeypatch.setattr(
        QMessageBox,
        "warning",
        lambda *_args, **_kwargs: popups.append("warn"),
    )

    from lvjiang.core.profile import snapshot_sync

    def slow_refresh(_token: str):
        started.set()
        gate.wait(timeout=5.0)
        finished.set()
        return SimpleNamespace(errors=[], describe=lambda: "ok")

    monkeypatch.setattr(snapshot_sync, "refresh_snapshot", slow_refresh)
    parent = QWidget()
    layout_transfer.create_snapshot(parent)
    try:
        assert started.wait(timeout=3.0)

        # 在途期间销毁宿主控件
        parent.close()
        parent.deleteLater()
        qtbot.wait(30)
    finally:
        gate.set()

    assert finished.wait(timeout=3.0)
    qtbot.waitUntil(lambda: active_worker_count() == 0, timeout=3000)
    qtbot.wait(30)
    assert popups == []
