"""PluginManifest 解析、版本门禁、三阶段装配与故障隔离回归。"""
from __future__ import annotations

import importlib.abc
import sys
import zipfile
from pathlib import Path

from lvjiang import i18n
from lvjiang.runtime import plugins as plugin_mod
from lvjiang.runtime.plugins import (
    PluginHost,
    check_manifest_compatibility,
    discover_manifest,
    load_config_policies,
    load_core_plugins,
    load_ui_plugins,
    parse_manifest_toml,
    plan_plugins,
    preload_plugin_i18n,
)


def _write_v2_plugin(
    root: Path,
    name: str,
    *,
    requires: tuple[str, ...] = (),
    after: tuple[str, ...] = (),
    plugin_api: int = 2,
    min_host_version: str = "",
    environments: tuple[str, ...] = ("desktop", "headless", "ondevice"),
    with_i18n: bool = False,
    with_ui_pyqt: bool = False,
) -> Path:
    pkg = root / name
    pkg.mkdir(parents=True, exist_ok=True)
    req_list = ", ".join(f'"{r}"' for r in requires)
    after_list = ", ".join(f'"{a}"' for a in after)
    env_list = ", ".join(f'"{e}"' for e in environments)
    i18n_line = 'i18n_dir = "i18n"\n' if with_i18n else ""
    min_host_line = f'min_host_version = "{min_host_version}"\n' if min_host_version else ""

    (pkg / "plugin.toml").write_text(
        f'schema_version = 1\n'
        f'id = "{name}"\n'
        f'name = "插件{name}"\n'
        f'version = "1.2.0"\n'
        f'plugin_api = {plugin_api}\n'
        f'{min_host_line}'
        f'requires = [{req_list}]\n'
        f'after = [{after_list}]\n'
        f'environments = [{env_list}]\n'
        f'{i18n_line}\n'
        f'[entrypoints]\n'
        f'config_policy = "lvjiang.apps.{name}.policy:register"\n'
        f'core = "lvjiang.apps.{name}.core_ep:register_core"\n'
        f'ui = "lvjiang.apps.{name}.ui_ep:register_ui"\n',
        encoding="utf-8",
    )
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "policy.py").write_text(
        "POLICY_LOADED = True\n"
        "def register(cfg):\n"
        f"    cfg.versioned_dir('{name}/rules', '*.yaml')\n",
        encoding="utf-8",
    )
    (pkg / "core_ep.py").write_text(
        "from lvjiang.i18n import tr\n"
        "CORE_LOADED = True\n"
        "TR_AT_CORE = None\n"
        "def register_core(ctx):\n"
        "    global TR_AT_CORE\n"
        "    TR_AT_CORE = tr('示例词条')\n"
        f"    ctx.control.register_action('{name}_act', lambda _p, **_k: {{'ok': True}}, summary='动作')\n",
        encoding="utf-8",
    )
    ui_import = "import PyQt6\n" if with_ui_pyqt else ""
    (pkg / "ui_ep.py").write_text(
        f"{ui_import}"
        "from lvjiang.runtime.plugins import WindowBranding\n"
        "def register_ui(ui):\n"
        f"    ui.set_branding(WindowBranding(title='标题-{name}', priority=10))\n",
        encoding="utf-8",
    )
    if with_i18n:
        (pkg / "i18n").mkdir(exist_ok=True)
        (pkg / "i18n" / "zh_CN.yaml").write_text("demo: 示例词条\n", encoding="utf-8")
        (pkg / "i18n" / "en_US.yaml").write_text("demo: Sample Entry\n", encoding="utf-8")
    return pkg


def _cleanup_modules(name: str) -> None:
    for mod in list(sys.modules):
        if mod == f"lvjiang.apps.{name}" or mod.startswith(f"lvjiang.apps.{name}."):
            sys.modules.pop(mod, None)


