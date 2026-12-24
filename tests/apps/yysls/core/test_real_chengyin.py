"""真实装备的承音操作。

承音直接对「承音」复选框操作：勾选要同时决定目标等级、按升级表换掉被合并
的词条、把数值截断到承音上限（缺一件写入就会被养成规则拒掉），取消则按
「承音状态不能撤销」拦截。等级下拉在真实养成里也开放，只给原等级与承音目标。
"""

from __future__ import annotations

import pytest

from lvjiang.apps.yysls.core.affix_cap import affix_cap_value
from lvjiang.apps.yysls.core.combat.combat_attrs import (
    aggregate_equipment_attrs,
    effective_equipped,
)
from lvjiang.apps.yysls.core.config import get_game_config
from lvjiang.apps.yysls.core.equip_parser.models import make_fingerprint
from lvjiang.apps.yysls.core.loadout.development_rules import (
    check_real_development,
)
from lvjiang.apps.yysls.core.loadout.repository import LoadoutRepository
from lvjiang.apps.yysls.ui.loadout.equip.mock_dialog import MockEquipDialog


@pytest.fixture
def gc():
    return get_game_config()


def _equip(part: str, level: int, affixes: list[tuple[str, float]], *,
           chengyin: bool = False) -> dict:
    equip = {
        "type": part, "name": "测试装备", "level": level,
        "original_level": level, "quality": "gold", "is_chengyin": chengyin,
    }
    for index, (name, value) in enumerate(affixes, 1):
        equip[f"affix_{index}"] = {"name": name, "value": value, "unit": "%"}
    equip["_fp"] = make_fingerprint(equip)
    return equip


def _dialog(qtbot, equip: dict) -> MockEquipDialog:
    dialog = MockEquipDialog(equip)
    qtbot.addWidget(dialog)
    return dialog


_HELM_110 = [("会意率", 5.0), ("单体类奇术增伤", 15.4),
             ("最大外功攻击", 100.0), ("劲", 50.0), ("势", 50.0)]


# ─── 复选框直接操作、等级可由用户切换 ──────────────────────

def test_chengyin_checkbox_is_operable_in_real_development(qtbot):
    """承音不再由单独按钮执行：未承音装备的复选框可直接勾选。"""
    dialog = _dialog(qtbot, _equip("冠胄", 110, _HELM_110))

    assert dialog._check_chengyin.isEnabled() is True
    assert dialog._check_chengyin.isChecked() is False
    assert not hasattr(dialog, "_btn_chengyin")


def test_level_dropdown_lists_every_configured_level(qtbot, gc):
    """等级下拉给出全部已配置等阶，默认停在装备当前等级。"""
    dialog = _dialog(qtbot, _equip("冠胄", 110, _HELM_110))

    levels = [
        dialog._combo_level.itemData(i)
        for i in range(dialog._combo_level.count())
    ]
    configured = sorted(item.level for item in gc.get_level_configs())
    assert levels == configured
    assert dialog._get_level() == 110
    assert dialog._combo_level.isEnabled() is True


def test_chengyin_equipment_can_still_switch_level_for_the_estimate(qtbot, gc):
    """已承音的 110 阶装备能切到 115：既看估算，也能真的继续承音上去。"""
    dialog = _dialog(qtbot, _equip(
        "冠胄", 110, [("最大外功攻击", 100.0)], chengyin=True))

    assert dialog._combo_level.isEnabled() is True
    levels = [
        dialog._combo_level.itemData(i)
        for i in range(dialog._combo_level.count())
    ]
    assert 115 in levels

    dialog._combo_level.setCurrentIndex(dialog._combo_level.findData(115))

    assert dialog._stone_target_level() == 115
    assert dialog._lbl_stone_estimate.text() == (
        "当前装备承音喂满需要 5 个传律石（115 阶承音上限）")
    # 承音状态本身没被改动，仍勾着且只读（状态不可撤销）
    assert dialog._check_chengyin.isChecked() is True
    assert dialog._check_chengyin.isEnabled() is False


