"""来源拆分必须与真实公共计算链路一致，且不改写装备或基础属性。"""

from copy import deepcopy

import pytest

from lvjiang.apps.yysls.core.combat.attribute_sources import (
    build_attribute_source_report,
)
from lvjiang.apps.yysls.core.combat.combat_attrs import (
    CombatAttributes,
    GraduationAttrContext,
    fold_wuxiang_pen,
)
from lvjiang.apps.yysls.core.config import get_game_config
from lvjiang.apps.yysls.core.graduation.assumptions import Assumptions
from lvjiang.apps.yysls.core.graduation.scoring import equipment_attrs, graduation_input


def test_sources_match_scoring_with_stacking_dimensions_sets_and_penetration():
    config = get_game_config()
    base = CombatAttributes(min_outer=100, precision=1.134, mingjin_pen=6)
    gongjue = CombatAttributes(intent_rate=0.04)
    equipped = {
        "main_weapon": {
            "level": 115, "quality": "gold", "equipment_set": "yudou",
            "affix_1": {"name": "劲", "value": 30},
            "affix_2": {"name": "剑武学增伤", "value": 5},
            "dingyin": {"name": "无相穿透", "value": 10},
        },
        "sub_weapon": {
            "level": 110, "quality": "gold", "equipment_set": "yudou",
            "affix_1": {"name": "剑武学增伤", "value": 8},
        },
        "ring": {"level": 115, "quality": "gold", "equipment_set": "yudou"},
        "pendant": {"level": 115, "quality": "gold", "equipment_set": "yudou"},
        "head": {"dingyin": {"name": "无名剑法武学技增伤", "value": 8}},
    }
    original = deepcopy(equipped)
    context = GraduationAttrContext.from_school("鸣金·虹", world_level=115, game_config=config)
    projected = Assumptions(full_level=115).project(equipped)
    report = build_attribute_source_report(
        base, gongjue, projected, context=context, school="鸣金·虹", game_config=config)
    expected_raw = base + gongjue + fold_wuxiang_pen(equipment_attrs(projected, config), context.target_pen_field)
    expected_final = graduation_input(base + gongjue, projected, "鸣金·虹", config, attr_context=context)
    summed = CombatAttributes()
    for contribution in report.contributions:
        summed = summed + contribution.attrs
    for attrs in (summed, report.raw):
        for field, value in expected_raw.to_dict().items():
            if field == "extra_attrs":
                assert attrs.extra_attrs == pytest.approx(value)
            else:
                assert getattr(attrs, field) == pytest.approx(value)
    assert report.effective.to_dict() == expected_final.to_dict()
    assert report.category_attrs("equipment_base").min_outer == 380
    assert report.category_attrs("equipment_set").max_outer > 0
    assert report.category_attrs("affix").extra_attrs["剑武学增伤"] == pytest.approx(0.08)
    assert report.category_attrs("dingyin").mingjin_pen == 10
    assert report.category_attrs("dingyin").wuxiang_pen == 0
    assert report.excluded == ("主武器 · 剑武学增伤",)
    assert any("五维转换" in source.label for source in report.contributions)
    assert equipped == original
    base.min_outer = 999
    assert report.category_attrs("base").min_outer == 100


def test_sources_raw_includes_talent_dim_delta_when_base_has_dims():
    config = get_game_config()
    base = CombatAttributes(
        min_outer=1000, max_outer=2000,
        dim_jin=328.0, dim_min=328.0, dim_shi=328.0,
    )
    gongjue = CombatAttributes()
    equipped = {
        "main_weapon": {
            "level": 115, "quality": "gold",
            "affix_1": {"name": "势", "value": 60.0},
        },
    }
    context = GraduationAttrContext.from_school("鸣金·虹", world_level=115, game_config=config)
    report = build_attribute_source_report(
        base, gongjue, equipped, context=context, school="鸣金·虹", game_config=config)
    summed = CombatAttributes()
    for contribution in report.contributions:
        summed = summed + contribution.attrs
    assert summed.max_outer == pytest.approx(report.raw.max_outer)
    assert summed.intent_rate == pytest.approx(report.raw.intent_rate)
    assert report.raw.max_outer == pytest.approx(report.effective.max_outer)
    assert any("武学天赋" in c.label for c in report.contributions)


def test_talent_dim_delta_uses_level_caps_and_566_base_dim_for_lieshi_xiao():
    from lvjiang.apps.yysls.core.combat.combat_attrs import talent_dim_delta

    base = CombatAttributes(dim_jin=500.0)
    equip = CombatAttributes(dim_jin=100.0)  # span = min(600, 566) - 500 = 66

    d115 = talent_dim_delta(base, equip, "裂石·霄", level=115)
    assert d115.max_outer == pytest.approx(139.6 * 66.0 / 566.0)
    assert d115.crit_rate == pytest.approx(0.162 * 66.0 / 566.0)

    d120 = talent_dim_delta(base, equip, "裂石·霄", level=120)
    assert d120.max_outer == pytest.approx(160.4 * 66.0 / 566.0)
    assert d120.crit_rate == pytest.approx(0.184 * 66.0 / 566.0)
