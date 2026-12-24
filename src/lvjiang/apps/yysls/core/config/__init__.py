"""燕云游戏配置模块

统一管理燕云游戏配置。

数据来源：
- config/system/yysls/game_config/（七份领域配置）
"""

from .constants import (
    AFFIX_CATEGORY_NAMES,
    BASE_ATTR_PARTS,
    EQUIP_PART_NAMES,
    POOL_DINGYIN,
    POOL_NORMAL,
    WUXUE_CATEGORY,
    normalize_equip_part,
)
from .manager import (
    GameConfigManager,
    derive_chengyin_cap,
    get_game_config,
    validate_season_configs,
)
from .models import AttrRange, LevelConfig, LevelRule, SeasonConfig, TuningStoneRule

__all__ = [
    # 游戏配置常量
    "AFFIX_CATEGORY_NAMES",
    "BASE_ATTR_PARTS",
    "EQUIP_PART_NAMES",
    "POOL_DINGYIN",
    "POOL_NORMAL",
    "WUXUE_CATEGORY",
    "normalize_equip_part",
    # 游戏配置模型
    "AttrRange",
    "LevelConfig",
    "LevelRule",
    "SeasonConfig",
    "TuningStoneRule",
    # 游戏配置管理器
    "GameConfigManager",
    "get_game_config",
    "validate_season_configs",
    "derive_chengyin_cap",
]
