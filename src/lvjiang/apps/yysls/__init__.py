"""燕云十六声（YYSLS）插件。

全部核心与桌面 UI 扩展通过 ``plugin.toml`` 声明式注册，
本包顶层不得 import PyQt6，保持「插件 import 不触发 PyQt6」约定。
"""
from __future__ import annotations
