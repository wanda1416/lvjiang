"""战斗属性数据模型

定义角色最终战斗属性的字段集合，用于：
- 装备属性聚合（基础属性 + 装备 + 弓玦 → 战斗属性）
- 毕业率计算器的输入
- 反推基础属性（面板 - 装备 - 弓玦 → 基础属性）

字段来源于 Excel 计算器的输入参数和游戏内战斗属性面板。

抗性机制（110级为例，除数 = 1 + 抗性/100）：
- 三率抗性 = 145 → 除数 = 2.45
  - 精准率: 生效 = 基础值 + (面板 - 基础值) / 2.45，基础值 ≈ 65
  - 会心率: 生效 = 面板 / 2.45，上限 80%
  - 会意率: 生效 = 面板 / 2.45，上限 40%
- 增效抗性 = 15 → 除数 = 1.15
  - 穿透类（外功穿透/属攻穿透）: 生效 = 基础值 + 装备值 / 1.15
  - 增伤类（全武学增效/对首领增伤等）: 生效 = 面板 / 1.15
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field, fields
from typing import Any

from loguru import logger

from ..config.constants import STACK_MAX
from ..equip_parser.constants import ASSUME_CHENGYIN_KEY

# 战斗属性字段定义（顺序即展示顺序）
# 每组: (字段名, 显示名, 单位, 是否区间)
COMBAT_ATTR_FIELDS: list[tuple[str, str, str, bool]] = [
    # 攻击区间
    ("min_outer", "最小外功攻击", "", False),
    ("max_outer", "最大外功攻击", "", False),
    # 属攻区间（四种，一行展示）
    ("min_mingjin", "最小鸣金攻击", "", False),
    ("max_mingjin", "最大鸣金攻击", "", False),
    ("min_lieshi", "最小裂石攻击", "", False),
    ("max_lieshi", "最大裂石攻击", "", False),
    ("min_pozhu", "最小破竹攻击", "", False),
    ("max_pozhu", "最大破竹攻击", "", False),
    ("min_qiansi", "最小牵丝攻击", "", False),
    ("max_qiansi", "最大牵丝攻击", "", False),
    ("min_wuxiang", "最小无相攻击", "", False),
    ("max_wuxiang", "最大无相攻击", "", False),
    # 三率（有抗性）
    ("precision", "精准率", "%", False),
    ("crit_rate", "会心率", "%", False),
    ("intent_rate", "会意率", "%", False),
    # 直接率（无抗性）
    ("direct_crit", "直接会心率", "%", False),
    ("direct_intent", "直接会意率", "%", False),
    # 伤害加成
    ("crit_dmg", "会心伤害加成", "%", False),
    ("intent_dmg", "会意伤害加成", "%", False),
    ("outer_bonus", "外功伤害加成", "%", False),
    ("mingjin_bonus", "鸣金伤害加成", "%", False),
    ("lieshi_bonus", "裂石伤害加成", "%", False),
    ("pozhu_bonus", "破竹伤害加成", "%", False),
    ("qiansi_bonus", "牵丝伤害加成", "%", False),
    # 穿透（增效类，基础值不受抗性影响）
    ("outer_pen", "外功穿透", "", False),
    ("mingjin_pen", "鸣金穿透", "", False),
    ("lieshi_pen", "裂石穿透", "", False),
    ("pozhu_pen", "破竹穿透", "", False),
    ("qiansi_pen", "牵丝穿透", "", False),
    # 增伤（增效类，整个值除以除数）
    ("all_skill_bonus", "全武学增效", "%", False),
    ("boss_bonus", "对首领单位增伤", "%", False),
    ("player_bonus", "对玩家单位增效", "%", False),
    # 奇术增伤（增效类，装备提供，不参与反推）
    ("single_qs_bonus", "单体类奇术增伤", "%", False),
    ("group_qs_bonus", "群体类奇术增伤", "%", False),
    ("all_qs_bonus", "全奇术增伤", "%", False),
    # 武器/技能增效（流派相关，动态字段）
    # 这些字段通过 extra_attrs 存储
]

# 流派属性 → 字段名映射
# 用于将属攻相关字段动态映射到当前流派对应的属性
SCHOOL_ATTR_FIELD_MAP: dict[str, dict[str, str]] = {
    "鸣金": {
        "min_attr": "min_mingjin", "max_attr": "max_mingjin",
        "attr_pen": "mingjin_pen", "attr_bonus": "mingjin_bonus",
    },
    "裂石": {
        "min_attr": "min_lieshi", "max_attr": "max_lieshi",
        "attr_pen": "lieshi_pen", "attr_bonus": "lieshi_bonus",
    },
    "破竹": {
        "min_attr": "min_pozhu", "max_attr": "max_pozhu",
        "attr_pen": "pozhu_pen", "attr_bonus": "pozhu_bonus",
    },
    "牵丝": {
        "min_attr": "min_qiansi", "max_attr": "max_qiansi",
        "attr_pen": "qiansi_pen", "attr_bonus": "qiansi_bonus",
    },
}

# 玩法输入字段分组（用于创建/编辑玩法对话框）
# 排除只能由装备提供的字段（全武学增效、对首领增伤、指定武学增效）
# 每组: (label, [(field_name, display_label, unit), ...])
# 同组字段显示在同一行
# 属攻相关字段使用占位符，运行时根据流派动态替换
PLAY_STYLE_FIELD_GROUPS: list[tuple[str, list[tuple[str, str, str]]]] = [
    ("外功攻击", [("min_outer", "最小", ""), ("max_outer", "最大", "")]),
    ("属攻攻击", [("__min_attr__", "最小", ""), ("__max_attr__", "最大", "")]),
    ("无相攻击", [("min_wuxiang", "最小", ""), ("max_wuxiang", "最大", "")]),
    ("判定属性", [("precision", "精准率", "%")]),
    ("", [("crit_rate", "会心率(白字)", "%"), ("direct_crit", "直接会心率", "%")]),
    ("", [("intent_rate", "会意率(白字)", "%"), ("direct_intent", "直接会意率", "%")]),
    ("增益效果", [("outer_pen", "外功穿透", ""), ("__attr_pen__", "属攻穿透", "")]),
    ("增伤效果", [("crit_dmg", "会心伤害加成", "%"), ("intent_dmg", "会意伤害加成", "%")]),
    ("", [("outer_bonus", "外功伤害加成", "%"), ("__attr_bonus__", "属攻伤害加成", "%")]),
]

# 以下常量是写死的游戏规则事实（不在 config/），登记与依据见
# docs/10-domain/01-yysls/06-mechanics-conventions.md A1–A4；改动先更新登记表。
# 抗性配置（110级默认值）
# 三率抗性 = 145 → 除数 = 1 + 145/100 = 2.45
# 增效抗性 = 15 → 除数 = 1 + 15/100 = 1.15
THREE_RATE_RESISTANCE = 145  # 三率抗性值
BONUS_RESISTANCE = 15        # 增效抗性值

# 计算除数
THREE_RATE_DIVISOR = 1 + THREE_RATE_RESISTANCE / 100  # 2.45
BONUS_DIVISOR = 1 + BONUS_RESISTANCE / 100            # 1.15

# 精准率基础值（面板超出此值的部分才受抗性影响）
PRECISION_BASE = 65.0

# 三率上限（会心/会意除以除数后的上限）
CRIT_RATE_CAP = 0.80   # 80%
INTENT_RATE_CAP = 0.40  # 40%

# 三率字段
THREE_RATE_FIELDS = {"precision", "crit_rate", "intent_rate"}

# 穿透字段（基础值不受抗性，装备定音值除以除数）
PENETRATION_FIELDS = {"outer_pen", "mingjin_pen", "lieshi_pen", "pozhu_pen", "qiansi_pen"}

# 无相穿透 → 属攻穿透字段映射（定音只有无相穿透，需要根据流派属性转换）
WUXIANG_TO_ATTR_PEN = {
    "鸣金": "mingjin_pen",
    "裂石": "lieshi_pen",
    "破竹": "pozhu_pen",
    "牵丝": "qiansi_pen",
}

# 增伤字段（整个值除以除数）
BONUS_PERCENT_FIELDS = {
    "all_skill_bonus", "boss_bonus", "player_bonus",
    "single_qs_bonus", "group_qs_bonus", "all_qs_bonus",
}

# 动态增效字段后缀（整个值除以除数）
BONUS_SUFFIXES = ("武学增伤", "武学增效")

# ─── 五维属性转换系数 ─────────────────────────────────────
# 劲/势/敏/体/御 是装备词条，需要转换为战斗属性。
#
# 劲: 1点劲 = 0.225小外攻 + 1.36大外攻
# 势: 1点势 = 0.9大外攻   + 0.038%会意率
# 敏: 1点敏 = 0.9小外攻   + 0.076%会心率
# 体: 1点体 = 60生命值（当前系统不追踪）
# 御: 1点御 = 17生命值 + 0.5防御（当前系统不追踪）
#
# 系数与等级无关，故不随 affix_caps 分档：国服 110 级的实测值与
# where-builds-meet（国际服 96 级）的 system.json baseAttributes 在
# 敏、势的四个系数上逐位相同，劲的大外攻也相同。两个不同服、不同
# 等级得出同一组数，等级无关成立。
#
# 校验不变量：一条满值五维词条产出的各项，按各自词条满值归一后
# 相加应为 1（见 tests/yysls/test_combat_attrs.py 的归一测试）。
# 110 级满值下：劲 1.003、势 0.986、敏 0.986。
#
# 历史：早期这里是一组自行拟合的值（劲 0.246/1.315、势 0.9/0.04%、
# 敏 1.0/0.075%），敏归一后达 1.044——超过一整条词条，不可能成立。
# 该错误经反推路径（面板 - 装备 = 基础属性，见 play_style_dialog）
# 传进基础属性，使五维词条的边际收益被系统性高估约 11%。
JIN_TO_MIN_OUTER = 0.225     # 1劲 → 最小外功攻击
JIN_TO_MAX_OUTER = 1.36      # 1劲 → 最大外功攻击
SHI_TO_MAX_OUTER = 0.9       # 1势 → 最大外功攻击
SHI_TO_INTENT_RATE = 0.00038  # 1势 → 0.038%会意率（小数形式）
MIN_TO_MIN_OUTER = 0.9       # 1敏 → 最小外功攻击
MIN_TO_CRIT_RATE = 0.00076   # 1敏 → 0.076%会心率（小数形式）

# 五维词条名集合（用于装备聚合时识别和延迟转换）
FIVE_DIM_NAMES = {"劲", "势", "敏", "体", "御"}


@dataclass
class CombatAttributes:
    """战斗属性集合

    包含固定字段和动态字段（extra_attrs）。
    固定字段是大多数流派共有的属性；
    动态字段是流派/玩法特有的属性（如特定武器增效、技能增伤）。

    抗性机制：
    - 精准率: 生效 = 基础值 + (面板 - 基础值) / 2.45
    - 会心/会意率: 生效 = 面板 / 2.45（有上限）
    - 穿透类: 生效 = 基础值 + 装备值 / 1.15
    - 增伤类: 生效 = 面板 / 1.15
    """
    # 攻击区间
    min_outer: float = 0.0
    max_outer: float = 0.0
    # 属攻区间（四种）
    min_mingjin: float = 0.0
    max_mingjin: float = 0.0
    min_lieshi: float = 0.0
    max_lieshi: float = 0.0
    min_pozhu: float = 0.0
    max_pozhu: float = 0.0
    min_qiansi: float = 0.0
    max_qiansi: float = 0.0
    min_wuxiang: float = 0.0
    max_wuxiang: float = 0.0

    # 三率（存储为小数，有抗性）
    precision: float = 0.0
    crit_rate: float = 0.0
    intent_rate: float = 0.0
    # 直接率（无抗性）
    direct_crit: float = 0.0
    direct_intent: float = 0.0

    # 伤害加成（小数）
    crit_dmg: float = 0.0
    intent_dmg: float = 0.0
    outer_bonus: float = 0.0
    # 属攻伤害加成（四种，根据流派属性使用对应字段）
    mingjin_bonus: float = 0.0
    lieshi_bonus: float = 0.0
    pozhu_bonus: float = 0.0
    qiansi_bonus: float = 0.0

    # 穿透（增效类，基础值不受抗性）
    outer_pen: float = 0.0
    mingjin_pen: float = 0.0
    lieshi_pen: float = 0.0
    pozhu_pen: float = 0.0
    qiansi_pen: float = 0.0
    # 无相穿透（定音词条，需要根据流派属性转换为属攻穿透）
    wuxiang_pen: float = 0.0

    # 增伤（小数，有抗性）
    all_skill_bonus: float = 0.0
    boss_bonus: float = 0.0
    player_bonus: float = 0.0
    # 奇术增伤（小数，有抗性，装备提供）
    single_qs_bonus: float = 0.0
    group_qs_bonus: float = 0.0
    #: 115 起的合并词条，覆盖全部奇术
    all_qs_bonus: float = 0.0

    # 动态字段（流派/玩法特有）
    # 五维（劲/敏/势/体/御）。只有「基础属性快照」会提供：装备侧的五维词条
    # 已经在聚合时换算成属性，这里只用于和基础五维相加后重算依赖总五维的项
    # （武学天赋按 MIN(总五维/需求, 1) 缩放）。缺省 0 表示该来源不参与。
    dim_jin: float = 0.0
    dim_min: float = 0.0
    dim_shi: float = 0.0
    dim_ti: float = 0.0
    dim_yu: float = 0.0
    extra_attrs: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """转为字典（用于序列化）"""
        result = {}
        for f in fields(self):
            if f.name == "extra_attrs":
                continue
            result[f.name] = getattr(self, f.name)
        if self.extra_attrs:
            result["extra_attrs"] = dict(self.extra_attrs)
        return result

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CombatAttributes:
        """从字典加载"""
        obj = cls()
        for f in fields(cls):
            if f.name == "extra_attrs":
                continue
            if f.name in data:
                setattr(obj, f.name, float(data[f.name]))
        if "extra_attrs" in data and isinstance(data["extra_attrs"], dict):
            obj.extra_attrs = {k: float(v) for k, v in data["extra_attrs"].items()}
        return obj

    def __sub__(self, other: CombatAttributes) -> CombatAttributes:
        """减法：用于反推基础属性（面板 - 装备 - 弓玦）"""
        result = CombatAttributes()
        for f in fields(self):
            if f.name == "extra_attrs":
                continue
            result.extra_attrs[f.name] = getattr(self, f.name) - getattr(other, f.name)
        # 处理动态字段
        all_keys = set(self.extra_attrs.keys()) | set(other.extra_attrs.keys())
        for key in all_keys:
            v1 = self.extra_attrs.get(key, 0.0)
            v2 = other.extra_attrs.get(key, 0.0)
            result.extra_attrs[key] = v1 - v2
        # 把固定字段从 extra_attrs 移回固定字段
        for f in fields(self):
            if f.name == "extra_attrs":
                continue
            if f.name in result.extra_attrs:
                setattr(result, f.name, result.extra_attrs.pop(f.name))
        return result

    def __add__(self, other: CombatAttributes) -> CombatAttributes:
        """加法：用于叠加属性（基础 + 装备 + 弓玦）"""
        result = CombatAttributes()
        for f in fields(self):
            if f.name == "extra_attrs":
                continue
            setattr(result, f.name, getattr(self, f.name) + getattr(other, f.name))
        # 处理动态字段
        all_keys = set(self.extra_attrs.keys()) | set(other.extra_attrs.keys())
        for key in all_keys:
            v1 = self.extra_attrs.get(key, 0.0)
            v2 = other.extra_attrs.get(key, 0.0)
            result.extra_attrs[key] = v1 + v2
        return result

    def __iadd__(self, other: CombatAttributes) -> CombatAttributes:
        """原地加法：用于累加属性，避免创建新对象（性能优化）"""
        for f in fields(self):
            if f.name == "extra_attrs":
                continue
            setattr(self, f.name, getattr(self, f.name) + getattr(other, f.name))
        # 处理动态字段
        for key, v2 in other.extra_attrs.items():
            self.extra_attrs[key] = self.extra_attrs.get(key, 0.0) + v2
        return self

    def display_items(self) -> list[tuple[str, float, str]]:
        """返回用于展示的列表：[(显示名, 数值, 单位), ...]"""
        items = []
        for field_name, display_name, unit, _ in COMBAT_ATTR_FIELDS:
            value = getattr(self, field_name, 0.0)
            items.append((display_name, value, unit))
        # 动态字段
        for key, value in sorted(self.extra_attrs.items()):
            items.append((key, value, "%"))  # 动态字段默认百分比
        return items


def parse_percent(value: str) -> float:
    """解析百分比字符串为小数（如 '83.4%' → 0.834）"""
    value = value.strip().rstrip("%")
    try:
        return float(value) / 100.0
    except ValueError:
        return 0.0


def format_value(value: float, unit: str) -> str:
    """格式化数值（加单位）"""
    if unit == "%":
        return f"{value * 100:.2f}%"
    elif value == int(value):
        return str(int(value))
    else:
        return f"{value:.2f}"


# 词条名 → 战斗属性字段映射
# 用于将装备词条聚合到战斗属性
AFFIX_TO_ATTR: dict[str, str] = {
    # 外功攻击
    "最小外功攻击": "min_outer",
    "最大外功攻击": "max_outer",
    # 属攻（四种）
    "最小鸣金攻击": "min_mingjin",
    "最大鸣金攻击": "max_mingjin",
    "最小裂石攻击": "min_lieshi",
    "最大裂石攻击": "max_lieshi",
    "最小破竹攻击": "min_pozhu",
    "最大破竹攻击": "max_pozhu",
    "最小牵丝攻击": "min_qiansi",
    "最大牵丝攻击": "max_qiansi",
    "最小无相攻击": "min_wuxiang",
    "最大无相攻击": "max_wuxiang",
    # 三率（词条存储为百分比数值，如 8.34 表示 8.34%，需转换为 0.0834）
    "精准率": "precision",
    "会心率": "crit_rate",
    "会意率": "intent_rate",
    # 直接率
    "直接会心率": "direct_crit",
    "直接会意率": "direct_intent",
    # 伤害加成
    "会心伤害加成": "crit_dmg",
    "会意伤害加成": "intent_dmg",
    # 穿透
    "外功穿透": "outer_pen",
    "鸣金穿透": "mingjin_pen",
    "裂石穿透": "lieshi_pen",
    "破竹穿透": "pozhu_pen",
    "牵丝穿透": "qiansi_pen",
    "无相穿透": "wuxiang_pen",  # 定音词条，需要根据流派属性转换为属攻穿透
    # 增伤
    "全武学增效": "all_skill_bonus",
    "对首领单位增伤": "boss_bonus",
    "对玩家单位增效": "player_bonus",
    # 奇术增伤。115 起游戏把单体/群体合并成全奇术增伤，它覆盖全部奇术，
    # 所以单列一个字段——折算成哪一路由毕业率方案决定，见 graduation。
    "单体类奇术增伤": "single_qs_bonus",
    "群体类奇术增伤": "group_qs_bonus",
    "全奇术增伤": "all_qs_bonus",
    # 伤害加成
    "外功伤害加成": "outer_bonus",
    "鸣金伤害加成": "mingjin_bonus",
    "裂石伤害加成": "lieshi_bonus",
    "破竹伤害加成": "pozhu_bonus",
    "牵丝伤害加成": "qiansi_bonus",
}

# 动态词条（流派相关，映射到 extra_attrs）
# 这些词条名不是固定的，需要根据流派动态判断
DYNAMIC_AFFIX_PATTERNS = [
    # (词条名后缀, extra_attrs key)
    ("武学增伤", None),  # 如 "剑武学增伤" → extra_attrs["剑武学增伤"]
    ("武学增效", None),  # 如 "扇武学增效"
]


def convert_five_dims(jin: float = 0, shi: float = 0, min_val: float = 0,
                      ti: float = 0, yu: float = 0) -> CombatAttributes:
    """将五维属性转换为战斗属性

    转换公式（系数与出处见模块顶部的五维转换系数段）：
    - 劲: 1点 → 0.225小外攻 + 1.36大外攻
    - 势: 1点 → 0.9大外攻 + 0.038%会意率
    - 敏: 1点 → 0.9小外攻 + 0.076%会心率
    - 体/御: 转换为生命值/防御（当前 CombatAttributes 不追踪）

    Returns:
        转换后的 CombatAttributes（仅包含 min_outer/max_outer/crit_rate/intent_rate）
    """
    result = CombatAttributes()
    result.min_outer = jin * JIN_TO_MIN_OUTER + min_val * MIN_TO_MIN_OUTER
    result.max_outer = jin * JIN_TO_MAX_OUTER + shi * SHI_TO_MAX_OUTER
    result.crit_rate = min_val * MIN_TO_CRIT_RATE
    result.intent_rate = shi * SHI_TO_INTENT_RATE
    return result


#: 五维名字 → CombatAttributes 字段。
DIM_FIELDS = {"劲": "dim_jin", "敏": "dim_min", "势": "dim_shi", "体": "dim_ti", "御": "dim_yu"}


def talent_dim_delta(
    base_attrs: CombatAttributes,
    equipment_attrs: CombatAttributes,
    school: str,
    *,
    level: int | None = None,
) -> CombatAttributes:
    """装备带来的五维对「武学天赋」的增量。

    基础属性快照里已经把武学天赋按它自己的五维固化进去了（``MIN(五维/需求, 1)``
    那一段是乘好的，无法事后还原）；所以这里只补「总五维比基础五维多出来的部分」
    对应的差额。基础快照没给五维（旧数据 / 个人实测条目）时直接返回空，行为不变。
    """
    from ..config import get_game_config

    scaling = get_game_config().get_talent_scaling(school, level=level)
    if not scaling:
        return CombatAttributes()
    field_name = DIM_FIELDS.get(str(scaling.get("dim") or "").strip())
    if field_name is None:
        return CombatAttributes()
    base_value = getattr(base_attrs, field_name, 0.0)
    if base_value <= 0:
        return CombatAttributes()
    base_dim = float(scaling.get("base_dim") or 0) or 566.0
    total_value = base_value + getattr(equipment_attrs, field_name, 0.0)
    span = min(total_value, base_dim) - min(base_value, base_dim)
    if span <= 0:
        return CombatAttributes()

    result = CombatAttributes()
    for key, value in scaling.items():
        if key in ("dim", "base_dim") or not hasattr(result, key):
            continue
        setattr(result, key, getattr(result, key) + float(value) * span / base_dim)
    return result


def map_affix_to_attr(affix_name: str) -> tuple[str | None, bool]:
    """将词条名映射到战斗属性字段

    Args:
        affix_name: 词条名（如 "最大外功攻击"、"剑武学增伤"）

    Returns:
        (field_name, is_percent):
        - field_name: 对应的战斗属性字段名，无法映射返回 None
        - is_percent: 该字段是否为百分比类型
    """
    # 1. 固定字段映射
    if affix_name in AFFIX_TO_ATTR:
        field_name = AFFIX_TO_ATTR[affix_name]
        # 判断是否为百分比字段
        for fn, _, unit, _ in COMBAT_ATTR_FIELDS:
            if fn == field_name:
                return field_name, (unit == "%")
        return field_name, False

    # 2. 指定技能定音：以游戏配置的词组归属为唯一权威来源。
    # 这类名称包含武学技、蓄力技、特殊技、重击、增疗等多种形式，
    # 不能依靠字符串后缀穷举。
    from ..config import get_game_config
    if get_game_config().resolve_affix_category(affix_name) == "指定技能增效":
        return affix_name, True

    # 3. 武器自身的武学增伤/增效动态字段。
    for suffix, _ in DYNAMIC_AFFIX_PATTERNS:
        if affix_name.endswith(suffix):
            # 动态字段存入 extra_attrs，key 为词条名本身
            return affix_name, True  # 动态字段默认为百分比

    return None, False


def _upgrade_affix_names(equip: dict, from_level: int, to_level: int,
                         game_config) -> None:
    """按词条升级表就地改写副本上的普通词条名。

    只作用于已经深拷贝出来的投影副本：原始装备必须保持游戏里的真实样子，
    真实扫描结果也以画面为准，不在这里改写。升级只换名字，数值随后按目标
    等级的上限重新投影。
    """
    for index in range(1, 6):
        affix = equip.get(f"affix_{index}")
        if not isinstance(affix, dict):
            continue
        name = str(affix.get("name") or "")
        if not name:
            continue
        upgraded = game_config.resolve_affix_upgrade(
            name, from_level, to_level)
        if upgraded:
            affix["name"] = upgraded


def apply_hypothetical_caps(
    equipped: dict,
    full_chengyin: bool = False,
    full_dingyin: bool = False,
    full_level: int = 0,
    playstyle: str = "",
    simulate_transmute: bool = False,
) -> dict:
    """假设装备升至理想状态，返回变换后的装备副本。

    Args:
        equipped: {slot_key: equip_dict}
        full_chengyin: 承音装备的普通词条 → 配置里的承音上限
        full_dingyin: 定音假设。给了 playstyle 时**换成该玩法要求的定音**再取
            上限；没有玩法时退回旧行为（保持原定音名、只把数值顶满）。
        playstyle: 目标玩法名。这是「满定音」真正想问的问题——不是"我现在的
            定音满了会怎样"，而是"我按这个玩法配齐了会怎样"。非目标定音会被
            清零（那个定音位是白定的），四件防具则收敛到同一个技能增效。
        full_level: 目标等级（>0 时，低于该等级的装备升至该等级）
            仅升基础属性；词条/定音数值是否升级取决于 full_chengyin/full_dingyin。
            词条上限按升级后的等级查询。
        simulate_transmute: 模拟转律。把装备上已保存且仍合法的转律目标
            （``target_transmute_name``）覆盖到对应词条槽；目标数值按副本
            此时的等级/承音状态取上限，资格按原始装备判断。只用已保存的
            目标，不做任何搜索。
    Returns:
        变换后的装备 dict；无需变换时返回原 dict。
    """
    if (not full_chengyin and not full_dingyin and full_level <= 0
            and not simulate_transmute):
        return equipped

    import copy

    from ..affix_cap import affix_cap_value, can_cultivate_affix_values
    from ..config import get_game_config

    gc = get_game_config()
    result: dict = {}
    for slot_key, equip in equipped.items():
        if not isinstance(equip, dict):
            result[slot_key] = equip
            continue

        equip = copy.deepcopy(equip)

        try:
            cur_level = int(equip.get("level") or 0)
        except (TypeError, ValueError):
            cur_level = 0

        # 满等级：提升装备等级（基础属性随之变化）。
        # 本赛季已停止承音的低阶装备不在此列——它事实上已被抛弃，既不能原地
        # 承音也不能承音到下一阶，把它当成能升到满级会把毕业率算高。
        if (full_level > 0 and 0 < cur_level < full_level
                and gc.can_chengyin_this_season(cur_level)):
            _upgrade_affix_names(equip, cur_level, full_level, gc)
            equip["level"] = full_level
            equip["is_chengyin"] = True

        effective_level = equip.get("level")
        is_cy = can_cultivate_affix_values(equip)
        # 用户给这件装备勾了「假设同级承音」：装备事实仍是未承音，但满承音
        # 投影要按承音装备取值，不再为它生成承音/不承音两个平行候选。
        assume_cy = bool(equip.get(ASSUME_CHENGYIN_KEY)) and not is_cy

        # 普通词条 affix_1~5
        for i in range(1, 6):
            affix = equip.get(f"affix_{i}")
            if not affix or not isinstance(affix, dict) or not affix.get("name"):
                continue
            if full_chengyin and (is_cy or assume_cy) and effective_level:
                chengyin_cap = affix_cap_value(
                    int(effective_level), affix["name"], chengyin=True,
                    game_config=gc)
                if chengyin_cap is not None:
                    if assume_cy:
                        # 假设承音要复现真实承音的结果：数值统一落到承音上限，
                        # 原本高于上限的词条同样会被截断，不能保留高值。
                        affix["value"] = chengyin_cap
                        equip["is_chengyin"] = True
                        continue
                    # 已承音装备的“满承音”只补足没喂满的部分，不得把已经更高
                    # 的识别值反向覆盖为较低上限。
                    try:
                        current = float(affix.get("value") or 0.0)
                    except (TypeError, ValueError):
                        current = 0.0
                    affix["value"] = max(current, chengyin_cap)

        # 定音词条
        dingyin = equip.get("dingyin")
        if full_dingyin and effective_level:
            target = (gc.get_playstyle_dingyin(playstyle, equip.get("type", ""))
                      if playstyle else "")
            if target:
                # 按玩法配齐：装备原本定的音不是目标就是白定的，直接换掉。
                caps = gc.get_affix_caps(effective_level, target)
                if caps:
                    target_value = float(caps["cap"])
                    if (isinstance(dingyin, dict)
                            and dingyin.get("name") == target):
                        try:
                            target_value = max(
                                float(dingyin.get("value") or 0.0),
                                target_value,
                            )
                        except (TypeError, ValueError):
                            pass
                    equip["dingyin"] = {
                        "name": target, "value": target_value,
                    }
                else:
                    equip["dingyin"] = {}
            elif dingyin and isinstance(dingyin, dict) and dingyin.get("name"):
                # 没有玩法（或玩法没配该部位定音）时退回旧行为：只顶数值。
                caps = gc.get_affix_caps(effective_level, dingyin["name"])
                if caps:
                    try:
                        current = float(dingyin.get("value") or 0.0)
                    except (TypeError, ValueError):
                        current = 0.0
                    dingyin["value"] = max(current, float(caps["cap"]))

        result[slot_key] = equip

    if simulate_transmute:
        from ..loadout.transmute import project_transmute_targets
        result = project_transmute_targets(equipped, result, gc)
    return result


def max_stack_affixes(equip: dict, game_config=None) -> dict[str, float]:
    """一件装备上“同名只取最高”词组的词条：名称 → 数值。"""
    if game_config is None:
        from ..config import get_game_config
        game_config = get_game_config()
    result: dict[str, float] = {}
    for i in range(1, 6):
        affix = equip.get(f"affix_{i}")
        if not isinstance(affix, dict):
            continue
        name = str(affix.get("name") or "")
        if not name or game_config.get_affix_stack(name) != STACK_MAX:
            continue
        try:
            value = float(affix.get("value") or 0)
        except (TypeError, ValueError):
            value = 0.0
        result[name] = max(result.get(name, 0.0), value)
    return result


def effective_equipped(equipped: dict, game_config=None) -> dict:
    """按游戏规则归一化一套装备，供所有毕业率/属性计算共用。

    两条规则都来自游戏配置，不在代码里写死词条名：
    1. 部位合法性：词条不能出现在该部位/武器类型上的（``affix_parts`` 与武器
       专属绑定，见 ``normal_affix_candidates``）不参与计算——这类数据只可能
       来自识别误读或手填；没有 ``type`` 的假想装备不做此过滤。
    2. 同名叠加：词组 ``_stack: max`` 的词条（专属武学增伤）全套只保留数值
       最高的一条，其余同名词条移除；缺省词组照常累加。

    返回新的 ``{slot: equip}``，装备 dict 为浅拷贝、词条 dict 不复制不修改。
    """
    if game_config is None:
        from ..config import get_game_config
        game_config = get_game_config()
    from .affix_rules import normal_affix_candidates

    known = set(game_config.get_normal_affix_names())
    # 候选同时取决于装备类型和等级（同一部位在不同等阶的词条库不一样），
    # 所以缓存键必须带上等级——只按类型缓存的话，一套里混着 110 和 115 的
    # 同部位装备时，先遇到的那件会替后面的决定过滤规则。
    allowed_by_type: dict[tuple[str, int], set[str]] = {}
    result: dict = {}
    best: dict[str, tuple[float, str, str]] = {}  # name → (value, slot, key)
    for slot_key, equip in equipped.items():
        if not isinstance(equip, dict):
            result[slot_key] = equip
            continue
        copied = dict(equip)
        equip_type = str(equip.get("type") or "")
        allowed: set[str] | None = None
        if equip_type:
            try:
                level = int(equip.get("level") or 0)
            except (TypeError, ValueError):
                level = 0
            cache_key = (equip_type, level)
            if cache_key not in allowed_by_type:
                allowed_by_type[cache_key] = set(
                    normal_affix_candidates(equip, game_config))
            allowed = allowed_by_type[cache_key]
        for i in range(1, 6):
            key = f"affix_{i}"
            affix = copied.get(key)
            if not isinstance(affix, dict):
                continue
            name = str(affix.get("name") or "")
            if not name:
                continue
            if allowed is not None and name in known and name not in allowed:
                copied.pop(key, None)
                continue
            if game_config.get_affix_stack(name) != STACK_MAX:
                continue
            try:
                value = float(affix.get("value") or 0)
            except (TypeError, ValueError):
                value = 0.0
            current = best.get(name)
            if current is None or value > current[0]:
                if current is not None:
                    result[current[1]].pop(current[2], None)
                best[name] = (value, slot_key, key)
            else:
                copied.pop(key, None)
        result[slot_key] = copied
    return result


def aggregate_equipment_attrs(
    equipped: dict, *, normalize: bool = True,
) -> CombatAttributes:
    """聚合装备属性到战斗属性

    Args:
        equipped: 用户装备数据，格式为 {slot_key: equip_dict}
                  equip_dict 包含 affix_1~5 和 dingyin
        normalize: 先按 ``effective_equipped`` 归一化（部位合法性、同名只取
                  最高）。只有调用方已经自行归一化、或刻意要看原始累加值时
                  才关闭。

    Returns:
        聚合后的装备属性（不含基础属性和弓玦）

    五维处理：劲/势/敏/体/御 词条先累计总值，再统一转换为战斗属性
    （转换后的值已包含在返回结果中，反推基础属性时自然扣除）
    """
    if normalize:
        equipped = effective_equipped(equipped)
    result = CombatAttributes()
    # 五维累计（最后统一转换）
    five_dims = {"劲": 0.0, "势": 0.0, "敏": 0.0, "体": 0.0, "御": 0.0}

    for _slot_key, equip in equipped.items():
        if not isinstance(equip, dict):
            continue

        # 处理 affix_1 ~ affix_5
        for i in range(1, 6):
            affix = equip.get(f"affix_{i}")
            if not affix or not isinstance(affix, dict):
                continue

            name = affix.get("name", "")
            value = affix.get("value", 0)
            if not name or value == 0:
                continue

            # 五维词条：累计，稍后统一转换
            if name in FIVE_DIM_NAMES:
                five_dims[name] += value
                continue

            field_name, is_percent = map_affix_to_attr(name)
            if field_name is None:
                continue

            # 百分比词条需要转换为小数
            if is_percent:
                value = value / 100.0

            # 累加到对应字段
            if hasattr(result, field_name):
                current = getattr(result, field_name, 0.0)
                setattr(result, field_name, current + value)
            else:
                # 动态字段
                current = result.extra_attrs.get(field_name, 0.0)
                result.extra_attrs[field_name] = current + value

        # 处理定音词条（dingyin）
        dingyin = equip.get("dingyin")
        if dingyin and isinstance(dingyin, dict):
            name = dingyin.get("name", "")
            value = dingyin.get("value", 0)
            if name and value != 0:
                # 定音一般不会有五维，但为完整性处理
                if name in FIVE_DIM_NAMES:
                    five_dims[name] += value
                    continue
                field_name, is_percent = map_affix_to_attr(name)
                if field_name:
                    if is_percent:
                        value = value / 100.0
                    if hasattr(result, field_name):
                        current = getattr(result, field_name, 0.0)
                        setattr(result, field_name, current + value)
                    else:
                        current = result.extra_attrs.get(field_name, 0.0)
                        result.extra_attrs[field_name] = current + value

    # 五维转换：劲/势/敏 → 外功攻击/会心/会意
    if any(v > 0 for v in five_dims.values()):
        five_dim_attrs = convert_five_dims(
            jin=five_dims["劲"], shi=five_dims["势"],
            min_val=five_dims["敏"], ti=five_dims["体"],
            yu=five_dims["御"],
        )
        result = result + five_dim_attrs
        # 五维本身也带出去：上层要和基础属性的五维相加后重算武学天赋。
        result.dim_jin = five_dims["劲"]
        result.dim_min = five_dims["敏"]
        result.dim_shi = five_dims["势"]
        result.dim_ti = five_dims["体"]
        result.dim_yu = five_dims["御"]

    # 115 起角色面板只保留「全奇术增伤」。旧装备仍可能携带单体/群体
    # 奇术词条；在装备属性聚合边界折入统一字段，不改写原始装备数据。
    result.all_qs_bonus += result.single_qs_bonus + result.group_qs_bonus
    result.single_qs_bonus = 0.0
    result.group_qs_bonus = 0.0

    return result


# 装备部位 → base_attrs key 映射
# 只有 weapon/ring/pendant 提供外功攻击
_SLOT_TO_BASE_KEY = {
    "main_weapon": "weapon",
    "sub_weapon": "weapon",
    "ring": "ring",
    "pendant": "pendant",
}


def compute_equip_base_attrs(equipped: dict, base_attr_lookup) -> CombatAttributes:
    """计算装备基础外功攻击值（根据部位/等级/品阶）

    武器提供外功攻击区间（min_outer, max_outer）
    环提供最小外功攻击
    佩提供最大外功攻击

    Args:
        equipped: 用户装备数据 {slot_key: equip_dict}
        base_attr_lookup: 查询函数 (part, level, quality) -> (min_val, max_val) | (None, None)

    Returns:
        CombatAttributes 包含基础外功攻击值
    """
    result = CombatAttributes()

    for slot_key, equip in equipped.items():
        if not isinstance(equip, dict):
            continue
        base_key = _SLOT_TO_BASE_KEY.get(slot_key)
        if not base_key:
            continue

        level = equip.get("level", 0)
        if isinstance(level, str):
            try:
                level = int(level)
            except (ValueError, TypeError):
                level = 0
        quality = equip.get("quality", "")
        if not level or not quality:
            continue

        min_val, max_val = base_attr_lookup(base_key, level, quality)
        if min_val is None:
            continue

        if base_key == "weapon":
            # 武器：外功攻击区间
            result.min_outer += min_val
            result.max_outer += max_val
        elif base_key == "ring":
            # 环：最小外功攻击
            result.min_outer += min_val
        elif base_key == "pendant":
            # 佩：最大外功攻击
            result.max_outer += max_val

    return result


@dataclass(frozen=True)
class GraduationAttrContext:
    """毕业率属性预处理所需的不可变配置快照。"""

    judge_resistance: float
    buff_resistance: float
    target_pen_field: str | None
    world_level: int = 0

    @classmethod
    def from_school(
        cls, school: str, *, world_level: int | None = None, game_config=None,
    ) -> "GraduationAttrContext":
        if game_config is None:
            from ..config import get_game_config
            game_config = get_game_config()
        level = (
            int(world_level) if world_level is not None
            else game_config.current_equip_level()
        )
        level_cfg = game_config.level_config_for(level)
        if level_cfg is not None:
            judge_resistance = float(level_cfg.judge_resistance or 0)
            buff_resistance = float(level_cfg.buff_resistance or 0)
        else:
            judge_resistance = buff_resistance = 0.0
        school_attr = game_config.get_school_attr(school) if school else None
        return cls(
            judge_resistance=judge_resistance,
            buff_resistance=buff_resistance,
            target_pen_field=WUXIANG_TO_ATTR_PEN.get(school_attr or ""),
            world_level=level,
        )


def fold_wuxiang_pen(
    equipment_attrs: CombatAttributes, target_pen_field: str | None,
) -> CombatAttributes:
    """把装备定音的无相穿透计入当前流派对应的属攻穿透（原始值，不套抗性）。

    毕业率输入与战斗属性面板的展示都从这里取折算后的装备穿透，保证面板上
    的数字就是计算用的数字。折算后 ``wuxiang_pen`` 清零——它已经变成属攻
    穿透的一部分，再折一次不会重复相加（幂等）。``target_pen_field`` 为空
    （流派无属性）时原样返回。
    """
    if not target_pen_field or not equipment_attrs.wuxiang_pen:
        return equipment_attrs
    folded = copy.deepcopy(equipment_attrs)
    setattr(folded, target_pen_field,
            getattr(folded, target_pen_field, 0.0) + folded.wuxiang_pen)
    folded.wuxiang_pen = 0.0
    return folded


def build_graduation_attrs(
    base_attrs: CombatAttributes,
    equipment_attrs: CombatAttributes,
    school: str,
    *,
    context: GraduationAttrContext | None = None,
) -> CombatAttributes:
    """构造毕业率计算唯一输入：原始属性合并后统一应用抗性规则。

    ``equipment_attrs`` 可同时包含装备基础攻击和装备词条；只有穿透字段
    需要区分基础值与装备值，装备基础攻击不会影响该区分。
    """
    context = context or GraduationAttrContext.from_school(school)
    judge_resistance = context.judge_resistance
    buff_resistance = context.buff_resistance
    equipment_attrs = fold_wuxiang_pen(equipment_attrs, context.target_pen_field)
    result = base_attrs + equipment_attrs
    # 武学天赋依赖总五维：基础快照只固化了它自己那部分，装备再带来的五维补差额。
    result = result + talent_dim_delta(
        base_attrs, equipment_attrs, school, level=context.world_level or None
    )

    for field_name in THREE_RATE_FIELDS:
        setattr(result, field_name, apply_three_rate_resistance(
            field_name, getattr(result, field_name), judge_resistance,
        ))
    for field_name in BONUS_PERCENT_FIELDS:
        setattr(result, field_name, apply_bonus_resistance(
            getattr(result, field_name), resistance=buff_resistance,
        ))
    for field_name in PENETRATION_FIELDS:
        equipment_value = getattr(equipment_attrs, field_name)
        setattr(result, field_name, apply_penetration_resistance(
            equipment_value,
            getattr(base_attrs, field_name),
            buff_resistance,
        ))
    result.extra_attrs = {
        key: apply_bonus_resistance(value, resistance=buff_resistance)
        if has_resistance(key) else value
        for key, value in result.extra_attrs.items()
    }
    return result


# ─── 抗性计算 ─────────────────────────────────────────────

def is_three_rate_field(field_name: str) -> bool:
    """判断是否为三率字段"""
    return field_name in THREE_RATE_FIELDS


def is_penetration_field(field_name: str) -> bool:
    """判断是否为穿透字段（基础值不受抗性，装备值除以除数）"""
    return field_name in PENETRATION_FIELDS


def is_bonus_percent_field(field_name: str) -> bool:
    """判断是否为增伤类增效字段（整个值除以除数）"""
    if field_name in BONUS_PERCENT_FIELDS:
        return True
    from ..config import get_game_config
    if get_game_config().resolve_affix_category(field_name) == "指定技能增效":
        return True
    # 动态增效字段
    for suffix in BONUS_SUFFIXES:
        if field_name.endswith(suffix):
            return True
    return False


def has_resistance(field_name: str) -> bool:
    """判断字段是否有抗性机制"""
    return (is_three_rate_field(field_name) or
            is_penetration_field(field_name) or
            is_bonus_percent_field(field_name))


def apply_three_rate_resistance(
    field_name: str,
    value: float,
    resistance: float = THREE_RATE_RESISTANCE,
) -> float:
    """应用三率抗性

    精准率: 生效 = 基础值 + (面板 - 基础值) / 2.45
    会心率: 生效 = 面板 / 2.45，上限 80%
    会意率: 生效 = 面板 / 2.45，上限 40%

    Args:
        field_name: 字段名（precision/crit_rate/intent_rate）
        value: 原始值（小数形式，如 1.463 表示 146.3%）

    Returns:
        抗性后的生效值（小数形式）
    """
    if field_name == "precision":
        # 精准率：基础值 + (面板 - 基础值) / 2.45
        base = PRECISION_BASE / 100  # 转换为小数
        if value <= base:
            return value
        return base + (value - base) / (1 + resistance / 100)

    elif field_name == "crit_rate":
        # 会心率：面板 / 2.45，上限 80%
        effective = value / (1 + resistance / 100)
        return min(effective, CRIT_RATE_CAP)

    elif field_name == "intent_rate":
        # 会意率：面板 / 2.45，上限 40%
        effective = value / (1 + resistance / 100)
        return min(effective, INTENT_RATE_CAP)

    return value


@dataclass(frozen=True)
class JudgmentOutcomeRates:
    """一次攻击的四种互斥判定结果及其计算中间值。"""

    white_precision: float
    white_crit: float
    white_intent: float
    precision: float
    judgment_crit: float
    judgment_intent: float
    precision_overflow: float
    crit_overflow: float
    intent_overflow: float
    crit_chance: float
    intent_chance: float
    crit: float
    intent: float
    normal: float
    scratch: float


def calculate_judgment_outcomes(
    attrs: CombatAttributes,
    resistance: float = THREE_RATE_RESISTANCE,
) -> JudgmentOutcomeRates:
    """按伤害机制计算最终会心、会意、普伤和擦伤率。

    公式中的判定三率就是面板黄字：这里先按等级抗性从当前白字得到黄字，
    直接会心/会意则不受抗性影响。正常范围内
    对应 ``docs/10-domain/01-yysls/03-damage-mechanics.md`` 的四条公式；当会心与
    会意之和溢出时按游戏的会意优先规则压缩会心，保证四种结果仍为
    互斥且总和为 100%。
    """

    def probability(value: float) -> float:
        return min(1.0, max(0.0, value))

    divisor = 1.0 + resistance / 100.0

    def white_overflow(value: float, cap: float, base: float = 0.0) -> float:
        """将黄字上限反推为白字门槛，再求超出的白字百分点。"""
        white_limit = base + (cap - base) * divisor
        return max(0.0, value - white_limit)

    precision = probability(apply_three_rate_resistance(
        "precision", attrs.precision, resistance,
    ))
    judgment_crit = probability(apply_three_rate_resistance(
        "crit_rate", attrs.crit_rate, resistance,
    ))
    judgment_intent = probability(apply_three_rate_resistance(
        "intent_rate", attrs.intent_rate, resistance,
    ))
    intent_chance = probability(
        judgment_intent + attrs.direct_intent
    )
    requested_crit = probability(
        judgment_crit + attrs.direct_crit
    )
    crit_chance = min(requested_crit, 1.0 - intent_chance)

    crit = precision * crit_chance
    intent = intent_chance
    scratch = (1.0 - precision) * (1.0 - intent_chance)
    normal = precision * (1.0 - intent_chance - crit_chance)
    return JudgmentOutcomeRates(
        white_precision=attrs.precision,
        white_crit=attrs.crit_rate,
        white_intent=attrs.intent_rate,
        precision=precision,
        judgment_crit=judgment_crit,
        judgment_intent=judgment_intent,
        precision_overflow=white_overflow(
            attrs.precision, 1.0, PRECISION_BASE / 100.0),
        crit_overflow=white_overflow(attrs.crit_rate, CRIT_RATE_CAP),
        intent_overflow=white_overflow(attrs.intent_rate, INTENT_RATE_CAP),
        crit_chance=crit_chance,
        intent_chance=intent_chance,
        crit=crit,
        intent=intent,
        normal=normal,
        scratch=scratch,
    )


def apply_bonus_resistance(
    value: float,
    base: float = 0.0,
    resistance: float = BONUS_RESISTANCE,
) -> float:
    """应用增效抗性

    生效值 = 基础值 + 装备值 / 1.15

    Args:
        value: 装备值（小数形式）
        base: 基础值（不受抗性影响）

    Returns:
        抗性后的生效值
    """
    return base + value / (1 + resistance / 100)


def apply_penetration_resistance(
    equipment_value: float,
    base: float = 0.0,
    resistance: float = BONUS_RESISTANCE,
) -> float:
    """应用穿透抗性

    穿透公式：生效 = 基础值 + 装备定音 / 1.15

    基础值不受抗性影响，只有装备定音部分需要计算抗性。

    Args:
        equipment_value: 装备定音提供的穿透值
        base: 基础值（从玩法配置读取，不受抗性影响）

    Returns:
        抗性后的生效值
    """
    return base + equipment_value / (1 + resistance / 100)


GONGJUE_AFFIX_TO_FIELD: dict[str, str] = {
    "会意率": "intent_rate",
    "会心率": "crit_rate",
    "精准率": "precision",
}
DEFAULT_GONGJUE_SETS: dict[str, dict[str, Any]] = {
    "会意": {"keywords": ["追影"], "effects": {"会意率": 0.5}},
    "精准": {"keywords": ["饮羽"], "effects": {"精准率": 0.5}},
    "会心": {"keywords": ["惊弦"], "effects": {"会心率": 0.5}},
    "拂沙": {"keywords": ["拂沙"], "effects": {"精准率": 0.25, "会心率": 0.25}},
    "照霜": {"keywords": ["照霜"], "effects": {"会心率": 0.25, "会意率": 0.25}},
}
GONGJUE_TYPES: tuple[str, ...] = tuple(DEFAULT_GONGJUE_SETS.keys())


def compute_gongjue_attrs(
    gongjue_type: str,
    equip_level: int,
    affix_caps_lookup,
    *,
    bonus_lookup=None,
    stat_bonuses_lookup=None,
) -> CombatAttributes:
    """按实际生效等级与套装效果比例计算弓玦属性。

    Args:
        gongjue_type: 弓玦套装名（如 "会意"/"精准"/"会心"/"拂沙"/"照霜"/""）
        equip_level: 弓玦实际生效等级
        affix_caps_lookup: 查询函数 (level, affix_name) -> {"cap": float} | None
        bonus_lookup: 兼容旧调用方的单值查询函数
        stat_bonuses_lookup: 套装多词条查询函数 (gongjue_type, level) -> {词条名: 百分数} | None
    """
    result = CombatAttributes()
    if not gongjue_type:
        return result

    if stat_bonuses_lookup is not None:
        bonuses = stat_bonuses_lookup(gongjue_type, equip_level)
        if not bonuses:
            return result
        for affix_name, pct in bonuses.items():
            field_name = GONGJUE_AFFIX_TO_FIELD.get(affix_name)
            if not field_name:
                continue
            setattr(result, field_name, getattr(result, field_name) + float(pct) / 100.0)
        return result

    entry = DEFAULT_GONGJUE_SETS.get(gongjue_type)
    if not entry:
        return result
    effects = entry["effects"]
    assert isinstance(effects, dict)
    for affix_name, ratio in effects.items():
        field_name = GONGJUE_AFFIX_TO_FIELD.get(affix_name)
        if not field_name:
            continue
        cap_data = affix_caps_lookup(equip_level, affix_name)
        bonus_pct: float | None = float(cap_data["cap"]) * float(ratio) if cap_data else None
        if bonus_pct is None and bonus_lookup is not None and len(effects) == 1:
            bonus_pct = bonus_lookup(gongjue_type, equip_level)
        if bonus_pct is None:
            logger.warning(f"弓玦属性计算：未找到 {affix_name} Lv{equip_level} 的词条上限")
            continue
        setattr(result, field_name, getattr(result, field_name) + bonus_pct / 100.0)
        setattr(result, field_name, getattr(result, field_name) + pct / 100.0)
    return result

def get_resistance_info(field_name: str) -> dict | None:
    """获取字段的抗性信息，无抗性返回 None

    Returns:
        {"type": "three_rate" | "penetration" | "bonus", "divisor": float, "base": float, "cap": float | None}
    """
    if field_name == "precision":
        return {
            "type": "three_rate",
            "divisor": THREE_RATE_DIVISOR,
            "base": PRECISION_BASE / 100,
            "cap": None,
            "desc": f"基础{PRECISION_BASE}% + 超出部分/{THREE_RATE_DIVISOR}"
        }
    elif field_name == "crit_rate":
        return {
            "type": "three_rate",
            "divisor": THREE_RATE_DIVISOR,
            "base": 0.0,
            "cap": CRIT_RATE_CAP,
            "desc": f"面板/{THREE_RATE_DIVISOR}，上限{CRIT_RATE_CAP*100:.0f}%"
        }
    elif field_name == "intent_rate":
        return {
            "type": "three_rate",
            "divisor": THREE_RATE_DIVISOR,
            "base": 0.0,
            "cap": INTENT_RATE_CAP,
            "desc": f"面板/{THREE_RATE_DIVISOR}，上限{INTENT_RATE_CAP*100:.0f}%"
        }
    elif field_name in PENETRATION_FIELDS:
        return {
            "type": "penetration",
            "divisor": BONUS_DIVISOR,
            "base": 0.0,  # 基础值需要从玩法数据获取
            "cap": None,
            "desc": f"基础值 + 装备值/{BONUS_DIVISOR}"
        }
    elif is_bonus_percent_field(field_name):
        return {
            "type": "bonus",
            "divisor": BONUS_DIVISOR,
            "base": 0.0,
            "cap": None,
            "desc": f"面板/{BONUS_DIVISOR}"
        }
    return None