def test_parse_manifest_toml_and_compatibility_gates():
    manifest = parse_manifest_toml(
        'schema_version = 1\nid = "demo"\nplugin_api = 99\nmin_host_version = "99.0.0"\n'
    )
    assert "plugin_api=99" in (check_manifest_compatibility(manifest, host_version="0.15.28") or "")

    manifest_host = parse_manifest_toml(
        'schema_version = 1\nid = "demo"\nplugin_api = 2\nmin_host_version = "99.0.0"\n'
    )
    assert "99.0.0" in (check_manifest_compatibility(manifest_host, host_version="0.15.28") or "")
    assert "99.0.0" in (check_manifest_compatibility(manifest_host, host_version="0.15.28") or "")
    assert check_manifest_compatibility(manifest_host, host_version="0.0.0.dev0") is None


def test_parse_manifest_toml_python310_fallback(monkeypatch):
    monkeypatch.setitem(sys.modules, "tomllib", None)

    sample = """
    # 插件清单示例
    schema_version = 1
    id = "demo_310"
    name = "示例插件 # 保留引号内井号"
    version = "1.2.3"
    plugin_api = 2
    environments = [
        "desktop",
        "ondevice", # 行尾注释
    ]
    requires = ["core_a"]

    [entrypoints]
    core = "lvjiang.apps.demo_310.plugin:register_core"
    ui = "lvjiang.apps.demo_310.plugin:register_ui"
    """
    manifest = parse_manifest_toml(sample, source="builtin")
    assert manifest.id == "demo_310"
    assert manifest.name == "示例插件 # 保留引号内井号"
    assert manifest.version == "1.2.3"
    assert manifest.plugin_api == 2
    assert manifest.environments == ("desktop", "ondevice")
    assert manifest.requires == ("core_a",)
    assert manifest.entrypoints.core == "lvjiang.apps.demo_310.plugin:register_core"
    assert manifest.entrypoints.ui == "lvjiang.apps.demo_310.plugin:register_ui"


def test_zip_manifest_discovery_and_i18n_preloaded_before_core(tmp_path, monkeypatch):
    src_dir = tmp_path / "src"
    _write_v2_plugin(src_dir, "zip_v2", with_i18n=True)
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    archive = plugins_dir / "zip_v2.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        for file_path in src_dir.rglob("*"):
            if file_path.is_file():
                bundle.write(file_path, file_path.relative_to(src_dir).as_posix())

    monkeypatch.setattr(plugin_mod, "_DEFAULT_PLUGINS_ROOT", plugins_dir)
    monkeypatch.setattr(i18n, "_current_language", "en_US")
    monkeypatch.setattr(i18n, "_translations", dict(i18n._translations))
    monkeypatch.setattr(i18n, "_loaded_app_i18n", set(i18n._loaded_app_i18n))

    host = PluginHost()
    try:
        manifest = discover_manifest("zip_v2")
        assert manifest is not None
        assert manifest.source == "external_zip"

        plan = plan_plugins(["zip_v2"], explicit_specs=["zip_v2"], host=host)
        preload_plugin_i18n(plan)
        load_core_plugins(plan, host=host)

        import importlib
        core_mod = importlib.import_module("lvjiang.apps.zip_v2.core_ep")
        assert core_mod.TR_AT_CORE == "Sample Entry"
    finally:
        _cleanup_modules("zip_v2")


def test_manifest_without_config_policy_does_not_import_plugin_code(tmp_path):
    """有清单但没有 config_policy 的插件在策略阶段不导入插件代码。"""
    pkg = tmp_path / "nocfg"
    pkg.mkdir()
    (pkg / "plugin.toml").write_text(
        'schema_version = 2\n'
        'id = "nocfg"\n'
        'version = "1.0.0"\n'
        'plugin_api = 2\n'
        "\n"
        "[entrypoints]\n"
        'core = ".plugin:register_core"\n',
        encoding="utf-8",
    )
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    try:
        load_config_policies([f"nocfg@{pkg}"])
        assert "lvjiang.apps.nocfg" not in sys.modules
        assert "lvjiang.apps.nocfg.plugin" not in sys.modules
    finally:
        _cleanup_modules("nocfg")


