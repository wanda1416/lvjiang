"""Scrcpy 省流截图（scrcpy_eco）配置、按需建流、降级单帧与空闲断流回归测试。"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from lvjiang.core.android import AndroidStreamCapture, create_capture_backend
from lvjiang.core.android.scrcpy_capture import (
    ON_DEMAND_CONNECT_TIMEOUT,
    ON_DEMAND_IDLE_DISCONNECT_SECONDS,
)
from lvjiang.core.config.models import UserConfig


def test_user_config_accepts_scrcpy_eco_and_keeps_scrcpy_default():
    assert UserConfig().android_capture_method == "scrcpy"
    assert UserConfig(android_capture_method="scrcpy_eco").android_capture_method == "scrcpy_eco"
    assert UserConfig(android_capture_method="screencap").android_capture_method == "screencap"
    assert UserConfig(android_capture_method="unknown").android_capture_method == "scrcpy"


def test_create_capture_backend_scrcpy_eco_starts_in_standby():
    dev = MagicMock()
    cap = create_capture_backend(dev, method="scrcpy_eco")
    assert isinstance(cap, AndroidStreamCapture)
    assert cap.on_demand is True
    assert cap.paused_by_policy.is_set() is True
    assert cap.is_streaming is False
    assert cap.idle_disconnect_seconds == ON_DEMAND_IDLE_DISCONNECT_SECONDS


def test_eco_standby_manual_capture_uses_lossless_without_starting_stream():
    dev = MagicMock()
    cap = AndroidStreamCapture(dev, on_demand=True)
    frame = np.zeros((10, 10, 3), dtype=np.uint8)
    with patch.object(cap, "capture_lossless", return_value=frame) as mock_lossless, \
            patch.object(cap, "start") as mock_start:
        got = cap.capture(timeout=2.0)
    assert got is frame
    mock_lossless.assert_called_once_with(timeout=2.0)
    mock_start.assert_not_called()


def test_eco_first_task_capture_blocking_starts_stream_with_10s_budget():
    dev = MagicMock()
    cap = AndroidStreamCapture(dev, on_demand=True)
    frame = np.ones((8, 8, 3), dtype=np.uint8)

    def _fake_start(*, _expected_epoch=None, timeout=None):
        assert timeout == ON_DEMAND_CONNECT_TIMEOUT
        cap._running = True
        cap._decode_thread = MagicMock(is_alive=lambda: True)
        cap._latest_frame = frame
        cap.paused_by_policy.clear()
        return True

    with patch.object(cap, "start", side_effect=_fake_start) as mock_start:
        got = cap.capture_blocking(timeout=3.0)

    assert got is not None
    assert np.array_equal(got, frame)
    assert cap.paused_by_policy.is_set() is False
    assert cap.is_degraded is False
    mock_start.assert_called_once()


def test_eco_degrades_to_screencap_when_scrcpy_unavailable():
    dev = MagicMock()
    cap = AndroidStreamCapture(dev, on_demand=True)
    fallback_frame = np.full((6, 6, 3), 42, dtype=np.uint8)
    fake_adb_capture = MagicMock()
    fake_adb_capture.start.return_value = True
    fake_adb_capture.capture.return_value = fallback_frame
    fake_adb_capture.capture_blocking.return_value = fallback_frame

    def _fail_start(*, _expected_epoch=None, timeout=None):
        cap._last_error = "5 秒内未收到首帧"
        return False

    with patch.object(cap, "start", side_effect=_fail_start), \
            patch("lvjiang.core.android.adb_capture.AdbCapture", return_value=fake_adb_capture):
        got = cap.capture_blocking(timeout=3.0)

    assert got is fallback_frame
    assert cap.is_degraded is True
    assert "首帧" in cap.degraded_reason


def test_eco_enter_standby_stops_stream_without_stream_lost_fault():
    dev = MagicMock()
    cap = AndroidStreamCapture(dev, on_demand=True)
    lost_events: list[tuple[str, str]] = []
    cap.set_on_stream_lost(lambda kind, detail: lost_events.append((kind, detail)))
    cap._running = True
    cap._decode_thread = MagicMock(is_alive=lambda: True)
    cap._latest_frame = np.zeros((4, 4, 3), dtype=np.uint8)
    cap.paused_by_policy.clear()

    with patch.object(cap, "stop", wraps=cap.stop) as mock_stop:
        cap.enter_standby()

    mock_stop.assert_called_once()
    assert cap.paused_by_policy.is_set() is True
    assert cap._latest_frame is None
    assert lost_events == []


@pytest.mark.parametrize("method", ["scrcpy", "scrcpy_eco", "screencap"])
def test_target_connection_details_shows_all_three_android_capture_modes(method: str):
    from lvjiang.ui.main.window_ops import WindowOpsMixin

    target = MagicMock()
    target.kind = "adb"
    target.input_ctrl = MagicMock(kind="adb")
    target.agent = None
    target.capture_method = method

    text = WindowOpsMixin._target_connection_details(target)
    expected = {
        "scrcpy": "流式截图",
        "scrcpy_eco": "省流截图",
        "screencap": "单帧截图",
    }[method]
    assert expected in text
