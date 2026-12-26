"""会意通用规则（huiyi_general）判定测试

覆盖各部位四档条件（junk → normal → excellent → top 档序）、
鸣金属性分部位（武器写 最大无相攻击 / 非武器写 最大鸣金攻击）、
开关 keep_danti / keep_wanjia（条件组 when 语义）、品阶/首词条筛选、规则注册与
调律潜力判定。

判定只遍历「用户勾选的玩法」（``rule_judge._enabled_playstyles``），未配置勾选时
才回退规则声明的全部玩法。本文件的 fixture 因此一律显式勾选：否则规则里新增一个
玩法（例如双枪）就会静默改写这些用例的输入集合与期望值。武器的归属也随勾选改变
——枪在「无名/九剑」下是副武器、在「双枪」下是主武器，两套断言分开写。

会心/治疗规则测试见 test_huixin_judge.py / test_heal_judge.py。
"""

import pytest

from lvjiang.apps.yysls.core.equip_parser.models import Affix, EquipmentData
from lvjiang.apps.yysls_tuning.core.evaluator import (
    Rating,
    get_tuning_judge,
    judge_tuning_worthiness,
)
from tests.case_matrix import case_matrix


def make_equip(equip_type: str, affix_names: list[str],
               quality: str | None = "gold") -> EquipmentData:
    """构造测试装备（affix_names 第 1 条为首词条）"""
    return EquipmentData(
        type=equip_type,
        name="测试装备",
        level=110,
        quality=quality,
        affixes=[Affix(name=n, value=1.0) for n in affix_names],
    )


@pytest.fixture
def judge():
    """非双枪：枪是无名/九剑的副武器。"""
    return get_tuning_judge("huiyi_general",
                            {"playstyles": ["无名", "九剑"]})


@pytest.fixture
def judge_pvp():
    return get_tuning_judge(
        "huiyi_general",
        {"playstyles": ["无名", "九剑"],
         "switches": {"keep_danti": True, "keep_wanjia": True}})


@pytest.fixture
def judge_shuangqiang():
    """只勾双枪：两把枪都是主副武器，剑不在判定范围。"""
    return get_tuning_judge("huiyi_general", {"playstyles": ["双枪"]})


# ─── 各部位四档判定（参数化） ────────────────────────────────

