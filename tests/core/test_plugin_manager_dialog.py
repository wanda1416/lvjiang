"""插件管理对话框的关闭确认。"""
from __future__ import annotations

from PyQt6.QtWidgets import QApplication, QMessageBox


def test_plugin_manager_close_asks_once_for_unsaved_changes(monkeypatch) -> None:
    """关闭按钮会先走 closeEvent，Qt 再调用 reject()。同一份未保存修改只确认一次。"""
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
