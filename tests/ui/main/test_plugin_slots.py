"""插件扩展点：构建器返回 None 时静默跳过并支持去重。"""
from types import SimpleNamespace

from PyQt6.QtWidgets import QTabWidget, QWidget

from lvjiang.runtime.plugins import get_registry
from lvjiang.ui.main.window import MainWindow


def _registry(monkeypatch, **entries):
    registry = dict(entries)
    monkeypatch.setattr("lvjiang.runtime.plugins._GLOBAL_REGISTRY", registry)
    assert get_registry() is registry
    return registry


def test_plugin_tab_builder_none_skips_and_deduplicates(qtbot, monkeypatch):
    tabs = QTabWidget()
    qtbot.addWidget(tabs)
    calls = []

    def silent(_host):
        calls.append("silent")
        return None

    def page(_host):
        calls.append("page")
        return QWidget()

    _registry(monkeypatch, right_tab_builders=[("静默", silent), ("页", page)])
    host = SimpleNamespace()
    MainWindow._add_plugin_tabs(host, tabs, "right_tab_builders")
    assert tabs.count() == 1
    # 再次消费（授权变化后的 refresh）只重试未成功的构建器，已挂载的不重复添加。
    MainWindow._add_plugin_tabs(host, tabs, "right_tab_builders")
    assert tabs.count() == 1
    assert calls == ["silent", "page", "silent"]


def test_plugin_tabs_respect_order_and_assign_ui_page_key(qtbot, monkeypatch):
    from lvjiang.runtime.plugins import (
        LoadedPlugin,
        PluginHost,
        PluginUIContext,
        TabContribution,
    )
    from lvjiang.runtime.plugins.registrar import PluginContributionBuffer
    from tests.fake_plugin import use_plugin_host

    host_obj = PluginHost()
    use_plugin_host(monkeypatch, host_obj)

    buf = PluginContributionBuffer(plugin_id="ordered_app")
    ui = PluginUIContext("ordered_app", buf)
    ui.add_right_tab(
        TabContribution(id="ordered.second", label="第二", builder=lambda _h: QWidget(), order=200)
    )
    ui.add_right_tab(
        TabContribution(id="ordered.first", label="第一", builder=lambda _h: QWidget(), order=10)
    )
    host_obj.commit_buffer(
        buf,
        LoadedPlugin(id="ordered_app", name="Ordered", version="1.0.0", source="test", api_version=2),
    )

    tabs = QTabWidget()
    qtbot.addWidget(tabs)
    MainWindow._add_plugin_tabs(SimpleNamespace(), tabs, "right_tab_builders")

    assert tabs.count() == 2
    assert tabs.tabText(0) == "第一"
    assert tabs.tabText(1) == "第二"
    assert tabs.widget(0).ui_page_key == "ordered.first"
    assert tabs.widget(1).ui_page_key == "ordered.second"

