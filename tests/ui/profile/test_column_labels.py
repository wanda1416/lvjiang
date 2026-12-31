"""分组内列显示名（别名）：表头与悬停提示按本组别名渲染。

别名只存在于 ``profile.json`` 的分组结构里，不能串到别的分组，也不能改动
``profile.yaml`` 的定义标签；清空后表头必须回到定义标签。
"""
import pytest

from lvjiang import constants
from lvjiang.core.config import InterfaceStore
from lvjiang.core.profile import layout, store
from lvjiang.core.profile.models import MODEL_NOTE, MODEL_STOCK, NoteKeyDef, StockKeyDef
from lvjiang.core.profile.rows import Entry
from lvjiang.core.profile.schema import ProfileSchema
from lvjiang.ui.profile.tab import ProfileTab

USERS = {
    "甲": {
        "stock": {"a": Entry(username="甲", type="stock", key="a", value=3,
                             created_at="2026-01-01 00:00:00")},
        "note": {"n": Entry(username="甲", type="note", key="n", value=0, value_text="已完成")},
    },
}


@pytest.fixture
def interface(monkeypatch):
    """隔离的 interface.json（活跃分组）；分组结构在 profile.json。"""
    session = InterfaceStore(constants.SESSION_CONFIG_DIR / "interface.json")
    monkeypatch.setattr(store, "get_interface_store", lambda: session)
    monkeypatch.setattr(layout, "get_interface_store", lambda: session)
    layout.save(layout.ProfileLayout(overview=layout.OverviewLayout(
        group_order=["甲组", "乙组"],
        groups={
            "甲组": layout.GroupLayout(columns=["a", "n"]),
            "乙组": layout.GroupLayout(columns=["a"]),
        },
    )))
    session.update_node("ui_state", {"profile_active_group": "甲组"})
    return session


def _tab(monkeypatch) -> ProfileTab:
    """最小 ProfileTab：不连引擎也不读 DB，只用假 schema 与假用户数据。"""
    schema = ProfileSchema(keys_by_model={
        MODEL_STOCK: [StockKeyDef(key="a", label="资源甲")],
        MODEL_NOTE: [NoteKeyDef(key="n", label="备注")],
    })
    monkeypatch.setattr("lvjiang.core.profile.get_profile_config", lambda: schema)
    monkeypatch.setattr(ProfileTab, "_connect_profile_engine", lambda self: None)
    monkeypatch.setattr(ProfileTab, "_connect_profile_script_runner", lambda self: None)
    monkeypatch.setattr(ProfileTab, "_connect_theme_changes", lambda self: None)
    monkeypatch.setattr(ProfileTab, "_load_all_users", lambda self: dict(USERS))
    return ProfileTab(None)


def test_header_shows_group_alias_and_reverts(qtbot, interface, monkeypatch):
    """设了别名后表头与 tooltip 用别名，清空后回到定义标签。"""
    store.set_overview_column_label("甲组", "a", "主资源")
    tab = _tab(monkeypatch)
    qtbot.addWidget(tab)
    try:
        table = tab._tables["甲组"]
        assert table.horizontalHeaderItem(1).text() == "主资源"
        assert table.item(0, 1).toolTip().startswith("【主资源】")
        # 同组的其它列不受影响，仍用定义标签。
        assert table.horizontalHeaderItem(2).text() == "备注"

        store.set_overview_column_label("甲组", "a", "")
        tab.refresh()
        assert table.horizontalHeaderItem(1).text() == "资源甲"
    finally:
        tab.close()


def test_alias_does_not_leak_to_other_groups(qtbot, interface, monkeypatch):
    """别名挂在分组上：甲组的显示名不能出现在乙组。"""
    store.set_overview_column_label("甲组", "a", "主资源")
    tab = _tab(monkeypatch)
    qtbot.addWidget(tab)
    try:
        assert tab._tables["甲组"].horizontalHeaderItem(1).text() == "主资源"
        assert tab._tables["乙组"].horizontalHeaderItem(1).text() == "资源甲"
    finally:
        tab.close()