def test_chengyin_can_be_repeated_to_the_next_level(qtbot, gc):
    """承音不是一次性的：已承音的 110 装备还能继续承音到 115。

    游戏里 105 → 110 → 115 是逐阶承音上去的，「已承音」只说明状态不可撤销，
    不代表等级到顶。
    """
    equip = _equip("冠胄", 110, [
        ("会意率", 5.0), ("单体类奇术增伤", 15.4), ("最大外功攻击", 100.0),
        ("劲", 50.0), ("势", 50.0)], chengyin=True)
    dialog = _dialog(qtbot, equip)

    dialog._combo_level.setCurrentIndex(dialog._combo_level.findData(115))
    result = dialog._build_real_development_data()

    assert result["level"] == 115
    assert result["is_chengyin"] is True
    # 跨阶被合并的词条只是改名，不是转律
    assert result["affix_2"]["name"] == "全奇术增伤"
    assert not result["affix_2"].get("is_transferred")
    assert check_real_development(equip, result) is None
    assert dialog._validate_real_development(result) is None


def test_repeat_chengyin_still_requires_the_next_level(gc):
    """重复承音同样只能一阶一阶走：105 的装备不能一步跳到 115。"""
    old = _equip("冠胄", 105, [("会意率", 5.0)], chengyin=True)
    new = {**old, "level": 115, "is_chengyin": True}

    assert check_real_development(old, new) == "承音只能提升到下一个已配置等级"


def test_repeat_chengyin_below_the_season_floor_is_rejected(gc):
    """作废线以下的已承音装备不能再往上承音。"""
    floor = gc.current_min_chengyin_level()
    below = max(
        (c.level for c in gc.get_level_configs() if c.level < floor),
        default=0)
    if not below:
        pytest.skip("没有低于作废线的已配置等级")
    nxt = min(c.level for c in gc.get_level_configs() if c.level > below)
    old = _equip("冠胄", below, [("会意率", 5.0)], chengyin=True)
    new = {**old, "level": nxt, "is_chengyin": True}

    assert check_real_development(old, new) == "本赛季该等级的装备已不能承音"


def test_stone_estimate_follows_the_selected_level(qtbot, gc):
    """切到 115 就按 115 的满值与承音上限算，切回 110 就按 110 的。"""
    equip = _equip("冠胄", 110, [("最大外功攻击", 100.0)])
    dialog = _dialog(qtbot, equip)

    assert dialog._stone_target_level() == 110
    at_110 = dialog._lbl_stone_estimate.text()
    assert at_110 == "当前装备承音喂满需要 3 个传律石（110 阶承音上限）"

    dialog._combo_level.setCurrentIndex(dialog._combo_level.findData(115))
    assert dialog._stone_target_level() == 115
    at_115 = dialog._lbl_stone_estimate.text()
    # 115 的满值更大、承音上限更高，需要的颗数多于按 110 算
    assert at_115 == "当前装备承音喂满需要 5 个传律石（115 阶承音上限）"
    assert "115" in at_115


def test_checking_chengyin_moves_level_to_the_target(qtbot, gc):
    """勾选承音把等级带到承音目标：只看复选框就能完成一次承音。"""
    dialog = _dialog(qtbot, _equip("冠胄", 110, _HELM_110))

    dialog._check_chengyin.setChecked(True)

    assert dialog._get_level() == 115


def test_unchecking_chengyin_on_scanned_chengyin_equipment_is_reverted(qtbot, gc):
    """扫描时已承音的装备不能撤销：取消勾选会被挡回并说明原因。"""
    dialog = _dialog(qtbot, _equip(
        "冠胄", gc.current_equip_level(), [("会意率", 5.0)], chengyin=True))

    dialog._check_chengyin.setChecked(False)

    assert dialog._check_chengyin.isChecked() is True


