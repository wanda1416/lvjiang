"""设备端代理通道（core/android/agent.py）PC 侧测试

没有真机：起一个本地 TCP 假服务端按同一线协议应答，替代 `adb forward` 之后的那一段；
AdbDevice 换成记录 forward/remove_forward 调用的桩。覆盖：
- 帧编解码（长度前缀 / JSON 头 / 二进制负载）
- 握手：协议版本校验、连不上/假连接（连上即关）→ connect() 返回 False 且撤 forward
- AgentCapture：RGBA → BGR、PNG 解码、节流 retryable 重试、尺寸缓存
- AgentInput：tap / swipe / hold_move / key 分派与参数换算，设备端失败向工作流传播
- 传输断开后重建连接，响应不明的输入不自动重放
- 工厂：有代理用 AgentInput/AgentCapture，无代理退回 Adb*
"""
from __future__ import annotations

import json
import socket
import socketserver
import struct
import threading

import numpy as np
import pytest

from lvjiang.core.android import agent as agent_mod
from lvjiang.core.android.agent import (
    PROTOCOL_VERSION,
    AgentCapture,
    AgentClient,
    AgentInput,
    AgentOpError,
    AgentTransportError,
    decode_frame,
    encode_request,
    read_response,
)
from lvjiang.core.android.device import AdbDevice
from lvjiang.core.config import InputSimConfig

_FRAME = struct.Struct(">I")


# ─── 假服务端 ──────────────────────────────────────────────

