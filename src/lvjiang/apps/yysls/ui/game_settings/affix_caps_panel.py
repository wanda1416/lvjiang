"""词组配置面板

管理各词组在不同等级的最大值。
左侧词组列表，右侧拆两个子 Tab：
- 基础属性：词组分类（普通/定音）+ 词组单位（空/%）+ 同名叠加 + 词条分组
  （不分组/分组）+ 词条部位 + 词条名称映射。整页顺序平铺，装不下时整页滚动。
- 等级属性：等级-上限-承音表格 + 升级规则。
定音词组不受承音限制，表格隐藏承音列。
定音词组的词条部位为分类级配置（affix_caps 内 _parts 字段），整组统一设置。
普通词组的每个词条可配置归属与词条部位（可出现的装备部位，
顶层 affix_parts，全选展示「全部」且不落盘）。
词条名称支持分组（_aliases 为 dict 形态），分组后按 Tab 页展示，
专为 指定技能增效 这类包含大量词条的类别设计（按十大流派分组）。
双击词组类别 / 分组页签 / 词条名标签可打开对话框重命名。
自动保存，删除时确认。
"""

from loguru import logger
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLayout,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from lvjiang.apps.yysls.core.config import (
    AFFIX_CATEGORY_NAMES,
    EQUIP_PART_NAMES,
    derive_chengyin_cap,
    normalize_equip_part,
)
from lvjiang.ui.widgets.button_styles import (
    apply_button_style,
    apply_dialog_button_box_style,
)
from lvjiang.ui.widgets.combo_box import AutoWidthComboBox
from lvjiang.ui.widgets.layout_helpers import (
    configure_navigation_list,
    fit_combo_to_contents,
)

from .....i18n import tr, tr_label
from ...core.config.affix_levels import FROM_KEY as FROM_LEVEL_KEY
from ...core.config.affix_levels import THROUGH_KEY as THROUGH_LEVEL_KEY
from ...core.config.affix_levels import LevelRange, parse_range
from ..domain_labels import domain_label
from .factory_guard import READONLY_HINT, deletable, factory_dict_keys
from .level_combo import LevelCombo


def _as_config_number(text: str) -> int | float:
    """表格文本 → 配置数值；整数存 int，其余存 float。"""
    number = float(text)
    return int(number) if number == int(number) else number


def _selectAll(checks: list) -> None:
    for cb in checks:
        cb.setChecked(True)


def _invertChecks(checks: list) -> None:
    for cb in checks:
        cb.setChecked(not cb.isChecked())

# 配置文件（聚合键值，经 resolver 读合并视图、按模式写回）
_ATTRS_REL = "yysls/game_config"

# 显式承音上限优先；新建等级 /
# 承音列为空时按游戏固定 94% 比例计算默认值。

# 词条类型（_pool 字段；缺省为普通词条）
_POOL_DINGYIN = "dingyin"

# 同名叠加方式（_stack 字段；缺省累加）
STACK_MAX = "max"


class _AliasTag(QWidget):
    """词条名标签（双击触发重命名）"""

    def __init__(self, alias: str, on_double_click, parent=None):
        super().__init__(parent)
        self._alias = alias
        self._on_double_click = on_double_click

    def mouseDoubleClickEvent(self, event):
        self._on_double_click(self._alias)


