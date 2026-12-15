"""向 core.config 声明燕云配置文件的合并策略与版本化目录。

core.config 是通用引擎模块，不认识游戏领域词汇。`weapon_types` 的条目身份、
`yysls/tuning_rules/` 的加载与校验类型，都是纯燕云业务知识，不该写进
`core/config/` 的常量表。

本模块经 `AppHooks.config_policy_modules`「import 即注册」触发（同
`builtin_modules`/`telemetry_modules` 的约定，见 `apps/yysls/__init__.py`），
在插件加载时把这些声明登记到 resolver 里；import 之外不做任何事。
"""
from __future__ import annotations

from ....runtime.plugins.registrar import ConfigPolicyRegistrar
from ..core.linger.catalog import LINGER_FILE
from .builds import GEAR_SETS_DIR
from .game_config_files import GAME_CONFIG_FILES


def register(cfg: ConfigPolicyRegistrar) -> None:
    """向配置策略注册器声明燕云配置文件的合并策略与版本化目录。"""
    # 游戏配置的三张受保护列表：系统条目不允许被移除，但可以改值、
    # 可以新增；身份字段用于在 local 存了不完整列表时补回缺失的系统条目。
    cfg.protect_list("yysls/game_config/equipment.yaml", {
        "weapon_types": "name",
    })
    cfg.protect_list("yysls/game_config/seasons.yaml", {
        "level_configs": "level",
        "season_configs": "season_number",
    })
    cfg.registry_list(LINGER_FILE, ("*.items",), identity={"*.items": "id"})

    for game_config_file in GAME_CONFIG_FILES:
        cfg.versioned_file(game_config_file)
    cfg.versioned_file("yysls/tune_config.yaml")
    cfg.versioned_dir(GEAR_SETS_DIR, "*.yaml", depth=1)
    cfg.versioned_dir("yysls/tuning_rules", "*.yaml", depth=1)
    cfg.versioned_dir("yysls/base_groups", "*.yaml", depth=1)
    cfg.versioned_file(LINGER_FILE)
    cfg.versioned_dir("yysls/graduation", "*.json", depth=2)
    cfg.versioned_dir("yysls/base_attributes", "*.yaml", depth=1)


register(ConfigPolicyRegistrar("yysls"))
