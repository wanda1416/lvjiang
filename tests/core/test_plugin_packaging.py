"""发行包里插件压缩包与宿主加载约定的回归。

打包器写出的 zip 必须能被宿主直接加载：布局变成 ``<name>/`` 前缀、剔除缓存与
字节码。这条边界一旦改动，发行包里会静默少掉一个插件，因此单独锁住。
"""
from __future__ import annotations

import importlib.util
import sys
import zipfile
from pathlib import Path

import lvjiang.runtime.plugins as apps
from lvjiang.runtime.plugins import PluginHost, load_core_plugins, plan_plugins

_BUILDER = Path(__file__).parents[2] / "packaging" / "build_plugins.py"


def _builder():
    spec = importlib.util.spec_from_file_location("packaging_build_plugins", _BUILDER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_plugin(root: Path, name: str) -> Path:
    directory = root / name
    (directory / "i18n").mkdir(parents=True)
    (directory / "__pycache__").mkdir()
    (directory / "plugin.toml").write_text(
        f'schema_version = 2\nid = "{name}"\nname = "{name}"\nplugin_api = 2\n',
        encoding="utf-8",
    )
    (directory / "__init__.py").write_text('"""Packaged plugin."""\n', encoding="utf-8")
    (directory / "i18n" / "zh_CN.yaml").write_text("meta:\n  locale: zh_CN\n",
                                                  encoding="utf-8")
    (directory / "__pycache__" / "stale.cpython-312.pyc").write_bytes(b"stale")
    (directory / "stale.pyc").write_bytes(b"stale")
    return directory


def _write_plugin_source(workspace: Path) -> Path:
    source = workspace / "src_plugins"
    source.mkdir()
    _write_plugin(source, "shipped_plugin")
    return source


def test_build_writes_one_archive_per_plugin(tmp_path):
    """一个插件一个 zip，包内保留 <name>/ 前缀，缓存与字节码不进包。"""
    builder = _builder()
    source = tmp_path / "plugins"
    source.mkdir()
    _write_plugin(source, "demo_plugin")
    (source / "not_a_plugin").mkdir()  # 缺 __init__.py

    archives = builder.build(source, tmp_path / "dist")

    assert [archive.name for archive in archives] == ["demo_plugin.zip"]
    with zipfile.ZipFile(archives[0]) as bundle:
        names = bundle.namelist()
    assert "demo_plugin/__init__.py" in names
    assert "demo_plugin/plugin.toml" in names
    assert "demo_plugin/i18n/zh_CN.yaml" in names
    assert not [name for name in names if "__pycache__" in name or name.endswith(".pyc")]


def test_archive_built_for_release_loads_in_host(tmp_path, monkeypatch):
    """发行包形态（只有 zip）能被宿主发现并加载。"""
    _builder().build(_write_plugin_source(tmp_path), tmp_path / "plugins")
    monkeypatch.setattr(apps, "_DEFAULT_PLUGINS_ROOT", tmp_path / "plugins")
    monkeypatch.delitem(sys.modules, "lvjiang.apps.shipped_plugin", raising=False)

    manifest = apps.discover_manifest("shipped_plugin")
    assert manifest is not None and manifest.id == "shipped_plugin"
    host = PluginHost()
    plan = plan_plugins(["shipped_plugin"], explicit_specs=["shipped_plugin"], host=host)
    load_core_plugins(plan, host=host)
    assert host.app_ids() == ("shipped_plugin",)
