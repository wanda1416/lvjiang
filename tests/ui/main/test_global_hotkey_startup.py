"""全局热键的启动不能占用 GUI 线程。

Linux 上 ``import pynput`` 本身就会建立 X 连接（``keyboard/_xorg.py`` 导入时
初始化 Display），X 不可用时 Xlib 的阻塞 connect 会把调用线程一直挂住。这条
降级路径若留在 GUI 线程，主窗口初始化就走不完——原因是 Xwayland 队列满时新连接
只拿 EAGAIN，而 xorg 后端的 connect 是阻塞调用。

所以启动路径必须：立即返回、就绪后由 GUI 线程接管、退出途中晚到的监听器立刻
注销。这里用「会阻塞的假启动」把这三条契约钉住。
"""
from __future__ import annotations

import threading

from PyQt6.QtWidgets import QMainWindow


class _Listener:
    """pynput 监听器只需要 stop / join / is_alive 三个方法。"""

    def __init__(self):
        self.stopped = 0

    def stop(self) -> None:
        self.stopped += 1

    def join(self, timeout=None) -> None:  # noqa: ANN001 - 对齐 pynput 签名
        return None

    def is_alive(self) -> bool:
        return False


def _host(qtbot):
    """只装配热键通道需要的部分，避免构造整个主窗口。"""
    from types import SimpleNamespace

    from lvjiang.core.config.models import HotkeyConfig
    from lvjiang.ui.main.window import MainWindow

    class Host(MainWindow):
        def __init__(self):
            QMainWindow.__init__(self)
            self._user_config = SimpleNamespace(hotkeys=HotkeyConfig())
            self._global_hotkeys_active = False
            self._hotkey_listener = None
            self._hotkey_worker = None
            self._hotkey_notify_pending = False
            self._hotkeys_off = False
            self.refreshed = 0
            self._hotkey_listener_ready.connect(self._on_hotkey_listener_ready)

        def _register_native_hotkeys(self) -> bool:
            return False

        def _main_global_hotkey_bindings(self, *, include_toggle: bool = False):
            return {"<f9>": lambda: None}

        def _refresh_run_button(self) -> None:
            self.refreshed += 1

        def _refresh_pause_button(self) -> None:
            return None

    host = Host()
    qtbot.addWidget(host)
    return host


def test_global_hotkey_start_returns_before_listener_is_ready(
        qtbot, monkeypatch) -> None:
    """启动立即返回；就绪前窗口内热键仍接管，就绪后才让位。"""
    from lvjiang.core import platforms

    started = threading.Event()
    release = threading.Event()
    listener = _Listener()

    def blocking_start(bindings):
        started.set()
        release.wait(10)
        return listener

    monkeypatch.setattr(platforms, "start_global_hotkeys", blocking_start)
    host = _host(qtbot)

    host._start_main_global_hotkeys()

    assert started.wait(10)
    assert host._global_hotkeys_active is False
    assert host._hotkey_listener is None

    release.set()
    qtbot.waitUntil(lambda: host._hotkey_listener is listener, timeout=5000)
    assert host._global_hotkeys_active is True


def test_new_listener_replaces_old_one_and_stops_it(qtbot, monkeypatch) -> None:
    """改绑热键：新监听就绪后接管并注销旧通道，然后刷新按钮与提示。"""
    from lvjiang.core import platforms

    old = _Listener()
    new = _Listener()
    monkeypatch.setattr(
        platforms, "start_global_hotkeys", lambda bindings: new)
    host = _host(qtbot)
    host._hotkey_listener = old
    host._global_hotkeys_active = True

    host._start_pynput_listener_async(old_listener=old, notify=True)

    qtbot.waitUntil(lambda: host._hotkey_listener is new, timeout=5000)
    assert old.stopped == 1
    assert new.stopped == 0
    assert host.refreshed == 1


def test_listener_arriving_after_shutdown_is_stopped(qtbot) -> None:
    """退出清理已开始时，后台线程晚到的监听器要立刻注销，别留下钩子。"""
    host = _host(qtbot)
    late = _Listener()

    host._stop_hotkey_listener()
    host._hotkey_listener_ready.emit(late, None)

    assert late.stopped == 1
    assert host._hotkey_listener is None
    assert host._global_hotkeys_active is False
