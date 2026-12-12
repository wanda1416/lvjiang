"""三级插件体系的发现与加载回归。

保护的契约：

- 内置根与外置默认根都按「子目录 + ``__init__.py``」扫描，非法目录名只跳过；
- ``-reg NAME@PATH`` 能把任意目录挂载成 ``lvjiang.apps.NAME`` 并加载其 hooks；
- ``--all-plugins`` 在显式 ``-reg`` 之后追加扫描结果，且同名只出现一次。

这些契约目前没有其它回归网：``-reg`` 参数解析此前完全没有测试覆盖。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

import lvjiang.runtime.plugins as apps
from lvjiang.runtime.plugins import (
    AppHooks,
    app_name,
    discover_app_ids,
    load_app,
    parse_app_spec,
    resolve_app_specs,
)


def _write_plugin(root: Path, directory_name: str, plugin_id: str) -> Path:
    directory = root / directory_name
    directory.mkdir(parents=True)
    (directory / "__init__.py").write_text(
        "from lvjiang.apps.base import AppHooks\n\n"
        f"hooks = AppHooks(id={plugin_id!r})\n",
        encoding="utf-8",
    )
    return directory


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


def test_explicit_path_mounts_arbitrary_directory(tmp_path, monkeypatch):
    directory = _write_plugin(tmp_path, "any-dir-name", "any_dir")
    monkeypatch.delitem(sys.modules, "lvjiang.apps.any_dir", raising=False)

    hooks = load_app(f"any_dir@{directory}")

    assert hooks.id == "any_dir"
    assert app_name(f"any_dir@{directory}") == "any_dir"


def test_missing_explicit_path_reports_clear_error(tmp_path):
    with pytest.raises(KeyError, match="__init__"):
        load_app(f"nowhere@{tmp_path / 'absent'}")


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


def test_registered_hooks_are_kept_in_registry_in_order():
    """声明式字段的消费方只读注册表：register_hooks 保存完整 AppHooks。"""
    registry: dict = {}
    first = AppHooks(id="first_app", offline_database_files=("a.db",))
    second = AppHooks(id="second_app", offline_configuration_patterns=("x/*.yaml",))
    apps.register_hooks(first, registry)
    apps.register_hooks(second, registry)
    apps.register_hooks(AppHooks(name="no-id"), registry)
    assert list(registry["hooks"].values()) == [first, second]


def test_legacy_plugin_entry_points_reexport_host_contract():
    """宿主迁到 core.plugins 后，既有插件 / 脚本的旧导入路径仍指向同一对象。"""
    import lvjiang.apps as legacy
    import lvjiang.apps.base as legacy_base

    assert legacy_base.AppHooks is AppHooks
    assert legacy.load_app is apps.load_app
    assert legacy.register_hooks is apps.register_hooks
    assert legacy.get_registry is apps.get_registry
