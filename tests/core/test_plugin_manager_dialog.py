"""插件管理对话框的关闭确认与窗口尺寸持久化。"""
from __future__ import annotations

from pathlib import Path

import pytest
from PyQt6.QtWidgets import QApplication, QMessageBox


@pytest.fixture
def _isolated_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    from lvjiang.core.config.interface import reset_interface_store
    from lvjiang.core.config.session import reset_session_store

    monkeypatch.setenv("LVJIANG_ROOT", str(tmp_path))
    reset_session_store()
    reset_interface_store()
    yield tmp_path
    reset_session_store()
    reset_interface_store()


def test_plugin_manager_close_asks_once_for_unsaved_changes(
    monkeypatch: pytest.MonkeyPatch, _isolated_root: Path
) -> None:
    """关闭按钮会先走 closeEvent，Qt 再调用 reject()。同一份未保存修改只确认一次。"""
    del _isolated_root
    app = QApplication.instance() or QApplication([])
    assert app is not None

    from lvjiang.ui import plugins_dialog as dlg_mod

    dlg = dlg_mod.PluginManagerDialog()
    dlg._draft_checked = set(dlg._saved_checked) ^ {("__unsaved_probe__", "managed")}
    calls: list[QMessageBox.StandardButton] = []

    def _answer(box: QMessageBox) -> QMessageBox.StandardButton:
        del box
        calls.append(QMessageBox.StandardButton.Discard)
        return QMessageBox.StandardButton.Discard

    monkeypatch.setattr(dlg_mod, "exec_styled_message_box", _answer)
    dlg._close_btn.click()
    assert calls == [QMessageBox.StandardButton.Discard]
    assert not dlg.isVisible()


def test_plugin_manager_persists_and_restores_window_size(_isolated_root: Path) -> None:
    """关闭插件管理对话框时把尺寸写入 ui_state.plugin_manager，下次打开自动恢复。"""
    del _isolated_root
    app = QApplication.instance() or QApplication([])
    assert app is not None

    from lvjiang.core.config import load_ui_page_state
    from lvjiang.ui import plugins_dialog as dlg_mod

    dlg = dlg_mod.PluginManagerDialog()
    dlg.resize(980, 620)
    dlg._close_btn.click()

    state = load_ui_page_state("plugin_manager")
    assert state.get("window_size") == [980, 620]

    reopened = dlg_mod.PluginManagerDialog()
    available = reopened.screen().availableGeometry() if reopened.screen() is not None else None
    expected_w = 980 if available is None or available.width() <= 0 else max(780, min(980, available.width()))
    expected_h = 620 if available is None or available.height() <= 0 else max(480, min(620, available.height()))
    assert (reopened.width(), reopened.height()) == (expected_w, expected_h)


def test_plugin_manager_ignores_invalid_persisted_size(_isolated_root: Path) -> None:
    """ui_state.plugin_manager.window_size 非法时回退默认尺寸，不报错。"""
    del _isolated_root
    app = QApplication.instance() or QApplication([])
    assert app is not None

    from lvjiang.core.config import update_ui_page_state
    from lvjiang.ui import plugins_dialog as dlg_mod

    update_ui_page_state("plugin_manager", {"window_size": ["bad", -1]})
    dlg = dlg_mod.PluginManagerDialog()
    assert dlg.width() >= 780
    assert dlg.height() >= 480
