"""修订自动维护及配置编辑冲突不静默覆盖。"""
import json

import pytest
import yaml

from lvjiang.core.config import conflicts
from lvjiang.core.config.edit_session import ConfigEditSession
from lvjiang.core.config.resolver import ConfigResolver


def content_index(config_dir):
    return json.loads((config_dir / "session/_cache/content.json").read_text(encoding="utf-8"))


def test_actual_edit_increments_revision_but_noop_does_not(tmp_path):
    resolver = ConfigResolver(tmp_path / "system", tmp_path / "local", dev_mode=True)
    first = resolver.write_entity("scenes/general/sample.yaml", "key: sample\nname: 示例\n")
    assert yaml.safe_load(first.read_text(encoding="utf-8"))["content_version"] == 1
    old = content_index(tmp_path)
    resolver.write_entity("scenes/general/sample.yaml", "key: sample\nname: 示例\n")
    assert content_index(tmp_path) == old
    resolver.write_entity("scenes/general/sample.yaml", "key: sample\nname: 修改\n")
    assert content_index(tmp_path)["scenes"]["general"]["sample"] == 2
    data = content_index(tmp_path)
    assert data["update_at"] != old["update_at"]
    assert first.read_text(encoding="utf-8").startswith("content_version: 2")


def test_edit_conflict_cancel_keeps_disk_and_confirm_saves_draft(tmp_path, monkeypatch):
    resolver = ConfigResolver(tmp_path / "system", tmp_path / "local", dev_mode=True)
    path = resolver.write_entity("scenes/general/sample.yaml", "key: sample\nname: 示例\n")
    session = ConfigEditSession(resolver, merged_paths=(), entity_dirs=("scenes",))
    try:
        session.resolver.write_entity("scenes/general/sample.yaml", "key: sample\nname: 草稿\n")
        # 同号手工修改也必须检出，不能只依赖整数。
        path.write_text("content_version: 1\nkey: sample\nname: 外部修改\n", encoding="utf-8")
        monkeypatch.setattr(conflicts, "_handler", lambda _files: False)
        with pytest.raises(conflicts.ConfigWriteConflict):
            session.commit()
        assert "外部修改" in path.read_text(encoding="utf-8")
        monkeypatch.setattr(conflicts, "_handler", lambda _files: True)
        session.commit()
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert data["name"] == "草稿"
        assert data["content_version"] == 2
    finally:
        session.close()


def test_cancelled_immediate_scene_edit_does_not_leak_into_registry(tmp_path, monkeypatch):
    from lvjiang.core.scene.definition import SceneRegistry
    resolver = ConfigResolver(tmp_path / "system", tmp_path / "local", dev_mode=True)
    path = resolver.write_entity("scenes/general/sample.yaml", "key: sample\nname: 示例\n")
    registry = SceneRegistry(resolver=resolver)
    path.write_text("content_version: 1\nkey: sample\nname: 外部修改\n", encoding="utf-8")
    monkeypatch.setattr(conflicts, "_handler", lambda _files: False)
    with pytest.raises(conflicts.ConfigWriteConflict):
        registry.rename_scene("sample", "sample", "未保存的名称")
    assert registry.get_scene("sample").name == "外部修改"
    assert "未保存的名称" not in path.read_text(encoding="utf-8")


def test_new_layout_keeps_own_baselines_and_batches_multi_file_save(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from lvjiang.core.config import content
    from lvjiang.core.config import resolver as resolver_module
    from lvjiang.core.layout import manager as layout_manager
    from lvjiang.core.scene import registry as scene_registry

    resolver = ConfigResolver(config_dir=tmp_path, dev_mode=True)
    monkeypatch.setattr(resolver_module, "_resolver", resolver)
    monkeypatch.setattr(scene_registry, "SCENE_REGIONS", {"first": [], "second": []})
    # 新建布局的区域来自场景注册表（含独立任务包新增的 gameplay 场景），
    # 这里把「全部场景键」收窄成两个，避免断言随场景增删漂移；其余查询仍走真实注册表。
    _real_registry = scene_registry.get_registry()

    class _TwoSceneRegistry:
        def __getattr__(self, name):
            return getattr(_real_registry, name)

        def all_scene_keys(self):
            return ["first", "second"]

    monkeypatch.setattr(scene_registry, "get_registry", lambda: _TwoSceneRegistry())
    rebuild = Mock(wraps=content.content_changed)
    monkeypatch.setattr(content, "content_changed", rebuild)
    manager = layout_manager.LayoutConfigManager()
    layout = manager.new_layout("sample", "示例", activate=False)
    assert rebuild.call_count == 1
    assert set(layout._file_baselines) == {
        "layouts/_meta.json", "layouts/sample.yaml",
        "layouts/sample/first.json", "layouts/sample/second.json"}
    # 另一个读取上下文重置全局基线，不能撤掉此对象的保存保护。
    resolver.reset_edit_baselines()
    path = resolver.system_dir / "layouts/sample.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    doc["canvas"]["w_ratio"] = 0.5
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    monkeypatch.setattr(conflicts, "_handler", lambda _files: False)
    assert not manager.save_layout(layout)
    assert "磁盘配置已更新" in manager.last_save_error
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["canvas"]["w_ratio"] == 0.5
    monkeypatch.setattr(conflicts, "_handler", lambda _files: True)
    assert manager.save_layout(layout)
    monkeypatch.setattr(conflicts, "_handler", lambda _files: pytest.fail("确认保存后应更新基线"))
    assert manager.save_layout(layout)


def test_failed_nested_write_batch_flushes_saved_changes_once(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from lvjiang.core.config import content
    resolver = ConfigResolver(config_dir=tmp_path, dev_mode=True)
    rebuild = Mock(wraps=content.content_changed)
    monkeypatch.setattr(content, "content_changed", rebuild)
    with pytest.raises(RuntimeError, match="partial failure"):
        with resolver.batch_changes():
            resolver.write_entity("scenes/first.yaml", "key: first\nname: 示例\n")
            with resolver.batch_changes():
                resolver.write_entity("scenes/second.yaml", "key: second\nname: 示例\n")
            raise RuntimeError("partial failure")
    assert rebuild.call_count == 1
    assert content_index(tmp_path)["scenes"] == {"first": 1, "second": 1}
