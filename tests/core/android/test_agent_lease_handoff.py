"""热重连租约交接与 lease_busy 恢复不变式回归测试。"""

from __future__ import annotations

import socket
import threading
from types import SimpleNamespace

import pytest

import lvjiang.core.android.agent as agent_mod
from lvjiang.core.android.agent import (
    LEASE_BUSY_ERROR_CODE,
    AgentClient,
    AgentInput,
    AgentOpError,
    AgentTransportError,
    _control_begin_params,
    _LeaseHeartbeat,
)
from lvjiang.core.android.recovery import AndroidRecovery, RecoveryAction
from lvjiang.core.config import InputSimConfig
from lvjiang.core.config.models import AndroidRecoveryConfig
from lvjiang.core.input.base import InputBackendKind
from lvjiang.ui.main.execution_targets import ExecutionTarget, TargetHandle


class _FakeRecoveryCoordinator:
    def __init__(self, on_failure=None):
        self.recovering = False
        self._on_failure = on_failure
        self.failures: list[str] = []

    def succeeded(self) -> None:
        self.recovering = False

    def retry(self, *_args, **_kwargs) -> bool:
        return False

    def after_agent_failure(self, error, what: str, *, uncertain: bool,
                            fallback_supported: bool):
        self.failures.append(str(error))
        if self._on_failure is not None:
            return self._on_failure(error, what, uncertain, fallback_supported)
        return RecoveryAction.RETRY


class _FakeDevice:
    def __init__(self, coordinator: _FakeRecoveryCoordinator):
        self.recovery_coordinator = coordinator
        self.recovery = SimpleNamespace(agent_attempts=1)

    def forward(self, local: str, remote: str) -> bool:
        return True

    def remove_forward(self, local: str) -> None:
        pass


class _SpySocket:
    def __init__(self, counter: dict[str, int]):
        self._counter = counter
        self._closed = False
        self._counter["active"] += 1
        self._counter["max_active"] = max(
            self._counter["max_active"], self._counter["active"])

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._counter["active"] -= 1


def _make_agent_pair(
    name: str,
    counter: dict[str, int],
    *,
    on_failure=None,
    roundtrip_fn=None,
) -> tuple[AgentClient, AgentInput, list[tuple[str, str, dict]]]:
    calls: list[tuple[str, str, dict]] = []
    coord = _FakeRecoveryCoordinator(on_failure=on_failure)
    device = _FakeDevice(coord)
    client = AgentClient(device, client_id="pc-instance-1")  # type: ignore[arg-type]
    client._status = {"ok": True, "protocol": 1, "offline_protocol": 4}
    client._sock = _SpySocket(counter)  # type: ignore[assignment]

    def _default_roundtrip(op: str, timeout=None, **params):
        if client._sock is None:
            raise AgentTransportError("代理未连接")
        calls.append((name, op, dict(params)))
        if roundtrip_fn is not None:
            return roundtrip_fn(op, params)
        return {"ok": True}, b""

    def _forbid_open(_timeout: float) -> bool:
        # 一旦旧连接尝试私自重连，活跃 socket 计数立刻超限暴露问题
        client._sock = _SpySocket(counter)  # type: ignore[assignment]
        return True

    client._roundtrip = _default_roundtrip  # type: ignore[method-assign]
    client._open_socket = _forbid_open  # type: ignore[method-assign]
    ctrl = AgentInput(client)
    return client, ctrl, calls


