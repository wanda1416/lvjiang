"""Android 连接设置里，手势打断重试的次数和间隔跟着复选框显隐，值不丢。"""
from __future__ import annotations

import pytest

from lvjiang.core.input.gesture_cancel import (
    is_gesture_cancelled_code,
    is_gesture_cancelled_reason,
    normalize_retry_interval,
)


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
    count_row, interval_row = dialog._gesture_retry_rows
    box_row, _role = dialog._recovery_form.getWidgetPosition(box)
    assert box_row < count_row < interval_row
    from PyQt6.QtWidgets import QSizePolicy, QStyle

    sample = interval.fontMetrics().horizontalAdvance("step_interval")
    frame = interval.style().pixelMetric(QStyle.PixelMetric.PM_DefaultFrameWidth)
    assert interval.width() == sample * 2 + frame * 2
    assert interval.sizePolicy().horizontalPolicy() == QSizePolicy.Policy.Fixed


def test_gesture_retry_roundtrip_is_not_unsaved(dialog):
    """勾上再取消、改完次数再改回，都回到打开时的值，不算未保存。"""
    box = dialog._gesture_retry_cb
    count = dialog._gesture_retry_count
    enabled_before = dialog._save_btn.isEnabled()
    saved_checked = box.isChecked()
    saved_count = count.value()

    box.setChecked(not saved_checked)
    assert dialog._save_btn.isEnabled()
    box.setChecked(saved_checked)
    assert dialog._save_btn.isEnabled() is enabled_before

    count.setValue(saved_count + 1 if saved_count < 10 else saved_count - 1)
    assert dialog._save_btn.isEnabled()
    count.setValue(saved_count)
    assert dialog._save_btn.isEnabled() is enabled_before

    dialog._adb_fallback_cb.setChecked(not dialog._adb_fallback_cb.isChecked())
    box.setChecked(not saved_checked)
    box.setChecked(saved_checked)
    assert dialog._save_btn.isEnabled()


def test_gesture_cancelled_matches_code_and_reason_separately():
    assert is_gesture_cancelled_code("gesture_cancelled")
    assert not is_gesture_cancelled_code("")
    assert not is_gesture_cancelled_code("other_error")
    assert is_gesture_cancelled_reason(
        "点击 未成功：手势被系统取消（真实触摸、系统弹窗或其他无障碍服务打断）")
    assert not is_gesture_cancelled_reason("点击 未成功：无障碍服务未连接")


def test_retry_interval_accepts_delay_name_or_seconds():
    names = {"step_interval", "click_interval"}
    assert normalize_retry_interval("step_interval", names) == "step_interval"
    assert normalize_retry_interval(" 1.50 ", names) == "1.5"
    assert normalize_retry_interval("no_such_wait", names) is None
    assert normalize_retry_interval("", names) is None
    assert normalize_retry_interval("31", names) is None