# ─── 跨等阶承音 ────────────────────────────────────────────

def test_chengyin_upgrades_the_merged_affix_without_looking_like_a_transmute(
        qtbot, gc):
    """跨过 115 时旧奇术词条换成全奇术增伤——是改名，不是转律。

    当成转律的话会打上 is_transferred、触发转律冷却，并占掉这件装备唯一的
    转律名额；养成校验也会因为「不支持该转律变化」直接拒绝写入。
    """
    equip = _equip("冠胄", 110, _HELM_110)
    dialog = _dialog(qtbot, equip)

    dialog._check_chengyin.setChecked(True)
    result = dialog._build_real_development_data()

    assert result["level"] == 115
    assert result["is_chengyin"] is True
    assert result["affix_2"]["name"] == "全奇术增伤"
    assert not result["affix_2"].get("is_transferred")
    assert not result.get("cooldown_kind")
    assert check_real_development(equip, result) is None


def test_repository_does_not_start_transmute_cooldown_for_affix_upgrade(
        qtbot, tmp_path):
    """承音自动改名必须在仓储写入边界也保持为承音，而不是转律。"""
    equip = _equip("冠胄", 110, _HELM_110)
    dialog = _dialog(qtbot, equip)
    dialog._check_chengyin.setChecked(True)
    result = dialog._build_real_development_data()
    repo = LoadoutRepository("test-user", tmp_path)
    old_fp = repo.upsert_item(equip)

    new_fp = repo.update_real_development(old_fp, result)

    stored = repo.load().equipment_items[new_fp]
    assert stored["affix_2"]["name"] == "全奇术增伤"
    assert not stored.get("cooldown_kind")
    assert not stored.get("cooldown_expires_at")


def test_upgraded_affix_still_feeds_the_calculation(qtbot, gc):
    """改名后这条词条必须照样算进去，否则承音等于白丢一条词条。"""
    equip = _equip("冠胄", 110, _HELM_110)
    dialog = _dialog(qtbot, equip)

    dialog._check_chengyin.setChecked(True)
    result = dialog._build_real_development_data()

    before = aggregate_equipment_attrs(effective_equipped({"head": equip}, gc))
    after = aggregate_equipment_attrs(effective_equipped({"head": result}, gc))
    assert before.all_qs_bonus == pytest.approx(0.154)
    assert after.all_qs_bonus == pytest.approx(0.154)


def test_affix_retired_from_the_new_first_pool_survives_chengyin(qtbot):
    """115 不再首出「体」，但原生 110 首出的那条承音后仍然留着。

    换等级时重建词条下拉会把它从候选里抹掉、连带清空该行，承音就变成了
    「删词条」而被写入校验拒掉。
    """
    equip = _equip("胫甲", 110, [
        ("体", 30.0), ("最大外功攻击", 100.0), ("劲", 50.0),
        ("势", 50.0), ("外功防御", 40.0)])
    dialog = _dialog(qtbot, equip)

    dialog._check_chengyin.setChecked(True)
    result = dialog._build_real_development_data()

    assert result["affix_1"]["name"] == "体"
    assert check_real_development(equip, result) is None


# ─── 原地承音与截断 ────────────────────────────────────────

def test_top_level_equipment_chengyins_in_place_and_clamps(qtbot, gc):
    """已在本赛季最高等阶的装备升无可升：只标记承音，数值落到承音上限。"""
    level = gc.current_equip_level()
    names = ["会意率", "全奇术增伤", "最大外功攻击", "劲", "势"]
    equip = _equip("冠胄", level, [
        (name, float(affix_cap_value(level, name, game_config=gc) or 0))
        for name in names])
    dialog = _dialog(qtbot, equip)

    dialog._check_chengyin.setChecked(True)
    result = dialog._build_real_development_data()

    assert result["level"] == level
    assert result["is_chengyin"] is True
    for index, name in enumerate(names, 1):
        cap = affix_cap_value(level, name, chengyin=True, game_config=gc)
        assert result[f"affix_{index}"]["value"] == pytest.approx(cap)
    assert check_real_development(equip, result) is None