def test_rebound_handle_delegates_in_flight_tap_without_reviving_old_socket():
    """热重连后唤醒卡在确认态的旧 AgentInput：活跃 socket 始终 <= 1，且 tap 落在 new_agent。"""
    sock_counter = {"active": 0, "max_active": 0}
    dispatched: list[tuple[str, str, dict]] = []

    old_client: AgentClient | None = None
    new_client: AgentClient | None = None
    handle: TargetHandle | None = None
    new_ctrl: AgentInput | None = None

    def _on_first_failure(_err, _what, _uncertain, _fallback):
        # 模拟用户点击「重新连接」：先关旧连接释放 socket，再建新连接并 rebind TargetHandle
        assert old_client is not None and handle is not None
        old_client.close()
        nonlocal new_client, new_ctrl
        new_client, new_ctrl, new_calls = _make_agent_pair(
            "new", sock_counter,
            roundtrip_fn=lambda op, params: (
                dispatched.append(("new", op, params)) or ({"ok": True}, b"")
            ),
        )
        new_ctrl.mark_execution_pending(lambda: True)
        new_target = ExecutionTarget(
            id="dev-1", kind="adb", display_name="phone",
            input_ctrl=new_ctrl, device=new_client.device, agent=new_client,
        )
        handle.rebind(new_target)
        return RecoveryAction.RETRY

    first_attempt = {"done": False}

    def _old_roundtrip(op: str, params: dict):
        if not first_attempt["done"]:
            first_attempt["done"] = True
            raise AgentTransportError("tap: broken pipe", request_sent=True)
        dispatched.append(("old", op, params))
        return {"ok": True}, b""

    old_client, old_ctrl, _old_calls = _make_agent_pair(
        "old", sock_counter, on_failure=_on_first_failure, roundtrip_fn=_old_roundtrip,
    )
    old_target = ExecutionTarget(
        id="dev-1", kind="adb", display_name="phone",
        input_ctrl=old_ctrl, device=old_client.device, agent=old_client,
    )
    handle = TargetHandle(old_target)

    old_ctrl._call("tap", "点击", x=100, y=200)

    # 不变式 1：恢复全过程活跃 socket 数始终 <= 1（旧连接从未私自重连复活）
    assert sock_counter["max_active"] <= 1
    assert old_client._sock is None
    # 不变式 2：恢复后的 control_begin 与 tap 全部落在 new_agent 上，没有一次落回 old
    assert [who for who, _, _ in dispatched] == ["new", "new"]
    assert [op for _, op, _ in dispatched] == ["control_begin", "tap"]
    assert dispatched[0][2]["client_id"] == "pc-instance-1"
    assert new_client is not None and new_client._owns_execution is True


def test_double_rebind_chain_resolves_to_latest_backend_with_old_sockets_closed():
    """连续两次热替换（A -> B -> C）：解析直达链尾 C，无环且 A/B 均已关闭。"""
    sock_counter = {"active": 0, "max_active": 0}
    dispatched: list[tuple[str, str]] = []
    clients: dict[str, AgentClient] = {}
    handle: TargetHandle | None = None

    def _on_failure(_err, _what, _uncertain, _fallback):
        assert handle is not None
        # 第一次换绑 A -> B
        clients["A"].close()
        client_b, ctrl_b, _ = _make_agent_pair("B", sock_counter)
        clients["B"] = client_b
        handle.rebind(ExecutionTarget(
            id="dev-1", kind="adb", display_name="phone",
            input_ctrl=ctrl_b, device=client_b.device, agent=client_b,
        ))
        # 第二次换绑 B -> C
        client_b.close()
        client_c, ctrl_c, _ = _make_agent_pair(
            "C", sock_counter,
            roundtrip_fn=lambda op, _p: (dispatched.append(("C", op)) or ({"ok": True}, b"")),
        )
        clients["C"] = client_c
        handle.rebind(ExecutionTarget(
            id="dev-1", kind="adb", display_name="phone",
            input_ctrl=ctrl_c, device=client_c.device, agent=client_c,
        ))
        return RecoveryAction.RETRY

    client_a, ctrl_a, _ = _make_agent_pair(
        "A", sock_counter,
        on_failure=_on_failure,
        roundtrip_fn=lambda _op, _p: (_ for _ in ()).throw(
            AgentTransportError("disconnect", request_sent=True)),
    )
    clients["A"] = client_a
    handle = TargetHandle(ExecutionTarget(
        id="dev-1", kind="adb", display_name="phone",
        input_ctrl=ctrl_a, device=client_a.device, agent=client_a,
    ))

    ctrl_a._call("tap", "点击", x=10, y=20)

    assert sock_counter["max_active"] <= 1
    assert clients["A"]._sock is None
    assert clients["B"]._sock is None
    assert clients["C"]._sock is not None
    assert dispatched == [("C", "tap")]


def test_lease_busy_on_pending_control_begin_retries_and_succeeds(monkeypatch):
    """ensure_execution_owned 遇 lease_busy 不吞失败、不丢 pending，重试后成功。"""
    monkeypatch.setattr("lvjiang.core.android.agent.time.sleep", lambda _s: None)
    sock_counter = {"active": 0, "max_active": 0}
    attempts = {"control_begin": 0, "tap": 0}

    def _roundtrip(op: str, _params: dict):
        if op == "control_begin":
            attempts["control_begin"] += 1
            if attempts["control_begin"] < 3:
                return {
                    "ok": False,
                    "error": "设备已被另一条 PC 执行连接占用",
                    "retryable": True,
                    "error_code": LEASE_BUSY_ERROR_CODE,
                }, b""
            return {"ok": True}, b""
        attempts["tap"] += 1
        return {"ok": True}, b""

    client, ctrl, _ = _make_agent_pair("new", sock_counter, roundtrip_fn=_roundtrip)
    ctrl.mark_execution_pending(lambda: True)

    ctrl._call("tap", "点击", x=50, y=60)

    assert attempts == {"control_begin": 3, "tap": 1}
    assert client._owns_execution is True
    assert ctrl._execution_pending is False


