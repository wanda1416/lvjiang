"""yysls_tuning 插件注册、依赖顺序与与 yysls 隔离边界验证。"""
from __future__ import annotations

import pytest

from lvjiang.apps.yysls.core.graduation.rating_hook import (
    get_rating_provider,
    register_rating_provider,
    unregister_rating_provider,
)
from lvjiang.apps.yysls.ui import menus as yysls_menus
from lvjiang.runtime.plugins import (
    PluginHost,
    builtin_app_ids,
    discover_app_ids,
    discover_manifest,
    load_core_plugins,
    load_ui_plugins,
    plan_plugins,
    resolve_app_specs,
)


def test_yysls_tuning_is_discovered_builtin_app() -> None:
    assert "yysls_tuning" in builtin_app_ids()
    assert "yysls_tuning" in discover_app_ids()


def test_yysls_tuning_requires_yysls() -> None:
    manifest = discover_manifest("yysls_tuning")
    assert manifest is not None
    assert manifest.requires == ("yysls",)
    with pytest.raises(RuntimeError, match="yysls"):
        plan_plugins(["yysls_tuning"], explicit_specs=["yysls_tuning"], host=PluginHost())


def test_yysls_loads_cleanly_without_yysls_tuning() -> None:
    """只加载 yysls 不加载 yysls_tuning 时，不暴露任何调律标签页、工作流、历史通道或评级钩子。"""
    prev_provider = get_rating_provider()
    prev_opener = yysls_menus.get_tuning_rules_opener()
    unregister_rating_provider()
    yysls_menus.unregister_tuning_rules_opener()
    try:
        host = PluginHost()
        plan = plan_plugins(["yysls"], explicit_specs=["yysls"], host=host)
        load_core_plugins(plan, host=host)
        load_ui_plugins(plan, host=host)

        assert host.app_ids() == ("yysls",)
        assert [tab.id for tab in host.left_tabs()] == []
        assert [tab.id for tab in host.right_tabs()] == ["yysls.loadout"]
        assert "auto_tuning" not in host.workflows()
        assert host.telemetry_disclosures() == ()
        assert host.history_channel_factories() == ()
        assert get_rating_provider() is None
        assert yysls_menus.get_tuning_rules_opener() is None
    finally:
        if prev_provider is not None:
            register_rating_provider(prev_provider)
        if prev_opener is not None:
            yysls_menus.register_tuning_rules_opener(prev_opener)


def test_yysls_and_yysls_tuning_load_in_dependency_order() -> None:
    """加载 yysls + yysls_tuning 时按依赖顺序装载，补齐调律标签页、工作流与钩子。"""
    prev_provider = get_rating_provider()
    prev_opener = yysls_menus.get_tuning_rules_opener()
    unregister_rating_provider()
    yysls_menus.unregister_tuning_rules_opener()
    try:
        ordered = resolve_app_specs((), all_plugins=True)
        assert ordered.index("yysls") < ordered.index("yysls_tuning")

        host = PluginHost()
        plan = plan_plugins(
            ["yysls_tuning", "yysls"],
            explicit_specs=["yysls_tuning", "yysls"],
            host=host,
        )
        assert [item.id for item in plan.items] == ["yysls", "yysls_tuning"]
        load_core_plugins(plan, host=host)
        load_ui_plugins(plan, host=host)

        assert host.app_ids() == ("yysls", "yysls_tuning")
        assert [tab.id for tab in host.left_tabs()] == ["yysls_tuning.tuning"]
        assert [tab.id for tab in host.right_tabs()] == [
            "yysls.loadout",
            "yysls_tuning.tuning_management",
        ]
        assert "auto_tuning" in host.workflows()
        assert any(d.title == "装备调律过程" for d in host.telemetry_disclosures())
        channels = [
            ch
            for factory in host.history_channel_factories()
            for ch in factory()
        ]
        assert any(ch.key == "yysls.tuning" for ch in channels)

        assert get_rating_provider() is not None
        assert yysls_menus.get_tuning_rules_opener() is not None
    finally:
        if prev_provider is None:
            unregister_rating_provider()
        else:
            register_rating_provider(prev_provider)
        if prev_opener is None:
            yysls_menus.unregister_tuning_rules_opener()
        else:
            yysls_menus.register_tuning_rules_opener(prev_opener)
