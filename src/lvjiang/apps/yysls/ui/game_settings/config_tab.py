"""游戏配置 - 主容器

包含九个 Tab 页：
- 基础配置（全局冷却时间等跨维度规则）
- 词组配置（最基础的配置，不依赖任何 tab）
- 装备配置（基础属性规则、武器类型注册和攻具/防具套装）
- 武学配置（武学名 → 武器 + 属性，流派/玩法的共同前置）
- 流派配置
- 玩法配置（调律方向：增伤/定音要求，从调律规则中拆出的公共定义）
- 等级配置（按等级区分重置支持与材料要求）
- 赛季配置（管理游戏赛季时间与装备等级）
- 字体设置（卡片字号、高度、网格列数等外观参数）
"""

from collections.abc import Callable
from typing import Any

from PyQt6.QtWidgets import QTabWidget, QVBoxLayout, QWidget

from .....i18n import tr
from .affix_caps_panel import AffixCapsPanel
from .base_attr_panel import BaseAttrPanel
from .basic_config_panel import BasicConfigPanel
from .equip_display_panel import EquipDisplayPanel
from .level_config_panel import LevelConfigPanel
from .martial_art_panel import MartialArtPanel
from .playstyle_panel import PlaystylePanel
from .school_panel import SchoolPanel
from .season_config_panel import SeasonConfigPanel


class GameConfigTab(QWidget):
    """游戏配置主面板"""

    def __init__(self, parent=None, *, data: dict | None = None,
                 on_changed: Callable[[], None] | None = None):
        super().__init__(parent)
        if data is None:
            from ...core.config import get_game_config
            data = get_game_config().get_raw()
        self._data = data
        self._on_changed = on_changed
        self._init_ui()

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)

        # Tab 页
        self._tabs = QTabWidget()
        self._base_titles: list[str] = []
        self._dirty_tabs: set[int] = set()

        def _add_tab(panel_cls, title: str, *, pass_data: bool = True):
            idx = self._tabs.count()
            self._base_titles.append(title)
            cb = (lambda i=idx: self._mark_tab_dirty(i)) if self._on_changed else None
            kwargs: dict[str, Any] = {"on_changed": cb}
            if pass_data:
                kwargs["data"] = self._data
            panel = panel_cls(**kwargs)
            self._tabs.addTab(panel, title)
            return panel

        # 基础配置面板（跨等级、装备类型的全局规则）
        self._basic_config_panel = _add_tab(BasicConfigPanel, tr("基础配置"))

        # 词组配置面板（最基础，不依赖任何 tab）
        self._affix_panel = _add_tab(AffixCapsPanel, tr("词组配置"))

        # 装备配置面板（基础属性 + 武器类型）
        self._base_panel = _add_tab(BaseAttrPanel, tr("装备配置"))

        # 武学配置面板（流派/玩法的共同前置：武器和属性由武学派生）
        self._martial_art_panel = _add_tab(MartialArtPanel, tr("武学配置"))

        # 流派配置面板
        self._school_panel = _add_tab(SchoolPanel, tr("流派配置"))

        # 玩法配置面板（决定调律方向：要什么增伤、定什么音）
        self._playstyle_panel = _add_tab(PlaystylePanel, tr("玩法配置"))

        # 等级配置面板（按等级区分重置支持与材料要求）
        self._level_panel = _add_tab(LevelConfigPanel, tr("等级配置"))

        # 赛季配置面板（管理游戏赛季时间与装备等级）
        self._season_panel = _add_tab(SeasonConfigPanel, tr("赛季配置"))

        # 字体设置面板（卡片字号、高度、网格列数）——本机界面偏好，
        # 存 session settings，不进游戏配置文档
        self._equip_display_panel = _add_tab(
            EquipDisplayPanel, tr("字体设置"), pass_data=False)

        # 等级配置保存后，刷新其他面板中的 LevelCombo
        self._level_panel.level_configs_saved.connect(self._refresh_level_combos)
        self._tabs.currentChanged.connect(self._on_tab_changed)

        layout.addWidget(self._tabs)

    def _mark_tab_dirty(self, index: int) -> None:
        if 0 <= index < len(self._base_titles) and index not in self._dirty_tabs:
            self._dirty_tabs.add(index)
            self._tabs.setTabText(index, f"• {self._base_titles[index]}")
        if self._on_changed is not None:
            self._on_changed()

    def clear_dirty_markers(self) -> None:
        """恢复全部页签原始标题。"""
        for index in list(self._dirty_tabs):
            if 0 <= index < len(self._base_titles):
                self._tabs.setTabText(index, self._base_titles[index])
        self._dirty_tabs.clear()

    def _on_tab_changed(self, index: int) -> None:
        widget = self._tabs.widget(index)
        if isinstance(widget, MartialArtPanel):
            widget.refresh_from_data()
        elif isinstance(widget, PlaystylePanel):
            widget.refresh_from_data()

    def _refresh_level_combos(self):
        """刷新所有面板中的 LevelCombo（等级配置变更后调用）"""
        self._affix_panel.refresh_level_combos()
        self._base_panel.refresh_level_combos()
        self._season_panel.refresh_level_combos()

    def save_auxiliary_config(self) -> None:
        """游戏配置之外的本机偏好（字体设置）随对话框保存一起写入。"""
        self._equip_display_panel.save()

    def on_saved(self) -> None:
        """对话框保存成功后的收尾：清脏标记、应用热键、刷新等级下拉。"""
        self.clear_dirty_markers()
        self._basic_config_panel.on_saved()
        self._level_panel.clear_status()
        self._season_panel.clear_status()
        self._refresh_level_combos()

    def validate(self) -> str | None:
        """保存整个游戏配置前验证仍停留在控件中的编辑值。"""
        for panel in (
            self._basic_config_panel,
            self._base_panel,
            self._level_panel,
            self._season_panel,
        ):
            error = panel.validate()
            if error:
                self._tabs.setCurrentWidget(panel)
                return error
        return None

    def select_school_base_attr(
        self, school: str | None, base_attr: str | None,
    ) -> None:
        """切换到流派配置；有指定属性时再定位。"""
        self._tabs.setCurrentWidget(self._school_panel)
        self._school_panel.select_school_base_attr(school, base_attr)