def test_probe_execution_busy_sends_client_id_for_same_pc_takeover():
    """预检 control_begin 携带 client_id，同机半开残留可被设备端识别并平滑释放。"""
    sock_counter = {"active": 0, "max_active": 0}
    seen: list[tuple[str, dict]] = []

    def _roundtrip(op: str, params: dict):
        seen.append((op, params))
        return {"ok": True}, b""

    client, _ctrl, _ = _make_agent_pair("probe", sock_counter, roundtrip_fn=_roundtrip)

    busy_reason = client.probe_execution_busy(timeout=1.0)

    assert busy_reason == ""
    assert seen[0][0] == "control_begin"
    assert seen[0][1].get("client_id") == "pc-instance-1"
    assert seen[1][0] == "control_end"
    assert SimpleNamespace(active=sock_counter["active"]).active == 1


def test_default_client_id_is_per_connection_unique_and_adoptable(monkeypatch):
    """不同 AgentClient 实例生成彼此隔离的 UUID client_id（绝不复用 stable_instance_id），热重连可显式继承。"""
    monkeypatch.setattr(
        "lvjiang.core.account.identity.stable_instance_id",
        lambda: "inst-from-session-file",
    )
    coord = _FakeRecoveryCoordinator()
    device = _FakeDevice(coord)
    c1 = AgentClient(device)  # type: ignore[arg-type]
    c2 = AgentClient(device)  # type: ignore[arg-type]
    assert c1.client_id != "inst-from-session-file"
    assert c2.client_id != "inst-from-session-file"
    assert c1.client_id != c2.client_id

    c2.adopt_client_id(c1.client_id)
    assert c2.client_id == c1.client_id


def test_transport_reconnect_reacquires_lease_and_releases_it_again():
    """纯传输重连（未换目标）：connect() 清掉的租约必须重新取回，结束时能正常释放。

    回归场景：旧实现在 ``connect()`` 之后才判断 ``_owns_execution``，而 connect 内部
    已经 close 把它清零，于是重连后从不补 ``control_begin``：后续 controlOps 会被
    设备端按「另一条 PC 连接占用」拒绝，``end_execution`` 也不会发 ``control_end``。
    """
    sock_counter = {"active": 0, "max_active": 0}
    client, _ctrl, _calls = _make_agent_pair("only", sock_counter)
    client._owns_execution = True
    ops: list[str] = []

    def _connect(_timeout: float = 3.0) -> bool:
        client._owns_execution = False  # 真实 connect() → close() 的效果
        return True

    def _roundtrip(op: str, timeout=None, **params):
        ops.append(op)
        return {"ok": True}, b""

    client.connect = _connect  # type: ignore[method-assign]
    client._roundtrip = _roundtrip  # type: ignore[method-assign]

    assert client._reconnect() is True
    assert client._owns_execution is True
    client.release_execution()
    assert ops == ["control_begin", "control_end"]


def test_lease_busy_takes_over_lease_before_resending_the_op(monkeypatch):
    """controlOps 遇 lease_busy：先按 client_id 补 control_begin 接管，再重发原 op。

    设备端只对 ``control_begin`` 做同机接管，重发原 op 只会再被拒——这是纯传输重连
    （没有换目标、``_execution_pending`` 未置位）唯一的自救路径。
    """
    monkeypatch.setattr("lvjiang.core.android.agent.time.sleep", lambda _s: None)
    sock_counter = {"active": 0, "max_active": 0}
    busy = {"left": 1}

    def _roundtrip_fn(op: str, _params: dict):
        if op == "tap" and busy["left"] > 0:
            busy["left"] -= 1
            return {
                "ok": False,
                "error": "设备已被另一条 PC 执行连接占用",
                "retryable": True,
                "error_code": LEASE_BUSY_ERROR_CODE,
            }, b""
        return {"ok": True}, b""

    client, ctrl, calls = _make_agent_pair(
        "solo", sock_counter, roundtrip_fn=_roundtrip_fn)

    ctrl._call("tap", "点击", x=11, y=22)

    assert [op for _who, op, _params in calls] == ["tap", "control_begin", "tap"]
    assert calls[1][2].get("client_id") == "pc-instance-1"
    assert client._owns_execution is True
    assert ctrl._using_adb is False


