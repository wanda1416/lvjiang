"""宿主资产变更挂载点与插件挂载点版本校验测试。"""
from __future__ import annotations

from pathlib import Path

import pytest

from lvjiang.core.config.mutation_hooks import (
    ACTION_DELETE,
    ACTION_REVERT,
    ACTION_WRITE,
    PIPELINE_CONFIG,
    AssetMutationEvent,
    add_mutation_listener,
    clear_mutation_listeners,
    has_mutation_listeners,
)
from lvjiang.core.config.resolver import LAYER_LOCAL, LAYER_SYSTEM, ConfigResolver
from lvjiang.runtime.plugins.bundle import parse_plugin_index, select_plugin_release
from lvjiang.runtime.plugins.contracts import (
    DEFAULT_HOST_CAPABILITY_VERSIONS,
    PluginManifest,
)
from lvjiang.runtime.plugins.host import PluginHost
from lvjiang.runtime.plugins.loader import load_core_plugins, plan_plugins
from lvjiang.runtime.plugins.manifest import (
    check_manifest_compatibility,
    parse_manifest_toml,
)


@pytest.fixture(autouse=True)
def _clean_hooks():
    clear_mutation_listeners()
    yield
    clear_mutation_listeners()


def _make_resolver(tmp_path: Path, *, dev_mode: bool = True) -> ConfigResolver:
    sys_dir = tmp_path / "system"
    loc_dir = tmp_path / "local"
    sys_dir.mkdir(parents=True, exist_ok=True)
    loc_dir.mkdir(parents=True, exist_ok=True)
    resolver = ConfigResolver(system_dir=sys_dir, local_dir=loc_dir)
    resolver._dev_mode = dev_mode
    return resolver


def test_required_capabilities_parsing_and_compatibility():
    # 1) 列表简写（默认 >= v1）
    m_list = parse_manifest_toml(
        'schema_version = 2\nid = "demo_list"\nmin_host_version = "0.16.3"\n'
        'required_capabilities = ["asset_mutation", "config_raw_write"]\n'
    )
    assert m_list.required_capabilities == (("asset_mutation", 1), ("config_raw_write", 1))
    assert check_manifest_compatibility(m_list, host_version="0.16.3") is None
    err_missing = check_manifest_compatibility(
        m_list,
        host_version="0.16.3",
        host_capabilities={"window_branding": 1},
    )
    assert err_missing is not None
    assert "asset_mutation" in err_missing
    assert "0.16.3" in err_missing

    # 2) 带版本号的表写法
    m_table = parse_manifest_toml(
        'schema_version = 2\nid = "demo_ver"\nmin_host_version = "0.16.3"\n'
        "[required_capabilities]\nasset_mutation = 2\n"
    )
    assert m_table.required_capabilities == (("asset_mutation", 2),)
    err_low = check_manifest_compatibility(
        m_table,
        host_version="0.16.3",
        host_capabilities=DEFAULT_HOST_CAPABILITY_VERSIONS,
    )
    assert err_low is not None
    assert "v2" in err_low and "v1" in err_low
    assert (
        check_manifest_compatibility(
            m_table,
            host_version="0.16.3",
            host_capabilities={"asset_mutation": 2},
        )
        is None
    )


def test_bundle_index_select_release_filters_by_required_capabilities():
    index = parse_plugin_index({
        "schema_version": 1,
        "catalog_revision": 1,
        "plugins": [{
            "id": "demo_cap",
            "name": "Demo",
            "tier": "public",
            "releases": [
                {
                    "version": "1.0.0",
                    "plugin_api": 2,
                    "min_host_version": "0.16.0",
                    "required_capabilities": {"window_branding": 1},
                    "url": "https://example.com/1.0.0.zip",
                    "sha256": "a" * 64,
                },
                {
                    "version": "2.0.0",
                    "plugin_api": 2,
                    "min_host_version": "0.16.3",
                    "required_capabilities": {"asset_mutation": 2},
                    "url": "https://example.com/2.0.0.zip",
                    "sha256": "b" * 64,
                },
            ],
        }],
    })
    entry = index["plugins"][0]
    # 当前宿主仅提供 asset_mutation=1，应自动回退选 1.0.0
    selected_v1 = select_plugin_release(
        entry,
        host_version="0.16.3",
        host_capabilities={"window_branding": 1, "asset_mutation": 1},
    )
    assert selected_v1 is not None and selected_v1["version"] == "1.0.0"

    # 宿主升级到 asset_mutation=2 后，应选中 2.0.0
    selected_v2 = select_plugin_release(
        entry,
        host_version="0.16.3",
        host_capabilities={"window_branding": 1, "asset_mutation": 2},
    )
    assert selected_v2 is not None and selected_v2["version"] == "2.0.0"