class TestEquipRatings:
    """各部位装备在不同词条组合下的四档评级。"""

    @case_matrix("equip_type,affixes,quality,expected", [
        # ── 剑（主武器，需增伤）──
        ("剑", ["最大外功攻击", "剑武学增伤", "最大外功攻击", "劲", "势"], "gold", Rating.TOP),
        ("剑", ["最大外功攻击", "剑武学增伤", "最大外功攻击", "势", "会意率"], "gold", Rating.EXCELLENT),
        ("剑", ["最大外功攻击", "剑武学增伤", "最大外功攻击", "会意率", "最大无相攻击"], "gold", Rating.EXCELLENT),
        ("剑", ["最大外功攻击", "剑武学增伤", "劲", "势", "会意率"], "gold", Rating.NORMAL),
        ("剑", ["最大外功攻击", "剑武学增伤", "最大外功攻击", "势", "会心率"], "gold", Rating.NORMAL),
        ("剑", ["最大外功攻击", "枪武学增伤", "最大外功攻击", "劲", "势"], "gold", Rating.JUNK),
        ("剑", ["最大外功攻击", "剑武学增伤", "最大外功攻击", "会心率", "精准率"], "gold", Rating.JUNK),
        # ── 枪（无名/九剑下是副武器，不需增伤；双枪场景见下一个用例）──
        ("枪", ["最大外功攻击", "最大外功攻击", "劲", "势", "最大无相攻击"], "gold", Rating.TOP),
        ("枪", ["最大外功攻击", "最大外功攻击", "劲", "劲", "会意率"], "gold", Rating.EXCELLENT),
        ("枪", ["最大外功攻击", "最大外功攻击", "会意率", "最大无相攻击", "最大无相攻击"], "gold", Rating.EXCELLENT),
        ("枪", ["最大外功攻击", "劲", "势", "会意率", "最大无相攻击"], "gold", Rating.NORMAL),
        ("枪", ["最大外功攻击", "最大外功攻击", "劲", "势", "精准率"], "gold", Rating.NORMAL),
        ("枪", ["最大外功攻击", "枪武学增伤", "最大外功攻击", "劲", "势"], "gold", Rating.JUNK),
        # ── 环/佩 ──
        ("环", ["最大外功攻击", "最大外功攻击", "全武学增效", "劲", "势"], "gold", Rating.TOP),
        ("佩", ["最大外功攻击", "最大外功攻击", "全武学增效", "劲", "最大鸣金攻击"], "gold", Rating.EXCELLENT),
        ("环", ["最大外功攻击", "最大外功攻击", "全武学增效", "劲", "劲"], "gold", Rating.EXCELLENT),
        ("环", ["最大外功攻击", "最大外功攻击", "劲", "势", "劲"], "gold", Rating.JUNK),
        # ── 冠胄 ──
        ("冠胄", ["会意率", "最大外功攻击", "劲", "势", "会意率"], "purple", Rating.TOP),
        ("冠胄", ["会意率", "最大外功攻击", "劲", "势", "最大鸣金攻击"], "purple", Rating.EXCELLENT),
        ("冠胄", ["会意率", "会心率", "最大外功攻击", "劲", "势"], "purple", Rating.NORMAL),
        ("冠胄", ["会意率", "会心率", "精准率", "最大外功攻击", "劲"], "purple", Rating.JUNK),
        # ── 胫甲 ──
        ("胫甲", ["劲", "对首领单位增伤", "最大外功攻击", "劲", "势"], "purple", Rating.TOP),
        ("胫甲", ["劲", "最大外功攻击", "最大鸣金攻击", "劲", "势"], "purple", Rating.JUNK),
    ])
    def test_rating(self, judge, equip_type, affixes, quality, expected):
        e = make_equip(equip_type, affixes, quality=quality)
        assert judge.judge(e).rating == expected

    @case_matrix("equip_type,affixes,quality,expected", [
        # 只勾双枪时枪升为主武器，带「枪武学增伤」才可能顶级；
        # 与上一组同一件装备在无名/九剑下判垃圾，正是玩法归属的差异。
        ("枪", ["最大外功攻击", "枪武学增伤", "最大外功攻击", "劲", "势"], "gold", Rating.TOP),
        ("枪", ["最大外功攻击", "枪武学增伤", "最大外功攻击", "势", "会意率"], "gold", Rating.EXCELLENT),
        ("枪", ["最大外功攻击", "枪武学增伤", "劲", "势", "会意率"], "gold", Rating.NORMAL),
        # 双枪的主副都是枪，同一把枪还按副武器装备判定，缺增伤不影响取最优
        ("枪", ["最大外功攻击", "最大外功攻击", "劲", "势", "最大无相攻击"], "gold", Rating.TOP),
        # 剑不在双枪的判定范围
        ("剑", ["最大外功攻击", "剑武学增伤", "最大外功攻击", "劲", "势"], "gold", Rating.JUNK),
        # 非武器部位与玩法无关，只看属攻与词条组合
        ("冠胄", ["会意率", "最大外功攻击", "劲", "势", "会意率"], "purple", Rating.TOP),
    ])
    def test_rating_shuangqiang(
            self, judge_shuangqiang, equip_type, affixes, quality, expected):
        e = make_equip(equip_type, affixes, quality=quality)
        assert judge_shuangqiang.judge(e).rating == expected

    def test_shuangqiang_marks_sword_not_applicable(self, judge_shuangqiang):
        """只勾双枪时剑不是「垃圾」，而是根本不在判定范围。"""
        e = make_equip("剑", ["最大外功攻击", "剑武学增伤", "最大外功攻击", "劲", "势"])
        result = judge_shuangqiang.judge(e)
        assert result.rating == Rating.JUNK
        assert result.not_applicable
        assert any("不在" in s and "判定范围" in s for s in result.reasons)

    def test_junk_missing_damage_reason(self, judge):
        """缺增伤时 reason 包含 '增伤'"""
        e = make_equip("剑", ["最大外功攻击", "最大外功攻击", "劲", "势", "会意率"])
        r = judge.judge(e)
        assert r.rating == Rating.JUNK
        assert any("增伤" in s for s in r.reasons)


