"""yysls_story 作为内置插件的注册声明：随包发现、依赖顺序与失败边界。"""

from __future__ import annotations

import pytest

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


def test_yysls_story_is_a_discovered_builtin_app():
    assert "yysls_story" in builtin_app_ids()
    assert "yysls_story" in discover_app_ids()


def test_story_requires_yysls_and_rejects_standalone_registration():
    """单独加载 yysls_story 必须在规划期报错，而不是进入半工作状态。"""
    manifest = discover_manifest("yysls_story")
    assert manifest is not None
    assert manifest.requires == ("yysls",)
    with pytest.raises(RuntimeError, match="yysls"):
        plan_plugins(["yysls_story"], explicit_specs=["yysls_story"], host=PluginHost())


def test_story_registers_after_yysls():
    """依赖满足时正常注册；菜单/builtin/config_policy/startup 声明齐备。"""
    manifest = discover_manifest("yysls_story")
    assert manifest is not None
    assert "lvjiang.apps.yysls_story.workflows.builtins" in manifest.core.builtin_modules
    assert any(d.path == "yysls_story/auto_plot" for d in manifest.config_policy.versioned_dirs)
    assert manifest.core.on_startup
    assert manifest.ui.menu_builders


def test_discovery_order_puts_yysls_before_story():
    """默认扫描（--all-plugins / dev --all）的顺序天然满足依赖：yysls 在前。"""
    ordered = resolve_app_specs((), all_plugins=True)
    assert ordered.index("yysls") < ordered.index("yysls_story")


def test_builtin_yysls_and_story_declarative_assembly_in_isolated_host():
    host = PluginHost()
    plan = plan_plugins(
        ["yysls_story", "yysls"],
        explicit_specs=["yysls_story", "yysls"],
        host=host,
    )
    assert [item.id for item in plan.items] == ["yysls", "yysls_story"]
    load_core_plugins(plan, host=host)
    load_ui_plugins(plan, host=host)

    assert host.app_ids() == ("yysls", "yysls_story")
    assert host.brandings()
    assert host.brandings()[0].priority == 100
    assert [t.id for t in host.left_tabs()] == ["yysls.tuning"]
    assert [t.id for t in host.right_tabs()] == [
        "yysls.loadout",
        "yysls.tuning_management",
    ]
