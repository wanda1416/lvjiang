"""本地控制面与纯标准库薄壳 lvjiang-cli 端到端测试。"""
from __future__ import annotations

import ast
import json
import os
import stat
import sys
import threading
import time
from pathlib import Path
from typing import Any

from lvjiang import cli_client
from lvjiang.runtime.control import (
    ControlEndpoint,
    ControlServer,
    read_control_file,
    remove_control_file,
    write_control_file,
)


def test_cli_client_uses_only_python_stdlib():
    """硬约束：薄壳 cli_client.py 不得导入任何第三方库或 lvjiang 内部模块。"""
    src = Path(cli_client.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    stdlib = set(sys.stdlib_module_names)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"薄壳 CLI 禁止相对导入: level={node.level}"
            if node.module:
                imported.add(node.module.split(".")[0])
    non_stdlib = imported - stdlib
    assert not non_stdlib, f"cli_client.py 引入了非标准库依赖: {sorted(non_stdlib)}"


def test_control_file_atomic_permissions_and_token_guarded_delete(tmp_path: Path):
    """control.json 原子写入、POSIX 0o600 权限与按 token 保护清理。"""
    ctrl_path = tmp_path / "config" / "session" / "control.json"
    ep1 = ControlEndpoint(
        pid=12345,
        instance_id="inst-a",
        port=45678,
        token="tok-a",
        mode="headless",
        started_at="2026-11-26T00:00:00Z",
    )
    write_control_file(ep1, ctrl_path)
    loaded = read_control_file(ctrl_path)
    assert loaded == ep1

    if os.name != "nt":
        mode = stat.S_IMODE(ctrl_path.stat().st_mode)
        assert mode == 0o600

    # token 不匹配时不得误删新实例的 control.json
    remove_control_file(ctrl_path, expected_token="wrong-token")
    assert ctrl_path.is_file()

    # token 匹配时正常清理
    remove_control_file(ctrl_path, expected_token="tok-a")
    assert not ctrl_path.exists()


def test_control_server_auth_busy_fail_and_wait_retry(tmp_path: Path, capsys):
    """验证 Bearer 鉴权、409 busy、--on-busy fail 立即退出与 --on-busy wait 客户端重试。"""
    ctrl_path = tmp_path / "config" / "session" / "control.json"
    gate = threading.Event()
    started_first = threading.Event()
    calls: list[dict[str, Any]] = []

    def fake_runner(payload, stop_event, emit):
        calls.append(dict(payload))
        emit("log", {"level": "INFO", "time": "12:00:00", "message": f"start {payload.get('script_id') or payload.get('name')}"})
        if payload.get("script_id") == "slow_job":
            started_first.set()
            gate.wait(timeout=5.0)
        return {"ok": True, "code": 0, "ran": payload.get("script_id") or payload.get("name")}

    srv = ControlServer(
        mode="headless",
        control_path=ctrl_path,
        instance_id="test-inst",
        job_runner=fake_runner,
        catalog_provider=lambda **_kw: {
            "ok": True,
            "scripts": [
                {"id": "daily_1", "name": "日常一", "kind": "wf"},
                {"id": "auto_tuning", "name": "自动调律", "kind": "class"},
            ],
            "batches": [
                {"id": "b1", "name": "日常全清", "kind": "batch", "task_ids": ["daily_1"]},
            ],
        },
    )
    ep = srv.start()
    try:
        # 1. 错误 token 返回 401
        status, _ = cli_client._http_json(ep.port, "bad-token", "GET", "/control/health")
        assert status == 401

        # 2. list 查询覆盖 wf / class / batch
        rc = cli_client.main(["list", "--root", str(tmp_path), "--json"])
        assert rc == cli_client.EXIT_OK
        cat = json.loads(capsys.readouterr().out)
        assert [s["kind"] for s in cat["scripts"]] == ["wf", "class"]
        assert cat["batches"][0]["name"] == "日常全清"

        # 3. 兼容旧版 --list
        rc_legacy = cli_client.main(["--list", "--root", str(tmp_path), "--json"])
        assert rc_legacy == cli_client.EXIT_OK
        capsys.readouterr()

        # 4. 占住唯一执行槽
        t_first = threading.Thread(
            target=lambda: cli_client.main(
                ["run", "--id", "slow_job", "--root", str(tmp_path), "--quiet"]
            ),
            daemon=True,
        )
        t_first.start()
        assert started_first.wait(timeout=3.0)

        # 5. 默认 --on-busy 为 wait：第 2、3 个任务自动入队，首任务结束后按 FIFO 顺序依次执行
        order: list[str] = []
        gate_order = threading.Event()
        started_order = threading.Event()

        def ordered_runner(payload, stop_event, emit):
            sid = str(payload.get("script_id") or payload.get("name") or "")
            order.append(f"start:{sid}")
            if sid == "job_1":
                started_order.set()
                gate_order.wait(timeout=5.0)
            order.append(f"end:{sid}")
            return {"ok": True, "code": 0, "ran": sid}

        srv_q = ControlServer(
            mode="headless",
            control_path=ctrl_path,
            instance_id="queue-inst",
            job_runner=ordered_runner,
        )
        srv.stop()
        srv_q.start()
        try:
            t1 = threading.Thread(
                target=lambda: cli_client.main(["run", "--id", "job_1", "--root", str(tmp_path), "--quiet"]),
                daemon=True,
            )
            t1.start()
            assert started_order.wait(timeout=3.0)

            # --on-busy fail 显式指定时立刻返回 EXIT_BUSY (7)
            rc_fail = cli_client.main(
                ["batch", "--name", "日常全清", "--root", str(tmp_path), "--on-busy", "fail", "--json"]
            )
            assert rc_fail == cli_client.EXIT_BUSY
            busy_out = json.loads(capsys.readouterr().out)
            assert busy_out["code"] == cli_client.EXIT_BUSY

            rc2: list[int] = []
            rc3: list[int] = []
            t2 = threading.Thread(
                target=lambda: rc2.append(
                    cli_client.main(["run", "--id", "job_2", "--root", str(tmp_path), "--json"])
                ),
                daemon=True,
            )
            t3 = threading.Thread(
                target=lambda: rc3.append(
                    cli_client.main(["run", "--id", "job_3", "--root", str(tmp_path), "--json"])
                ),
                daemon=True,
            )
            t2.start()
            time.sleep(0.08)
            t3.start()
            time.sleep(0.08)
            gate_order.set()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)
            t3.join(timeout=5.0)
            gate.set()
            t_first.join(timeout=5.0)
            assert rc2 == [cli_client.EXIT_OK]
            assert rc3 == [cli_client.EXIT_OK]
            assert order == [
                "start:job_1", "end:job_1",
                "start:job_2", "end:job_2",
                "start:job_3", "end:job_3",
            ]
        finally:
            srv_q.stop()
    finally:
        srv.stop()