def test_config_policy_stage_does_not_import_core_or_ui(tmp_path):
    pkg = _write_v2_plugin(tmp_path, "cfg_only", with_ui_pyqt=True)
    try:
        load_config_policies([f"cfg_only@{pkg}"])
        assert "lvjiang.apps.cfg_only.policy" in sys.modules
        assert "lvjiang.apps.cfg_only.core_ep" not in sys.modules
        assert "lvjiang.apps.cfg_only.ui_ep" not in sys.modules
    finally:
        _cleanup_modules("cfg_only")


def test_headless_environment_never_imports_ui_entrypoint(tmp_path, monkeypatch):
    pkg = _write_v2_plugin(tmp_path, "no_qt_env", with_ui_pyqt=True)
    host = PluginHost()

    class _BlockPyQt6(importlib.abc.MetaPathFinder):
        def find_spec(self, fullname, path=None, target=None):
            if fullname == "PyQt6" or fullname.startswith("PyQt6."):
                raise ModuleNotFoundError("blocked", name="PyQt6")
            return None

    finder = _BlockPyQt6()
    sys.meta_path.insert(0, finder)
    try:
        plan = plan_plugins([f"no_qt_env@{pkg}"], explicit_specs=["no_qt_env"], environment="ondevice", host=host)
        load_core_plugins(plan, host=host)
        assert host.app_ids() == ("no_qt_env",)
        assert "lvjiang.apps.no_qt_env.ui_ep" not in sys.modules
    finally:
        sys.meta_path.remove(finder)
        _cleanup_modules("no_qt_env")


def test_auto_discovery_isolates_incompatible_and_dependent_plugins(tmp_path):
    bad_pkg = _write_v2_plugin(tmp_path, "bad_api", plugin_api=99)
    dep_pkg = _write_v2_plugin(tmp_path, "dep_bad", requires=("bad_api",))
    good_pkg = _write_v2_plugin(tmp_path, "good_v2")

    host = PluginHost()
    try:
        plan = plan_plugins(
            [f"dep_bad@{dep_pkg}", f"bad_api@{bad_pkg}", f"good_v2@{good_pkg}"],
            explicit_specs=(),
            strict_explicit=True,
            host=host,
        )
        load_core_plugins(plan, host=host, strict_explicit=False)
        assert host.app_ids() == ("good_v2",)
        failed_ids = {f.plugin_id for f in host.failed_plugins()}
        assert {"bad_api", "dep_bad"} <= failed_ids
    finally:
        for name in ("bad_api", "dep_bad", "good_v2"):
            _cleanup_modules(name)


def test_requires_and_after_topological_order_in_v2_plan(tmp_path):
    base_pkg = _write_v2_plugin(tmp_path, "demo_base")
    ext_pkg = _write_v2_plugin(tmp_path, "demo_ext", requires=("demo_base",))
    addon_pkg = _write_v2_plugin(tmp_path, "demo_addon", after=("demo_ext",))

    host = PluginHost()
    try:
        plan = plan_plugins(
            [f"demo_addon@{addon_pkg}", f"demo_ext@{ext_pkg}", f"demo_base@{base_pkg}"],
            explicit_specs=["demo_addon", "demo_ext", "demo_base"],
            host=host,
        )
        assert [item.id for item in plan.items] == ["demo_base", "demo_ext", "demo_addon"]
        load_core_plugins(plan, host=host)
        load_ui_plugins(plan, host=host)
        assert host.app_ids() == ("demo_base", "demo_ext", "demo_addon")
        assert len(host.brandings()) == 3
    finally:
        for name in ("demo_base", "demo_ext", "demo_addon"):
            _cleanup_modules(name)


