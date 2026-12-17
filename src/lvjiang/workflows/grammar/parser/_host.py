"""DSL 解析器 Mixin 宿主协议（仅类型检查期使用）。"""
from __future__ import annotations

from typing import Any, Protocol

from ..ast_nodes import Literal


class _ParserHost(Protocol):
    """声明 `_DSLTransformer` 提供给各语法 Mixin 的工具方法。"""

    def _line(self, items: Any) -> int: ...

    def _token_span(self, token: Any) -> tuple[int, int, int]: ...

    def _unquote(self, s: str) -> str: ...

    def _unquote_raw(self, s: str) -> str: ...

    def _ensure_literal(self, node: Any) -> Literal: ...

    def _normalize_expr(self, node: Any) -> Any: ...