def test_control_server_stop_and_idle_exit(tmp_path: Path, capsys):
    """验证优雅中止（stop）与无头空闲自动退出（idle_exit）。"""
    ctrl_path = tmp_path / "config" / "session" / "control.json"
    started = threading.Event()

    def cancellable_runner(_payload, stop_event, emit):
        started.set()
        while not stop_event.wait(0.05):
            pass
        emit("log", {"level": "WARNING", "message": "cancelled"})
        return {"ok": False, "code": cli_client.EXIT_INTERRUPTED, "error": "运行已中断"}

    srv = ControlServer(
        mode="headless",
        control_path=ctrl_path,
        instance_id="idle-inst",
        idle_exit=0.35,
        job_runner=cancellable_runner,
    )
    srv.start()
    try:
        res_code: list[int] = []
        t = threading.Thread(
            target=lambda: res_code.append(
                cli_client.main(["--exec", "--id", "long_task", "--root", str(tmp_path), "--quiet"])
            ),
            daemon=True,
        )
        t.start()
        assert started.wait(timeout=3.0)

        # status 报告繁忙
        assert cli_client.main(["status", "--root", str(tmp_path), "--json"]) == 0
        st = json.loads(capsys.readouterr().out)
        assert st["running"] is True
        assert st["busy"] is True

        # stop 中止任务
        assert cli_client.main(["stop", "--root", str(tmp_path), "--json"]) == 0
        stop_out = json.loads(capsys.readouterr().out)
        assert stop_out["cancelled"] is True
        t.join(timeout=5.0)
        assert res_code == [cli_client.EXIT_INTERRUPTED]

        # 任务结束后等待空闲超时触发 shutdown_event
        assert srv.shutdown_event.wait(timeout=2.0)
    finally:
        srv.stop()


