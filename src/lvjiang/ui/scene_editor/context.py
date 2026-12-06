"""场景编辑器显式上下文 —— 封装任务包隔离作用域与 ContextVar 生命周期。"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from ...core.config.resolver import reset_scoped_resolver, set_scoped_resolver
from ...core.layout.screenshots import (
    reset_scoped_screenshots_dir,
    set_scoped_screenshots_dir,
)
from ...core.scene.registry import reset_scoped_registry, set_scoped_registry


@dataclass
class SceneEditorContext:
    """持有独立任务包的解析器、场景注册表与截图根目录。

    替代原有的裸三元组 ``_package_scope_state``，通过显式成员传递到
    ``SceneTab`` / ``RegionCanvas``，减少对 Qt 父子控件链的向上探测。
    """

    resolver: Any
    registry: Any
    screenshots_dir: Any
    _depth: int = field(default=0, init=False, repr=False)

    @contextmanager
    def activate(self):
        """在当前调用栈期间切入任务包作用域，退出即恢复全局 ContextVar。"""
        if self._depth:
            yield
            return
        res_tok = set_scoped_resolver(self.resolver)
        reg_tok = set_scoped_registry(self.registry)
        shot_tok = set_scoped_screenshots_dir(self.screenshots_dir)
        self._depth = 1
        try:
            yield
        finally:
            self._depth = 0
            reset_scoped_screenshots_dir(shot_tok)
            reset_scoped_registry(reg_tok)
            reset_scoped_resolver(res_tok)
