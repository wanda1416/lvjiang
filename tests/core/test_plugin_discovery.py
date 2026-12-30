"""三级插件体系的发现与加载回归。

保护的契约：

- 内置根与外置默认根都按「子目录 + ``__init__.py``」扫描，非法目录名只跳过；
- 外置默认根里的 ``<name>.zip`` 与同名目录效果一致：发现名册含它，加载时展开成
  压缩包旁的同名目录（插件名取文件名主干，手工目录优先）；
- ``-reg NAME@PATH`` 能把任意目录挂载成 ``lvjiang.apps.NAME`` 并按 ``plugin.toml`` 加载；
- ``--all-plugins`` 在显式 ``-reg`` 之后追加扫描结果，且同名只出现一次；
- 旧的 ``AppHooks`` / ``load_app`` / ``register_hooks`` / ``get_registered_hooks`` / ``get_registry``
  兼容导出已彻底移除。
"""
from __future__ import annotations

import importlib
import sys
import zipfile
from pathlib import Path

import pytest

import lvjiang.runtime.plugins as apps
import lvjiang.runtime.plugins.archive as plugin_archive
from lvjiang.runtime.plugins import (
    PluginHost,
    app_name,
    discover_app_ids,
    discover_manifest,
    load_core_plugins,
    parse_app_spec,
    plan_plugins,
    resolve_app_specs,
)


def _manifest_text(plugin_id: str) -> str:
    return (
        "schema_version = 2\n"
        f"id = {plugin_id!r}\n"
        f"name = {plugin_id!r}\n"
        'version = "1.0.0"\n'
        "plugin_api = 2\n"
    )


def _write_plugin(root: Path, directory_name: str, plugin_id: str) -> Path:
    directory = root / directory_name
    directory.mkdir(parents=True)
    (directory / "plugin.toml").write_text(_manifest_text(plugin_id), encoding="utf-8")
    (directory / "__init__.py").write_text('"""Test plugin."""\n', encoding="utf-8")
    return directory


def _write_plugin_zip(
    root: Path, archive_name: str, plugin_id: str, *,
    contents_at_root: bool = False, with_module: bool = False,
) -> Path:
    """写一个插件压缩包：默认把插件目录整个压进去，可选只压目录内容。"""
    archive = root / f"{archive_name}.zip"
    prefix = "" if contents_at_root else f"{archive_name}/"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr(f"{prefix}plugin.toml", _manifest_text(plugin_id))
        bundle.writestr(f"{prefix}__init__.py", '"""Test plugin."""\n')
        if with_module:
            bundle.writestr(f"{prefix}core/__init__.py", "")
            bundle.writestr(f"{prefix}core/marker.py", "VALUE = 'from-zip'\n")
    return archive


def test_discover_app_ids_lists_builtin_before_external(tmp_path, monkeypatch):
    """发现名册 = 内置名册在前 + 外置默认目录追加，同名去重。"""
    _write_plugin(tmp_path, "zz_external", "zz_external")
    monkeypatch.setattr(apps, "_DEFAULT_PLUGINS_ROOT", tmp_path)
    builtin = apps.builtin_app_ids()
    discovered = discover_app_ids()
    assert discovered[:len(builtin)] == builtin
    assert discovered[len(builtin):] == ("zz_external",)


def test_builtin_app_ids_follow_source_tree_without_hardcoded_names():
    """内置插件名册由本包子包列举得到，与源码目录一致，宿主不写死插件名。"""
    builtin_root = apps._BUILTIN_ROOT
    if not builtin_root.is_dir():
        pytest.skip("frozen 环境无内置插件源码目录，名册无法与磁盘比对")
    assert apps.builtin_app_ids() == apps._scan_root(builtin_root)
    assert "base" not in apps.builtin_app_ids()


def test_scan_skips_non_plugin_entries(tmp_path, monkeypatch):
    _write_plugin(tmp_path, "good_plugin", "good_plugin")
    (tmp_path / "not_a_plugin").mkdir()  # 缺 __init__.py
    _write_plugin(tmp_path, "bad-name", "bad")  # 非法标识符
    monkeypatch.setattr(apps, "_DEFAULT_PLUGINS_ROOT", tmp_path)

    names = apps.discover_app_ids()

    assert "good_plugin" in names
    assert "not_a_plugin" not in names
    assert "bad-name" not in names