# ─── 开关 keep_danti / keep_wanjia ────

class TestKeepDanti:
    """keep_danti 控制冠胄部位单体类奇术增伤的垃圾/顶级判定"""

    @pytest.fixture
    def judge_no_danti(self):
        """仅启用无名玩法（无绑定开关），keep_danti 全局关闭"""
        return get_tuning_judge("huiyi_general",
                                {"playstyles": ["无名"]})

    def test_helm_danti_off_junk(self, judge_no_danti):
        # 未开启：单体奇术增伤 ≥ 1 → 垃圾（when off 组命中）
        e = make_equip("冠胄", ["会意率", "单体类奇术增伤", "最大外功攻击", "劲", "势"],
                       quality="purple")
        assert judge_no_danti.judge(e).rating == Rating.JUNK

    def test_helm_danti_on_top(self, judge_pvp):
        # 开启：垃圾组失效，单体奇术入池参与顶级条件 → 顶级
        e = make_equip("冠胄", ["会意率", "单体类奇术增伤", "最大外功攻击", "劲", "势"],
                       quality="purple")
        assert judge_pvp.judge(e).rating == Rating.TOP

    def test_helm_danti_bound_by_playstyle(self):
        """九剑在本规则里绑定了 keep_danti，全局开关关着也按开着判。

        绑定写在规则的 playstyle_switches 里——决定权在调律规则，不在玩法定义。
        依据是毕业表：鸣金·影（九剑）的 single_qs_bonus 不为零，标准构筑本来
        就带单体奇术增，不绑等于按一个到不了的目标判垃圾。

        同组的无名没绑定，仍按原判定（见 test_helm_danti_off_junk）。
        """
        judge = get_tuning_judge("huiyi_general",
                                  {"playstyles": ["九剑"]})
        e = make_equip("冠胄", ["会意率", "单体类奇术增伤", "最大外功攻击", "劲", "势"],
                       quality="purple")
        assert judge.judge(e).rating == Rating.TOP


class TestKeepWanjia:
    """keep_wanjia 控制胫甲部位对玩家增效的垃圾/顶级判定"""

    def test_leg_wanjia_off_junk(self, judge):
        # 未开启：缺对首领增 + 出现对玩家增 → 垃圾（when off 组命中）
        e = make_equip("胫甲", ["劲", "对玩家单位增效", "最大外功攻击", "劲", "势"],
                       quality="purple")
        assert judge.judge(e).rating == Rating.JUNK

    def test_leg_wanjia_on_top(self, judge_pvp):
        # 开启：off 垃圾组失效，对玩家增视作有效增伤 → 顶级
        e = make_equip("胫甲", ["劲", "对玩家单位增效", "最大外功攻击", "劲", "势"],
                       quality="purple")
        assert judge_pvp.judge(e).rating == Rating.TOP

    def test_leg_wanjia_on_both_missing_junk(self, judge_pvp):
        # 开启：对首领增/对玩家增 两者皆缺 → 垃圾（when on 组命中）
        e = make_equip("胫甲", ["劲", "最大外功攻击", "最大鸣金攻击", "劲", "势"],
                       quality="purple")
        assert judge_pvp.judge(e).rating == Rating.JUNK


# ─── 品阶与首词条筛选 ──────────────────────────────────────

class TestFilters:

    def test_purple_armor_ok(self, judge):
        e = make_equip("冠胄", ["会意率", "最大外功攻击", "劲", "势", "会意率"],
                       quality="purple")
        assert not judge.judge(e).skipped


