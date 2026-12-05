"""装备卡片回归测试。"""

from __future__ import annotations

from lvjiang.apps.yysls.ui.loadout.equip.cards import _ElidedLabel


def test_elided_label_paints_when_disabled(qtbot) -> None:
    """禁用态重绘走 QPalette.ColorGroup.Disabled，不抛 AttributeError。"""
    label = _ElidedLabel("测试超长装备名称")
    qtbot.addWidget(label)
    label.resize(60, 24)
    label.setEnabled(False)

    pixmap = label.grab()
    assert not pixmap.isNull()
