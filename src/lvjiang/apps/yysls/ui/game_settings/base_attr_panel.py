"""基础属性规则面板（装备配置）

管理装备基础属性规则（用于品阶推断）、武器类型注册表与套装/等阶名称。
左侧固定九项导航（攻具/防具等阶与七个装备部位），右侧拆两个子 Tab：
- 基础属性：
  - 具体部位：装备名称结构提示 + 首词条 + 武器类型/名称或非武器名称，
    整页顺序平铺，装不下时整页滚动。
  - 攻具/防具：攻具套装定义 / 防具套装定义。
- 等级属性：
  - 具体部位：基础属性说明与属性跟随 + 等级×品阶数值表 + 添加/删除等级。
  - 攻具/防具：装备名称结构提示 + 等阶名称表 + 添加/删除等级。
属性跟随：勾选后该部位复用目标部位的数值（YAML 中记为 _follow），
表格只读展示目标部位数据，避免重复配置（胫甲/腕甲跟随冠胄）。
基础属性说明：部位数值对应的属性名由 YAML 的 _attr 声明，
区间型部位（武器）由 _range: true 声明，品阶单元格改用
最小/最大双数字输入框，不再手写 a~b 文本。
武器类型：仅武器部位展示，维护 attributes.yaml 顶层 weapon_types
注册表（识别层为启动快照，新增武器需重启后方可参与识别），
每个武器可绑定一种武学增效词条，被流派配置引用的武器不允许删除。
自动保存，覆盖已有数值时确认。
"""

from loguru import logger
from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLayout,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from lvjiang.apps.yysls.core.config import (
    BASE_ATTR_PARTS,
    EQUIP_PART_NAMES,
    WUXUE_CATEGORY,
)
from lvjiang.ui.widgets.button_styles import apply_button_style
from lvjiang.ui.widgets.combo_box import AutoWidthComboBox
from lvjiang.ui.widgets.layout_helpers import configure_navigation_list

from .....i18n import tr, tr_label
from ...core.config.affix_levels import OPEN as OPEN_LEVEL_RANGE
from ...core.config.affix_levels import LevelRange, dump_entry, parse_entry
from .equipment_set_panel import EquipmentSetEditor
from .factory_guard import deletable, factory_list_values
from .gongjue_bonus_panel import GongjueBonusEditor
from .level_combo import LevelCombo

# 配置文件（聚合键值，经 resolver 读合并视图、按模式写回）
_ATTRS_REL = "yysls/game_config"

# 部位显示名称（顺序由 BASE_ATTR_PARTS 决定）
_PART_NAMES = {
    "weapon": tr("武器"),
    "ring": tr("环"),
    "pendant": tr("佩"),
    "head": tr("冠胄"),
    "chest": tr("胸甲"),
    "leg": tr("胫甲"),
    "wrist": tr("腕甲"),
}

# 品阶显示名称
_QUALITY_NAMES = {
    "gold": tr("金装"),
    "purple": tr("紫装"),
    "blue": tr("蓝装"),
}

# 部位 key → 显示名称（BASE_ATTR_PARTS 与 EQUIP_PART_NAMES 同序映射，
# 用于 affix_parts 过滤时按当前部位 key 查对应中文名）
_PART_TO_NAME = dict(zip(BASE_ATTR_PARTS, EQUIP_PART_NAMES, strict=True))

# 等阶名称与真实部位共用左侧导航，但它们不是装备类型，
# 不参与基础属性、等级或品阶推断。
_NAV_ITEMS = (
    ("series", "output", tr("攻具")),
    ("part", "weapon", tr("武器")),
    ("part", "ring", tr("环")),
    ("part", "pendant", tr("佩")),
    ("series", "armor", tr("防具")),
    ("part", "head", tr("冠胄")),
    ("part", "chest", tr("胸甲")),
    ("part", "leg", tr("胫甲")),
    ("part", "wrist", tr("腕甲")),
    ("gongjue", "gongjue", tr("弓玦")),
)


class _RangeCell(QWidget):
    """区间值单元格（最小/最大双数字输入框，0 显示为空白表示未配置）

    使用禁滚轮输入框，避免滑动表格时误改数值。
    """

    def __init__(self, on_change, parent=None):
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 0, 4, 0)
        layout.setSpacing(2)

        self._min = QSpinBox()
        self._max = QSpinBox()
        for sb in (self._min, self._max):
            sb.setRange(0, 999999)
            sb.setSpecialValueText(" ")  # 空串会退回显示 0，用空格实现空白
            sb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._min.setToolTip(tr("最小值"))
        self._max.setToolTip(tr("最大值"))

        layout.addWidget(self._min, 1)
        layout.addWidget(QLabel("~"))
        layout.addWidget(self._max, 1)

        self._min.valueChanged.connect(on_change)
        self._max.valueChanged.connect(on_change)

    def set_value(self, q_data):
        """填入数据（阻断信号），None 表示未配置"""
        for sb in (self._min, self._max):
            sb.blockSignals(True)
        if isinstance(q_data, dict):
            self._min.setValue(q_data.get("min") or 0)
            self._max.setValue(q_data.get("max") or 0)
        else:
            self._min.setValue(0)
            self._max.setValue(0)
        for sb in (self._min, self._max):
            sb.blockSignals(False)

    def get_value(self) -> dict | None:
        """读取数据，两端均未填返回 None"""
        min_v, max_v = self._min.value(), self._max.value()
        if min_v == 0 and max_v == 0:
            return None
        return {"min": min_v, "max": max_v}