# ─── 规则注册 ──────────────────────────────────────────────


# ─── 调律潜力（judge_tuning_worthiness 汇总） ──────────────

class TestWorthiness:
    def test_top_equipment_worth(self):
        e = make_equip("环", ["最大外功攻击", "全武学增效", "劲", "势"])
        worth, logs = judge_tuning_worthiness(
            e, rule_keys=["huiyi_general"])
        assert worth
        assert logs

    def test_junk_equipment_not_worth(self):
        # 双废词条不可救 → 不值得
        e = make_equip("环", ["最大外功攻击", "最大裂石攻击", "最大牵丝攻击", "会心率", "精准率"])
        worth, _ = judge_tuning_worthiness(
            e, rule_keys=["huiyi_general"])
        assert not worth

    def test_not_applicable_not_veto(self):
        # 扇 不在会意判定范围 → 无有效结论 → 不值得
        e = make_equip("扇", ["最大外功攻击", "劲", "势"])
        worth, logs = judge_tuning_worthiness(
            e, rule_keys=["huiyi_general"])
        assert not worth
        assert any("不适用" in s for s in logs)


# ─── 潜力模拟：转律词条域 / 可转律开关 / 转律标注 ──────────

class TestTransmuteSimulation:
    @staticmethod
    def _full_crown() -> EquipmentData:
        return make_equip("冠胄", [
            "会意率", "会意率", "最大外功攻击", "最小外功攻击",
            "最大鸣金攻击",
        ])

    def test_full_level_105_first_transfer_reaches_excellent(self, judge):
        """雁南飞冠#0104：无已转律槽时，完整模拟应把唯一垃圾词条转出。"""
        equip = self._full_crown()
        equip.level = 105

        result = judge.check_tuning_worthiness(equip)

        assert result.rating == Rating.EXCELLENT
        assert "最小外功攻击 转律为 势" in "；".join(result.reasons)

    def test_full_level_105_retransfer_uses_fixed_transferred_slot(self, judge):
        """105 级非承音装备只允许在已有转律槽上再次转律。"""
        equip = self._full_crown()
        equip.level = 105
        equip.affixes[3].is_transferred = True

        result = judge.check_tuning_worthiness(equip)

        assert result.rating == Rating.EXCELLENT
        assert "最小外功攻击 再次转律为 势" in "；".join(result.reasons)

    @case_matrix("name", ["流星云珑", "吴钩霜甲"])
    def test_native_level_110_chengyin_can_retransfer(self, judge, name):
        """原生 110 级装备承音后仍可在固定槽上无限转律。"""
        equip = self._full_crown()
        equip.name = name
        equip.level = 110
        equip.original_level = 110
        equip.is_chengyin = True
        equip.affixes[3].is_transferred = True

        result = judge.check_tuning_worthiness(equip)

        assert result.rating == Rating.EXCELLENT
        assert "最小外功攻击 再次转律为 势" in "；".join(result.reasons)

    @case_matrix("allow_retransfer,allow_after", [
        (False, True),
        (True, False),
    ])
    def test_chengyin_retransfer_requires_both_original_level_flags(
            self, judge, monkeypatch, allow_retransfer, allow_after):
        """承音后转律是附加许可，不能替代原始等级的“无限转律”。"""
        from lvjiang.apps.yysls.core.config import get_game_config

        original_cfg = get_game_config().level_config_for(110)
        assert original_cfg is not None
        monkeypatch.setattr(
            original_cfg, "allow_retransfer", allow_retransfer)
        monkeypatch.setattr(
            original_cfg, "allow_retransfer_after_chengyin", allow_after)
        equip = self._full_crown()
        equip.name = "吴钩霜甲"
        equip.level = 110
        equip.original_level = 110
        equip.is_chengyin = True
        equip.affixes[3].is_transferred = True

        result = judge.check_tuning_worthiness(equip)

        assert result.rating == Rating.JUNK
        assert "再次转律为" not in "；".join(result.reasons)

    def test_native_level_110_chengyin_without_transfer_uses_slots_2_to_5(
            self, judge):
        """承音不妨碍尚未转律的原生 110 装备执行首次转律模拟。"""
        equip = self._full_crown()
        equip.name = "吴钩霜甲"
        equip.level = 110
        equip.original_level = 110
        equip.is_chengyin = True

        result = judge.check_tuning_worthiness(equip)

        assert result.rating == Rating.EXCELLENT
        assert "最小外功攻击 转律为 势" in "；".join(result.reasons)

    def test_chengyin_retransfer_infers_native_level_from_name(self, judge):
        """original_level 未记录但名称等阶可识别（吴钩霜甲=110）：与解析器
        同源的名称识别兜底，允许再次转律。"""
        equip = self._full_crown()
        equip.name = "吴钩霜甲"
        equip.level = 110
        equip.original_level = 0
        equip.is_chengyin = True
        equip.affixes[3].is_transferred = True

        result = judge.check_tuning_worthiness(equip)

        assert result.rating == Rating.EXCELLENT
        assert "最小外功攻击 再次转律为 势" in "；".join(result.reasons)

    def test_chengyin_retransfer_requires_known_native_level(self, judge):
        """当前等级为 110 不能代替名称等阶识别出的原始等级。"""
        equip = self._full_crown()
        equip.name = "未知装备"
        equip.level = 110
        equip.original_level = 0
        equip.is_chengyin = True
        equip.affixes[3].is_transferred = True

        result = judge.check_tuning_worthiness(equip)

        assert result.rating == Rating.JUNK
        assert "再次转律为" not in "；".join(result.reasons)

    @case_matrix("level,is_chengyin", [
        (100, False),
        (105, True),
    ])
    def test_existing_transfer_cannot_move_when_retransfer_is_illegal(
            self, judge, level, is_chengyin):
        """等级不支持或装备已承音时，不得虚构再次转律结果。"""
        equip = self._full_crown()
        equip.level = level
        equip.is_chengyin = is_chengyin
        equip.affixes[3].is_transferred = True

        result = judge.check_tuning_worthiness(equip)

        assert result.rating == Rating.JUNK
        assert "再次转律为" not in "；".join(result.reasons)

    def test_retransfer_does_not_move_to_a_different_junk_slot(self, judge):
        """已有转律槽是好词条时，不能改去转另一个垃圾槽。"""
        equip = self._full_crown()
        equip.level = 105
        equip.affixes[1].is_transferred = True

        result = judge.check_tuning_worthiness(equip)

        assert result.rating == Rating.JUNK
        assert "最小外功攻击 转律为" not in "；".join(result.reasons)

    def test_out_of_library_affix_not_obtainable(self, judge):
        # 对首领单位增伤 不在转律词条库 → 转律补不出，垃圾封顶不可解除
        e = make_equip("腕甲",
                       ["劲", "最大外功攻击", "对玩家单位增效", "劲", "势"])
        res = judge.check_tuning_worthiness(e)
        text = "；".join(res.reasons)
        assert res.rating == Rating.JUNK
        assert "对首领单位增伤" in text
        assert "转律为" not in text

    def test_reason_tagged_with_transmute(self, judge):
        # 转律变体胜出：标注「{转出} 转律为 {转入}」
        e = make_equip("剑", ["最大外功攻击", "最大外功攻击", "最小外功攻击"])
        res = judge.check_tuning_worthiness(e)
        assert res.rating == Rating.TOP
        assert "最小外功攻击 转律为" in "；".join(res.reasons)


    def test_can_transmute_off(self):
        # 可转律关闭：放弃转律模拟，仅按空槽评估
        judge = get_tuning_judge("huiyi_general", {"can_transmute": False})
        e = make_equip("剑", ["最大外功攻击", "最大外功攻击", "最小外功攻击"])
        res = judge.check_tuning_worthiness(e)
        assert res.rating == Rating.JUNK
        assert "垃圾词条" in "；".join(res.reasons)


