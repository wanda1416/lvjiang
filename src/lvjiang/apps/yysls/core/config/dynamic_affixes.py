"""动态属攻词条原语（基础配置层共享词汇，供配置/备战/调律共同引用）。

将动态属攻常量与归类/展开函数下沉到 ``core.config``，避免 ``core.config``、
``core.loadout`` 及游戏配置 UI 反向依赖 ``core.tuning_rules``。
"""
from __future__ import annotations

# 属性攻击词组类别（玩法属性候选 + 属攻→无相等价的数据源）
ATTR_ATTACK_CATEGORY = "属性攻击"
# 通用属性（其属攻即无相攻击，混搭流玩法不做动态归类）
GENERIC_ATTR = "通用"

# 动态词条（跨属性泛化词汇，非 attributes.yaml 真实词条）：判定与配装时按
# 玩法属性把装备上的具体属攻归类为 本属（=该属性）/外属（=其余属性，多对一），
# 大/小对齐词组内声明序（最大↔大、最小↔小）
DYNAMIC_AFFIXES = (
    "最大本属攻击",
    "最小本属攻击",
    "最大外属攻击",
    "最小外属攻击",
)
# 动态词条在词条选择器中的归属分类名（与属攻类并列，不入 game_config 归属体系）
DYNAMIC_CATEGORY = "动态类"


def dynamic_affix_map(
    attr: str,
    *,
    game_config=None,
    weapon: bool = False,
) -> dict[str, str]:
    """属攻→动态词条归类映射：玩法属性 attr 视角下的额外身份

    attr 的最大/最小属攻 → 最大/最小本属攻击，其余属性的最大/
    最小属攻 → 最大/最小外属攻击（多对一）；判定时装备词条同时
    以字面名与归类名参与匹配（双重身份，非破坏性改写）。attr 为
    通用/空/未知时返回空 dict（不归类，规则中的动态词条永不匹配）。
    大/小按属性攻击词组内声明序位置对齐（第 1 个=最大、第 2 个=
    最小）。无相归为本属；weapon=True 时只返回无相映射，武器没有外属。
    """
    if not attr or attr == GENERIC_ATTR:
        return {}
    from .manager import get_game_config

    groups = (game_config or get_game_config()).get_alias_groups(ATTR_ATTACK_CATEGORY)
    if attr not in groups:
        return {}
    mapping: dict[str, str] = {}
    for name, names in groups.items():
        if weapon and name != GENERIC_ATTR:
            continue
        big, small = (
            DYNAMIC_AFFIXES[0:2]
            if name in (attr, GENERIC_ATTR)
            else DYNAMIC_AFFIXES[2:4]
        )
        for i, s in enumerate(names[:2]):
            mapping[s] = big if i == 0 else small
    return mapping


def expand_affix_names(
    names: list[str],
    physical: list[str],
    aliases: dict[str, str],
) -> list[str]:
    """按配置优先级展开真实候选；去重但不把动态身份写入装备。"""
    result: list[str] = []
    for name in names:
        for candidate in physical:
            if candidate == name or aliases.get(candidate) == name:
                if candidate not in result:
                    result.append(candidate)
    return result
