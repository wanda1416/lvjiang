"""DingyinParser（定音词条解析器）测试

- 候选池 = 外功增益/属攻增益 + 指定技能增效（十大流派 × 5）全量
  （词条名全局唯一，匹配不依赖装备部位）
- EquipmentParser 委托整链（dingyin 字段解析 + 无法解析 warning）
"""

import pytest

from lvjiang.apps.yysls.core.config import get_game_config
from lvjiang.apps.yysls.core.equip_parser.dingyin_parser import (
    DINGYIN_NORMAL,
    DINGYIN_SLOT_NOTICE,
    DINGYIN_ZHIGE,
    ZHIGE_DINGYIN_NAME,
    DingyinParser,
    stored_dingyin_type,
)
from lvjiang.apps.yysls.core.equip_parser.parser import EquipmentParser
from lvjiang.core.ocr.cleaner import OCRCleaner
from tests.case_matrix import case_matrix


@pytest.fixture(scope="module")
def dp():
    return DingyinParser()


@pytest.fixture(scope="module")
def parser():
    return EquipmentParser()


@pytest.fixture(autouse=True)
def reset_cleaner():
    """每个测试前重置单例，确保加载最新配置"""
    OCRCleaner.reset_instance()


def clean(text: str) -> str:
    """模拟 OCR 引擎清洗"""
    return OCRCleaner().clean(text, "equip")


# ─── 候选词条池 ────────────────────────────────────────────

class TestCleaningGroup:
    """equip 清洗组与定音词条的契约。

    游戏展示的定音名带间隔号（「悬身断水·浓醺技能增伤」），配置里的词条名不带。
    清洗组按规则删掉间隔号后可直接前缀匹配；即便某次 OCR 把分隔符读成别的
    符号（``.`` / ``•``）或干脆没读出来，``_hanzi_only`` 也还有一层兜底。
    """

    def test_separator_is_removed_before_matching(self):
        assert clean("悬身断水·浓醺技能增伤 +8.0%") == "悬身断水浓醺技能增伤 +8.0%"

    def test_dingyin_still_matches_with_separator(self, dp):
        text = clean("悬身断水·浓醺技能增伤 +8.0%")
        assert DingyinParser._match_name(text, dp._candidates()) == (
            "悬身断水浓醺技能增伤")

    def test_matches_when_ocr_reads_separator_as_dot(self, dp):
        """间隔号被 OCR 读成 ``.`` 时清洗组不动它，靠匹配层去标点兜住。"""
        text = clean("悬身断水.浓醺技能增伤 +8.0%")
        assert "·" not in text
        assert DingyinParser._match_name(text, dp._candidates()) == (
            "悬身断水浓醺技能增伤")

    def test_every_dingyin_name_matches_with_separator_anywhere(self, dp):
        """每个词条名在每个字符间隙插入间隔号后都必须命中。"""
        candidates = dp._candidates()
        names = get_game_config().get_dingyin_affix_names()
        assert names
        for name in names:
            for index in range(1, len(name)):
                text = clean(f"{name[:index]}·{name[index:]} +8.0%")
                assert DingyinParser._match_name(text, candidates) == name, text


class TestCandidates:
    def test_full_pool(self, dp):
        """候选池 = 三类定音词条的全部别名，期望集从配置派生。

        不钉条数：新增流派会带来新的「指定技能增效」词条。
        """
        gc = get_game_config()
        expected = {
            name
            for category in ("外功增益", "属攻增益", "指定技能增效")
            for name in gc.get_aliases_for_category(category)
        }
        assert expected, "定音词条配置为空，下面的断言会恒真"
        names = set(dp._candidates())
        assert names == expected
        assert {"外功穿透", "外功抗性", "无相穿透"} <= names
        assert "无名剑法武学技增伤" in names
        assert "千机索天重击增伤" in names

    def test_full_pool_survives_translation(self, dp, monkeypatch):
        """_DINGYIN_CATEGORIES 查的是 attributes.yaml 里的分类 key（裸中文
        游戏配置数据），不能过 tr()——一旦被翻译，候选池会在英文界面下
        整个查不到任何别名，定音解析全灭。"""
        before = set(dp._candidates())
        import lvjiang.i18n as i18n
        monkeypatch.setattr(i18n, "_current_language", "en_US")
        monkeypatch.setattr(i18n, "_translations", {
            "外功增益": "EXT_BONUS", "属攻增益": "ELEM_BONUS",
            "指定技能增效": "SKILL_BONUS",
        })
        assert set(dp._candidates()) == before