class _FakeAgent:
    """按线协议应答的本地 TCP 服务；handler(req: dict) -> (header: dict, payload: bytes)"""

    def __init__(self, handler):
        self.handler = handler
        self.requests: list[dict] = []
        self.connections = 0
        outer = self

        class H(socketserver.BaseRequestHandler):
            def handle(self):
                outer.connections += 1
                sock = self.request
                while True:
                    raw = _recv(sock, _FRAME.size)
                    if raw is None:
                        return
                    (n,) = _FRAME.unpack(raw)
                    body = _recv(sock, n)
                    if body is None:
                        return
                    req = json.loads(body.decode("utf-8"))
                    outer.requests.append(req)
                    result = outer.handler(req)
                    if result == "close":
                        return
                    header, payload = result
                    header = dict(header)
                    if payload:
                        header["bin"] = len(payload)
                    hb = json.dumps(header).encode("utf-8")
                    sock.sendall(_FRAME.pack(len(hb)) + hb + (payload or b""))

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self.server = Server(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def _recv(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


def _status(**over):
    base = {"ok": True, "protocol": PROTOCOL_VERSION, "app": "0.5.0", "sdk": 34,
            "a11y": True, "shizuku": False, "shizuku_granted": False}
    base.update(over)
    return base


class _FakeDevice(AdbDevice):
    """只记录 forward 调用的 AdbDevice 桩"""

    def __init__(self):
        super().__init__(serial="test-device", adb_path="test-adb")
        self.recovery.retry_interval = 0
        self.forwards: list[tuple[str, str]] = []
        self.removed: list[str] = []

    def forward(self, local, remote):
        self.forwards.append((local, remote))
        return True

    def remove_forward(self, local):
        self.removed.append(local)

    def get_resolution(self):
        return (1080, 1920)

    def wait_retry_interval(self):
        pass


@pytest.fixture
def fake(monkeypatch):
    """起假服务端；把客户端的端口选择钉到它的端口；返回 (server, device) 工厂"""
    servers: list[_FakeAgent] = []

    def make(handler):
        srv = _FakeAgent(handler)
        servers.append(srv)
        monkeypatch.setattr(agent_mod, "_PORT_RANGE", (srv.port, srv.port))
        return srv, _FakeDevice()

    yield make
    for s in servers:
        s.close()


def _ok_handler(extra=None):
    def handler(req):
        if req["op"] in ("ping", "status"):
            return _status(), b""
        if extra is not None:
            return extra(req)
        return {"ok": True, "via": "a11y"}, b""
    return handler


# ─── 线协议 ────────────────────────────────────────────────

def test_encode_and_read_roundtrip():
    raw = encode_request("tap", x=1, y=2)
    (n,) = _FRAME.unpack(raw[:4])
    assert json.loads(raw[4:]) == {"op": "tap", "x": 1, "y": 2} and n == len(raw) - 4

    a, b = socket.socketpair()
    try:
        header = json.dumps({"ok": True, "bin": 3}).encode()
        a.sendall(_FRAME.pack(len(header)) + header + b"xyz")
        got, payload = read_response(b)
        assert got["ok"] is True and payload == b"xyz"
        header = json.dumps({"ok": False, "error": "e"}).encode()
        a.sendall(_FRAME.pack(len(header)) + header)
        got, payload = read_response(b)
        assert got["error"] == "e" and payload == b""
        a.close()
        with pytest.raises(AgentTransportError):
            read_response(b)
    finally:
        b.close()


# ─── 握手 ──────────────────────────────────────────────────

def test_connect_handshake_and_close(fake):
    srv, dev = fake(_ok_handler())
    client = AgentClient(dev)
    assert client.connect() is True
    assert client.connected and client.a11y_ready and not client.shell_ready
    assert dev.forwards == [(f"tcp:{srv.port}", "localabstract:lvjiang-agent")]
    assert "无障碍" in client.describe()
    client.close()
    assert not client.connected and dev.removed == [f"tcp:{srv.port}"]


def test_connect_keeps_handshake_and_business_validation_atomic(monkeypatch):
    """connect 必须在同一把锁内完成握手和业务校验。"""

    class _TrackingLock:
        def __init__(self):
            self._lock = threading.RLock()
            self.depth = 0

        def __enter__(self):
            self._lock.acquire()
            self.depth += 1
            return self

        def __exit__(self, *_exc):
            self.depth -= 1
            self._lock.release()

    client = AgentClient(_FakeDevice())
    lock = _TrackingLock()
    client._lock = lock

    def diagnostic(_timeout):
        assert lock.depth == 1
        client._status = _status()
        return True

    monkeypatch.setattr(client, "connect_diagnostic", diagnostic)

    assert client.connect() is True


def test_connect_rejects_protocol_mismatch(fake):
    srv, dev = fake(lambda req: (_status(protocol=PROTOCOL_VERSION + 1), b""))
    client = AgentClient(dev)
    assert client.connect() is False
    assert not client.connected and dev.removed  # forward 已撤


def test_diagnostic_connect_keeps_protocol_mismatch_status(fake):
    """体检必须拿到不兼容协议的原始状态，不能先被严格连接清空。"""
    expected = PROTOCOL_VERSION + 1
    _, dev = fake(lambda req: (_status(protocol=expected), b""))
    client = AgentClient(dev)

    assert client.connect_diagnostic() is True
    assert client.status["protocol"] == expected
    assert client.connected
    client.close()


def test_connect_rejects_agent_without_usable_input_channel(fake):
    """App 在线不等于手势可用：无障碍和 Shizuku 都不可用时必须回退 ADB。"""
    _, dev = fake(lambda req: (_status(a11y=False, shizuku_granted=False), b""))
    client = AgentClient(dev)
    assert client.connect() is False
    assert not client.connected and dev.removed


def test_diagnostic_connect_keeps_unavailable_channel_status(fake):
    """无输入通道正是体检要解释的状态，握手成功后仍应返回。"""
    _, dev = fake(
        lambda req: (_status(a11y=False, shizuku_granted=False), b""))
    client = AgentClient(dev)

    assert client.connect_diagnostic() is True
    assert client.status["a11y"] is False
    assert client.status["shizuku_granted"] is False
    client.close()


def test_connect_fake_connection_closed_immediately(fake):
    """adb forward 到不存在的目标：连上即关 → 握手读到 EOF → False"""
    srv, dev = fake(lambda req: "close")
    client = AgentClient(dev)
    assert client.connect() is False
    assert dev.removed


def test_connect_refused(monkeypatch):
    dev = _FakeDevice()
    # 挑一个没人听的端口
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    monkeypatch.setattr(agent_mod, "_PORT_RANGE", (port, port))
    assert AgentClient(dev).connect() is False
    assert dev.removed == [f"tcp:{port}"]


def test_forward_failure(monkeypatch):
    dev = _FakeDevice()
    dev.forward = lambda local, remote: False
    assert AgentClient(dev).connect() is False


# ─── call 语义 ─────────────────────────────────────────────

def test_call_raises_op_error_with_retryable(fake):
    def handler(req):
        if req["op"] == "ping":
            return _status(), b""
        return {"ok": False, "error": "节流", "retryable": True}, b""
    _, dev = fake(handler)
    client = AgentClient(dev)
    assert client.connect()
    with pytest.raises(AgentOpError) as ei:
        client.call("screenshot")
    assert ei.value.retryable and "节流" in str(ei.value)
    client.close()


def test_call_reconnects_but_does_not_replay_input_after_response_is_lost(fake):
    state = {"drops": 1}

    def handler(req):
        if req["op"] == "ping":
            return _status(), b""
        if state["drops"] > 0:
            state["drops"] -= 1
            return "close"
        return {"ok": True, "echo": req["op"]}, b""
    srv, dev = fake(handler)
    client = AgentClient(dev)
    assert client.connect()
    try:
        with pytest.raises(AgentTransportError) as raised:
            client.call("tap", x=1, y=1)
        assert raised.value.request_sent
        assert sum(req['op'] == 'tap' for req in srv.requests) == 1
        assert srv.connections == 2 and client.connected
    finally:
        client.close()


# ─── 截图 ──────────────────────────────────────────────────

def _rgba_frame(w=4, h=2):
    rgba = np.zeros((h, w, 4), dtype=np.uint8)
    rgba[..., 0] = 10   # R
    rgba[..., 1] = 20   # G
    rgba[..., 2] = 30   # B
    rgba[..., 3] = 255
    return rgba


def test_decode_frame_rgba_and_png():
    import cv2

    rgba = _rgba_frame()
    img = decode_frame({"fmt": "rgba", "w": 4, "h": 2}, rgba.tobytes())
    assert img.shape == (2, 4, 3) and tuple(img[0, 0]) == (30, 20, 10)  # BGR
    assert decode_frame({"fmt": "rgba", "w": 4, "h": 2}, b"short") is None

    ok, buf = cv2.imencode(".png", img)
    assert ok
    back = decode_frame({"fmt": "png"}, buf.tobytes())
    assert back.shape == (2, 4, 3) and tuple(back[1, 3]) == (30, 20, 10)
    assert decode_frame({"fmt": "png"}, b"not png") is None
    assert decode_frame({"fmt": "jpeg"}, b"") is None


def test_agent_capture_retries_throttle_then_succeeds(fake, monkeypatch):
    monkeypatch.setattr(agent_mod.time, "sleep", lambda *_: None)
    state = {"fail": 2}
    rgba = _rgba_frame(6, 3)

    def shot(req):
        assert req["op"] == "screenshot" and req["via"] == "auto"
        if state["fail"] > 0:
            state["fail"] -= 1
            return {"ok": False, "error": "节流", "retryable": True}, b""
        return {"ok": True, "fmt": "rgba", "w": 6, "h": 3, "via": "a11y"}, rgba.tobytes()
    srv, dev = fake(_ok_handler(shot))
    client = AgentClient(dev)
    assert client.connect()
    cap = AgentCapture(client)
    assert cap.start() is True
    assert cap.get_capture_size() == (6, 3)
    assert sum(1 for r in srv.requests if r["op"] == "screenshot") == 3
    cap.stop()
    assert client.connected  # stop 不关客户端
    client.close()


def test_agent_capture_gives_up_on_non_retryable(fake, monkeypatch):
    monkeypatch.setattr(agent_mod.time, "sleep", lambda *_: None)
    srv, dev = fake(_ok_handler(lambda req: ({"ok": False, "error": "无障碍服务未连接"}, b"")))
    client = AgentClient(dev)
    assert client.connect()
    cap = AgentCapture(client)
    assert cap.capture() is None
    assert sum(1 for r in srv.requests if r["op"] == "screenshot") == 1
    # 没截成功时尺寸退回设备分辨率
    assert cap.get_capture_size() == (1080, 1920)
    client.close()


# ─── 输入 ──────────────────────────────────────────────────

def _cfg():
    return InputSimConfig(mouse_move_duration=(0.2, 0.2), click_random_offset=0,
                          before_click_wait=(0, 0), after_click_wait=(0, 0))


def _ops(srv):
    return [r for r in srv.requests if r["op"] not in ("ping", "status")]


def test_execution_lease_is_optional_for_legacy_apk(fake):
    srv, dev = fake(_ok_handler())
    client = AgentClient(dev)
    assert client.connect()
    inp = AgentInput(client, _cfg())
    inp.begin_execution()
    inp.end_execution()
    assert _ops(srv) == []
    client.close()


def test_execution_lease_releases_connection_after_end_failure(fake):
    def handler(req):
        if req["op"] == "ping":
            return _status(offline_protocol=4), b""
        if req["op"] == "control_end":
            return {"ok": False, "error": "lease release failed"}, b""
        return {"ok": True}, b""

    srv, dev = fake(handler)
    client = AgentClient(dev)
    assert client.connect()
    inp = AgentInput(client, _cfg())
    inp.begin_execution()
    assert client._owns_execution
    inp.end_execution()
    assert not client._owns_execution and not client.connected
    assert [item["op"] for item in _ops(srv)] == ["control_begin", "control_end"]


def test_agent_input_dispatch(fake, monkeypatch):
    monkeypatch.setattr(agent_mod.time, "sleep", lambda *_: None)
    srv, dev = fake(_ok_handler())
    client = AgentClient(dev)
    assert client.connect()
    inp = AgentInput(client, _cfg())
    assert inp.background_mode is True and inp.target_hwnd is None

    inp.click_screen(10, 20, "btn")
    inp.click_screen(10, 20, "btn", hold=1.4)
    inp.drag_screen(1, 2, 3, 4)                       # 无 hold → swipe 200ms
    inp.drag_screen(1, 2, 3, 4, hold=0.5)             # hold → hold_move 200+500
    inp.drag_screen(1, 2, 3, 4, duration=1.0)         # 固定时长
    inp.scroll_screen(50, 60, "up", 2)                # 200px 向上
    for key in ("ESC", "HOME", "ENTER"):
        inp.key_down(key)
        inp.key_up(key)
    inp.move_screen(1, 1)                             # 无请求
    with pytest.raises(ValueError):
        inp.key_down("NOSUCHKEY")

    assert _ops(srv) == [
        {"op": "tap", "x": 10, "y": 20},
        {"op": "long_press", "x": 10, "y": 20, "duration_ms": 1400},
        {"op": "swipe", "x1": 1, "y1": 2, "x2": 3, "y2": 4, "duration_ms": 200},
        {"op": "hold_move", "x1": 1, "y1": 2, "x2": 3, "y2": 4, "move_ms": 200, "hold_ms": 500},
        {"op": "swipe", "x1": 1, "y1": 2, "x2": 3, "y2": 4, "duration_ms": 1000},
        {"op": "swipe", "x1": 50, "y1": 60, "x2": 50, "y2": -140, "duration_ms": 100},
        {"op": "key", "name": "BACK"},
        {"op": "key", "name": "HOME"},
        {"op": "key", "keycode": 66},
    ]
    client.close()


def test_agent_input_long_gestures_extend_rpc_timeout(fake, monkeypatch):
    """长按/推住的 RPC 超时必须撑过手势本身，否则超时重连会把手势重放一遍。"""
    monkeypatch.setattr(agent_mod.time, "sleep", lambda *_: None)
    srv, dev = fake(_ok_handler())
    client = AgentClient(dev)
    assert client.connect()
    timeouts: list[float | None] = []
    real_call = client.call

    def spy(op, timeout=None, **params):
        timeouts.append(timeout)
        return real_call(op, timeout=timeout, **params)

    monkeypatch.setattr(client, "call", spy)
    inp = AgentInput(client, _cfg())

    inp.click_screen(10, 20, "btn")                    # tap：默认超时
    inp.click_screen(10, 20, "btn", hold=1.4)          # 短手势：不低于默认超时
    inp.click_screen(10, 20, "btn", hold=20)           # 长按 20s
    inp.drag_screen(1, 2, 3, 4, duration=1.0, hold=30)  # 推住 31s

    assert timeouts == [None, 15.0, 25.0, 36.0]
    client.close()


def test_agent_input_failure_is_propagated(fake, monkeypatch):
    monkeypatch.setattr(agent_mod.time, "sleep", lambda *_: None)
    srv, dev = fake(_ok_handler(lambda req: ({"ok": False, "error": "手势被取消"}, b"")))
    client = AgentClient(dev)
    assert client.connect()
    inp = AgentInput(client, _cfg())
    with pytest.raises(AgentOpError, match="手势被取消"):
        inp.click_screen(1, 1)
    assert _ops(srv) == [{"op": "tap", "x": 1, "y": 1}]
    client.close()


_CANCELLED = "点击 未成功：手势被系统取消（真实触摸、系统弹窗或其他无障碍服务打断）"


def _silence_gesture_retry(monkeypatch):
    gaps: list[float] = []

    def _wait(seconds, **_kwargs):
        gaps.append(seconds)
        return True

    monkeypatch.setattr(agent_mod.time, "sleep", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "lvjiang.core.input.gesture_cancel.precise_wait", _wait)
    return gaps


def _enable_gesture_retry(client, *, attempts: int = 2, interval: str = "step_interval"):
    from lvjiang.core.config.models import AndroidRecoveryConfig

    client.recovery = AndroidRecoveryConfig(
        gesture_cancel_retry=True,
        gesture_cancel_attempts=attempts,
        gesture_cancel_interval=interval,
    )


def test_cancelled_tap_retries_with_step_interval_then_raises(fake, monkeypatch):
    """开启重试后，短点击按操作间隔再点，次数用完仍把原错误抛出。"""
    from lvjiang.core.config.models import DelayParam

    gaps = _silence_gesture_retry(monkeypatch)
    srv, dev = fake(_ok_handler(lambda req: (
        {"ok": False, "error": _CANCELLED, "error_code": "gesture_cancelled"}, b"")))
    client = AgentClient(dev)
    assert client.connect()
    _enable_gesture_retry(client, attempts=2)
    inp = AgentInput(client, _cfg())
    inp.bind_delay_params({
        "step_interval": DelayParam(label="操作间隔", range=(1.25, 1.25)),
    })
    with pytest.raises(AgentOpError, match="手势被系统取消"):
        inp.click_screen(1, 1)
    taps = [req for req in _ops(srv) if req["op"] == "tap"]
    assert taps == [{"op": "tap", "x": 1, "y": 1}] * 3
    assert gaps == [1.25, 1.25]
    client.close()


def test_cancelled_tap_does_not_retry_unless_enabled(fake, monkeypatch):
    _silence_gesture_retry(monkeypatch)
    srv, dev = fake(_ok_handler(lambda req: (
        {"ok": False, "error": _CANCELLED, "error_code": "gesture_cancelled"}, b"")))
    client = AgentClient(dev)
    assert client.connect()
    with pytest.raises(AgentOpError, match="手势被系统取消"):
        AgentInput(client, _cfg()).click_screen(1, 1)
    assert [req["op"] for req in _ops(srv)] == ["tap"]
    client.close()


def test_cancelled_tap_succeeds_on_retry(fake, monkeypatch):
    gaps = _silence_gesture_retry(monkeypatch)
    sent = {"n": 0}

    def payload(req):
        sent["n"] += 1
        if sent["n"] == 1:
            return {
                "ok": False,
                "error": _CANCELLED,
                "error_code": "gesture_cancelled",
                "retryable": True,
            }, b""
        return {"ok": True}, b""

    srv, dev = fake(_ok_handler(payload))
    client = AgentClient(dev)
    assert client.connect()
    _enable_gesture_retry(client, attempts=2, interval="0.4")
    AgentInput(client, _cfg()).click_screen(4, 5)
    taps = [req for req in _ops(srv) if req["op"] == "tap"]
    assert taps == [{"op": "tap", "x": 4, "y": 5}] * 2
    assert gaps == [0.4]
    client.close()


def test_cancelled_swipe_and_other_tap_failures_are_not_retried(fake, monkeypatch):
    _silence_gesture_retry(monkeypatch)
    srv, dev = fake(_ok_handler(lambda req: ({
        "ok": False,
        "error": "滑动 未成功：手势被系统取消（真实触摸、系统弹窗或其他无障碍服务打断）",
        "error_code": "gesture_cancelled",
    }, b"")))
    client = AgentClient(dev)
    assert client.connect()
    _enable_gesture_retry(client, attempts=3)
    with pytest.raises(AgentOpError, match="手势被系统取消"):
        AgentInput(client, _cfg()).drag_screen(1, 2, 3, 4, duration=0.2)
    assert [req["op"] for req in _ops(srv)] == ["swipe"]
    client.close()

    srv, dev = fake(_ok_handler(lambda req: ({
        "ok": False,
        "error": "点击 未成功：无障碍服务未连接（辅助开关被系统或省电策略关掉？）",
    }, b"")))
    client = AgentClient(dev)
    assert client.connect()
    with pytest.raises(AgentOpError, match="无障碍服务未连接"):
        AgentInput(client, _cfg()).click_screen(1, 1)
    assert [req["op"] for req in _ops(srv)] == ["tap"]
    client.close()


def test_cancelled_long_press_is_not_retried(fake, monkeypatch):
    """click hold 走 long_press。取消说明手指可能已经按下，不重发。"""
    _silence_gesture_retry(monkeypatch)
    srv, dev = fake(_ok_handler(lambda req: ({
        "ok": False,
        "error": "长按 未成功：手势被系统取消（真实触摸、系统弹窗或其他无障碍服务打断）",
        "error_code": "gesture_cancelled",
        "retryable": True,
    }, b"")))
    client = AgentClient(dev)
    assert client.connect()
    _enable_gesture_retry(client, attempts=3)
    with pytest.raises(AgentOpError, match="手势被系统取消"):
        AgentInput(client, _cfg()).click_screen(8, 9, hold=0.2)
    assert [req["op"] for req in _ops(srv)] == ["long_press"]
    client.close()


def test_stop_during_cancel_retry_does_not_tap_again(fake, monkeypatch):
    monkeypatch.setattr(agent_mod.time, "sleep", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "lvjiang.core.input.gesture_cancel.precise_wait", lambda *_a, **_k: False)
    srv, dev = fake(_ok_handler(lambda req: (
        {"ok": False, "error": _CANCELLED, "error_code": "gesture_cancelled"}, b"")))
    client = AgentClient(dev)
    assert client.connect()
    _enable_gesture_retry(client, attempts=2)
    AgentInput(client, _cfg()).click_screen(1, 1)
    assert [req["op"] for req in _ops(srv)] == ["tap"]
    client.close()


# ─── 工厂 ──────────────────────────────────────────────────

def test_factories_prefer_agent_when_connected(fake):
    from lvjiang.core.android import (
        AdbCapture,
        AdbInput,
        create_capture_backend,
        create_input_backend,
    )

    srv, dev = fake(_ok_handler())
    client = AgentClient(dev)
    assert client.connect()
    assert isinstance(create_input_backend(dev, None, agent=client), AgentInput)
    assert isinstance(create_capture_backend(dev, "agent", agent=client), AgentCapture)
    assert isinstance(create_capture_backend(dev, "screencap", agent=client), AdbCapture)
    client.close()
    # 断开后退回 adb
    assert isinstance(create_input_backend(dev, None, agent=client), AdbInput)
    with pytest.raises(ValueError):
        create_capture_backend(dev, "agent", agent=client)
    assert isinstance(create_input_backend(dev, None), AdbInput)
