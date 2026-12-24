"""回归测试：用户总览右键菜单不查库、多分组刷新单次批量读库、WAL 只切一次。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from PyQt6.QtWidgets import QMenu

from lvjiang.core.db import Database, Migration, Schema
from lvjiang.core.profile.models import (
    MODEL_STOCK,
    StepDef,
    StockKeyDef,
)
from lvjiang.core.profile.rows import Entry
from lvjiang.core.profile.schema import ProfileSchema
from lvjiang.ui.profile.tab import ProfileTab


def _schema() -> ProfileSchema:
    return ProfileSchema(
        keys_by_model={
            MODEL_STOCK: [
                StockKeyDef(
                    key="gold",
                    label="金币",
                    steps=[StepDef(value=10, source="日常")],
                ),
            ],
        },
    )


def _make_tab(
    monkeypatch,
    groups: dict[str, dict],
    users_data: dict[str, dict],
) -> ProfileTab:
    monkeypatch.setattr(ProfileTab, "_connect_profile_engine", lambda self: None)
    monkeypatch.setattr(ProfileTab, "_connect_profile_script_runner", lambda self: None)
    monkeypatch.setattr(ProfileTab, "_connect_theme_changes", lambda self: None)
    monkeypatch.setattr(
        "lvjiang.core.profile.get_profile_config", lambda: _schema(),
    )
    monkeypatch.setattr(
        "lvjiang.ui.profile.tab.get_groups", lambda: groups,
    )
    monkeypatch.setattr(
        "lvjiang.ui.profile.tab.get_active_group", lambda: next(iter(groups)),
    )
    monkeypatch.setattr(
        "lvjiang.ui.profile.tab.get_overview_totals", lambda _g: False,
    )
    monkeypatch.setattr(
        "lvjiang.ui.profile.tab.set_active_group", lambda _g: None,
    )
    host = SimpleNamespace(
        user_manager=SimpleNamespace(list_users=lambda: list(users_data.keys())),
    )
    monkeypatch.setattr(
        "lvjiang.ui.profile.tab.db_read_all_index", lambda: users_data,
    )
    return ProfileTab(host)


def test_cell_context_menu_reads_no_database(qtbot, monkeypatch) -> None:
    """右键单元格弹菜单只用内存快照与 schema，不得在主线程触发数据库读取。"""
    users = {
        "甲": {
            MODEL_STOCK: {
                "gold": Entry(
                    username="甲", type=MODEL_STOCK, key="gold", value=50,
                ),
            },
        },
    }
    tab = _make_tab(monkeypatch, {"默认": {"columns": ["gold"]}}, users)
    qtbot.addWidget(tab)

    def _forbid_db(*_a, **_kw):
        pytest.fail("右键菜单展示期间不应查询数据库")

    monkeypatch.setattr("lvjiang.ui.profile.cell_editing.db_read_index", _forbid_db)
    monkeypatch.setattr("lvjiang.ui.profile.tab.db_read_all_index", _forbid_db)
    monkeypatch.setattr("lvjiang.ui.profile.tab.db_read_index", _forbid_db)

    seen_actions: list[str] = []

    def _capture_exec(self: QMenu, *_a, **_kw):
        seen_actions.extend(a.text() for a in self.actions() if a.text())
        return None

    monkeypatch.setattr(QMenu, "exec", _capture_exec)

    table = tab._tables["默认"]
    rect = table.visualItemRect(table.item(0, 1))
    tab._on_cell_context_menu(rect.center(), "默认", table)

    assert any("日常(+10)" in text for text in seen_actions)
    assert any("锁定" in text for text in seen_actions)


def test_refresh_queries_database_once_across_multiple_groups(qtbot, monkeypatch) -> None:
    """多分组 refresh() 整轮只批量查库一次，不按 分组×用户 重复建连。"""
    users = {
        "甲": {MODEL_STOCK: {"gold": Entry(username="甲", type=MODEL_STOCK, key="gold", value=1)}},
        "乙": {MODEL_STOCK: {"gold": Entry(username="乙", type=MODEL_STOCK, key="gold", value=2)}},
    }
    groups = {
        "组A": {"columns": ["gold"]},
        "组B": {"columns": ["gold"]},
        "组C": {"columns": ["gold"]},
    }
    tab = _make_tab(monkeypatch, groups, users)
    qtbot.addWidget(tab)

    calls = 0

    def _counting_read():
        nonlocal calls
        calls += 1
        return users

    monkeypatch.setattr("lvjiang.ui.profile.tab.db_read_all_index", _counting_read)
    tab.refresh()
    assert calls == 1


def test_database_enables_wal_only_once(tmp_path, monkeypatch) -> None:
    """Database 仅在首次建连切 WAL，后续短连接跳过 PRAGMA journal_mode=WAL。"""
    from lvjiang.core.db import connection as conn_mod
    from lvjiang.core.db import database as db_mod

    ensure_wal_flags: list[bool] = []
    real_connect = conn_mod.connect_database

    def _spy_connect(path, *, foreign_keys=False, row_factory=None, timeout=5.0, ensure_wal=True):
        ensure_wal_flags.append(ensure_wal)
        return real_connect(
            path,
            foreign_keys=foreign_keys,
            row_factory=row_factory,
            timeout=timeout,
            ensure_wal=ensure_wal,
        )

    monkeypatch.setattr(db_mod, "connect_database", _spy_connect)
    schema = Schema(
        [Migration(1, "init", lambda c: c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)"))],
        label="test",
    )
    db = Database(tmp_path / "sample.db", schema)
    with db.connection() as c:
        c.execute("SELECT 1").fetchall()
    with db.connection() as c:
        c.execute("SELECT 1").fetchall()

    assert ensure_wal_flags[0] is True
    assert all(flag is False for flag in ensure_wal_flags[1:])
