"""新建备战方案：流派用于快速填充武学，玩法按武学无序组合筛选。

只服务「新建」——已有方案在方案管理表格里逐列编辑，不再开对话框。新建必须
一次给齐两门武学（``create_plan`` 拒绝半套方案），所以这条路径仍是表单。
"""
from __future__ import annotations

from PyQt6.QtCore import QSignalBlocker
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QLineEdit,
    QMessageBox,
    QVBoxLayout,
)

from lvjiang.ui.widgets.combo_box import AutoWidthComboBox
from lvjiang.ui.widgets.layout_helpers import config_field_card, fit_combo_to_contents

from .....i18n import tr
from .....ui.widgets.button_styles import apply_dialog_button_box_style
from ...core.config import GameConfigManager
from ...core.loadout import (
    LoadoutPlan,
    matches_school_arts,
    playstyle_options,
    resolve_school,
    school_arts,
)
from ...core.loadout.models import COMBAT_TYPE_PVE, COMBAT_TYPE_PVP
from ..domain_labels import combat_type_label


class PlanCreateDialog(QDialog):
    """流派是武学组合的便捷入口，不是单独持久化的方案字段。"""

    def __init__(self, game_config: GameConfigManager, parent=None,
                 *, plan: LoadoutPlan | None = None):
        super().__init__(parent)
        self.setWindowTitle(tr("编辑方案") if plan else tr("新建方案"))
        self._game_config = game_config
        self._schools = game_config.get_schools()
        self._editing_plan = plan
        self._preferred_playstyle = ""
        # 用配置面板同款的卡片行，而不是裸 QFormLayout：六个字段平铺在一个
        # 密集块里，标签和编辑器挤在一起，扫读很费劲。
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 12)
        root.setSpacing(10)
        self._edit_name = QLineEdit()
        root.addWidget(config_field_card(tr("方案名称"), self._edit_name))

        self._combo_school = AutoWidthComboBox()
        self._combo_school.addItem(tr("不选择流派"), "")
        for school in self._schools:
            self._combo_school.addItem(school, school)
        fit_combo_to_contents(self._combo_school, minimum=160)
        self._combo_school.currentIndexChanged.connect(self._on_school_changed)
        root.addWidget(config_field_card(tr("流派"), self._combo_school))

        martial_arts = list(game_config.get_martial_arts())
        if plan is not None:
            for art in (plan.main_martial_art, plan.sub_martial_art):
                if art and art not in martial_arts:
                    martial_arts.append(art)
        self._combo_main = AutoWidthComboBox()
        self._combo_main.addItems([""] + martial_arts)
        fit_combo_to_contents(self._combo_main, minimum=160)
        self._combo_main.currentIndexChanged.connect(self._on_arts_changed)
        root.addWidget(config_field_card(tr("主武学"), self._combo_main))
        self._combo_sub = AutoWidthComboBox()
        self._combo_sub.addItems([""] + martial_arts)
        fit_combo_to_contents(self._combo_sub, minimum=160)
        self._combo_sub.currentIndexChanged.connect(self._on_arts_changed)
        root.addWidget(config_field_card(tr("副武学"), self._combo_sub))

        self._combo_playstyle = AutoWidthComboBox()
        self._combo_playstyle.currentIndexChanged.connect(
            self._on_playstyle_changed)
        root.addWidget(config_field_card(tr("玩法"), self._combo_playstyle))
        self._refresh_playstyles()

        self._combo_combat = AutoWidthComboBox()
        for kind in (COMBAT_TYPE_PVE, COMBAT_TYPE_PVP):
            self._combo_combat.addItem(combat_type_label(kind), kind)
        fit_combo_to_contents(self._combo_combat, minimum=160)
        root.addWidget(config_field_card(tr("对战类型"), self._combo_combat))

        if plan is not None:
            self._edit_name.setText(plan.name)
            self._combo_combat.setCurrentIndex(max(
                self._combo_combat.findData(plan.combat_type), 0))
            with QSignalBlocker(self._combo_main), QSignalBlocker(self._combo_sub):
                self._combo_main.setCurrentText(plan.main_martial_art)
                self._combo_sub.setCurrentText(plan.sub_martial_art)
            school = resolve_school(plan.main_martial_art,
                                    plan.sub_martial_art, self._schools) or ""
            with QSignalBlocker(self._combo_school):
                self._combo_school.setCurrentIndex(max(
                    self._combo_school.findData(school), 0))
            self._combo_main.setEnabled(not school)
            self._combo_sub.setEnabled(not school)
            self._preferred_playstyle = plan.playstyle
            self._refresh_playstyles()

        hint = QLabel(tr("选择流派会自动填入对应的两门武学并锁定；"
                         "要自由搭配就选「不选择流派」"))
        hint.setWordWrap(True)
        hint.setContentsMargins(14, 2, 14, 0)
        hint.setStyleSheet("color: palette(mid); font-size: 11px;")
        root.addWidget(hint)
        root.addStretch()

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel)
        apply_dialog_button_box_style(buttons)
        buttons.accepted.connect(self._validate_and_accept)
        buttons.rejected.connect(self.reject)
        # 按钮自成一行，不再当作表单的第七个字段。
        root.addWidget(buttons)

    def _on_school_changed(self, _index: int) -> None:
        school = str(self._combo_school.currentData() or "")
        self._combo_main.setEnabled(not school)
        self._combo_sub.setEnabled(not school)
        if school:
            main_art, sub_art = school_arts(self._schools, school)
            with QSignalBlocker(self._combo_main), QSignalBlocker(self._combo_sub):
                self._combo_main.setCurrentText(main_art)
                self._combo_sub.setCurrentText(sub_art)
        self._refresh_playstyles()

    def _on_arts_changed(self, _index: int) -> None:
        school = str(self._combo_school.currentData() or "")
        if school and not matches_school_arts(
                self._schools, school, self.main_art, self.sub_art):
            # 手动改动流派的预置组合后，转入自由选武学模式。
            with QSignalBlocker(self._combo_school):
                self._combo_school.setCurrentIndex(0)
        self._refresh_playstyles()

    def _refresh_playstyles(self) -> None:
        options = playstyle_options(
            self._game_config, self.main_art, self.sub_art,
            school=str(self._combo_school.currentData() or ""),
            plan=self._editing_plan)
        with QSignalBlocker(self._combo_playstyle):
            self._combo_playstyle.clear()
            for label, value in options:
                self._combo_playstyle.addItem(label, value)
            self._combo_playstyle.setCurrentIndex(max(
                self._combo_playstyle.findData(self._preferred_playstyle), 0))
        fit_combo_to_contents(self._combo_playstyle, minimum=160)
        # 首项恒为「不选择玩法」，只有它时说明这组武学没有登记任何玩法。
        self._combo_playstyle.setEnabled(len(options) > 1)

    def _on_playstyle_changed(self, _index: int) -> None:
        self._preferred_playstyle = self.playstyle

    def _validate_and_accept(self) -> None:
        if not self.main_art or not self.sub_art:
            QMessageBox.warning(
                self, tr("新建方案"), tr("必须同时绑定主武学和副武学"))
            return
        if self.main_art == self.sub_art:
            QMessageBox.warning(
                self, tr("新建方案"), tr("主武学和副武学不能相同"))
            return
        self.accept()

    @property
    def plan_name(self) -> str:
        return self._edit_name.text().strip()

    @property
    def main_art(self) -> str:
        return self._combo_main.currentText()

    @property
    def sub_art(self) -> str:
        return self._combo_sub.currentText()

    @property
    def playstyle(self) -> str:
        return str(self._combo_playstyle.currentData() or "")

    @property
    def combat_type(self) -> str:
        return str(self._combo_combat.currentData() or COMBAT_TYPE_PVE)
