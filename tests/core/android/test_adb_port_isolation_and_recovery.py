"""验证 ADB server 端口默认 5037、显式指定隔离端口及 Agent 断连无感恢复。"""
from __future__ import annotations

import socket
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lvjiang.core import config as config_mod
from lvjiang.core.android import device as device_mod
from lvjiang.core.android.agent import AgentClient, AgentTransportError
from lvjiang.core.android.device import (
    DEFAULT_ADB_SERVER_PORT,
    AdbDevice,
    adb_subprocess_env_kwargs,
    list_adb_devices,
    resolve_adb_server_port,
)
from lvjiang.core.config.models import AndroidRecoveryConfig, UserConfig


def test_resolve_adb_server_port_defaults_to_5037_without_env_override(monkeypatch):
    monkeypatch.delenv("ANDROID_ADB_SERVER_PORT", raising=False)
    monkeypatch.setattr(config_mod, "load_user_config", lambda: UserConfig())
    assert DEFAULT_ADB_SERVER_PORT == 5037
    assert resolve_adb_server_port() is None
    env_kwargs = adb_subprocess_env_kwargs()
    assert "ANDROID_ADB_SERVER_PORT" not in env_kwargs.get("env", {})


def test_resolve_adb_server_port_uses_configured_custom_port(monkeypatch):
    monkeypatch.delenv("ANDROID_ADB_SERVER_PORT", raising=False)
    cfg = UserConfig(android_recovery=AndroidRecoveryConfig(adb_server_port=5038))
    monkeypatch.setattr(config_mod, "load_user_config", lambda: cfg)
    assert resolve_adb_server_port() == 5038
    assert adb_subprocess_env_kwargs()["env"]["ANDROID_ADB_SERVER_PORT"] == "5038"


def test_resolve_adb_server_port_env_overrides_user_config(monkeypatch):
    cfg = UserConfig(android_recovery=AndroidRecoveryConfig(adb_server_port=5038))
    monkeypatch.setattr(config_mod, "load_user_config", lambda: cfg)
    monkeypatch.setenv("ANDROID_ADB_SERVER_PORT", "5037")
    assert resolve_adb_server_port() is None
    monkeypatch.setenv("ANDROID_ADB_SERVER_PORT", "5040")
    assert resolve_adb_server_port() == 5040
    assert adb_subprocess_env_kwargs()["env"]["ANDROID_ADB_SERVER_PORT"] == "5040"


def test_list_adb_devices_bridges_tcp_serials_from_default_5037(monkeypatch):
    monkeypatch.setattr(device_mod, "resolve_adb_server_port", lambda: 5038)
    monkeypatch.setattr(
        device_mod,
        "_query_adb_server_tcp_serials",
        lambda port=5037, timeout=0.2: ["127.0.0.1:7555"],
    )

    class _FakePopen:
        returncode = 0

        def poll(self):
            return 0

        def communicate(self, timeout=None):
            return ("List of devices attached\n", "")

    monkeypatch.setattr(device_mod.subprocess, "Popen", lambda *a, **kw: _FakePopen())

    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if cmd[1:] == ["connect", "127.0.0.1:7555"]:
            return SimpleNamespace(returncode=0, stdout="connected to 127.0.0.1:7555\n", stderr="")
        if cmd[1:] == ["devices", "-l"]:
            return SimpleNamespace(
                returncode=0,
                stdout="List of devices attached\n127.0.0.1:7555 device product:shennong model:23116PN5BC\n",
                stderr="",
            )
        raise AssertionError(f"unexpected adb call: {cmd}")

    monkeypatch.setattr(device_mod.subprocess, "run", fake_run)

    devices = list_adb_devices(adb_path="test-adb")
    assert devices == [{"serial": "127.0.0.1:7555", "model": "23116PN5BC"}]
    assert calls == [
        ["test-adb", "connect", "127.0.0.1:7555"],
        ["test-adb", "devices", "-l"],
    ]


