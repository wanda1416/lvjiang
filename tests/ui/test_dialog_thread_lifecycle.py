"""对话框后台 QThread 生命周期回归测试（离屏）。

模态 QDialog.exec() 返回后，PyQt6 会将 C++ 所有权交回 Python；一旦局部变量离开
作用域或被销毁，挂在对话框下的子 QThread 会因仍在运行触发
``QThread: Destroyed while thread is still running`` 直接 abort 进程。
本测试集通过 ``close()`` / ``reject()`` + ``sip.delete(dialog)`` 精准复现这一析构路径。
"""
from __future__ import annotations

import threading

from PyQt6 import sip
from PyQt6.QtCore import QThread
from PyQt6.QtWidgets import QMainWindow

from lvjiang.core.updates import announcement as ann
from lvjiang.ui import background
from lvjiang.ui.mobile import dialog as mobile_mod
from lvjiang.ui.notices import about_dialog as about_mod
from lvjiang.ui.notices import announcement_dialog as ann_mod
from lvjiang.ui.notices import my_feedback_dialog as fb_mod


def _wait_host_threads(qtbot, host) -> None:
    for thread in host.findChildren(QThread):
        if thread.isRunning():
            assert thread.wait(3000)
    qtbot.waitUntil(lambda: not any(t.isRunning() for t in host.findChildren(QThread)), timeout=3000)


def test_my_feedback_close_during_load_does_not_crash_or_cascade(qtbot, monkeypatch):
    gate = threading.Event()
    started = threading.Event()
    detail_calls: list[str] = []
    mark_read_calls: list[str] = []

    def slow_list(**_kwargs):
        started.set()
        gate.wait(3.0)
        return [{"id": "F-20260101-0001", "title": "测试工单", "status": "new"}]

    monkeypatch.setattr(fb_mod.feedback_receipts, "receipt_payloads", lambda: [])
    monkeypatch.setattr(fb_mod.feedback_client, "list_my_feedback", slow_list)
    monkeypatch.setattr(fb_mod.feedback_client, "unread_my_feedback", lambda **_kw: {"items": []})
    monkeypatch.setattr(
        fb_mod.feedback_client,
        "get_my_feedback",
        lambda fid, **_kw: detail_calls.append(fid) or {},
    )
    monkeypatch.setattr(
        fb_mod.feedback_client,
        "mark_my_feedback_read",
        lambda fid, **_kw: mark_read_calls.append(fid) or {},
    )

    host = QMainWindow()
    qtbot.addWidget(host)
    dialog = fb_mod.MyFeedbackDialog(host)
    dialog.show()
    assert started.wait(2.0)
    threads = list(dialog._threads)
    assert len(threads) == 1
    assert threads[0].parent() is host

    dialog.close()
    sip.delete(dialog)
    gate.set()

    _wait_host_threads(qtbot, host)
    assert detail_calls == []
    assert mark_read_calls == []


def test_my_feedback_reject_during_mark_read_does_not_crash(qtbot, monkeypatch):
    mark_started = threading.Event()
    mark_gate = threading.Event()

    monkeypatch.setattr(fb_mod.feedback_receipts, "receipt_payloads", lambda: [])
    monkeypatch.setattr(fb_mod.feedback_receipts, "ticket_for", lambda _fid: "t-1")
    monkeypatch.setattr(fb_mod.feedback_receipts, "mark_local_read", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        fb_mod.feedback_client,
        "list_my_feedback",
        lambda **_kw: [{"id": "F-20260101-0002", "title": "详情工单", "status": "triaged"}],
    )
    monkeypatch.setattr(fb_mod.feedback_client, "unread_my_feedback", lambda **_kw: {"items": []})
    monkeypatch.setattr(
        fb_mod.feedback_client,
        "get_my_feedback",
        lambda fid, **_kw: {
            "feedback": {"id": fid, "title": "详情工单", "kind": "bug", "status": "triaged", "body": "内容"},
            "attachments": [],
            "replies": [{"id": "R-1", "body": "已收到"}],
            "supplements": [],
        },
    )

    def slow_mark_read(_fid, **_kw):
        mark_started.set()
        mark_gate.wait(3.0)
        return {}

    monkeypatch.setattr(fb_mod.feedback_client, "mark_my_feedback_read", slow_mark_read)

    host = QMainWindow()
    qtbot.addWidget(host)
    dialog = fb_mod.MyFeedbackDialog(host)

    # 列表加载完会自动选中首行并级联详情加载，随后进入未追踪的 _mark_read 线程
    qtbot.waitUntil(lambda: mark_started.is_set(), timeout=3000)
    assert any(t.isRunning() for t in dialog._threads)

    dialog.reject()
    sip.delete(dialog)
    mark_gate.set()

    _wait_host_threads(qtbot, host)


