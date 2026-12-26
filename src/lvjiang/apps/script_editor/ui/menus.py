"""脚本编辑插件菜单挂载（挂入宿主「工具」菜单并注册快捷键）。"""
from __future__ import annotations

from PyQt6.QtGui import QAction
from PyQt6.QtWidgets import QMenu

from lvjiang.i18n import tr


def _find_tools_menu(menubar) -> QMenu | None:
    for action in menubar.actions():
        if action.data() == "tools" and action.menu() is not None:
            return action.menu()
    return None


def build_menu(host, menubar) -> None:
    """在宿主「工具」菜单中追加「脚本编辑」入口，并登记快捷键 ``Alt+S``。"""
    tools_menu = _find_tools_menu(menubar)
    if tools_menu is None:
        return

    def _open_script_editor() -> None:
        from .editor_dialog import ScriptEditorDialog

        show_tool = getattr(host, "_show_modeless_tool", None)
        on_refresh = getattr(host, "_on_refresh_workflows", None)
        if callable(show_tool):
            show_tool(
                "script_editor",
                lambda: ScriptEditorDialog(host),
                lambda dialog: (
                    on_refresh()
                    if getattr(dialog, "changed", False) and callable(on_refresh)
                    else None
                ),
            )
            return
        dialog = ScriptEditorDialog(host)
        dialog.show()

    action = QAction(tr("脚本编辑"), host)
    action.triggered.connect(_open_script_editor)
    tools_menu.addAction(action)

    register_action = getattr(host, "register_menu_action", None)
    if callable(register_action):
        register_action(
            "script_editor",
            action,
            default_shortcut="Alt+S",
            group="工具",
            label="脚本编辑",
        )
