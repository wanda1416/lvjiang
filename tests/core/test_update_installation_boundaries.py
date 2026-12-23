"""业务配置不完整不能阻止其它文件安装。安装不刷新当前进程的监听器。"""

import os
import subprocess
import sys
from pathlib import Path

from lvjiang.core.config import protected_remote, remote, resolver
from lvjiang.core.config.member_download import MemberDownload
from lvjiang.core.config.update_store import UpdateStore
from lvjiang.core.layout.maps import MapManager
from lvjiang.core.updates.bundle import make_manifest, tree_digest
from lvjiang.workflows.grammar.parser.api import parse_text


def test_member_installs_without_business_selfcheck_or_global_refresh_failure(tmp_path, monkeypatch):
    baseline = {"workflows/existing.wf": b"wait 0.1\n"}
    system = tmp_path / "system"
    (system / "workflows").mkdir(parents=True)
    (system / "workflows/existing.wf").write_bytes(baseline["workflows/existing.wf"])
    local = tmp_path / "local"
    local.mkdir()
    # 安装器与消费者必须属于同一临时安装实例，不能借用默认实例的锁/索引。
    config = resolver.ConfigResolver(system_dir=system, local_dir=local, dev_mode=False,
                                     config_dir=tmp_path)
    monkeypatch.setattr(resolver, "_resolver", config)
    access = protected_remote.ProtectedAccess("https://example.invalid", "test-only-license")
    member = MemberDownload({
        "maps/example/map.yaml": b"key: example\nname: Example\nbase_image: base.png\nui:\n  scene: map_example\n",
        "workflows/new.wf": b"wait 0.2\n",
        "workflows/layout_specific.wf": b"click [missing_scene].[unbound]\n",
        "scenes/broken.yaml": b"[ invalid yaml",
        "example/settings.yaml": b"[ invalid settings",
    }, {"config_version": 1, "package_version": 1})
    monkeypatch.setattr(remote, "fetch_public_update", lambda *a, **kw: None)
    monkeypatch.setattr(remote, "fetch_member_update", lambda *a, **kw: member)
    monkeypatch.setattr(remote, "is_enabled", lambda: True)
    monkeypatch.setattr(protected_remote, "snapshot", lambda: access)
    monkeypatch.setattr(protected_remote, "authorized", lambda metadata: True)
    refreshed = []
    def broken(*args):
        raise ValueError("单个配置加载失败")
    config.add_batch_change_listener(broken)
    config.add_batch_change_listener(lambda changes: refreshed.append("listener"))
    from lvjiang.runtime.plugins import PluginHost
    from tests.fake_plugin import register_fake_plugin, use_plugin_host

    host = use_plugin_host(monkeypatch, PluginHost())
    register_fake_plugin(
        host,
        plugin_id="reload_demo",
        configure_core=lambda ctx: (
            ctx.lifecycle.on_config_reload(broken),
            ctx.lifecycle.on_config_reload(lambda: refreshed.append("plugin")),
        ),
    )
    job = remote.SyncJob(tmp_path, "0.15.0", tree_digest(baseline), protected=access)
    result = remote.run_sync(job)
    assert not (system / "workflows/new.wf").exists()
    remote.apply_outcome(result)
    assert refreshed == []
    for name, data in member.files.items():
        assert (system / name).read_bytes() == data
    assert parse_text((system / "workflows/new.wf").read_text(encoding="utf-8")) is not None
    assert parse_text((system / "workflows/layout_specific.wf").read_text(encoding="utf-8")) is not None
    maps = MapManager(config)
    assert maps.base_image_path(maps.load("example")) is None
    assert UpdateStore(tmp_path, "0.15.0", tree_digest(baseline))._state()["member_index_revision"] == 1
    assert not (tmp_path / "updates/transaction.json").exists()


def test_member_overlays_public_and_registry_keys_without_ownership_gate(tmp_path):
    """会员文件叠加公开发布，撤回后回到公开内容；不需要所有权门槛。

    场景/布局注册表已目录化（一物一文件），会员包里的对应文件按普通实体
    整文件覆盖，不再按 key 合并（REGISTRIES 已清空）。
    """
    system = tmp_path / "system"
    system.mkdir()
    baseline = {"shared.bin": b"r0", "scenes.yaml": b"scenes:\n  basic:\n    name: Base\n    items: [base]\n"}
    for name, data in baseline.items():
        (system / name).write_bytes(data)
    store = UpdateStore(tmp_path, "0.15.0", tree_digest(baseline))
    manifest, archive = make_manifest("0.15.0", 1, baseline, {"shared.bin": b"public"})
    member = {"shared.bin": b"member", "scenes.yaml": b"scenes:\n  basic:\n    name: Member\n    items: [member]\n"}
    store.install(manifest, archive, member_files=member, activate=lambda *_: None)
    assert (system / "shared.bin").read_bytes() == b"member"
    # 注册表合并机制退役：会员文件整文件覆盖公开发布
    assert (system / "scenes.yaml").read_bytes() == member["scenes.yaml"]
    # 成员文件损坏也只保留该文件原文，不阻断其它内容叠加。
    member["scenes.yaml"] = b"[ invalid yaml"
    store.install(member_files=member, activate=lambda *_: None)
    assert (system / "scenes.yaml").read_bytes() == member["scenes.yaml"]
    assert (system / "shared.bin").read_bytes() == b"member"
    store.install(member_files={}, activate=lambda *_: None)
    assert (system / "shared.bin").read_bytes() == b"public"
    # 撤回会员：会员的 scenes.yaml 属普通会员文件，整文件移除（不再回退基底）
    assert not (system / "scenes.yaml").exists()


def test_empty_scene_registry_does_not_abort_next_startup(tmp_path):
    system = tmp_path / "config/system"
    (system / "scenes").mkdir(parents=True)
    env = {**os.environ, "LVJIANG_ROOT": str(tmp_path),
           "PYTHONPATH": str(Path(__file__).parents[2] / "src")}
    result = subprocess.run(
        [sys.executable, "-c", "from lvjiang.core.scene.registry import get_registry; assert not get_registry().get_groups()"],
        env=env, capture_output=True, text=True, encoding="utf-8", timeout=15,
    )
    assert result.returncode == 0, result.stderr
