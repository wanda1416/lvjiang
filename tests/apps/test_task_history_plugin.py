"""内置「任务历史」插件测试：发现、版本/能力门禁、旧库迁移、无插件降级、菜单/打开器与 flow_schedule 依赖。"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from lvjiang.apps.task_history.core.repository import (
    TaskHistoryRepository,
    migrate_legacy_history_db,
)
from lvjiang.core.history.daily import (
    BatchRunSession,
    TaskRunSession,
    default_db_path,
    get_task_history_repository,
    has_task_history_backend,
    try_estimate_task_duration,
)
from lvjiang.core.history.transfer import history_channels
from lvjiang.runtime.plugins import (
    PluginHost,
    builtin_app_ids,
    discover_manifest,
    load_core_plugins,
    load_ui_plugins,
    plan_plugins,
)
from tests.fake_plugin import use_plugin_host


def test_task_history_plugin_manifest_and_discovery():
    assert "task_history" in builtin_app_ids()
    manifest = discover_manifest("task_history")
    assert manifest is not None
    assert manifest.id == "task_history"
    assert manifest.min_host_version == "0.16.3"
    assert manifest.environments == ("desktop", "headless", "ondevice")
    caps = dict(manifest.required_capabilities)
    assert caps == {
        "tools_menu": 1,
        "menu_shortcuts": 1,
        "execution_history": 1,
    }


def test_task_history_host_version_and_capability_gate():
    from lvjiang.runtime.plugins.manifest import check_manifest_compatibility

    manifest = discover_manifest("task_history")
    assert manifest is not None

    err_old_host = check_manifest_compatibility(manifest, host_version="0.16.2")
    assert err_old_host is not None and "0.16.3" in err_old_host

    err_missing_cap = check_manifest_compatibility(
        manifest,
        host_version="0.16.3",
        host_capabilities={"tools_menu": 1, "menu_shortcuts": 1},
    )
    assert err_missing_cap is not None and "execution_history" in err_missing_cap

    assert check_manifest_compatibility(manifest, host_version="0.16.3") is None

def test_legacy_daily_history_db_migration_and_idempotency(tmp_path):
    session_dir = tmp_path / "session"
    session_dir.mkdir(parents=True)

    # 1. 无旧库时不创建空目录或空库
    target = migrate_legacy_history_db(session_dir)
    assert target == session_dir / "task_history" / "task_history.db"
    assert not target.exists()
    assert not target.parent.exists()

    # 2. 旧库 + SQLite 伴随文件一并迁移并保留数据
    legacy_db = session_dir / "daily_history.db"
    legacy_repo = TaskHistoryRepository(legacy_db)
    session = TaskRunSession(
        username="旧用户",
        task_id="daily_1",
        task_name="旧日常",
        task_scope="daily",
        params={"k": 1},
        source="single",
        repository=legacy_repo,
        started_at=datetime(2026, 1, 1, 8, 0, 0),
        log_root=tmp_path / "logs",
    )
    session.finish(status="completed")
    (session_dir / "daily_history.db-wal").write_bytes(b"wal-marker")
    (session_dir / "daily_history.db-shm").write_bytes(b"shm-marker")

    migrated = migrate_legacy_history_db(session_dir)
    assert migrated == target
    assert migrated.is_file()
    assert not legacy_db.exists()
    assert (target.parent / "task_history.db-wal").read_bytes() == b"wal-marker"
    assert (target.parent / "task_history.db-shm").read_bytes() == b"shm-marker"
    assert not (session_dir / "daily_history.db-wal").exists()

    # 清理人工伪造的 wal/shm 标记后再用 SQLite 读取验证记录完整
    (target.parent / "task_history.db-wal").unlink()
    (target.parent / "task_history.db-shm").unlink()
    migrated_records = TaskHistoryRepository(migrated).list_task_runs()
    assert len(migrated_records) == 1
    assert migrated_records[0].task_run_id == session.task_run_id
    assert migrated_records[0].username == "旧用户"

    # 3. 幂等：目标库已存在时绝不覆盖
    legacy_db.write_bytes(b"stale-legacy-should-not-overwrite")
    migrate_legacy_history_db(session_dir)
    assert legacy_db.read_bytes() == b"stale-legacy-should-not-overwrite"
    assert len(TaskHistoryRepository(migrated).list_task_runs()) == 1


def test_host_degrades_gracefully_without_task_history_plugin(tmp_path, monkeypatch):
    use_plugin_host(monkeypatch, PluginHost())
    assert not has_task_history_backend()
    assert get_task_history_repository() is None
    assert "tasks" not in history_channels()
    assert try_estimate_task_duration("demo", "desktop") is None

    # 未加载任务历史插件时，单任务仍正常写逐任务日志，但不创建任何数据库
    monkeypatch.setattr("lvjiang.constants.SESSION_PATH", tmp_path / "session" / "session.json")
    session = TaskRunSession(
        username="u1",
        task_id="demo",
        task_name="演示",
        task_scope="daily",
        params={},
        source="single",
        log_root=tmp_path / "logs",
        record_history=True,
    )
    assert session.repository is None
    with session.capture_logs():
        pass
    session.finish(status="completed")
    assert not (tmp_path / "session").exists()

    batch = BatchRunSession(config_name="b1", input_snapshot={}, record_history=True)
    assert batch.repository is None
    batch.finish(status="completed")


def test_task_history_plugin_startup_registers_backend_channel_and_migrates(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing

    session_dir = tmp_path / "session"
    session_dir.mkdir(parents=True)
    monkeypatch.setattr("lvjiang.constants.SESSION_CONFIG_DIR", session_dir)
    monkeypatch.setattr("lvjiang.constants.SESSION_PATH", session_dir / "session.json")
    monkeypatch.setattr("lvjiang.constants.CONFIG_DIR", tmp_path)

    # 真实 SQLite WAL 崩溃残留：关闭自动 checkpoint，在连接关闭前抓取主库与未 checkpoint 的 -wal，
    # 模拟进程异常退出后新记录只落在 -wal 中的真实场景。
    legacy_db = session_dir / "daily_history.db"
    TaskHistoryRepository(legacy_db)
    with closing(sqlite3.connect(legacy_db)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute(
            """
            INSERT INTO task_runs (
                task_run_id, batch_run_id, username, task_id, task_name,
                task_scope, source, status, started_at, finished_at,
                duration_ms, params_json, result_path, log_path,
                error_message, target_id, target_kind, target_label,
                environment, layout, input_kind, active_duration_ms
            ) VALUES (?, NULL, ?, ?, ?, 'daily', 'single', 'completed',
                '2026-12-26T10:00:00+08:00', '2026-12-26T10:01:00+08:00',
                60000, '{"k":1}', '', '', '', '', '', '', 'desktop', '', '', 55000)
            """,
            ("wal-only-run-1", "alice", "daily_1", "测试日常"),
        )
        conn.commit()
        db_bytes = legacy_db.read_bytes()
        wal_bytes = (session_dir / "daily_history.db-wal").read_bytes()
    legacy_db.write_bytes(db_bytes)
    (session_dir / "daily_history.db-wal").write_bytes(wal_bytes)
    assert legacy_db.is_file()
    assert (session_dir / "daily_history.db-wal").is_file()
    assert len(wal_bytes) > 0
    host = use_plugin_host(monkeypatch, PluginHost())
    plan = plan_plugins(["task_history"], explicit_specs=["task_history"], host=host)
    load_core_plugins(plan, host=host)

    assert has_task_history_backend()
    expected_db = session_dir / "task_history" / "task_history.db"
    assert default_db_path() == expected_db
    assert expected_db.is_file()
    assert not legacy_db.exists()
    assert not (session_dir / "daily_history.db-wal").exists()

    repo = get_task_history_repository()
    assert repo is not None
    assert repo.db_path == expected_db
    rows = repo.list_task_runs()
    assert [r.task_run_id for r in rows] == ["wal-only-run-1"]
    assert rows[0].active_duration_ms == 55000

    channels = history_channels()
    assert "tasks" in channels
    assert channels["tasks"].database == "task_history/task_history.db"


def test_task_history_plugin_mounts_tools_menu_shortcut_and_opener(qtbot, monkeypatch):
    from PyQt6.QtWidgets import QMainWindow

    from lvjiang.ui.main.menu_ops import MenuOpsMixin
    from lvjiang.ui.main.plugin_runtime import PluginRuntime
    from lvjiang.ui.menu_shortcuts import all_menu_items, clear_plugin_menu_items

    clear_plugin_menu_items()
    host = use_plugin_host(monkeypatch, PluginHost())
    plan = plan_plugins(["task_history"], explicit_specs=["task_history"], host=host)
    load_core_plugins(plan, host=host)
    load_ui_plugins(plan, host=host)

    class _DummyHost(MenuOpsMixin, QMainWindow):
        def __init__(self):
            super().__init__()
            self._menu_actions = {}
            self.opened_run_id = ""

        def _show_modeless_tool(self, key, factory, *_args):
            class _FakeDialog:
                def focus_task_run(inner_self, run_id: str) -> bool:
                    self.opened_run_id = run_id
                    return True

            return _FakeDialog()

    win = _DummyHost()
    qtbot.addWidget(win)
    menubar = win.menuBar()
    assert menubar is not None
    tools_menu = menubar.addMenu("工具")
    assert tools_menu is not None
    tools_menu.menuAction().setData("tools")

    # 挂载前：open_task_history 返回 False
    runtime = PluginRuntime(win)
    assert runtime.open_task_history("run-1") is False

    for builder in host.menu_builders():
        builder(win, menubar)

    tool_texts = [act.text() for act in tools_menu.actions()]
    assert "任务历史" in tool_texts
    item_map = {it.item_id: it for it in all_menu_items()}
    assert "task_history" in item_map
    assert item_map["task_history"].default == "Alt+H"
    assert "task_history" in win._menu_actions

    # 挂载后：PluginRuntime.open_task_history 通过已注册打开器定位到指定任务
    assert runtime.open_task_history("run-42") is True
    assert win.opened_run_id == "run-42"
    clear_plugin_menu_items()


def test_flow_schedule_requires_task_history(monkeypatch):
    if not (Path("plugins") / "flow_schedule" / "plugin.toml").is_file():
        pytest.skip("未检出 flow_schedule 外置插件")

    host = use_plugin_host(monkeypatch, PluginHost())
    with pytest.raises(RuntimeError, match="task_history"):
        plan_plugins(
            ["flow_schedule"],
            explicit_specs=["flow_schedule"],
            host=host,
        )

    plan = plan_plugins(
        ["flow_schedule", "task_history"],
        explicit_specs=["flow_schedule", "task_history"],
        host=host,
    )
    ids = [item.id for item in plan.items]
    assert ids.index("task_history") < ids.index("flow_schedule")
