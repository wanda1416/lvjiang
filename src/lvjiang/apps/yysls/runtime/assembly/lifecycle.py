"""插件生命周期接线：配置重载后统一失效配置单例与派生缓存。"""
from __future__ import annotations

from ...core.attr_model.manager import invalidate_attr_model_cache
from ...core.config.manager import reset_game_config
from ...core.config.session_node import reset_session_storage
from ...core.damage.manager import invalidate_damage_model_cache
from ...core.graduation.model_registry import invalidate_model_registry


def reload_configuration() -> None:
    """重载燕云配置与派生模型缓存（由插件生命周期 on_config_reload 触发）。"""
    reset_game_config()
    reset_session_storage()
    invalidate_model_registry()
    invalidate_attr_model_cache()
    invalidate_damage_model_cache()
