"""配置与脚本资产变更的轻量化宿主观察点（零业务、零 Qt 依赖）。

设计边界：
- 配置管线（``ConfigResolver``）与脚本管线（``editor_dialog`` / ``record_dialog``）
  各自独立，仅在真实落盘/删除/撤销时通过本模块发出只读事件。
- 当没有任何插件监听时，``has_mutation_listeners()`` 直接返回 ``False``，
  调用方连写入前的 ``before_data`` 都不读，保持零额外 I/O。
- 单个监听器抛错会被捕获并记录日志，绝不阻断正常的配置或脚本保存流程。
"""
from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from loguru import logger

if TYPE_CHECKING:
    from .resolver import ConfigResolver

PIPELINE_CONFIG = "config"
PIPELINE_SCRIPT = "script"

ACTION_WRITE = "write"
ACTION_DELETE = "delete"
ACTION_REVERT = "revert"

#: 读取 before_data 的最大体积上限（防止模板 PNG 等大二进制文件被无谓读入内存）。
MAX_BEFORE_DATA_BYTES = 2 * 1024 * 1024


@dataclass(frozen=True)
class AssetMutationEvent:
    """单次配置或脚本文件变更的只读事实事件。"""

    pipeline: str
    rel_path: str
    layer: str
    action: str
    data: bytes | None = None
    before_data: bytes | None = None
    origin: str = "save"
    resolver: ConfigResolver | None = None


MutationListener = Callable[[AssetMutationEvent], None]

_lock = threading.Lock()
_entries: list[tuple[str, MutationListener]] = []


def add_mutation_listener(
    listener: MutationListener,
    *,
    owner: str = "",
) -> None:
    """注册资产变更监听器（按 ``(owner, listener)`` 去重）。"""
    with _lock:
        for existing_owner, existing in _entries:
            if existing is listener and existing_owner == owner:
                return
        _entries.append((owner, listener))


def remove_mutation_listener(listener: MutationListener) -> None:
    """注销指定的资产变更监听器。"""
    with _lock:
        _entries[:] = [
            (owner, cb) for owner, cb in _entries if cb is not listener
        ]


def remove_mutation_listeners_by_owner(owner: str) -> None:
    """按插件/归属者 ID 批量注销其全部资产变更监听器。"""
    if not owner:
        return
    with _lock:
        _entries[:] = [(o, cb) for o, cb in _entries if o != owner]


def clear_mutation_listeners() -> None:
    """清空全部资产变更监听器（测试隔离用）。"""
    with _lock:
        _entries.clear()


def has_mutation_listeners() -> bool:
    """当前是否存在已注册的资产变更监听器。"""
    with _lock:
        return bool(_entries)


def emit_mutation(event: AssetMutationEvent) -> None:
    """向全部监听器派发资产变更事件（逐个异常隔离）。"""
    with _lock:
        if not _entries:
            return
        snapshot = list(_entries)
    for owner, listener in snapshot:
        try:
            listener(event)
        except Exception as exc:  # noqa: BLE001
            tag = f" ({owner})" if owner else ""
            logger.warning(f"资产变更监听器异常{tag} {event.rel_path}: {exc}")
