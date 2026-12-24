"""AlertPanel 单条关闭与一键清除交互测试。"""
from __future__ import annotations

from PyQt6.QtWidgets import QWidget

from lvjiang.core.config import SessionStore
from lvjiang.core.config import interface as interface_mod
from lvjiang.core.config.interface import get_alerts
from lvjiang.ui.execution.alert_panel import AlertPanel


def test_alert_panel_shows_clear_all_for_multiple_alerts_and_clears(qtbot, tmp_path, monkeypatch):
    store = SessionStore(tmp_path / "interface.json")
    monkeypatch.setattr(interface_mod, "get_interface_store", lambda: store)

    parent = QWidget()
    qtbot.addWidget(parent)
    panel = AlertPanel(parent)
    assert not panel.isVisibleTo(parent)

    panel.push_alert("a:1", "第一条警告", "2026-12-24T10:00:00")
    assert panel.isVisibleTo(parent)
    assert not panel._clear_all_btn.isVisibleTo(panel)

    panel.push_alert("a:2", "第二条警告", "2026-12-24T10:01:00")
    assert panel._message_label.text() == "第二条警告"
    assert panel._clear_all_btn.isVisibleTo(panel)
    assert "2" in panel._clear_all_btn.text()

    panel._clear_all_btn.click()
    assert get_alerts() == []
    assert not panel.isVisibleTo(parent)
    assert not panel._clear_all_btn.isVisibleTo(panel)
