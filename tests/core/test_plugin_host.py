"""PluginHost 强类型契约、归属追踪与事务回滚回归。"""
from __future__ import annotations

import pytest

from lvjiang.runtime.plugins import (
    PLUGIN_API_VERSION,
    LoadedPlugin,
    PluginContext,
    PluginHost,
    PluginUIContext,
    TabContribution,
    WindowBranding,
)
from lvjiang.runtime.plugins.registrar import PluginContributionBuffer


def test_plugin_host_supports_capabilities_and_idempotent_reregistration():
    host = PluginHost()
    assert host.supports("window_branding")
    assert host.supports("tab_id")
    assert not host.supports("nonexistent_capability")

    for _ in range(2):
        buf = PluginContributionBuffer(plugin_id="alpha")
        ctx = PluginContext("alpha", buf, host.capabilities)
        ui = PluginUIContext("alpha", buf, host.capabilities)
        assert ctx.supports("window_branding")
        assert ui.supports("window_lifecycle")

        ctx.control.register_action(
            "alpha_ping",
            lambda _payload, **_kw: {"ok": True},
            summary="探测",
        )
        ui.set_branding(WindowBranding(title="示例标题", priority=50))
        ui.add_left_tab(TabContribution(id="alpha.tab", label="页签", builder=lambda _h: None, order=10))
        ui.on_window_ready(lambda _w: None)
        ui.on_window_closing(lambda: None)
        ui.on_window_cleanup(lambda: None)
        host.commit_buffer(
            buf,
            LoadedPlugin(id="alpha", name="Alpha", version="1.0.0", source="test", api_version=PLUGIN_API_VERSION),
        )

    assert host.app_ids() == ("alpha",)
    assert len(host.left_tabs()) == 1
    assert len(host.window_ready_callbacks()) == 1
    assert len(host.window_close_guards()) == 1
    assert len(host.window_cleanup_callbacks()) == 1
    assert host.control_action("alpha_ping") is not None
    assert host.control_action("alpha_ping").summary == "探测"


def test_plugin_host_rolls_back_atomically_on_failure():
    host = PluginHost()

    buf = PluginContributionBuffer(plugin_id="broken")
    ctx = PluginContext("broken", buf, host.capabilities)
    ctx.control.register_action("broken_act", lambda _p, **_k: {"ok": True})
    ctx.profile_periods.register_module("nonexistent.module.that.does.not.exist")

    with pytest.raises(ModuleNotFoundError):
        host.commit_buffer(
            buf,
            LoadedPlugin(id="broken", name="Broken", version="1.0.0", source="test", api_version=2),
        )

    assert host.app_ids() == ()
    assert host.control_action("broken_act") is None


def test_plugin_host_rejects_cross_plugin_tab_and_action_conflicts():
    host = PluginHost()
    first_buf = PluginContributionBuffer(plugin_id="first")
    PluginContext("first", first_buf).control.register_action(
        "shared_act", lambda _p, **_k: {"ok": True}
    )
    host.commit_buffer(
        first_buf, LoadedPlugin(id="first", name="First", version="1.0.0", source="test", api_version=2)
    )

    second_buf = PluginContributionBuffer(plugin_id="second")
    PluginContext("second", second_buf).control.register_action(
        "shared_act", lambda _p, **_k: {"ok": True}
    )
    with pytest.raises(RuntimeError, match="first"):
        host.commit_buffer(
            second_buf, LoadedPlugin(id="second", name="Second", version="1.0.0", source="test", api_version=2)
        )

    buf1 = PluginContributionBuffer(plugin_id="p1")
    PluginUIContext("p1", buf1).add_left_tab(
        TabContribution(id="dup.tab", label="A", builder=lambda _h: None)
    )
    host.commit_buffer(buf1, LoadedPlugin(id="p1", name="P1", version="1.0.0", source="test", api_version=2))

    buf2 = PluginContributionBuffer(plugin_id="p2")
    PluginUIContext("p2", buf2).add_left_tab(
        TabContribution(id="dup.tab", label="B", builder=lambda _h: None)
    )
    with pytest.raises(RuntimeError, match="p1"):
        host.commit_buffer(buf2, LoadedPlugin(id="p2", name="P2", version="1.0.0", source="test", api_version=2))
