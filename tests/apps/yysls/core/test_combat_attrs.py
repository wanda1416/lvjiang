"""战斗属性聚合与动态抗性测试。"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lvjiang.apps.yysls.core.combat.combat_attrs import (
    CombatAttributes,
    aggregate_equipment_attrs,
    apply_bonus_resistance,
    apply_penetration_resistance,
    apply_three_rate_resistance,
    build_graduation_attrs,
    calculate_judgment_outcomes,
    convert_five_dims,
    has_resistance,
)
from lvjiang.apps.yysls.core.config import get_game_config
from lvjiang.apps.yysls.ui.loadout.combat.attrs_tab import CombatAttrsTab
from tests.case_matrix import case_matrix


def test_deferred_layout_checks_are_cancelled_when_page_is_destroyed(qapp, monkeypatch):
    """退出/关闭页面不能留下访问已销毁 Qt 控件的布局检查。"""
    from PyQt6 import sip
    from PyQt6.QtWidgets import QWidget

    from lvjiang.apps.yysls.ui.loadout.combat.layout_strategies import (
        HalfCardLayout,
        HalfCompactCardLayout,
    )

    for strategy, method in (
        (HalfCardLayout(), '_check_compact'),
        (HalfCompactCardLayout(), '_check_recover'),
    ):
        check = Mock(side_effect=lambda tab: tab.width())
        monkeypatch.setattr(strategy, method, check)
        live, closing = QWidget(), QWidget()
        strategy.on_resize(live)
        strategy.on_resize(closing)
        check.assert_not_called()  # 保持延迟检查，不能改为 resize 内同步重排。
        sip.delete(closing)
        qapp.processEvents()
        check.assert_called_once_with(live)
        sip.delete(live)
        qapp.processEvents()


def test_gain_card_slots_never_share_a_grid_cell(qtbot) -> None:
    """防具技能定音不能与全奇术增伤叠画在同一个网格坐标。"""
    from PyQt6.QtWidgets import QVBoxLayout, QWidget

    from lvjiang.apps.yysls.ui.loadout.combat.cards import CombatCardsMixin

    class Cards(CombatCardsMixin, QWidget):
        def __init__(self):
            super().__init__()
            self._attr_labels = {}

        @staticmethod
        def _set_resistance_text(label, original, _effective, unit):
            label.setText(f"{original}{unit}")

    cards = Cards()
    qtbot.addWidget(cards)
    layout = QVBoxLayout(cards)
    cards._add_gain_card(layout)

    positions = [(row, column) for _, row, column in cards._gain_grid_items]
    assert len(positions) == len(set(positions))
    assert (2, 1) in positions  # 全奇术增伤
    assert {(4, 0), (4, 1)} <= set(positions)  # 防具定音技能
    assert len(cards._skill_bonus_slots) == 4
    assert {(5, 0), (5, 1)} <= set(positions)
    assert all(not slot[0].isHidden() for slot in cards._skill_bonus_slots)

    names = list(dict.fromkeys(
        get_game_config().get_aliases_for_category("指定技能增效")
    ))[:4]
    assert len(names) == 4
    CombatAttrsTab._refresh_extra_attrs(
        cards, {name: 0.08 for name in names}, 0.0,
    )
    assert [slot[1].text() for slot in cards._skill_bonus_slots] == sorted(names)
    positions = [(row, column) for _, row, column in cards._gain_grid_items]
    assert len(positions) == len(set(positions))
    assert {(5, 0), (5, 1)} <= set(positions)


def test_legacy_qishu_affixes_fold_into_all_qishu_without_mutating_equipment() -> None:
    equipped = {
        "head": {"affix_1": {"name": "单体类奇术增伤", "value": 8.0}},
        "chest": {"affix_1": {"name": "群体类奇术增伤", "value": 7.0}},
    }

    attrs = aggregate_equipment_attrs(equipped, normalize=False)

    assert attrs.all_qs_bonus == pytest.approx(0.15)
    assert attrs.single_qs_bonus == 0.0
    assert attrs.group_qs_bonus == 0.0
    assert equipped["head"]["affix_1"]["name"] == "单体类奇术增伤"


@case_matrix("name", [
    "十方破阵武学技增伤",
    "千机索天重击增伤",
    "明川药典治疗技增疗",
])
def test_configured_skill_bonus_is_aggregated_as_dynamic_bonus(name: str) -> None:
    attrs = aggregate_equipment_attrs({
        "head": {"dingyin": {"name": name, "value": 8.0}},
    })

    assert attrs.extra_attrs[name] == pytest.approx(0.08)
    assert has_resistance(name)


def test_unconfigured_skill_like_name_is_not_accepted_by_suffix() -> None:
    name = "不存在的武学技增伤"
    attrs = aggregate_equipment_attrs({
        "head": {"dingyin": {"name": name, "value": 8.0}},
    })

    assert name not in attrs.extra_attrs
    assert not has_resistance(name)


def test_resistance_functions_accept_level_config_values() -> None:
    assert apply_three_rate_resistance("crit_rate", 1.0, 100) == pytest.approx(0.5)
    assert apply_bonus_resistance(0.3, resistance=20) == pytest.approx(0.25)
    assert apply_penetration_resistance(12, 36, 20) == pytest.approx(46)


def _active_resistances() -> tuple[float, float]:
    """当前赛季装备等级的（判定抗性, 增益抗性）。

    抗性是每个等阶都会变的游戏数值，测试里写死只会让补数据的提交无端变红。
    这里和生产走同一条取值链路，验的是接线而不是某一赛季的数字。
    """
    gc = get_game_config()
    config = gc.level_config_for(gc.current_equip_level())
    assert config is not None, "当前赛季装备等级没有对应的等级配置"
    return float(config.judge_resistance or 0), float(config.buff_resistance or 0)


def test_combat_panel_uses_active_season_resistances() -> None:
    gc = get_game_config()
    panel = SimpleNamespace(
        _effective_world_level=lambda: gc.current_equip_level())
    assert CombatAttrsTab._current_resistances(panel) == _active_resistances()


def test_judgment_and_gain_cards_share_yellow_display_menu(monkeypatch) -> None:
    labels = []
    toggles = []
    parents = []

    class FakeMenu:
        def __init__(self, _parent):
            parents.append(_parent)
            self.action = object()

        def addAction(self, label):
            labels.append(label)
            return self.action

        def exec(self, _position):
            return self.action

    class FakeCard:
        @staticmethod
        def mapToGlobal(position):
            return position

    fake = type("FakeCombatTab", (), {})()
    fake._judgment_card = FakeCard()
    fake._gain_card = FakeCard()
    fake._resistance_only = False
    fake._set_resistance_only = toggles.append
    monkeypatch.setattr(
        "lvjiang.apps.yysls.ui.loadout.combat.attrs_tab.QMenu", FakeMenu)
    monkeypatch.setattr(
        "lvjiang.apps.yysls.ui.loadout.combat.attrs_tab.tr", lambda text: text)

    CombatAttrsTab._show_judgment_display_menu(fake, object())
    fake._resistance_only = True
    CombatAttrsTab._show_judgment_display_menu(
        fake, object(), fake._gain_card)

    assert labels == [
        "仅展示黄字三率和增效",
        "展示白字和黄字三率和增效",
    ]
    assert toggles == [True, False]
    assert parents == [fake._judgment_card, fake._gain_card]


def test_yellow_display_toggle_refreshes_and_persists_once() -> None:
    calls = []
    fake = type("FakeCombatTab", (), {})()
    fake._resistance_only = False
    fake._refresh_display = lambda: calls.append("refresh")
    fake._save_selection = lambda: calls.append("save")

    CombatAttrsTab._set_resistance_only(fake, True)
    CombatAttrsTab._set_resistance_only(fake, True)

    assert fake._resistance_only is True
    assert calls == ["refresh", "save"]


def test_build_graduation_attrs_is_the_shared_resistance_boundary() -> None:
    base = CombatAttributes(
        precision=0.8, outer_pen=36, lieshi_pen=36, boss_bonus=0.08,
    )
    equipment = CombatAttributes(
        precision=0.2, outer_pen=12, wuxiang_pen=14.5, boss_bonus=0.015,
    )
    result = build_graduation_attrs(base, equipment, "裂石·钧")
    judge, buff = _active_resistances()

    assert result.precision == pytest.approx(
        apply_three_rate_resistance("precision", 1.0, judge))
    assert result.outer_pen == pytest.approx(
        apply_penetration_resistance(12, 36, buff))
    assert result.lieshi_pen == pytest.approx(
        apply_penetration_resistance(14.5, 36, buff))
    assert result.boss_bonus == pytest.approx(
        apply_bonus_resistance(0.095, resistance=buff))


def test_fold_wuxiang_pen_is_the_single_place_wuxiang_is_mapped() -> None:
    """面板展示与毕业率输入都用同一份折算：无相穿透只在这里进本流派属攻穿透。"""
    from lvjiang.apps.yysls.core.combat.combat_attrs import fold_wuxiang_pen

    equipment = CombatAttributes(lieshi_pen=3.0, wuxiang_pen=14.5)
    folded = fold_wuxiang_pen(equipment, "lieshi_pen")
    assert folded.lieshi_pen == pytest.approx(17.5)
    assert folded.wuxiang_pen == 0.0                       # 已并入，清零保证幂等
    assert equipment.lieshi_pen == pytest.approx(3.0)     # 不改入参
    assert equipment.wuxiang_pen == pytest.approx(14.5)
    # 流派无属性 / 无无相穿透：原样返回
    assert fold_wuxiang_pen(equipment, None) is equipment
    assert fold_wuxiang_pen(CombatAttributes(lieshi_pen=3.0), "lieshi_pen").lieshi_pen == 3.0
    # 面板先折算再交给 build_graduation_attrs：与直接传原始装备值结果一致，不二次相加
    base = CombatAttributes(lieshi_pen=36)
    once = build_graduation_attrs(base, equipment, "裂石·钧")
    twice = build_graduation_attrs(base, folded, "裂石·钧")
    assert once.lieshi_pen == twice.lieshi_pen == pytest.approx(
        apply_penetration_resistance(17.5, 36, _active_resistances()[1]))


def test_judgment_outcomes_use_yellow_rates_and_direct_rates() -> None:
    attrs = CombatAttributes(
        precision=1.0,
        crit_rate=1.0,
        intent_rate=0.4,
        direct_crit=0.1,
        direct_intent=0.05,
    )

    rates = calculate_judgment_outcomes(attrs, resistance=100)

    assert rates.precision == pytest.approx(0.825)
    assert rates.crit_chance == pytest.approx(0.6)
    assert rates.intent_chance == pytest.approx(0.25)
    assert rates.crit == pytest.approx(0.495)
    assert rates.intent == pytest.approx(0.25)
    assert rates.normal == pytest.approx(0.12375)
    assert rates.scratch == pytest.approx(0.13125)
    assert sum((rates.crit, rates.intent, rates.normal, rates.scratch)) \
        == pytest.approx(1.0)


def test_judgment_outcomes_prioritize_intent_when_rates_overflow() -> None:
    attrs = CombatAttributes(
        precision=1.0,
        crit_rate=0.8,
        intent_rate=0.4,
        direct_crit=0.2,
        direct_intent=0.2,
    )

    rates = calculate_judgment_outcomes(attrs, resistance=0)

    assert rates.intent == pytest.approx(0.6)
    assert rates.crit == pytest.approx(0.4)
    assert rates.normal == pytest.approx(0.0)
    assert rates.scratch == pytest.approx(0.0)


def test_judgment_outcomes_report_white_overflow_at_yellow_caps() -> None:
    attrs = CombatAttributes(
        precision=1.9,
        crit_rate=1.75,
        intent_rate=0.9,
    )

    rates = calculate_judgment_outcomes(attrs, resistance=100)

    assert (rates.white_precision, rates.white_crit, rates.white_intent) == (
        1.9, 1.75, 0.9,
    )
    assert rates.precision == pytest.approx(1.0)
    assert rates.judgment_crit == pytest.approx(0.8)
    assert rates.judgment_intent == pytest.approx(0.4)
    assert rates.precision_overflow == pytest.approx(0.55)
    assert rates.crit_overflow == pytest.approx(0.15)
    assert rates.intent_overflow == pytest.approx(0.1)


def test_judgment_popup_shows_white_sources_and_overflow_before_final_rates(
    qtbot, monkeypatch,
) -> None:
    from PyQt6.QtWidgets import QLabel

    from lvjiang.apps.yysls.ui.loadout.combat.attrs_tab import (
        _JudgmentOutcomePopup,
    )

    monkeypatch.setattr(
        "lvjiang.apps.yysls.ui.loadout.combat.attrs_tab.tr",
        lambda text: text,
    )
    rates = calculate_judgment_outcomes(
        CombatAttributes(precision=1.9, crit_rate=1.75, intent_rate=0.9),
        resistance=100,
    )
    popup = _JudgmentOutcomePopup(rates)
    qtbot.addWidget(popup)
    labels = [label.text() for label in popup.findChildren(QLabel)]

    assert labels.index("判定精准") < labels.index("判定会心")
    assert labels.index("判定会心") < labels.index("判定会意")
    assert labels.index("判定会意") < labels.index("最终会心")
    assert "白字会心率 175.00%" in labels
    assert "80.00%（溢出白字会心率 15.00%）" in labels
    assert "100.00%（溢出白字精准率 55.00%）" in labels
    assert "40.00%（溢出白字会意率 10.00%）" in labels


# ── 五维转换 ──────────────────────────────────────────────

#: 归一容差。当前实测系数下最差 0.986（势/敏），留 2% 余量；
#: 三率侧那 1.4% 缺口查清后应收紧。
_FIVE_DIM_TOLERANCE = 0.02

_DIM_ARG = {"劲": "jin", "势": "shi", "敏": "min_val"}


def _cap(level: int, category: str) -> float:
    entry = get_game_config().get_affix_caps(level, category)
    assert entry is not None, f"affix_caps 缺少 {level} 级的 {category}"
    return float(entry["cap"])


@case_matrix("dimension", ["劲", "势", "敏"])
def test_one_full_dimension_affix_is_worth_exactly_one_affix(dimension: str) -> None:
    """一条满值五维词条产出的各项，按各自词条满值归一后相加应为 1。

    这是判断转换系数对不对的硬标准。早期那组自行拟合的系数
    （敏 1.0小外攻 + 0.075%会心）归一后是 1.044——超过一整条词条，
    不可能成立，正是靠这条不变量认出来的。

    系数与 affix_caps 任一侧改动都会打破它，所以两边漂移都会在这里红灯。
    """
    level = 110
    attrs = convert_five_dims(**{_DIM_ARG[dimension]: _cap(level, "五维属性")})

    normalized = (attrs.min_outer + attrs.max_outer) / _cap(level, "外功攻击")
    normalized += attrs.crit_rate * 100 / _cap(level, "会心率")
    normalized += attrs.intent_rate * 100 / _cap(level, "会意率")

    assert normalized == pytest.approx(1.0, abs=_FIVE_DIM_TOLERANCE), (
        f"{dimension} 归一后为 {normalized:.4f}，偏离一整条词条超过 "
        f"{_FIVE_DIM_TOLERANCE:.0%}；系数或 affix_caps 有一侧不对"
    )


def test_five_dimension_conversion_targets() -> None:
    """每一维只落到它该落的字段上，不串味。"""
    jin = convert_five_dims(jin=100)
    assert (jin.min_outer, jin.max_outer) == pytest.approx((22.5, 136.0))
    assert (jin.crit_rate, jin.intent_rate) == (0.0, 0.0)

    shi = convert_five_dims(shi=100)
    assert (shi.max_outer, shi.intent_rate) == pytest.approx((90.0, 0.038))
    assert (shi.min_outer, shi.crit_rate) == (0.0, 0.0)

    agility = convert_five_dims(min_val=100)
    assert (agility.min_outer, agility.crit_rate) == pytest.approx((90.0, 0.076))
    assert (agility.max_outer, agility.intent_rate) == (0.0, 0.0)


def test_five_dimension_affixes_are_summed_before_conversion() -> None:
    """多件装备上的同一维先累计再换算，避免逐件取整放大误差。"""
    split = aggregate_equipment_attrs({
        "head": {"affix_1": {"name": "敏", "value": 40.0}},
        "chest": {"affix_1": {"name": "敏", "value": 36.8}},
    })

    assert split.min_outer == pytest.approx(convert_five_dims(min_val=76.8).min_outer)
    assert split.crit_rate == pytest.approx(convert_five_dims(min_val=76.8).crit_rate)


def test_play_style_reverse_derivation_ignores_panel_assumptions(monkeypatch):
    """反推基础属性 = 游戏面板 − 真实装备 − 弓玦。游戏面板对应的是真实穿戴，
    面板上勾着的满承音/满等级/模拟转律不能被扣进去；否则勾选状态一变，
    同一份面板数值反推出不同的基础属性。"""
    from lvjiang.apps.yysls.core.config import get_game_config
    from lvjiang.apps.yysls.core.graduation.assumptions import Assumptions
    from lvjiang.apps.yysls.core.graduation.scoring import equipment_attrs
    from lvjiang.apps.yysls.ui.loadout.combat.play_style_dialog import (
        PlayStyleDialogMixin,
    )

    gc = get_game_config()
    raw = {"main_weapon": {
        "type": "剑", "name": "剑", "level": 100, "quality": "gold",
        "affix_1": {"name": "最大外功攻击", "value": 80.0},
        "affix_2": {"name": "会心率", "value": 5.0, "unit": "%"},
        "affix_3": {"name": "劲", "value": 40},
    }}
    true_base = CombatAttributes(min_outer=1000, max_outer=2000, crit_rate=0.10)
    panel = true_base + equipment_attrs(raw, gc)      # 游戏面板 = 基础 + 真实装备

    saved: dict = {}

    class _Host(PlayStyleDialogMixin):
        # 面板上勾着满等级 + 满承音：反推必须无视
        def assumptions(self):
            return Assumptions(full_level=110, full_chengyin=True)

        def _equipped_snapshot(self):
            return raw

        def _compute_gongjue_attrs(self):
            return CombatAttributes()

        def _save_play_style(self, school, name, base_attrs):
            saved["base"] = base_attrs

        def _refresh_play_styles(self):
            pass

        _combo_play_style = type("C", (), {"setCurrentText": lambda self, _n: None})()

    monkeypatch.setattr(
        "PyQt6.QtWidgets.QMessageBox.information", lambda *a, **k: None)
    PlayStyleDialogMixin._commit_play_style(
        _Host(), "鸣金·虹", "测试", panel, workflow_triggered=False)

    base = saved["base"]
    assert base.min_outer == pytest.approx(true_base.min_outer)
    assert base.max_outer == pytest.approx(true_base.max_outer)
    assert base.crit_rate == pytest.approx(true_base.crit_rate)


def test_play_style_reverse_derivation_subtracts_equipment_set_bonus(monkeypatch):
    """手填面板新建属性时，套装加成与单件装备属性一样必须被扣除。"""
    from lvjiang.apps.yysls.core.config import get_game_config
    from lvjiang.apps.yysls.core.graduation.scoring import equipment_attrs
    from lvjiang.apps.yysls.ui.loadout.combat.play_style_dialog import (
        PlayStyleDialogMixin,
    )

    raw = {
        "main_weapon": {"type": "剑", "level": 110, "equipment_set": "yudou"},
        "sub_weapon": {"type": "枪", "level": 110, "equipment_set": "yudou"},
        "ring": {"type": "环", "level": 110, "equipment_set": "feisun"},
        "pendant": {"type": "佩", "level": 110, "equipment_set": "feisun"},
    }
    true_base = CombatAttributes(max_outer=2000, intent_rate=0.2)
    panel = true_base + equipment_attrs(raw, get_game_config())
    saved: dict = {}

    class _Host(PlayStyleDialogMixin):
        def _equipped_snapshot(self):
            return raw

        def _compute_gongjue_attrs(self):
            return CombatAttributes()

        def _save_play_style(self, school, name, base_attrs):
            saved["base"] = base_attrs

        def _refresh_play_styles(self):
            pass

        _combo_play_style = type("C", (), {"setCurrentText": lambda self, _n: None})()

    monkeypatch.setattr(
        "PyQt6.QtWidgets.QMessageBox.information", lambda *a, **k: None)
    PlayStyleDialogMixin._commit_play_style(
        _Host(), "鸣金·虹", "测试", panel, workflow_triggered=False)

    assert saved["base"].max_outer == pytest.approx(true_base.max_outer)
    assert saved["base"].intent_rate == pytest.approx(true_base.intent_rate)


def test_dynamic_slot_matches_fixed_row_height_under_vertical_pressure(qtbot):
    """动态槽不得因 setMinimumHeight 覆盖 minimumSizeHint 而被压矮，且参与 attrName 对齐。"""
    from PyQt6.QtWidgets import QGridLayout, QLabel, QWidget

    from lvjiang.apps.yysls.ui.loadout.combat.cards import CombatCardsMixin

    class _Host(CombatCardsMixin, QWidget):
        def __init__(self):
            super().__init__()
            self._attr_labels = {}
            grid = QGridLayout(self)
            grid.setVerticalSpacing(8)
            self.w_fixed = self._create_attr_widget("全武学增效", "all_skill_bonus")
            self._attr_labels["all_skill_bonus"].setText(
                "11.20%(<span style='color:#d4a017;'>8.48%</span>)"
            )
            grid.addWidget(self.w_fixed, 0, 0)
            self.w_dyn, self.d_name, self.d_val = self._create_dynamic_slot(grid, 1, 0)
            self.d_name.setText("剑武学增伤")
            self.d_val.setText(
                "11.30%(<span style='color:#d4a017;'>8.56%</span>)"
            )

    host = _Host()
    qtbot.addWidget(host)
    host.resize(240, 40)
    host.show()
    qtbot.wait(10)

    assert host.w_dyn.minimumHeight() == 0
    assert host.w_dyn.height() == host.w_fixed.height()
    assert host.w_dyn.findChild(QLabel, "attrName") is host.d_name