def test_announcement_dialog_reject_during_refresh_and_error_cleanup(qtbot, monkeypatch):
    started = threading.Event()
    gate = threading.Event()

    def failing_fetch(**_kwargs):
        started.set()
        gate.wait(3.0)
        raise ann.AnnouncementNetworkError("网络超时")

    monkeypatch.setattr(ann, "fetch_announcement_manifest", failing_fetch)
    monkeypatch.setattr(ann, "load_cached_manifest", lambda: None)
    monkeypatch.setattr(ann, "get_cached_etag", lambda: "")

    host = QMainWindow()
    qtbot.addWidget(host)
    dialog = ann_mod.AnnouncementDialog(None, parent=host)
    dialog.refresh()
    assert started.wait(2.0)
    assert dialog._checker is not None
    assert dialog._checker.parent() is host

    dialog.reject()
    sip.delete(dialog)
    gate.set()

    _wait_host_threads(qtbot, host)


def test_about_dialog_reject_during_update_check_suppresses_popup(qtbot, monkeypatch):
    started = threading.Event()
    gate = threading.Event()

    class _Release:
        version = "99.0.0"

    def slow_release():
        started.set()
        gate.wait(3.0)
        return _Release()

    monkeypatch.setattr(background, "fetch_latest_release", slow_release)

    host = QMainWindow()
    qtbot.addWidget(host)
    dialog = about_mod.AboutDialog(parent=host)
    dialog._check_update()
    assert started.wait(2.0)
    assert dialog._update_checker is not None
    assert dialog._update_checker.parent() is host

    # 如果回调未断开且未判断 _closing，返回 99.0.0 会触发 UpdateDialog.exec() 被 conftest 拦截报错
    dialog.reject()
    sip.delete(dialog)
    gate.set()

    _wait_host_threads(qtbot, host)


def test_about_dialog_destroyed_without_done_does_not_popup(qtbot, monkeypatch):
    started = threading.Event()
    gate = threading.Event()

    class _Release:
        version = "99.0.0"

    def slow_release():
        started.set()
        gate.wait(3.0)
        return _Release()

    monkeypatch.setattr(background, "fetch_latest_release", slow_release)

    host = QMainWindow()
    qtbot.addWidget(host)
    dialog = about_mod.AboutDialog(parent=host)
    dialog._check_update()
    assert started.wait(2.0)

    # 不走 done()。若 destroyed 断的是构造时的空列表，99.0.0 会打开更新框。
    sip.delete(dialog)
    gate.set()

    _wait_host_threads(qtbot, host)


def test_announcement_dialog_destroyed_without_done_does_not_touch_widgets(qtbot, monkeypatch):
    started = threading.Event()
    gate = threading.Event()

    def failing_fetch(**_kwargs):
        started.set()
        gate.wait(3.0)
        raise ann.AnnouncementNetworkError("网络超时")

    monkeypatch.setattr(ann, "fetch_announcement_manifest", failing_fetch)
    monkeypatch.setattr(ann, "load_cached_manifest", lambda: None)
    monkeypatch.setattr(ann, "get_cached_etag", lambda: "")

    host = QMainWindow()
    qtbot.addWidget(host)
    dialog = ann_mod.AnnouncementDialog(None, parent=host)
    dialog.refresh()
    assert started.wait(2.0)

    sip.delete(dialog)
    gate.set()

    _wait_host_threads(qtbot, host)


def test_mobile_dialog_reject_defers_close_until_worker_finishes(qtbot, monkeypatch):
    started = threading.Event()
    gate = threading.Event()

    def slow_adb(*, cancel_check=None):
        started.set()
        while not gate.is_set():
            if cancel_check and cancel_check():
                break
            gate.wait(0.05)
        return []

    monkeypatch.setattr(mobile_mod, "list_adb_devices", slow_adb)
    monkeypatch.setattr(mobile_mod, "lan_addresses", list)
    monkeypatch.setattr(mobile_mod, "find_local_apk", lambda *_a: None)

    dialog = mobile_mod.MobileDeviceDialog()
    qtbot.addWidget(dialog)
    assert started.wait(2.0)
    assert any(w.isRunning() for w in dialog._workers)

    dialog.reject()
    assert dialog._close_pending is True
    assert not dialog.isEnabled()

    gate.set()
    qtbot.waitUntil(lambda: not any(w.isRunning() for w in dialog._workers), timeout=3000)
