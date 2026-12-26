"""向 core.config 声明燕云调律配置文件的版本化路径（保留原 yysls/ 路径兼容）。"""
from __future__ import annotations

from .....runtime.plugins.registrar import ConfigPolicyRegistrar


def register(cfg: ConfigPolicyRegistrar) -> None:
    """向配置策略注册器声明调律相关配置路径。"""
    cfg.versioned_file("yysls/tune_config.yaml")
    cfg.versioned_dir("yysls/tuning_rules", "*.yaml", depth=1)
    cfg.versioned_dir("yysls/base_groups", "*.yaml", depth=1)
