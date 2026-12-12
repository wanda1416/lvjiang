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

