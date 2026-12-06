"""Windows 系统级热键 Qt 消息过滤与生命周期管理器。"""
from __future__ import annotations

import ctypes
import sys
from collections.abc import Callable
from ctypes import wintypes

from loguru import logger
from PyQt6.QtCore import QAbstractNativeEventFilter

from ...core.desktop.hotkey_native import (
    _HOTKEY_ID_BASE,
    MOD_NOREPEAT,
    WM_HOTKEY,
    parse_hotkey,
)


class _MessageFilter(QAbstractNativeEventFilter):
    """从 Qt 的消息泵里截获 ``WM_HOTKEY``。"""

    def __init__(self) -> None:
        super().__init__()
        self.callbacks: dict[int, Callable[[], None]] = {}

    def nativeEventFilter(self, event_type, message):  # noqa: N802 - Qt API
        if not self.callbacks:
            return False, 0
        try:
            if bytes(event_type) == b"windows_generic_MSG":
                msg = ctypes.cast(
                    int(message), ctypes.POINTER(wintypes.MSG)).contents
                if msg.message == WM_HOTKEY:
                    callback = self.callbacks.get(int(msg.wParam))
                    if callback is not None:
                        callback()
                        return True, 0
        except Exception:  # noqa: BLE001 - 解析失败不能打断事件分发
            logger.debug("解析 WM_HOTKEY 失败", exc_info=True)
        return False, 0


class NativeHotkeyManager:
    """在一个窗口上注册系统热键；回调在 GUI 线程执行。"""

    def __init__(self) -> None:
        self._filter = _MessageFilter()
        self._window = 0
        self._installed = False
        self._registered: dict[int, str] = {}

    @staticmethod
    def available() -> bool:
        """系统热键只在 Windows 可用；其他平台沿用 pynput 的监听器。"""
        return sys.platform == "win32"

    def install(self, app, window_handle: int) -> bool:
        """安装消息过滤器并记住目标窗口，返回是否可以注册热键。"""
        if not self.available():
            return False
        self._window = int(window_handle or 0)
        if self._window == 0:
            return False
        if not self._installed and app is not None:
            app.installNativeEventFilter(self._filter)
            self._installed = True
        return True

    def register(self, hotkey_id: int, text: str, callback: Callable[[], None]) -> bool:
        """注册一个系统热键；失败时返回 False，由调用方降级。"""
        if not self.available() or not self._window:
            return False
        parsed = parse_hotkey(text)
        if parsed is None:
            logger.warning(f"系统热键 {text} 不是受支持的键位")
            return False
        mods, vk = parsed
        try:
            ok = bool(ctypes.windll.user32.RegisterHotKey(
                self._window, hotkey_id, mods | MOD_NOREPEAT, vk))
        except Exception as exc:  # noqa: BLE001 - 系统调用失败不应中断启动
            logger.warning(f"系统热键 {text} 注册异常: {exc}")
            return False
        if not ok:
            logger.warning(f"系统热键 {text} 注册失败（大概率被其他程序占用）")
            return False
        self._filter.callbacks[hotkey_id] = callback
        self._registered[hotkey_id] = text
        logger.info(f"系统热键已注册: {text}")
        return True

    def unregister_all(self) -> None:
        """注销全部热键，用于重启监听与退出。"""
        if not self.available():
            self._registered.clear()
            self._filter.callbacks.clear()
            return
        for hotkey_id, text in list(self._registered.items()):
            try:
                ctypes.windll.user32.UnregisterHotKey(self._window, hotkey_id)
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"注销系统热键 {text} 失败: {exc}")
        self._registered.clear()
        self._filter.callbacks.clear()

    @staticmethod
    def next_id(offset: int = 0) -> int:
        """落单的热键 ID：同一个窗口内唯一即可，取固定基准避免与系统冲突。"""
        return _HOTKEY_ID_BASE + offset

    def allocate_id(self) -> int:
        """分配一个本管理器内未被占用的热键 ID。"""
        used = set(self._registered) | set(self._filter.callbacks)
        candidate = _HOTKEY_ID_BASE
        while candidate in used:
            candidate += 1
        return candidate
