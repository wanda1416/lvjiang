"""兼容入口：``AppHooks`` 契约已迁到宿主 ``lvjiang.runtime.plugins.hooks``。"""
from __future__ import annotations

from ..runtime.plugins.hooks import AppHooks, TelemetryDisclosure

__all__ = ["AppHooks", "TelemetryDisclosure"]
