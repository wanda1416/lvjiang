"""模拟装备创建/编辑对话框

允许用户创建虚拟装备。
承音为装备属性（复选框，默认不勾选）。
词条区提供三种数值填充模式（自定义/满数值/满承音），
用户切换词条名时根据所选模式自动填充数值。
"""
from __future__ import annotations

import copy
from collections.abc import Callable

from PyQt6.QtCore import QPoint, Qt
from PyQt6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QToolButton,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from lvjiang.ui.widgets.combo_box import AutoWidthComboBox
from lvjiang.ui.widgets.layout_helpers import fit_combo_to_contents

from ......i18n import tr, tr_label
from ......ui.widgets.button_styles import (
    apply_button_style,
    apply_dialog_button_box_style,
)
from ....core.affix_cap import (
    affix_cap_pct,
    affix_cap_value,
    can_cultivate_affix_values,
)
from ....core.equipment_cooldown import next_cooldown_expiry

# 部位 → group_key 映射
_PART_TO_GROUP = {
    tr("武器"): "weapon",
    tr("环"): "ring",
    tr("佩"): "pendant",
    tr("冠胄"): "head",
    tr("胸甲"): "chest",
    tr("胫甲"): "leg",
    tr("腕甲"): "wrist",
}

# group_key → 部位显示名已移至 GameConfigManager.get_group_to_part()

# 品质选项
_QUALITY_OPTIONS = [
    (tr("金"), "gold"),
    (tr("紫"), "purple"),
]

# 词条数值填充模式
_MODE_CUSTOM = 0   # 自定义：不自动填充
_MODE_MAX_VAL = 1  # 满数值：填充 cap
_MODE_MAX_CY = 2   # 满承音：填充 chengyin

_DINGYIN_BUTTON_STYLE = (
    "QPushButton { text-align: left; padding: 5px 24px 5px 9px; "
    "border: 1px solid palette(mid); border-radius: 4px; "
    "background: palette(base); }"
    "QPushButton:hover { border-color: palette(highlight); }"
    "QPushButton::menu-indicator { image: none; subcontrol-origin: padding; "
    "subcontrol-position: bottom right; right: 6px; }"
)

_PRIMARY_BUTTON_STYLE = (
    "QPushButton { background: palette(highlight); color: palette(highlighted-text); "
    "border: 1px solid palette(highlight); border-radius: 5px; padding: 6px 18px; "
    "font-weight: 700; }"
    "QPushButton:hover { border-color: palette(text); }"
    "QPushButton:pressed { background: palette(dark); }"
)

_DISABLED_AFFIX_FIELD_STYLE = (
    "QComboBox:disabled, QDoubleSpinBox:disabled { "
    "background-color: palette(button); color: palette(mid); "
    "border: 1px solid palette(midlight); }"
)


class _AffixRow(QWidget):
    """单行词条编辑：词条名下拉 + 数值输入"""

    def __init__(self, index: int, affix_names: list[str], parent=None):
        super().__init__(parent)
        # Windows 原生样式下 disabled 输入框仍可能保持白底，用户无法仅凭外观
        # 判断这一行是否可修改。只覆盖禁用态，启用控件继续沿用全局主题。
        self.setStyleSheet(_DISABLED_AFFIX_FIELD_STYLE)
        self._index = index
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        # 序号标签（宫商角徵羽，与定音标签等宽对齐）
        _AFFIX_LABELS = ["宫", "商", "角", "徵", "羽"]
        lbl_idx = QLabel(_AFFIX_LABELS[index - 1])
        lbl_idx.setFixedWidth(28)
        lbl_idx.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl_idx.setStyleSheet("color: palette(mid); font-size: 12px;")
        layout.addWidget(lbl_idx)

        # 词条名下拉
        self._combo_name = AutoWidthComboBox()
        self._combo_name.setMinimumWidth(220)
        self._combo_name.addItem(tr("（空）"), "")
        for name in affix_names:
            self._combo_name.addItem(name, name)
        fit_combo_to_contents(self._combo_name, minimum=220)
        self._combo_name.currentIndexChanged.connect(self._on_name_changed)
        layout.addWidget(self._combo_name, 1)

        # 数值输入（加宽一个汉字宽度）
        self._spin_value = QDoubleSpinBox()
        self._spin_value.setMinimumWidth(140)
        self._spin_value.setDecimals(1)
        self._spin_value.setRange(0.0, 9999.0)
        self._spin_value.setSingleStep(0.1)
        self._spin_value.valueChanged.connect(self._update_pct)
        layout.addWidget(self._spin_value)

        # ≤ 满值
        self._lbl_le = QLabel("≤")
        self._lbl_le.setFixedWidth(14)
        self._lbl_le.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._lbl_le.setStyleSheet("color: palette(mid); font-size: 11px;")
        layout.addWidget(self._lbl_le)

        self._lbl_cap_val = QLabel("")
        self._lbl_cap_val.setFixedWidth(50)
        self._lbl_cap_val.setStyleSheet("color: palette(mid); font-size: 11px;")
        layout.addWidget(self._lbl_cap_val)

        # X%（两个汉字宽度）
        self._lbl_pct = QLabel("")
        self._lbl_pct.setFixedWidth(56)
        self._lbl_pct.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._lbl_pct.setStyleSheet("color: palette(mid); font-size: 11px;")
        layout.addWidget(self._lbl_pct)

        self._affix_names = affix_names
        self._cap = 0.0
        self._unit = ""
        self._source_data: dict = {}

    def _on_name_changed(self, _index: int):
        """词条名改变时更新单位和上限，并根据模式预填数值"""
        self._refresh_cap_info()
        self._prefill_value()

    def _refresh_cap_info(self):
        """从 GameConfig 获取当前词条的上限和单位"""
        from ....core.config import get_game_config
        name = self._combo_name.currentData()
        if not name:
            self._lbl_cap_val.setText("")
            self._lbl_pct.setText("")
            self._cap = 0.0
            self._unit = ""
            return

        gc = get_game_config()
        # 需要从父级获取 level
        level = self._get_level()
        caps_info = gc.get_affix_caps(level, name)
        if caps_info:
            self._cap = caps_info["cap"]
            self._unit = caps_info.get("unit", "")
            self._lbl_cap_val.setText(str(self._cap))
        else:
            self._cap = 0.0
            self._unit = ""
            self._lbl_cap_val.setText("")
        self._update_pct()

    def _get_level(self) -> int:
        """获取父级对话框的等级设置"""
        dialog = self.window()
        if dialog is not None and hasattr(dialog, "_get_level"):
            return dialog._get_level()
        return 110

    def _get_affix_mode(self) -> int:
        """获取父级对话框的词条数值模式"""
        dialog = self.window()
        if dialog is not None and hasattr(dialog, "_get_affix_mode"):
            return dialog._get_affix_mode()
        return _MODE_CUSTOM

    def _prefill_value(self):
        """根据数值模式预填数值"""
        name = self._combo_name.currentData()
        if not name or self._cap <= 0:
            return
        level = self._get_level()
        mode = self._get_affix_mode()
        cap = affix_cap_value(level, name, chengyin=(mode == _MODE_MAX_CY))
        if cap is None:
            return
        if mode in (_MODE_MAX_CY, _MODE_MAX_VAL):
            self._spin_value.setValue(cap)

    def _update_pct(self):
        """更新百分比标签"""
        value = self._spin_value.value()
        if self._cap > 0:
            self._lbl_pct.setText(f"{value / self._cap * 100:.1f}%")
        else:
            self._lbl_pct.setText("")

    def set_value(self, value: float):
        """设置数值"""
        self._spin_value.setValue(value)

    def get_data(self) -> dict | None:
        """获取词条数据"""
        name = self._combo_name.currentData()
        if not name:
            return None
        value = self._spin_value.value()
        result = {
            "name": name,
            "value": round(value, 1),
        }
        if self._source_data.get("is_transferred"):
            result["is_transferred"] = True
            if self._source_data.get("is_original"):
                result["is_original"] = True
        if self._unit:
            result["unit"] = self._unit
        # cap_pct 只是给调律 DSL 快查的派生缓存，与 value 同一口径生成
        if self._cap > 0:
            result["cap_pct"] = round(value / self._cap * 100, 1)
        return result

    def set_data(self, data: dict | None):
        """设置词条数据"""
        self._source_data = copy.deepcopy(data) if isinstance(data, dict) else {}
        if not data:
            self._combo_name.setCurrentIndex(0)
            self._spin_value.setValue(0.0)
            return
        name = data.get("name", "")
        idx = self._combo_name.findData(name)
        if idx >= 0:
            self._combo_name.setCurrentIndex(idx)
        self._refresh_cap_info()
        self._spin_value.setValue(data.get("value", 0.0))


