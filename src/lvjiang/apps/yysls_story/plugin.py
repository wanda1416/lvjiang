"""燕云剧情（yysls_story）v2 三阶段装配入口。"""
from __future__ import annotations

from lvjiang.runtime.plugins import PluginContext, PluginUIContext


def _migrate_story_library() -> None:
    from .migration import migrate_story_library

    migrate_story_library()


def _build_menu(host, menubar):
    from .menu import build_menu

    build_menu(host, menubar)


def register_core(ctx: PluginContext) -> None:
    ctx.builtins.register_module("lvjiang.apps.yysls_story.builtins")
    ctx.lifecycle.on_startup(_migrate_story_library)


def register_ui(ui: PluginUIContext) -> None:
    ui.add_menu_builder(_build_menu)