def test_scan_lists_zip_plugins_like_directories(tmp_path, monkeypatch):
    """压缩包与目录同为插件来源，同名只保留目录那一个。"""
    _write_plugin(tmp_path, "dir_plugin", "dir_plugin")
    _write_plugin_zip(tmp_path, "zip_plugin", "zip_plugin")
    _write_plugin(tmp_path, "dup_plugin", "dup_plugin")
    _write_plugin_zip(tmp_path, "dup_plugin", "dup_plugin")
    monkeypatch.setattr(apps, "_DEFAULT_PLUGINS_ROOT", tmp_path)

    names = apps.discover_app_ids()

    assert {"dir_plugin", "zip_plugin"} <= set(names)
    assert names.count("dup_plugin") == 1


def test_zip_plugin_loads_like_directory(tmp_path, monkeypatch):
    """压缩包展开成同名目录，之后与目录插件一样可导入子模块并装配。"""
    _write_plugin_zip(tmp_path, "zip_loaded", "zip_loaded", with_module=True)
    monkeypatch.setattr(apps, "_DEFAULT_PLUGINS_ROOT", tmp_path)
    monkeypatch.delitem(sys.modules, "lvjiang.apps.zip_loaded", raising=False)

    host = PluginHost()
    plan = plan_plugins(["zip_loaded"], explicit_specs=["zip_loaded"], host=host)
    load_core_plugins(plan, host=host)

    assert host.app_ids() == ("zip_loaded",)
    assert (tmp_path / "zip_loaded" / plugin_archive.SOURCE_MARKER).is_file()
    module = importlib.import_module("lvjiang.apps.zip_loaded.core.marker")
    assert module.VALUE == "from-zip"
    assert Path(module.__file__).is_relative_to(tmp_path / "zip_loaded")


def test_zip_plugin_accepts_contents_packed_at_root(tmp_path, monkeypatch):
    """只压目录内容（根上就是 __init__.py）的 zip 同样可加载。"""
    _write_plugin_zip(tmp_path, "zip_root_layout", "zip_root_layout",
                      contents_at_root=True)
    monkeypatch.setattr(apps, "_DEFAULT_PLUGINS_ROOT", tmp_path)
    manifest = discover_manifest("zip_root_layout")
    assert manifest is not None
    assert manifest.id == "zip_root_layout"
    host = PluginHost()
    plan = plan_plugins(["zip_root_layout"], explicit_specs=["zip_root_layout"], host=host)
    load_core_plugins(plan, host=host)
    assert host.app_ids() == ("zip_root_layout",)


def test_extracted_directory_follows_archive_content(tmp_path):
    """压缩包换过就重新展开，内容不变就复用同一个目录。"""
    archive_path = _write_plugin_zip(tmp_path, "zip_changing", "first")

    first = plugin_archive.materialize("zip_changing", archive_path, root=tmp_path)
    assert plugin_archive.materialize("zip_changing", archive_path, root=tmp_path) == first

    _write_plugin_zip(tmp_path, "zip_changing", "second")
    second = plugin_archive.materialize("zip_changing", archive_path, root=tmp_path)

    assert second == first
    assert "second" in (second / "plugin.toml").read_text(encoding="utf-8")


def test_hand_written_directory_shadows_zip(tmp_path, monkeypatch):
    """没有来源标记的同名目录是用户自己放的，压缩包不覆盖它。"""
    _write_plugin(tmp_path, "zip_shadow", "from_dir")
    _write_plugin_zip(tmp_path, "zip_shadow", "from_zip")
    monkeypatch.setattr(apps, "_DEFAULT_PLUGINS_ROOT", tmp_path)
    monkeypatch.delitem(sys.modules, "lvjiang.apps.zip_shadow", raising=False)

    manifest = discover_manifest("zip_shadow")
    assert manifest is not None
    assert manifest.id == "from_dir"
    assert not (tmp_path / "zip_shadow" / plugin_archive.SOURCE_MARKER).exists()


def test_zip_plugin_without_package_reports_clear_error(tmp_path, monkeypatch):
    """包里没有插件包时给出可行动的错误，且不留半个插件目录。"""
    with zipfile.ZipFile(tmp_path / "zip_broken.zip", "w") as bundle:
        bundle.writestr("README.md", "没有插件代码")
    monkeypatch.setattr(apps, "_DEFAULT_PLUGINS_ROOT", tmp_path)
    with pytest.raises(ValueError, match="找不到插件包"):
        plugin_archive.materialize("zip_broken", tmp_path / "zip_broken.zip", root=tmp_path)
    assert not (tmp_path / "zip_broken").exists()