class _NameListEditor(QWidget):
    """名称集合编辑器：逐项新增、可多选删除，不暴露分隔符格式。"""

    changed = pyqtSignal()

    def __init__(self, title: str, parent=None):
        super().__init__(parent)
        self._loading = False
        self.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        header = QHBoxLayout()
        header.addWidget(QLabel(title))
        header.addStretch()
        self._btn_add = QPushButton(tr("添加"))
        self._btn_remove = QPushButton(tr("删除"))
        self._btn_add.clicked.connect(self._add_name)
        self._btn_remove.clicked.connect(self._remove_selected)
        apply_button_style(self._btn_add, variant="neutral")
        apply_button_style(self._btn_remove, variant="danger")
        header.addWidget(self._btn_add)
        header.addWidget(self._btn_remove)
        layout.addLayout(header)

        self._list = QListWidget()
        self._list.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        self._list.setToolTip(tr("双击名称或按 F2 可编辑"))
        self._list.itemSelectionChanged.connect(self._refresh_remove_enabled)
        self._list.itemChanged.connect(self._on_item_changed)
        layout.addWidget(self._list)
        self._fit_list_height()
        self._refresh_remove_enabled()

    def _fit_list_height(self) -> None:
        """按条目数贴合列表高度（2~6 行），避免少项留白。"""
        count = self._list.count()
        hint_h = self._list.sizeHintForRow(0) if count > 0 else 0
        row_h = max(hint_h, self._list.fontMetrics().height() + 8, 22)
        visible_rows = min(max(count, 2), 6)
        self._list.setFixedHeight(
            visible_rows * row_h + self._list.frameWidth() * 2 + 4)

    def values(self) -> list[str]:
        result: list[str] = []
        for index in range(self._list.count()):
            item = self._list.item(index)
            if item is not None:
                result.append(item.text())
        return result

    def set_values(self, values: list[str]) -> None:
        self._loading = True
        self._list.clear()
        for value in dict.fromkeys(
                str(value).strip() for value in values if str(value).strip()):
            self._append_item(value)
        self._loading = False
        self._fit_list_height()
        self._refresh_remove_enabled()

    def _append_item(self, value: str) -> QListWidgetItem:
        item = QListWidgetItem(value)
        item.setFlags(item.flags() | Qt.ItemFlag.ItemIsEditable)
        item.setData(Qt.ItemDataRole.UserRole, value)
        self._list.addItem(item)
        return item

    def _add_name(self) -> None:
        value, ok = QInputDialog.getText(
            self, tr("添加名称"), tr("名称"))
        value = value.strip()
        if not ok or not value:
            return
        if any(separator in value for separator in (",", "，", "、")):
            QMessageBox.warning(
                self, tr("格式错误"),
                tr("请一次添加一个名称，无需使用逗号分隔。"))
            return
        existing = self.values()
        if value in existing:
            self._list.setCurrentRow(existing.index(value))
            return
        self._append_item(value)
        self._fit_list_height()
        self._list.setCurrentRow(self._list.count() - 1)
        self.changed.emit()

    def _on_item_changed(self, item: QListWidgetItem) -> None:
        if self._loading:
            return
        old_value = str(item.data(Qt.ItemDataRole.UserRole) or "")
        value = item.text().strip()
        invalid_separator = any(
            separator in value for separator in (",", "，", "、"))
        duplicate = False
        for index in range(self._list.count()):
            other = self._list.item(index)
            if other is not None and other is not item and other.text() == value:
                duplicate = True
                break
        if not value or invalid_separator or duplicate:
            if invalid_separator:
                message = tr("请一次添加一个名称，无需使用逗号分隔。")
            elif duplicate:
                message = tr("名称不能重复。")
            else:
                message = tr("名称不能为空。")
            QMessageBox.warning(self, tr("格式错误"), message)
            self._loading = True
            item.setText(old_value)
            self._loading = False
            return
        self._loading = True
        item.setText(value)
        item.setData(Qt.ItemDataRole.UserRole, value)
        self._loading = False
        if value != old_value:
            self.changed.emit()

    def _remove_selected(self) -> None:
        rows = sorted(
            (self._list.row(item) for item in self._list.selectedItems()),
            reverse=True,
        )
        if not rows:
            return
        for row in rows:
            self._list.takeItem(row)
        self._fit_list_height()
        self._refresh_remove_enabled()
        self.changed.emit()

    def _refresh_remove_enabled(self) -> None:
        self._btn_remove.setEnabled(bool(self._list.selectedItems()))