def test_agent_setup_forward_reconnects_adb_when_device_not_found(monkeypatch):
    dev = AdbDevice(serial="127.0.0.1:7555", adb_path="test-adb")
    client = AgentClient(dev)

    forward_results = [
        SimpleNamespace(returncode=1, stdout="", stderr="adb.EXE: device '127.0.0.1:7555' not found\n"),
        SimpleNamespace(returncode=0, stdout="", stderr=""),
    ]
    run_mock = Mock(side_effect=forward_results)
    monkeypatch.setattr(device_mod.subprocess, "run", run_mock)
    reconnect_mock = Mock(return_value=True)
    monkeypatch.setattr(dev, "_reconnect_once", reconnect_mock)

    port = client._setup_forward()
    assert port is not None
    assert reconnect_mock.call_count == 1
    assert run_mock.call_count == 2


def test_agent_setup_forward_aborts_immediately_if_adb_reconnect_fails(monkeypatch):
    dev = AdbDevice(serial="127.0.0.1:7555", adb_path="test-adb")
    client = AgentClient(dev)

    run_mock = Mock(
        return_value=SimpleNamespace(
            returncode=1, stdout="", stderr="adb.EXE: device '127.0.0.1:7555' not found\n"
        )
    )
    monkeypatch.setattr(device_mod.subprocess, "run", run_mock)
    reconnect_mock = Mock(return_value=False)
    monkeypatch.setattr(dev, "_reconnect_once", reconnect_mock)

    assert client._setup_forward() is None
    assert reconnect_mock.call_count == 1
    # 不会盲目继续尝试剩余 4 个随机端口
    assert run_mock.call_count == 1


def test_agent_call_auto_recovers_tap_when_idle_socket_was_closed_before_send(monkeypatch):
    dev = AdbDevice(serial="127.0.0.1:7555", adb_path="test-adb")
    dev.recovery = AndroidRecoveryConfig(retry_interval=0, agent_attempts=2, adb_attempts=2)
    client = AgentClient(dev)
    client.recovery = dev.recovery

    left, right = socket.socketpair()
    try:
        # 模拟 adb server 在任务等待期间被重启，对端早已关闭连接
        right.close()
        client._sock = left

        def fake_reconnect():
            client._sock = None
            return True

        monkeypatch.setattr(client, "_reconnect", fake_reconnect)

        # 重连后第二次 _roundtrip 返回成功
        orig_roundtrip = client._roundtrip
        calls = {"n": 0}

        def wrapped_roundtrip(op, timeout=None, **params):
            calls["n"] += 1
            if calls["n"] == 1:
                return orig_roundtrip(op, timeout=timeout, **params)
            return {"ok": True}, b""

        monkeypatch.setattr(client, "_roundtrip", wrapped_roundtrip)

        header, _ = client.call("tap", x=100, y=200)
        assert header["ok"] is True
        assert calls["n"] == 2
    finally:
        left.close()


def test_roundtrip_marks_sendall_oserror_as_not_sent():
    dev = AdbDevice(serial="127.0.0.1:7555", adb_path="test-adb")
    client = AgentClient(dev)

    fake_sock = Mock()
    fake_sock.fileno.side_effect = OSError("no fd")
    fake_sock.sendall.side_effect = ConnectionResetError(10054, "远程主机强迫关闭了一个现有的连接")
    client._sock = fake_sock

    with pytest.raises(AgentTransportError) as exc_info:
        client._roundtrip("tap", x=1, y=2)
    assert exc_info.value.request_sent is False


def test_cli_parse_adb_port_supports_equals_and_space():
    from lvjiang.__main__ import _parse_args

    assert _parse_args(["--all", "--adb-server-port=5038"]).adb_server_port == 5038
    assert _parse_args(["--all", "--adb-server-port", "5039"]).adb_server_port == 5039
    assert _parse_args(["--all"]).adb_server_port is None


def test_cli_parse_adb_port_rejects_out_of_range():
    from lvjiang.__main__ import _parse_args

    with pytest.raises(SystemExit):
        _parse_args(["--adb-server-port=80"])
