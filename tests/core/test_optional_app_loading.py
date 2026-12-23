"""Optional plugins must stay opt-in and need no public registry entry."""
from __future__ import annotations

import pytest

from lvjiang.runtime.plugins import (
    PluginHost,
    TelemetryDisclosure,
    load_core_plugins,
    order_plugins_by_dependencies,
    plan_plugins,
)
from tests.fake_plugin import (
    register_fake_plugin,
    use_plugin_host,
    write_fake_app_package,
)


def test_uninstalled_optional_app_has_clear_error():
    with pytest.raises(RuntimeError, match="missing_optional_app"):
        plan_plugins(["missing_optional_app"], explicit_specs=["missing_optional_app"], host=PluginHost())


def test_installed_optional_app_registers_by_spec(tmp_path):
    pkg = write_fake_app_package(tmp_path, "optional_demo")
    host = PluginHost()
    plan = plan_plugins(
        [f"optional_demo@{pkg}"],
        explicit_specs=["optional_demo"],
        host=host,
    )
    load_core_plugins(plan, host=host)
    assert host.app_ids() == ("optional_demo",)


def test_required_app_is_checked_before_any_registration(tmp_path):
    started: list[str] = []
    ext_pkg = write_fake_app_package(
        tmp_path,
        "extension",
        toml_body='requires = ["base"]\n\n[core.lifecycle]\non_startup = [".startup:run"]\n',
        extra_files={"startup.py": "CALLED = []\ndef run(): CALLED.append('started')\n"},
    )
    base_pkg = write_fake_app_package(tmp_path, "base")

    host = PluginHost()
    with pytest.raises(RuntimeError, match="base"):
        plan_plugins(
            [f"extension@{ext_pkg}"],
            explicit_specs=["extension"],
            host=host,
        )
    assert host.app_ids() == ()
    assert started == []

    plan = plan_plugins(
        [f"extension@{ext_pkg}", f"base@{base_pkg}"],
        explicit_specs=["extension", "base"],
        host=host,
    )
    load_core_plugins(plan, host=host)
    assert host.app_ids() == ("base", "extension")
    import importlib
    assert importlib.import_module("lvjiang.apps.extension.startup").CALLED == ["started"]


def test_order_plugins_by_dependencies_resolves_reverse_and_after_and_cycles():
    items = [
        {"id": "ext", "requires": ("base",), "after": ()},
        {"id": "addon", "requires": (), "after": ("ext", "missing_opt")},
        {"id": "base", "requires": (), "after": ()},
    ]
    ordered = order_plugins_by_dependencies(
        items,
        get_id=lambda item: item["id"],
        get_requires=lambda item: item["requires"],
        get_after=lambda item: item["after"],
    )
    assert [item["id"] for item in ordered] == ["base", "ext", "addon"]

    cycled = [
        {"id": "a", "requires": ("b",)},
        {"id": "b", "requires": ("a",)},
    ]
    with pytest.raises(RuntimeError, match="循环依赖"):
        order_plugins_by_dependencies(
            cycled,
            get_id=lambda item: item["id"],
            get_requires=lambda item: item["requires"],
        )


def test_control_action_conflict_is_rejected_and_catalog_lists_actions(monkeypatch):
    from lvjiang.runtime.control.runner import list_catalog

    def _ping(payload, *, stop_event, emit):
        return {"ok": True}

    host = use_plugin_host(monkeypatch, PluginHost())
    register_fake_plugin(
        host,
        plugin_id="alpha",
        configure_core=lambda ctx: ctx.control.register_action("ping", _ping, summary="检查服务存活"),
    )
    # 同插件幂等覆盖允许
    register_fake_plugin(
        host,
        plugin_id="alpha",
        configure_core=lambda ctx: ctx.control.register_action("ping", _ping, summary="检查服务存活"),
    )
    # 跨插件冲突必须报错
    with pytest.raises(RuntimeError, match="alpha"):
        register_fake_plugin(
            host,
            plugin_id="beta",
            configure_core=lambda ctx: ctx.control.register_action("ping", _ping, summary="冲突"),
        )

    catalog = list_catalog(kind="actions")
    assert catalog["ok"] is True
    assert catalog["actions"] == [{"name": "ping", "summary": "检查服务存活", "plugin_id": "alpha"}]


def test_telemetry_disclosure_translates_at_render_time(monkeypatch):
    from lvjiang import i18n
    from lvjiang.i18n import _translations
    from lvjiang.ui.notices.telemetry_consent_dialog import TelemetryConsentDialog

    monkeypatch.setitem(_translations, "调律数据", "Tuning Data")
    monkeypatch.setitem(_translations, "改进规则", "Improve rules")
    monkeypatch.setitem(_translations, "词条", "Affixes")
    monkeypatch.setitem(_translations, "账号", "Account")

    host = use_plugin_host(monkeypatch, PluginHost())
    register_fake_plugin(
        host,
        plugin_id="demo_app",
        name="示例插件",
        configure_core=lambda ctx: ctx.telemetry.add_disclosure(
            TelemetryDisclosure(
                title="调律数据",
                purpose="改进规则",
                collected=("词条",),
                excluded=("账号",),
            )
        ),
    )

    monkeypatch.setattr(i18n, "_current_language", "en_US")
    markdown = TelemetryConsentDialog._disclosure_markdown()
    assert "Tuning Data" in markdown
    assert "Improve rules" in markdown
    assert "Affixes" in markdown
    assert "Account" in markdown
