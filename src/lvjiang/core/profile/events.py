"""Profile 更新通知；服务不认识 Qt 消费者。"""
from __future__ import annotations

import threading
from collections.abc import Callable

from loguru import logger

_lock = threading.RLock()
_observers: list[Callable[[str], None]] = []


def observe_updates(callback: Callable[[str], None]) -> Callable[[], None]:
    with _lock:
        _observers.append(callback)

    def remove() -> None:
        with _lock:
            if callback in _observers:
                _observers.remove(callback)

    return remove


def notify_updated(username: str) -> None:
    with _lock:
        callbacks = _observers.copy()
    for callback in callbacks:
        try:
            callback(username)
        except Exception as error:
            logger.warning("Profile 已更新，通知消费者失败：{}", error)