# ─── 解析 ─────────────────────────────────────────────────

class TestParse:
    @case_matrix("text,name,value", [
        ("外功穿透 +14.2%", "外功穿透", 14.2),
        ("外功抗性+9.6%", "外功抗性", 9.6),
        ("无相穿透 12.8", "无相穿透", 12.8),
        ("无名剑法武学技增伤 +8.0%", "无名剑法武学技增伤", 8.0),
        ("积矩九剑流血增伤+6.4%", "积矩九剑流血增伤", 6.4),
        ("明川药典治疗技增疗 7.2%", "明川药典治疗技增疗", 7.2),
    ])
    def test_both_sides(self, dp, text, name, value):
        assert dp.parse(text) == {"name": name, "value": value}

    def test_prefix_noise_substring_match(self, dp):
        # OCR 前缀噪声 → 子串匹配兜底（由 OCR 引擎清洗）
        result = dp.parse(clean("荐外功穿透 +14.2%"))
        assert result == {"name": "外功穿透", "value": 14.2}

    def test_cleaner_and_dot_normalized(self, dp):
        # 真实脏数据：含噪声字符"荐" + 游戏内 武学·技能 间隔号（由 OCR 引擎清洗）
        result = dp.parse(clean("明川药典·治疗技增疗荐7.5%"))
        assert result == {"name": "明川药典治疗技增疗", "value": 7.5}

    def test_empty_and_garbage(self, dp):
        assert dp.parse("") is None
        assert dp.parse("纯噪声文本") is None

    def test_name_without_value(self, dp):
        assert dp.parse("外功穿透") is None
        assert dp.matches_normal_name("外功穿透") is True

    def test_zhige_text_does_not_match_normal_name(self, dp):
        assert dp.matches_normal_name("止戈特殊效果 +12") is False


# ─── EquipmentParser 委托整链 ──────────────────────────────

