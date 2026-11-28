"""Android 连接设置里，手势打断重试的次数和间隔跟着复选框显隐，值不丢。"""
from __future__ import annotations

import pytest

from lvjiang.core.input.gesture_cancel import normalize_retry_interval


@pytest.fixture
def dialog(qtbot):
    from lvjiang.ui.settings.dialog import SettingsDialog

    widget = SettingsDialog(None)
    qtbot.addWidget(widget, before_close_func=lambda w: setattr(w, "_bypass_close_guard", True))
    return widget


def test_gesture_retry_fields_hide_without_dropping_values(dialog):
    box = dialog._gesture_retry_cb
    count = dialog._gesture_retry_count
    interval = dialog._gesture_retry_interval

    assert box.text() == "允许手势被打断后重试"
    box.setChecked(False)
    assert count.isHidden() and interval.isHidden()

    box.setChecked(True)
    assert not count.isHidden() and not interval.isHidden()
    count.setValue(7)
    interval.setText("1.5")
    box.setChecked(False)
    assert count.isHidden() and interval.isHidden()
    assert count.value() == 7
    assert interval.text() == "1.5"

    box.setChecked(True)
    assert count.value() == 7
    assert interval.text() == "1.5"


def test_retry_interval_accepts_delay_name_or_seconds():
    names = {"step_interval", "click_interval"}
    assert normalize_retry_interval("step_interval", names) == "step_interval"
    assert normalize_retry_interval(" 1.50 ", names) == "1.5"
    assert normalize_retry_interval("no_such_wait", names) is None
    assert normalize_retry_interval("", names) is None
    assert normalize_retry_interval("31", names) is None
