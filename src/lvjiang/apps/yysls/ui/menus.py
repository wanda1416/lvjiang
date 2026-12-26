"""燕云菜单 —— 通过 AppHooks menu_builders 注入通用 MainWindow 的菜单栏。

「燕云」菜单：游戏配置（F5）、调律配置（F6，内含调律验证入口）、属性配置。
附属插件（如 yysls_linger / yysls_story）通过 ``require_plugin_menu`` 追加子项，
需要支持基础配置页快捷键时可调用 :func:`register_menu_shortcut`。
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PyQt6.QtGui import QAction

from ....core.config.menu_shortcuts import ZONE_PLUGIN_MENU, MenuItem
from ....i18n import tr
from ....ui.plugin_menus import add_plugin_menu

_TUNING_RULES_OPENER: Callable[[Any], None] | None = None
_TUNING_RULES_UNAVAILABLE_TIP = "请安装 燕云调律 插件"


def register_tuning_rules_opener(opener: Callable[[Any], None]) -> None:
    """由调律插件注册「调律配置」弹窗打开回调，并立即刷新菜单项启用状态。"""
    global _TUNING_RULES_OPENER
    _TUNING_RULES_OPENER = opener
    _sync_tuning_rules_action()


def unregister_tuning_rules_opener() -> None:
    """注销「调律配置」弹窗打开回调，并将菜单项恢复为置灰提示状态。"""
    global _TUNING_RULES_OPENER
    _TUNING_RULES_OPENER = None
    _sync_tuning_rules_action()


def get_tuning_rules_opener() -> Callable[[Any], None] | None:
    """返回当前已注册的「调律配置」弹窗打开回调；未加载调律插件时返回 None。"""
    return _TUNING_RULES_OPENER


def _sync_tuning_rules_action() -> None:
    """按调律插件是否已注册，同步「调律配置」菜单项的可用状态与悬浮提示。"""
    action = ACTIONS.get("tuning_rules")
    if action is None:
        return
    available = _TUNING_RULES_OPENER is not None
    action.setEnabled(available)
    action.setToolTip("" if available else tr(_TUNING_RULES_UNAVAILABLE_TIP))


def build_menu(host, menubar) -> None:
    """在通用菜单栏上追加「燕云」菜单（host 作为对话框 parent）"""
    menu = add_plugin_menu(menubar, "yysls", tr("燕云"))
    menu.setToolTipsVisible(True)

    def _open_game_config():
        from .game_settings import GameConfigDialog
        dialog = GameConfigDialog(parent=host)
        dialog.exec()

    def _open_tuning_rules():
        opener = _TUNING_RULES_OPENER
        if opener is None:
            return
        opener(host)

    def _open_attr_config():
        from .game_settings import AttrConfigDialog
        dialog = AttrConfigDialog(parent=host)
        dialog.exec()

    entries = [
        ("game_config", tr("游戏配置"), _open_game_config),
        ("tuning_rules", tr("调律配置"), _open_tuning_rules),
        ("attr_config", tr("属性配置"), _open_attr_config),
    ]

    actions: dict[str, QAction] = {}
    for item_id, label, handler in entries:
        action = QAction(label, host)
        action.triggered.connect(handler)
        menu.addAction(action)
        actions[item_id] = action
    _reset_shortcuts()
    ACTIONS.clear()
    ACTIONS.update(actions)
    _sync_tuning_rules_action()
    apply_shortcuts(shortcuts_from_config())

#: 燕云核心菜单项；附属插件可通过 :func:`register_menu_shortcut` 追加到 ``SHORTCUT_ITEMS``。
_BASE_SHORTCUT_ITEMS: tuple[MenuItem, ...] = (
    MenuItem("game_config", ZONE_PLUGIN_MENU, "F5", group="燕云", label="游戏配置"),
    MenuItem("tuning_rules", ZONE_PLUGIN_MENU, "F6", group="燕云", label="调律配置"),
    MenuItem("attr_config", ZONE_PLUGIN_MENU, "", group="燕云", label="属性配置"),
)

#: 插件菜单的键位清单：区间 ``F5–F7``（插件段）与 ``Alt+字母``。
SHORTCUT_ITEMS: list[MenuItem] = list(_BASE_SHORTCUT_ITEMS)

_ITEMS: dict[str, MenuItem] = {entry.item_id: entry for entry in SHORTCUT_ITEMS}
#: 当前窗口的插件菜单动作；由 build_menu 及附属插件填充，供基础配置页保存后即时应用。
ACTIONS: dict[str, QAction] = {}


def _reset_shortcuts() -> None:
    SHORTCUT_ITEMS[:] = list(_BASE_SHORTCUT_ITEMS)
    _ITEMS.clear()
    _ITEMS.update({entry.item_id: entry for entry in SHORTCUT_ITEMS})


def register_menu_shortcut(item: MenuItem, action: QAction) -> None:
    """供挂载到「燕云」菜单的附属插件登记可配置快捷键并立即应用。"""
    if item.item_id not in _ITEMS:
        SHORTCUT_ITEMS.append(item)
    _ITEMS[item.item_id] = item
    ACTIONS[item.item_id] = action
    apply_shortcuts(shortcuts_from_config())

def resolved(item_id: str, overrides: dict[str, str]) -> str:
    spec = _ITEMS[item_id]
    return str((overrides or {}).get(item_id, spec.default) or "").strip()


def shortcuts_from_config() -> dict[str, str]:
    """读插件配置里的键位覆盖（缺省时用默认值，不写盘）。"""
    from ..core.config import get_game_config

    data = get_game_config().get_raw()
    basic = data.get("basic_config") if isinstance(data, dict) else None
    hotkeys = basic.get("hotkeys") if isinstance(basic, dict) else None
    return dict(hotkeys) if isinstance(hotkeys, dict) else {}


def current_shortcuts(overrides: dict[str, str] | None = None) -> dict[str, str]:
    values = shortcuts_from_config() if overrides is None else overrides
    return {entry.item_id: resolved(entry.item_id, values) for entry in SHORTCUT_ITEMS}


def apply_shortcuts(overrides: dict[str, str]) -> None:
    """把键位写到插件菜单动作上（窗口重建后由 build_menu 再次调用）。"""
    from PyQt6.QtGui import QKeySequence

    for item_id, action in ACTIONS.items():
        text = resolved(item_id, overrides)
        action.setShortcut(QKeySequence(text) if text else QKeySequence())
