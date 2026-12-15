"""燕云十六声（YYSLS）v2 三阶段装配入口（核心能力与桌面 UI 分离）。"""
from __future__ import annotations

from ...runtime.plugins import (
    PluginContext,
    PluginUIContext,
    TabContribution,
    TelemetryDisclosure,
    WindowBranding,
)


def _history_channels():
    from .core.tuning_history.transfer import history_channels

    return history_channels()


def _reload_configuration() -> None:
    from .config.manager import reset_game_config
    from .config.session_node import reset_session_storage
    from .core.attr_model.manager import invalidate_attr_model_cache
    from .core.damage.manager import invalidate_damage_model_cache
    from .core.graduation.model_registry import invalidate_model_registry

    reset_game_config()
    reset_session_storage()
    invalidate_model_registry()
    invalidate_attr_model_cache()
    invalidate_damage_model_cache()


def _offline_session_files() -> tuple[str, ...]:
    from .config.session_node import DOCUMENT_FILES

    return tuple(f"yysls/{name}" for name in DOCUMENT_FILES.values())


def _build_tuning_tab(host):
    from .ui.tuning import TuningTab

    return TuningTab(host)


def _build_loadout_panel(host):
    from .ui.loadout import LoadoutPanel

    return LoadoutPanel(host)


def _build_tuning_management_tab(host):
    from .ui.tuning.management_widget import TuningManagementWidget

    return TuningManagementWidget()


def _build_menu(host, menubar):
    from .ui.menus import build_menu

    build_menu(host, menubar)


def _quality_stylesheet(tokens):
    from .ui.theme import equipment_quality_stylesheet

    return equipment_quality_stylesheet(tokens)


def register_core(ctx: PluginContext) -> None:
    """注册燕云插件核心能力（零 Qt 依赖）。"""
    ctx.workflows.register(
        "auto_tuning",
        "lvjiang.apps.yysls.workflows.implementations.auto_tuning.AutoTuningWorkflow",
    )
    for mod in (
        "lvjiang.apps.yysls.workflows.builtins.equipment",
        "lvjiang.apps.yysls.workflows.builtins.bag_funcs",
        "lvjiang.apps.yysls.workflows.builtins.equip_funcs",
        "lvjiang.apps.yysls.workflows.builtins.equipment_ingest",
        "lvjiang.apps.yysls.workflows.builtins.role_attr_ingest",
        "lvjiang.apps.yysls.workflows.builtins.game_attr",
    ):
        ctx.builtins.register_module(mod)

    ctx.profile_periods.register_module("lvjiang.apps.yysls.core.season_periods")
    ctx.telemetry.register_module("lvjiang.apps.yysls.telemetry.schemas")
    ctx.telemetry.register_module("lvjiang.apps.yysls.telemetry.history_source")
    ctx.telemetry.add_disclosure(
        TelemetryDisclosure(
            title="装备调律过程",
            purpose="用于改进律匠内置的调律规则",
            collected=(
                "装备部位、等级品阶、启用规则、初始词条、逐轮材料与产出、停止原因和最终评级",
            ),
            excluded=("游戏账号、角色名、装备名称、装备指纹、截图和日志",),
            schema_names=("yysls.tuning_session",),
            historical_upload_days=7,
        )
    )
    ctx.sync.register_module("lvjiang.apps.yysls.sync.documents")
    ctx.lifecycle.on_config_reload(_reload_configuration)
    ctx.offline.add_session_files(_offline_session_files)
    ctx.history.add_channels(_history_channels)


def register_ui(ui: PluginUIContext) -> None:
    """注册燕云插件桌面 UI（仅桌面端执行）。"""
    ui.set_branding(
        WindowBranding(
            title="律匠 - 燕云十六声装备调律工具",
            short_name="燕云十六声",
            priority=100,
        )
    )
    ui.add_left_tab(
        TabContribution(
            id="yysls.tuning",
            label="调律",
            builder=_build_tuning_tab,
            order=10,
        )
    )
    ui.add_right_tab(
        TabContribution(
            id="yysls.loadout",
            label="备战方案",
            builder=_build_loadout_panel,
            order=10,
        )
    )
    ui.add_right_tab(
        TabContribution(
            id="yysls.tuning_management",
            label="调律管理",
            builder=_build_tuning_management_tab,
            order=20,
        )
    )
    ui.add_menu_builder(_build_menu)
    ui.add_theme_stylesheet(_quality_stylesheet)