def test_stale_control_file_triggers_headless_autostart(tmp_path: Path, monkeypatch):
    """残留的僵死 control.json 探活失败时自动拉起无头实例。"""
    ctrl_path = tmp_path / "config" / "session" / "control.json"
    write_control_file(
        ControlEndpoint(
            pid=999999,
            instance_id="dead-inst",
            port=1,
            token="stale",
            mode="headless",
            started_at="2026-11-26T00:00:00Z",
        ),
        ctrl_path,
    )
    spawned: list[tuple[Path, float]] = []
    srv = ControlServer(mode="headless", control_path=ctrl_path, instance_id="fresh-inst")

    def fake_spawn(root: Path, *, idle_exit: float) -> None:
        spawned.append((root, idle_exit))
        srv.start()

    monkeypatch.setattr(cli_client, "_spawn_headless_server", fake_spawn)
    try:
        ctrl = cli_client._ensure_control(
            tmp_path, autostart=True, idle_exit=15.0, start_timeout=5.0, quiet=True,
        )
        assert ctrl is not None
        assert ctrl["instance_id"] == "fresh-inst"
        assert spawned == [(tmp_path, 15.0)]
    finally:
        srv.stop()


def test_short_param_flag_idle_exit_zero_and_job_retention_cap(tmp_path: Path, capsys):
    """验证 -p 短参、idle_exit=0 首单跑完即退与已完成作业字典上限裁剪。"""
    ctrl_path = tmp_path / "config" / "session" / "control.json"
    received: list[dict[str, Any]] = []

    def quick_runner(payload, _stop_event, _emit):
        received.append(dict(payload))
        return {"ok": True, "code": 0}

    # 1. 验证 _jobs 上限裁剪（最多保留 20 条已完成作业）
    srv = ControlServer(
        mode="headless",
        control_path=ctrl_path,
        instance_id="cap-inst",
        idle_exit=-1.0,
        job_runner=quick_runner,
    )
    srv.start()
    try:
        for i in range(25):
            rc = cli_client.main([
                "run", "--id", f"t_{i}", "-p", f"k={i}",
                "--root", str(tmp_path), "--quiet",
            ])
            assert rc == 0
        assert received[0]["params"] == {"k": "0"}
        assert len(srv._jobs) <= 20
    finally:
        srv.stop()

    # 2. 验证 idle_exit=0 在首单跑完后立刻触发 shutdown_event
    srv_once = ControlServer(
        mode="headless",
        control_path=ctrl_path,
        instance_id="once-inst",
        idle_exit=0.0,
        job_runner=quick_runner,
    )
    srv_once.start()
    try:
        rc = cli_client.main(["run", "--id", "once_task", "--root", str(tmp_path), "--quiet"])
        assert rc == 0
        assert srv_once.shutdown_event.wait(timeout=1.5)
    finally:
        srv_once.stop()


def test_gui_other_task_running_label_is_decoupled_from_control_server(tmp_path: Path):
    """Option A 下 GUI 与 ControlServer 解耦：无头控制面作业不再被当成 GUI 界面占用。"""
    from types import SimpleNamespace

    from lvjiang.runtime.control import start_control_server, stop_control_server
    from lvjiang.ui.main.run_worker import other_task_running_label

    ctrl_path = tmp_path / "config" / "session" / "control.json"
    started = threading.Event()
    gate = threading.Event()

    def blocking_runner(_payload, _stop_event, _emit):
        started.set()
        gate.wait(timeout=5.0)
        return {"ok": True, "code": 0}

    start_control_server(
        mode="headless",
        control_path=ctrl_path,
        instance_id="headless-inst",
        idle_exit=-1.0,
        job_runner=blocking_runner,
    )
    try:
        host = SimpleNamespace(_current_run_context=None)
        t = threading.Thread(
            target=lambda: cli_client.main(["run", "--id", "bg", "--root", str(tmp_path), "--quiet"]),
            daemon=True,
        )
        t.start()
        assert started.wait(timeout=3.0)
        assert other_task_running_label(host, "daily") == ""

        gate.set()
        t.join(timeout=5.0)
    finally:
        stop_control_server()


