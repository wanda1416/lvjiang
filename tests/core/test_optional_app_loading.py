"""Optional plugins must stay opt-in and need no public registry entry."""

import sys
from types import ModuleType

import pytest

from lvjiang.runtime.plugins import AppHooks, load_app, register_hooks


def test_uninstalled_optional_app_has_clear_error():
    with pytest.raises(KeyError, match="未安装"):
        load_app("missing_optional_app")


def test_installed_optional_app_registers_by_module_name(monkeypatch):
    module = ModuleType("lvjiang.apps.optional_demo")
    module.hooks = AppHooks(id="optional_demo")
    monkeypatch.setitem(sys.modules, module.__name__, module)

    registry = {}
    register_hooks(load_app("optional_demo"), registry)

    assert registry["app_ids"] == ["optional_demo"]


def test_required_app_is_checked_before_any_registration():
    callbacks = []
    hooks = AppHooks(
        id="extension",
        requires_app_ids=("base",),
        startup_callbacks=[lambda: callbacks.append("started")],
    )
    registry = {}

    with pytest.raises(RuntimeError, match="base"):
        register_hooks(hooks, registry)

    assert registry == {}
    assert callbacks == []

    register_hooks(AppHooks(id="base"), registry)
    register_hooks(hooks, registry)
    assert registry["app_ids"] == ["base", "extension"]
    assert callbacks == ["started"]


def test_order_plugins_by_dependencies_resolves_reverse_and_after_and_cycles():
    from lvjiang.runtime.plugins import order_plugins_by_dependencies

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
    from lvjiang.runtime import plugins as plugin_mod
    from lvjiang.runtime.control.runner import list_catalog

    def _ping(payload, *, stop_event, emit):
        """检查服务存活"""
        return {"ok": True}

    registry: dict = {}
    register_hooks(AppHooks(id="alpha", control_action_handlers={"ping": _ping}), registry)
    # 同插件幂等覆盖允许
    register_hooks(AppHooks(id="alpha", control_action_handlers={"ping": _ping}), registry)
    # 跨插件冲突必须报错
    with pytest.raises(RuntimeError, match="alpha"):
        register_hooks(AppHooks(id="beta", control_action_handlers={"ping": _ping}), registry)

    monkeypatch.setattr(plugin_mod, "_GLOBAL_REGISTRY", registry)
    catalog = list_catalog(kind="actions")
    assert catalog["ok"] is True
    assert catalog["actions"] == [{"name": "ping", "summary": "检查服务存活", "plugin_id": "alpha"}]


def test_telemetry_disclosure_translates_at_render_time(monkeypatch):
    from lvjiang.i18n import _translations
    from lvjiang.runtime.plugins import AppHooks, PluginHost, TelemetryDisclosure
    from lvjiang.ui.notices.telemetry_consent_dialog import TelemetryConsentDialog
    from tests.fake_plugin import use_plugin_host

    monkeypatch.setitem(_translations, "调律数据", "Tuning Data")
    monkeypatch.setitem(_translations, "改进规则", "Improve rules")
    monkeypatch.setitem(_translations, "词条", "Affixes")
    monkeypatch.setitem(_translations, "账号", "Account")

    # 对话框优先读插件宿主，必须隔离宿主本身；只替换兼容注册表会被同一进程里
    # 其它用例真实加载的插件（如 yysls 的披露声明）覆盖。
    host = use_plugin_host(monkeypatch, PluginHost())
    host.register_legacy_hooks(AppHooks(
        id="demo_app",
        name="示例插件",
        telemetry_disclosures=[
            TelemetryDisclosure(
                title="调律数据",
                purpose="改进规则",
                collected=("词条",),
                excluded=("账号",),
            )
        ],
    ))

    from lvjiang import i18n
    monkeypatch.setattr(i18n, "_current_language", "en_US")
    markdown = TelemetryConsentDialog._disclosure_markdown()
    assert "Tuning Data" in markdown
    assert "Improve rules" in markdown
    assert "Affixes" in markdown
    assert "Account" in markdown
