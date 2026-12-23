"""显式装配自定义配置策略，底层读写不能再自行发现插件。"""
import sys

import yaml

from lvjiang.core.config import versioning
from lvjiang.core.config.resolver import ConfigResolver
from lvjiang.runtime import plugins as apps
from tests.fake_plugin import write_fake_app_package


def test_policy_only_bootstrap_does_not_start_plugin_and_readers_do_not_reload_it(tmp_path, monkeypatch):
    monkeypatch.setattr(versioning, "VERSIONED_DIRS", dict(versioning.VERSIONED_DIRS))
    pkg = write_fake_app_package(
        tmp_path,
        "sample_cfg",
        toml_body="""
            [[config_policy.versioned_dirs]]
            path = "sample_cfg/records"
            pattern = "*.yaml"

            [core.lifecycle]
            on_startup = [".startup:run"]
        """,
        extra_files={
            "startup.py": "STARTED = []\ndef run(): STARTED.append(True)\n",
        },
    )
    spec = f"sample_cfg@{pkg}"
    try:
        apps.load_config_policies((spec,))
        apps.load_config_policies((spec,))
        assert "lvjiang.apps.sample_cfg.startup" not in sys.modules
        monkeypatch.setattr(
            apps,
            "discover_manifest",
            lambda _spec: (_ for _ in ()).throw(AssertionError("配置读写不能装配插件")),
        )
        resolver = ConfigResolver(config_dir=tmp_path / "config", dev_mode=True)
        resolver.write_entity("sample_cfg/records/item.yaml", "content_version: 1\nvalue: old\n")
        resolver.write_entity("sample_cfg/records/item.yaml", "content_version: 1\nvalue: new\n")
        path = resolver.resolve_read("sample_cfg/records/item.yaml")
        assert yaml.safe_load(path.read_text(encoding="utf-8")) == {
            "content_version": 2, "value": "new"}
    finally:
        for mod in list(sys.modules):
            if mod == "lvjiang.apps.sample_cfg" or mod.startswith("lvjiang.apps.sample_cfg."):
                sys.modules.pop(mod, None)