# ─── 填充式潜力：价值序填空槽 + 部位过滤 + 缺增伤占槽 ──────

class TestFillSimulation:
    def test_qiang_free_slots_fill_huixin_top(self, judge):
        # 副武器枪回归：空槽按价值序填 势/会意率 → 顶级双条件
        # contains_all[劲,势,最大外功攻击] + count_min[会意率,最大无相]≥1 命中
        e = make_equip("枪", ["最大外功攻击", "劲"])
        res = judge.check_tuning_worthiness(e)
        assert res.rating == Rating.TOP

    def test_fill_part_filter_quan_wuxue(self, judge):
        # 环空槽可填 全武学增效（环/佩专属，武器专属的最大无相被过滤）
        # → 逃离环垃圾条件并命中顶级
        e = make_equip("环", ["最大外功攻击"])
        res = judge.check_tuning_worthiness(e)
        assert res.rating == Rating.TOP
        assert "全武学增效" in "；".join(res.reasons)

    def test_weapon_free_slot_fills_damage_top(self, judge):
        # 主武器剑缺增伤：第一个空槽补 剑武学增伤 → 顶级
        e = make_equip("剑", ["最大外功攻击", "最大外功攻击", "劲", "势"])
        res = judge.check_tuning_worthiness(e)
        assert res.rating == Rating.TOP
        assert "剑武学增伤" in "；".join(res.reasons)

    def test_weapon_full_missing_damage_junk(self, judge):
        # 词条已满且缺增伤：无空槽补增伤 → 垃圾
        e = make_equip("剑",
                       ["最大外功攻击", "最大外功攻击", "劲", "势", "会意率"])
        res = judge.check_tuning_worthiness(e)
        assert res.rating == Rating.JUNK
        assert any("增伤" in s for s in res.reasons)

    def test_transmute_gain_skips_existing(self, judge):
        # 转出池外 最小外功攻击、转入跳过已存在（势）取次高 劲 → 顶级
        e = make_equip("剑", ["最大外功攻击", "势", "最小外功攻击"])
        res = judge.check_tuning_worthiness(e)
        assert res.rating == Rating.TOP
        assert "最小外功攻击 转律为 劲" in "；".join(res.reasons)


