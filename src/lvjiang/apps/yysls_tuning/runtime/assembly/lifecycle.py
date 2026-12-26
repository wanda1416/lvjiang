"""燕云调律插件生命周期接线：历史库迁移 + 向 yysls 注册评级与调律配置菜单钩子。"""
from __future__ import annotations

from ...core.evaluator.rating_provider import register_default_rating_provider
from ...core.tuning_history.repository import migrate_legacy_tuning_history_db
from ...core.tuning_rules.manager import reset_tuning_managers


def _open_tuning_rules_dialog(host) -> None:
    from ...ui.tune_settings import TuningRulesDialog

    dialog = TuningRulesDialog(parent=host)
    dialog.exec()


def _register_ui_hooks() -> None:
    """仅在桌面 UI 可用时注册「调律配置」菜单弹窗回调（无 PyQt6 的 headless/ondevice 跳过）。"""
    try:
        from lvjiang.apps.yysls.ui.menus import register_tuning_rules_opener
    except ImportError:
        return
    register_tuning_rules_opener(_open_tuning_rules_dialog)


def startup() -> None:
    """燕云调律插件启动钩子。"""
    migrate_legacy_tuning_history_db()
    register_default_rating_provider()
    _register_ui_hooks()


def reload_configuration() -> None:
    """重载燕云调律配置与规则缓存（由插件生命周期 on_config_reload 触发）。"""
    reset_tuning_managers()