def test_in_place_chengyin_state_change_is_a_real_edit(qtbot, gc):
    """数值已经处于承音上限时，单独写入承音状态也不是空操作。"""
    level = gc.current_equip_level()
    names = ["会意率", "全奇术增伤", "最大外功攻击", "劲", "势"]
    equip = _equip("冠胄", level, [
        (name, float(affix_cap_value(
            level, name, chengyin=True, game_config=gc) or 0))
        for name in names
    ])
    dialog = _dialog(qtbot, equip)

    dialog._check_chengyin.setChecked(True)
    result = dialog._build_real_development_data()

    assert result["is_chengyin"] is True
    assert dialog._validate_real_development(result) is None


def test_clamping_down_is_allowed_only_at_the_moment_of_chengyin(gc):
    """截断只在承音那一刻合法，之后再降数值仍然是「培养倒退」。"""
    level = gc.current_equip_level()
    cap = affix_cap_value(level, "会意率", game_config=gc)
    chengyin_cap = affix_cap_value(level, "会意率", chengyin=True,
                                   game_config=gc)
    old = _equip("冠胄", level, [("会意率", float(cap or 0))])
    clamped = {**old, "is_chengyin": True,
               "affix_1": {"name": "会意率", "value": float(chengyin_cap or 0)}}

    assert check_real_development(old, clamped) is None

    already = {**clamped}
    lower = {**already,
             "affix_1": {"name": "会意率", "value": float(chengyin_cap or 0) - 1}}
    assert check_real_development(already, lower) == "培养只能提高词条数值"


# ─── 不能承音的情况 ────────────────────────────────────────

def test_chengyin_checkbox_is_blocked_below_the_season_floor(qtbot, gc):
    """本赛季作废线以下的装备已经不能承音，复选框禁用并说明原因。"""
    floor = gc.current_min_chengyin_level()
    assert floor, "当前赛季没有配置最低承音等级，本用例失去意义"
    below = max(
        (c.level for c in gc.get_level_configs() if c.level < floor),
        default=0)
    assert below, "没有低于作废线的已配置等级"

    dialog = _dialog(qtbot, _equip("冠胄", below, [("会意率", 5.0)]))

    assert dialog._check_chengyin.isEnabled() is False
    assert str(floor) in dialog._check_chengyin.toolTip()


def test_already_chengyin_equipment_checkbox_is_read_only(qtbot, gc):
    dialog = _dialog(qtbot, _equip(
        "冠胄", gc.current_equip_level(), [("会意率", 5.0)], chengyin=True))

    assert dialog._check_chengyin.isChecked() is True
    assert dialog._check_chengyin.isEnabled() is False
    assert "已经承音" in dialog._check_chengyin.toolTip()


def test_rules_reject_chengyin_below_the_season_floor(gc):
    floor = gc.current_min_chengyin_level()
    below = max(
        (c.level for c in gc.get_level_configs() if c.level < floor),
        default=0)
    nxt = min(c.level for c in gc.get_level_configs() if c.level > below)
    old = _equip("冠胄", below, [("会意率", 5.0)])
    new = {**old, "level": nxt, "is_chengyin": True}

    assert check_real_development(old, new) == "本赛季该等级的装备已不能承音"


def test_rules_reject_level_increase_without_chengyin(gc):
    """等级提升是承音的结果，不能只改等级而仍保留未承音状态。"""
    old_level = 110
    new_level = min(
        item.level for item in gc.get_level_configs()
        if item.level > old_level
    )
    old = _equip("环", old_level, [
        ("会意率", 5.0), ("最大外功攻击", 100.0), ("劲", 50.0),
        ("势", 50.0), ("敏", 50.0),
    ])
    new = {**old, "level": new_level}

    assert check_real_development(old, new) == "提升装备等级必须同时承音"