# ─── 部位级默认判定兜底 ────────────────────────────

class TestPatternDefaultRating:
    @staticmethod
    def _make_judge(pattern_default: str | None):
        from typing import Any

        from lvjiang.apps.yysls_tuning.core.evaluator.rule_judge import (
            GenericTuningJudge,
        )
        from lvjiang.apps.yysls_tuning.core.tuning_rules import parse_tuning_rule
        data: dict[str, Any] = {
            "key": "t1",
            "name": "测试规则",
            "playstyles": {"测试": {
                "main": {"weapon": "剑", "damage": "剑武学增伤"},
                "sub": {"weapon": "枪", "damage": None},
                "attr": "通用"}},
            "affix_pool": ["最大外功攻击", "劲"],
            "patterns": {"环": {
                "first": ["最大外功攻击"],
                # 带 劲 时垃圾/顶级均不命中 → 落入默认判定
                "junk_conditions": [
                    {"count_max": {"symbols": ["劲"], "max": 0}}],
                "top_conditions": [
                    [{"contains_all": ["劲"]},
                     {"count_max": {"symbols": ["最大外功攻击"],
                                    "max": 0}}],
                ],
            }},
        }
        if pattern_default:
            data["patterns"]["环"]["default_rating"] = pattern_default
        return GenericTuningJudge(parse_tuning_rule(data))

    def test_follow_rule_level_default(self):
        # 部位未设置 → 跟随规则级默认（excellent）
        e = make_equip("环", ["最大外功攻击", "劲", "最大外功攻击",
                             "劲", "劲"])
        res = self._make_judge(None).judge(e)
        assert res.rating == Rating.EXCELLENT

    def test_pattern_level_overrides(self):
        # 部位级 default_rating=junk 覆盖规则级
        e = make_equip("环", ["最大外功攻击", "劲", "最大外功攻击",
                             "劲", "劲"])
        res = self._make_judge("junk").judge(e)
        assert res.rating == Rating.JUNK