class BaseAttrPanel(QWidget):
    """基础属性规则面板"""

    def __init__(self, parent=None, *, data: dict | None = None, on_changed=None):
        super().__init__(parent)
        self._data: dict = data if data is not None else {}
        self._external_data = data is not None
        self._on_changed = on_changed
        self._current_part: str | None = None
        self._current_series: str | None = None
        self._saving = False  # 防止递归保存
        #: 当前部位的首词条：[(词条名, 生效等级范围)]，顺序即配置顺序
        self._first: list[tuple[str, LevelRange]] = []
        #: 程序化重建首词条表期间屏蔽等级下拉的写回信号
        self._loading_first_affixes = False
        self._init_ui()
        self._load_data()

    def _init_ui(self):
        layout = QHBoxLayout(self)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        layout.addWidget(splitter)

        # 左侧：攻具/防具等阶名称 + 固定七个部位
        left_widget = QWidget()
        left_layout = QVBoxLayout(left_widget)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.addWidget(QLabel(tr("装备类型")))

        self._part_list = QListWidget()
        configure_navigation_list(self._part_list, minimum_width=200)
        for _kind, _key, label in _NAV_ITEMS:
            self._part_list.addItem(label)
        self._part_list.currentRowChanged.connect(self._on_part_changed)
        left_layout.addWidget(self._part_list)

        splitter.addWidget(left_widget)

        # 右侧：拆为「基础属性」和「等级属性」两个子 Tab
        right_widget = QWidget()
        right_layout = QVBoxLayout(right_widget)
        right_layout.setContentsMargins(0, 0, 0, 0)

        self._sub_tabs = QTabWidget()

        # ── 子 Tab 1：基础属性（具体部位整页滚动；攻具/防具展示套装定义）──
        self._base_stack = QStackedWidget()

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
        base_layout.setContentsMargins(6, 6, 6, 6)
        base_layout.setSpacing(8)
        base_layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        self._base_scroll.setWidget(base_page)

        name_structure_hint = QLabel(tr(
            "装备名称结构：等阶名称 + 标准名称 | 部位名称"))
        name_structure_hint.setStyleSheet(
            "font-weight: 600; color: palette(highlight); padding: 2px 8px;")
        name_structure_hint.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        base_layout.addWidget(name_structure_hint)

        # 属性跟随控件（合入基础属性行，仅控制基础属性表格）
        self._check_follow = QCheckBox(tr("属性跟随"))
        self._check_follow.toggled.connect(self._on_follow_toggled)
        self._combo_follow = AutoWidthComboBox()
        self._combo_follow.setMinimumWidth(120)
        self._combo_follow.currentIndexChanged.connect(self._on_follow_target_changed)
        self._follow_hint = QLabel("")
        self._follow_hint.setStyleSheet("color: palette(mid);")

        # ── 首词条（基础属性上方，每个部位可限定首词条候选）──
        self._first_affix_frame = QFrame()
        self._first_affix_frame.setObjectName("firstAffixFrame")
        self._first_affix_frame.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        self._first_affix_frame.setStyleSheet(
            "QFrame#firstAffixFrame { background-color: palette(alternate-base); "
            "border-radius: 4px; padding: 4px; }"
        )
        first_affix_layout = QVBoxLayout(self._first_affix_frame)
        first_affix_layout.setContentsMargins(8, 4, 8, 4)
        first_affix_layout.setSpacing(6)
        first_affix_header = QHBoxLayout()
        first_affix_header.addWidget(QLabel(tr("首词条")))
        self._first_affix_hint = QLabel(
            tr("生效等级不填即不限；新等阶移除的词条填截止等级，"
               "低等阶装备上它仍然合法"))
        self._first_affix_hint.setStyleSheet("color: palette(mid);")
        first_affix_header.addWidget(self._first_affix_hint, 1)
        self._first_affix_btn = QPushButton(tr("选择首词条"))
        self._first_affix_btn.clicked.connect(self._pick_first_affixes)
        apply_button_style(self._first_affix_btn, variant="neutral")
        first_affix_header.addWidget(self._first_affix_btn)
        first_affix_layout.addLayout(first_affix_header)
        self._first_affix_table = QTableWidget(0, 3)
        self._first_affix_table.setHorizontalHeaderLabels(
            [tr("词条"), tr("生效起始等级"), tr("生效截止等级")])
        self._first_affix_table.verticalHeader().setVisible(False)
        first_header = self._first_affix_table.horizontalHeader()
        first_header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        first_header.setSectionResizeMode(
            1, QHeaderView.ResizeMode.ResizeToContents)
        first_header.setSectionResizeMode(
            2, QHeaderView.ResizeMode.ResizeToContents)
        self._first_affix_table.setEditTriggers(
            QTableWidget.EditTrigger.NoEditTriggers)
        self._first_affix_table.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        first_affix_layout.addWidget(self._first_affix_table)
        self._first_affix_frame.setVisible(False)
        base_layout.addWidget(self._first_affix_frame)

        # ── 武器类型（仅主武器部位；维护 weapon_types 注册表）──
        self._weapon_frame = QFrame()
        self._weapon_frame.setObjectName("weaponFrame")
        self._weapon_frame.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        # 用 objectName 限定，避免样式级联到 QListWidget（其继承自 QFrame）
        self._weapon_frame.setStyleSheet(
            "QFrame#weaponFrame { background-color: palette(alternate-base); "
            "border-radius: 4px; padding: 4px; }"
        )
        weapon_layout = QVBoxLayout(self._weapon_frame)
        weapon_layout.setContentsMargins(8, 4, 8, 4)

        weapon_header = QHBoxLayout()
        weapon_header.addWidget(QLabel(tr("武器类型")))
        hint = QLabel(tr("新增武器重启后方可参与识别；被流派配置引用的武器不可删除"))
        hint.setStyleSheet("color: palette(mid);")
        weapon_header.addWidget(hint)
        weapon_header.addStretch()
        self._btn_add_weapon = QPushButton(tr("添加"))
        self._btn_add_weapon.clicked.connect(self._on_add_weapon)
        weapon_header.addWidget(self._btn_add_weapon)
        self._btn_del_weapon = QPushButton(tr("删除"))
        self._btn_del_weapon.clicked.connect(self._on_del_weapon)
        weapon_header.addWidget(self._btn_del_weapon)
        apply_button_style(self._btn_add_weapon)
        apply_button_style(self._btn_del_weapon, variant="danger")
        weapon_layout.addLayout(weapon_header)

        self._weapon_list = QListWidget()
        self._weapon_list.currentRowChanged.connect(self._on_weapon_selected)
        weapon_layout.addWidget(self._weapon_list)

        # 武学增效编辑区（选中武器后展示）
        wuxue_layout = QHBoxLayout()
        wuxue_layout.setContentsMargins(0, 4, 0, 0)
        wuxue_layout.addWidget(QLabel(tr("武学增效")))
        self._combo_wuxue_affix = AutoWidthComboBox()
        self._combo_wuxue_affix.currentTextChanged.connect(self._on_wuxue_affix_changed)
        wuxue_layout.addWidget(self._combo_wuxue_affix, 1)
        weapon_layout.addLayout(wuxue_layout)

        weapon_name_layout = QHBoxLayout()
        self._weapon_standard_names = _NameListEditor(tr("标准名称"))
        self._weapon_part_names = _NameListEditor(tr("部位名称"))
        self._weapon_standard_names.changed.connect(self._on_weapon_names_changed)
        self._weapon_part_names.changed.connect(self._on_weapon_names_changed)
        weapon_name_layout.addWidget(
            self._weapon_standard_names, 1, Qt.AlignmentFlag.AlignTop)
        weapon_name_layout.addWidget(
            self._weapon_part_names, 1, Qt.AlignmentFlag.AlignTop)
        weapon_layout.addLayout(weapon_name_layout)

        self._weapon_frame.setVisible(False)
        base_layout.addWidget(self._weapon_frame)

        # 非武器装备的标准名称与部位名称。
        self._part_name_frame = QFrame()
        self._part_name_frame.setObjectName("partNameFrame")
        self._part_name_frame.setStyleSheet(
            "QFrame#partNameFrame { background-color: palette(alternate-base); "
            "border-radius: 4px; padding: 4px; }"
        )
        # 非武器页没有武器列表等上方内容，若保持默认 Preferred，QVBoxLayout
        # 会把剩余高度分给这个短表单，造成名称列表上下出现大片空白。
        self._part_name_frame.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        part_name_layout = QHBoxLayout(self._part_name_frame)
        part_name_layout.setContentsMargins(8, 4, 8, 4)
        self._part_standard_names = _NameListEditor(tr("标准名称"))
        self._part_part_names = _NameListEditor(tr("部位名称"))
        self._part_standard_names.changed.connect(self._on_part_names_changed)
        self._part_part_names.changed.connect(self._on_part_names_changed)
        part_name_layout.addWidget(
            self._part_standard_names, 1, Qt.AlignmentFlag.AlignTop)
        part_name_layout.addWidget(
            self._part_part_names, 1, Qt.AlignmentFlag.AlignTop)
        self._part_name_frame.setVisible(False)
        base_layout.addWidget(self._part_name_frame)

        # 尾 stretch：内容严格贴顶排列，多余高度全部沉到底部，不拉大卡片与标题间距
        base_layout.addStretch(1)

        self._base_stack.addWidget(self._base_scroll)

        # 攻具/防具套装与各自的等阶名称属于同一配置页，不再
        # 单独占用一个一级 Tab。
        self._equipment_set_editor = EquipmentSetEditor(
            self, data=self._data, on_changed=self._save_data)
        self._base_stack.addWidget(self._equipment_set_editor)

        # ── 子 Tab 2：等级属性（具体部位数值表；攻具/防具等阶名称表）──
        self._level_stack = QStackedWidget()

        self._part_level_page = QWidget()
        level_layout = QVBoxLayout(self._part_level_page)
        level_layout.setContentsMargins(6, 6, 6, 6)
        level_layout.setSpacing(6)

        # ── 基础属性说明 + 属性跟随（仅控制基础属性表格）──
        self._attr_frame = QFrame()
        self._attr_frame.setObjectName("attrFrame")
        self._attr_frame.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        self._attr_frame.setStyleSheet(
            "QFrame#attrFrame { background-color: palette(alternate-base); "
            "border-radius: 4px; padding: 4px; }"
        )
        attr_layout = QHBoxLayout(self._attr_frame)
        attr_layout.setContentsMargins(8, 4, 8, 4)
        self._attr_label = QLabel("")
        attr_layout.addWidget(self._attr_label)
        attr_layout.addStretch()
        attr_layout.addWidget(self._check_follow)
        attr_layout.addWidget(self._combo_follow)
        attr_layout.addWidget(self._follow_hint)
        level_layout.addWidget(self._attr_frame)

        self._table = QTableWidget()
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
        self._level_stack.addWidget(self._part_level_page)

        # ── 等阶名称（用于名称校验和原始等级识别）──
        self._series_frame = QFrame()
        series_layout = QVBoxLayout(self._series_frame)
        series_layout.setContentsMargins(6, 6, 6, 6)
        series_layout.setSpacing(6)
        series_name_hint = QLabel(tr(
            "装备名称结构：等阶名称 + 标准名称 | 部位名称"))
        series_name_hint.setStyleSheet(
            "font-weight: 600; color: palette(highlight); padding: 2px 8px;")
        series_name_hint.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        series_layout.addWidget(series_name_hint)
        series_hint = QLabel(tr(
            "配置每个装备等级的等阶名称，用于校验装备名称并识别原始等级；"
            "承音不改变等阶名称，无法匹配时原始等级为 0。"))
        series_hint.setStyleSheet("color: palette(mid);")
        series_hint.setWordWrap(True)
        series_hint.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        series_layout.addWidget(series_hint)
        self._series_table = QTableWidget()
        self._series_table.setColumnCount(2)
        self._series_table.setHorizontalHeaderLabels([tr("等级"), tr("等阶名称")])
        self._series_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self._series_table.setMinimumHeight(140)
        self._series_table.cellChanged.connect(self._on_series_changed)
        series_layout.addWidget(self._series_table, 1)
        series_btn_layout = QHBoxLayout()
        series_btn_layout.addStretch()
        self._btn_add_series_level = QPushButton(tr("添加等级"))
        self._btn_add_series_level.clicked.connect(self._add_series_level)
        series_btn_layout.addWidget(self._btn_add_series_level)
        self._btn_del_series_level = QPushButton(tr("删除等级"))
        self._btn_del_series_level.clicked.connect(self._del_series_level)
        series_btn_layout.addWidget(self._btn_del_series_level)
        apply_button_style(self._btn_add_series_level)
        apply_button_style(self._btn_del_series_level, variant="danger")
        series_layout.addLayout(series_btn_layout)
        self._level_stack.addWidget(self._series_frame)

        self._sub_tabs.addTab(self._base_stack, tr("基础属性"))
        self._sub_tabs.addTab(self._level_stack, tr("等级属性"))

        self._gongjue_editor = GongjueBonusEditor(
            self._data, on_changed=self._save_data, parent=self)
        self._right_stack = QStackedWidget()
        self._right_stack.addWidget(self._sub_tabs)
        self._right_stack.addWidget(self._gongjue_editor)
        right_layout.addWidget(self._right_stack)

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
        self._gongjue_editor.set_data(self._data)

        if self._part_list.count() > 0:
            self._part_list.setCurrentRow(0)
            # currentRowChanged 不触发首行时手动刷新
            if self._current_part is None:
                self._on_part_changed(0)

    # ── 部位切换 ──────────────────────────────────────────────

    def _on_part_changed(self, row: int):
        """切换部位时更新跟随配置与表格"""
        if row < 0 or row >= len(_NAV_ITEMS):
            self._current_part = None
            self._current_series = None
            self._table.setRowCount(0)
            return

        kind, key, _label = _NAV_ITEMS[row]
        if kind == "gongjue":
            self._current_series = None
            self._current_part = None
            self._gongjue_editor.refresh_from_data()
            self._right_stack.setCurrentWidget(self._gongjue_editor)
            return

        self._right_stack.setCurrentWidget(self._sub_tabs)
        self._current_series = key if kind == "series" else None
        self._current_part = key if kind == "part" else None
        is_series = self._current_series is not None
        if is_series:
            self._base_stack.setCurrentWidget(self._equipment_set_editor)
            self._level_stack.setCurrentWidget(self._series_frame)
            self._refresh_series_table()
            self._equipment_set_editor.set_series(self._current_series)
            return

        self._base_stack.setCurrentWidget(self._base_scroll)
        self._level_stack.setCurrentWidget(self._part_level_page)
        for widget in (
            self._first_affix_frame, self._attr_frame,
            self._table, self._btn_add_level, self._btn_del_level,
        ):
            widget.setVisible(True)

        self._refresh_follow_controls()
        self._refresh_first_affixes()
        self._refresh_weapon_types()
        self._refresh_part_names()
        self._refresh_attr_label()
        self._refresh_table()

    # ── 等阶名称 ──────────────────────────────────

    def _refresh_series_table(self):
        self._saving = True
        series = (self._data.get("equipment_name_series") or {}).get(
            self._current_series, {})
        levels = sorted(series, key=lambda value: int(value), reverse=True)
        self._series_table.setRowCount(len(levels))
        for row, level in enumerate(levels):
            combo = LevelCombo(allow_empty=False)
            combo.set_level(int(level))
            combo.currentIndexChanged.connect(
                lambda _value, r=row: self._on_series_changed(r, 0))
            self._series_table.setCellWidget(row, 0, combo)
            self._series_table.setItem(
                row, 1, QTableWidgetItem(str(series[level] or "")))
        self._saving = False

    def _add_series_level(self):
        if not self._current_series:
            return
        row = self._series_table.rowCount()
        self._saving = True
        self._series_table.insertRow(row)
        combo = LevelCombo(allow_empty=True)
        combo.currentIndexChanged.connect(
            lambda _value, r=row: self._on_series_changed(r, 0))
        self._series_table.setCellWidget(row, 0, combo)
        self._series_table.setItem(row, 1, QTableWidgetItem(""))
        self._saving = False

    def _on_series_changed(self, _row: int, _column: int):
        if self._saving or not self._current_series:
            return
        values: dict[int, str] = {}
        for row in range(self._series_table.rowCount()):
            combo = self._series_table.cellWidget(row, 0)
            item = self._series_table.item(row, 1)
            if not isinstance(combo, LevelCombo) or item is None:
                continue
            level = combo.get_level()
            name = item.text().strip()
            if level is not None and name:
                values[level] = name
        self._data.setdefault("equipment_name_series", {})[
            self._current_series] = values
        self._save_data()

    def _del_series_level(self):
        """删除当前选中的等阶等级"""
        if not self._current_series:
            return
        row = self._series_table.currentRow()
        if row < 0:
            QMessageBox.information(
                self, tr("提示"), tr("请先选择要删除的等级"))
            return
        combo = self._series_table.cellWidget(row, 0)
        if not isinstance(combo, LevelCombo):
            return
        level = combo.get_level()
        if level is None:
            self._series_table.removeRow(row)
            return

        reply = QMessageBox.question(
            self, tr("确认删除"),
            tr("确定要删除等级 {level} 吗？").format(level=level),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        series = (self._data.get("equipment_name_series") or {}).get(
            self._current_series)
        removed = False
        if isinstance(series, dict):
            for key in (level, str(level)):
                if key in series:
                    del series[key]
                    removed = True
        if removed:
            self._refresh_series_table()
            self._save_data()
        else:
            self._series_table.removeRow(row)

    # ── 武器类型（weapon_types 注册表）──────────────────

    def _weapon_types(self) -> list[str]:
        """武器名称列表（dict 列表格式）"""
        raw = self._data.get("weapon_types") or []
        return [str(t["name"]) for t in raw if isinstance(t, dict) and t.get("name")]

    def _weapon_types_raw(self) -> list[dict]:
        """武器类型原始数据（dict 列表格式）"""
        raw = self._data.get("weapon_types") or []
        return [t for t in raw if isinstance(t, dict)]

    def _wuxue_affix_candidates(self) -> list[str]:
        """武学增效词条候选（指定武学增效 类别的 _aliases）"""
        category = (self._data.get("affix_caps") or {}).get(WUXUE_CATEGORY) or {}
        aliases = category.get("_aliases") or []
        if isinstance(aliases, dict):
            return [name for names in aliases.values() for name in names]
        return list(aliases)

    def _get_weapon_wuxue_affix(self, name: str) -> str:
        """获取指定武器的武学增效词条"""
        for t in self._weapon_types_raw():
            if t.get("name") == name:
                return t.get("wuxue_affix", "")
        return ""

    def _refresh_weapon_types(self):
        """刷新武器类型列表（仅武器部位可见）"""
        is_weapon = self._current_part == "weapon"
        self._weapon_frame.setVisible(is_weapon)
        if not is_weapon:
            return
        self._weapon_list.clear()
        for t in self._weapon_types_raw():
            name = t.get("name", "")
            affix = t.get("wuxue_affix", "")
            display = f"{name}（{affix}）" if affix else name
            self._weapon_list.addItem(display)
        self._fit_weapon_list_height()
        self._refresh_wuxue_combo()

    def _fit_weapon_list_height(self) -> None:
        """按武器数量贴合列表高度，避免少项留白或过多压扁。"""
        count = self._weapon_list.count()
        hint_h = self._weapon_list.sizeHintForRow(0) if count > 0 else 0
        row_h = max(hint_h, self._weapon_list.fontMetrics().height() + 8, 22)
        visible_rows = min(max(count, 3), 14)
        self._weapon_list.setFixedHeight(
            visible_rows * row_h + self._weapon_list.frameWidth() * 2 + 4)

    def _refresh_wuxue_combo(self):
        """刷新武学增效下拉框（跟随当前选中的武器）"""
        item = self._weapon_list.currentItem()
        if item is None:
            self._combo_wuxue_affix.setEnabled(False)
            self._combo_wuxue_affix.clear()
            self._weapon_standard_names.set_values([])
            self._weapon_part_names.set_values([])
            self._weapon_standard_names.setEnabled(False)
            self._weapon_part_names.setEnabled(False)
            return
        weapon_name = self._selected_weapon_name()
        if not weapon_name:
            return
        candidates = self._wuxue_affix_candidates()
        current_affix = self._get_weapon_wuxue_affix(weapon_name)
        current = self._weapon_types_raw()[self._weapon_list.currentRow()]

        self._saving = True
        self._combo_wuxue_affix.setEnabled(True)
        self._combo_wuxue_affix.clear()
        self._combo_wuxue_affix.addItem("")  # 未配置占位
        self._combo_wuxue_affix.addItems(candidates)
        if current_affix and current_affix not in candidates:
            self._combo_wuxue_affix.addItem(current_affix)
        self._combo_wuxue_affix.setCurrentText(current_affix)
        self._weapon_standard_names.setEnabled(True)
        self._weapon_part_names.setEnabled(True)
        self._weapon_standard_names.set_values(current.get("name_suffixes") or [])
        self._weapon_part_names.set_values(current.get("type_aliases") or [])
        self._saving = False

    def _selected_weapon_name(self) -> str | None:
        row = self._weapon_list.currentRow()
        raw = self._weapon_types_raw()
        if row < 0 or row >= len(raw):
            return None
        return str(raw[row].get("name") or "") or None

    def _on_weapon_names_changed(self):
        if self._saving:
            return
        row = self._weapon_list.currentRow()
        raw = self._weapon_types_raw()
        if row < 0 or row >= len(raw):
            return
        raw[row]["name_suffixes"] = self._weapon_standard_names.values()
        raw[row]["type_aliases"] = self._weapon_part_names.values()
        self._data["weapon_types"] = raw
        self._save_data()

    def _on_weapon_selected(self, row: int):
        """选中武器变化时刷新武学增效下拉框与删除按钮可用性"""
        self._refresh_wuxue_combo()
        self._refresh_del_weapon_enabled()

    def _refresh_del_weapon_enabled(self):
        """系统武器类型不允许用户删除，置灰并说明原因"""
        item = self._weapon_list.currentItem()
        name = self._selected_weapon_name()
        ok, hint = deletable(
            name, factory_list_values(_ATTRS_REL, "weapon_types", field="name"))
        self._btn_del_weapon.setEnabled(item is not None and ok)
        self._btn_del_weapon.setToolTip(hint)

    def _on_wuxue_affix_changed(self, text: str):
        """武学增效下拉框变化时保存到数据"""
        if self._saving:
            return
        item = self._weapon_list.currentItem()
        if item is None:
            return
        weapon_name = self._selected_weapon_name()
        if not weapon_name:
            return
        # 更新 weapon_types 中对应武器的 wuxue_affix
        raw = self._weapon_types_raw()
        for t in raw:
            if t.get("name") == weapon_name:
                if text:
                    t["wuxue_affix"] = text
                else:
                    t.pop("wuxue_affix", None)
                break
        self._data["weapon_types"] = raw
        self._save_data()
        # 刷新列表展示
        self._refresh_weapon_types()

    def _schools_using_weapon(self, weapon: str) -> list[str]:
        """引用指定武器的流派名列表（主/副武器均算引用）"""
        result = []
        for name, cfg in (self._data.get("schools") or {}).items():
            cfg = cfg or {}
            main = cfg.get("main") or {}
            sub = cfg.get("sub") or {}
            if weapon in (main.get("weapon"), sub.get("weapon")):
                result.append(name)
        return result

    def _on_add_weapon(self):
        """添加新武器类型"""
        name, ok = QInputDialog.getText(self, tr("添加武器类型"), tr_label('武器名称'))
        if not ok:
            return
        name = name.strip()
        if not name:
            return
        types = self._weapon_types()
        if name in types:
            QMessageBox.warning(self, tr("无法添加"), tr("武器类型「{name}」已存在。").format(name=name))
            return
        raw = self._weapon_types_raw()
        raw.append({"name": name, "type_aliases": [name]})
        self._data["weapon_types"] = raw
        self._save_data()
        self._refresh_weapon_types()

    def _on_del_weapon(self):
        """删除选中武器类型（被流派配置引用时拒绝）"""
        item = self._weapon_list.currentItem()
        if item is None:
            return
        name = self._selected_weapon_name()
        if not name:
            return
        users = self._schools_using_weapon(name)
        if users:
            QMessageBox.warning(
                self, tr("无法删除"),
                tr("武器类型「{name}」正被流派 {users} 引用，请先在流派配置中解除绑定。").format(
                    name=name, users='、'.join(users)),
            )
            return
        ret = QMessageBox.question(self, tr("确认删除"), tr("确定删除武器类型「{name}」？").format(name=name))
        if ret != QMessageBox.StandardButton.Yes:
            return
        raw = [t for t in self._weapon_types_raw() if t.get("name") != name]
        self._data["weapon_types"] = raw
        self._save_data()
        self._refresh_weapon_types()

    # ── 非武器标准名称/部位名称配置 ─────────────────────

    def _refresh_part_names(self):
        visible = bool(self._current_part and self._current_part != "weapon")
        self._part_name_frame.setVisible(visible)
        if not visible:
            return
        data = self._part_data(self._current_part)
        self._saving = True
        self._part_standard_names.set_values(data.get("_name_suffixes") or [])
        self._part_part_names.set_values(data.get("_type_aliases") or [])
        self._saving = False

    def _on_part_names_changed(self):
        if self._saving or not self._current_part or self._current_part == "weapon":
            return
        data = self._part_data(self._current_part)
        data["_name_suffixes"] = self._part_standard_names.values()
        data["_type_aliases"] = self._part_part_names.values()
        self._data.setdefault("base_attrs", {})[self._current_part] = data
        self._save_data()

    # ── 首词条（每个部位限定首词条候选，数据存于 _first_affixes）──

    def _refresh_first_affixes(self):
        """刷新首词条表（始终可编辑，不受属性跟随影响）"""
        if not self._current_part:
            self._first_affix_frame.setVisible(False)
            return
        self._first_affix_frame.setVisible(True)

        part_data = self._part_data(self._current_part)
        self._first = []
        for raw_entry in part_data.get("_first_affixes") or []:
            name, level_range = parse_entry(raw_entry)
            if name:
                self._first.append((name, level_range))
        self._first_affix_btn.setEnabled(True)
        self._rebuild_first_affix_table()

    def _rebuild_first_affix_table(self):
        """一行一个首词条，各带生效等级范围。

        等级下拉用「不限」而不是空白：不配就是开区间，空白看起来像漏填。
        """
        self._loading_first_affixes = True
        try:
            self._first_affix_table.setRowCount(len(self._first))
            for row, (name, level_range) in enumerate(self._first):
                self._first_affix_table.setItem(
                    row, 0, QTableWidgetItem(name))
                for col, value in (
                    (1, level_range.from_level),
                    (2, level_range.through_level),
                ):
                    combo = LevelCombo(allow_empty=True,
                                       empty_label=tr("不限"))
                    combo.set_level(value or None)
                    combo.currentIndexChanged.connect(
                        self._on_first_affix_level_changed)
                    self._first_affix_table.setCellWidget(row, col, combo)
        finally:
            self._loading_first_affixes = False
        self._fit_first_affix_table_height()

    def _fit_first_affix_table_height(self) -> None:
        """按首词条实际行数定高，消除局部滚动与卡片内空白。"""
        self._first_affix_table.resizeRowsToContents()
        header = self._first_affix_table.horizontalHeader()
        header_h = max(header.height(), header.sizeHint().height(), 24)
        row_count = self._first_affix_table.rowCount()
        if row_count == 0:
            rows_h = 32
        else:
            rows_h = sum(
                max(self._first_affix_table.rowHeight(r), 30)
                for r in range(row_count)
            )
        self._first_affix_table.setFixedHeight(
            header_h + rows_h + self._first_affix_table.frameWidth() * 2 + 2)

    def _on_first_affix_level_changed(self, _index: int):
        if self._loading_first_affixes:
            return
        self._collect_first_affix_levels()
        self._save_first_affixes()

    def _collect_first_affix_levels(self):
        for row, (name, _old) in enumerate(self._first):
            bounds: list[int] = []
            for col in (1, 2):
                combo = self._first_affix_table.cellWidget(row, col)
                level = (combo.get_level()
                         if isinstance(combo, LevelCombo) else None)
                bounds.append(int(level or 0))
            self._first[row] = (name, LevelRange(bounds[0], bounds[1]))

    def _pick_first_affixes(self):
        """打开词条选择对话框，候选为词组配置中当前部位可见的普通词条"""
        if not self._current_part:
            return

        part_name = _PART_TO_NAME.get(self._current_part, "")
        if not part_name:
            return

        # 候选：全部普通词条中，affix_parts 包含当前部位的
        from lvjiang.apps.yysls.core.config import get_game_config
        mgr = get_game_config()
        all_normal = mgr.get_normal_affix_names()
        candidates = [
            name for name in all_normal
            if part_name in mgr.get_affix_parts(name)
        ]

        from ..affix_picker import AffixSelectSortDialog
        dlg = AffixSelectSortDialog(
            candidates, [name for name, _range in self._first],
            tr("选择首词条"), self, flat=True,
        )
        if dlg.exec():
            # 只改成员和顺序，已配好的生效等级按词条名保留：重新勾一次不该
            # 把别的词条的等级范围清掉。
            kept = {name: level_range for name, level_range in self._first}
            self._first = [(name, kept.get(name, OPEN_LEVEL_RANGE))
                           for name in dlg.selected()]
            self._rebuild_first_affix_table()
            self._save_first_affixes()

    def _save_first_affixes(self):
        """保存首词条到 YAML（_first_affixes 字段，属 meta 不被表格同步覆盖）"""
        if not self._current_part:
            return
        part_data = self._part_data(self._current_part)
        if self._first:
            part_data["_first_affixes"] = [
                dump_entry(name, level_range)
                for name, level_range in self._first
            ]
        else:
            part_data.pop("_first_affixes", None)
        self._save_data()

    # ── 基础属性说明 ──────────────────────────────────

    def _effective_part(self) -> str | None:
        """当前部位的数据来源部位（跟随时为目标部位）"""
        if not self._current_part:
            return None
        return self._follow_target(self._current_part) or self._current_part

    def _is_range_part(self) -> bool:
        """当前部位（含跟随目标）是否为区间型数值"""
        part = self._effective_part()
        return bool(part and self._part_data(part).get("_range"))

    def _refresh_attr_label(self):
        """刷新基础属性说明（跟随时取目标部位的 _attr）"""
        part = self._effective_part()
        if not part:
            self._attr_label.setText("")
            return
        attr_name = self._part_data(part).get("_attr")
        if not attr_name:
            self._attr_label.setText(tr("基础属性：未声明（YAML 中通过 _attr 配置）"))
            return
        kind = tr("区间值（最小~最大）") if self._is_range_part() else tr("单值")
        self._attr_label.setText(f"基础属性：{attr_name}（{kind}）")

    # ── 属性跟随 ──────────────────────────────────────────────

    def _part_data(self, part: str) -> dict:
        return self._data.get("base_attrs", {}).get(part) or {}

    def _follow_target(self, part: str) -> str | None:
        return self._part_data(part).get("_follow")

    def _followers_of(self, part: str) -> list[str]:
        """跟随指定部位的其他部位"""
        return [p for p in BASE_ATTR_PARTS if self._follow_target(p) == part]

    def _follow_candidates(self) -> list[str]:
        """可作为跟随目标的部位（排除自身与已跟随他人的部位，防止链式跟随）"""
        return [
            p for p in BASE_ATTR_PARTS
            if p != self._current_part and self._follow_target(p) is None
        ]

    def _refresh_follow_controls(self):
        """刷新属性跟随勾选框与下拉框"""
        if not self._current_part:
            return

        self._saving = True
        target = self._follow_target(self._current_part)

        self._combo_follow.clear()
        candidates = self._follow_candidates()
        for p in candidates:
            self._combo_follow.addItem(_PART_NAMES.get(p, p), p)
        if target and target in candidates:
            self._combo_follow.setCurrentIndex(candidates.index(target))

        following = target is not None
        self._check_follow.setChecked(following)
        self._combo_follow.setEnabled(following)
        if following:
            self._follow_hint.setText(tr("数值复用目标部位，表格只读"))
        else:
            followers = self._followers_of(self._current_part)
            if followers:
                names = "、".join(_PART_NAMES.get(p, p) for p in followers)
                self._follow_hint.setText(f"被跟随：{names}")
            else:
                self._follow_hint.setText("")
        self._btn_add_level.setEnabled(not following)
        self._btn_del_level.setEnabled(not following)
        self._saving = False

    def _on_follow_toggled(self, checked: bool):
        """勾选/取消属性跟随"""
        if self._saving or not self._current_part:
            return
        part = self._current_part

        if checked:
            # 被其他部位跟随时不允许再跟随（防止链式/循环）
            followers = self._followers_of(part)
            if followers:
                names = "、".join(_PART_NAMES.get(p, p) for p in followers)
                QMessageBox.warning(
                    self, tr("无法跟随"),
                    f"「{_PART_NAMES.get(part, part)}」正被 {names} 跟随，不能再跟随其他部位。",
                )
                self._revert_follow_check(False)
                return

            candidates = self._follow_candidates()
            if not candidates:
                QMessageBox.warning(self, tr("无法跟随"), tr("没有可跟随的目标部位。"))
                self._revert_follow_check(False)
                return

            # 已有等级数值时确认覆盖
            own_levels = {
                k: v for k, v in self._part_data(part).items()
                if not str(k).startswith("_")
            }
            if own_levels:
                ret = QMessageBox.question(
                    self, tr("确认跟随"),
                    f"「{_PART_NAMES.get(part, part)}」已配置等级数值，"
                    "启用跟随将清除自身数值，是否继续？",
                )
                if ret != QMessageBox.StandardButton.Yes:
                    self._revert_follow_check(False)
                    return

            target = self._combo_follow.currentData() or candidates[0]
            self._set_part_data(part, {"_follow": target}, keep_meta=True)
        else:
            # 取消跟随：保留元信息，数值由用户自行填写
            self._set_part_data(part, {}, keep_meta=True)

        self._save_data()
        self._refresh_follow_controls()
        self._refresh_attr_label()
        self._refresh_table()

    def _revert_follow_check(self, checked: bool):
        """回退勾选框状态（不触发信号）"""
        self._saving = True
        self._check_follow.setChecked(checked)
        self._saving = False

    def _on_follow_target_changed(self, index: int):
        """切换跟随目标"""
        if self._saving or not self._current_part or index < 0:
            return
        if not self._check_follow.isChecked():
            return
        target = self._combo_follow.currentData()
        if not target:
            return
        self._set_part_data(self._current_part, {"_follow": target}, keep_meta=True)
        self._save_data()
        self._refresh_attr_label()
        self._refresh_table()

    def _set_part_data(self, part: str, new_data: dict, keep_meta: bool = False):
        """写入部位数据，keep_meta 时保留原有 _attr/_range 等元信息"""
        base_attrs = self._data.setdefault("base_attrs", {})
        if keep_meta:
            old = base_attrs.get(part) or {}
            meta = {
                k: v for k, v in old.items()
                if str(k).startswith("_") and k != "_follow" and k not in new_data
            }
            new_data = {**meta, **new_data}
        base_attrs[part] = new_data

    # ── 表格 ──────────────────────────────────────────────────

    def _refresh_table(self):
        """刷新表格内容（跟随部位只读展示目标数据）"""
        if not self._current_part:
            return

        target = self._follow_target(self._current_part)
        following = target is not None
        # 跟随时展示目标部位数据
        cat_data = self._part_data(target if following else self._current_part)
        cat_data = {k: v for k, v in cat_data.items() if not str(k).startswith("_")}

        self._table.setEnabled(not following)

        if not cat_data:
            self._table.setRowCount(0)
            self._table.setColumnCount(0)
            return

        # 列：等级 + 各品阶
        qualities = ["gold", "purple", "blue"]
        columns = [tr("等级")] + [_QUALITY_NAMES.get(q, q) for q in qualities]

        self._table.setColumnCount(len(columns))
        self._table.setHorizontalHeaderLabels(columns)

        # 行：每个等级一行（先清空，避免部位切换后残留旧单元格控件）
        levels = sorted(cat_data.keys(), key=lambda x: int(x) if str(x).isdigit() else 0, reverse=True)
        self._table.setRowCount(0)
        self._table.setRowCount(len(levels))

        # 阻止 cellChanged 信号触发保存
        self._saving = True
        is_range = self._is_range_part()

        for row, level in enumerate(levels):
            level_data = cat_data[level]

            # 等级列（下拉选择）
            level_combo = LevelCombo(allow_empty=False)
            level_combo.set_level(int(level) if str(level).isdigit() else None)
            level_combo.currentIndexChanged.connect(lambda _v, r=row: self._on_cell_changed(r, 0))
            self._table.setCellWidget(row, 0, level_combo)

            # 品阶列：区间型用双输入框控件，单值型用文本单元格
            for col, quality in enumerate(qualities, start=1):
                q_data = level_data.get(quality)
                if is_range:
                    cell = _RangeCell(self._on_range_cell_changed)
                    cell.set_value(q_data)
                    self._table.setCellWidget(row, col, cell)
                else:
                    text = "" if q_data is None else str(q_data)

                    item = QTableWidgetItem(text)
                    self._table.setItem(row, col, item)

        self._saving = False

    def _on_cell_changed(self, row: int, col: int):
        """单元格改变时自动保存"""
        if self._saving:
            return
        self._sync_table_to_data()
        self._save_data()

    def _on_range_cell_changed(self):
        """区间输入框改变时自动保存"""
        if self._saving:
            return
        self._sync_table_to_data()
        self._save_data()

    def _add_level(self):
        """添加新空行"""
        if not self._current_part:
            return
        if self._follow_target(self._current_part):
            return  # 跟随部位不可编辑

        # 首次添加时初始化列
        if self._table.columnCount() == 0:
            qualities = ["gold", "purple", "blue"]
            columns = [tr("等级")] + [_QUALITY_NAMES.get(q, q) for q in qualities]
            self._table.setColumnCount(len(columns))
            self._table.setHorizontalHeaderLabels(columns)

        # 直接插入空行，让用户选择等级
        self._saving = True
        row = self._table.rowCount()
        self._table.insertRow(row)
        level_combo = LevelCombo(allow_empty=True)
        level_combo.currentIndexChanged.connect(lambda _v: self._on_cell_changed(row, 0))
        self._table.setCellWidget(row, 0, level_combo)
        for col in range(1, self._table.columnCount()):
            if self._is_range_part():
                cell = _RangeCell(self._on_range_cell_changed)
                cell.set_value(None)
                self._table.setCellWidget(row, col, cell)
            else:
                self._table.setItem(row, col, QTableWidgetItem(""))
        self._saving = False

    def _del_level(self):
        """删除当前选中的等级"""
        if not self._current_part:
            return
        if self._follow_target(self._current_part):
            return
        row = self._table.currentRow()
        if row < 0:
            QMessageBox.information(
                self, tr("提示"), tr("请先选择要删除的等级"))
            return
        level_combo = self._table.cellWidget(row, 0)
        if not isinstance(level_combo, LevelCombo):
            return
        level = level_combo.get_level()
        if level is None:
            self._table.removeRow(row)
            return

        reply = QMessageBox.question(
            self, tr("确认删除"),
            tr("确定要删除等级 {level} 吗？").format(level=level),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        part_data = self._part_data(self._current_part)
        removed = False
        for key in (level, str(level)):
            if key in part_data:
                del part_data[key]
                removed = True
        if removed:
            self._refresh_table()
            self._save_data()
        else:
            self._table.removeRow(row)

    def _sync_table_to_data(self):
        """将表格数据同步回 _data（保留 _attr/_range 等元信息）"""
        if not self._current_part:
            return
        if self._follow_target(self._current_part):
            return  # 跟随部位表格为只读展示，不回写

        is_range = self._is_range_part()

        # 从表格读取数据
        new_cat_data = {}
        for row in range(self._table.rowCount()):
            level_combo = self._table.cellWidget(row, 0)
            if not isinstance(level_combo, LevelCombo):
                continue
            level = level_combo.get_level()
            if level is None:
                continue  # 跳过未选择等级的行

            level_data = {}
            for col, quality in enumerate(["gold", "purple", "blue"], start=1):
                if is_range:
                    cell = self._table.cellWidget(row, col)
                    if isinstance(cell, _RangeCell):
                        value = cell.get_value()
                        if value is not None:
                            level_data[quality] = value
                    continue

                item = self._table.item(row, col)
                if not item:
                    continue
                text = item.text().strip()
                if not text:
                    continue

                # 解析值：范围值 or 单值
                if "~" in text:
                    parts = text.split("~")
                    try:
                        level_data[quality] = {
                            "min": int(parts[0]),
                            "max": int(parts[1])
                        }
                    except ValueError:
                        pass
                else:
                    try:
                        level_data[quality] = int(text)
                    except ValueError:
                        try:
                            level_data[quality] = float(text)
                        except ValueError:
                            pass

            if level_data:
                new_cat_data[level] = level_data

        self._set_part_data(self._current_part, new_cat_data, keep_meta=True)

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

    def validate(self) -> str | None:
        """保存前校验弓玦加成配置。"""
        return self._gongjue_editor.validate()

    def refresh_level_combos(self):
        """刷新表格中的等级下拉列表（等级配置变更后调用）"""
        for row in range(self._table.rowCount()):
            combo = self._table.cellWidget(row, 0)
            if isinstance(combo, LevelCombo):
                combo.refresh()
        for row in range(self._first_affix_table.rowCount()):
            for col in (1, 2):
                combo = self._first_affix_table.cellWidget(row, col)
                if isinstance(combo, LevelCombo):
                    combo.refresh()
        for row in range(self._series_table.rowCount()):
            combo = self._series_table.cellWidget(row, 0)
            if isinstance(combo, LevelCombo):
                combo.refresh()
        self._gongjue_editor.refresh_level_combos()