def test_declarative_toml_full_pipeline_and_escape_hatch_composition(tmp_path):
    """声明式 plugin.toml 完整驱动 config_policy/core/ui，并可与 [entrypoints] 逃生舱叠加。"""
    pkg = tmp_path / "decl_demo"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "actions.py").write_text(
        "def ping(payload=None, **_kwargs):\n"
        "    return {'ok': True, 'pong': True}\n",
        encoding="utf-8",
    )
    (pkg / "ui_mod.py").write_text(
        "IMPORTED = True\n"
        "def build_tab(host):\n"
        "    return ('tab', host)\n",
        encoding="utf-8",
    )
    (pkg / "extra.py").write_text(
        "def register_core(ctx):\n"
        "    ctx.control.register_action('decl_extra', lambda _p=None, **_k: {'ok': True}, summary='逃生舱')\n",
        encoding="utf-8",
    )
    (pkg / "plugin.toml").write_text(
        'schema_version = 2\n'
        'id = "decl_demo"\n'
        'name = "声明式示例"\n'
        'version = "1.0.0"\n'
        'plugin_api = 2\n'
        "\n"
        "[entrypoints]\n"
        'core = ".extra:register_core"\n'
        "\n"
        "[[config_policy.versioned_dirs]]\n"
        'path = "decl_demo/items"\n'
        'pattern = "*.json"\n'
        "\n"
        "[[core.control_actions]]\n"
        'name = "decl_ping"\n'
        'handler = ".actions:ping"\n'
        'summary = "探测"\n'
        "\n"
        "[ui.branding]\n"
        'title = "声明式标题"\n'
        "priority = 20\n"
        "\n"
        "[[ui.right_tabs]]\n"
        'id = "decl_demo.tab"\n'
        'label = "示例页签"\n'
        "order = 15\n"
        'builder = ".ui_mod:build_tab"\n',
        encoding="utf-8",
    )

    host = PluginHost()
    try:
        load_config_policies([f"decl_demo@{pkg}"])
        plan = plan_plugins([f"decl_demo@{pkg}"], explicit_specs=["decl_demo"], host=host)
        load_core_plugins(plan, host=host)
        load_ui_plugins(plan, host=host)

        assert host.app_ids() == ("decl_demo",)
        assert host.control_action("decl_ping") is not None
        assert host.control_action("decl_extra") is not None
        assert host.control_action("decl_ping").handler({}) == {"ok": True, "pong": True}
        assert host.brandings()[0].title == "声明式标题"
        tabs = host.right_tabs()
        assert [t.id for t in tabs] == ["decl_demo.tab"]
        # 延迟解析：load_ui_plugins 期间不导入 UI 模块，调用 builder 时才导入
        assert "lvjiang.apps.decl_demo.ui_mod" not in sys.modules
        assert tabs[0].builder("fake-host") == ("tab", "fake-host")
        assert "lvjiang.apps.decl_demo.ui_mod" in sys.modules
    finally:
        _cleanup_modules("decl_demo")


def test_plugin_without_manifest_is_rejected(tmp_path):
    """缺少 plugin.toml 的插件不再回退到 AppHooks，直接拒绝加载。"""
    pkg = tmp_path / "no_manifest"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")

    host = PluginHost()
    plan = plan_plugins([f"no_manifest@{pkg}"], explicit_specs=(), host=host)
    assert plan.items == ()
    failed = host.failed_plugins()
    assert len(failed) == 1
    assert failed[0].plugin_id == "no_manifest"
    assert failed[0].stage == "manifest"


def test_all_discovered_plugins_have_valid_declarative_manifests():
    """仓库内所有被发现的插件都必须提供合法的 plugin.toml，且不再保留旧 plugin.py。"""
    from lvjiang.runtime.plugins import discover_app_ids

    for app_id in discover_app_ids():
        manifest = discover_manifest(app_id)
        assert manifest is not None, f"插件 {app_id!r} 缺少 plugin.toml"
        assert manifest.id == app_id
        assert not manifest.entrypoints.core, f"插件 {app_id!r} 不应再依赖 core 逃生舱"
        assert not manifest.entrypoints.ui, f"插件 {app_id!r} 不应再依赖 ui 逃生舱"
        if manifest.root_path is not None and manifest.root_path.is_dir():
            assert not (manifest.root_path / "plugin.py").exists(), (
                f"插件 {app_id!r} 仍残留旧的 plugin.py"
            )