# ─── 通用判定（规则级四档条件，对所有部位生效） ────

class TestCommonConditionsJudge:
    @staticmethod
    def _make_judge(common: dict | None, config: dict | None = None):
        from lvjiang.apps.yysls_tuning.core.evaluator.rule_judge import (
            GenericTuningJudge,
        )
        from lvjiang.apps.yysls_tuning.core.tuning_rules import parse_tuning_rule
        data = {
            "key": "t1",
            "name": "测试规则",
            "playstyles": {"测试": {
                "main": {"weapon": "剑", "damage": "剑武学增伤"},
                "sub": {"weapon": "枪", "damage": None},
                "attr": "通用"}},
            "affix_pool": ["最大外功攻击", "劲", "势"],
            "patterns": {"环": {
                "first": ["最大外功攻击"],
                "top_conditions": [{"contains_all": ["劲"]}],
            }},
        }
        if common:
            data["common_conditions"] = common
        return GenericTuningJudge(parse_tuning_rule(data), config)

    def test_common_junk_applies_to_part(self):
        # 部位未定义垃圾档：通用判定的垃圾条件仍逐档并入生效
        judge = self._make_judge(
            {"junk_conditions": [{"contains_all": ["势"]}]})
        e = make_equip("环", ["最大外功攻击", "势", "劲"])
        res = judge.judge(e)
        assert res.rating == Rating.JUNK
        assert "命中垃圾条件" in "；".join(res.reasons)
        # 未触发通用条件时照常走部位条件（命中顶级）
        e2 = make_equip("环", ["最大外功攻击", "劲"])
        assert judge.judge(e2).rating == Rating.TOP

    def test_without_common_part_tier_only(self):
        # 无通用判定：同装备仅按部位条件判定
        judge = self._make_judge(None)
        e = make_equip("环", ["最大外功攻击", "势", "劲"])
        assert judge.judge(e).rating == Rating.TOP

    def test_common_group_respects_when(self):
        # 通用条件组同样支持开关前提 when
        common = {"junk_conditions": [
            {"when": {"keep_pvp": True},
             "all": [{"contains_all": ["势"]}]}]}
        e = make_equip("环", ["最大外功攻击", "势", "劲"])
        # 开关关闭（缺省 False）：条件组不参与 → 顶级
        assert self._make_judge(common).judge(e).rating == Rating.TOP
        # 开关打开：通用垃圾条件生效
        judge_on = self._make_judge(
            common, {"switches": {"keep_pvp": True}})
        assert judge_on.judge(e).rating == Rating.JUNK

    def test_common_in_potential_eval(self):
        # 调律潜力判定同样并入通用条件（填充后复用完整定级）
        judge = self._make_judge(
            {"junk_conditions": [{"contains_all": ["势"]}]},
            {"can_transmute": False})
        e = make_equip("环", ["最大外功攻击", "势", "劲", "劲", "劲"])
        assert judge.check_tuning_worthiness(e).rating == Rating.JUNK


# ─── 玩法绑定开关 ──────────────────────────────────────

