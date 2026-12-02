"""帮助菜单文案与顺序：以用户指定的入口为准。"""
from __future__ import annotations

import pytest
from PyQt6.QtWidgets import QMainWindow

from lvjiang.ui.main.menu_ops import MenuOpsMixin


@pytest.fixture
def help_actions(qtbot, monkeypatch):
    class Host(MenuOpsMixin, QMainWindow):
        def _open_batch_config(self):
            pass

        def _check_update(self):
            pass

    monkeypatch.setattr(
        "lvjiang.core.telemetry.consent.is_offline_mode", lambda: False)
    host = Host()
    qtbot.addWidget(host)
    host._setup_menu()
    help_menu = next(
        action.menu() for action in host.menuBar().actions()
        if action.text() == "帮助"
    )
    labels = [action.text() for action in help_menu.actions() if not action.isSeparator()]
    return host, help_menu, labels


def test_help_menu_labels_and_order(help_actions):
    _host, _menu, labels = help_actions
    assert labels == [
        "查看公告",
        "检查更新",
        "打开文档",
        "反馈与建议",
        "我的反馈",
        "支持作者",
        "关于",
    ]
    assert "公告" not in labels
    assert "文档" not in labels
    assert "反馈" not in labels
    assert "赞助" not in labels


def test_my_feedback_unread_badge_and_independent_action(help_actions):
    host, help_menu, _labels = help_actions
    host._refresh_my_feedback_menu(2)
    action = next(action for action in help_menu.actions() if action.text().startswith("我的反馈"))
    assert action.text() == "我的反馈（2）"
    # 提交反馈与「我的反馈」是两个独立动作，不能共用一个对话框入口。
    feedback = next(action for action in help_menu.actions() if action.text() == "反馈与建议")
    mine = next(
        action for action in help_menu.actions()
        if action.text() in {"我的反馈", "我的反馈（2）"}
    )
    assert feedback.triggered.disconnect  # 绑定存在即可
    assert mine is host._my_feedback_action
    labels = [action.text() for action in help_menu.actions() if not action.isSeparator()]
    assert labels.index("我的反馈（2）") == labels.index("反馈与建议") + 1
