"""插件生命周期接线：启动期数据迁移与配置重载缓存失效。"""
from __future__ import annotations

from ...core.attr_model.manager import invalidate_attr_model_cache
from ...core.config.manager import reset_game_config
from ...core.config.session_node import reset_session_storage
from ...core.damage.manager import invalidate_damage_model_cache
from ...core.graduation.model_registry import invalidate_model_registry
from ...core.tuning_history.repository import migrate_legacy_tuning_history_db


def _open_tuning_rules_dialog(host) -> None:
    from ...ui.tune_settings import TuningRulesDialog

    dialog = TuningRulesDialog(parent=host)
    dialog.exec()


def startup() -> None:
    """燕云插件启动钩子：数据迁移与默认调律扩展钩子注册。"""
    from ...core.evaluator.rating_provider import register_default_rating_provider
    from ...ui.menus import register_tuning_rules_opener

    migrate_legacy_tuning_history_db()
    register_default_rating_provider()
    register_tuning_rules_opener(_open_tuning_rules_dialog)
def reload_configuration() -> None:
    """重载燕云配置与派生模型缓存（由插件生命周期 on_config_reload 触发）。"""
    reset_game_config()
    reset_session_storage()
    invalidate_model_registry()
    invalidate_attr_model_cache()
    invalidate_damage_model_cache()
