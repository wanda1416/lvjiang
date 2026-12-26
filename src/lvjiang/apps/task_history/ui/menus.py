"""任务历史插件菜单挂载（挂入宿主「工具」菜单、注册快捷键与跨插件打开器）。"""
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
    """在宿主「工具」菜单中追加「任务历史」入口，并登记快捷键 ``Alt+H`` 与打开器。"""
    def _open_task_history(task_run_id: str = "") -> bool:
        from .dialog import DailyHistoryDialog

        show_tool = getattr(host, "_show_modeless_tool", None)
        if callable(show_tool):
            dialog = show_tool("task_history", lambda: DailyHistoryDialog(host))
        else:
            dialog = DailyHistoryDialog(host)
            dialog.show()
        if dialog is None:
            return False
        locate = getattr(dialog, "focus_task_run", None)
        if not task_run_id or not callable(locate):
            return False
        return bool(locate(task_run_id))

    register_opener = getattr(host, "register_task_history_opener", None)
    if callable(register_opener):
        register_opener(_open_task_history)

    tools_menu = _find_tools_menu(menubar)
    if tools_menu is None:
        return

    action = QAction(tr("任务历史"), host)
    action.triggered.connect(lambda: _open_task_history())
    tools_menu.addAction(action)

    register_action = getattr(host, "register_menu_action", None)
    if callable(register_action):
        register_action(
            "task_history",
            action,
            default_shortcut="Alt+H",
            group="工具",
            label="任务历史",
        )
