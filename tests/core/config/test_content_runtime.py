"""配置索引重建与外部改动的刷新契约。

任务直接读磁盘，不复制配置副本。外部改动需刷新或重启后进入场景注册表。
"""
import json

import pytest

from lvjiang.core.config import remote
from lvjiang.core.config import resolver as resolver_module
from lvjiang.core.config.content import rebuild_content
from lvjiang.core.config.resolver import ConfigResolver
from lvjiang.core.scene import registry as scene_registry


def project(tmp_path, monkeypatch, *, dev):
    system = tmp_path / "system"
    (system / "scenes/general").mkdir(parents=True)
    (system / "layouts/phone/general").mkdir(parents=True)
    (system / "scenes/general.yaml").write_text(
        "name: 通用\n", encoding="utf-8")
    (system / "scenes/_meta.json").write_text(
        '{"groups": [{"key": "general", "scenes": ["sample"]}]}',
        encoding="utf-8")
    (system / "layouts/phone.yaml").write_text(
        "name: 手机\nenv: android\n", encoding="utf-8")
    (system / "layouts/_meta.json").write_text(
        '{"layouts": ["phone"]}', encoding="utf-8")
    (system / "app.yaml").write_text("delay: 1\n", encoding="utf-8")
    (system / "scenes/general/sample.yaml").write_text(
        "content_version: 1\nkey: sample\nname: 示例\nregions: []\n", encoding="utf-8")
    (system / "layouts/phone/general/sample.json").write_text(
        '{"content_version":1,"regions":[]}', encoding="utf-8")
    resolver = ConfigResolver(system, tmp_path / "local", dev_mode=dev, config_dir=tmp_path)
    monkeypatch.setattr(resolver_module, "_resolver", resolver)
    monkeypatch.setattr("lvjiang.core.updates.release.get_version", lambda: "0.15.0")
    return resolver


def isolated_registry(monkeypatch):
    """用 tmp 配置另建一个注册表实例，绝不改写会话级全局单例。

    全局单例由 conftest 按真实配置初始化，被用例改掉会让后续布局/场景校验
    对着错误数据跑（初始化会重建模块级缓存，所以连缓存重建一起屏蔽）。
    """
    monkeypatch.setattr(scene_registry, "_registry", None)
    monkeypatch.setattr(scene_registry, "_rebuild_scene_globals", lambda: None)
    scene_registry.initialize_scene_registry()
    return scene_registry.get_registry()


def test_missing_or_damaged_index_rebuilds_from_disk(tmp_path, monkeypatch):
    resolver = project(tmp_path, monkeypatch, dev=True)
    index = tmp_path / "session" / "_cache" / "content.json"
    assert not index.exists()
    data = rebuild_content(resolver)
    assert data["scenes"]["general"]["sample"] == 1
    assert data["layouts"]["phone"]["general"]["sample"] == 1
    assert json.loads(index.read_text(encoding="utf-8"))["update_at"] == data["update_at"]
    # 索引被手工改坏后重建必须补齐条目，而不是沿用旧内容。
    index.write_text("not json", encoding="utf-8")
    assert rebuild_content(resolver)["scenes"]["general"]["sample"] == 1


def test_scene_registry_sees_writes_and_external_edits(tmp_path, monkeypatch):
    resolver = project(tmp_path, monkeypatch, dev=True)
    isolated_registry(monkeypatch)
    assert not scene_registry.get_registry().get_scene("sample").regions
    # 走写入通道：修订自增；界面侧由 root resolver 的监听器触发原位重载。
    resolver.write_entity("scenes/general/sample.yaml",
                          "key: sample\nname: 示例\nregions:\n"
                          "  - key: button\n    name: 按钮\n    type: func\n")
    scene_registry.reload_scene_registry()
    assert scene_registry.get_registry().get_scene("sample").regions[0].key == "button"
    # 手工编辑不维护修订号，主动刷新仍必须使缓存失效。
    path = resolver.system_dir / "scenes/general/sample.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace("name: 示例", "name: 新名称"), encoding="utf-8")
    rebuild_content(resolver)
    scene_registry.reload_scene_registry()
    assert scene_registry.get_registry().get_scene("sample").name == "新名称"


@pytest.mark.parametrize("identity", [None, '{"app_series":"0.15.0"}', '{"sha256":', '[]'])
def test_release_mode_enables_online_store_without_baseline_file(tmp_path, monkeypatch, identity):
    """发行版不再依赖 session/baseline.json；残留或损坏的旧文件也不影响在线存储与场景加载。"""
    resolver = project(tmp_path, monkeypatch, dev=False)
    if identity is not None:
        session = tmp_path / "session"
        session.mkdir(exist_ok=True)
        (session / "baseline.json").write_text(identity, encoding="utf-8")
    isolated_registry(monkeypatch)
    assert scene_registry.get_registry().get_scene("sample") is not None
    assert remote._installed_store() is not None
    assert not remote.build_sync_job().is_empty
    assert (resolver.system_dir / "scenes/general/sample.yaml").is_file()


def test_dev_mode_blocks_online_store_and_sync(tmp_path, monkeypatch):
    """开发工作区仍禁止在线更新，即使没有 baseline.json 也不得越界。"""
    resolver = project(tmp_path, monkeypatch, dev=True)
    monkeypatch.setattr(remote, "_fetch_bytes", lambda *_a, **_k: pytest.fail("开发模式不应联网"))
    isolated_registry(monkeypatch)
    assert scene_registry.get_registry().get_scene("sample") is not None
    assert remote._installed_store() is None
    job = remote.build_sync_job()
    assert job.is_empty
    assert not remote.run_sync(job).performed
    remote.prepare_startup_configuration()
    assert not (tmp_path / "updates").exists()
    assert (resolver.system_dir / "scenes/general/sample.yaml").is_file()
