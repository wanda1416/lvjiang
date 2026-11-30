"""右侧分类 Tab 的条目数必须跟随当前视图。

口径与右侧列表、画布一致：看全部时才是整场景总数，选中子视图只数该视图可见的
定义；没有条目的分类退回纯标签，不出现「区域(0)」这种字样。
"""

from lvjiang.core.scene import registry as scene_registry
from lvjiang.core.scene.definition_models import PointDef, RegionDef
from lvjiang.ui.scene_editor.scene_tab import SceneTab
from tests.ui.scene_editor.test_scene_editor_reload import editor as editor


def _tab_texts(tab) -> list[str]:
    return [tab._right_tabs.tabText(i) for i in range(tab._right_tabs.count())]


def test_entity_tab_counts_follow_current_view(editor, qtbot):
    dialog, _system, _manager = editor
    registry = scene_registry.get_registry()
    registry.enable_scene_views("sample")
    registry.add_scene_view("sample", "shop", "商店")
    scene = registry.get_scene("sample")
    scene.regions = [
        RegionDef(key="entry", name="入口"),
        RegionDef(key="buy", name="购买", views=["shop"]),
    ]
    scene.points = [
        PointDef(key="anchor", name="锚点"),
        PointDef(key="shop_ok", name="商店确认", views=["shop"]),
    ]
    registry.save_scene_views("sample")

    tab = dialog._tabs["sample"]
    tab._refresh_view_combo()

    # 子视图只数本视图可见的定义，不显示整场景总数。
    tab._view_combo.setCurrentIndex(tab._view_combo.findData("shop"))
    assert tab.current_view == "shop"
    assert _tab_texts(tab)[:2] == ["区域(1)", "坐标(1)"]
    assert tab._region_table.rowCount() == 1
    assert tab._point_list.rowCount() == 1
    # 该视图下没有方向/网格/引用：退回纯标签，不出现「(0)」。
    assert _tab_texts(tab)[2:] == ["方向", "网格", "引用"]

    # 切回看全部 = 整场景总数，与两个列表的行数一致。
    tab._view_combo.setCurrentIndex(tab._view_combo.findData(""))
    assert tab.current_view == ""
    assert _tab_texts(tab)[:2] == ["区域(2)", "坐标(2)"]
    assert tab._region_table.rowCount() == 2
    assert tab._point_list.rowCount() == 2

    # 构建期也要按视图收口，不能只在切换视图时才正确。
    reopened = SceneTab("sample")
    qtbot.addWidget(reopened)
    assert reopened.current_view == ""
    assert _tab_texts(reopened)[:2] == ["区域(2)", "坐标(2)"]
