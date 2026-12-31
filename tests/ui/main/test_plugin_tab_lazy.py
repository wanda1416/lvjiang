"""插件页签懒构建：占位页在首次切换时才导入插件 UI 并替换为真实内容。"""
from __future__ import annotations

from types import SimpleNamespace

from PyQt6.QtCore import QObject
from PyQt6.QtWidgets import QLabel, QMainWindow, QTabWidget, QWidget

from lvjiang.runtime.plugins.contracts import TabContribution
from lvjiang.ui.main import window as window_module
from lvjiang.ui.main.window import MainWindow


class _Host(QObject):
    """只借 MainWindow 的页签装配方法，避免构造整个主窗口。"""

    _add_plugin_tabs = MainWindow._add_plugin_tabs
    _deferred_page_placeholder = MainWindow._deferred_page_placeholder
    _materialize_plugin_tab_at = MainWindow._materialize_plugin_tab_at
    _materialize_plugin_tab = MainWindow._materialize_plugin_tab


def _fake_plugin_host(tabs, failures):
    return SimpleNamespace(
        left_tabs=lambda: (),
        right_tabs=lambda: tabs,
        record_failure=lambda *args: failures.append(args),
    )


def _page() -> QTabWidget:
    tabs = QTabWidget()
    tabs.addTab(QWidget(), "宿主页")
    return tabs


def test_plugin_tab_builds_only_on_first_activation(qtbot, monkeypatch) -> None:
    """启动只放占位页；切到该页签才构建，来回切换不得重复构建。"""
    built: list[QObject] = []

    def build(host):
        built.append(host)
        widget = QWidget()
        widget.setObjectName("realPage")
        return widget

    contribution = TabContribution(
        id="demo.page", label="演示", builder=build, plugin_id="demo")
    monkeypatch.setattr(
        window_module, "get_plugin_host",
        lambda: _fake_plugin_host((contribution,), []))

    host = _Host()
    tabs = _page()
    qtbot.addWidget(tabs)

    host._add_plugin_tabs(tabs, "right_tab_builders")
    assert built == []
    assert tabs.count() == 2
    placeholder = tabs.widget(1)
    assert isinstance(placeholder, QLabel)
    assert getattr(placeholder, "ui_page_key", "") == "demo.page"

    tabs.setCurrentIndex(1)
    assert len(built) == 1
    assert tabs.count() == 2
    assert tabs.widget(1).objectName() == "realPage"
    assert tabs.tabText(1) == "演示"

    tabs.setCurrentIndex(0)
    tabs.setCurrentIndex(1)
    assert len(built) == 1


def test_plugin_tab_failure_removes_placeholder(qtbot, monkeypatch) -> None:
    """构建失败只撤掉该页签并登记失败，不影响其他页签。"""
    failures: list[tuple] = []

    def build(_host):
        raise RuntimeError("boom")

    contribution = TabContribution(
        id="demo.bad", label="坏页", builder=build, plugin_id="demo")
    monkeypatch.setattr(
        window_module, "get_plugin_host",
        lambda: _fake_plugin_host((contribution,), failures))

    host = _Host()
    tabs = _page()
    qtbot.addWidget(tabs)

    host._add_plugin_tabs(tabs, "right_tab_builders")
    tabs.setCurrentIndex(1)

    assert tabs.count() == 1
    assert failures and failures[0][0] == "demo"


def test_builtin_deferred_placeholders_keep_stable_page_key(
    qtbot, monkeypatch, tmp_path,
) -> None:
    """内置懒加载占位页保留稳定 key，恢复右区页签按 key 命中而非索引。"""
    from lvjiang.ui.main.ui_state import UiStateMixin, _tab_page_key

    class _RightTabsHost(QMainWindow):
        _build_right_tabs = MainWindow._build_right_tabs
        _restore_ui_state = UiStateMixin._restore_ui_state
        _deferred_page_placeholder = MainWindow._deferred_page_placeholder
        _PAGE_KEY_BATCH = MainWindow._PAGE_KEY_BATCH
        _PAGE_KEY_PROFILE = MainWindow._PAGE_KEY_PROFILE
        _PAGE_KEY_USER_INFO = MainWindow._PAGE_KEY_USER_INFO

        def _add_plugin_tabs(self, _tabs, _key):
            pass

        def _maybe_build_profile_tabs(self, _index):
            pass

        def _save_tab_indices(self):
            pass

        def _clear_log(self):
            pass

        def _redraw_log_events(self, *_args):
            pass

        def _on_log_level_changed(self, *_args):
            pass

        def register_cleanup(self, _callback):
            pass

    class _Engine:
        def isRunning(self):
            return True

        def start(self):
            pass

    monkeypatch.setattr(
        "lvjiang.ui.profile.engine.get_or_create_engine",
        lambda _users: _Engine(),
    )
    monkeypatch.setattr(
        "lvjiang.core.profile.triggers.get_or_create_script_runner",
        lambda _users_dir: SimpleNamespace(),
    )

    host = _RightTabsHost()
    qtbot.addWidget(host)
    host._log_buffer = []
    host._log_min_level = 20
    host.tabs = QTabWidget()
    host._user_manager = SimpleNamespace(users_dir=tmp_path)
    host._left_tabs = QTabWidget()
    host._left_tabs.addTab(QWidget(), "日常")
    host._main_splitter = SimpleNamespace(setSizes=lambda _sizes: None)
    host._connection_splitter = SimpleNamespace(setSizes=lambda _sizes: None)
    host._build_right_tabs()

    assert _tab_page_key(host._profile_placeholder) == MainWindow._PAGE_KEY_PROFILE
    assert _tab_page_key(host._user_info_placeholder) == MainWindow._PAGE_KEY_USER_INFO

    monkeypatch.setattr(
        "lvjiang.core.config.load_ui_page_state",
        lambda _key: {
            "right_tab_key": MainWindow._PAGE_KEY_PROFILE,
            "right_tab_index": 0,
        },
    )
    host._restore_ui_state()
    assert host.tabs.currentWidget() is host._profile_placeholder