class TestParserDelegation:
    # 满词条测试数据（5 条词条才可能有定音）
    _FULL_AFFIXES = {
        "affix_gong": "最大外功攻击 +121.4",
        "affix_shang": "劲 +50.0",
        "affix_jue": "敏 +40.0",
        "affix_zhi": "气血最大值 +500",
        "affix_yu": "外功防御 +30.0",
    }

    def test_weapon_dingyin_parsed(self, parser):
        equip = parser.parse({
            "equip_type": "踏雪含光 | 武器·剑",
            "equip_level": "承音 | 110阶",
            "base_attr": "外功攻击 100~232",
            **self._FULL_AFFIXES,
            "dingyin": "外功穿透 +14.2%",
        })
        assert equip.dingyin == {"name": "外功穿透", "value": 14.2, "cap_pct": 84.5}
        assert equip.to_dict()["dingyin"] == {"name": "外功穿透", "value": 14.2, "cap_pct": 84.5}


    def test_no_dingyin_field(self, parser):
        equip = parser.parse({
            "equip_type": "踏雪含光 | 武器·剑",
            "equip_level": "110阶",
            "base_attr": "外功攻击 100~232",
            "affix_gong": "最大外功攻击 +121.4",
        })
        assert equip.dingyin == {}
        assert equip.to_dict()["dingyin"] is None

    def test_unparsable_dingyin_lands_in_the_zhige_slot(self, parser):
        """词库解释不了的文本进止戈槽，绝不能占用普通定音槽。

        一次扫描只读得到一种定音，写错槽会让仓储的合并把另一种定音当成
        「本次没带」而搬回来，两边都错。
        """
        equip = parser.parse({
            "equip_type": "踏雪含光 | 武器·剑",
            "equip_level": "110阶",
            "base_attr": "外功攻击 100~232",
            **self._FULL_AFFIXES,
            "dingyin": "乱码噪声",
        })
        assert equip.dingyin == {}
        assert equip.dingyin_zhige == {"name": ZHIGE_DINGYIN_NAME}
        assert equip.dingyin_type == DINGYIN_ZHIGE
        assert not any("定音词条无法解析" in w for w in equip.warnings)

    def test_normal_name_with_bad_value_is_recorded_as_zero(self, parser):
        """名称认得出、数值没读出来：按 0 记进普通定音槽。

        0 在卡片上一眼就不对，比静默留着上一次的数值更容易被发现；重扫一次
        即可恢复。归到止戈是错的——名称明明认得出来。
        """
        equip = parser.parse({
            "equip_type": "踏雪含光 | 武器·剑",
            "equip_level": "承音 | 110阶",
            "base_attr": "外功攻击 100~232",
            **self._FULL_AFFIXES,
            "dingyin": "外功穿透",
        })
        assert equip.dingyin_zhige == {}
        assert equip.dingyin_type == DINGYIN_NORMAL
        assert equip.dingyin["name"] == "外功穿透"
        assert equip.dingyin["value"] == 0.0
        assert any("已按 0 记录" in w for w in equip.warnings)
        # 说明挂在它解释的那一槽里，合并时跟着槽一起搬，不会丢也不会串。
        assert "已按 0 记录" in equip.dingyin[DINGYIN_SLOT_NOTICE]

    def test_affixes_less_than_5_skips_dingyin(self, parser):
        """词条不满 5 个时不可能有定音，读到什么都是脏数据，整段跳过。

        此时连 dingyin_type 都不能写——写了会被仓储当成一次有效的展示状态
        更新，把背包里原本正确的定音种类改掉。
        """
        equip = parser.parse({
            "equip_type": "踏雪含光 | 武器·剑",
            "equip_level": "110阶",
            "base_attr": "外功攻击 100~232",
            "affix_gong": "最大外功攻击 +121.4",
            "affix_shang": "劲 +50.0",
            # 只有 2 条词条，不满 5 条
            "dingyin": "外功穿透 +14.2%",
        })
        assert equip.dingyin == {}  # 不应解析定音
        assert equip.dingyin_zhige == {}
        assert equip.dingyin_type == ""
        assert len(equip.affixes) == 2


class TestOcrMissingChar:
    """复杂字被 OCR 整个吃掉时，长词条仍要能认出来。

    「悬身断水·浓醺技能增伤」在游戏艺术字下常被读成「悬身断水浓技能增伤」：
    前缀与子串匹配都要求词条名完整出现，必然落空，最终被当成止戈定音，
    这件装备的定音收益从毕业率里彻底消失，而用户只看到一个正常的
    <止戈定音>。定音词条是封闭词库，长词条允许一个字以内的偏差。
    """

    def test_missing_complex_char_still_matches(self, dp):
        assert dp.parse("悬身断水浓技能增伤  9.8%") == {
            "name": "悬身断水浓醺技能增伤", "value": 9.8}

    def test_game_text_with_dot_matches_config_name(self, dp):
        """游戏内文本带间隔号、配置词条名不带：去标点后仍要命中。"""
        assert dp.parse("悬身断水·浓醺技能增伤 +9.8%") == {
            "name": "悬身断水浓醺技能增伤", "value": 9.8}

    def test_value_read_from_whole_text_when_name_absent(self, dp):
        """模糊命中时词条名不在原文里，数值仍要取得到（不能 IndexError）。"""
        assert dp.parse("悬身断水浓技能增伤9.8%")["value"] == 9.8

    def test_short_names_are_not_fuzzy_matched(self, dp):
        """短词条彼此太像（外功穿透/外功抗性），放宽会吞掉止戈定音与乱码。"""
        assert dp.parse("外功穿诱 +14.2%") is None

    def test_garbage_never_fuzzy_matched(self, dp):
        assert dp.parse("纯噪声文本") is None
        assert dp.parse("止戈特殊效果 +12") is None


