"""插件私有运行时数据与缓存目录约定测试。"""
from __future__ import annotations

from pathlib import Path

import pytest

from lvjiang.core.paths import (
    RESERVED_PLUGIN_SESSION_IDS,
    plugin_cache_dir,
    plugin_session_dir,
)
from lvjiang.runtime.plugins import (
    PluginContext,
    PluginHost,
    PluginUIContext,
    parse_manifest_toml,
    plugin_config_path,
    plugin_data_dir,
)
from lvjiang.runtime.plugins import plugin_cache_dir as sdk_plugin_cache_dir
from lvjiang.runtime.plugins.registrar import PluginContributionBuffer


def test_plugin_data_and_cache_dirs_follow_session_convention(tmp_path: Path) -> None:
    cfg = tmp_path / "config"
    data_dir = plugin_data_dir("my_plugin", config=cfg, ensure=True)
    assert data_dir == cfg / "session" / "my_plugin"
    assert data_dir.is_dir()

    cache_dir = sdk_plugin_cache_dir("my_plugin", "thumbs", config=cfg, ensure=True)
    assert cache_dir == cfg / "session" / "_cache" / "plugins" / "my_plugin" / "thumbs"
    assert cache_dir.is_dir()

    assert plugin_config_path("my_plugin", config=cfg) == data_dir / "config.json"
    assert plugin_config_path("my_plugin", "state.json", config=cfg) == data_dir / "state.json"
    assert plugin_session_dir("my_plugin", cfg) == data_dir
    assert plugin_cache_dir("my_plugin", cfg, "thumbs") == cache_dir


def test_host_and_contexts_expose_same_plugin_data_dirs(tmp_path: Path) -> None:
    cfg = tmp_path / "config"
    host = PluginHost()
    buf = PluginContributionBuffer(plugin_id="demo_ext")
    ctx = PluginContext("demo_ext", buf)
    ui_ctx = PluginUIContext("demo_ext", buf)

    expected_data = cfg / "session" / "demo_ext"
    expected_cache = cfg / "session" / "_cache" / "plugins" / "demo_ext"

    assert host.plugin_data_dir("demo_ext", config=cfg) == expected_data
    assert ctx.data_dir(config=cfg) == expected_data
    assert ui_ctx.data_dir(config=cfg) == expected_data

    assert host.plugin_cache_dir("demo_ext", config=cfg) == expected_cache
    assert ctx.cache_dir(config=cfg) == expected_cache
    assert ui_ctx.cache_dir(config=cfg) == expected_cache

    assert host.plugin_config_path("demo_ext", config=cfg) == expected_data / "config.json"
    assert ctx.config_path(config=cfg) == expected_data / "config.json"
    assert ui_ctx.config_path(config=cfg) == expected_data / "config.json"


@pytest.mark.parametrize("bad_id", ["", "_hidden", "bad-id", "users", "feedback", "screenshots", *sorted(RESERVED_PLUGIN_SESSION_IDS)[:3]])
def test_reserved_or_invalid_plugin_ids_rejected(bad_id: str) -> None:
    with pytest.raises(ValueError):
        plugin_data_dir(bad_id)

    if bad_id and bad_id.isidentifier():
        with pytest.raises(ValueError):
            parse_manifest_toml(f'schema_version = 2\nid = "{bad_id}"\nplugin_api = 2\n')


def test_yysls_session_node_uses_plugin_data_dir(tmp_path: Path, monkeypatch) -> None:
    from lvjiang import constants
    from lvjiang.apps.yysls.config import session_node

    monkeypatch.setattr(constants, "SESSION_CONFIG_DIR", tmp_path / "session")
    session_node.reset_session_storage()
    try:
        store = session_node.get_store()
        assert store.root == tmp_path / "session" / "yysls"
    finally:
        session_node.reset_session_storage()