def test_queue_wait_timeout_cancel_and_cli_compat_flags(tmp_path: Path, capsys):
    """验证队列取消、wait_timeout 超时、--no-history / --params-json / --result 透传。"""
    ctrl_path = tmp_path / "config" / "session" / "control.json"
    gate = threading.Event()
    started = threading.Event()
    received: list[dict[str, Any]] = []

    def runner(payload, stop_event, emit):
        received.append(dict(payload))
        if payload.get("script_id") == "blocker":
            started.set()
            while not stop_event.wait(0.05):
                if gate.is_set():
                    break
        return {"ok": True, "code": 0, "params": payload.get("params")}

    srv = ControlServer(mode="headless", control_path=ctrl_path, instance_id="q2", job_runner=runner)
    srv.start()
    try:
        t1 = threading.Thread(
            target=lambda: cli_client.main(["run", "--id", "blocker", "--root", str(tmp_path), "--quiet"]),
            daemon=True,
        )
        t1.start()
        assert started.wait(timeout=3.0)

        # wait_timeout 在排队中到期 -> EXIT_TIMEOUT (8)
        rc_to = cli_client.main([
            "run", "--id", "w1", "--root", str(tmp_path), "--wait-timeout", "0.15", "--json",
        ])
        assert rc_to == cli_client.EXIT_TIMEOUT
        capsys.readouterr()

        # 排队任务可独立取消，且不打断当前正在运行的 blocker
        ep_q = srv.endpoint
        assert ep_q is not None
        st_q, resp_q = cli_client._http_json(
            ep_q.port, ep_q.token, "POST", "/control/jobs",
            {"kind": "run", "script_id": "q_cancel", "target": "auto", "on_busy": "wait"},
        )
        assert st_q == 202 and resp_q["status"] == "queued"
        st_c, resp_c = cli_client._http_json(
            ep_q.port, ep_q.token, "POST", f"/control/jobs/{resp_q['job_id']}/cancel",
        )
        assert st_c == 200 and resp_c["cancelled"] is True
        assert srv.has_active_job() is True

        # 释放 blocker 后验证 --no-history / --params-json / --result
        gate.set()
        t1.join(timeout=5.0)
        out_file = tmp_path / "out.json"
        rc_ok = cli_client.main([
            "run", "--id", "r1", "--root", str(tmp_path),
            "--params-json", '{"a":"1","b":"2"}', "-p", "b=9",
            "--no-history", "--result", str(out_file), "--json",
        ])
        assert rc_ok == cli_client.EXIT_OK
        assert received[-1]["no_history"] is True
        assert received[-1]["params"] == {"a": "1", "b": "9"}
        assert out_file.is_file()
        assert json.loads(out_file.read_text(encoding="utf-8"))["ok"] is True
    finally:
        srv.stop()


def test_main_routes_real_exec_to_cli_client_and_headless_never_takes_instance_lock(tmp_path: Path, monkeypatch):
    """python -m lvjiang --exec 统一走 cli_client；--headless-server 强制只读且不抢 instance.lock。"""
    import lvjiang.__main__ as entry
    from lvjiang.core import access

    routed: list[list[str]] = []
    monkeypatch.setattr("lvjiang.cli_client.main", lambda argv: routed.append(list(argv)) or 0)
    assert entry.main(["--exec", "--id", "demo", "--no-history"]) == 0
    assert routed == [["--exec", "--id", "demo", "--no-history"]]

    # --dry-run 仍走本地快速校验，不经过 cli_client
    dry_routed: list[list[str]] = []
    monkeypatch.setattr("lvjiang.runtime.task_cli.cli_main", lambda argv, bootstrap: dry_routed.append(list(argv)) or 0)
    assert entry.main(["--exec", "--file", "x.wf", "--dry-run"]) == 0
    assert dry_routed == [["--exec", "--file", "x.wf", "--dry-run"]]

    # control_server_lease 与 instance.lock 互相独立
    l1 = access.control_server_lease(tmp_path)
    l2 = access.control_server_lease(tmp_path)
    assert l1.acquire() is True
    assert l2.acquire() is False
    l1.release()
    assert l2.acquire() is True
    l2.release()


def test_control_action_keeps_server_busy_and_stop_cancels(tmp_path: Path, monkeypatch):
    """同步动作执行期间阻止空闲退出，且 /control/stop 能传递停止信号。"""
    from lvjiang.runtime import plugins

    ctrl_path = tmp_path / "config" / "session" / "control.json"
    started = threading.Event()
    observed: dict[str, bool] = {}

    def handler(_payload, *, stop_event=None, emit=None):
        started.set()
        observed["stopped"] = bool(stop_event.wait(timeout=5.0))
        return {"ok": True, "stopped": observed["stopped"]}

    monkeypatch.setattr(
        plugins, "get_registry", lambda: {"control_action_handlers": {"slow": handler}})
    srv = ControlServer(
        mode="headless", control_path=ctrl_path, instance_id="action-inst", idle_exit=0.2)
    ep = srv.start()
    response: dict[str, Any] = {}

    def call_action() -> None:
        response["value"] = cli_client._http_json(
            ep.port, ep.token, "POST", "/control/actions/slow", {}, timeout=10.0)

    try:
        thread = threading.Thread(target=call_action, daemon=True)
        thread.start()
        assert started.wait(timeout=3.0)
        assert srv.is_busy() is True
        time.sleep(0.5)
        assert srv.shutdown_event.is_set() is False

        status, data = cli_client._http_json(
            ep.port, ep.token, "POST", "/control/stop", {})
        assert status == 200 and data["cancelled"] is True
        thread.join(timeout=3.0)
        assert observed["stopped"] is True
        assert response["value"][1]["ok"] is True
    finally:
        srv.stop()