class MockEquipDialog(QDialog):
    """模拟装备创建/编辑对话框"""

    def __init__(
        self,
        equip_data: dict | None = None,
        parent=None,
        default_school: str = "",
        delete_all_mock: Callable[[], int] | None = None,
    ):
        super().__init__(parent)
        self._equip_data = equip_data or {}
        self._is_edit = bool(equip_data)
        self._is_real_development = bool(
            equip_data
            and not (equip_data.get("_extra") or {}).get("is_mock", False)
        )
        self._result_data: dict | None = None
        self._default_school = default_school  # 默认流派，用于防具定音词条排序
        self._delete_all_mock = delete_all_mock
        # 承音勾选当前是否由程序写入（避免程序化改值触发侧效果）
        self._loading_chengyin = False
        # 词条行当前对齐的等级；真实养成换等级时按它推算升级表改名
        self._row_level = int((equip_data or {}).get("level") or 0)
        # 传律石估算的逐条明细，供行尾 ? 点击时展开
        self._stone_breakdown = ""

        if self._is_real_development:
            self.setWindowTitle(tr("养成真实装备"))
        else:
            self.setWindowTitle(
                tr("编辑模拟装备") if self._is_edit else tr("模拟装备"))
        self.setMinimumSize(680, 620)
        self.resize(760, 700)
        self._init_ui()
        if self._is_edit:
            self._load_data()
        if self._is_real_development:
            self._configure_real_development()
        self._refresh_stone_estimate()

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(12)

        self._context_label = QLabel(
            tr("用于备战方案比较  ·  不会修改真实背包装备")
        )
        self._context_label.setProperty("tone", "muted")
        self._context_label.setStyleSheet("font-size: 12px;")
        layout.addWidget(self._context_label)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        body = QWidget()
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(10)

        # ── 基本信息 ──
        self._basic_group = QFrame()
        self._basic_group.setProperty("surface", "card")
        basic_card_layout = QVBoxLayout(self._basic_group)
        basic_card_layout.setContentsMargins(14, 11, 14, 13)
        basic_card_layout.setSpacing(8)
        basic_title = QLabel(tr("装备信息"))
        basic_title.setStyleSheet("font-size: 14px; font-weight: 700;")
        basic_card_layout.addWidget(basic_title)
        self._basic_form = QFormLayout()
        self._basic_form.setContentsMargins(0, 0, 0, 0)
        self._basic_form.setHorizontalSpacing(12)
        self._basic_form.setVerticalSpacing(8)
        basic_card_layout.addLayout(self._basic_form)
        basic_layout = self._basic_form

        # 部位
        self._combo_part = AutoWidthComboBox()
        for part_name in _PART_TO_GROUP.keys():
            self._combo_part.addItem(part_name, part_name)
        basic_layout.addRow(tr_label('部位'), self._combo_part)

        # 武器类型（直接加入表单布局，与部位输入框对齐）
        self._lbl_weapon_type = QLabel(tr_label('类型'))
        self._combo_weapon_type = AutoWidthComboBox()
        self._refresh_weapon_types()
        basic_layout.insertRow(1, self._lbl_weapon_type, self._combo_weapon_type)
        self._combo_part.currentIndexChanged.connect(self._on_part_changed)
        # 初始化时同步可见性（默认部位是武器，需显示）
        self._on_part_changed(0)

        # 装备名称
        self._edit_name = QLineEdit()
        self._edit_name.setPlaceholderText(tr("如：踏雪云珑"))
        basic_layout.addRow(tr_label('名称'), self._edit_name)

        # 等级
        self._combo_level = AutoWidthComboBox()
        from ....core.config import get_game_config
        for lvl in sorted([c.level for c in get_game_config().get_level_configs()], reverse=True):
            self._combo_level.addItem(str(lvl), lvl)
        basic_layout.addRow(tr_label('等级'), self._combo_level)

        # 品质
        self._combo_quality = AutoWidthComboBox()
        for label, value in _QUALITY_OPTIONS:
            self._combo_quality.addItem(label, value)
        basic_layout.addRow(tr_label('品质'), self._combo_quality)

        # 承音是装备属性，直接在复选框上操作。真实养成里勾选会顺带把等级带到
        # 该装备的承音目标、并按升级表改名、把数值截断到承音上限——写入校验
        # 要求这几件事一起变化，所以由勾选统一驱动，不再另设「承音」按钮。
        self._check_chengyin = QCheckBox(tr("承音"))
        self._check_chengyin.setToolTip(tr(
            "勾选表示该装备已承音；承音后词条数值上限变为承音上限"))
        basic_layout.addRow(tr_label('承音'), self._check_chengyin)

        body_layout.addWidget(self._basic_group)

        # ── 词条编辑 ──
        affix_group = QFrame()
        affix_group.setProperty("surface", "card")
        affix_layout = QVBoxLayout(affix_group)
        affix_layout.setContentsMargins(14, 11, 14, 13)
        affix_layout.setSpacing(8)

        affix_header = QHBoxLayout()
        affix_title = QLabel(tr("词条配置"))
        affix_title.setStyleSheet("font-size: 14px; font-weight: 700;")
        affix_header.addWidget(affix_title)
        affix_header.addStretch()
        affix_hint = QLabel(tr("宫为首词条 · 商角徵羽不可重复"))
        affix_hint.setProperty("tone", "muted")
        affix_hint.setStyleSheet("font-size: 11px;")
        affix_header.addWidget(affix_hint)
        affix_layout.addLayout(affix_header)

        # 词条数值模式（三个 radio，默认自定义）
        self._radio_mode_custom = QRadioButton(tr("自定义"))
        self._radio_mode_max_val = QRadioButton(tr("满数值"))
        self._radio_mode_max_cy = QRadioButton(tr("满承音"))
        self._affix_mode_group = QButtonGroup(self)
        self._affix_mode_group.addButton(self._radio_mode_custom)
        self._affix_mode_group.addButton(self._radio_mode_max_val)
        self._affix_mode_group.addButton(self._radio_mode_max_cy)
        self._radio_mode_custom.setChecked(True)
        mode_row = QHBoxLayout()
        mode_row.addWidget(self._radio_mode_custom)
        mode_row.addWidget(self._radio_mode_max_val)
        mode_row.addWidget(self._radio_mode_max_cy)
        mode_row.addStretch()
        mode_panel = QFrame()
        mode_panel.setProperty("status", "info")
        mode_panel_layout = QHBoxLayout(mode_panel)
        mode_panel_layout.setContentsMargins(10, 6, 10, 6)
        mode_label = QLabel(tr("数值填充"))
        mode_label.setStyleSheet("font-size: 12px; font-weight: 600;")
        mode_panel_layout.addWidget(mode_label)
        mode_panel_layout.addLayout(mode_row)
        affix_layout.addWidget(mode_panel)
        for rb in (self._radio_mode_custom, self._radio_mode_max_val, self._radio_mode_max_cy):
            rb.toggled.connect(self._on_affix_mode_changed)

        # 词条冲突提示标签（红字），实际内容在按钮行左侧显示；先创建好，
        # 词条行的下拉信号可以立即连上，不用等按钮行布局出来。
        self._lbl_affix_warning = QLabel("")
        self._lbl_affix_warning.setProperty("status", "danger")
        self._lbl_affix_warning.setStyleSheet(
            "padding: 7px 10px; font-weight: 600; border-radius: 5px;")
        self._lbl_affix_warning.setWordWrap(True)
        self._lbl_affix_warning.setVisible(False)

        self._affix_rows: list[_AffixRow] = []
        # 宫（首词条）使用首词条候选，商角徵羽使用普通词条过滤
        first_affixes = self._get_first_affix_names()
        filtered_affixes = self._get_filtered_affix_names()
        for i in range(1, 6):
            affix_list = first_affixes if i == 1 else filtered_affixes
            row = _AffixRow(i, affix_list)
            self._affix_rows.append(row)
            # 只有词条名变化才可能影响约束，数值变化不需要重新校验。
            row._combo_name.currentIndexChanged.connect(self._refresh_affix_warning)
            affix_layout.addWidget(row)

        # 定音词条（与词条行对齐）
        dingyin_layout = QHBoxLayout()
        lbl_dingyin_idx = QLabel(tr("定音"))
        lbl_dingyin_idx.setFixedWidth(28)
        lbl_dingyin_idx.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl_dingyin_idx.setStyleSheet("color: palette(mid); font-size: 12px;")
        dingyin_layout.addWidget(lbl_dingyin_idx)

        # 定音词条选择：级联菜单按钮（攻具部位平铺，防具按流派分组）
        self._btn_dingyin = QPushButton(tr("（无）"))
        self._btn_dingyin.setMinimumWidth(220)
        self._btn_dingyin.setStyleSheet(_DINGYIN_BUTTON_STYLE)
        self._btn_dingyin.clicked.connect(self._show_dingyin_cascade_menu)
        dingyin_layout.addWidget(self._btn_dingyin, 1)

        self._spin_dingyin = QDoubleSpinBox()
        self._spin_dingyin.setMinimumWidth(140)
        self._spin_dingyin.setDecimals(1)
        self._spin_dingyin.setRange(0.0, 999.0)
        self._spin_dingyin.valueChanged.connect(self._update_dingyin_pct)
        dingyin_layout.addWidget(self._spin_dingyin)

        self._lbl_dingyin_le = QLabel("≤")
        self._lbl_dingyin_le.setFixedWidth(14)
        self._lbl_dingyin_le.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._lbl_dingyin_le.setStyleSheet("color: palette(mid); font-size: 11px;")
        dingyin_layout.addWidget(self._lbl_dingyin_le)

        self._lbl_dingyin_cap_val = QLabel("")
        self._lbl_dingyin_cap_val.setFixedWidth(50)
        self._lbl_dingyin_cap_val.setStyleSheet(
            "color: palette(mid); font-size: 11px;")
        dingyin_layout.addWidget(self._lbl_dingyin_cap_val)

        self._lbl_dingyin_pct = QLabel("")
        self._lbl_dingyin_pct.setFixedWidth(56)
        self._lbl_dingyin_pct.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._lbl_dingyin_pct.setStyleSheet("color: palette(mid); font-size: 11px;")
        dingyin_layout.addWidget(self._lbl_dingyin_pct)

        self._dingyin_cap = 0.0
        self._dingyin_selected = ""  # 级联菜单选中的词条名
        affix_layout.addLayout(dingyin_layout)

        # 等级变化时刷新所有词条行的满值和比例
        self._combo_level.currentIndexChanged.connect(self._on_level_changed)

        affix_layout.addWidget(self._lbl_affix_warning)
        body_layout.addWidget(affix_group)

        # ── 传律石估算 ──
        # 它是从词条数值推出来的独立结论，不属于「词条配置」那组编辑控件，
        # 所以单独一张卡片、不设组标题；细节通过行尾的 ? 点击展开。
        self._stone_group = QFrame()
        self._stone_group.setProperty("surface", "card")
        stone_layout = QHBoxLayout(self._stone_group)
        stone_layout.setContentsMargins(14, 9, 14, 10)
        stone_layout.setSpacing(6)
        self._lbl_stone_estimate = QLabel("")
        self._lbl_stone_estimate.setObjectName("stoneEstimateLabel")
        self._lbl_stone_estimate.setWordWrap(True)
        self._lbl_stone_estimate.setStyleSheet("font-size: 13px;")
        stone_layout.addWidget(self._lbl_stone_estimate, 1)
        self._btn_stone_help = QToolButton()
        self._btn_stone_help.setObjectName("stoneEstimateHelp")
        self._btn_stone_help.setText("?")
        self._btn_stone_help.setCursor(Qt.CursorShape.WhatsThisCursor)
        self._btn_stone_help.setFixedSize(18, 18)
        self._btn_stone_help.setStyleSheet(
            "QToolButton { border: 1px solid palette(mid); border-radius: 9px;"
            " color: palette(mid); font-size: 11px; font-weight: 700;"
            " background: transparent; }"
            "QToolButton:hover { border-color: palette(highlight);"
            " color: palette(highlight); }")
        self._btn_stone_help.setToolTip(tr("点击查看逐条明细"))
        self._btn_stone_help.clicked.connect(self._show_stone_breakdown)
        stone_layout.addWidget(
            self._btn_stone_help, 0, Qt.AlignmentFlag.AlignTop)
        self._stone_group.setVisible(False)
        body_layout.addWidget(self._stone_group)

        body_layout.addStretch()
        scroll.setWidget(body)
        layout.addWidget(scroll, 1)

        # ── 操作按钮 ──
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        apply_dialog_button_box_style(buttons)
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        ok_button = buttons.button(QDialogButtonBox.StandardButton.Ok)
        if ok_button is not None:
            ok_button.setText(tr("保存修改") if self._is_edit else tr("创建装备"))
            ok_button.setStyleSheet(_PRIMARY_BUTTON_STYLE)
            ok_button.setMinimumHeight(32)
        cancel_button = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        if cancel_button is not None:
            cancel_button.setText(tr("取消"))
            cancel_button.setMinimumHeight(32)
        footer = QHBoxLayout()
        if not self._is_edit and self._delete_all_mock is not None:
            delete_all_button = QPushButton(tr("删除全部模拟装备"))
            delete_all_button.setMinimumHeight(32)
            apply_button_style(delete_all_button, variant="danger")
            delete_all_button.clicked.connect(self._on_delete_all_mock)
            footer.addWidget(delete_all_button)
        footer.addStretch()
        footer.addWidget(buttons)
        layout.addLayout(footer)

        # 武器类型变化时过滤词条列表
        self._combo_weapon_type.currentIndexChanged.connect(
            self._on_weapon_type_changed)

        # 初始化定音词条按钮（所有控件创建完毕后刷新）
        self._refresh_dingyin_button()

        # 词条数值/名称变化后重算传律石估算。这里最后连接，保证排在
        # _on_name_changed（刷新上限并预填数值）之后执行，读到的是新值。
        for row in self._affix_rows:
            row._spin_value.valueChanged.connect(self._refresh_stone_estimate)
            row._combo_name.currentIndexChanged.connect(
                self._refresh_stone_estimate)

    def _on_delete_all_mock(self) -> None:
        if self._delete_all_mock is None:
            return
        reply = QMessageBox.question(
            self,
            tr("确认删除"),
            tr("确定删除当前用户的全部模拟装备吗？")
            + f"\n\n{tr('此操作不可撤销。')}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            count = self._delete_all_mock()
        except Exception as exc:
            QMessageBox.critical(self, tr("删除失败"), str(exc))
            return
        QMessageBox.information(
            self,
            tr("删除完成"),
            tr("已删除 {count} 件模拟装备。").format(count=count),
        )

    def _get_level(self) -> int:
        """获取当前选择的等级（供 _AffixRow 调用）"""
        return self._combo_level.currentData() or 110

    # ─── 承音喂满所需的传律石估算 ──────────────────────────

    def _stone_target_level(self) -> int:
        """估算用的目标等级 = 上方等级下拉当前选中的等级。

        等级下拉在真实养成里也开放：110 未承音装备可以切到 115 看「按 115 阶
        承音上限」还差多少颗，切回去就看 110 的。估算只解释选中的那一阶，
        不再偷偷按承音目标等级投影。
        """
        return self._get_level()

    def _refresh_stone_estimate(self, *_args) -> None:
        """按当前词条行的数值重算传律石估算，并刷新独立卡片。"""
        label = getattr(self, "_lbl_stone_estimate", None)
        group = getattr(self, "_stone_group", None)
        if label is None or group is None:
            return
        affixes = [
            (row._index, str(row._combo_name.currentData() or ""),
             row._spin_value.value())
            for row in getattr(self, "_affix_rows", [])
            if row._combo_name.currentData()
        ]
        if not affixes:
            self._stone_breakdown = ""
            label.setText("")
            label.setToolTip("")
            group.setVisible(False)
            return
        from ....core.affix_cultivation import estimate_stones
        from ....core.config import get_game_config

        estimate = estimate_stones(
            affixes, self._stone_target_level(), game_config=get_game_config())
        # 明细要自报参照等级：同一个「几颗」在不同等阶差别很大，弹出来却
        # 不说是哪一阶的上限，用户没法判断这个数怎么来的。
        self._stone_breakdown = "\n".join((
            tr("按 {level} 阶承音上限估算：").format(
                level=estimate.target_level),
            estimate.breakdown(),
        ))
        label.setText(estimate.summary())
        label.setToolTip("")
        group.setVisible(True)

    def _show_stone_breakdown(self) -> None:
        """点击行尾 ? 立刻在按钮下方弹出逐条明细。

        明细是派生结论，塞进标签正文会把这一行撑成两行；做成点击展开的
        悬浮提示，既不占版面也不用用户先猜到哪里能悬停。
        """
        text = getattr(self, "_stone_breakdown", "")
        if not text:
            return
        button = self._btn_stone_help
        QToolTip.showText(
            button.mapToGlobal(QPoint(button.width(), button.height())),
            text, button)

    def _on_part_changed(self, _index: int):
        """部位改变时更新武器类型行可见性，并刷新词条候选"""
        part = self._combo_part.currentData()
        is_weapon = part == tr("武器")
        self._lbl_weapon_type.setVisible(is_weapon)
        self._combo_weapon_type.setVisible(is_weapon)
        # 部位变化时同步刷新普通词条和定音词条（初始化阶段跳过）
        if hasattr(self, '_affix_rows') and self._affix_rows:
            self._update_affix_rows()
        if hasattr(self, '_btn_dingyin'):
            self._dingyin_selected = ""
            self._refresh_dingyin_button()

    def _on_weapon_type_changed(self, _index: int):
        """武器类型改变时更新词条下拉列表"""
        if hasattr(self, "_affix_rows") and self._affix_rows:
            self._update_affix_rows()

    def _refresh_weapon_types(self):
        """刷新武器类型下拉"""
        from ....core.config import get_game_config
        self._combo_weapon_type.clear()
        for wt in get_game_config().get_weapon_types():
            self._combo_weapon_type.addItem(wt, wt)
        fit_combo_to_contents(self._combo_weapon_type, minimum=140)

    def _get_first_affix_names(self) -> list[str]:
        """当前部位在当前等级的首词条候选。

        模拟装备就是按所选等级现造的，所以首词条按该等级的生效范围过滤：
        115 不该再选得出 110 起已退役的首词条。
        """
        from ....core.config import get_game_config
        gc = get_game_config()
        part_name = self._combo_part.currentData()
        if not part_name:
            return []
        group_key = _PART_TO_GROUP.get(part_name, "")
        if not group_key:
            return []
        return gc.get_first_affixes(group_key, self._current_level())

    def _current_level(self) -> int:
        return int(self._combo_level.currentData() or 0)

    def _get_filtered_affix_names(self) -> list[str]:
        """根据当前部位和武器类型过滤普通词条列表

        1. 武器类型过滤：武学增效词条只保留当前武器类型绑定的那条
        2. 部位过滤：只保留可出现在当前部位的词条
        """
        from ....core.config import get_game_config
        gc = get_game_config()
        all_normal = gc.get_normal_affix_names()

        # 武器类型过滤（武学增效）
        weapon_type = self._combo_weapon_type.currentData() or ""
        wuxue_affix = gc.get_weapon_wuxue_affix(weapon_type) if weapon_type else ""
        all_wuxue = set(gc.get_wuxue_affix_names())

        # 部位过滤
        part_name = self._combo_part.currentData()
        if not part_name:
            return [name for name in all_normal if name not in all_wuxue or name == wuxue_affix]

        group_key = _PART_TO_GROUP.get(part_name, "")
        if not group_key:
            return [name for name in all_normal if name not in all_wuxue or name == wuxue_affix]

        part_display = gc.get_group_to_part().get(group_key, "")
        if not part_display:
            return [name for name in all_normal if name not in all_wuxue or name == wuxue_affix]

        level = self._current_level()
        return [
            name for name in all_normal
            if (name not in all_wuxue or name == wuxue_affix)
            and part_display in gc.get_affix_parts(name)
            and gc.is_affix_available(name, level)
        ]

    def _update_affix_rows(self):
        """武器类型或部位变化时重建所有词条行的下拉列表"""
        first_affixes = self._get_first_affix_names()
        filtered = self._get_filtered_affix_names()
        for i, row in enumerate(self._affix_rows):
            # 宫（首词条）使用首词条候选，商角徵羽使用普通词条过滤
            affix_list = first_affixes if i == 0 else filtered
            current = row._combo_name.currentData()
            row._combo_name.blockSignals(True)
            row._combo_name.clear()
            row._combo_name.addItem(tr("（空）"), "")
            for name in affix_list:
                row._combo_name.addItem(name, name)
            if current:
                idx = row._combo_name.findData(current)
                if idx >= 0:
                    row._combo_name.setCurrentIndex(idx)
                else:
                    row._combo_name.setCurrentIndex(0)
            fit_combo_to_contents(row._combo_name, minimum=220)
            row._combo_name.blockSignals(False)
            row._refresh_cap_info()
            row._update_pct()
        # 上面重建下拉时 blockSignals，选中项被静默清空/改变也不会触发
        # currentIndexChanged，这里手动补一次刷新。
        self._refresh_affix_warning()
        self._refresh_stone_estimate()

    def _on_level_changed(self, _index: int):
        """等级变化时刷新词条候选、满值和百分比。

        模拟装备的候选必须一起重建：换到 115 还留着该等级已退役的词条，
        存出来就是一件游戏里造不出来的装备。

        真实养成相反——那里词条是装备上的既有事实，重建下拉会把该等级已退役
        的旧词条从候选里抹掉、连带把那一行的选中值清空，承音就变成了「删
        词条」而被写入校验拒掉。被合并的词条改由 _sync_rows_for_level 按升级表
        改名，不靠重建下拉。
        """
        if self._is_real_development:
            from ....core.config import get_game_config

            game_config = get_game_config()
            self._sync_rows_for_level(self._get_level(), game_config)
            self._sync_chengyin_for_level(self._get_level())
            if self._check_chengyin.isChecked() and self._may_clamp_values(
                    self._get_level()):
                # 换到更高的承音目标后，原等级的顶值可能超过新上限。
                self._clamp_rows_to_chengyin_caps(
                    self._get_level(), game_config)
            self._update_dingyin_pct()
            self._refresh_stone_estimate()
            return
        self._update_affix_rows()
        for row in self._affix_rows:
            row._refresh_cap_info()
        self._update_dingyin_pct()
        self._refresh_stone_estimate()

    def _get_normal_affix_names(self) -> list[str]:
        """获取普通词条列表"""
        from ....core.config import get_game_config
        return get_game_config().get_normal_affix_names()

    def _is_right_side_part(self) -> bool:
        """判断当前部位是否为防具（冠胄/胸甲/胫甲/腕甲）"""
        part_name = self._combo_part.currentData()
        if not part_name:
            return False
        group_key = _PART_TO_GROUP.get(part_name, "")
        return group_key in ("head", "chest", "leg", "wrist")

    def _get_dingyin_groups(self) -> list[str]:
        """获取防具定音词条的分组列表（指定技能增效的 _aliases keys）

        根据 default_school 排序：将包含流派名的分组提到最前。
        仅返回当前部位有合法词条的分组。
        """
        from ....core.config import get_game_config
        gc = get_game_config()
        # 获取指定技能增效分类的分组
        # "指定技能增效" 是 attributes.yaml 里 affix_caps 段的分类 key，
        # 裸中文的游戏配置数据，从不过 tr()，这里也不能过 tr()（同
        # equip_parser/dingyin_parser.py 的 _DINGYIN_CATEGORIES）。
        groups = gc.get_alias_groups_for_category("指定技能增效")
        if not groups:
            return []
        group_keys = list(groups.keys())

        # 过滤掉当前部位无合法词条的分组
        part_name = self._combo_part.currentData()
        if part_name:
            group_key_for_part = _PART_TO_GROUP.get(part_name, "")
            if group_key_for_part:
                part_display = gc.get_group_to_part().get(group_key_for_part, "")
                if part_display:
                    group_keys = [
                        g for g in group_keys
                        if any(
                            part_display in gc.get_affix_parts(a)
                            for a in groups[g]
                        )
                    ]

        # 根据 default_school 排序
        if self._default_school:
            # 将包含流派名的分组提到最前
            def sort_key(g: str) -> int:
                return 0 if self._default_school in g else 1
            group_keys.sort(key=sort_key)

        return group_keys

    def _get_dingyin_affixes_by_group(self, group_key: str) -> list[str]:
        """获取指定分组的定音词条列表（按当前部位过滤）"""
        from ....core.config import get_game_config
        gc = get_game_config()
        # "指定技能增效" 是 attributes.yaml 里 affix_caps 段的分类 key，
        # 裸中文的游戏配置数据，从不过 tr()，这里也不能过 tr()（同
        # equip_parser/dingyin_parser.py 的 _DINGYIN_CATEGORIES）。
        groups = gc.get_alias_groups_for_category("指定技能增效")
        affixes = groups.get(group_key, [])
        # 按当前部位过滤
        part_name = self._combo_part.currentData()
        if not part_name:
            return affixes
        group_key_for_part = _PART_TO_GROUP.get(part_name, "")
        if not group_key_for_part:
            return affixes
        part_display = gc.get_group_to_part().get(group_key_for_part, "")
        if not part_display:
            return affixes
        return [
            a for a in affixes
            if part_display in gc.get_affix_parts(a)
        ]

    def _get_dingyin_affixes_filtered(self) -> list[str]:
        """获取当前部位的定音词条列表（按部位过滤，平铺）"""
        from ....core.config import get_game_config
        gc = get_game_config()
        all_dingyin = gc.get_dingyin_affix_names()
        part_name = self._combo_part.currentData()
        if not part_name:
            return all_dingyin
        group_key = _PART_TO_GROUP.get(part_name, "")
        if not group_key:
            return all_dingyin
        part_display = gc.get_group_to_part().get(group_key, "")
        if not part_display:
            return all_dingyin
        return [
            name for name in all_dingyin
            if part_display in gc.get_affix_parts(name)
        ]

    def _refresh_dingyin_button(self):
        """刷高级联菜单按钮文本"""
        if hasattr(self, '_btn_dingyin'):
            self._btn_dingyin.setText(self._dingyin_selected or tr("（无）"))

    def _show_dingyin_cascade_menu(self):
        """显示定音词条级联菜单（攻具部位平铺，防具按流派分组）"""
        from PyQt6.QtWidgets import QMenu
        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu {
                background-color: palette(base);
                border: 1px solid palette(mid);
                padding: 4px 0px;
            }
            QMenu::item {
                padding: 6px 32px 6px 20px;
                min-width: 120px;
            }
            QMenu::item:selected {
                background-color: #0078D7;
                color: white;
            }
            QMenu::separator {
                height: 1px;
                background: palette(midlight);
                margin: 4px 8px;
            }
        """)
        if self._is_right_side_part():
            # 防具：按流派分组（指定技能增效）
            groups = self._get_dingyin_groups()
            for group_name in groups:
                affixes = self._get_dingyin_affixes_by_group(group_name)
                if not affixes:
                    continue
                submenu = menu.addMenu(group_name)
                for affix_name in affixes:
                    action = submenu.addAction(affix_name)
                    action.setData(affix_name)
                    action.triggered.connect(
                        lambda checked, n=affix_name: self._on_dingyin_affix_selected(n))
        else:
            # 攻具的三个物理部位：平铺显示
            affixes = self._get_dingyin_affixes_filtered()
            for affix_name in affixes:
                action = menu.addAction(affix_name)
                action.setData(affix_name)
                action.triggered.connect(
                    lambda checked, n=affix_name: self._on_dingyin_affix_selected(n))
        # 真实装备可以无成本切换已有定音词条，但不能借编辑器删除定音。
        if not self._is_real_development:
            menu.addSeparator()
            none_action = menu.addAction(tr("（无）"))
            none_action.setData("")
            none_action.triggered.connect(
                lambda: self._on_dingyin_affix_selected(""))
        menu.exec(self._btn_dingyin.mapToGlobal(self._btn_dingyin.rect().bottomLeft()))

    def _on_dingyin_affix_selected(self, affix_name: str):
        """级联菜单选中词条"""
        self._dingyin_selected = affix_name
        self._refresh_dingyin_button()
        self._update_dingyin_pct()

    def _load_data(self):
        """加载已有数据到对话框"""
        data = self._equip_data
        # 部位
        part_name = data.get("type", "")
        from ....core.config import get_game_config
        gc = get_game_config()
        type_to_group = gc.get_type_to_group()
        # 根据 type 找到对应的对话框部位选择
        group = type_to_group.get(part_name, "")
        if group == "weapon":
            # 武器具体名称 → 对话框选"武器"，并选中具体武器类型
            idx = self._combo_part.findData(tr("武器"))
            if idx >= 0:
                self._combo_part.setCurrentIndex(idx)
            idx = self._combo_weapon_type.findText(part_name)
            if idx >= 0:
                self._combo_weapon_type.setCurrentIndex(idx)
        elif group:
            # 非武器部位
            dialog_part = gc.get_group_to_part().get(group, "")
            idx = self._combo_part.findData(dialog_part)
            if idx >= 0:
                self._combo_part.setCurrentIndex(idx)
        # 根据武器类型刷新词条下拉
        self._update_affix_rows()

        # 名称
        self._edit_name.setText(data.get("name", ""))

        # 等级
        level = data.get("level", 110)
        idx = self._combo_level.findData(level)
        if idx >= 0:
            self._combo_level.setCurrentIndex(idx)

        # 品质
        quality = data.get("quality", "gold")
        idx = self._combo_quality.findData(quality)
        if idx >= 0:
            self._combo_quality.setCurrentIndex(idx)

        # 承音（此时真实养成的勾选还没接上侧效果，只是回填状态）
        self._set_chengyin_checked_silently(bool(data.get("is_chengyin")))

        # 词条
        for i, row in enumerate(self._affix_rows, 1):
            row.set_data(data.get(f"affix_{i}"))

        # 定音
        dingyin = data.get("dingyin")
        if dingyin and dingyin.get("name"):
            dingyin_name = dingyin["name"]
            self._dingyin_selected = dingyin_name
            self._refresh_dingyin_button()
            self._spin_dingyin.setValue(dingyin.get("value", 0.0))
            self._update_dingyin_pct()

    def _configure_real_development(self) -> None:
        """真实装备只开放实际允许的转律、承音和数值培养。"""
        self._context_label.setText(tr(
            "真实装备的既定属性不可修改  ·  "
            "仅支持转律、承音和词条数值培养"
        ))
        for widget in (
            self._combo_part,
            self._combo_weapon_type,
            self._edit_name,
            self._combo_quality,
        ):
            widget.setEnabled(False)

        dingyin = self._equip_data.get("dingyin") or {}
        has_dingyin = bool(dingyin.get("name"))
        self._btn_dingyin.setEnabled(has_dingyin)
        if not has_dingyin:
            self._btn_dingyin.setToolTip(tr("此装备没有可切换的普通定音词条"))
        can_grow_values = can_cultivate_affix_values(self._equip_data)
        # 满定音与满承音是两条独立假设；普通定音不要求装备已经承音。
        self._spin_dingyin.setEnabled(has_dingyin)
        if has_dingyin:
            self._spin_dingyin.setMinimum(float(dingyin.get("value") or 0.0))
        else:
            self._spin_dingyin.setToolTip(tr("此装备没有可培养的定音词条"))

        current_level = int(self._equip_data.get("level") or 0)
        from ....core.config import get_game_config
        game_config = get_game_config()
        configs = sorted(
            game_config.get_level_configs(), key=lambda item: item.level)
        current_config = next(
            (item for item in configs if item.level == current_level), None)
        self._real_next_level = next(
            (item.level for item in configs if item.level > current_level), None)
        # 已在本赛季最高等阶的装备升无可升，承音就是原地承音：只标记承音、
        # 等级不变，词条数值落到承音上限。
        self._real_chengyin_level = (
            current_level
            if current_level >= game_config.current_equip_level()
            else self._real_next_level
        )
        reason = self._chengyin_blocked_reason(
            current_level, current_config, game_config)
        self._row_level = current_level
        # 等级下拉列出全部已配置等阶：已承音装备也要能切到更高阶——它仍可
        # 继续承音升阶，换装决策也要用更高阶的上限与传律石来比。
        self._rebuild_real_level_options(current_level)

        # 承音直接对复选框操作。已承音的装备状态不可撤销、只读展示，但等级
        # 仍可通过上面的下拉继续往上承音。
        already_chengyin = bool(self._equip_data.get("is_chengyin"))
        self._set_chengyin_checked_silently(already_chengyin)
        self._check_chengyin.setEnabled(not already_chengyin and reason is None)
        if already_chengyin:
            can_continue = reason is None and self._real_chengyin_level != current_level
            hint = (tr("已承音，可继续承音到 {level} 阶（用等级下拉）").format(
                        level=self._real_chengyin_level)
                    if can_continue
                    else tr("该装备已经承音，承音状态不能撤销"))
        elif reason is not None:
            hint = reason
        elif self._real_chengyin_level == current_level:
            hint = tr("原地承音：等级不变，词条数值落到承音上限")
        else:
            hint = tr("勾选后按 {level} 阶承音上限记录").format(
                level=self._real_chengyin_level)
        self._check_chengyin.setToolTip(hint)
        self._check_chengyin.toggled.connect(self._on_chengyin_toggled)

        from ....core.loadout.transmute import (
            judge_transmute_eligibility,
            transmute_candidates,
            transmute_target_value,
        )

        game_config = get_game_config()
        eligibility = judge_transmute_eligibility(
            self._equip_data, game_config)
        candidates = (
            transmute_candidates(
                self._equip_data, game_config, slots=eligibility.slots)
            if eligibility.eligible else {}
        )
        transmutable_slots = set(candidates)
        for index, row in enumerate(self._affix_rows, 1):
            old = self._equip_data.get(f"affix_{index}") or {}
            if not old.get("name"):
                row.setEnabled(False)
                continue

            # 与毕业率转律建议使用同一候选集，避免真实装备编辑能选到精准等
            # 游戏转律词库不会产出的词条。原词条保留为“取消修改”的入口。
            old_name = str(old.get("name") or "")
            choices = [old_name, *candidates.get(index, [])]
            row._combo_name.blockSignals(True)
            row._combo_name.clear()
            for name in choices:
                row._combo_name.addItem(name, name)
            row._combo_name.setCurrentIndex(0)
            fit_combo_to_contents(row._combo_name, minimum=220)
            row._combo_name.blockSignals(False)

            def update_minimum(_index=0, *, item=row, original=old):
                selected = item._combo_name.currentData()
                unchanged = selected == original.get("name")
                minimum = (float(original.get("value") or 0.0)
                           if unchanged else 0.0)
                item._spin_value.setMinimum(minimum)
                if not unchanged and selected:
                    target = transmute_target_value(
                        selected, self._get_level(),
                        bool(self._equip_data.get("is_chengyin")), game_config)
                    item._spin_value.setValue(float(target or 0.0))
                elif can_grow_values:
                    item._prefill_value()
                else:
                    # disabled 只阻止用户输入，不能阻止 radio/下拉信号程序化改值。
                    item._spin_value.setValue(
                        float(original.get("value") or 0.0))
                item._spin_value.setEnabled(
                    can_grow_values or not unchanged)

            row._combo_name.currentIndexChanged.connect(update_minimum)
            update_minimum()
            row._combo_name.setEnabled(index in transmutable_slots)
            # 两项都不可操作时禁用整行，让名称、数值和说明统一呈灰色。
            row.setEnabled(
                row._combo_name.isEnabled() or row._spin_value.isEnabled())

    def _chengyin_blocked_reason(self, level: int, level_config,
                                 game_config) -> str | None:
        """这件装备还能不能继续承音的原因；能时返回 None。

        已承音的装备同样能继续承音到下一阶（105 → 110 → 115 逐阶上去），
        所以这里不再因为「已经承音」而拦下——不可变的只是「已承音」这个
        状态本身，等级仍然可以往上走。
        """
        if not game_config.can_chengyin_this_season(level):
            return tr("本赛季 {floor} 阶以下的装备已不能承音").format(
                floor=game_config.current_min_chengyin_level())
        if level_config is None or not level_config.allow_chengyin:
            return tr("该等级的装备不支持承音")
        if not self._real_chengyin_level:
            return tr("没有更高的已配置等级")
        return None

    def _rebuild_real_level_options(self, current_level: int) -> None:
        """真实养成的等级下拉：列出全部已配置等级，默认停在装备当前等级。

        这里不能只给「合法承音目标」：已承音的 110 阶装备永远停在 110，但它
        仍需要能切到 115，看「按 115 阶承音上限还差多少颗」再决定要不要换装。
        因此下拉同时承担两件事——切到该装备的承音目标时就是真实升阶（会同时
        勾上承音），切到别的等阶只影响词条上限与传律石估算；真正能不能存由
        写入校验按承音规则判定，各按钮不会因此造出静默的非法状态。
        """
        from ....core.config import get_game_config

        levels = sorted(
            item.level for item in get_game_config().get_level_configs())
        self._combo_level.blockSignals(True)
        self._combo_level.clear()
        for level in levels:
            self._combo_level.addItem(str(level), level)
        index = self._combo_level.findData(current_level)
        if index >= 0:
            self._combo_level.setCurrentIndex(index)
        self._combo_level.blockSignals(False)
        self._combo_level.setEnabled(len(levels) > 1)
        self._combo_level.setToolTip(tr(
            "切换等级可查看该等级的词条上限与传律石估算；"
            "选到本装备的承音目标等级时会同时勾选承音"))

    def _sync_rows_for_level(self, level: int, game_config) -> None:
        """按升级表换掉跨等阶被合并的词条名，并刷新各行上限。

        跨等阶时旧词条会换成合并后的新词条（115 起单体/群体奇术增伤 →
        全奇术增伤）。这是同一条词条改名、不是转律：不打 is_transferred，
        也不走 update_minimum 那套转律联动。漏了这步，保存会把改名当成转律
        产出，白白占掉这件装备唯一的转律名额并触发冷却。

        只改「仍停在升级表期望名」的行：用户手动换过（转律）的行保持不动。
        """
        original_level = int(self._equip_data.get("level") or 0)
        previous_level = int(getattr(self, "_row_level", original_level) or original_level)
        if previous_level == level:
            self._row_level = level
        for index, row in enumerate(self._affix_rows, 1):
            base = str((self._equip_data.get(f"affix_{index}") or {}).get("name") or "")
            if base and previous_level != level:
                before = (game_config.resolve_affix_upgrade(
                    base, original_level, previous_level) or base)
                after = (game_config.resolve_affix_upgrade(
                    base, original_level, level) or base)
                current = str(row._combo_name.currentData() or "")
                if after != before and current == before:
                    row._combo_name.blockSignals(True)
                    if row._combo_name.findData(after) < 0:
                        row._combo_name.addItem(after, after)
                    row._combo_name.setCurrentIndex(
                        row._combo_name.findData(after))
                    row._combo_name.blockSignals(False)
                    row._spin_value.setMinimum(0.0)
            row._refresh_cap_info()
        self._row_level = level

    def _may_clamp_values(self, level: int) -> bool:
        """该等级下是否允许把数值截断到承音上限。

        往低于原等级的等阶切只是「按那一阶看看」，不能顺手把用户已填的数值
        截掉——那样切回去数字就变了。
        """
        return level >= int(self._equip_data.get("level") or 0)

    def _sync_chengyin_for_level(self, level: int) -> None:
        """等级与承音勾选互为因果：选到承音目标就等于要承音，选回原等级就取消。

        游戏里提升等级只能是承音的结果，所以「选了目标等级却没勾承音」必然
        被写入校验拒掉；反过来「勾着承音却停在原等级」也不是等价操作。这里
        直接替用户对齐，静默改值不触发 _on_chengyin_toggled。
        """
        if self._equip_data.get("is_chengyin"):
            return
        if not self._check_chengyin.isEnabled():
            return
        original_level = int(self._equip_data.get("level") or 0)
        target = int(getattr(self, "_real_chengyin_level", 0) or 0)
        should_check = bool(target) and level == target != original_level
        if should_check != self._check_chengyin.isChecked():
            self._set_chengyin_checked_silently(should_check)

    def _set_chengyin_checked_silently(self, checked: bool) -> None:
        """程序化改承音勾选，不触发侧效果（避免自己触发自己的截断逻辑）。"""
        self._loading_chengyin = True
        try:
            self._check_chengyin.setChecked(checked)
        finally:
            self._loading_chengyin = False

    def _on_chengyin_toggled(self, checked: bool) -> None:
        """承音复选框：勾选即承音（带等级与数值截断），取消要按规则拦截。"""
        if not self._is_real_development or getattr(self, "_loading_chengyin", False):
            return
        from ....core.config import get_game_config

        game_config = get_game_config()
        if not checked:
            if self._equip_data.get("is_chengyin"):
                # 承音状态不能撤销。已承音装备的勾选框本来就是禁用的，这里只是
                # 程序化改值时把状态复原；用户看到的原因是控件提示，不必弹窗。
                self._set_chengyin_checked_silently(True)
                return
            self._refresh_stone_estimate()
            return
        # 等级还停在原等级时，勾选承音就把它带到该装备的承音目标等级；
        # 改等级会走 _on_level_changed 完成改名与上限刷新。
        target = int(getattr(self, "_real_chengyin_level", 0) or 0)
        if target and self._get_level() != target:
            index = self._combo_level.findData(target)
            if index >= 0:
                self._combo_level.setCurrentIndex(index)
        if self._may_clamp_values(self._get_level()):
            self._clamp_rows_to_chengyin_caps(self._get_level(), game_config)
        self._refresh_stone_estimate()

    def _clamp_rows_to_chengyin_caps(self, level: int, game_config) -> None:
        """承音装备的词条数值不得超过该等级的承音上限，超出的截断。

        转律产出的词条同样截断——承音上限是这一级的硬顶，不因为这一条是
        转来的就例外。
        """
        from ....core.affix_cap import affix_cap_value

        for row in self._affix_rows:
            name = str(row._combo_name.currentData() or "")
            if not name:
                continue
            cap = affix_cap_value(level, name, chengyin=True,
                                  game_config=game_config)
            if cap is None:
                continue
            if row._spin_value.minimum() > cap:
                row._spin_value.setMinimum(0.0)
            if row._spin_value.value() > cap:
                row._spin_value.setValue(float(cap))

    def _build_real_development_data(self) -> dict:
        """以扫描快照为基底，只覆盖允许养成的字段。"""
        from ....core.affix_cap import affix_cap_value, affix_dict_cap_pct
        from ....core.config import get_game_config
        from ....core.equip_parser.models import make_fingerprint
        from ....core.numbers import to_float

        game_config = get_game_config()
        result = copy.deepcopy(self._equip_data)
        old_level = int(self._equip_data.get("level") or 0)
        result["level"] = self._get_level()
        result["is_chengyin"] = self._check_chengyin.isChecked()
        # 承音上限是这一级的硬顶：承音装备的词条数值一律不得超过它，转律
        # 产出的那一条也不例外。
        chengyin = bool(result["is_chengyin"])
        name_changed = False
        for index, row in enumerate(self._affix_rows, 1):
            old = self._equip_data.get(f"affix_{index}") or {}
            affix = row.get_data()
            if affix is None:
                result.pop(f"affix_{index}", None)
                continue
            # 跨等阶被合并的词条只是换了名字，不是转律，不打转律标记、也不
            # 触发转律冷却。
            expected = str(old.get("name") or "")
            if expected:
                expected = game_config.resolve_affix_upgrade(
                    expected, old_level, result["level"]) or expected
            if affix.get("name") != expected:
                affix["is_transferred"] = True
                # 换了名字就是真转律产出，不再是"切回原词条"那一种
                affix.pop("is_original", None)
                name_changed = True
            elif old.get("is_transferred"):
                affix["is_transferred"] = True
            if chengyin:
                cap = affix_cap_value(
                    result["level"], str(affix.get("name") or ""),
                    chengyin=True, game_config=game_config)
                if cap is not None and to_float(affix.get("value")) > cap:
                    affix["value"] = float(cap)
            pct = affix_dict_cap_pct(
                affix, result["level"], game_config=game_config)
            if pct is None:
                affix.pop("cap_pct", None)
            else:
                affix["cap_pct"] = pct
            result[f"affix_{index}"] = affix

        old_dingyin = self._equip_data.get("dingyin") or {}
        if old_dingyin.get("name"):
            dingyin = copy.deepcopy(old_dingyin)
            dingyin["name"] = self._dingyin_selected
            dingyin["value"] = round(self._spin_dingyin.value(), 1)
            pct = affix_dict_cap_pct(
                dingyin, result["level"], game_config=game_config)
            if pct is None:
                dingyin.pop("cap_pct", None)
            else:
                dingyin["cap_pct"] = pct
            result["dingyin"] = dingyin

        extra = copy.deepcopy(self._equip_data.get("_extra") or {})
        extra["is_mock"] = False
        extra["affix_count"] = sum(
            bool((result.get(f"affix_{index}") or {}).get("name"))
            for index in range(1, 6)
        )
        result["_extra"] = extra
        if name_changed:
            result["cooldown_expires_at"] = next_cooldown_expiry(
                self._equip_data.get("cooldown_expires_at"),
                days=game_config.get_equipment_cooldown_days(),
                carryover=(
                    game_config.is_equipment_cooldown_carryover_enabled()),
            )
            result["cooldown_kind"] = "transmute"
            result["cooldown_state"] = "cooling"
        result["_fp"] = make_fingerprint(result)
        return result

    def _validate_real_development(self, result: dict) -> str | None:
        """养成合法性交给仓储同款规则，这里只补一条交互约束。

        规则单写一份（core.loadout.development_rules），对话框放行的改动
        到了写入边界就不会再被拒。
        """
        from ....core.loadout.development_rules import check_real_development

        old = self._equip_data
        reason = check_real_development(old, result)
        if reason:
            return reason
        if not self._has_development_change(result):
            return tr("未对装备进行任何养成修改")
        return None

    def _has_development_change(self, result: dict) -> bool:
        """是否真的动过：承音、等级、词条或定音任一变化。"""
        old = self._equip_data
        if bool(result.get("is_chengyin")) != bool(old.get("is_chengyin")):
            return True
        if result.get("level") != old.get("level"):
            return True
        before_dingyin = old.get("dingyin") or {}
        after_dingyin = result.get("dingyin") or {}
        if (before_dingyin.get("name") != after_dingyin.get("name")
                or float(after_dingyin.get("value") or 0.0)
                != float(before_dingyin.get("value") or 0.0)):
            return True
        for index in range(1, 6):
            before = old.get(f"affix_{index}") or {}
            after = result.get(f"affix_{index}") or {}
            if before.get("name") != after.get("name"):
                return True
            if (float(after.get("value") or 0.0)
                    != float(before.get("value") or 0.0)):
                return True
        return False

    def _update_dingyin_pct(self):
        """更新定音词条的满值和百分比标签"""
        name = self._dingyin_selected
        if not name:
            self._lbl_dingyin_cap_val.setText("")
            self._lbl_dingyin_pct.setText("")
            self._dingyin_cap = 0.0
            return
        from ....core.config import get_game_config
        gc = get_game_config()
        level = self._get_level()
        caps_info = gc.get_affix_caps(level, name)
        if caps_info and caps_info.get("cap"):
            self._dingyin_cap = caps_info["cap"]
            self._lbl_dingyin_cap_val.setText(str(self._dingyin_cap))
            value = self._spin_dingyin.value()
            self._lbl_dingyin_pct.setText(f"{value / self._dingyin_cap * 100:.1f}%")
        else:
            self._dingyin_cap = 0.0
            self._lbl_dingyin_cap_val.setText("")
            self._lbl_dingyin_pct.setText("")

    def _refresh_affix_warning(self, *_args):
        """词条名一变化就重新校验并把结果实时显示在按钮左侧（红字，不阻塞填写）。

        跟 _on_accept 共用同一份 _validate_affix_rules，保证「保存前提示的」
        和「保存时真正拦截的」永远是同一条规则、同一句话，不会两边不一致。
        """
        if not hasattr(self, "_lbl_affix_warning"):
            return  # 初始化阶段词条行尚未创建完，信号还没接好前不会走到这里
        result = self._build_equip_data()
        error = self._validate_affix_rules(result) if result else None
        self._lbl_affix_warning.setText(error or "")
        self._lbl_affix_warning.setVisible(bool(error))

    def _on_accept(self):
        """确认按钮处理

        填写过程中不做任何约束（下拉候选不互相排除、不限制数量），只在点击
        确认保存时统一校验拦截；期间已经通过 _refresh_affix_warning 实时把
        同样的校验结果显示在按钮左侧，这里再拦一次是保存动作本身的最终把关。
        """
        name = self._edit_name.text().strip()
        if not name:
            QMessageBox.warning(self, tr("提示"), tr("请输入装备名称"))
            return

        # 构建装备数据
        result = self._build_equip_data()
        if result is None:
            return

        if self._is_real_development:
            error = self._validate_real_development(result)
            if error:
                QMessageBox.warning(self, tr("提示"), error)
                return

        error = self._validate_affix_rules(result)
        if error:
            QMessageBox.warning(self, tr("提示"), error)
            return

        self._result_data = result
        self.accept()

    def _validate_affix_rules(self, result: dict) -> str | None:
        """校验模拟装备是否为游戏可产出的组合，不合法返回中文提示。

        判定本身不在这里实现，统一走全局的
        :mod:`lvjiang.apps.yysls.core.equip_validator`，保证「创建模拟装备时
        拦下的」和「扫描真实装备时标记的」永远是同一套规则、同一句话。

        **数值超上限（cap_overflow）不在此拦截**：它不是组合非法，而是数值
        异常，允许保存但会被标记进 ``_extra.illegal_equip``，由装备卡片上的
        「!」提醒用户校正。其余（词条重复、属攻超量、神力超量、神力为转律
        产出）一律拦下，不保存、不关闭对话框。
        """
        from ....core.equip_validator import validate_combination_dict

        blocking = validate_combination_dict(result)
        return blocking[0].message if blocking else None

    def _build_equip_data(self) -> dict | None:
        """构建装备数据字典"""
        if self._is_real_development:
            return self._build_real_development_data()

        from ....core.config import get_game_config
        gc = get_game_config()

        # 确定类型
        part = self._combo_part.currentData()
        if part == tr("武器"):
            equip_type = self._combo_weapon_type.currentData() or "剑"
        else:
            equip_type = part

        level = self._combo_level.currentData() or 110
        quality = self._combo_quality.currentData() or "gold"
        is_chengyin = self._check_chengyin.isChecked()

        result = {
            "type": equip_type,
            "name": self._edit_name.text().strip(),
            "level": level,
            "quality": quality,
            "is_chengyin": is_chengyin,
        }

        # 基础属性（使用全局映射，part 可能是 "武器" 或具体部位名）
        group_key = gc.get_type_to_group().get(part, "ring")
        min_val, max_val = gc.get_base_attr_values(group_key, level, quality)
        if min_val is not None:
            if group_key == "weapon":
                # 武器有区间
                result["base_attr"] = {"name": tr("外功攻击"), "value": [min_val, max_val]}
            else:
                # 其他部位是点值
                base_attr_name = self._get_base_attr_name(group_key)
                result["base_attr"] = {"name": base_attr_name, "value": min_val}
        result["base_attr_2"] = None

        # 词条
        mode = self._get_affix_mode()
        for i, row in enumerate(self._affix_rows, 1):
            affix_data = row.get_data()
            if affix_data:
                # 词条行按模式预填过数值了；这里只兜底行内没解析到上限
                # （cap_pct 算不出来）的情况。承音上限取配置原值，落库仍
                # 对齐到 1 位小数——否则同一件装备的手填快照和实测快照会
                # 因 114.12 / 114.1 生成不同指纹。
                if (mode in (_MODE_MAX_CY, _MODE_MAX_VAL)
                        and affix_data.get("cap_pct") is None):
                    cap = affix_cap_value(
                        level, affix_data["name"],
                        chengyin=(mode == _MODE_MAX_CY), game_config=gc)
                    if cap is not None:
                        affix_data["value"] = round(cap, 1)
                # cap_pct 是派生缓存，凡是写过 value 就无条件重算，
                # 不能留下 value 已改、cap_pct 还停在旧比例的脏数据。
                pct = affix_cap_pct(
                    level, affix_data["name"], affix_data.get("value"),
                    game_config=gc)
                if pct is None:
                    affix_data.pop("cap_pct", None)
                else:
                    affix_data["cap_pct"] = pct
                result[f"affix_{i}"] = affix_data

        # 定音
        dingyin_name = self._dingyin_selected
        if dingyin_name:
            dingyin_value = round(self._spin_dingyin.value(), 1)
            dingyin_data = {
                "name": dingyin_name,
                "value": dingyin_value,
            }
            # 派生缓存：与 value 同一口径现算
            pct = affix_cap_pct(
                level, dingyin_name, dingyin_value, game_config=gc)
            if pct is not None:
                dingyin_data["cap_pct"] = pct
            result["dingyin"] = dingyin_data
        else:
            result["dingyin"] = None

        # _extra
        result["_extra"] = {"is_mock": True, "affix_count": sum(1 for i in range(1, 6) if f"affix_{i}" in result)}

        # 数值超上限只标记不拦截（组合类违规由 _on_accept 拦下，走不到这里保存）
        from ....core.equip_validator import ILLEGAL_KEY, validate_equipment_dict
        reasons = [r.message for r in validate_equipment_dict(result)]
        if reasons:
            result["_extra"][ILLEGAL_KEY] = reasons

        # _fp：模拟装备指纹自动添加 mock_ 前缀
        from ....core.equip_parser.models import make_fingerprint
        result["_fp"] = make_fingerprint(result, is_mock=True)

        return result

    def _get_affix_mode(self) -> int:
        """获取当前词条数值模式"""
        if self._radio_mode_max_val.isChecked():
            return _MODE_MAX_VAL
        elif self._radio_mode_max_cy.isChecked():
            return _MODE_MAX_CY
        return _MODE_CUSTOM

    def _on_affix_mode_changed(self, checked: bool):
        """词条数值模式切换时，立即更新已有词条的数值"""
        if not checked:
            return
        if not hasattr(self, '_affix_rows'):
            return
        mode = self._get_affix_mode()
        if mode == _MODE_CUSTOM:
            return
        from ....core.config import get_game_config
        gc = get_game_config()
        level = self._get_level()
        can_fill_affixes = (
            not self._is_real_development
            or can_cultivate_affix_values(self._equip_data)
        )
        if can_fill_affixes:
            for row in self._affix_rows:
                name = row._combo_name.currentData()
                if not name:
                    continue
                cap = affix_cap_value(
                    level, name, chengyin=(mode == _MODE_MAX_CY),
                    game_config=gc)
                if cap is None:
                    continue
                if mode in (_MODE_MAX_VAL, _MODE_MAX_CY):
                    row._spin_value.setValue(cap)
        # 定音词条也同步更新（定音不受承音限制，两种模式都取上限）
        dingyin_name = self._dingyin_selected
        if dingyin_name and mode in (_MODE_MAX_VAL, _MODE_MAX_CY):
            cap = affix_cap_value(
                level, dingyin_name, chengyin=False, game_config=gc)
            if cap:
                self._spin_dingyin.setValue(cap)
        self._refresh_stone_estimate()

    def _get_base_attr_name(self, group_key: str) -> str:
        """根据部位获取基础属性名"""
        name_map = {
            "ring": tr("最小外功攻击"),
            "pendant": tr("最大外功攻击"),
            "head": tr("气血最大值"),
            "chest": tr("气血最大值"),
            "leg": tr("气血最大值"),
            "wrist": tr("气血最大值"),
        }
        return name_map.get(group_key, tr("气血最大值"))

    def get_result(self) -> dict | None:
        """获取结果数据"""
        return self._result_data