def test_control_begin_lease_busy_raises_without_adb_fallback():
    """启动期 control_begin 遇 lease_busy 直接报错，绝不降级成 ADB 强插。"""
    sock_counter = {"active": 0, "max_active": 0}
    recovery_called = False

    def _on_failure(_err, _what, _uncertain, _fallback):
        nonlocal recovery_called
        recovery_called = True
        return RecoveryAction.FALLBACK

    def _busy_roundtrip(_op: str, _params: dict):
        return {
            "ok": False,
            "error": "设备已被另一条 PC 执行连接占用",
            "retryable": True,
            "error_code": LEASE_BUSY_ERROR_CODE,
        }, b""

    client, ctrl, _calls = _make_agent_pair(
        "busy", sock_counter, on_failure=_on_failure, roundtrip_fn=_busy_roundtrip,
    )
    client.recovery = SimpleNamespace(agent_attempts=1, allow_adb_fallback=True)  # type: ignore[assignment]

    with pytest.raises(AgentOpError) as exc_info:
        ctrl.begin_execution()

    assert exc_info.value.error_code == LEASE_BUSY_ERROR_CODE
    assert recovery_called is False
    assert ctrl._using_adb is False


def test_midflight_lease_busy_never_falls_back_to_adb(monkeypatch):
    """运行中手势遇 lease_busy 重试耗尽后，recovery 不允许 fallback_supported=True。"""
    monkeypatch.setattr("lvjiang.core.android.agent.time.sleep", lambda _s: None)
    sock_counter = {"active": 0, "max_active": 0}
    seen_fallback_flags: list[bool] = []
    attempts = {"n": 0}

    def _on_failure(_err, _what, _uncertain, fallback_supported: bool):
        seen_fallback_flags.append(fallback_supported)
        raise AgentTransportError("stopped")

    def _roundtrip(op: str, _params: dict):
        attempts["n"] += 1
        return {
            "ok": False,
            "error": "设备已被另一条 PC 执行连接占用",
            "retryable": True,
            "error_code": LEASE_BUSY_ERROR_CODE,
        }, b""

    client, ctrl, _calls = _make_agent_pair(
        "mid", sock_counter, on_failure=_on_failure, roundtrip_fn=_roundtrip,
    )

    with pytest.raises(AgentTransportError):
        ctrl._call("tap", "点击", x=10, y=20)

    assert seen_fallback_flags == [False]
    assert ctrl._using_adb is False


def test_control_begin_records_lease_token_and_sends_it_on_release():
    """设备端返回 token/epoch 后，后续重连/释放必须带上同一份租约身份。"""
    sock_counter = {"active": 0, "max_active": 0}
    client, _ctrl, _calls = _make_agent_pair("token", sock_counter)
    client._start_heartbeat = lambda: None  # 不启动真实网络心跳

    def _roundtrip(op: str, timeout=None, **params):
        if op == "control_begin":
            return {
                "ok": True,
                "lease_token": "lease-abc",
                "lease_epoch": 7,
                "lease_ttl_ms": 15000,
                "heartbeat_interval_ms": 5000,
            }, b""
        return {"ok": True}, b""

    client._roundtrip = _roundtrip  # type: ignore[method-assign]
    client.call("control_begin", client_id="pc-instance-1")

    assert client.lease_token == "lease-abc"
    assert client.lease_epoch == 7
    params = _control_begin_params(client)
    assert params["lease_token"] == "lease-abc"
    assert params["lease_epoch"] == 7

    client._owns_execution = True
    client.release_execution()
    assert client.lease_token == ""
    assert client.lease_epoch == 0


def test_lease_lost_marks_pending_so_next_input_reacquires():
    """心跳判定租约失效后，运行中的下一次输入前必须重新 control_begin。"""
    sock_counter = {"active": 0, "max_active": 0}
    client, ctrl, _calls = _make_agent_pair("lost", sock_counter)
    client._lease_token = "lease-abc"
    client._lease_epoch = 3
    client._owns_execution = True
    ctrl._execution_depth = 1

    ctrl._on_lease_lost("lease_lost", {"holder_client_id": "other"})

    assert client._owns_execution is False
    assert client.lease_token == ""
    assert client.lease_epoch == 0
    assert ctrl._execution_pending is True


