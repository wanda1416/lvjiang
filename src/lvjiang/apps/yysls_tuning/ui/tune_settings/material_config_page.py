"""调律配置对话框 —— 材料处理页（基础规则组的 materials 段）

状态机行为点「材料处理」（每轮调律开始前的行为）：
- 大律准石数量检查：开关 + 数量基准 + 不足处理（低于基准判材料
  不足，按不足处理执行：跳过该装备 / 结束全部调律 / 询问是否继续）；
- 材料处理规则：有序规则表（可自由增删行），条件与扫描/调律
  处理一致（部位 / 品阶 / 判定语义 / 判定结果 / 首词条百分比，
  其中比较方向固定为 ≥）+ 每轮添加狗粮 + 材料不足时行为。
沿用「变更即校验即暂存」模式：控件变更即重建 raw dict → 校验 →
通过才写盘并 reload，失败时状态栏红字提示。
`_build()` 以管理器最新 raw 为底、只替换 materials 段，
与基础规则页各管各段互不覆盖。
页面对准当前选中的基础规则组（set_group 切换后重载）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Callable

from loguru import logger
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from lvjiang.apps.yysls.ui.domain_labels import domain_label
from lvjiang.apps.yysls_tuning.core.tuning_rules import (
    FOOD_LABELS,
    INSUFFICIENT_LABELS,
    QUALITY_PARTS,
    RATING_KEYS,
    RATING_LABELS,
    STONE_ACTION_LABELS,
    FoodRule,
    TuningGroup,
    TuningGroupManager,
    rule_affix_candidates,
)
from lvjiang.ui.widgets.button_styles import apply_button_style
from lvjiang.ui.widgets.combo_box import AutoWidthComboBox
from lvjiang.ui.widgets.layout_helpers import fit_combo_to_contents

from .....i18n import tr
from .behavior_pages import (
    _QUALITY_KEYS,
    _QUALITY_LABELS,
    _AffixEntriesButton,
    _JudgeScopeCell,
    _MultiSelect,
    _PctCell,
)
from .rule_coverage import RuleCoverageCheck

# 狗粮下拉框的「不添加」占位项（对应配置空串）
_NO_FOOD = "-" + tr('不添加') + " -"
# 规则表列定义（第一列为序号）；条件列与扫描/调律处理同语义。
_SEQ_COL = 0
_COL_KEYS = ("seq", "parts", "quality", "judge", "ratings", "pct",
             "food", "insufficient")
_COL_TITLES = {
    "seq": "#",
    "parts": tr("部位"),
    "quality": tr("品阶"),
    "judge": tr("判定语义"),
    "ratings": tr("判定结果"),
    "pct": tr("首词条 %"),
    "food": tr("每轮添加"),
    "insufficient": tr("材料不足时"),
}


class MaterialConfigPage(QWidget):
    """材料配置编辑页（只负责当前规则组的 materials 段）"""

    def __init__(self, manager: TuningGroupManager, group_key: str,
                 status_cb: Callable[[str, bool], None], parent=None):
        super().__init__(parent)
        self._manager = manager
        self._group_key = group_key
        self._status_cb = status_cb
        self._loading = True
        self._init_ui()
        self._load()
        self._loading = False

    # ── 规则组切换 ──

    def set_group(self, group_key: str):
        """切换目标基础规则组并重载本页控件"""
        self._group_key = group_key
        self._loading = True
        self._load()
        self._loading = False

    def _current_group(self) -> TuningGroup:
        group = self._manager.get_group(self._group_key)
        if group is None:
            groups = self._manager.get_groups()
            first_key = next(iter(groups), "")
            group = (self._manager.get_group(first_key)
                     or TuningGroup())
        return group

    # ── UI 构建 ──

    def _init_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        outer.addWidget(scroll)
        content = QWidget()
        scroll.setWidget(content)
        layout = QVBoxLayout(content)

        # 页面标题
        layout.addWidget(QLabel(
            "<b>" + tr("材料处理") + "</b>（" + tr("每轮调律开始前的行为点）："
            "律准石数量检查、狗粮检查与添加") + "）"))
        half_line = self.fontMetrics().height() // 2
        layout.addSpacing(half_line)

        # 大律准石检查与其他规则表上方设置保持同级，不另设小标题。
        stone_row = QHBoxLayout()
        self._stone_cb = QCheckBox(tr("启动大律准石数量检查"))
        self._stone_cb.stateChanged.connect(lambda _s: self._apply())
        stone_row.addWidget(self._stone_cb)
        stone_row.addWidget(QLabel(tr("数量基准")))
        self._stone_min = QSpinBox()
        self._stone_min.setRange(1, 99999)
        self._stone_min.valueChanged.connect(lambda _v: self._apply())
        stone_row.addWidget(self._stone_min)
        stone_row.addWidget(QLabel(tr("不足时")))
        self._stone_action = AutoWidthComboBox()
        for key, label in STONE_ACTION_LABELS.items():
            self._stone_action.addItem(label, key)
        self._stone_action.setToolTip(
            tr("询问是否继续：弹窗确认，继续则本次运行不再检查"))
        self._stone_action.currentIndexChanged.connect(
            lambda _i: self._apply())
        fit_combo_to_contents(self._stone_action, minimum=140)
        stone_row.addWidget(self._stone_action)
        stone_row.addStretch()
        layout.addLayout(stone_row)

        # 材料处理规则（标题顶部留半个字高度）
        layout.addSpacing(half_line)
        layout.addWidget(QLabel(
            "<b>" + tr("材料处理规则") + "</b>（" + tr(
                "每轮调律自上而下匹配；命中后按材料不足动作结束或顺延；"
                "全部不命中则不添加") + "）"))
        self._ci = {key: index for index, key in enumerate(_COL_KEYS)}
        self._table = QTableWidget(0, len(_COL_KEYS))
        self._table.setHorizontalHeaderLabels(
            [tr(_COL_TITLES[key]) for key in _COL_KEYS])
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(
            self._ci["parts"], QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(
            self._ci["ratings"], QHeaderView.ResizeMode.Stretch)
        # 序号列固定宽度，隐藏原生行号
        header.setSectionResizeMode(
            _SEQ_COL, QHeaderView.ResizeMode.Fixed)
        self._table.setColumnWidth(_SEQ_COL, 32)
        self._table.verticalHeader().setVisible(False)
        self._table.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu)
        self._table.customContextMenuRequested.connect(
            self._on_rule_context_menu)
        layout.addWidget(self._table)

        btn_row = QHBoxLayout()
        add_btn = QPushButton(tr("添加规则"))
        add_btn.clicked.connect(self._on_add_rule)
        btn_row.addWidget(add_btn)
        del_btn = QPushButton(tr("删除选中规则"))
        del_btn.clicked.connect(self._on_del_rule)
        btn_row.addWidget(del_btn)
        btn_row.addSpacing(8)
        self._up_btn = QPushButton(tr("▲ 上移"))
        self._up_btn.setToolTip(tr("将选中规则上移一行"))
        self._up_btn.clicked.connect(self._on_move_up)
        self._up_btn.setEnabled(False)
        btn_row.addWidget(self._up_btn)
        self._down_btn = QPushButton(tr("▼ 下移"))
        self._down_btn.setToolTip(tr("将选中规则下移一行"))
        self._down_btn.clicked.connect(self._on_move_down)
        self._down_btn.setEnabled(False)
        btn_row.addWidget(self._down_btn)
        apply_button_style(add_btn)
        apply_button_style(del_btn, variant="danger")
        apply_button_style(self._up_btn, self._down_btn, variant="neutral")
        btn_row.addStretch()
        self._coverage_check = RuleCoverageCheck(
            lambda: self._current_group().materials.food_rules, self)
        btn_row.addWidget(self._coverage_check.button)
        layout.addLayout(btn_row)
        layout.addWidget(self._coverage_check.panel)
        layout.addStretch()

        # 表格选中变化时更新移动按钮状态
        self._table.itemSelectionChanged.connect(self._update_move_buttons)

    def _make_row_widgets(self, rule: FoodRule) -> None:
        """在表尾新增一行并填充该规则的编辑控件"""
        row = self._table.rowCount()
        self._table.insertRow(row)

        # 序号列（只读标签）
        seq_label = QLabel(str(row + 1))
        seq_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        seq_label.setProperty("rule_enabled", rule.enabled)
        self._table.setCellWidget(row, _SEQ_COL, seq_label)

        parts = _MultiSelect(
            [(part, domain_label(part)) for part in QUALITY_PARTS],
            self._apply,
        )
        parts.set_selected(rule.parts)
        self._table.setCellWidget(row, self._ci["parts"], parts)

        quality = AutoWidthComboBox()
        for key in _QUALITY_KEYS:
            quality.addItem(_QUALITY_LABELS.get(key, key), key)
        fit_combo_to_contents(quality, minimum=112)
        quality.setCurrentIndex(max(quality.findData(rule.max_quality), 0))
        quality.currentIndexChanged.connect(lambda _i: self._apply())
        self._table.setCellWidget(row, self._ci["quality"], quality)

        ratings = self._create_ratings_widget(rule.judge_scope)
        self._apply_ratings_domain(
            ratings, rule.judge_scope, rule.ratings)
        self._table.setCellWidget(row, self._ci["ratings"], ratings)

        judge = _JudgeScopeCell(
            self._apply,
            on_scope_changed=lambda scope: self._apply_ratings_domain(
                ratings, scope, []),
        )
        judge.set_value(rule.judge_scope, rule.judge_rules)
        self._table.setCellWidget(row, self._ci["judge"], judge)

        pct = _PctCell(
            "ge", rule.pct, self._apply, allowed_ops=("ge",))
        self._table.setCellWidget(row, self._ci["pct"], pct)

        food = AutoWidthComboBox()
        food.addItem(_NO_FOOD, "")
        for label in FOOD_LABELS:
            food.addItem(label, label)
        fit_combo_to_contents(food, minimum=104)
        food.setCurrentIndex(max(food.findData(rule.food), 0))
        food.currentIndexChanged.connect(lambda _i: self._apply())
        self._table.setCellWidget(row, self._ci["food"], food)

        action = AutoWidthComboBox()
        for key, label in INSUFFICIENT_LABELS.items():
            action.addItem(label, key)
        fit_combo_to_contents(action, minimum=132)
        action.setCurrentIndex(max(action.findData(rule.on_insufficient), 0))
        action.currentIndexChanged.connect(lambda _i: self._apply())
        self._table.setCellWidget(row, self._ci["insufficient"], action)
        self._set_row_enabled(row, rule.enabled)

    def _create_ratings_widget(self, scope: str):
        if scope == "affix":
            return _AffixEntriesButton([], self._apply)
        return _MultiSelect([], self._apply)

    def _apply_ratings_domain(self, ratings, scope: str,
                              selected: list[str]) -> None:
        if scope == "affix":
            vocab = rule_affix_candidates()
            ratings.set_items([(name, name) for name in vocab])
            ratings.setToolTip(
                tr("命中条件：装备任一条题名属于勾选词条；"
                   "自选词条语义不跑潜力判定"))
            ratings.set_selected(selected or vocab[:1])
            return
        ratings.set_items(
            [(rating, RATING_LABELS.get(rating, rating))
             for rating in reversed(RATING_KEYS)])
        ratings.setToolTip(
            tr("命中条件：预期评级属于勾选档位（全选 = 不限）"))
        ratings.set_selected(selected)

    def _on_rule_context_menu(self, pos) -> None:
        index = self._table.indexAt(pos)
        if not index.isValid() or index.column() != _SEQ_COL:
            return
        row = index.row()
        seq = self._table.cellWidget(row, _SEQ_COL)
        enabled = bool(seq.property("rule_enabled"))
        menu = QMenu(self._table)
        action = menu.addAction(tr("禁用") if enabled else tr("启用"))
        if menu.exec(self._table.viewport().mapToGlobal(pos)) is action:
            self._set_row_enabled(row, not enabled)
            self._apply()

    def _set_row_enabled(self, row: int, enabled: bool) -> None:
        seq = self._table.cellWidget(row, _SEQ_COL)
        if seq is not None:
            seq.setProperty("rule_enabled", enabled)
            seq.setStyleSheet("" if enabled else "color: gray;")
            seq.setToolTip(tr("右键禁用") if enabled else tr("规则已禁用；右键启用"))
        for col in range(1, self._table.columnCount()):
            widget = self._table.cellWidget(row, col)
            if widget is not None:
                widget.setEnabled(enabled)

    # ── 回填 ──

    def _load(self):
        # 用管理器已解析的 MaterialSettings 回填（缺省段/字段已在
        # 解析层落到默认值，无需重复处理）
        m = self._current_group().materials
        self._stone_cb.setChecked(m.stone_check_enabled)
        self._stone_min.setValue(m.stone_min_count)
        self._stone_action.setCurrentIndex(max(
            self._stone_action.findData(m.stone_insufficient_action), 0))
        self._table.setRowCount(0)
        for rule in m.food_rules:
            self._make_row_widgets(rule)
        self._coverage_check.clear()

    # ── 行增删 ──

    def _on_add_rule(self):
        self._loading = True
        self._make_row_widgets(FoodRule())
        self._loading = False
        self._update_move_buttons()
        self._apply()

    def _on_del_rule(self):
        row = self._table.currentRow()
        if row < 0:
            self._status_cb(tr("请先选中要删除的规则行"), True)
            return
        self._table.removeRow(row)
        self._refresh_seq_numbers()
        self._update_move_buttons()
        self._apply()

    def _on_move_up(self):
        row = self._table.currentRow()
        if row <= 0:
            self._status_cb(tr("已是第一条规则，无法上移"), True)
            return
        self._swap_rows(row, row - 1)
        self._table.selectRow(row - 1)
        self._refresh_seq_numbers()
        self._apply()

    def _on_move_down(self):
        row = self._table.currentRow()
        if row < 0 or row >= self._table.rowCount() - 1:
            self._status_cb(tr("已是最后一条规则，无法下移"), True)
            return
        self._swap_rows(row, row + 1)
        self._table.selectRow(row + 1)
        self._refresh_seq_numbers()
        self._apply()

    def _refresh_seq_numbers(self) -> None:
        """刷新序号列，保持与行序一致"""
        for r in range(self._table.rowCount()):
            w = self._table.cellWidget(r, _SEQ_COL)
            if isinstance(w, QLabel):
                w.setText(str(r + 1))

    def _update_move_buttons(self) -> None:
        """根据当前选中行更新移动按钮的启用状态"""
        row = self._table.currentRow()
        has_selection = row >= 0
        # 上移：有选中且不是第一行
        self._up_btn.setEnabled(has_selection and row > 0)
        # 下移：有选中且不是最后一行
        self._down_btn.setEnabled(has_selection and row < self._table.rowCount() - 1)

    def _swap_rows(self, row_a: int, row_b: int) -> None:
        """交换两行的规则数据（含所有控件值）"""
        values_a = self._row_rule(row_a)
        values_b = self._row_rule(row_b)
        self._set_row_values(row_a, values_b)
        self._set_row_values(row_b, values_a)

    def _set_row_values(self, row: int, values: dict) -> None:
        """将 raw dict 写回指定行的控件"""
        parts: _MultiSelect = self._table.cellWidget(row, self._ci["parts"])
        selected_parts = values["parts"]
        if selected_parts == ["全部"]:
            selected_parts = list(QUALITY_PARTS)
        parts.set_selected(selected_parts)
        quality: QComboBox = self._table.cellWidget(row, self._ci["quality"])
        quality.setCurrentIndex(max(
            quality.findData(values["max_quality"]), 0))
        ratings = self._table.cellWidget(row, self._ci["ratings"])
        self._apply_ratings_domain(
            ratings, values["judge_scope"], values["ratings"])
        judge: _JudgeScopeCell = self._table.cellWidget(
            row, self._ci["judge"])
        judge.set_value(values["judge_scope"], values["judge_rules"])
        pct: _PctCell = self._table.cellWidget(row, self._ci["pct"])
        pct.set_value("ge", values["pct"])
        food: QComboBox = self._table.cellWidget(row, self._ci["food"])
        food.setCurrentIndex(max(food.findData(values["food"]), 0))
        action: QComboBox = self._table.cellWidget(
            row, self._ci["insufficient"])
        action.setCurrentIndex(max(action.findData(values["on_insufficient"]), 0))
        self._set_row_enabled(row, values.get("enabled", True))

    # ── 收集 → 校验 → 写盘 → reload ──

    def _row_rule(self, row: int) -> dict:
        """收集一行的规则控件值为 raw dict"""
        parts: _MultiSelect = self._table.cellWidget(row, self._ci["parts"])
        quality: QComboBox = self._table.cellWidget(row, self._ci["quality"])
        ratings = self._table.cellWidget(row, self._ci["ratings"])
        judge: _JudgeScopeCell = self._table.cellWidget(
            row, self._ci["judge"])
        pct: _PctCell = self._table.cellWidget(row, self._ci["pct"])
        food: QComboBox = self._table.cellWidget(row, self._ci["food"])
        action: QComboBox = self._table.cellWidget(
            row, self._ci["insufficient"])
        seq = self._table.cellWidget(row, _SEQ_COL)
        selected_parts = parts.selected()
        if set(selected_parts) == set(QUALITY_PARTS):
            selected_parts = ["全部"]
        return {
            "enabled": bool(seq.property("rule_enabled")),
            "parts": selected_parts,
            "max_quality": quality.currentData(),
            "judge_scope": judge.scope(),
            "judge_rules": judge.rules(),
            "ratings": ratings.selected(),
            "pct_op": "ge",
            "pct": pct.value(),
            "food": food.currentData(),
            "on_insufficient": action.currentData(),
        }

    def _build(self) -> dict:
        # 以最新 raw 为底只替换 materials 段，保留基础规则页负责的
        # min_level / behavior 等其他段
        data = self._manager.get_raw(self._group_key)
        data["materials"] = {
            "stone_check": {
                "enabled": self._stone_cb.isChecked(),
                "min_count": self._stone_min.value(),
                "insufficient_action": self._stone_action.currentData(),
            },
            "food_rules": [
                self._row_rule(row) for row in range(self._table.rowCount())
            ],
        }
        return data

    def _apply(self):
        if self._loading:
            return
        self._coverage_check.clear()
        data = self._build()
        err = self._manager.validate(data)
        if err:
            self._status_cb(tr("校验失败（未保存）：{err}").format(err=err), True)
            return
        try:
            self._manager.save_group(self._group_key, data)
        except Exception as e:  # noqa: BLE001
            logger.exception("材料配置保存失败")
            self._status_cb(tr("保存失败：{e}").format(e=e), True)
            return
        now = datetime.now().strftime("%H:%M:%S")
        self._status_cb(tr("已保存并生效（{now}）").format(now=now), False)
