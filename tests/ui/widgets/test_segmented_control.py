"""SegmentedControl 单元测试：选项切换、信号阻断、禁用与主题适配。"""
from __future__ import annotations

from lvjiang.ui.widgets import SegmentedControl
from lvjiang.ui.widgets.theme import THEME_ORDER, get_theme_manager


def test_segmented_control_selection_and_signals(qtbot) -> None:
    seg = SegmentedControl(
        [("display", "只展示答案"), ("auto", "自动点击")],
        current="display",
    )
    qtbot.addWidget(seg)
    assert seg.value() == "display"

    emitted: list[object] = []
    seg.current_changed.connect(emitted.append)

    seg.set_value("auto", emit=False)
    assert seg.value() == "auto"
    assert emitted == []

    seg.set_value("display", emit=True)
    assert seg.value() == "display"
    assert emitted == ["display"]

    auto_btn = seg.button("auto")
    assert auto_btn is not None
    auto_btn.click()
    assert seg.value() == "auto"
    assert emitted == ["display", "auto"]


def test_segmented_control_bool_keys_and_disabled(qtbot) -> None:
    seg = SegmentedControl([(False, "只提示"), (True, "自动落子")], current=False)
    qtbot.addWidget(seg)
    assert seg.value() is False

    seg.set_value(True, emit=False)
    assert seg.value() is True

    seg.setEnabled(False)
    btn_false = seg.button(False)
    btn_true = seg.button(True)
    assert btn_false is not None and not btn_false.isEnabled()
    assert btn_true is not None and not btn_true.isEnabled()


def test_segmented_control_themes(qtbot, qapp) -> None:
    tm = get_theme_manager(qapp)
    seg = SegmentedControl([("a", "甲"), ("b", "乙")], current="a")
    qtbot.addWidget(seg)
    seg.show()
    for theme in THEME_ORDER:
        tm.apply(theme)
        qapp.processEvents()
        assert seg.value() == "a"
