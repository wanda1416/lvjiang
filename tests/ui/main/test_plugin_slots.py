"""插件扩展点：构建器返回 None 时静默跳过，批量动作行按可见控件显隐。"""
from types import SimpleNamespace

from PyQt6.QtWidgets import QHBoxLayout, QTabWidget, QWidget

from lvjiang.runtime.plugins import get_registry
from lvjiang.ui.batch.batch_tab import BatchTab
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


def test_batch_action_row_hides_until_a_builder_returns_widget(qtbot, monkeypatch):
    row = QWidget()
    qtbot.addWidget(row)
    layout = QHBoxLayout(row)
    layout.addStretch(1)
    row.show()
    batch = SimpleNamespace(
        _host=SimpleNamespace(), _batch_action_row=row, _batch_action_layout=layout,
        _plugin_batch_builders=set())

    registry = _registry(monkeypatch, batch_action_builders=[lambda _host, _tab: None])
    BatchTab._add_plugin_batch_actions(batch)
    assert layout.count() == 1
    assert not row.isVisible()

    registry["batch_action_builders"] = [lambda _host, _tab: QWidget()]
    BatchTab._add_plugin_batch_actions(batch)
    assert layout.count() == 2
    assert row.isVisible()
