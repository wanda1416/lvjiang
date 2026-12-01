"""提权标记：以管理员权限启动时标题末尾加「（管理员）」。"""

from lvjiang.ui.main.title_marks import ELEVATED_SUFFIX, mark_title

RPA_TITLE = "律匠 - 通用视觉 RPA 引擎 v0.15.23"
YyslsTitle = "律匠 - 燕云十六声装备调律工具 v0.15.23"


def test_marks_default_and_plugin_titles():
    """标题有两个来源（默认 RPA / yysls 插件），标记都要能挂上去、也能原样去掉。"""
    for base_title in (RPA_TITLE, YyslsTitle):
        marked = mark_title(base_title, True)
        assert marked == base_title + ELEVATED_SUFFIX
        assert mark_title(marked, False) == base_title


def test_repeated_marks_do_not_stack():
    """重复标记不能叠加（标题可能在启动流程里被多次写入）。"""
    title = RPA_TITLE
    for _ in range(3):
        title = mark_title(title, True)
    assert title == RPA_TITLE + ELEVATED_SUFFIX


def test_mark_survives_external_title_change():
    """提权标记之后再被加上只读实例后缀 → 标记仍只有一个且在末尾。"""
    marked = mark_title(RPA_TITLE, True)
    externally_set = marked + " [只读实例]"
    title = mark_title(externally_set, True)
    assert title == RPA_TITLE + " [只读实例]" + ELEVATED_SUFFIX
    assert title.count(ELEVATED_SUFFIX) == 1


def test_non_elevated_title_is_untouched():
    """未提权（含读不到令牌）时标题一个字都不改。"""
    assert mark_title(RPA_TITLE, False) == RPA_TITLE
    assert mark_title(RPA_TITLE + " [只读实例]", False) == RPA_TITLE + " [只读实例]"
