"""内置插件 script_editor 与 mobile_device 的发现、能力门禁、菜单与快捷键回归。"""
from __future__ import annotations

import pytest
from PyQt6.QtWidgets import QMainWindow

from lvjiang.runtime.plugins import (
    DEFAULT_HOST_CAPABILITY_VERSIONS,
    PluginHost,
    builtin_app_ids,
    check_manifest_compatibility,
    discover_manifest,
    load_core_plugins,
    load_ui_plugins,
    plan_plugins,
)
from lvjiang.ui.main.menu_ops import MenuOpsMixin
from lvjiang.ui.menu_shortcuts import (
    all_menu_items,
    apply_shortcuts,
    clear_plugin_menu_items,
)


@pytest.mark.parametrize("plugin_id", ["script_editor", "mobile_device"])
def test_builtin_discovery_and_manifest_capabilities(plugin_id: str) -> None:
    assert plugin_id in builtin_app_ids()
    manifest = discover_manifest(plugin_id)
    assert manifest is not None
    assert manifest.id == plugin_id
    assert manifest.min_host_version == "0.16.3"
    assert dict(manifest.required_capabilities) == {
        "tools_menu": 1,
        "menu_shortcuts": 1,
    }

    # 0.16.2 宿主或缺少 menu_shortcuts 能力时必须拦截
    assert check_manifest_compatibility(
        manifest,
        host_version="0.16.2",
        host_capabilities=DEFAULT_HOST_CAPABILITY_VERSIONS,
    )
    caps_without_shortcuts = {
        k: v for k, v in DEFAULT_HOST_CAPABILITY_VERSIONS.items() if k != "menu_shortcuts"
    }
    assert check_manifest_compatibility(
        manifest,
        host_version="0.16.3",
        host_capabilities=caps_without_shortcuts,
    )
    assert (
        check_manifest_compatibility(
            manifest,
            host_version="0.16.3",
            host_capabilities=DEFAULT_HOST_CAPABILITY_VERSIONS,
        )
        is None
    )


class _MenuHost(QMainWindow, MenuOpsMixin):
    def __init__(self) -> None:
        super().__init__()
        self._menu_actions = {}


def test_menu_builders_register_tools_actions_and_shortcuts(qtbot) -> None:
    clear_plugin_menu_items()
    host_container = PluginHost()
    plan = plan_plugins(
        ["script_editor", "mobile_device"],
        explicit_specs=["script_editor", "mobile_device"],
        host=host_container,
        environment="desktop",
    )
    assert [item.id for item in plan.items] == ["script_editor", "mobile_device"]
    load_core_plugins(plan, host=host_container)
    load_ui_plugins(plan, host=host_container)

    window = _MenuHost()
    qtbot.addWidget(window)
    menubar = window.menuBar()
    assert menubar is not None
    tools_menu = menubar.addMenu("工具")
    assert tools_menu is not None and tools_menu.menuAction() is not None
    tools_menu.menuAction().setData("tools")

    try:
        for builder in host_container.menu_builders():
            builder(window, menubar)

        apply_shortcuts(window._menu_actions, {})
        action_texts = [a.text() for a in tools_menu.actions()]
        assert "脚本编辑" in action_texts
        assert "移动设备" in action_texts
        assert window._menu_actions["script_editor"].shortcut().toString() == "Alt+S"
        assert window._menu_actions["mobile_device"].shortcut().toString() == "Alt+D"
        registered_ids = {entry.item_id for entry in all_menu_items()}
        assert {"script_editor", "mobile_device"}.issubset(registered_ids)
    finally:
        clear_plugin_menu_items()
        window.close()
