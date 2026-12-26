"""袅袅之音插件菜单：把「袅袅之音」注入燕云插件创建的「燕云」菜单。

宿主按插件注册顺序调用 menu_builders；本插件 ``requires = ["yysls"]``
保证执行到这里时「燕云」菜单已存在。
"""
from __future__ import annotations

from PyQt6.QtGui import QAction

from lvjiang.i18n import tr
from lvjiang.ui.plugin_menus import require_plugin_menu


def build_menu(host, menubar) -> None:
    menu = require_plugin_menu(menubar, "yysls")

    def _open_linger() -> None:
        """清单是随手翻看的记录页：首次打开时创建，之后复用同一实例。"""
        from .linger import LingerDialog

        state = (
            host.plugin_state("yysls_linger")
            if callable(getattr(host, "plugin_state", None))
            else None
        )
        dialog = (
            state.get("linger_dialog")
            if state is not None
            else getattr(host, "_linger_dialog", None)
        )
        if dialog is None:
            dialog = LingerDialog(host)
            if state is not None:
                state["linger_dialog"] = dialog
            else:
                host._linger_dialog = dialog
        else:
            dialog.reload()
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    action = QAction(tr("袅袅之音"), host)
    action.triggered.connect(_open_linger)
    menu.addAction(action)
