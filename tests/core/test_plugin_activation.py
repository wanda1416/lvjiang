"""插件停用持久化、启动优先拦截与依赖级联停用回归测试。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from lvjiang import constants
from lvjiang.core.config import (
    load_disabled_plugins,
    load_settings,
    save_disabled_plugins,
    save_settings,
)
from lvjiang.core.config.session import reset_session_store
from lvjiang.runtime import plugins as plugin_mod
from lvjiang.runtime.plugins import (
    PluginHost,
    inspect_installed_plugins,
    load_core_plugins,
    plan_plugins,
)


def _write_v2_plugin(
    root: Path,
    name: str,
    *,
    requires: tuple[str, ...] = (),
    marker: str = "",
) -> Path:
    pkg = root / name
    pkg.mkdir(parents=True, exist_ok=True)
    req_list = ", ".join(f'"{r}"' for r in requires)
    (pkg / "plugin.toml").write_text(
        f'schema_version = 1\n'
        f'id = "{name}"\n'
        f'name = "名称_{name}"\n'
        f'version = "1.0.0"\n'
        f'plugin_api = 2\n'
        f'requires = [{req_list}]\n\n'
        f'[entrypoints]\n'
        f'core = "lvjiang.apps.{name}.core_ep:register_core"\n',
        encoding="utf-8",
    )
    (pkg / "__init__.py").write_text(
        f"{marker}\n" if marker else "",
        encoding="utf-8",
    )
    (pkg / "core_ep.py").write_text(
        f"{marker}\n"
        "def register_core(ctx):\n"
        f"    ctx.control.register_action('{name}_act', lambda _p, **_k: {{'ok': True}})\n",
        encoding="utf-8",
    )
    return pkg


def _cleanup(name: str) -> None:
    for mod in list(sys.modules):
        if mod == f"lvjiang.apps.{name}" or mod.startswith(f"lvjiang.apps.{name}."):
            sys.modules.pop(mod, None)


def test_disabled_plugins_roundtrip_is_isolated_from_settings(tmp_path, monkeypatch):
    session_file = tmp_path / "session.json"
    monkeypatch.setattr(constants, "SESSION_PATH", session_file)
    reset_session_store()

    assert load_disabled_plugins() == ()
    save_settings({"language": "en_US"})
    saved = save_disabled_plugins(["beta", " alpha ", "beta", ""])
    assert saved == ("alpha", "beta")
    assert load_disabled_plugins() == ("alpha", "beta")
    assert load_settings()["language"] == "en_US"

    raw = json.loads(session_file.read_text(encoding="utf-8"))
    assert raw["plugins"]["disabled"] == ["alpha", "beta"]
    assert raw["settings"]["language"] == "en_US"


def test_plan_plugins_intercepts_disabled_even_with_explicit_spec_and_cascades(tmp_path):
    pkg_a = _write_v2_plugin(tmp_path, "plug_a", marker="raise AssertionError('不应导入 plug_a')")
    pkg_b = _write_v2_plugin(
        tmp_path, "plug_b", requires=("plug_a",), marker="raise AssertionError('不应导入 plug_b')"
    )
    pkg_c = _write_v2_plugin(
        tmp_path, "plug_c", requires=("plug_b",), marker="raise AssertionError('不应导入 plug_c')"
    )
    pkg_ok = _write_v2_plugin(tmp_path, "plug_ok")

    host = PluginHost()
    try:
        plan = plan_plugins(
            [
                f"plug_c@{pkg_c}",
                f"plug_b@{pkg_b}",
                f"plug_a@{pkg_a}",
                f"plug_ok@{pkg_ok}",
            ],
            explicit_specs=["plug_a", "plug_b", "plug_c", "plug_ok"],
            host=host,
            disabled_ids=("plug_a",),
        )
        assert [item.id for item in plan.items] == ["plug_ok"]
        load_core_plugins(plan, host=host)

        assert host.app_ids() == ("plug_ok",)
        assert host.failed_plugins() == ()
        skipped = {item.plugin_id: item for item in host.skipped_plugins()}
        assert skipped["plug_a"].cause == "disabled"
        assert skipped["plug_b"].cause == "dependency_disabled"
        assert skipped["plug_c"].cause == "dependency_disabled"
        assert "lvjiang.apps.plug_a" not in sys.modules
        assert "lvjiang.apps.plug_b" not in sys.modules
        assert "lvjiang.apps.plug_c" not in sys.modules
    finally:
        for name in ("plug_a", "plug_b", "plug_c", "plug_ok"):
            _cleanup(name)


def test_inspect_installed_plugins_lists_disabled_without_importing(tmp_path, monkeypatch):
    plugins_dir = tmp_path / "plugins"
    _write_v2_plugin(
        plugins_dir,
        "ext_disabled",
        requires=("ext_base",),
        marker="raise AssertionError('巡检不应导入代码')",
    )
    _write_v2_plugin(plugins_dir, "ext_base")
    legacy_dir = plugins_dir / "ext_legacy"
    legacy_dir.mkdir(parents=True)
    (legacy_dir / "__init__.py").write_text(
        "raise AssertionError('巡检不应导入旧版插件')\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(plugin_mod, "_DEFAULT_PLUGINS_ROOT", plugins_dir)
    monkeypatch.setattr(plugin_mod, "builtin_app_ids", lambda: ())

    host = PluginHost()
    infos = inspect_installed_plugins(host=host)
    by_id = {info.id: info for info in infos}

    assert set(by_id) == {"ext_base", "ext_disabled", "ext_legacy"}
    assert by_id["ext_disabled"].name == "名称_ext_disabled"
    assert by_id["ext_disabled"].requires == ("ext_base",)
    assert by_id["ext_disabled"].source == "external_dir"
    assert by_id["ext_legacy"].source == "external_dir"
    assert "lvjiang.apps.ext_disabled" not in sys.modules
    assert "lvjiang.apps.ext_legacy" not in sys.modules


def test_inspect_installed_plugins_includes_disabled_explicit_path_and_deduplicates_id(
    tmp_path, monkeypatch,
):
    # 1) 显式 -reg alias@path 被停用后，仍可通过 skipped_plugins 回显
    explicit_dir = tmp_path / "custom_folder"
    explicit_dir.mkdir(parents=True)
    (explicit_dir / "plugin.toml").write_text(
        'schema_version = 1\n'
        'id = "explicit_plug"\n'
        'name = "显式插件"\n'
        'version = "3.1.0"\n'
        'plugin_api = 2\n',
        encoding="utf-8",
    )
    (explicit_dir / "__init__.py").write_text("", encoding="utf-8")

    # 2) 默认目录名与 plugin.toml 中 id 不一致时，按 info.id 去重
    plugins_dir = tmp_path / "plugins"
    mismatch_dir = plugins_dir / "folder_alias"
    mismatch_dir.mkdir(parents=True)
    (mismatch_dir / "plugin.toml").write_text(
        'schema_version = 1\n'
        'id = "real_id"\n'
        'name = "真实标识"\n'
        'version = "1.0.0"\n'
        'plugin_api = 2\n',
        encoding="utf-8",
    )
    (mismatch_dir / "__init__.py").write_text("", encoding="utf-8")

    monkeypatch.setattr(plugin_mod, "_DEFAULT_PLUGINS_ROOT", plugins_dir)
    monkeypatch.setattr(plugin_mod, "builtin_app_ids", lambda: ())

    host = PluginHost()
    plan = plan_plugins(
        [f"explicit_plug@{explicit_dir}", "folder_alias"],
        explicit_specs=["explicit_plug"],
        host=host,
        disabled_ids=("explicit_plug",),
    )
    assert [item.id for item in plan.items] == ["real_id"]
    load_core_plugins(plan, host=host)

    infos = inspect_installed_plugins(host=host)
    ids = [info.id for info in infos]
    assert ids.count("real_id") == 1
    assert "explicit_plug" in ids
    by_id = {info.id: info for info in infos}
    assert by_id["explicit_plug"].name == "显式插件"
    assert by_id["explicit_plug"].version == "3.1.0"