class TestFuzzyCorrectionNotice:
    """模糊纠正必须留痕：一次错误推断会静默影响毕业率。"""

    def test_correction_warns_and_lands_in_normal_slot(self, parser):
        equip = parser.parse({
            "equip_type": "踏雪含光 | 武器·剑",
            "equip_level": "承音 | 110阶",
            "base_attr": "外功攻击 100~232",
            "affix_gong": "最大外功攻击 +121.4",
            "affix_shang": "劲 +50.0",
            "affix_jue": "敏 +40.0",
            "affix_zhi": "气血最大值 +500",
            "affix_yu": "外功防御 +30.0",
            "dingyin": "悬身断水浓技能增伤 9.8%",
        })
        assert equip.dingyin["name"] == "悬身断水浓醺技能增伤"
        assert equip.dingyin["value"] == 9.8
        assert equip.dingyin_type == DINGYIN_NORMAL
        assert any("纠正" in w for w in equip.warnings)
        assert "纠正" in equip.dingyin[DINGYIN_SLOT_NOTICE]


class TestStoredDingyinType:
    def test_missing_type_is_always_normal(self):
        assert stored_dingyin_type({}) == DINGYIN_NORMAL

    def test_explicit_zhige_type_is_used(self):
        assert stored_dingyin_type(
            {"dingyin_type": DINGYIN_ZHIGE}) == DINGYIN_ZHIGE


class TestMisreadVsZhige:
    """区分「OCR 误读」与「可预计的止戈定音」

    两者形态上无法区分——都带数值、名称都不在词库里。误读的特征是与真实
    定音名共享长前缀。分不开的话，定音名错一个字就会被静默当成止戈定音，
    该装备的定音收益从毕业率里彻底消失，而用户只看到一个正常的
    <止戈定音>，无从察觉需要校正。
    """

    def test_misread_detected_by_shared_prefix(self, dp):
        assert dp.suspected_misread("外功穿诱 +14.2%") == "外功穿透"

    def test_genuine_zhige_not_flagged(self, dp):
        assert dp.suspected_misread("止戈特殊效果 +12") is None


class TestMisreadLogLevel:
    """疑似误读必须在解析器层面就 warning。

    debug 级别在默认配置下不出现在运行日志里，等于没有提示：用户只看到定音被
    记成 <止戈定音>，不知道是 OCR 读错了、需要核对。真正的止戈定音仍保持
    debug——两者都升级会把日志淹掉。
    """

    @staticmethod
    def _warnings(dp, text: str) -> list[str]:
        from loguru import logger as loguru_logger

        records: list[str] = []
        sink = loguru_logger.add(
            lambda message: records.append(message.record["message"]),
            level="WARNING",
            filter=lambda record: record["name"].endswith("dingyin_parser"),
        )
        try:
            dp.parse(text)
        finally:
            loguru_logger.remove(sink)
        return records

    def test_misread_logs_warning_immediately(self, dp):
        messages = self._warnings(dp, "外功穿诱 +14.2%")
        assert any("疑似误读" in m and "外功穿透" in m for m in messages)

    def test_genuine_zhige_does_not_warn(self, dp):
        assert self._warnings(dp, "止戈特殊效果 +12") == []
        assert self._warnings(dp, "乱码噪声 x") == []


class TestMisreadReachesWarnings:
    _AFFIXES = {
        "affix_gong": "最大外功攻击 +121.4",
        "affix_shang": "会心率 +7%",
        "affix_jue": "劲 +72.2",
        "affix_zhi": "势 +60",
        "affix_yu": "会意率 +6",
    }

    def _parse(self, parser, dingyin: str):
        return parser.parse({
            "equip_type": "踏雪含光 | 武器·剑",
            "equip_level": "承音 | 110阶",
            "base_attr": "外功攻击 100~232",
            **self._AFFIXES,
            "dingyin": dingyin,
        })

    def test_misread_warns_but_still_uses_zhige_slot(self, parser):
        equip = self._parse(parser, "外功穿诱 +14.2%")
        assert any("疑似误读" in w for w in equip.warnings)
        assert "外功穿透" in " ".join(equip.warnings)
        assert equip.dingyin_type == DINGYIN_ZHIGE
        # 说明挂在止戈槽自己身上，不会跟着另一种定音走。
        assert "外功穿透" in equip.dingyin_zhige[DINGYIN_SLOT_NOTICE]

    def test_genuine_zhige_still_silent(self, parser):
        equip = self._parse(parser, "止戈特殊效果 +12")
        assert equip.dingyin_type == DINGYIN_ZHIGE
        assert not any("疑似误读" in w for w in equip.warnings)