def test_explicit_path_mounts_arbitrary_directory(tmp_path, monkeypatch):
    directory = _write_plugin(tmp_path, "any-dir-name", "any_dir")
    monkeypatch.delitem(sys.modules, "lvjiang.apps.any_dir", raising=False)
    spec = f"any_dir@{directory}"
    manifest = discover_manifest(spec)
    assert manifest is not None
    assert manifest.id == "any_dir"
    assert app_name(spec) == "any_dir"
    host = PluginHost()
    plan = plan_plugins([spec], explicit_specs=["any_dir"], host=host)
    load_core_plugins(plan, host=host)
    assert host.app_ids() == ("any_dir",)

def test_missing_explicit_path_reports_clear_error(tmp_path):
    with pytest.raises(RuntimeError, match="plugin.toml"):
        plan_plugins([f"nowhere@{tmp_path / 'absent'}"], explicit_specs=["nowhere"], host=PluginHost())


def test_resolve_app_specs_keeps_order_and_appends_scanned(tmp_path, monkeypatch):
    _write_plugin(tmp_path, "extra_plugin", "extra_plugin")
    monkeypatch.setattr(apps, "_DEFAULT_PLUGINS_ROOT", tmp_path)

    ordered = resolve_app_specs(["demo_app", "demo_app"], all_plugins=True)

    assert ordered[0] == "demo_app"  # 显式项在前
    assert ordered.count("demo_app") == 1  # 同名去重
    assert "extra_plugin" in ordered  # 扫描结果被追加


def test_parse_app_spec_rejects_bad_name():
    with pytest.raises(KeyError, match="无效的插件名"):
        parse_app_spec("bad-name")


def test_legacy_app_hooks_exports_are_removed():
    """旧的 AppHooks / load_app / register_hooks / get_registry 兼容层已彻底移除。"""
    import lvjiang.apps as apps_ns

    for legacy_name in (
        "AppHooks",
        "load_app",
        "register_hooks",
        "register_config_policies",
        "get_registered_hooks",
        "get_registry",
    ):
        assert not hasattr(apps, legacy_name), legacy_name
        assert not hasattr(apps_ns, legacy_name), legacy_name


def test_discover_specs_from_file_supports_roots_single_dirs_and_comments(tmp_path, monkeypatch):
    """`.plugins` 支持父目录扫描、单插件目录、相对路径、注释与去重，且优先于默认扫描。"""
    from lvjiang.runtime.plugins import discover_specs_from_file

    repo_a = tmp_path / "repo_a"
    p1 = _write_plugin(repo_a, "alpha_plugin", "alpha_plugin")
    # tests/ 目录下即使有 __init__.py 但无 plugin.toml，不应被扫成插件
    (repo_a / "tests").mkdir(parents=True)
    (repo_a / "tests" / "__init__.py").write_text("", encoding="utf-8")

    # 单个插件目录（文件夹名与 manifest id 不同）
    single_dir = _write_plugin(tmp_path / "external", "custom-folder", "beta_plugin")

    # 默认 plugins/ 下的同名插件应让位于 .plugins 中的源码目录
    default_root = tmp_path / "default_plugins"
    _write_plugin(default_root, "alpha_plugin", "alpha_plugin")
    monkeypatch.setattr(apps, "_DEFAULT_PLUGINS_ROOT", default_root)

    plugins_file = tmp_path / ".plugins"
    plugins_file.write_text(
        "\n".join([
            "# 注释行",
            "",
            "repo_a",
            f'"{single_dir}"',
            "non_existent_dir",
        ]),
        encoding="utf-8",
    )

    specs = discover_specs_from_file(plugins_file)
    assert specs == (
        f"alpha_plugin@{p1.resolve()}",
        f"beta_plugin@{single_dir.resolve()}",
    )

    resolved = resolve_app_specs(
        ["explicit_one"],
        all_plugins=True,
        plugins_file=plugins_file,
    )
    assert resolved[0] == "explicit_one"
    assert f"alpha_plugin@{p1.resolve()}" in resolved
    assert "alpha_plugin" not in resolved  # 被 .plugins 的源码路径优先覆盖
    assert f"beta_plugin@{single_dir.resolve()}" in resolved