class TestPlaystyleBoundSwitch:
    """玩法绑定开关：判定时等价于激活该开关（覆盖全局状态）"""

    @staticmethod
    def _make_judge(playstyle_switch: str | None = None,
                    common: dict | None = None,
                    config: dict | None = None):
        from lvjiang.apps.yysls_tuning.core.evaluator.rule_judge import (
            GenericTuningJudge,
        )
        from lvjiang.apps.yysls_tuning.core.tuning_rules import parse_tuning_rule
        ps_data = {
            "main": {"weapon": "剑", "damage": "剑武学增伤"},
            "sub": {"weapon": "枪", "damage": None},
            "attr": "通用",
        }
        if playstyle_switch:
            ps_data["switch"] = playstyle_switch
        data = {
            "key": "t1",
            "name": "测试规则",
            "playstyles": {"测试": ps_data},
            "affix_pool": ["最大外功攻击", "劲", "势"],
            "patterns": {
                "主武器": {
                    "first": ["最大外功攻击"],
                    "top_conditions": [{"contains_all": ["劲"]}],
                },
                "环": {
                    "first": ["最大外功攻击"],
                    "top_conditions": [{"contains_all": ["劲"]}],
                },
            },
        }
        if common:
            data["common_conditions"] = common
        return GenericTuningJudge(parse_tuning_rule(data), config)

    def test_bound_switch_activates_condition_on_weapon(self):
        """玩法绑定开关后，武器判定时条件组 when 引用该开关视为 true"""
        # 垃圾条件组要求 keep_pvp=True，全局未开启
        common = {"junk_conditions": [
            {"when": {"keep_pvp": True},
             "all": [{"contains_all": ["势"]}]}]}
        judge = self._make_judge(playstyle_switch="keep_pvp", common=common)
        # 武器判定：玩法绑定开关激活 → 垃圾条件命中
        e = make_equip("剑", ["最大外功攻击", "剑武学增伤", "势", "劲", "劲"])
        assert judge.judge(e).rating == Rating.JUNK

    def test_no_bound_switch_follows_global(self):
        """无绑定开关的玩法跟随全局状态"""
        common = {"junk_conditions": [
            {"when": {"keep_pvp": True},
             "all": [{"contains_all": ["势"]}]}]}
        # 无绑定开关，全局也未开启 → 条件组不生效
        judge = self._make_judge(playstyle_switch=None, common=common)
        e = make_equip("剑", ["最大外功攻击", "剑武学增伤", "势", "劲", "劲"])
        assert judge.judge(e).rating == Rating.TOP

    def test_non_weapon_respects_bound_switch(self):
        """非武器部位同样携带玩法绑定开关"""
        common = {"junk_conditions": [
            {"when": {"keep_pvp": True},
             "all": [{"contains_all": ["势"]}]}]}
        judge = self._make_judge(playstyle_switch="keep_pvp", common=common)
        # 非武器部位：玩法绑定开关生效 → 垃圾条件命中
        e = make_equip("环", ["最大外功攻击", "势", "劲"])
        assert judge.judge(e).rating == Rating.JUNK

    def test_non_weapon_best_playstyle_wins(self):
        """多个玩法展开同一非武器部位时，取最优评级"""
        from lvjiang.apps.yysls_tuning.core.evaluator.rule_judge import (
            GenericTuningJudge,
        )
        from lvjiang.apps.yysls_tuning.core.tuning_rules import parse_tuning_rule
        data = {
            "key": "t1",
            "name": "测试规则",
            "playstyles": {
                "无开关": {
                    "main": {"weapon": "剑", "damage": "剑武学增伤"},
                    "sub": {"weapon": "枪", "damage": None},
                    "attr": "通用",
                },
                "有开关": {
                    "main": {"weapon": "剑", "damage": "剑武学增伤"},
                    "sub": {"weapon": "枪", "damage": None},
                    "attr": "通用",
                    "switch": "keep_pvp",
                },
            },
            "affix_pool": ["最大外功攻击", "劲", "势"],
            "patterns": {"环": {
                "first": ["最大外功攻击"],
                "junk_conditions": [
                    {"when": {"keep_pvp": True},
                     "all": [{"contains_all": ["势"]}]}],
                "top_conditions": [{"contains_all": ["劲"]}],
            }},
        }
        judge = GenericTuningJudge(parse_tuning_rule(data))
        # 有开关玩法会触发垃圾条件，但无开关玩法不会 → 取最优（顶级）
        e = make_equip("环", ["最大外功攻击", "势", "劲"])
        assert judge.judge(e).rating == Rating.TOP