def test_resolver_mutation_hooks_and_write_raw_layer(tmp_path: Path):
    resolver = _make_resolver(tmp_path, dev_mode=False)
    assert not has_mutation_listeners()

    events: list[AssetMutationEvent] = []
    add_mutation_listener(events.append, owner="test_plugin")

    # 异常隔离：坏监听器不能阻断正常写入
    def _boom(_ev: AssetMutationEvent) -> None:
        raise RuntimeError("boom")

    add_mutation_listener(_boom, owner="bad_plugin")

    (resolver.system_dir / "workflows").mkdir(parents=True, exist_ok=True)
    (resolver.system_dir / "workflows" / "demo.wf").write_text(
        "#% id: demo\ncall sys\n", encoding="utf-8"
    )

    resolver.write_entity("workflows/demo.wf", "#% id: demo\ncall local_v1\n")
    assert len(events) == 1
    assert events[-1].pipeline == PIPELINE_CONFIG
    assert events[-1].action == ACTION_WRITE
    assert events[-1].layer == LAYER_LOCAL
    assert events[-1].before_data is None

    resolver.write_entity("workflows/demo.wf", "#% id: demo\ncall local_v2\n")
    assert len(events) == 2
    assert events[-1].before_data == b"#% id: demo\ncall local_v1\n"

    assert resolver.revert_entity_to_system("workflows/demo.wf") is True
    assert events[-1].action == ACTION_REVERT
    assert events[-1].before_data == b"#% id: demo\ncall local_v2\n"

    # write_raw_layer 受控写回：非 dev_mode 拦截 system，允许 local
    with pytest.raises(PermissionError):
        resolver.write_raw_layer("workflows/demo.wf", b"nope", layer=LAYER_SYSTEM)

    target, prev = resolver.write_raw_layer(
        "workflows/demo.wf", b"#% id: demo\ncall restored\n", layer=LAYER_LOCAL
    )
    assert target.read_bytes() == b"#% id: demo\ncall restored\n"
    assert prev is None
    # emit=False 默认不重复触发 mutation 事件
    assert len(events) == 3

    # 删除 local 实体触发 ACTION_DELETE
    resolver.write_entity("workflows/custom.wf", "#% id: custom\ncall a\n")
    resolver.delete_entity("workflows/custom.wf")
    assert events[-1].action == ACTION_DELETE
    assert events[-1].rel_path == "workflows/custom.wf"


def test_plugin_host_rejects_missing_capability_and_cleans_up_listeners(tmp_path: Path):
    pkg = tmp_path / "hook_demo"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "hooks.py").write_text(
        "RECEIVED = []\n"
        "def on_mut(ev):\n"
        "    RECEIVED.append(ev.rel_path)\n",
        encoding="utf-8",
    )
    (pkg / "plugin.toml").write_text(
        'schema_version = 2\n'
        'id = "hook_demo"\n'
        'version = "1.0.0"\n'
        'plugin_api = 2\n'
        'min_host_version = "0.16.3"\n'
        "[required_capabilities]\n"
        "asset_mutation = 1\n"
        "[core]\n"
        'asset_mutation_listeners = [".hooks:on_mut"]\n',
        encoding="utf-8",
    )

    spec = f"hook_demo@{pkg}"

    # 1) 缺少 asset_mutation 能力的宿主应在 plan 阶段拦截
    old_host = PluginHost(capabilities={"window_branding": 1})
    plan_old = plan_plugins(
        [spec],
        explicit_specs=[spec],
        strict_explicit=False,
        host=old_host,
    )
    assert len(plan_old.items) == 0
    assert any(f.stage == "compatibility" for f in old_host.failed_plugins())

    # 2) 新宿主正常加载并挂上监听器，unregister 后自动注销
    new_host = PluginHost()
    plan_new = plan_plugins([spec], explicit_specs=[spec], host=new_host)
    load_core_plugins(plan_new, host=new_host)
    assert has_mutation_listeners()

    resolver = _make_resolver(tmp_path)
    resolver.write_entity("workflows/hello.wf", "#% id: hello\ncall hi\n")

    import lvjiang.apps.hook_demo.hooks as hook_mod  # type: ignore[import-not-found]
    assert hook_mod.RECEIVED == ["workflows/hello.wf"]

    new_host.unregister("hook_demo")
    assert not has_mutation_listeners()
