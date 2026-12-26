"""yysls_linger 作为内置插件的注册声明：随包发现、依赖顺序与数据契约。"""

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


def test_yysls_linger_is_a_discovered_builtin_app():
    assert "yysls_linger" in builtin_app_ids()
    assert "yysls_linger" in discover_app_ids()


def test_linger_requires_yysls_and_rejects_standalone_registration():
    """单独加载 yysls_linger 必须在规划期报错，确保菜单宿主燕云已就位。"""
    manifest = discover_manifest("yysls_linger")
    assert manifest is not None
    assert manifest.requires == ("yysls",)
    with pytest.raises(RuntimeError, match="yysls"):
        plan_plugins(["yysls_linger"], explicit_specs=["yysls_linger"], host=PluginHost())


def test_linger_registers_config_policy_sync_and_menu():
    """配置策略、文档同步与菜单构建声明齐备。"""
    manifest = discover_manifest("yysls_linger")
    assert manifest is not None
    assert manifest.entrypoints.config_policy == "lvjiang.apps.yysls_linger.runtime.assembly.config_policy:register"
    assert "lvjiang.apps.yysls_linger.runtime.assembly.sync_documents" in manifest.core.sync_document_modules
    assert "lvjiang.apps.yysls_linger.ui.menu:build_menu" in manifest.ui.menu_builders


def test_discovery_order_puts_yysls_before_linger():
    """默认扫描（--all-plugins / dev --all）的顺序天然满足依赖：yysls 在前。"""
    ordered = resolve_app_specs((), all_plugins=True)
    assert ordered.index("yysls") < ordered.index("yysls_linger")


def test_builtin_yysls_and_linger_declarative_assembly_in_isolated_host():
    host = PluginHost()
    plan = plan_plugins(
        ["yysls_linger", "yysls"],
        explicit_specs=["yysls_linger", "yysls"],
        host=host,
    )
    assert [item.id for item in plan.items] == ["yysls", "yysls_linger"]
    load_core_plugins(plan, host=host)
    load_ui_plugins(plan, host=host)

    assert host.app_ids() == ("yysls", "yysls_linger")
    assert len(host.menu_builders()) == 2