class _PartsDialog(QDialog):
    """词条部位多选对话框（七个装备部位，全选 = 不限部位）"""

    def __init__(self, selected: list[str], parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("选择词条部位"))
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(tr("勾选该词条可出现的装备部位（全选 = 全部）")))

        self._checks: list[QCheckBox] = []
        grid = QGridLayout()
        grid.setSpacing(6)
        for i, part in enumerate(EQUIP_PART_NAMES):
            cb = QCheckBox(domain_label(part))
            cb.setProperty("part_key", part)
            cb.setChecked(part in selected)
            grid.addWidget(cb, i // 4, i % 4)
            self._checks.append(cb)
        layout.addLayout(grid)

        btn_row = QHBoxLayout()
        btn_all = QPushButton(tr("全选"))
        btn_all.setMinimumWidth(60)
        btn_all.clicked.connect(
            lambda: _selectAll(self._checks))
        btn_row.addWidget(btn_all)
        btn_invert = QPushButton(tr("反选"))
        btn_invert.setMinimumWidth(60)
        btn_invert.clicked.connect(
            lambda: _invertChecks(self._checks))
        btn_row.addWidget(btn_invert)
        btn_row.addStretch()
        btn_row_widget = QWidget()
        btn_row_widget.setLayout(btn_row)
        layout.addWidget(btn_row_widget)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        apply_button_style(btn_all, btn_invert, variant="neutral")
        apply_dialog_button_box_style(buttons)
        layout.addWidget(buttons)

    def selected(self) -> list[str]:
        """已勾选部位（按 EQUIP_PART_NAMES 定序）"""
        return [
            str(cb.property("part_key"))
            for cb in self._checks
            if cb.isChecked()
        ]


class AffixCapsPanel(QWidget):
    """词条属性上限面板"""

    def __init__(self, parent=None, *, data: dict | None = None, on_changed=None):
        super().__init__(parent)
        self._data: dict = data if data is not None else {}
        self._external_data = data is not None
        self._on_changed = on_changed
        self._current_affix: str | None = None
        self._saving = False  # 防止递归保存
        #: 词条名 → [起始等级下拉, 截止等级下拉]，随词条行一起重建
        self._alias_level_combos: dict[str, list[LevelCombo]] = {}
        #: 程序化重建升级规则表期间屏蔽控件写回
        self._loading_upgrades = False
        self._init_ui()
        self._load_data()

    def _init_ui(self):
        layout = QHBoxLayout(self)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        layout.addWidget(splitter)

        # 左侧：词组列表
        left_widget = QWidget()
        left_layout = QVBoxLayout(left_widget)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.addWidget(QLabel(tr("词组类型")))

        self._affix_list = QListWidget()
        configure_navigation_list(self._affix_list, minimum_width=200)
        self._affix_list.setToolTip(tr("双击词组可重命名"))
        self._affix_list.currentRowChanged.connect(self._on_affix_changed)
        self._affix_list.itemDoubleClicked.connect(self._rename_affix)
        self._search_edit = QLineEdit()
        self._search_edit.setPlaceholderText(tr("搜索词组或词条…"))
        self._search_edit.setClearButtonEnabled(True)
        self._search_edit.textChanged.connect(self._filter_affixes)
        left_layout.addWidget(self._search_edit)
        left_layout.addWidget(self._affix_list)

        # 添加/删除词组按钮
        affix_btn_layout = QHBoxLayout()
        self._btn_add_affix = QPushButton("+" + tr('词组'))
        self._btn_add_affix.clicked.connect(self._add_affix)
        affix_btn_layout.addWidget(self._btn_add_affix)

        self._btn_del_affix = QPushButton("-" + tr('词组'))
        self._btn_del_affix.clicked.connect(self._del_affix)
        affix_btn_layout.addWidget(self._btn_del_affix)
        apply_button_style(self._btn_add_affix)
        apply_button_style(self._btn_del_affix, variant="danger")

        left_layout.addLayout(affix_btn_layout)

        splitter.addWidget(left_widget)

        # 右侧：基础属性（词组分类 → 词条名称映射）与等级属性（等级/数值 + 升级规则）
        # 拆成两个子 Tab。基础属性页内全局顺序平铺，放不下时**整页**滚动——
        # 不再给词条列表单独套滚动条，避免局部滚动与页内空白并存的割裂感。
        right_widget = QWidget()
        right_layout = QVBoxLayout(right_widget)
        right_layout.setContentsMargins(0, 0, 0, 0)

        self._sub_tabs = QTabWidget()

        # 基础属性页：整页滚动区，内容按序平铺（SetMinimumSize 让滚动范围
        # 等于内容高度，装不下才出滚动条；与 school_panel 的详情页同款做法）。
        self._base_scroll = QScrollArea()
        self._base_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._base_scroll.setWidgetResizable(True)
        self._base_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._base_scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        base_page = QWidget()
        self._base_page = base_page
        base_layout = QVBoxLayout(base_page)
        base_layout.setContentsMargins(0, 0, 0, 0)
        base_layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        self._base_scroll.setWidget(base_page)

        level_page = QWidget()
        self._level_page = level_page
        level_layout = QVBoxLayout(level_page)
        level_layout.setContentsMargins(0, 0, 0, 0)

        # ── 词组元属性紧凑卡片（分类 / 单位 / 同名叠加 / 分组 / 词条部位）──
        meta_frame = QFrame()
        meta_frame.setObjectName("affixMetaFrame")
        meta_frame.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        meta_frame.setStyleSheet(
            "QFrame#affixMetaFrame { background-color: palette(alternate-base); "
            "border-radius: 4px; padding: 4px; }"
        )
        meta_outer = QVBoxLayout(meta_frame)
        meta_outer.setContentsMargins(8, 6, 8, 6)
        meta_outer.setSpacing(6)
        meta_grid = QGridLayout()
        meta_grid.setContentsMargins(0, 0, 0, 0)
        meta_grid.setHorizontalSpacing(16)
        meta_grid.setVerticalSpacing(6)

        # (0, 0) 词组分类
        pool_cell = QHBoxLayout()
        pool_cell.setContentsMargins(0, 0, 0, 0)
        pool_cell.addWidget(QLabel(tr("词组分类")))
        self._radio_pool_normal = QRadioButton(tr("普通词组"))
        self._radio_pool_dingyin = QRadioButton(tr("定音词组"))
        self._pool_group = QButtonGroup(self)
        self._pool_group.addButton(self._radio_pool_normal)
        self._pool_group.addButton(self._radio_pool_dingyin)
        self._radio_pool_normal.setChecked(True)
        self._radio_pool_normal.toggled.connect(self._on_pool_changed)
        pool_cell.addWidget(self._radio_pool_normal)
        pool_cell.addWidget(self._radio_pool_dingyin)
        pool_cell.addStretch()
        meta_grid.addLayout(pool_cell, 0, 0)

        # (0, 1) 词组单位
        unit_cell = QHBoxLayout()
        unit_cell.setContentsMargins(0, 0, 0, 0)
        unit_cell.addWidget(QLabel(tr("词组单位")))
        self._unit_combo = AutoWidthComboBox()
        self._unit_combo.addItems(["", "%"])
        self._unit_combo.currentTextChanged.connect(self._on_unit_combo_changed)
        unit_cell.addWidget(self._unit_combo)
        unit_cell.addStretch()
        meta_grid.addLayout(unit_cell, 0, 1)

        # (1, 0) 同名叠加
        stack_cell = QHBoxLayout()
        stack_cell.setContentsMargins(0, 0, 0, 0)
        stack_cell.addWidget(QLabel(tr("同名叠加")))
        self._radio_stack_sum = QRadioButton(tr("累加"))
        self._radio_stack_max = QRadioButton(tr("取最大值"))
        self._radio_stack_max.setToolTip(tr(
            "多件装备出现同名词条时只生效数值最高的一条，"
            "例如两把剑各带一条剑武学增伤只算最高者"))
        self._stack_group = QButtonGroup(self)
        self._stack_group.addButton(self._radio_stack_sum)
        self._stack_group.addButton(self._radio_stack_max)
        self._radio_stack_sum.setChecked(True)
        self._radio_stack_sum.toggled.connect(self._on_stack_changed)
        stack_cell.addWidget(self._radio_stack_sum)
        stack_cell.addWidget(self._radio_stack_max)
        stack_cell.addStretch()
        meta_grid.addLayout(stack_cell, 1, 0)

        # (1, 1) 词条分组
        group_cell = QHBoxLayout()
        group_cell.setContentsMargins(0, 0, 0, 0)
        group_cell.addWidget(QLabel(tr("词条分组")))
        self._radio_group_off = QRadioButton(tr("不分组"))
        self._radio_group_on = QRadioButton(tr("分组"))
        self._group_mode_group = QButtonGroup(self)
        self._group_mode_group.addButton(self._radio_group_off)
        self._group_mode_group.addButton(self._radio_group_on)
        self._radio_group_off.setChecked(True)
        self._radio_group_off.toggled.connect(self._on_group_mode_changed)
        group_cell.addWidget(self._radio_group_off)
        group_cell.addWidget(self._radio_group_on)
        group_cell.addStretch()
        meta_grid.addLayout(group_cell, 1, 1)

        meta_grid.setColumnStretch(0, 1)
        meta_grid.setColumnStretch(1, 1)
        meta_outer.addLayout(meta_grid)

        # 词条部位（分类级，仅定音词组可见，隐藏时不占高度）
        self._cat_parts_frame = QWidget()
        cat_parts_layout = QHBoxLayout(self._cat_parts_frame)
        cat_parts_layout.setContentsMargins(0, 0, 0, 0)
        cat_parts_layout.addWidget(QLabel(tr("词条部位")))
        self._cat_parts_btn = QPushButton(tr("全部"))
        self._cat_parts_btn.setMinimumWidth(130)
        self._cat_parts_btn.clicked.connect(self._pick_category_parts)
        apply_button_style(self._cat_parts_btn, variant="neutral")
        cat_parts_layout.addWidget(self._cat_parts_btn)
        cat_parts_layout.addStretch()
        self._cat_parts_frame.setVisible(False)
        meta_outer.addWidget(self._cat_parts_frame)
        base_layout.addWidget(meta_frame)

        # ── 词条名称区域 ──
        self._alias_frame = QFrame()
        self._alias_frame.setStyleSheet(
            "QFrame { background-color: palette(alternate-base); border-radius: 4px; padding: 4px; }"
        )
        alias_layout = QVBoxLayout(self._alias_frame)
        alias_layout.setContentsMargins(8, 4, 8, 4)

        # 标题行
        alias_title_row = QHBoxLayout()
        alias_title_row.addWidget(QLabel(tr("词条名称（原始词条名 → 当前类别）")))
        alias_title_row.addStretch()
        self._btn_add_group = QPushButton("+" + tr('分组'))
        self._btn_add_group.setMinimumWidth(60)
        self._btn_add_group.clicked.connect(self._add_group)
        self._btn_add_group.setVisible(False)
        alias_title_row.addWidget(self._btn_add_group)
        self._btn_del_group = QPushButton("-" + tr('分组'))
        self._btn_del_group.setMinimumWidth(60)
        self._btn_del_group.clicked.connect(self._del_group)
        self._btn_del_group.setVisible(False)
        alias_title_row.addWidget(self._btn_del_group)
        self._btn_add_alias = QPushButton("+" + tr('词条名'))
        self._btn_add_alias.setMinimumWidth(70)
        self._btn_add_alias.clicked.connect(self._add_alias)
        alias_title_row.addWidget(self._btn_add_alias)
        apply_button_style(self._btn_add_group, self._btn_add_alias)
        apply_button_style(self._btn_del_group, variant="danger")
        alias_layout.addLayout(alias_title_row)

        # 不分组：词条名逐行控件容器（每行：词条名 + 归属下拉 + 删除）
        self._alias_tags_widget = QWidget()
        self._alias_tags_layout = QVBoxLayout(self._alias_tags_widget)
        self._alias_tags_layout.setContentsMargins(0, 0, 0, 0)
        self._alias_tags_layout.setSpacing(2)
        alias_layout.addWidget(self._alias_tags_widget)

        # 分组：按组 Tab 页展示词条名（双击页签重命名分组）
        self._alias_group_tabs = QTabWidget()
        self._alias_group_tabs.setVisible(False)
        self._alias_group_tabs.tabBarDoubleClicked.connect(self._rename_group)
        self._alias_group_tabs.currentChanged.connect(self._on_alias_group_tab_changed)
        alias_layout.addWidget(self._alias_group_tabs)

        base_layout.addWidget(self._alias_frame)
        # 尾 stretch：内容严格按序贴顶排列，多出来的高度全部留到底部——
        # 没有它，QVBoxLayout 会把剩余空间均摊进各行间距，把「词组分类 /
        # 词组单位 / 同名叠加」这些卡片拉成相隔很远的一串。
        base_layout.addStretch()

        self._table = QTableWidget()
        self._table.setColumnCount(3)
        self._table.setHorizontalHeaderLabels([tr("等级"), tr("上限"), tr("承音")])
        self._table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self._table.setMinimumHeight(140)
        self._table.cellChanged.connect(self._on_cell_changed)
        level_layout.addWidget(self._table, 1)

        # 底部按钮
        btn_layout = QHBoxLayout()
        btn_layout.addStretch()

        self._btn_add_level = QPushButton(tr("添加等级"))
        self._btn_add_level.clicked.connect(self._add_level)
        btn_layout.addWidget(self._btn_add_level)

        self._btn_del_level = QPushButton(tr("删除等级"))
        self._btn_del_level.clicked.connect(self._del_level)
        btn_layout.addWidget(self._btn_del_level)
        apply_button_style(self._btn_add_level)
        apply_button_style(self._btn_del_level, variant="danger")

        level_layout.addLayout(btn_layout)

        # ── 升级规则（本词组内的跨等级合并，放在最底下）──
        self._upgrade_frame = QFrame()
        self._upgrade_frame.setObjectName("affixUpgradeFrame")
        self._upgrade_frame.setStyleSheet(
            "QFrame#affixUpgradeFrame { background-color: palette(alternate-base); "
            "border-radius: 4px; padding: 4px; }"
        )
        upgrade_layout = QVBoxLayout(self._upgrade_frame)
        upgrade_layout.setContentsMargins(8, 4, 8, 4)
        upgrade_layout.setSpacing(6)
        upgrade_header = QHBoxLayout()
        upgrade_header.addWidget(QLabel(tr("升级规则")))
        upgrade_hint = QLabel(tr(
            "装备从起始等级（或更低）升到目标等级（或更高）时，"
            "原词条自动变成目标词条；只影响升级投影，不改真实扫描结果"))
        upgrade_hint.setStyleSheet("color: palette(mid);")
        upgrade_header.addWidget(upgrade_hint, 1)
        self._btn_add_upgrade = QPushButton("+" + tr('规则'))
        self._btn_add_upgrade.setMinimumWidth(70)
        self._btn_add_upgrade.clicked.connect(self._add_upgrade_rule)
        apply_button_style(self._btn_add_upgrade)
        upgrade_header.addWidget(self._btn_add_upgrade)
        self._btn_del_upgrade = QPushButton("-" + tr('规则'))
        self._btn_del_upgrade.setMinimumWidth(70)
        self._btn_del_upgrade.clicked.connect(self._del_upgrade_rule)
        apply_button_style(self._btn_del_upgrade, variant="danger")
        upgrade_header.addWidget(self._btn_del_upgrade)
        upgrade_layout.addLayout(upgrade_header)

        self._upgrade_table = QTableWidget(0, 4)
        self._upgrade_table.setHorizontalHeaderLabels(
            [tr("起始等级"), tr("目标等级"), tr("原词条"), tr("目标词条")])
        self._upgrade_table.verticalHeader().setVisible(False)
        upgrade_header_view = self._upgrade_table.horizontalHeader()
        # 两个等级列贴内容；原词条与目标词条平分剩余宽度——只让原词条吃
        # 全部剩余会让目标词条被压到内容宽，升级关系看起来一头宽一头窄。
        for column in (0, 1):
            upgrade_header_view.setSectionResizeMode(
                column, QHeaderView.ResizeMode.ResizeToContents)
        for column in (2, 3):
            upgrade_header_view.setSectionResizeMode(
                column, QHeaderView.ResizeMode.Stretch)
        self._upgrade_table.setEditTriggers(
            QTableWidget.EditTrigger.NoEditTriggers)
        self._upgrade_table.setSelectionBehavior(
            QTableWidget.SelectionBehavior.SelectRows)
        self._upgrade_table.setMaximumHeight(160)
        upgrade_layout.addWidget(self._upgrade_table)
        level_layout.addWidget(self._upgrade_frame)

        # 组装两个子 Tab：基础属性页是整页滚动区，等级属性页吃剩余高度的是等级表
        self._sub_tabs.addTab(self._base_scroll, tr("基础属性"))
        self._sub_tabs.addTab(level_page, tr("等级属性"))
        right_layout.addWidget(self._sub_tabs)

        splitter.addWidget(right_widget)

        splitter.setChildrenCollapsible(False)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([220, 650])

    def _load_data(self):
        """从 YAML 加载数据"""
        if not self._external_data:
            try:
                from ...core.config.game_config_files import load_game_config
                self._data = load_game_config()
            except Exception as e:
                logger.error(f"加载配置失败: {e}")
                self._data = {"base_attrs": {}, "affix_caps": {}}
        if not self._data:
            self._data = {"base_attrs": {}, "affix_caps": {}}

        # 填充词条列表
        self._affix_list.clear()
        affix_caps = self._data.get("affix_caps", {})
        for affix_name in affix_caps.keys():
            self._affix_list.addItem(affix_name)

        if self._affix_list.count() > 0:
            self._affix_list.setCurrentRow(0)
        self._filter_affixes(self._search_edit.text())

    def _filter_affixes(self, text: str) -> None:
        """按词组名或组内任意词条别名过滤左侧词组列表。"""
        query = text.strip().lower()
        affix_caps = self._data.get("affix_caps") or {}
        for row in range(self._affix_list.count()):
            item = self._affix_list.item(row)
            if item is None:
                continue
            name = item.text()
            if not query or query in name.lower():
                item.setHidden(False)
                continue
            raw_aliases = (affix_caps.get(name) or {}).get("_aliases")
            if isinstance(raw_aliases, dict):
                aliases = [
                    str(a) for group in raw_aliases.values()
                    if isinstance(group, list) for a in group
                ]
            elif isinstance(raw_aliases, list):
                aliases = [str(a) for a in raw_aliases]
            else:
                aliases = []
            matched = any(query in alias.lower() for alias in aliases)
            item.setHidden(not matched)

    def _on_affix_changed(self, row: int):
        """切换词组时更新表格、别名与删除按钮可用性"""
        affix_caps = self._data.get("affix_caps", {})
        affix_names = list(affix_caps.keys())
        picked = affix_names[row] if 0 <= row < len(affix_names) else None
        ok, hint = deletable(
            picked, factory_dict_keys(_ATTRS_REL, "affix_caps"), hint=READONLY_HINT)
        self._btn_del_affix.setEnabled(picked is not None and ok)
        self._btn_del_affix.setToolTip(hint)

        if row < 0 or row >= len(affix_names):
            self._current_affix = None
            self._table.setRowCount(0)
            self._refresh_pool_radios()
            self._refresh_unit_combo()
            self._refresh_stack_radios()
            self._refresh_group_radios()
            self._refresh_alias_tags()
            self._refresh_category_parts()
            return

        self._current_affix = affix_names[row]
        self._refresh_pool_radios()
        self._refresh_unit_combo()
        self._refresh_stack_radios()
        self._refresh_group_radios()
        self._refresh_table()
        self._refresh_alias_tags()
        self._refresh_category_parts()

    def _refresh_table(self):
        """刷新表格内容"""
        # 定音词组不受承音限制，直接隐藏承音列（无论是否有等级数据）
        self._table.setColumnHidden(2, self._is_dingyin())

        if not self._current_affix:
            self._table.setRowCount(0)
            return

        affix_caps = self._data.get("affix_caps", {})
        level_data = affix_caps.get(self._current_affix, {})

        if not level_data:
            self._table.setRowCount(0)
            return

        # 按等级排序（跳过 _aliases 等内部字段）
        levels = sorted(
            [k for k in level_data.keys() if not str(k).startswith("_") and str(k).isdigit()],
            key=lambda x: int(x),
            reverse=True
        )
        self._table.setRowCount(len(levels))

        # 阻止 cellChanged 信号触发保存
        self._saving = True

        for row, level in enumerate(levels):
            entry = level_data[level]
            cap = entry.get("cap", 0)
            chengyin = entry.get("chengyin")
            # 缺失时只作展示默认值，用户改过或保存后即为原值
            if not isinstance(chengyin, (int, float)) or isinstance(chengyin, bool):
                chengyin = derive_chengyin_cap(cap)

            # 等级（下拉选择）
            level_combo = LevelCombo(allow_empty=False)
            level_combo.set_level(int(level) if str(level).isdigit() else None)
            level_combo.currentIndexChanged.connect(lambda _v, r=row: self._on_cell_changed(r, 0))
            self._table.setCellWidget(row, 0, level_combo)

            # 上限（可编辑）
            cap_item = QTableWidgetItem(str(cap))
            self._table.setItem(row, 1, cap_item)

            # 承音（可编辑：游戏里的实际承音上限）
            chengyin_item = QTableWidgetItem(str(chengyin))
            chengyin_item.setToolTip(tr(
                "游戏内该等级的承音上限，按游戏显示填写；"
                "新建等级时先按上限×94% 给出默认值"))
            self._table.setItem(row, 2, chengyin_item)

        self._saving = False
        self._sync_level_combo_exclusions()

    def _used_levels(self, exclude_row: int | None = None) -> set[int]:
        """收集当前表格中已占用的等级集合。"""
        used: set[int] = set()
        for r in range(self._table.rowCount()):
            if exclude_row is not None and r == exclude_row:
                continue
            combo = self._table.cellWidget(r, 0)
            if isinstance(combo, LevelCombo):
                lv = combo.get_level()
                if lv is not None:
                    used.add(lv)
        return used

    def _sync_level_combo_exclusions(self) -> None:
        """同步各行等级下拉框的排除列表，避免重复选择已有等级。"""
        for r in range(self._table.rowCount()):
            combo = self._table.cellWidget(r, 0)
            if isinstance(combo, LevelCombo):
                combo.set_excluded_levels(self._used_levels(exclude_row=r))

    def _on_cell_changed(self, row: int, col: int):
        """单元格改变时自动保存（等级、上限、承音列）"""
        if self._saving:
            return
        if col not in (0, 1, 2):
            return
        if col == 0:
            self._sync_level_combo_exclusions()
        if col == 1:
            # 填完上限先给承音一个默认值；承音列已有值则不动
            self._fill_default_chengyin(row)
        self._sync_table_to_data()
        self._save_data()

    def _fill_default_chengyin(self, row: int):
        """承音列为空时按上限×94% 填默认值，显式填写值优先。"""
        cap_item = self._table.item(row, 1)
        chengyin_item = self._table.item(row, 2)
        if not cap_item or not chengyin_item or chengyin_item.text().strip():
            return
        try:
            cap = float(cap_item.text())
        except ValueError:
            return
        self._saving = True
        try:
            chengyin_item.setText(str(derive_chengyin_cap(cap)))
        finally:
            self._saving = False

    def _on_unit_combo_changed(self, text: str):
        """词组单位下拉改变时保存到 _unit 字段"""
        if self._saving or not self._current_affix:
            return
        affix_caps = self._data.get("affix_caps", {})
        category_data = affix_caps.setdefault(self._current_affix, {})
        if text:
            category_data["_unit"] = text
        else:
            category_data.pop("_unit", None)
        self._save_data()

    def _add_affix(self):
        """添加新词组"""
        name, ok = QInputDialog.getText(self, tr("添加词组"), tr_label('词组名称'))
        if not ok or not name:
            return

        name = name.strip()
        if not name:
            return

        affix_caps = self._data.setdefault("affix_caps", {})
        if name in affix_caps:
            QMessageBox.warning(self, tr("重复"), tr("词组 '{name}' 已存在").format(name=name))
            return

        affix_caps[name] = {}
        self._affix_list.addItem(name)
        self._affix_list.setCurrentRow(self._affix_list.count() - 1)
        self._save_data()

    def _rename_affix(self, item):
        """双击词组类别重命名（保留在 YAML 中的键顺序）"""
        old = item.text()
        name, ok = QInputDialog.getText(self, tr("重命名词组"), tr_label('词组名称'), text=old)
        if not ok or not name:
            return
        name = name.strip()
        if not name or name == old:
            return

        affix_caps = self._data.get("affix_caps", {})
        if name in affix_caps:
            QMessageBox.warning(self, tr("重复"), tr("词组 '{name}' 已存在").format(name=name))
            return

        # 保序重建 dict，只替换键名
        self._data["affix_caps"] = {
            (name if k == old else k): v for k, v in affix_caps.items()
        }
        if self._current_affix == old:
            self._current_affix = name
        item.setText(name)
        self._save_data()

    def _del_affix(self):
        """删除当前词组"""
        if not self._current_affix:
            return

        reply = QMessageBox.question(
            self, tr("确认删除"),
            tr("确定要删除词组 '{name}' 吗？").format(name=self._current_affix),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        affix_caps = self._data.get("affix_caps", {})
        if self._current_affix in affix_caps:
            del affix_caps[self._current_affix]

        # 刷新列表
        current_row = self._affix_list.currentRow()
        self._affix_list.takeItem(current_row)
        self._current_affix = None
        self._table.setRowCount(0)
        self._save_data()

    def _add_level(self):
        """添加新空行"""
        if not self._current_affix:
            return
        used = self._used_levels()
        from lvjiang.apps.yysls.core.config import get_game_config
        configs = get_game_config().get_level_configs()
        if configs and all(c.level in used for c in configs):
            QMessageBox.information(
                self, tr("提示"), tr("当前词组已添加全部可选等级")
            )
            return

        # 插入空行，等级列用下拉选择（排除已存在的等级）
        row = self._table.rowCount()
        self._table.insertRow(row)

        # 等级列用下拉选择（允许空，用户可选择）
        level_combo = LevelCombo(allow_empty=True, exclude_levels=used)
        level_combo.currentIndexChanged.connect(lambda _v, r=row: self._on_cell_changed(r, 0))
        self._table.setCellWidget(row, 0, level_combo)

        # 上限列留空
        cap_item = QTableWidgetItem("")
        self._table.setItem(row, 1, cap_item)

        # 承音列留空：填完上限后自动按 94% 给默认值，可改
        chengyin_item = QTableWidgetItem("")
        self._table.setItem(row, 2, chengyin_item)

    def _del_level(self):
        """删除当前选中的等级"""
        row = self._table.currentRow()
        if row < 0:
            QMessageBox.information(self, tr("提示"), tr("请先选择要删除的等级"))
            return

        level_combo = self._table.cellWidget(row, 0)
        if not isinstance(level_combo, LevelCombo):
            return

        level = level_combo.get_level()
        if level is None:
            # 空行直接删除
            self._table.removeRow(row)
            self._sync_level_combo_exclusions()
            return

        reply = QMessageBox.question(
            self, tr("确认删除"),
            tr("确定要删除等级 {level} 吗？").format(level=level),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        affix_caps = self._data.get("affix_caps", {})
        level_caps = affix_caps.get(self._current_affix, {})
        if level in level_caps:
            del level_caps[level]
            self._refresh_table()
            self._save_data()
        else:
            # 空行直接删除
            self._table.removeRow(row)
            self._sync_level_combo_exclusions()

    def _sync_table_to_data(self):
        """将表格数据同步回 _data"""
        if not self._current_affix:
            return

        affix_caps = self._data.setdefault("affix_caps", {})
        level_caps = affix_caps.setdefault(self._current_affix, {})

        # 保留 _aliases / _pool / _unit 等内部字段，只清除等级数据
        internal = {k: v for k, v in level_caps.items() if str(k).startswith("_")}
        level_caps.clear()
        level_caps.update(internal)

        for row in range(self._table.rowCount()):
            level_combo = self._table.cellWidget(row, 0)
            cap_item = self._table.item(row, 1)
            chengyin_item = self._table.item(row, 2)

            if not isinstance(level_combo, LevelCombo) or not cap_item:
                continue

            level = level_combo.get_level()
            if level is None:
                continue  # 跳过未选择等级的行

            cap_text = cap_item.text().strip()
            if not cap_text:
                continue

            try:
                cap = _as_config_number(cap_text)
            except ValueError:
                continue
            entry: dict = {"cap": cap}
            chengyin_text = chengyin_item.text().strip() if chengyin_item else ""
            try:
                chengyin = _as_config_number(chengyin_text) if chengyin_text else None
            except ValueError:
                chengyin = None
            # 定音词组不受承音限制，不落 chengyin；普通词组承音缺省按 94% 派生
            if not self._is_dingyin():
                entry["chengyin"] = (
                    chengyin if chengyin is not None else derive_chengyin_cap(cap))
            level_caps[level] = entry

    def _save_data(self):
        """保存数据到 YAML"""
        if self._on_changed is not None:
            self._on_changed()
            return
        try:
            from ...core.config.game_config_files import save_game_config
            save_game_config(self._data)
            logger.debug(f"配置已保存: {_ATTRS_REL}")
            # 刷新 GameConfigManager 单例
            from lvjiang.apps.yysls.core.config import get_game_config
            manager = get_game_config()
            manager._load()
        except Exception as e:
            logger.error(f"保存失败: {e}")

    # ── 别名管理 ──────────────────────────────────────────────

    def _is_dingyin(self) -> bool:
        """当前词组是否定音词组"""
        if not self._current_affix:
            return False
        affix_caps = self._data.get("affix_caps", {})
        category_data = affix_caps.get(self._current_affix, {})
        return isinstance(category_data, dict) and category_data.get("_pool") == _POOL_DINGYIN

    def _refresh_pool_radios(self):
        """刷新词组分类单选框状态"""
        self._saving = True
        is_dingyin = self._is_dingyin()
        self._radio_pool_dingyin.setChecked(is_dingyin)
        self._radio_pool_normal.setChecked(not is_dingyin)
        has_affix = self._current_affix is not None
        self._radio_pool_normal.setEnabled(has_affix)
        self._radio_pool_dingyin.setEnabled(has_affix)
        self._saving = False

    def _on_pool_changed(self):
        """词组分类切换时保存并刷新承音列显隐"""
        if self._saving or not self._current_affix:
            return
        affix_caps = self._data.get("affix_caps", {})
        category_data = affix_caps.setdefault(self._current_affix, {})
        if self._radio_pool_dingyin.isChecked():
            category_data["_pool"] = _POOL_DINGYIN
        else:
            category_data.pop("_pool", None)  # 普通词组为缺省，不写字段
        self._refresh_table()
        self._save_data()

    def _refresh_stack_radios(self):
        """刷新同名叠加单选框状态"""
        self._saving = True
        is_max = False
        if self._current_affix:
            affix_caps = self._data.get("affix_caps", {})
            category_data = affix_caps.get(self._current_affix, {})
            is_max = (isinstance(category_data, dict)
                      and category_data.get("_stack") == STACK_MAX)
        self._radio_stack_max.setChecked(is_max)
        self._radio_stack_sum.setChecked(not is_max)
        has_affix = self._current_affix is not None
        self._radio_stack_sum.setEnabled(has_affix)
        self._radio_stack_max.setEnabled(has_affix)
        self._saving = False

    def _on_stack_changed(self):
        """同名叠加方式切换时保存到 _stack 字段（累加为缺省，不写字段）"""
        if self._saving or not self._current_affix:
            return
        affix_caps = self._data.get("affix_caps", {})
        category_data = affix_caps.setdefault(self._current_affix, {})
        if self._radio_stack_max.isChecked():
            category_data["_stack"] = STACK_MAX
        else:
            category_data.pop("_stack", None)
        self._save_data()

    def _refresh_unit_combo(self):
        """刷新词组单位下拉框状态"""
        self._saving = True
        if not self._current_affix:
            self._unit_combo.setCurrentText("")
            self._unit_combo.setEnabled(False)
        else:
            affix_caps = self._data.get("affix_caps", {})
            category_data = affix_caps.get(self._current_affix, {})
            unit = category_data.get("_unit", "") if isinstance(category_data, dict) else ""
            self._unit_combo.setCurrentText(unit)
            self._unit_combo.setEnabled(True)
        self._saving = False

    def _refresh_group_radios(self):
        """刷新词条分组单选框状态，并同步分组按钮可见性"""
        self._saving = True
        grouped = self._is_grouped()
        self._radio_group_on.setChecked(grouped)
        self._radio_group_off.setChecked(not grouped)
        has_affix = self._current_affix is not None
        self._radio_group_off.setEnabled(has_affix)
        self._radio_group_on.setEnabled(has_affix)
        self._btn_add_group.setVisible(grouped)
        self._btn_del_group.setVisible(grouped)
        self._saving = False

    def _on_group_mode_changed(self):
        """词条分组切换：_aliases 在 list（不分组）与 dict（分组）间互转，同步写 _group 字段"""
        if self._saving or not self._current_affix:
            return
        affix_caps = self._data.get("affix_caps", {})
        category_data = affix_caps.setdefault(self._current_affix, {})
        raw = category_data.get("_aliases", [])
        if self._radio_group_on.isChecked():
            # 开启分组：已有词条名归入默认组
            if not isinstance(raw, dict):
                aliases = raw if isinstance(raw, list) else []
                category_data["_aliases"] = {tr("默认"): aliases} if aliases else {}
            category_data["_group"] = True
        else:
            # 关闭分组：拍平所有组内词条名
            if isinstance(raw, dict):
                flat = [n for names in raw.values() if isinstance(names, list) for n in names]
                if flat:
                    category_data["_aliases"] = flat
                else:
                    category_data.pop("_aliases", None)
            category_data.pop("_group", None)
        self._refresh_group_radios()
        self._refresh_alias_tags()
        self._save_data()

    # ── 分类级词条部位 ────────────────────────────────────────────

    def _refresh_category_parts(self):
        """刷新分类级词条部位按钮：仅定音词组显示"""
        is_dingyin = self._is_dingyin()
        self._cat_parts_frame.setVisible(is_dingyin and self._current_affix is not None)
        if not is_dingyin or not self._current_affix:
            return
        parts = self._get_category_parts()
        self._cat_parts_btn.setText(self._format_parts(parts))

    def _get_category_parts(self) -> list[str]:
        """读取当前分类的 _parts 字段（未配置 = 全部七部位）"""
        if not self._current_affix:
            return list(EQUIP_PART_NAMES)
        affix_caps = self._data.get("affix_caps", {})
        category_data = affix_caps.get(self._current_affix, {})
        parts = category_data.get("_parts") if isinstance(category_data, dict) else None
        if isinstance(parts, list) and parts:
            normalized = {normalize_equip_part(part) for part in parts}
            return [part for part in EQUIP_PART_NAMES if part in normalized]
        return list(EQUIP_PART_NAMES)

    def _pick_category_parts(self):
        """弹出部位多选对话框，设置当前分类的 _parts"""
        if not self._current_affix:
            return
        current = self._get_category_parts()
        dlg = _PartsDialog(current, self)
        if not dlg.exec():
            return
        parts = dlg.selected()
        affix_caps = self._data.get("affix_caps", {})
        category_data = affix_caps.setdefault(self._current_affix, {})
        if not parts or len(parts) >= len(EQUIP_PART_NAMES):
            # 全选 = 不限部位，移除 _parts 字段
            category_data.pop("_parts", None)
            self._cat_parts_btn.setText(tr("全部"))
        else:
            category_data["_parts"] = parts
            self._cat_parts_btn.setText(self._format_parts(parts))
        self._save_data()

    def _add_group(self):
        """添加词条分组"""
        if not self._current_affix or not self._is_grouped():
            return
        name, ok = QInputDialog.getText(self, tr("添加分组"), tr_label('分组名称'))
        if not ok or not name:
            return
        name = name.strip()
        if not name:
            return
        affix_caps = self._data.get("affix_caps", {})
        category_data = affix_caps.setdefault(self._current_affix, {})
        groups = category_data.setdefault("_aliases", {})
        if not isinstance(groups, dict):
            return
        if name in groups:
            QMessageBox.warning(self, tr("重复"), tr("分组 '{name}' 已存在").format(name=name))
            return
        groups[name] = []
        self._refresh_alias_tags()
        self._alias_group_tabs.setCurrentIndex(self._alias_group_tabs.count() - 1)
        self._save_data()

    def _rename_group(self, index: int):
        """双击分组页签重命名（保序替换 _aliases dict 键名）"""
        if index < 0 or not self._current_affix:
            return
        old = self._alias_group_tabs.tabText(index)
        name, ok = QInputDialog.getText(self, tr("重命名分组"), tr_label('分组名称'), text=old)
        if not ok or not name:
            return
        name = name.strip()
        if not name or name == old:
            return

        affix_caps = self._data.get("affix_caps", {})
        category_data = affix_caps.get(self._current_affix, {})
        raw = category_data.get("_aliases", {})
        if not isinstance(raw, dict) or old not in raw:
            return
        if name in raw:
            QMessageBox.warning(self, tr("重复"), tr("分组 '{name}' 已存在").format(name=name))
            return

        category_data["_aliases"] = {
            (name if g == old else g): v for g, v in raw.items()
        }
        self._alias_group_tabs.setTabText(index, name)
        self._save_data()

    def _del_group(self):
        """删除当前分组（连同组内词条名）"""
        if not self._current_affix or not self._is_grouped():
            return
        index = self._alias_group_tabs.currentIndex()
        if index < 0:
            return
        group_name = self._alias_group_tabs.tabText(index)
        count = len(self._get_alias_groups().get(group_name, []))
        reply = QMessageBox.question(
            self, tr("确认删除"),
            f"确定要删除分组 '{group_name}'（含 {count} 个词条名）吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        affix_caps = self._data.get("affix_caps", {})
        category_data = affix_caps.get(self._current_affix, {})
        raw = category_data.get("_aliases", {})
        if isinstance(raw, dict) and group_name in raw:
            del raw[group_name]
            self._refresh_alias_tags()
            self._save_data()

    def _get_raw_aliases(self):
        """获取当前类别的 _aliases 原始字段（list=不分组 / dict=分组）"""
        if not self._current_affix:
            return []
        affix_caps = self._data.get("affix_caps", {})
        category_data = affix_caps.get(self._current_affix, {})
        return category_data.get("_aliases", []) if isinstance(category_data, dict) else []

    def _is_grouped(self) -> bool:
        """当前词组的词条名称是否分组"""
        if not self._current_affix:
            return False
        affix_caps = self._data.get("affix_caps", {})
        category_data = affix_caps.get(self._current_affix, {})
        if not isinstance(category_data, dict):
            return False
        return bool(category_data.get("_group", False))

    def _get_alias_groups(self) -> dict[str, list[str]]:
        """获取当前类别的词条分组（组名 → 词条名列表）"""
        raw = self._get_raw_aliases()
        if not isinstance(raw, dict):
            return {}
        return {g: names for g, names in raw.items() if isinstance(names, list)}

    def _get_aliases(self) -> list[str]:
        """获取当前类别的全部词条名（分组时拍平所有组）"""
        raw = self._get_raw_aliases()
        if isinstance(raw, dict):
            return [n for names in raw.values() if isinstance(names, list) for n in names]
        return raw if isinstance(raw, list) else []

    def _refresh_alias_tags(self):
        """刷新词条名称显示（不分组=流式标签 / 分组=Tab 页）"""
        # 旧行连同它的等级下拉一起作废：留着会在切换词组后写回上一个词组。
        self._alias_level_combos.clear()
        self._refresh_upgrade_rules()
        grouped = self._is_grouped()
        self._alias_tags_widget.setVisible(not grouped)
        self._alias_group_tabs.setVisible(grouped)

        # 清空现有标签
        while self._alias_tags_layout.count():
            item = self._alias_tags_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        if grouped:
            self._rebuild_group_tabs()
        else:
            aliases = self._get_aliases()
            levels = self._load_sorted_levels()
            self._alias_tags_widget.setUpdatesEnabled(False)
            try:
                for alias in aliases:
                    self._alias_tags_layout.addWidget(
                        self._create_alias_row(alias, levels=levels)
                    )

                # 无词条名时显示提示
                if not aliases:
                    hint = QLabel(tr("（无词条名，点击 '+ 词条名' 添加）"))
                    hint.setStyleSheet("color: palette(mid); font-size: 12px;")
                    self._alias_tags_layout.addWidget(hint)
            finally:
                self._alias_tags_widget.setUpdatesEnabled(True)

    @staticmethod
    def _load_sorted_levels() -> list[int]:
        from lvjiang.apps.yysls.core.config import get_game_config
        return sorted(
            [c.level for c in get_game_config().get_level_configs()],
            reverse=True,
        )

    def _rebuild_group_tabs(self):
        """重建分组 Tab 页（仅立即可见页同步构建，其余分组页切到时懒加载）。"""
        prev_index = self._alias_group_tabs.currentIndex()
        prev_name = self._alias_group_tabs.tabText(prev_index) if prev_index >= 0 else None

        self._alias_group_tabs.blockSignals(True)
        try:
            while self._alias_group_tabs.count():
                page = self._alias_group_tabs.widget(0)
                self._alias_group_tabs.removeTab(0)
                page.deleteLater()

            for group_name in self._get_alias_groups().keys():
                page = QWidget()
                page.setProperty("_alias_group_populated", False)
                self._alias_group_tabs.addTab(page, group_name)

            target_idx = 0 if self._alias_group_tabs.count() > 0 else -1
            if prev_name:
                for i in range(self._alias_group_tabs.count()):
                    if self._alias_group_tabs.tabText(i) == prev_name:
                        target_idx = i
                        break
            if target_idx >= 0:
                self._alias_group_tabs.setCurrentIndex(target_idx)
        finally:
            self._alias_group_tabs.blockSignals(False)

        if self._alias_group_tabs.currentIndex() >= 0:
            self._ensure_group_tab_populated(self._alias_group_tabs.currentIndex())

    def _on_alias_group_tab_changed(self, index: int) -> None:
        self._ensure_group_tab_populated(index)

    def _ensure_group_tab_populated(self, index: int) -> None:
        if index < 0 or not self._current_affix or not self._is_grouped():
            return
        page = self._alias_group_tabs.widget(index)
        if page is None or page.property("_alias_group_populated"):
            return
        page.setProperty("_alias_group_populated", True)

        group_name = self._alias_group_tabs.tabText(index)
        names = self._get_alias_groups().get(group_name, [])
        levels = self._load_sorted_levels()

        page.setUpdatesEnabled(False)
        try:
            rows = QVBoxLayout(page)
            rows.setContentsMargins(0, 0, 0, 0)
            rows.setSpacing(2)
            for alias in names:
                rows.addWidget(self._create_alias_row(alias, levels=levels))
            if not names:
                hint = QLabel(tr("（无词条名，点击 '+ 词条名' 添加）"))
                hint.setStyleSheet("color: palette(mid); font-size: 12px;")
                rows.addWidget(hint)
            rows.addStretch()
        finally:
            page.setUpdatesEnabled(True)

    def _create_alias_row(self, alias: str, *, levels: list[int] | None = None) -> QWidget:
        """创建单行词条名控件（词条名双击重命名 + 归属下拉 + 部位按钮 + 删除）"""
        row = QWidget()
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(2, 1, 2, 1)
        row_layout.setSpacing(6)

        # 词条名（双击重命名）
        name_widget = _AliasTag(alias, self._rename_alias)
        name_widget.setMinimumWidth(160)
        name_widget.setStyleSheet(
            "QWidget { background-color: palette(midlight); border-radius: 3px; }"
        )
        name_layout = QHBoxLayout(name_widget)
        name_layout.setContentsMargins(6, 2, 6, 2)
        label = QLabel(alias)
        label.setStyleSheet("background: transparent; font-size: 12px;")
        name_layout.addWidget(label)
        name_layout.addStretch()
        row_layout.addWidget(name_widget)

        # 归属下拉（空串 + 5 类；定音词组禁用并置空）
        combo = AutoWidthComboBox()
        combo.addItem("", "")
        for category in AFFIX_CATEGORY_NAMES:
            combo.addItem(domain_label(category), category)
        fit_combo_to_contents(combo, minimum=90)
        if self._is_dingyin():
            combo.setCurrentIndex(0)
            combo.setEnabled(False)
        else:
            combo.setCurrentIndex(max(
                combo.findData(self._get_affix_category(alias)), 0))
            combo.currentIndexChanged.connect(
                lambda _index, a=alias, c=combo:
                self._on_category_changed(a, str(c.currentData() or "")))
        row_layout.addWidget(combo)

        # 外部简称（毕业率 Excel 等外部系统严格按此匹配）
        aliases = self._get_external_aliases(alias)
        alias_btn = QPushButton(" / ".join(aliases) if aliases else tr("别名"))
        alias_btn.setMinimumWidth(150)
        alias_btn.clicked.connect(
            lambda _c, a=alias, b=alias_btn: self._edit_external_aliases(a, b))
        apply_button_style(alias_btn, variant="neutral")
        row_layout.addWidget(alias_btn)

        # 词条部位（点击弹七部位多选；全选展示「全部」；仅普通词组启用）
        parts_btn = QPushButton(self._format_parts(self._get_affix_parts(alias)))
        parts_btn.setMinimumWidth(130)
        apply_button_style(parts_btn, variant="neutral")
        if self._is_dingyin():
            # 定音词组：显示分类级部位，但不可单独编辑
            parts_btn.setText(self._format_parts(self._get_category_parts()))
            parts_btn.setEnabled(False)
        else:
            parts_btn.clicked.connect(
                lambda _c, a=alias, b=parts_btn: self._pick_affix_parts(a, b))
        row_layout.addWidget(parts_btn)

        # 生效等级范围（不填即不限）。新赛季移除的词条在这里填截止等级，
        # 而不是从词组里删掉——低等阶装备上它仍然合法，OCR 也仍会扫到。
        level_range = self._get_alias_levels(alias)
        for index, value in (
            (0, level_range.from_level),
            (1, level_range.through_level),
        ):
            combo = LevelCombo(allow_empty=True, empty_label=tr("不限"), levels=levels)
            combo.setToolTip(
                tr("生效起始等级") if index == 0 else tr("生效截止等级"))
            combo.set_level(value or None)
            combo.currentIndexChanged.connect(
                lambda _i, a=alias: self._on_alias_levels_changed(a))
            combo.setMinimumWidth(78)
            row_layout.addWidget(combo)
            self._alias_level_combos.setdefault(alias, []).append(combo)

        row_layout.addStretch()

        # 删除按钮
        del_btn = QPushButton("×")
        del_btn.setFixedSize(16, 16)
        del_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; color: palette(mid); "
            "font-weight: bold; font-size: 14px; padding: 0; }"
            "QPushButton:hover { color: #c00; }"
        )
        del_btn.clicked.connect(lambda: self._remove_alias(alias))
        row_layout.addWidget(del_btn)

        return row

    def _get_affix_category(self, alias: str) -> str:
        """从 self._data['affix_categories'] 反查词条归属（无归属返回空串）"""
        categories = self._data.get("affix_categories") or {}
        for cat, names in categories.items():
            if isinstance(names, list) and alias in names:
                return cat
        return ""

    def _get_affix_parts(self, alias: str) -> list[str]:
        """从 self._data['affix_parts'] 读词条部位（未配置 = 全部位）"""
        parts = (self._data.get("affix_parts") or {}).get(alias)
        if isinstance(parts, list):
            normalized = {normalize_equip_part(part) for part in parts}
            valid = [part for part in EQUIP_PART_NAMES if part in normalized]
            if valid:
                return valid
        return list(EQUIP_PART_NAMES)

    def _get_external_aliases(self, affix_name: str) -> list[str]:
        """读取具体词条的多个外部简称。"""
        aliases = (self._data.get("affix_aliases") or {}).get(affix_name)
        if not isinstance(aliases, list):
            return []
        return [str(value) for value in aliases if str(value).strip()]

    def _edit_external_aliases(self, affix_name: str, btn: QPushButton):
        """编辑具体词条的外部简称，一行一个。"""
        current = "\n".join(self._get_external_aliases(affix_name))
        text, ok = QInputDialog.getMultiLineText(
            self, tr("编辑别名"), tr_label('别名（每行一个）'), current,
        )
        if not ok:
            return
        aliases = list(dict.fromkeys(
            line.strip() for line in text.splitlines() if line.strip()
        ))
        mapping = self._data.setdefault("affix_aliases", {})
        if aliases:
            mapping[affix_name] = aliases
        else:
            mapping.pop(affix_name, None)
            if not mapping:
                self._data.pop("affix_aliases", None)
        btn.setText(" / ".join(aliases) if aliases else tr("别名"))
        self._save_data()

    @staticmethod
    def _format_parts(parts: list[str]) -> str:
        """部位按钮文本：全选展示「全部」，>=5 个展示「非 XX/XX」（未选），否则 / 拼接"""
        all_parts = list(EQUIP_PART_NAMES)
        if len(parts) >= len(all_parts):
            return tr("全部")
        if len(parts) >= 5:
            excluded = [p for p in all_parts if p not in parts]
            return tr("非 ") + "/".join(domain_label(part) for part in excluded)
        return "/".join(domain_label(part) for part in parts)

    def _pick_affix_parts(self, alias: str, btn: QPushButton):
        """弹部位多选对话框；全选（或全不选）视为不限部位，不落盘"""
        dlg = _PartsDialog(self._get_affix_parts(alias), self)
        if not dlg.exec():
            return
        parts = dlg.selected()
        if not parts or len(parts) >= len(EQUIP_PART_NAMES):
            self._drop_affix_parts(alias)
            btn.setText(tr("全部"))
        else:
            self._data.setdefault("affix_parts", {})[alias] = parts
            btn.setText(self._format_parts(parts))
        self._save_data()

    # ── 升级规则 ──────────────────────────────────────────

    def _upgrade_rules_raw(self) -> list[dict]:
        """当前词组的 ``_upgrades`` 原始列表（不存在则空列表）"""
        category_data = (self._data.get("affix_caps") or {}).get(
            self._current_affix)
        if not isinstance(category_data, dict):
            return []
        rules = category_data.get("_upgrades")
        return [r for r in rules if isinstance(r, dict)] if isinstance(
            rules, list) else []

    def _refresh_upgrade_rules(self):
        """按当前词组重建升级规则表。

        原词条是多选：N→1 是常态（单体、群体一起并成全奇术），一条规则列出
        全部来源才看得出这是一次合并。
        """
        self._upgrade_frame.setVisible(bool(self._current_affix))
        if not self._current_affix:
            return
        self._loading_upgrades = True
        try:
            rules = self._upgrade_rules_raw()
            aliases = self._all_aliases()
            self._upgrade_table.setRowCount(len(rules))
            for row, rule in enumerate(rules):
                for column, key in ((0, "from_level"), (1, "to_level")):
                    combo = LevelCombo(allow_empty=True,
                                       empty_label=tr("未设置"))
                    raw = rule.get(key)
                    combo.set_level(raw if isinstance(raw, int) else None)
                    combo.currentIndexChanged.connect(
                        lambda _i, r=row: self._on_upgrade_changed(r))
                    self._upgrade_table.setCellWidget(row, column, combo)

                sources = self._rule_sources(rule)
                from_btn = QPushButton(
                    " / ".join(sources) if sources else tr("选择原词条"))
                apply_button_style(from_btn, variant="neutral")
                from_btn.clicked.connect(
                    lambda _c, r=row: self._pick_upgrade_sources(r))
                self._upgrade_table.setCellWidget(row, 2, from_btn)

                to_combo = AutoWidthComboBox()
                to_combo.addItem(tr("（未选择）"), "")
                for alias in aliases:
                    to_combo.addItem(alias, alias)
                to_combo.setCurrentIndex(
                    max(to_combo.findData(str(rule.get("to") or "")), 0))
                to_combo.currentIndexChanged.connect(
                    lambda _i, r=row: self._on_upgrade_changed(r))
                self._upgrade_table.setCellWidget(row, 3, to_combo)
        finally:
            self._loading_upgrades = False

    def _all_aliases(self) -> list[str]:
        """当前词组的全部词条名（分组词组把各组拼起来）"""
        if self._is_grouped():
            return [name for names in self._get_alias_groups().values()
                    for name in names]
        return list(self._get_aliases())

    @staticmethod
    def _rule_sources(rule: dict) -> list[str]:
        raw = rule.get("from")
        names = raw if isinstance(raw, list) else [raw]
        return [str(n).strip() for n in names if str(n or "").strip()]

    def _pick_upgrade_sources(self, row: int):
        from ..affix_picker import AffixSelectSortDialog
        rules = self._upgrade_rules_raw()
        if row >= len(rules):
            return
        dlg = AffixSelectSortDialog(
            self._all_aliases(), self._rule_sources(rules[row]),
            tr("选择原词条"), self, flat=True,
        )
        if not dlg.exec():
            return
        rules[row]["from"] = dlg.selected()
        self._write_upgrade_rules(rules)
        self._refresh_upgrade_rules()

    def _on_upgrade_changed(self, row: int):
        if self._loading_upgrades or self._saving:
            return
        rules = self._upgrade_rules_raw()
        if row >= len(rules):
            return
        for column, key in ((0, "from_level"), (1, "to_level")):
            combo = self._upgrade_table.cellWidget(row, column)
            level = combo.get_level() if isinstance(combo, LevelCombo) else None
            if level:
                rules[row][key] = int(level)
            else:
                rules[row].pop(key, None)
        to_combo = self._upgrade_table.cellWidget(row, 3)
        target = str(to_combo.currentData() or "") if isinstance(
            to_combo, AutoWidthComboBox) else ""
        if target:
            rules[row]["to"] = target
        else:
            rules[row].pop("to", None)
        self._write_upgrade_rules(rules)

    def _add_upgrade_rule(self):
        if not self._current_affix:
            return
        rules = self._upgrade_rules_raw()
        rules.append({})
        self._write_upgrade_rules(rules)
        self._refresh_upgrade_rules()

    def _del_upgrade_rule(self):
        row = self._upgrade_table.currentRow()
        rules = self._upgrade_rules_raw()
        if row < 0 or row >= len(rules):
            return
        rules.pop(row)
        self._write_upgrade_rules(rules)
        self._refresh_upgrade_rules()

    def _write_upgrade_rules(self, rules: list[dict]):
        """写回当前词组；空列表连键一起删，不给多数词组留空壳。"""
        category_data = (self._data.get("affix_caps") or {}).get(
            self._current_affix)
        if not isinstance(category_data, dict):
            return
        if rules:
            category_data["_upgrades"] = rules
        else:
            category_data.pop("_upgrades", None)
        self._save_data()

    def _get_alias_levels(self, alias: str) -> LevelRange:
        """读该词条的生效等级范围（存在所属词组的 _alias_levels 下）"""
        category_data = (self._data.get("affix_caps") or {}).get(
            self._current_affix) or {}
        raw = (category_data.get("_alias_levels") or {}).get(alias)
        return parse_range(raw)

    def _on_alias_levels_changed(self, alias: str):
        if self._saving:
            return
        combos = self._alias_level_combos.get(alias) or []
        if len(combos) < 2:
            return
        bounds = [int(combo.get_level() or 0) for combo in combos[:2]]
        level_range = LevelRange(bounds[0], bounds[1])
        category_data = (self._data.get("affix_caps") or {}).get(
            self._current_affix)
        if not isinstance(category_data, dict):
            return
        alias_levels = category_data.get("_alias_levels")
        if not isinstance(alias_levels, dict):
            alias_levels = {}
        if level_range.configured:
            entry: dict = {}
            if level_range.from_level:
                entry[FROM_LEVEL_KEY] = level_range.from_level
            if level_range.through_level:
                entry[THROUGH_LEVEL_KEY] = level_range.through_level
            alias_levels[alias] = entry
        else:
            alias_levels.pop(alias, None)
        # 全是开区间就把整个键去掉，不给绝大多数词组留一个空字典。
        if alias_levels:
            category_data["_alias_levels"] = alias_levels
        else:
            category_data.pop("_alias_levels", None)
        self._save_data()

    def _drop_affix_parts(self, alias: str):
        """移除词条的部位配置（affix_parts 空时连顶层键一并移除）"""
        affix_parts = self._data.get("affix_parts")
        if affix_parts and alias in affix_parts:
            affix_parts.pop(alias)
            if not affix_parts:
                self._data.pop("affix_parts", None)

    def _on_category_changed(self, alias: str, category: str):
        """归属下拉切换：先从所有归属移除，再加入所选（空串=清除）"""
        if self._saving:
            return
        categories = self._data.setdefault("affix_categories", {})
        for names in categories.values():
            if isinstance(names, list) and alias in names:
                names.remove(alias)
        if category:
            categories.setdefault(category, []).append(alias)
        self._save_data()

    def _rename_alias(self, alias: str):
        """双击词条名标签重命名（原位替换，兼容分组/不分组形态）"""
        name, ok = QInputDialog.getText(self, tr("重命名词条名"), tr_label('原始词条名称'), text=alias)
        if not ok or not name:
            return
        name = name.strip()
        if not name or name == alias:
            return

        # 重复 / 跨类别冲突检查
        if name in self._get_aliases():
            QMessageBox.warning(self, tr("重复"), f"词条名 '{name}' 已存在")
            return
        if name in self._get_all_aliases():
            QMessageBox.warning(self, tr("冲突"), f"词条名 '{name}' 已被其他类别使用")
            return

        affix_caps = self._data.get("affix_caps", {})
        category_data = affix_caps.get(self._current_affix, {})
        raw = category_data.get("_aliases", [])
        if isinstance(raw, dict):
            for names in raw.values():
                if isinstance(names, list) and alias in names:
                    names[names.index(alias)] = name
                    break
            else:
                return
        elif isinstance(raw, list) and alias in raw:
            raw[raw.index(alias)] = name
        else:
            return

        # 部位配置随词条名同步迁移
        affix_parts = self._data.get("affix_parts") or {}
        if alias in affix_parts:
            affix_parts[name] = affix_parts.pop(alias)
        external_aliases = self._data.get("affix_aliases") or {}
        if alias in external_aliases:
            external_aliases[name] = external_aliases.pop(alias)

        self._refresh_alias_tags()
        self._save_data()

    def _add_alias(self):
        """添加新词条名（分组模式下加入当前选中组）"""
        if not self._current_affix:
            QMessageBox.information(self, tr("提示"), tr("请先选择词条类别"))
            return

        name, ok = QInputDialog.getText(self, tr("添加词条名"), tr_label('原始词条名称'))
        if not ok or not name:
            return

        name = name.strip()
        if not name:
            return

        # 检查是否已存在
        aliases = self._get_aliases()
        if name in aliases:
            QMessageBox.warning(self, tr("重复"), f"词条名 '{name}' 已存在")
            return

        # 检查是否已被其他类别占用
        all_aliases = self._get_all_aliases()
        if name in all_aliases:
            QMessageBox.warning(self, tr("冲突"), f"词条名 '{name}' 已被其他类别使用")
            return

        # 添加到数据
        affix_caps = self._data.get("affix_caps", {})
        category_data = affix_caps.setdefault(self._current_affix, {})
        if self._is_grouped():
            index = self._alias_group_tabs.currentIndex()
            if index < 0:
                QMessageBox.information(self, tr("提示"), tr("请先点击 '+ 分组' 创建分组"))
                return
            group_name = self._alias_group_tabs.tabText(index)
            category_data["_aliases"].setdefault(group_name, []).append(name)
        else:
            if "_aliases" not in category_data:
                category_data["_aliases"] = []
            category_data["_aliases"].append(name)

        self._refresh_alias_tags()
        self._save_data()

    def _remove_alias(self, alias: str):
        """移除词条名（分组模式下自动定位所在组）"""
        reply = QMessageBox.question(
            self, tr("确认删除"),
            f"确定要移除词条名 '{alias}' 吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        affix_caps = self._data.get("affix_caps", {})
        category_data = affix_caps.get(self._current_affix, {})
        raw = category_data.get("_aliases", [])
        if isinstance(raw, dict):
            for names in raw.values():
                if isinstance(names, list) and alias in names:
                    names.remove(alias)
                    self._drop_affix_parts(alias)
                    self._drop_external_aliases(alias)
                    self._refresh_alias_tags()
                    self._save_data()
                    return
        elif isinstance(raw, list) and alias in raw:
            raw.remove(alias)
            self._drop_affix_parts(alias)
            self._drop_external_aliases(alias)
            self._refresh_alias_tags()
            self._save_data()

    def _drop_external_aliases(self, affix_name: str):
        """删除具体词条时同步删除其外部简称。"""
        mapping = self._data.get("affix_aliases")
        if mapping and affix_name in mapping:
            mapping.pop(affix_name)
            if not mapping:
                self._data.pop("affix_aliases", None)

    def _get_all_aliases(self) -> dict[str, str]:
        """获取所有类别的词条名映射 {alias: category}（兼容分组形态）"""
        result = {}
        affix_caps = self._data.get("affix_caps", {})
        for category, data in affix_caps.items():
            if not isinstance(data, dict):
                continue
            raw = data.get("_aliases", [])
            if isinstance(raw, dict):
                for names in raw.values():
                    if isinstance(names, list):
                        for alias in names:
                            result[alias] = category
            elif isinstance(raw, list):
                for alias in raw:
                    result[alias] = category
        return result

    def refresh_level_combos(self):
        """刷新表格中的等级下拉列表（等级配置变更后调用）"""
        for row in range(self._table.rowCount()):
            combo = self._table.cellWidget(row, 0)
            if isinstance(combo, LevelCombo):
                combo.refresh()