def test_heartbeat_lease_lost_notifies_owner():
    """心跳通道读到 lease_valid=false 时必须通知主客户端，而不是继续假装持有。"""
    sock_counter = {"active": 0, "max_active": 0}
    client, _ctrl, _calls = _make_agent_pair("heartbeat", sock_counter)
    seen: list[tuple[str, dict]] = []
    client.on_lease_lost = lambda reason, holder: seen.append((reason, holder))
    beat = _LeaseHeartbeat(client, token="lease-abc", epoch=3, interval=5.0)

    beat._notify("lease_expired", {"holder_client_id": "other"})

    assert seen == [("lease_expired", {"holder_client_id": "other"})]


def test_control_begin_transport_error_falls_back_to_adb_when_allowed():
    """手机代理已退出导致 control_begin 传输失败时，allow_adb_fallback=True 应自动降级 ADB。"""
    shell_calls: list[tuple[str, ...]] = []
    wait_calls: list[str] = []

    class _AdbReadyDevice:
        def __init__(self):
            self.recovery = AndroidRecoveryConfig(
                agent_attempts=1,
                retry_interval=0.0,
                allow_adb_fallback=True,
            )
            self.recovery_coordinator = AndroidRecovery(self)  # type: ignore[arg-type]
            self.on_connection_lost = None
            self.on_connection_restored = None
            self.stop_check = None
            self.can_wait_for_recovery = None
            self.resume_event = threading.Event()

        def reconnect(self) -> bool:
            return True

        def forward(self, local: str, remote: str) -> bool:
            del local, remote
            return False

        def remove_forward(self, local: str) -> None:
            del local

        def get_rotation(self) -> int:
            return 0

        def get_resolution(self) -> tuple[int, int]:
            return (1080, 1920)

        def shell(self, *args: str, **_kwargs) -> str:
            shell_calls.append(args)
            return ""

    device = _AdbReadyDevice()
    device.recovery_coordinator.wait_for_user = (  # type: ignore[method-assign]
        lambda _err, desc, **_kw: wait_calls.append(desc)
    )
    client = AgentClient(device, client_id="pc-instance-1")  # type: ignore[arg-type]
    client._status = {"ok": True, "protocol": 4, "offline_protocol": 4}
    client._roundtrip = (  # type: ignore[method-assign]
        lambda *_a, **_kw: (_ for _ in ()).throw(AgentTransportError("代理未连接"))
    )
    sim = InputSimConfig(
        before_click_wait=(0, 0),
        after_click_wait=(0, 0),
        click_random_offset=0,
    )
    ctrl = AgentInput(client, input_sim=sim)

    ctrl.begin_execution()

    assert wait_calls == []
    assert ctrl._using_adb is True
    assert ctrl.kind is InputBackendKind.ADB
    assert client._owns_execution is False

    ctrl.click_screen(120, 340, random_offset=False)
    ctrl.end_execution()

    assert shell_calls == [("input", "tap", "120", "340")]


def test_agent_call_surfaces_handshake_error_after_reconnect_failure(monkeypatch):
    """重连握手失败（如手机代理未监听导致 EOF）时，call() 应透出真实握手原因。"""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(2)
    port = srv.getsockname()[1]
    stop_accept = threading.Event()

    def _accept_and_close() -> None:
        srv.settimeout(0.2)
        while not stop_accept.is_set():
            try:
                conn, _ = srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            conn.close()

    thread = threading.Thread(target=_accept_and_close, daemon=True)
    thread.start()
    monkeypatch.setattr(agent_mod, "_PORT_RANGE", (port, port))

    class _SimpleDevice:
        def __init__(self):
            self.recovery = AndroidRecoveryConfig(agent_attempts=1, retry_interval=0.0)
            self.recovery_coordinator = AndroidRecovery(self)  # type: ignore[arg-type]
            self.stop_check = None
            self.last_forward_disconnected = False

        def forward(self, local: str, remote: str) -> bool:
            del local, remote
            return True

        def remove_forward(self, local: str) -> None:
            del local

    client = AgentClient(_SimpleDevice(), client_id="pc-instance-1")  # type: ignore[arg-type]
    try:
        with pytest.raises(AgentTransportError) as exc_info:
            client.call("control_begin")
        msg = str(exc_info.value)
        assert "握手失败" in msg
        assert ("连接被设备端关闭" in msg or "代理连接已关闭" in msg)
        assert "请确认手机端律匠代理正在运行" in msg
    finally:
        stop_accept.set()
        srv.close()
        thread.join(timeout=1.0)
