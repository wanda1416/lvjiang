"""移动设备插件菜单挂载（挂入宿主「工具」菜单并注册快捷键）。"""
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
    """在宿主「工具」菜单中追加「移动设备」入口，并登记快捷键 ``Alt+D``。"""
    tools_menu = _find_tools_menu(menubar)
    if tools_menu is None:
        return

    def _open_mobile_device() -> None:
        from .dialog import MobileDeviceDialog

        show_tool = getattr(host, "_show_modeless_tool", None)
        if callable(show_tool):
            show_tool("mobile_device", lambda: MobileDeviceDialog(host, host))
            return
        dialog = MobileDeviceDialog(host, host)
        dialog.show()

    action = QAction(tr("移动设备"), host)
    action.triggered.connect(_open_mobile_device)
    tools_menu.addAction(action)

    register_action = getattr(host, "register_menu_action", None)
    if callable(register_action):
        register_action(
            "mobile_device",
            action,
            default_shortcut="Alt+D",
            group="工具",
            label="移动设备",
        )
