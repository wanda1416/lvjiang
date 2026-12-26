"""燕云「战斗属性」Tab

展示角色最终战斗属性（基础属性 + 装备 + 弓玦），支持选择基础属性。
流派由备战方案的武学组合派生，方案与弓玦控件由外层备战方案行承载。
"""
from __future__ import annotations

from loguru import logger
from PyQt6.QtCore import Qt, QTimer, pyqtSlot
from PyQt6.QtWidgets import (
    QCheckBox,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from lvjiang.ui.users.user_toolbar import REFRESH_BTN_STYLE as _REFRESH_BTN_STYLE
from lvjiang.ui.users.user_toolbar import add_user_nav_buttons
from lvjiang.ui.widgets.button_styles import apply_button_style
from lvjiang.ui.widgets.combo_box import AutoWidthComboBox
from lvjiang.ui.widgets.layout_helpers import fit_combo_to_contents

from ......i18n import tr
from ....core.combat.combat_attrs import (
    COMBAT_ATTR_FIELDS,
    GONGJUE_TYPES,
    CombatAttributes,
    JudgmentOutcomeRates,
    calculate_judgment_outcomes,
    format_value,
    talent_dim_delta,
)
from ...events import get_event_hub
from .cards import CombatCardsMixin
from .graduation import CombatGraduationMixin
from .layout import (
    DISPLAY_MODE_FULL,
    CombatLayoutMixin,
)
from .layout_strategies import CardLayoutStrategy, FullCardLayout
from .play_style_dialog import PlayStyleDialogMixin

# 攻击属性字段：显示时四舍五入取整
_ATTACK_FIELDS = frozenset({
    "min_outer", "max_outer",
    "min_mingjin", "max_mingjin",
    "min_lieshi", "max_lieshi",
    "min_pozhu", "max_pozhu",
    "min_qiansi", "max_qiansi",
    "min_wuxiang", "max_wuxiang",
})

# 弓玦类型候选
_GONGJUE_TYPES = ["", *GONGJUE_TYPES]

# ─── 战斗属性展示模式 ─────────────────────────────────────────
# 常量已从 layout.py 导入，此处不再重复定义

_YELLOW_VALUE_COLOR = "#D97706"


class _JudgmentOutcomePopup(QFrame):
    """最终伤害判定率浮窗；失去焦点后由 Qt 自动关闭。"""

    def __init__(
        self, rates: JudgmentOutcomeRates, parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent, Qt.WindowType.Popup)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setMinimumWidth(330)
        self.setStyleSheet(
            "QFrame { background: palette(base); border: 1px solid palette(mid); "
            "border-radius: 5px; }"
            "QLabel { border: none; }"
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)
        title = QLabel(tr("最终伤害判定率"))
        title.setStyleSheet("font-size: 14px; font-weight: 600;")
        layout.addWidget(title)

        def pct(value: float) -> str:
            return f"{value:.2%}"

        judgment_grid = QGridLayout()
        judgment_grid.setHorizontalSpacing(14)
        judgment_grid.setVerticalSpacing(6)
        judgment_rows = (
            (tr("判定精准"), tr("白字精准率"), rates.white_precision,
             rates.precision, rates.precision_overflow),
            (tr("判定会心"), tr("白字会心率"), rates.white_crit,
             rates.judgment_crit, rates.crit_overflow),
            (tr("判定会意"), tr("白字会意率"), rates.white_intent,
             rates.judgment_intent, rates.intent_overflow),
        )
        for row, (name, source, white, value, overflow) in enumerate(
            judgment_rows
        ):
            name_label = QLabel(name)
            name_label.setStyleSheet("font-weight: 600;")
            source_label = QLabel(f"{source} {pct(white)}")
            source_label.setStyleSheet("color: palette(mid);")
            detail = pct(value)
            if overflow >= 0.00005:
                detail += tr("（溢出{source} {overflow}）").format(
                    source=source, overflow=pct(overflow))
            value_label = QLabel(detail)
            value_label.setAlignment(Qt.AlignmentFlag.AlignRight)
            value_label.setStyleSheet("color: palette(highlight);")
            judgment_grid.addWidget(name_label, row, 0)
            judgment_grid.addWidget(source_label, row, 1)
            judgment_grid.addWidget(value_label, row, 2)
        judgment_grid.setColumnStretch(1, 1)
        layout.addLayout(judgment_grid)
        layout.addSpacing(4)

        grid = QGridLayout()
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(6)
        rows = (
            (tr("最终会心"),
             f"{pct(rates.precision)} × {pct(rates.crit_chance)}",
             rates.crit),
            (tr("最终会意"), pct(rates.intent_chance), rates.intent),
            (tr("普伤率"),
             f"{pct(rates.precision)} × (1 − {pct(rates.intent_chance)}"
             f" − {pct(rates.crit_chance)})",
             rates.normal),
            (tr("擦伤率"),
             f"(1 − {pct(rates.precision)}) × "
             f"(1 − {pct(rates.intent_chance)})",
             rates.scratch),
        )
        for row, (name, expression, value) in enumerate(rows):
            name_label = QLabel(name)
            name_label.setStyleSheet("font-weight: 600;")
            expression_label = QLabel(expression)
            expression_label.setStyleSheet("color: palette(mid);")
            value_label = QLabel(pct(value))
            value_label.setAlignment(Qt.AlignmentFlag.AlignRight)
            value_label.setStyleSheet(
                "font-size: 14px; font-weight: 700; color: palette(highlight);"
            )
            grid.addWidget(name_label, row, 0)
            grid.addWidget(expression_label, row, 1)
            grid.addWidget(value_label, row, 2)
        grid.setColumnStretch(1, 1)
        layout.addLayout(grid)

        note = QLabel(tr(
            "判定精准、判定会心、判定会意取面板黄字；"
            "直接会心、直接会意不受抗性。"
        ))
        note.setWordWrap(True)
        note.setStyleSheet("font-size: 11px; color: palette(mid);")
        layout.addWidget(note)


class CombatAttrsTab(CombatCardsMixin, CombatGraduationMixin, CombatLayoutMixin, PlayStyleDialogMixin, QWidget):
    """战斗属性 Tab"""

    def __init__(self, host, parent=None, *, preview: bool = False):
        """``preview=True``：只读预览一套指定装备的战斗属性。

        预览实例不读取穿戴装备、不保存选择、不向面板发布毕业率，也不订阅
        用户切换；装备由 ``show_preview`` 传入（已按假设投影好）。
        """
        super().__init__(parent)
        self._host = host
        self._preview = preview
        self._preview_equipped: dict | None = None
        self._preview_world_level: int | None = None
        self._preview_gongjue_level: int | None = None
        self._preview_base_attrs: CombatAttributes | None = None
        self._preview_school: str = ""

        # ✅ 会话级缓存：避免反复load装备文件（多进程安全）
        self._session_user: str | None = None  # 当前会话的用户
        self._equipped_cache: dict | None = None  # 缓存的装备数据
        # 隐藏期间攒下的重载请求；showEvent 时补做一次
        self._reload_pending = False
        # _restore_selection 批量回填下拉时抑制刷新，见该方法
        self._restoring = False
        self._current_combat_attrs = CombatAttributes()
        self._attribute_report = None
        self._attribute_report_caption = ""
        self._attribute_sources_dialog = None
        self._current_plan_name = ""
        self._judgment_popup: _JudgmentOutcomePopup | None = None
        self._resistance_only = False

        self._graduation_generation = 0
        self._pending_graduation: (
            tuple[int, str, str, str, int, CombatAttributes] | None
        ) = None
        self._graduation_timer = QTimer(self)
        self._graduation_timer.setSingleShot(True)
        self._graduation_timer.setInterval(180)
        self._graduation_timer.timeout.connect(self._start_graduation_task)
        # 战斗属性展示模式：DISPLAY_MODE_FULL / DISPLAY_MODE_HALF / DISPLAY_MODE_HALF_COMPACT
        self._display_mode: str = DISPLAY_MODE_FULL
        self._strategy: CardLayoutStrategy = FullCardLayout()
        self._setup_ui()
        self._attribute_sources_link.setEnabled(False)
        # 构造期只填下拉框、不算属性：穿戴快照由备战方案面板本轮加载后经
        # set_equipment_snapshot 注入并统一刷新一次；预览实例则等 show_preview。
        self._load_data(refresh_display=False)

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)

        # ── 公共工具栏：与其他角色信息 Tab 保持位置和样式一致 ──
        self._toolbar_widget = QWidget()
        btn_row = QHBoxLayout(self._toolbar_widget)
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_refresh = QPushButton(tr("刷新"))
        btn_refresh.setMinimumWidth(60)
        btn_refresh.setToolTip(tr("刷新战斗属性"))
        btn_refresh.setStyleSheet(_REFRESH_BTN_STYLE)
        btn_refresh.clicked.connect(self._on_refresh)
        btn_row.addWidget(btn_refresh)
        add_user_nav_buttons(btn_row, self._host)
        btn_row.addStretch()
        layout.addWidget(self._toolbar_widget)

        # ── 当前属性 ──
        select_group = QGroupBox(tr("当前属性"))
        self._select_group = select_group
        select_layout = QGridLayout(select_group)
        self._select_layout = select_layout
        select_layout.setContentsMargins(14, 14, 14, 12)
        select_layout.setSpacing(8)

        self._current_school_name = ""

        base_field = QWidget()
        base_layout = QHBoxLayout(base_field)
        base_layout.setContentsMargins(0, 0, 0, 0)
        self._base_attr_label = QLabel(tr("属性"))
        base_layout.addWidget(self._base_attr_label)
        self._combo_play_style = AutoWidthComboBox()
        self._combo_play_style.setMinimumWidth(104)
        self._combo_play_style.setMinimumHeight(30)
        self._combo_play_style.currentTextChanged.connect(self._on_play_style_changed)
        base_layout.addWidget(self._combo_play_style, 1)

        self._btn_edit_play_style = QPushButton(tr("编辑属性"))
        self._btn_edit_play_style.setMinimumHeight(30)
        self._btn_edit_play_style.setToolTip(tr("打开游戏配置中的流派配置与基础属性"))
        self._btn_edit_play_style.clicked.connect(self._on_edit_play_style)
        apply_button_style(self._btn_edit_play_style, variant="neutral")

        self._btn_create_play_style = QPushButton(tr("新建属性"))
        self._btn_create_play_style.setMinimumHeight(30)
        self._btn_create_play_style.setToolTip(
            tr("填写当前面板属性，并自动扣除穿戴装备、套装与弓玦属性"))
        self._btn_create_play_style.clicked.connect(self._on_create_play_style)
        apply_button_style(self._btn_create_play_style, variant="neutral")

        self._plan_gongjue_field = QWidget()
        gongjue_layout = QHBoxLayout(self._plan_gongjue_field)
        gongjue_layout.setContentsMargins(0, 0, 0, 0)
        gongjue_layout.addWidget(QLabel(tr("弓玦")))
        self._combo_gongjue = AutoWidthComboBox()
        self._combo_gongjue.setMinimumWidth(84)
        self._combo_gongjue.setMinimumHeight(30)
        self._combo_gongjue.addItem(tr("无"), "")
        from ....core.config import get_game_config
        for gongjue_type in get_game_config().get_gongjue_types():
            self._combo_gongjue.addItem(gongjue_type, gongjue_type)
        fit_combo_to_contents(self._combo_gongjue, minimum=84)
        self._combo_gongjue.currentTextChanged.connect(self._on_gongjue_changed)
        gongjue_layout.addWidget(self._combo_gongjue, 1)
        self._gongjue_level = QSpinBox()
        self._gongjue_level.setRange(0, 999)
        self._gongjue_level.setKeyboardTracking(False)
        self._gongjue_level.setMinimumWidth(90)
        self._gongjue_level.setSpecialValueText(tr("随赛季"))
        self._gongjue_level.setSuffix(tr(" 级"))
        self._gongjue_level.setToolTip(tr("弓玦实际生效等级，可输入 113 等中间等级；随赛季表示使用赛季默认等级。"))
        self._gongjue_level.valueChanged.connect(self._on_gongjue_changed)
        gongjue_layout.addWidget(self._gongjue_level)

        self._plan_scheme_field = QWidget()
        scheme_layout = QHBoxLayout(self._plan_scheme_field)
        scheme_layout.setContentsMargins(0, 0, 0, 0)
        scheme_layout.addWidget(QLabel(tr("方案")))
        self._combo_scheme = AutoWidthComboBox()
        self._combo_scheme.setMinimumWidth(104)
        self._combo_scheme.setMinimumHeight(30)
        self._combo_scheme.currentTextChanged.connect(self._on_scheme_changed)
        scheme_layout.addWidget(self._combo_scheme, 1)

        select_layout.addWidget(base_field, 0, 0)
        select_layout.addWidget(self._btn_edit_play_style, 0, 1)
        select_layout.addWidget(self._btn_create_play_style, 0, 2)
        select_layout.setColumnStretch(0, 1)

        self._config_row = QWidget()
        config_row_layout = QHBoxLayout(self._config_row)
        config_row_layout.setContentsMargins(0, 0, 0, 0)
        config_row_layout.setSpacing(4)
        config_row_layout.addWidget(select_group, 1)
        layout.addWidget(self._config_row)

        self._chk_full_chengyin = QCheckBox(tr("满承音"))
        self._chk_full_chengyin.setToolTip(
            tr("将已装备的承音装备词条数值视为承音上限参与计算"))
        self._chk_full_chengyin.stateChanged.connect(self._refresh_display)
        self._chk_full_chengyin.stateChanged.connect(lambda _: self._save_selection())
        self._chk_full_dingyin = QCheckBox(tr("满定音"))
        self._chk_full_dingyin.setToolTip(
            tr("将已装备的定音词条数值视为上限（100%）参与计算"))
        self._chk_full_dingyin.stateChanged.connect(self._refresh_display)
        self._chk_full_dingyin.stateChanged.connect(lambda _: self._save_selection())
        self._chk_full_level = QCheckBox(tr("满等级"))
        self._chk_full_level.setToolTip(
            tr("将低于最高等级的装备视为最高等级（提升基础属性），词条/定音数值由满承音/满定音决定"))
        self._chk_full_level.stateChanged.connect(self._refresh_display)
        self._chk_full_level.stateChanged.connect(lambda _: self._save_selection())
        self._chk_simulate_transmute = QCheckBox(tr("模拟转律"))
        self._chk_simulate_transmute.setToolTip(
            tr("按装备上已保存的转律目标计算（目标由「毕业率分析 → 转律建议」"
               "计算并应用）；只用已保存目标，不触发搜索"))
        self._chk_simulate_transmute.stateChanged.connect(self._refresh_display)
        self._chk_simulate_transmute.stateChanged.connect(
            lambda _: self._save_selection())
        # DPS / 毕业率已由顶部公共区域展示

        # ── 属性展示区（主题一致的中性数据卡片） ──
        scroll = QScrollArea()
        self._attrs_scroll = scroll
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setStyleSheet("QScrollArea { border: none; }")

        self._attrs_widget = QWidget()
        self._main_layout = QHBoxLayout(self._attrs_widget)
        self._main_layout.setContentsMargins(2, 10, 2, 2)
        self._main_layout.setSpacing(12)

        self._attr_labels: dict[str, QLabel] = {}
        grid = QGridLayout()
        grid.setSpacing(12)
        self._main_layout.addLayout(grid, stretch=1)

        # 卡片创建时加入临时布局，随后由网格重新定位
        tmp = QVBoxLayout()
        self._attack_card = self._add_attack_card(tmp)
        grid.addWidget(self._attack_card, 0, 0)

        # ── 判定属性卡片 ──
        self._judgment_card = self._add_judgment_card(tmp)
        self._judgment_card.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu)
        self._judgment_card.customContextMenuRequested.connect(
            self._show_judgment_display_menu)
        self._judgment_card.setToolTip(
            tr("右键切换白字和黄字三率及增效的显示方式"))
        grid.addWidget(self._judgment_card, 1, 0)

        # ── 增益效果（含动态专项增益） ──
        self._gain_card = self._add_gain_card(tmp)
        self._gain_card.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu)
        self._gain_card.customContextMenuRequested.connect(
            lambda position: self._show_judgment_display_menu(
                position, self._gain_card))
        self._gain_card.setToolTip(
            tr("右键切换白字和黄字三率及增效的显示方式"))
        grid.addWidget(self._gain_card, 0, 1)

        # ── 增伤效果卡片 ──
        self._damage_card = self._add_damage_card(tmp)
        grid.addWidget(self._damage_card, 1, 1)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        scroll.setWidget(self._attrs_widget)
        layout.addWidget(scroll, stretch=1)

        # equipment_changed 由外层 LoadoutPanel 统一刷新装备与战斗属性，
        # 子页面不再重复订阅同一事件。
        if self._preview:
            # 预览：只剩属性卡片；配置与假设由调用方决定
            self._toolbar_widget.setVisible(False)
            self._select_group.setVisible(False)
            return
        # 订阅用户切换信号（上一个/下一个用户按钮触发）
        self._host.user_changed.connect(self._on_user_changed)
        # 订阅工作流请求打开"创建基础属性"面板并预填数值
        get_event_hub(self._host).open_play_style_form.connect(self._on_open_play_style_form)


    # ── 数据加载 ──────────────────────────────────────────────

    def _load_data(self, *, refresh_display: bool = True):
        """加载数据并刷新显示"""
        self._current_school_name = ""
        self._current_plan_name = ""
        self._refresh_play_styles()
        self._refresh_schemes()
        self._restore_selection()
        if refresh_display:
            self._refresh_display()

    def _current_base_attr_ref(self) -> str:
        """返回当前选中基础属性的规范引用键（预置为 preset:<id>，个人为裸名）。"""
        if self._combo_play_style.currentIndex() < 0:
            return ""
        data = self._combo_play_style.currentData()
        if isinstance(data, str) and data:
            return data
        return self._combo_play_style.currentText()

    def _find_base_attr_index(self, ref: str) -> int:
        if not ref:
            return -1
        idx = self._combo_play_style.findData(ref)
        if idx >= 0:
            return idx
        return self._combo_play_style.findText(ref)

    def _refresh_play_styles(self):
        """刷新基础属性下拉：预置在前，其后是当前用户前缀匹配的个人属性集，
        最后才是其他用户的（只排序不过滤，别人的条目仍然可选）。

        顺序与文案都取自配置层的统一入口，界面不再自己拼预置前缀。
        """
        from ....core.attr_model.base_attributes import (
            format_base_attribute_label,
            list_all_base_attributes,
        )

        school = self._get_current_school()
        self._combo_play_style.blockSignals(True)
        self._combo_play_style.clear()

        if school:
            user_name = self._host.active_user_name() or ""
            for ref in list_all_base_attributes(school, user_name=user_name):
                self._combo_play_style.addItem(
                    format_base_attribute_label(
                        school, ref, preset_tag=tr("预置"), local_tag=tr("本地预置"),
                    ),
                    ref,
                )

        fit_combo_to_contents(self._combo_play_style, minimum=104)
        self._combo_play_style.blockSignals(False)

    def _refresh_schemes(self):
        """刷新当前流派的毕业率方案；有配置时默认选中第一项。

        方案名取自模型注册表，也就是磁盘上真实存在的模型文件——流派配置页
        列的是同一份。改读游戏配置里另记的一份清单会漂移：远程下发或手工
        拷进来的模型在配置页看得见，这里却选不到。
        """
        from ....core.graduation.model_registry import scheme_names

        school = self._get_current_school()
        self._combo_scheme.blockSignals(True)
        self._combo_scheme.clear()
        if school:
            for name in scheme_names(school):
                self._combo_scheme.addItem(name)
        fit_combo_to_contents(self._combo_scheme, minimum=104)
        self._combo_scheme.blockSignals(False)

    def _get_current_school(self) -> str | None:
        """获取由当前方案武学组合派生的流派。"""
        if self._preview and self._preview_school:
            return self._preview_school
        return self._current_school_name or None

    def _on_play_style_changed(self, _name: str):
        """基础属性切换。"""
        self._refresh_display()
        self._save_selection()

    def _on_edit_play_style(self) -> None:
        """打开流派配置；存在已选预置或个人属性时自动定位到对应条目。"""
        school = self._get_current_school()
        selected_ref = self._current_base_attr_ref()
        from ...game_settings import GameConfigDialog

        dialog = GameConfigDialog(parent=self._host)
        dialog.select_school_base_attr(school, selected_ref)
        dialog.exec()
        if not school:
            return
        self._refresh_play_styles()
        index = self._find_base_attr_index(selected_ref)
        if index >= 0:
            self._combo_play_style.setCurrentIndex(index)
        self._refresh_display()

    def _on_create_play_style(self) -> None:
        """填写游戏面板值，并按当前真实穿戴反推一份新的基础属性。"""
        school = self._get_current_school()
        if not school:
            QMessageBox.warning(
                self,
                tr("无法创建"),
                tr("请先选择包含流派信息的备战方案"),
            )
            return

        from ....core.attr_model.play_styles import get_play_styles
        from ....core.config import get_game_config
        from .play_style_dialog import _CreatePlayStyleDialog

        dialog = _CreatePlayStyleDialog(
            self,
            school_attr=get_game_config().get_school_attr(school),
            existing_names=list(get_play_styles(school)),
        )
        self._finish_play_style_dialog(school, dialog)

    def _apply_attribute_controls_mode(self) -> None:
        """按战斗属性面板宽度切换当前属性栏的精简文案。"""
        full = self._display_mode == DISPLAY_MODE_FULL
        self._base_attr_label.setVisible(full)
        self._btn_edit_play_style.setText(tr("编辑属性") if full else tr("编辑"))
        self._btn_create_play_style.setText(tr("新建属性") if full else tr("新建"))

    def _on_gongjue_changed(self, _gongjue: str | int):
        """弓玦切换"""
        if isinstance(_gongjue, int) and _gongjue > 0:
            from ....core.config import get_game_config
            from ....core.loadout import LoadoutRepository

            kind = self._get_current_gongjue()
            if kind and get_game_config().get_gongjue_stat_bonuses(kind, _gongjue) is None:
                username = self._host.active_user_name()
                old_level = (LoadoutRepository(username).load().active_plan.gongjue_level
                             if username else 0)
                self._gongjue_level.blockSignals(True)
                self._gongjue_level.setValue(old_level)
                self._gongjue_level.blockSignals(False)
                QMessageBox.warning(
                    self, tr("等级尚无数据"),
                    tr("{level} 级弓玦没有可用的加成数据，请选择已配置的等级。")
                    .format(level=_gongjue))
                return
        self._refresh_display()
        self._save_selection()

    def _on_scheme_changed(self, _scheme: str):
        """毕业率方案切换。"""
        self._refresh_display()
        self._save_selection()

    def _on_equipment_changed(self) -> None:
        """装备变更：清除缓存并刷新显示"""
        logger.debug("CombatAttrsTab: 装备已变更，清除缓存")
        self.invalidate_equipment_snapshot()
        # 重新加载并显示
        self._refresh_display()

    def invalidate_equipment_snapshot(self) -> None:
        """废弃穿戴快照及依赖它的在途毕业率请求。"""
        self._equipped_cache = None
        self._graduation_generation += 1
        self._graduation_timer.stop()
        self._pending_graduation = None

    def set_equipment_snapshot(self, user_name: str, equipped: dict) -> None:
        """由备战方案面板注入本轮刷新的穿戴快照，避免各页各自再加载一遍。"""
        self._session_user = user_name
        self._equipped_cache = equipped

    def _equipped_snapshot(self) -> dict | None:
        """当前用户的原始穿戴（未套假设）；同一快照内只从仓库读一次。

        返回 None 表示没有激活用户；读仓库失败返回空 dict。
        """
        user_name = self._host.active_user_name()
        if not user_name:
            return None
        if self._session_user == user_name and self._equipped_cache is not None:
            logger.debug(f"复用缓存装备数据 (用户: {user_name})")
            return self._equipped_cache
        logger.debug(f"加载装备数据 (用户: {user_name})")
        from ....core.combat.equipment import EquipmentInventory
        try:
            equipped = EquipmentInventory(user_name).equipped
        except Exception as e:
            logger.error(f"加载装备失败: {e}")
            return {}
        self._session_user = user_name
        self._equipped_cache = equipped
        return equipped

    def _on_user_changed(self, _name: str) -> None:
        """切换用户时立即废弃尚未完成的毕业率请求。"""
        logger.debug(f"CombatAttrsTab: 用户切换到 {_name}，清除会话缓存")
        # ✅ 清除会话缓存（多进程安全）
        self._clear_session_cache()
        # 隐藏时只作废旧状态，不做重载：重载要读装备文件并全量重算属性，
        # 而这个页面可能从头到尾都没被打开过——切换用户不该为它买单。
        # _save_selection 必须一起推迟：此刻下拉框里还是上一个用户的选择，
        # 现在存就会把它写到新用户名下。
        if not self.isVisible():
            self._reload_pending = True
            return
        self._reload_pending = False
        self._load_data()
        self._save_selection()

    def showEvent(self, event):
        """补做隐藏期间攒下的重载。"""
        super().showEvent(event)
        if self._reload_pending:
            self._reload_pending = False
            self._load_data()
            self._save_selection()

    def _active_playstyle(self) -> str:
        """当前武学组合可用的方案玩法；取不到或已失配就返回空串。"""
        user_name = self._host.active_user_name()
        if not user_name:
            return ""
        try:
            from ....core.config import get_game_config
            from ....core.loadout import LoadoutRepository

            plan = LoadoutRepository(user_name).load().active_plan
            available = get_game_config().get_playstyles_for_arts(
                [plan.main_martial_art, plan.sub_martial_art]
            )
            return plan.playstyle if plan.playstyle in available else ""
        except Exception as exc:  # noqa: BLE001 — 取不到玩法只降级，不影响展示
            logger.debug(f"读取方案玩法失败: {exc}")
            return ""

    def _clear_session_cache(self):
        """清除会话级缓存（用户切换/刷新时调用）"""
        self._session_user = None
        self.invalidate_equipment_snapshot()

    def _get_current_gongjue(self) -> str:
        value = self._combo_gongjue.currentData()
        return value if isinstance(value, str) else self._combo_gongjue.currentText()

    def _on_refresh(self):
        """刷新按钮：强制从磁盘重新加载"""
        logger.info("CombatAttrsTab: 用户按下刷新，清除会话缓存")
        # ✅ 清除缓存，强制重新加载（多进程场景）
        self._clear_session_cache()
        self._load_data()

    # ── 配置选择持久化 ──────────────────────────────────────────

    def _save_selection(self):
        """按方案保存战斗配置，按用户保存纯显示选项。"""
        if self._restoring or self._preview:
            return
        user_name = self._host.active_user_name()
        if not user_name:
            return

        # 属性、弓玦、毕业率方案属于当前备战方案。先比较再写，避免仅切换
        # 显示选项也无意义地增加方案 revision。
        try:
            from ....core.loadout import LoadoutRepository

            repo = LoadoutRepository(user_name)
            plan = repo.load().active_plan
            values = (
                self._current_base_attr_ref()
                if self._combo_play_style.currentIndex() >= 0
                else plan.base_attribute,
                self._get_current_gongjue(),
                self._gongjue_level.value(),
                self._combo_scheme.currentText()
                if self._combo_scheme.currentIndex() >= 0
                else plan.graduation_scheme,
            )
            if values != (
                plan.base_attribute, plan.gongjue, plan.gongjue_level,
                plan.graduation_scheme
            ):
                repo.configure_plan(
                    plan.id,
                    base_attribute=values[0],
                    gongjue=values[1],
                    gongjue_level=values[2],
                    graduation_scheme=values[3],
                )
        except Exception as e:
            logger.debug(f"保存备战方案战斗配置失败: {e}")

        # 右键显示模式与假设复选框按用户存进 {user}.json 的 ui_state；
        # 下拉框不写到用户级，避免不同备战方案互相覆盖。
        try:
            repo.set_combat_prefs(self._current_prefs())
        except Exception as e:
            logger.warning(f"保存战斗属性选择失败: {e}")
            self._notify_pref_save_failed(e)

    def _notify_pref_save_failed(self, exc: Exception) -> None:
        """界面偏好保存失败只提示一次，不能因为保存失败打断勾选操作。"""
        if getattr(self, "_pref_save_warned", False):
            return
        self._pref_save_warned = True
        QMessageBox.warning(
            self, tr("计算设置未保存"),
            tr("选项已生效，但保存到用户资料失败：{error}\n\n"
               "本次操作不受影响，下次操作会再尝试保存。").format(error=exc))

    def _current_prefs(self) -> dict:
        return {
            "resistance_only": self._resistance_only,
            "full_chengyin": self._chk_full_chengyin.isChecked(),
            "full_dingyin": self._chk_full_dingyin.isChecked(),
            "full_level": self._chk_full_level.isChecked(),
            "simulate_transmute": self._chk_simulate_transmute.isChecked(),
        }

    def _restore_selection(self, plan=None, school: str | None = None,
                           prefs: dict | None = None):
        """恢复当前方案配置和当前用户的显示选项。

        回填 4 个下拉框和若干勾选框，每一个都会触发自己的 _on_*_changed →
        _refresh_display()。加载一次用户因此要做 5 次全量属性重算（日志里
        表现为连续多条「复用缓存装备数据」）。用 _restoring 抑制，
        由 _load_data 末尾统一刷一次。
        """
        user_name = self._host.active_user_name()
        if not user_name:
            return

        defaults: dict[str, str] = {}
        try:
            from ....core.loadout import LoadoutRepository

            if prefs is None:
                prefs = LoadoutRepository(user_name).get_combat_prefs()
            selection = prefs if isinstance(prefs, dict) else {}

            if plan is None:
                plan = LoadoutRepository(user_name).load().active_plan
            self._current_plan_name = plan.name
            if school is None:
                from ....core.config import get_game_config
                from ....core.loadout import resolve_school
                school = resolve_school(
                    plan.main_martial_art,
                    plan.sub_martial_art,
                    get_game_config().get_schools(),
                ) or ""

            # 旧版错误保存到用户级的四个下拉字段直接废弃，不迁移到任一
            # 方案。旧方案缺少新字段时由模型统一按空值读取。
            play_style = plan.base_attribute
            gongjue = plan.gongjue
            scheme = plan.graduation_scheme

            self._restoring = True
            resistance_only = selection.get("resistance_only", False)

            # 流派由当前方案的主副武学派生，不提供第二个可编辑入口。
            self._current_school_name = school or ""
            self._refresh_play_styles()
            self._refresh_schemes()

            # 恢复基础属性：未指定时优先按玩法/流派自动绑定最新 (level, stage) 预置
            def _find_idx(ref: str) -> int:
                finder = getattr(self, "_find_base_attr_index", None)
                if callable(finder):
                    return int(finder(ref))
                find_data = getattr(self._combo_play_style, "findData", None)
                if callable(find_data):
                    found = int(find_data(ref))
                    if found >= 0:
                        return found
                return int(self._combo_play_style.findText(ref))

            def _cur_ref() -> str:
                getter = getattr(self, "_current_base_attr_ref", None)
                if callable(getter):
                    return str(getter())
                return str(self._combo_play_style.currentText() or "")

            if play_style:
                self._combo_play_style.setCurrentIndex(_find_idx(play_style))
            else:
                from ....core.attr_model.base_attributes import (
                    make_preset_ref,
                    resolve_default_preset,
                )
                from ....core.graduation.model_registry import select_graduation_model

                world_lv_fn = getattr(self, "_effective_world_level", None)
                world_lv = int(world_lv_fn()) if callable(world_lv_fn) else None
                matched_preset = False
                scheme_name = (
                    getattr(plan, "graduation_scheme", "") or ""
                )
                if school and scheme_name:
                    model_ref = select_graduation_model(
                        school, scheme_name, world_lv or 0,
                    )
                    if model_ref and model_ref.default_base_attribute:
                        idx = _find_idx(model_ref.default_base_attribute)
                        if idx >= 0:
                            self._combo_play_style.setCurrentIndex(idx)
                            defaults["base_attribute"] = model_ref.default_base_attribute
                            matched_preset = True
                if not matched_preset:
                    default_preset = (
                        resolve_default_preset(
                            school,
                            playstyle=getattr(plan, "playstyle", "") or "",
                            level=world_lv,
                        )
                        if school else None
                    )
                    if default_preset is not None:
                        preset_ref = make_preset_ref(default_preset.id)
                        idx = _find_idx(preset_ref)
                        if idx >= 0:
                            self._combo_play_style.setCurrentIndex(idx)
                            defaults["base_attribute"] = preset_ref
                            matched_preset = True
                if not matched_preset and _cur_ref():
                    defaults["base_attribute"] = _cur_ref()

            # 恢复弓玦
            idx = self._combo_gongjue.findData(gongjue)
            self._combo_gongjue.setCurrentIndex(max(0, idx))
            self._gongjue_level.blockSignals(True)
            self._gongjue_level.setValue(plan.gongjue_level)
            self._gongjue_level.blockSignals(False)

            # 空值显示第一个可用项并写回；失效引用则显示为空，避免伪装成已配置。
            if scheme:
                idx = self._combo_scheme.findText(scheme)
                self._combo_scheme.setCurrentIndex(idx)
            elif self._combo_scheme.currentText():
                defaults["graduation_scheme"] = self._combo_scheme.currentText()

            # 恢复右键菜单控制的黄字展示模式。加载结束统一刷新，不在这里
            # 触发额外计算或保存。
            self._resistance_only = bool(resistance_only)

            # 恢复满承音/满定音/满等级
            self._chk_full_chengyin.setChecked(
                selection.get("full_chengyin", False))
            self._chk_full_dingyin.setChecked(
                selection.get("full_dingyin", False))
            self._chk_full_level.setChecked(
                selection.get("full_level", False))
            self._chk_simulate_transmute.setChecked(
                selection.get("simulate_transmute", False))

        except Exception as e:
            logger.debug(f"恢复战斗属性选择失败: {e}")
        finally:
            self._restoring = False
        if defaults and not self._preview:
            self._persist_displayed_defaults(user_name, plan.id, defaults)

    @staticmethod
    def _persist_displayed_defaults(
        user_name: str, plan_id: str, defaults: dict[str, str],
    ) -> None:
        """只补当前方案仍为空的选择，不用页面快照覆盖其他字段。"""
        from ....core.loadout import LoadoutRepository

        try:
            repo = LoadoutRepository(user_name)
            state = repo.load()
            if state.active_plan_id != plan_id:
                return
            current = state.plans[plan_id]
            updates = {
                field: value for field, value in defaults.items()
                if not getattr(current, field)
            }
            if updates:
                repo.configure_plan(plan_id, **updates)  # type: ignore[arg-type]
        except Exception as exc:
            logger.warning(f"保存备战方案默认战斗配置失败: {exc}")

    # ── 属性展示 ──────────────────────────────────────────────

    def _current_resistances(self) -> tuple[float, float]:
        """读取当前用户个人世界等级的判定抗性与增益抗性。"""
        from ....core.config import get_game_config

        gc = get_game_config()
        config = gc.level_config_for(self._effective_world_level())
        if config is None:
            return 0.0, 0.0
        return float(config.judge_resistance or 0), float(config.buff_resistance or 0)

    def _show_judgment_outcomes(self) -> None:
        """在判定属性卡片旁展示当前四种最终伤害结果。"""
        judge_resistance, _ = self._current_resistances()
        rates = calculate_judgment_outcomes(
            self._current_combat_attrs, judge_resistance,
        )
        self._judgment_popup = _JudgmentOutcomePopup(rates, self)
        self._judgment_popup.adjustSize()
        anchor = self._judgment_help_button.mapToGlobal(
            self._judgment_help_button.rect().bottomRight()
        )
        self._judgment_popup.move(
            anchor.x() - self._judgment_popup.width(), anchor.y(),
        )
        self._judgment_popup.show()

    def _show_attribute_sources(self, _link: str = "") -> None:
        from .attribute_sources_dialog import AttributeSourcesDialog

        if self._attribute_report is None:
            return
        if self._attribute_sources_dialog is not None:
            self._attribute_sources_dialog.raise_()
            self._attribute_sources_dialog.activateWindow()
            return
        # provider 只取已经展示的快照，不加载仓库，也不保存任何选择。
        def provider():
            return self._attribute_report, self._attribute_report_caption

        dialog = AttributeSourcesDialog(provider, self)
        self._attribute_sources_dialog = dialog
        dialog.destroyed.connect(self._clear_attribute_sources_dialog)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.show()

    @pyqtSlot()
    def _clear_attribute_sources_dialog(self) -> None:
        # QObject 接收者销毁时自动断开，不能用 lambda 留住正在析构的父面板。
        self._attribute_sources_dialog = None

    def _show_judgment_display_menu(self, position, source=None) -> None:
        """右键判定属性或增益效果卡片，切换共享的显示状态。"""
        source = source or self._judgment_card
        menu = QMenu(source)
        if self._resistance_only:
            label = tr("展示白字和黄字三率和增效")
        else:
            label = tr("仅展示黄字三率和增效")
        toggle_action = menu.addAction(label)
        selected = menu.exec(source.mapToGlobal(position))
        if selected == toggle_action:
            self._set_resistance_only(not self._resistance_only)

    def _set_resistance_only(self, enabled: bool) -> None:
        """应用黄字显示偏好；增益效果与判定属性使用同一状态。"""
        enabled = bool(enabled)
        if self._resistance_only == enabled:
            return
        self._resistance_only = enabled
        self._refresh_display()
        self._save_selection()

    def _refresh_display(self):
        """刷新属性显示"""
        if self._restoring:
            return
        from ....core.combat.combat_attrs import (
            GraduationAttrContext,
            build_graduation_attrs,
            fold_wuxiang_pen,
            has_resistance,
            is_penetration_field,
        )
        from ....core.config import get_game_config
        from ....core.graduation.scoring import equipment_attrs as scored_equipment

        if self._preview:
            # 预览装备已由调用方按假设投影，这里不再套面板的假设
            equipped = self._preview_equipped or {}
        else:
            equipped = self._equipped_snapshot()

            # 应用假定上限（满承音/满定音/满等级）
            try:
                if equipped:
                    equipped = self.assumptions().project(equipped)
            except Exception as e:
                logger.error(f"读取装备数据失败: {e}")

        # 展示与毕业率同一条链路：装备部分由评分内核归一化聚合（含装备基础
        # 攻击、词条、定音、五维换算），无相穿透折算与抗性由
        # build_graduation_attrs 统一施加。面板上的「原始值(生效值)」里，
        # 原始值 = 基础 + 弓玦 + 折算后的装备值，生效值直接取毕业率输入。
        school = self._get_current_school() or ""
        world_level = self._effective_world_level()
        context = GraduationAttrContext.from_school(
            school, world_level=world_level, game_config=get_game_config())
        base_attrs = self._get_base_attrs()
        gongjue_attrs = self._compute_gongjue_attrs()
        equip_attrs = fold_wuxiang_pen(
            scored_equipment(equipped or {}, get_game_config()),
            context.target_pen_field,
        )
        base_with_gongjue = base_attrs + gongjue_attrs
        combat_attrs = (
            base_with_gongjue
            + equip_attrs
            + talent_dim_delta(base_with_gongjue, equip_attrs, school, level=world_level)
        )
        graduation_attrs = build_graduation_attrs(
            base_with_gongjue, equip_attrs, school, context=context)
        buff_resistance = context.buff_resistance

        self._current_combat_attrs = combat_attrs

        for field_name, _display_name, unit, _ in COMBAT_ATTR_FIELDS:
            value = getattr(combat_attrs, field_name, 0.0)
            label = self._attr_labels.get(field_name)
            if label:
                if has_resistance(field_name):
                    # 有抗性：显示 原始值(生效值)，生效值就是毕业率输入
                    capped = getattr(graduation_attrs, field_name, 0.0)
                    self._set_resistance_text(
                        label, value, capped, unit,
                        force_decimal=is_penetration_field(field_name),
                    )
                else:
                    if field_name in _ATTACK_FIELDS:
                        value = round(value)
                    label.setText(format_value(value, unit))

        self._refresh_attr_penetration(base_attrs, equip_attrs, buff_resistance)
        self._refresh_attr_bonus(combat_attrs)
        self._refresh_extra_attrs(combat_attrs.extra_attrs, buff_resistance)
        self._schedule_graduation(graduation_attrs)

        # 所有模式更新动态槽显隐；compact 额外重排为单列。
        self._strategy.on_refresh_display(self)

        from ....core.combat.attribute_sources import build_attribute_source_report

        self._attribute_report = build_attribute_source_report(
            base_attrs, gongjue_attrs, equipped or {}, context=context,
            school=school, game_config=get_game_config())
        self._attribute_sources_link.setEnabled(True)
        user = tr("预览") if self._preview else (self._session_user or tr("未选择用户"))
        plan = tr("预览") if self._preview else self._current_plan_name
        assumptions = () if self._preview else self.assumption_labels()
        gongjue_level = (
            self._preview_gongjue_level if self._preview
            else self._gongjue_level.value()
        ) or get_game_config().gongjue_level_for(world_level)
        self._attribute_report_caption = tr(
            "用户：{user}　方案：{plan}　流派：{school}　基础属性：{base}　世界等级：{level}　弓玦：{gongjue}（{gongjue_level}级）"
        ).format(
            user=user, plan=plan, school=school,
            base=(tr("预览基础属性") if self._preview and self._preview_base_attrs is not None
                  else self._combo_play_style.currentText() or tr("无")),
            level=world_level, gongjue=self._get_current_gongjue() or tr("无"),
            gongjue_level=gongjue_level)
        if assumptions:
            self._attribute_report_caption += tr("　假设：{labels}").format(labels="、".join(assumptions))

    def _refresh_attr_bonus(self, combat_attrs: CombatAttributes) -> None:
        """显示当前流派属攻伤害加成，并提供四系悬浮明细。"""
        from ....core.combat.combat_attrs import SCHOOL_ATTR_FIELD_MAP
        from ....core.config import get_game_config

        attr_fields = (
            ("鸣金", "mingjin_bonus"),
            ("裂石", "lieshi_bonus"),
            ("破竹", "pozhu_bonus"),
            ("牵丝", "qiansi_bonus"),
        )
        school = self._get_current_school()
        school_attr = get_game_config().get_school_attr(school) if school else None
        current_field = SCHOOL_ATTR_FIELD_MAP.get(school_attr or "", {}).get("attr_bonus")
        current_name = next(
            (name for name, field in attr_fields if field == current_field), None
        )
        values = {
            field: getattr(combat_attrs, field, 0.0)
            for _name, field in attr_fields
        }

        if current_field:
            value = values[current_field]
            self._attr_bonus_name.setText(
                tr("属攻伤害加成（{name}）").format(name=tr(current_name or ""))
            )
        else:
            non_zero = [(name, field) for name, field in attr_fields
                        if values[field] != 0]
            if len(non_zero) == 1:
                current_name, current_field = non_zero[0]
                value = values[current_field]
                self._attr_bonus_name.setText(
                    tr("属攻伤害加成（{name}）").format(name=tr(current_name))
                )
            else:
                value = 0.0
                self._attr_bonus_name.setText(tr("属攻伤害加成"))

        self._attr_bonus_label.setText(format_value(value, "%"))
        tooltip = "\n".join(
            tr("{name}伤害加成：{value}").format(
                name=tr(name), value=format_value(values[field], "%"))
            for name, field in attr_fields
        )
        self._attr_bonus_name.setToolTip(tooltip)
        self._attr_bonus_label.setToolTip(tooltip)

    def _refresh_attr_penetration(
        self,
        base_attrs: CombatAttributes,
        equip_attrs: CombatAttributes,
        buff_resistance: float,
    ) -> None:
        """显示当前流派属攻穿透，悬浮时展示完整四系明细。"""
        from ....core.combat.combat_attrs import (
            SCHOOL_ATTR_FIELD_MAP,
            apply_penetration_resistance,
        )
        from ....core.config import get_game_config

        attr_fields = (
            ("鸣金", "mingjin_pen"),
            ("裂石", "lieshi_pen"),
            ("破竹", "pozhu_pen"),
            ("牵丝", "qiansi_pen"),
        )
        school = self._get_current_school()
        school_attr = get_game_config().get_school_attr(school) if school else None
        current_field = SCHOOL_ATTR_FIELD_MAP.get(school_attr or "", {}).get("attr_pen")
        current_name = next(
            (name for name, field in attr_fields if field == current_field), None
        )

        details: list[str] = []
        values: dict[str, tuple[float, float]] = {}
        for name, field in attr_fields:
            base_value = getattr(base_attrs, field, 0.0)
            # equip_attrs 已由 fold_wuxiang_pen 把定音无相穿透计入本流派属攻
            equip_value = getattr(equip_attrs, field, 0.0)
            original = base_value + equip_value
            effective = apply_penetration_resistance(
                equip_value, base_value, buff_resistance,
            )
            values[field] = (original, effective)
            details.append(
                f"{name}穿透：{original:.2f}"
                f"({effective:.2f})"
            )

        if current_field:
            original, effective = values[current_field]
            self._attr_pen_name.setText(tr("属攻穿透（{name}）").format(name=current_name))
        else:
            # 没有关联流派时，用唯一非零项作为摘要，否则展示 0。
            non_zero = [(name, field) for name, field in attr_fields
                        if values[field][0] != 0]
            if len(non_zero) == 1:
                current_name, current_field = non_zero[0]
                original, effective = values[current_field]
                self._attr_pen_name.setText(
                    tr("属攻穿透（{name}）").format(name=current_name)
                )
            else:
                original = effective = 0.0
                self._attr_pen_name.setText(tr("属攻穿透"))

        self._set_resistance_text(
            self._attr_pen_label, original, effective, "", force_decimal=True,
        )
        tooltip = "\n".join(details)
        self._attr_pen_name.setToolTip(tooltip)
        self._attr_pen_label.setToolTip(tooltip)

    def _set_resistance_text(
        self, label: QLabel, original: float, effective: float,
        unit: str, *, force_decimal: bool = False,
    ) -> None:
        """按游戏的白字 (黄字) 语义显示原始值与抗性后数值。

        处于“仅展示黄字”模式时，直接展示抗性后数值。
        force_decimal: 强制保留两位小数（用于穿透类）。
        """
        if force_decimal:
            original_text = f"{original:.2f}"
            effective_text = f"{effective:.2f}"
        else:
            original_text = format_value(original, unit)
            effective_text = format_value(effective, unit)
        if self._resistance_only:
            # 仅展示抗性结果（黄字）
            label.setText(
                f"<span style='color:{_YELLOW_VALUE_COLOR};'>"
                f"{effective_text}</span>"
            )
        else:
            # 白字 (黄字) 格式
            label.setText(
                f"{original_text}(<span style='color:{_YELLOW_VALUE_COLOR};'>"
                f"{effective_text}</span>)"
            )

    def _refresh_extra_attrs(
        self, extra_attrs: dict[str, float], buff_resistance: float,
    ) -> None:
        """按配置词组分类动态增益，技能定音按需扩展到第六行。"""
        from ....core.combat.combat_attrs import apply_bonus_resistance, has_resistance
        from ....core.config import get_game_config

        self._extra_labels.clear()

        weapon_items: list[tuple[str, float]] = []
        skill_items: list[tuple[str, float]] = []
        game_config = get_game_config()
        for key, value in sorted(extra_attrs.items()):
            if game_config.resolve_affix_category(key) == "指定技能增效":
                skill_items.append((key, value))
            else:
                weapon_items.append((key, value))

        # 重置槽内容；是否保留空槽由当前布局策略决定。
        for widget, name_label, value_label in (
                self._weapon_bonus_slots + self._skill_bonus_slots):
            name_label.clear()
            value_label.setText(" ")
            widget.setToolTip("")

        def fill_slots(items: list[tuple[str, float]], slots) -> None:
            overflow = items[len(slots):]
            overflow_tip = "\n".join(
                f"{key}：{format_value(value, '%')}" for key, value in overflow
            )
            for (key, value), (widget, name_label, val_label) in zip(
                items, slots, strict=False,
            ):
                name_label.setText(tr(key))
                if has_resistance(key):
                    capped = apply_bonus_resistance(
                        value, resistance=buff_resistance,
                    )
                    self._set_resistance_text(val_label, value, capped, "%")
                else:
                    val_label.setText(format_value(value, "%"))
                if overflow_tip:
                    widget.setToolTip(tr("其他增益：\n") + overflow_tip)
                self._extra_labels[key] = val_label

        fill_slots(weapon_items, self._weapon_bonus_slots)
        fill_slots(skill_items, self._skill_bonus_slots)

    def _get_base_attrs(self) -> CombatAttributes:
        """获取当前选择的基础属性（支持预置 preset:<id> 与个人 play_styles.json）。"""
        if self._preview and self._preview_base_attrs is not None:
            return self._preview_base_attrs
        selected_ref = self._current_base_attr_ref()
        if not selected_ref:
            return CombatAttributes()

        school = self._get_current_school()
        if not school:
            return CombatAttributes()

        from ....core.attr_model.base_attributes import resolve_base_attribute_data
        data = resolve_base_attribute_data(school, selected_ref)
        if not isinstance(data, dict):
            return CombatAttributes()

        return CombatAttributes.from_dict(data)

    def assumptions(self):
        """当前假设复选框对应的 ``Assumptions``（备战方案面板口径）。"""
        from ....core.graduation.assumptions import Assumptions

        return Assumptions(
            full_level=self._get_full_level(),
            full_chengyin=self._chk_full_chengyin.isChecked(),
            full_dingyin=self._chk_full_dingyin.isChecked(),
            simulate_transmute=self._chk_simulate_transmute.isChecked(),
            playstyle=self._active_playstyle(),
        )

    def assumption_labels(self) -> tuple[str, ...]:
        """已勾选假设的展示名，供对话框标注计算口径。"""
        return self.assumptions().labels()

    def _get_full_level(self) -> int:
        """返回满等级的目标等级；未勾选返回 0。"""
        if not self._chk_full_level.isChecked():
            return 0
        return self._effective_world_level()

    def show_preview(
        self, equipped: dict, *, gongjue: str | None = None,
        world_level: int | None = None,
        gongjue_level: int | None = None,
        base_attrs: CombatAttributes | None = None,
        school: str | None = None,
    ) -> None:
        """预览一套已投影装备；可注入冻结的基础属性与流派上下文。"""
        if not self._preview:
            raise RuntimeError("show_preview 只用于 preview 实例")
        self._preview_equipped = dict(equipped)
        self._preview_world_level = world_level
        self._preview_gongjue_level = gongjue_level
        self._preview_base_attrs = base_attrs
        self._preview_school = school or ""
        if gongjue is not None:
            self._combo_gongjue.blockSignals(True)
            index = self._combo_gongjue.findData(gongjue)
            if index < 0:
                index = self._combo_gongjue.findText(gongjue)
            self._combo_gongjue.setCurrentIndex(max(0, index))
            self._combo_gongjue.blockSignals(False)
        self._refresh_display()

    def _compute_gongjue_attrs(self) -> CombatAttributes:
        """当前弓玦套装属性（唯一实现见 ``graduation.context.gongjue_attrs``）。"""
        from ....core.graduation.context import gongjue_attrs

        return gongjue_attrs(
            self._get_current_gongjue(), world_level=self._effective_world_level(),
            gongjue_level=(self._preview_gongjue_level if self._preview
                           else self._gongjue_level.value()))

    def _effective_world_level(self) -> int:
        """毕业率相关等级：预览用注入值，正常页面用当前用户设置。"""
        from ....core.config import get_game_config

        season_level = get_game_config().current_equip_level()
        if self._preview:
            return self._preview_world_level or season_level
        user_name = self._host.active_user_name()
        if not user_name:
            return season_level
        from ....core.loadout import LoadoutRepository
        try:
            return LoadoutRepository(user_name).load().effective_world_level(
                season_level)
        except Exception as exc:  # noqa: BLE001 - 显示失败回退赛季口径
            logger.error(f"读取个人世界等级失败，按赛季等级计算: {exc}")
            return season_level
