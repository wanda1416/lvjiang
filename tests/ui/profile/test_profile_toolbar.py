"""总览工具栏：历史版本入口的位置与间距。"""
from __future__ import annotations

from PyQt6.QtWidgets import QPushButton

from lvjiang.core.profile import schema
from lvjiang.ui.profile.settings_dialog import ProfileDefinitionDialog


def test_definition_editor_no_longer_owns_the_history_entry(qtbot):
    """历史版本入口已搬到总览工具栏，别再回到「总览→数据模型→历史版本」三层对话框。"""
    schema._PROFILE_PATH.parent.mkdir(parents=True, exist_ok=True)
    schema._PROFILE_PATH.write_text("quota: []\n", encoding="utf-8")
    dialog = ProfileDefinitionDialog(None)
    qtbot.addWidget(dialog)
    assert not [b for b in dialog.findChildren(QPushButton) if b.text() == "历史版本"]


def test_history_versions_sits_next_to_history_and_away_from_data_model(qtbot, monkeypatch):
    """历史记录 / 历史版本 是同一组「查看」入口，间距与左侧分组按钮一致；
    数据模型是「改定义」，仍保留原来那半个按钮宽的分隔。"""
    from lvjiang.ui.profile.tab import ProfileTab

    schema._PROFILE_PATH.parent.mkdir(parents=True, exist_ok=True)
    schema._PROFILE_PATH.write_text("stock:\n- key: a\n  label: 资源甲\n", encoding="utf-8")
    monkeypatch.setattr(ProfileTab, "_connect_profile_engine", lambda self: None)
    monkeypatch.setattr(ProfileTab, "_connect_profile_script_runner", lambda self: None)
    monkeypatch.setattr(ProfileTab, "_load_all_users", lambda self: {})

    tab = ProfileTab(None)
    qtbot.addWidget(tab)
    tab.show()
    qtbot.waitExposed(tab)
    buttons = {b.text(): b for b in tab.findChildren(QPushButton)}
    history, versions, settings = (
        buttons["历史记录"], buttons["历史版本"], buttons["数据模型"])
    assert history.x() < versions.x() < settings.x()

    gap_view = versions.x() - (history.x() + history.width())
    gap_edit = settings.x() - (versions.x() + versions.width())
    add_group, rename_group = buttons["新建分组"], buttons["重命名分组"]
    gap_default = rename_group.x() - (add_group.x() + add_group.width())

    assert abs(gap_view - gap_default) <= 2, "两枚「查看」入口应和左侧按钮一样近"
    assert gap_edit > gap_view, "数据模型是改定义，应比「查看」入口更远"
