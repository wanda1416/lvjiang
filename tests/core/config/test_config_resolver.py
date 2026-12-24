"""ConfigResolver 单测：模式判定 / 实体影子墓碑 / 聚合 diff 深合并 / 失效通知

全部在 tmp_path 上构造隔离实例，不触碰真实 config 目录。
"""

from pathlib import Path

import pytest
import yaml

from lvjiang.core.config.conflicts import ConfigWriteConflict
from lvjiang.core.config.merge import compute_diff, merge_doc
from lvjiang.core.config.resolver import (
    ConfigResolver,
    OverlayConfigResolver,
    SystemContentProtected,
)
from tests.case_matrix import case_matrix


@pytest.fixture
def dirs(tmp_path):
    system = tmp_path / "system"
    local = tmp_path / "local"
    system.mkdir()
    local.mkdir()
    return system, local


def _dev(dirs) -> ConfigResolver:
    return ConfigResolver(system_dir=dirs[0], local_dir=dirs[1], dev_mode=True)


def _user(dirs) -> ConfigResolver:
    return ConfigResolver(system_dir=dirs[0], local_dir=dirs[1], dev_mode=False)


# ─── 模式判定 ────────────────────────────────────────────

class TestModeDetection:
    def test_env_forces_dev(self, monkeypatch, tmp_path):
        import lvjiang.constants as constants
        monkeypatch.setattr(constants, "PROJECT_ROOT", tmp_path)  # 无 .git
        monkeypatch.setenv("LVJIANG_DEV_MODE", "1")
        assert ConfigResolver().is_dev_mode() is True

    def test_env_forces_user(self, monkeypatch, tmp_path):
        import lvjiang.constants as constants
        (tmp_path / ".git").mkdir()
        monkeypatch.setattr(constants, "PROJECT_ROOT", tmp_path)
        monkeypatch.setenv("LVJIANG_DEV_MODE", "0")
        assert ConfigResolver().is_dev_mode() is False

    def test_git_probe(self, monkeypatch, tmp_path):
        import lvjiang.constants as constants
        monkeypatch.delenv("LVJIANG_DEV_MODE", raising=False)
        monkeypatch.setattr(constants, "PROJECT_ROOT", tmp_path)
        assert ConfigResolver().is_dev_mode() is False
        (tmp_path / ".git").mkdir()
        assert ConfigResolver().is_dev_mode() is True

    def test_explicit_override_wins(self, monkeypatch):
        monkeypatch.setenv("LVJIANG_DEV_MODE", "1")
        assert ConfigResolver(dev_mode=False).is_dev_mode() is False


# ─── 实体文件：影子 / 枚举 / 墓碑 ─────────────────────────

class TestEntity:
    def test_local_shadow_overrides_system(self, dirs):
        system, local = dirs
        (system / "scenes").mkdir()
        (system / "scenes" / "a.yaml").write_text("layer: system", encoding="utf-8")
        (local / "scenes").mkdir()
        (local / "scenes" / "a.yaml").write_text("layer: local", encoding="utf-8")
        r = _user(dirs)
        assert r.resolve_read("scenes/a.yaml") == local / "scenes" / "a.yaml"

    def test_resolve_read_falls_back_to_system(self, dirs):
        system, _ = dirs
        (system / "scenes").mkdir()
        (system / "scenes" / "a.yaml").write_text("x", encoding="utf-8")
        r = _user(dirs)
        assert r.resolve_read("scenes/a.yaml") == system / "scenes" / "a.yaml"
        assert r.resolve_read("scenes/missing.yaml") is None

    def test_enumerate_union_and_skip_underscore(self, dirs):
        system, local = dirs
        (system / "workflows").mkdir()
        (system / "workflows" / "a.wf").write_text("", encoding="utf-8")
        (system / "workflows" / "_draft.wf").write_text("", encoding="utf-8")
        (local / "workflows").mkdir()
        (local / "workflows" / "a.wf").write_text("", encoding="utf-8")  # 同名遮盖
        (local / "workflows" / "b.wf").write_text("", encoding="utf-8")
        r = _user(dirs)
        assert r.enumerate_entities("workflows", "*.wf") == ["a.wf", "b.wf"]

    def test_write_entity_routes_by_mode(self, dirs):
        system, local = dirs
        _dev(dirs).write_entity("layouts/x.json", "{}")
        assert (system / "layouts" / "x.json").exists()
        _user(dirs).write_entity("layouts/y.json", "{}")
        assert (local / "layouts" / "y.json").exists()
        assert not (system / "layouts" / "y.json").exists()

    def test_write_entity_bytes(self, dirs):
        _, local = dirs
        target = _user(dirs).write_entity("references/g/a.png", b"\x89PNG")
        assert target == local / "references" / "g" / "a.png"
        assert target.read_bytes() == b"\x89PNG"

    def test_delete_entity_dev_removes_system(self, dirs):
        system, local = dirs
        (system / "scenes").mkdir()
        (system / "scenes" / "a.yaml").write_text("x", encoding="utf-8")
        _dev(dirs).delete_entity("scenes/a.yaml")
        assert not (system / "scenes" / "a.yaml").exists()
        assert not (local / "scenes" / "a.yaml.deleted").exists()

    def test_delete_entity_user_refuses_system(self, dirs):
        """系统实体不允许用户删除：不落墓碑、不隐藏，直接拒绝。"""
        system, local = dirs
        (system / "scenes").mkdir()
        (system / "scenes" / "a.yaml").write_text("x", encoding="utf-8")
        r = _user(dirs)
        with pytest.raises(SystemContentProtected):
            r.delete_entity("scenes/a.yaml")
        assert (system / "scenes" / "a.yaml").exists()
        assert not (local / "scenes" / "a.yaml.deleted").exists()
        assert r.resolve_read("scenes/a.yaml") is not None


    def test_delete_entity_user_local_only(self, dirs):
        _, local = dirs
        (local / "scenes").mkdir()
        (local / "scenes" / "mine.yaml").write_text("x", encoding="utf-8")
        _user(dirs).delete_entity("scenes/mine.yaml")
        assert not (local / "scenes" / "mine.yaml").exists()
        # system 无同名 → 不落墓碑
        assert not (local / "scenes" / "mine.yaml.deleted").exists()

    # ─── 放弃覆盖（还原为系统）──────────────────────────

    def test_revert_drops_local_shadow(self, dirs):
        system, local = dirs
        (system / "scenes").mkdir()
        (local / "scenes").mkdir()
        (system / "scenes" / "a.yaml").write_text("factory", encoding="utf-8")
        (local / "scenes" / "a.yaml").write_text("mine", encoding="utf-8")
        r = _user(dirs)
        assert r.revert_entity_to_system("scenes/a.yaml") is True
        assert not (local / "scenes" / "a.yaml").exists()
        assert r.resolve_read("scenes/a.yaml").read_text(encoding="utf-8") == "factory"

    def test_revert_without_shadow_is_noop(self, dirs):
        system, _ = dirs
        (system / "scenes").mkdir()
        (system / "scenes" / "a.yaml").write_text("factory", encoding="utf-8")
        assert _user(dirs).revert_entity_to_system("scenes/a.yaml") is False

    def test_revert_refuses_when_no_factory_version(self, dirs):
        """纯本地实体没有系统版本，还原就等于删除——那条路归 delete_entity"""
        _, local = dirs
        (local / "scenes").mkdir()
        (local / "scenes" / "mine.yaml").write_text("mine", encoding="utf-8")
        with pytest.raises(SystemContentProtected):
            _user(dirs).revert_entity_to_system("scenes/mine.yaml")
        assert (local / "scenes" / "mine.yaml").exists()


# ─── 聚合：合并与 diff 纯函数 ─────────────────────────────

class TestMergeAndDiff:


    def test_merge_does_not_mutate_inputs(self):
        base = {"a": {"x": 1}}
        overlay = {"a": {"x": 2}}
        merge_doc(base, overlay)
        assert base == {"a": {"x": 1}}

    @case_matrix("desired", [
        {},
        {"a": 1},
        {"a": {"b": {"c": [1, 2]}}, "d": "s"},
        {"lst": [3, 2, 1]},
        {"a": {"kept": 1}},
    ])
    def test_roundtrip_identity(self, desired):
        base = {"a": {"b": {"c": [9]}, "kept": 1, "gone": 2}, "top": True}
        diff = compute_diff(base, desired)
        assert merge_doc(base, diff) == desired


# ─── 聚合：load_merged / save_merged ─────────────────────

class TestAggregateIO:
    def _write_system(self, dirs, doc):
        (dirs[0] / "scenes.yaml").write_text(
            yaml.dump(doc, allow_unicode=True), encoding="utf-8")


    def test_yaml_parse_cache_returns_isolated_documents(
            self, dirs, monkeypatch):
        self._write_system(dirs, {"nested": {"value": 1}})
        r = _user(dirs)
        calls = 0
        original = yaml.safe_load

        def counted(stream):
            nonlocal calls
            calls += 1
            return original(stream)

        monkeypatch.setattr(yaml, "safe_load", counted)
        first = r.load_system("scenes.yaml")
        first["nested"]["value"] = 99

        assert r.load_system("scenes.yaml") == {"nested": {"value": 1}}
        assert calls == 1

    def test_yaml_parse_cache_tracks_external_file_changes(self, dirs):
        self._write_system(dirs, {"value": 1})
        r = _user(dirs)
        assert r.load_system("scenes.yaml") == {"value": 1}

        self._write_system(dirs, {"value": 200})

        assert r.load_system("scenes.yaml") == {"value": 200}

    def test_notify_explicitly_invalidates_same_stamp_and_size(self, dirs):
        path = dirs[0] / "scenes.yaml"
        path.write_text("value: 1\n", encoding="utf-8")
        old_stat = path.stat()
        r = _user(dirs)
        assert r.load_system("scenes.yaml") == {"value": 1}

        path.write_text("value: 2\n", encoding="utf-8")
        path.touch()
        import os
        os.utime(path, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
        r._notify("scenes.yaml")

        assert r.load_system("scenes.yaml") == {"value": 2}

    def test_save_merged_dev_writes_full_system(self, dirs):
        system, local = dirs
        self._write_system(dirs, {"a": 1})
        _dev(dirs).save_merged("scenes.yaml", {"a": 2, "b": 3})
        on_disk = yaml.safe_load((system / "scenes.yaml").read_text(encoding="utf-8"))
        assert on_disk == {"a": 2, "b": 3}
        assert not (local / "scenes.yaml").exists()

    def test_save_merged_user_writes_min_diff(self, dirs):
        system, local = dirs
        self._write_system(dirs, {"a": 1, "b": {"c": 2, "d": 3}})
        r = _user(dirs)
        r.save_merged("scenes.yaml", {"a": 1, "b": {"c": 20}})
        overlay = yaml.safe_load((local / "scenes.yaml").read_text(encoding="utf-8"))
        # b.d 未在 DELETABLE_PATHS 声明 → 不允许删除系统内容，只记下改动的 c
        assert overlay == {"b": {"c": 20}}
        # system 原样
        assert yaml.safe_load((system / "scenes.yaml").read_text(
            encoding="utf-8")) == {"a": 1, "b": {"c": 2, "d": 3}}
        # 合并视图：改动生效，未被允许删除的 d 保留
        assert r.load_merged("scenes.yaml") == {"a": 1, "b": {"c": 20, "d": 3}}

    def test_save_merged_user_empty_diff_deletes_overlay(self, dirs):
        _, local = dirs
        self._write_system(dirs, {"a": 1})
        (local / "scenes.yaml").write_text("a: 99", encoding="utf-8")
        _user(dirs).save_merged("scenes.yaml", {"a": 1})  # 回到 system 原值
        assert not (local / "scenes.yaml").exists()


# ─── 失效通知 ────────────────────────────────────────────

class TestChangeNotify:
    def test_listener_receives_rel_path(self, dirs):
        r = _dev(dirs)
        got = []
        r.add_change_listener(got.append)
        r.write_entity("scenes/a.yaml", "x")
        r.delete_entity("scenes/a.yaml")
        r.save_merged("scenes.yaml", {"a": 1})
        assert got == ["scenes/a.yaml", "scenes/a.yaml", "scenes.yaml"]

    def test_listener_exception_does_not_block(self, dirs):
        r = _dev(dirs)
        got = []

        def bad(_):
            raise RuntimeError("boom")

        r.add_change_listener(bad)
        r.add_change_listener(got.append)
        r.write_entity("scenes/a.yaml", "x")
        assert got == ["scenes/a.yaml"]

    def test_remove_listener(self, dirs):
        r = _dev(dirs)
        got = []
        r.add_change_listener(got.append)
        r.remove_change_listener(got.append)
        r.write_entity("scenes/a.yaml", "x")
        assert got == []


# ─── 注册表列表（可增长的条目登记表） ──────────────────────

class TestRegistryList:
    """注册表列表存增量，系统新增条目不会被 local 冻住。

    普通列表整键替换是对的（``quality_thresholds.武器: [gold]`` 这类枚举设定
    用户就是要覆盖）；但 exposed / layout_scenes.* / base_rules 是登记表，
    local 存下完整列表会导致后续版本新增的条目永远进不了合并视图。
    """

    REG = ("exposed",)

    def test_added_appends_without_freezing_base(self):
        base = {"exposed": ["a", "b"]}
        local = {"exposed": {"__added__": ["mine"]}}
        assert merge_doc(base, local, self.REG)["exposed"] == ["a", "b", "mine"]
        # 系统后来新增 c —— 必须自动出现
        base2 = {"exposed": ["a", "b", "c"]}
        assert merge_doc(base2, local, self.REG)["exposed"] == ["a", "b", "c", "mine"]

    def test_removed_hides_base_entry(self):
        base = {"exposed": ["a", "b", "c"]}
        local = {"exposed": {"__removed__": ["b"]}}
        assert merge_doc(base, local, self.REG)["exposed"] == ["a", "c"]

    def test_removal_persists_while_new_entries_still_appear(self):
        """用户主动隐藏的保持隐藏，同时不挡住系统新增。"""
        local = {"exposed": {"__removed__": ["b"], "__added__": ["mine"]}}
        merged = merge_doc({"exposed": ["a", "b", "c", "new"]}, local, self.REG)
        assert merged["exposed"] == ["a", "c", "new", "mine"]

    def test_order_applied_and_unknown_appended(self):
        """__order__ 没提到的条目（系统新增）排末尾，宁可靠后也不能消失。"""
        base = {"exposed": ["a", "b", "later"]}
        local = {"exposed": {"__order__": ["b", "a"]}}
        assert merge_doc(base, local, self.REG)["exposed"] == ["b", "a", "later"]

    def test_diff_records_only_user_change(self):
        base = {"exposed": ["a", "b"]}
        diff = compute_diff(base, {"exposed": ["a", "b", "mine"]}, self.REG)
        assert diff == {"exposed": {"__added__": ["mine"]}}


    def test_diff_writes_order_only_when_reordered(self):
        base = {"exposed": ["a", "b", "c"]}
        diff = compute_diff(base, {"exposed": ["c", "a", "b"]}, self.REG)
        assert diff["exposed"]["__order__"] == ["c", "a", "b"]

    @case_matrix("desired", [
        ["a", "b", "c"],          # 不变
        ["a", "b", "c", "mine"],  # 新增
        ["a", "c"],               # 删除
        ["c", "b", "a"],          # 重排
        ["mine", "c"],            # 增删重排同时发生
        [],                       # 全部取消
    ])
    def test_roundtrip_identity(self, desired):
        base = {"exposed": ["a", "b", "c"]}
        diff = compute_diff(base, {"exposed": desired}, self.REG)
        assert merge_doc(base, diff, self.REG)["exposed"] == desired

    def test_plain_list_still_replaces(self):
        """存量 local 写死的完整列表保持原语义，不做推断。

        无法区分「用户主动删了某条」和「那条当时还不存在」，硬转会误伤；
        用户下次保存时 compute_diff 会自动转成增量形式。
        """
        base = {"exposed": ["a", "b", "c"]}
        assert merge_doc(base, {"exposed": ["a"]}, self.REG)["exposed"] == ["a"]


class TestRegistryIdentityList:
    """按身份对齐的注册表：改一条只落那一条，预置条目不可删除。

    ``app.yaml`` 的 ``envs`` / ``plans`` 是带稳定 key 的登记表。不按身份对齐
    时，改一个显示名就变成「删一条 + 加一条」，被改的条目合并时挪到末尾，
    ``diff_registry_list`` 只能退化成写整张 ``__order__``，local 又冻住了整张表，
    系统后续新增的环境/方案再也进不到合并视图。
    """

    REG = ("envs",)
    IDENT = {"envs": "key"}
    BASE = {
        "envs": [
            {"key": "android", "name": "安卓"},
            {"key": "desktop", "name": "桌面"},
        ]
    }

    def _diff(self, desired: dict) -> dict:
        return compute_diff(self.BASE, desired, self.REG, identity=self.IDENT)

    def test_edit_records_only_the_edited_entry(self):
        desired = {"envs": [
            {"key": "android", "name": "安卓手机"},
            {"key": "desktop", "name": "桌面"},
        ]}
        assert self._diff(desired) == {
            "envs": {"__added__": [{"key": "android", "name": "安卓手机"}]}}

    def test_edited_entry_keeps_position_and_later_system_entries_appear(self):
        """改过的条目原位替换，系统后来新增的环境仍然自动出现。"""
        diff = self._diff({"envs": [
            {"key": "android", "name": "安卓手机"},
            {"key": "desktop", "name": "桌面"},
        ]})
        later = {"envs": [
            {"key": "android", "name": "安卓"},
            {"key": "desktop", "name": "桌面"},
            {"key": "emulator", "name": "模拟器"},
        ]}
        merged = merge_doc(later, diff, self.REG, identity=self.IDENT)["envs"]
        assert [item["key"] for item in merged] == ["android", "desktop", "emulator"]
        assert merged[0]["name"] == "安卓手机"
        assert merged[1]["name"] == "桌面"

    def test_user_added_entry_appended(self):
        desired = {"envs": [*self.BASE["envs"], {"key": "mine", "name": "我的"}]}
        diff = self._diff(desired)
        assert diff == {"envs": {"__added__": [{"key": "mine", "name": "我的"}]}}
        merged = merge_doc(self.BASE, diff, self.REG, identity=self.IDENT)
        assert [item["key"] for item in merged["envs"]] == [
            "android", "desktop", "mine"]

    def test_missing_system_entry_is_restored_not_removed(self):
        """预置条目不可删除：少了就补回原位，且不写 __removed__。"""
        diff = self._diff({"envs": [self.BASE["envs"][0]]})
        assert diff == {}
        assert merge_doc(self.BASE, diff, self.REG, identity=self.IDENT) == self.BASE

    @case_matrix("desired", [
        BASE["envs"],                                            # 不变
        [{"key": "android", "name": "改名"}, BASE["envs"][1]],    # 改值
        [*BASE["envs"], {"key": "mine", "name": "我的"}],         # 新增
        list(reversed(BASE["envs"])),                            # 重排
        [],                                                      # 全丢（应补回）
    ])
    def test_roundtrip_keeps_restored_entries(self, desired):
        """合并结果 = 用户目标 + 被补回的预置条目，两边的条目都不能少。"""
        merged = merge_doc(
            self.BASE, self._diff({"envs": desired}), self.REG,
            identity=self.IDENT)["envs"]
        merged_keys = {item["key"] for item in merged}
        for preset in self.BASE["envs"]:
            assert preset["key"] in merged_keys
        for item in desired:
            assert item in merged


class TestRegistryThroughResolver:
    """经 load_merged / save_merged 走完整路径，验证按文件名选用注册表声明。

    REGISTRY_LIST_PATHS 本身只声明 core 自己拥有的 scenes.yaml——插件私有
    配置文件的路径由插件经 register_registry_list_paths 注册（见
    apps/yysls/runtime/assembly/config_policy.py），core 测试不该假定任何插件路径已
    注册，故这里用 monkeypatch 造一个域中立的示例路径来验证机制本身。
    """

    DEMO_REL = "demo.yaml"

    @pytest.fixture(autouse=True)
    def _demo_registry(self, monkeypatch):
        import lvjiang.core.config.resolver as cr
        monkeypatch.setattr(cr, "REGISTRY_LIST_PATHS", {self.DEMO_REL: ("base_rules",)})

    def _write(self, path, doc):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.dump(doc, allow_unicode=True), encoding="utf-8")

    def test_user_save_writes_increment_only(self, dirs):
        system, local = dirs
        self._write(system / self.DEMO_REL,
                    {"base_rules": ["a", "b"], "switches": {}})
        r = _user(dirs)
        r.save_merged(self.DEMO_REL,
                      {"base_rules": ["a", "b", "mine"], "switches": {}})
        saved = yaml.safe_load(
            (local / self.DEMO_REL).read_text(encoding="utf-8"))
        assert saved == {"base_rules": {"__added__": ["mine"]}}

    def test_system_addition_reaches_user_after_upgrade(self, dirs):
        """本 bug 的回归点：用户存过 local 之后仍能看到系统新增的脚本。"""
        system, local = dirs
        self._write(system / self.DEMO_REL,
                    {"base_rules": ["a", "b"], "switches": {}})
        r = _user(dirs)
        r.save_merged(self.DEMO_REL,
                      {"base_rules": ["a", "b", "mine"], "switches": {}})
        # 发新版：系统多了 c
        self._write(system / self.DEMO_REL,
                    {"base_rules": ["a", "b", "c"], "switches": {}})
        assert r.load_merged(self.DEMO_REL)["base_rules"] == [
            "a", "b", "c", "mine"]

    def test_unlisted_file_keeps_replace_semantics(self, dirs):
        system, local = dirs
        self._write(system / "app.yaml", {"lst": [1, 2]})
        self._write(local / "app.yaml", {"lst": [9]})
        assert _user(dirs).load_merged("app.yaml")["lst"] == [9]


# ─── 删除白名单（默认禁止删除系统内容） ────────────────────

class TestDeletionAllowlist:
    """系统配置是开发者提供的初始内容，默认不允许 local 删除。

    用户该做的是改值、复制、另存为、新建；想停用某项走激活机制
    （调律规则的 tuning_rules 开关、脚本的 exposed 暴露列表），
    而不是删掉定义本身。确需支持删除的场景在 DELETABLE_PATHS 里声明。
    """

    def _write_system(self, dirs, rel, doc):
        path = dirs[0] / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.dump(doc, allow_unicode=True), encoding="utf-8")

    def test_unregistered_deletion_suppressed(self, dirs):
        self._write_system(dirs, "demo.yaml",
                           {"schools": {"系统流派": {"v": 1}}})
        r = _user(dirs)
        doc = r.load_merged("demo.yaml")
        doc["schools"].pop("系统流派")
        r.save_merged("demo.yaml", doc)
        assert "系统流派" in r.load_merged("demo.yaml")["schools"]

    def test_top_level_key_never_lost_to_partial_save(self, dirs):
        """调用方只传部分文档时，其余顶层键不会被判成删除。

        save_merged 的入参语义是完整文档，但违约的代价不该是用户配置崩掉。
        """
        self._write_system(dirs, "app.yaml",
                           {"input_simulation": {"a": 1}, "feature_flags": {"x": True}})
        r = _user(dirs)
        r.save_merged("app.yaml", {"input_simulation": {"a": 9}})
        merged = r.load_merged("app.yaml")
        assert merged["feature_flags"] == {"x": True}
        assert merged["input_simulation"] == {"a": 9}

    def test_user_created_entry_freely_deletable(self, dirs):
        """用户自建的条目不在 system 基底里，删除它压根不产生 __deleted__。

        这正是「默认禁止删除」能同时满足两边的原因：挡住的只有系统内容。
        """
        self._write_system(dirs, "demo.yaml",
                           {"schools": {"系统流派": {"v": 1}}})
        r = _user(dirs)
        doc = r.load_merged("demo.yaml")
        doc["schools"]["我的流派"] = {"v": 9}
        r.save_merged("demo.yaml", doc)
        assert "我的流派" in r.load_merged("demo.yaml")["schools"]

        doc = r.load_merged("demo.yaml")
        doc["schools"].pop("我的流派")
        r.save_merged("demo.yaml", doc)
        merged = r.load_merged("demo.yaml")
        assert "我的流派" not in merged["schools"]
        assert "系统流派" in merged["schools"]


    def test_dev_mode_can_still_remove_keys(self, dirs):
        """开发模式全量写 system —— 开发者编排系统配置不受白名单约束。"""
        self._write_system(dirs, "app.yaml", {"a": 1, "b": 2})
        _dev(dirs).save_merged("app.yaml", {"a": 1})
        saved = yaml.safe_load((dirs[0] / "app.yaml").read_text(encoding="utf-8"))
        assert saved == {"a": 1}


class TestProtectedLists:
    """列表型系统内容：不许移除，但可改值、可新增、可重排

    列表走整键替换，绕开了 __deleted__ 那条保护——用户存一份少了几项的
    列表就把系统条目抹掉了。这里按条目身份字段比对补回。

    PROTECTED_LIST_PATHS 本身对 core 保持空表——插件私有配置文件的受保护
    列表由插件经 register_protected_list_paths 注册（见
    apps/yysls/runtime/assembly/config_policy.py）。这里用 monkeypatch 造一个域中立
    的示例路径验证机制本身，不假定任何插件路径已注册。
    """

    REL = "demo.yaml"
    BASE = {
        "weapon_types": [
            {"name": "剑", "wuxue_affix": "剑武学增伤"},
            {"name": "枪", "wuxue_affix": "枪武学增伤"},
        ],
        "level_configs": [{"level": 91}, {"level": 100}, {"level": 110}],
    }

    @pytest.fixture(autouse=True)
    def _demo_protected(self, monkeypatch):
        import lvjiang.core.config.resolver as cr
        monkeypatch.setattr(cr, "PROTECTED_LIST_PATHS", {
            self.REL: {"weapon_types": "name", "level_configs": "level"},
        })

    def _resolver(self, dirs):
        path = dirs[0] / self.REL
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.dump(self.BASE, allow_unicode=True), encoding="utf-8")
        return _user(dirs)

    def _roundtrip(self, r, mutate):
        doc = r.load_merged(self.REL)
        mutate(doc)
        r.save_merged(self.REL, doc)
        return r.load_merged(self.REL)

    def test_factory_entry_cannot_be_removed(self, dirs):
        r = self._resolver(dirs)
        merged = self._roundtrip(r, lambda d: d.__setitem__(
            "weapon_types", [w for w in d["weapon_types"] if w["name"] != "剑"]))
        assert [w["name"] for w in merged["weapon_types"]] == ["剑", "枪"]

    def test_factory_entry_value_change_kept(self, dirs):
        r = self._resolver(dirs)
        merged = self._roundtrip(
            r, lambda d: d["weapon_types"][0].__setitem__("wuxue_affix", "我改的"))
        assert merged["weapon_types"][0]["wuxue_affix"] == "我改的"

    def test_user_added_entry_kept(self, dirs):
        r = self._resolver(dirs)
        merged = self._roundtrip(r, lambda d: d["weapon_types"].append(
            {"name": "我的武器", "wuxue_affix": "x"}))
        assert [w["name"] for w in merged["weapon_types"]] == ["剑", "枪", "我的武器"]

    def test_user_added_entry_still_deletable(self, dirs):
        """用户自己加的条目不受保护，加完能删掉。"""
        r = self._resolver(dirs)
        self._roundtrip(r, lambda d: d["weapon_types"].append({"name": "我的武器"}))
        merged = self._roundtrip(r, lambda d: d.__setitem__(
            "weapon_types", [w for w in d["weapon_types"] if w["name"] != "我的武器"]))
        assert [w["name"] for w in merged["weapon_types"]] == ["剑", "枪"]

    def test_missing_entry_restored_near_original_position(self, dirs):
        r = self._resolver(dirs)
        merged = self._roundtrip(r, lambda d: d.__setitem__(
            "level_configs", [c for c in d["level_configs"] if c["level"] != 100]))
        assert [c["level"] for c in merged["level_configs"]] == [91, 100, 110]

    def test_user_reorder_respected(self, dirs):
        r = self._resolver(dirs)
        merged = self._roundtrip(r, lambda d: d.__setitem__(
            "level_configs",
            [{"level": 110}, {"level": 91}, {"level": 100}, {"level": 120}]))
        assert [c["level"] for c in merged["level_configs"]] == [110, 91, 100, 120]

    def test_dev_mode_can_remove(self, dirs):
        """开发模式全量写 system，编排系统内容不受保护。"""
        path = dirs[0] / self.REL
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.dump(self.BASE, allow_unicode=True), encoding="utf-8")
        r = _dev(dirs)
        doc = r.load_merged(self.REL)
        doc["weapon_types"] = [w for w in doc["weapon_types"] if w["name"] != "剑"]
        r.save_merged(self.REL, doc)
        assert [w["name"] for w in r.load_merged(self.REL)["weapon_types"]] == ["枪"]

    def test_unprotected_list_still_replaced(self, dirs):
        r = self._resolver(dirs)
        merged = self._roundtrip(r, lambda d: d.__setitem__("其他列表", [1]))
        assert merged["其他列表"] == [1]


class TestWriteIsMinimal:
    """写盘要最小范围：内容没变就不落盘。

    用户模式下这一步尤其要紧——实体文件是**整文件影子**（local 有就完全
    顶掉 system/remote，不合并），给一个其实没改过的文件生成 local 影子，
    等于让它从此收不到任何系统更新与在线下发。场景编辑器里"什么都没改、
    随手点一下保存"曾会把整个布局 25 个场景全部冻住。
    """

    def test_no_shadow_created_when_content_matches_system(self, dirs):
        system, local = dirs
        (system / "scenes").mkdir()
        (system / "scenes" / "a.yaml").write_text("key: a\n", encoding="utf-8")
        _user(dirs).write_entity("scenes/a.yaml", "key: a\n")
        assert not (local / "scenes" / "a.yaml").exists()

    def test_force_creates_shadow_for_identical_content(self, dirs):
        """显式「复制到本地」要能穿过这道闸——内容本来就与系统逐字相同"""
        system, local = dirs
        (system / "scenes").mkdir()
        (system / "scenes" / "a.yaml").write_text("key: a\n", encoding="utf-8")
        _user(dirs).write_entity("scenes/a.yaml", "key: a\n", force=True)
        assert (local / "scenes" / "a.yaml").read_text(encoding="utf-8") == "content_version: 1\nkey: a\n"

    def test_real_change_still_written(self, dirs):
        system, local = dirs
        (system / "scenes").mkdir()
        (system / "scenes" / "a.yaml").write_text("key: a\n", encoding="utf-8")
        _user(dirs).write_entity("scenes/a.yaml", "key: b\n")
        assert (local / "scenes" / "a.yaml").read_text(encoding="utf-8") == "content_version: 1\nkey: b\n"

    def test_rewriting_identical_content_does_not_touch_file(self, dirs):
        _, local = dirs
        r = _user(dirs)
        r.write_entity("scenes/a.yaml", "key: a\n")
        target = local / "scenes" / "a.yaml"
        before = target.stat().st_mtime_ns
        r.write_entity("scenes/a.yaml", "key: a\n")
        assert target.stat().st_mtime_ns == before

    def test_crlf_on_disk_still_detected_as_noop(self, dirs):
        """盘上 CRLF、入参 LF 时也要认出是空操作。

        ``write_text`` 在 Windows 上把 ``\n`` 换成 ``\r\n`` 落盘。若拿入参的
        ``\n`` 去和盘上的 ``\r\n`` 逐字节比，永远不相等——空操作检测整个
        失效，"随手点一下保存就把整个布局冻成 local 影子"在 Windows 上照旧
        发生（本机 Linux 不做转换，所以只在 Windows 上炸，CI 发现不了）。
        这里直接写 CRLF 字节来复现该环境。
        """
        system, local = dirs
        (system / "scenes").mkdir()
        (system / "scenes" / "a.yaml").write_bytes(b"key: a\r\n")
        _user(dirs).write_entity("scenes/a.yaml", "key: a\n")
        assert not (local / "scenes" / "a.yaml").exists()


# ─── 编辑基线：打开编辑器时对齐，之后仍能检测 ────────────────

class TestEditBaselines:
    """打开编辑器时读到的内容必须成为基线。

    基线只在进程首次读取时记录，``reload`` 不会刷新它。若打开对话框时不
    同步，保存就会拿启动那一刻的旧字节比对，把打开前（在线下发、另一个
    实例、外部编辑器）的改动报成「编辑期间磁盘被改」。
    """

    @pytest.fixture(autouse=True)
    def _no_conflict_handler(self):
        from lvjiang.core.config.conflicts import set_conflict_handler

        set_conflict_handler(None)
        yield
        set_conflict_handler(None)

    @staticmethod
    def _scene(dirs, name: str, version: int, layer: str) -> Path:
        system, _local = dirs
        (system / "scenes").mkdir(exist_ok=True)
        path = system / "scenes" / name
        path.write_text(
            f"content_version: {version}\nlayer: {layer}\n", encoding="utf-8")
        return path

    def test_open_adopts_changes_made_before_it(self, dirs):
        """打开前磁盘已变：reload 读到的内容成为基线，保存不该报冲突。"""
        r = _dev(dirs)
        path = self._scene(dirs, "a.yaml", 1, "system")
        r.resolve_read("scenes/a.yaml")             # 启动时首次读取
        self._scene(dirs, "a.yaml", 2, "updated")   # 打开前的外部改动
        r.resolve_read("scenes/a.yaml")             # 对话框 reload
        r.renew_edit_baselines(["scenes/a.yaml"])

        r.write_entity("scenes/a.yaml", "content_version: 2\nlayer: edited\n")

        assert path.read_text(encoding="utf-8").endswith("layer: edited\n")

    def test_write_after_open_still_conflicts(self, dirs):
        """打开之后的并发写入仍必须被发现。"""
        r = _dev(dirs)
        self._scene(dirs, "a.yaml", 1, "system")
        r.resolve_read("scenes/a.yaml")
        r.renew_edit_baselines(["scenes/a.yaml"])
        self._scene(dirs, "a.yaml", 2, "concurrent")

        with pytest.raises(ConfigWriteConflict):
            r.write_entity(
                "scenes/a.yaml", "content_version: 2\nlayer: edited\n")

    def test_renew_does_not_touch_other_files(self, dirs):
        """只刷新点名的文件，同时打开的别的编辑器照旧做并发检查。"""
        r = _dev(dirs)
        self._scene(dirs, "a.yaml", 1, "a")
        self._scene(dirs, "b.yaml", 1, "b")
        r.resolve_read("scenes/a.yaml")
        r.resolve_read("scenes/b.yaml")
        self._scene(dirs, "b.yaml", 2, "b-updated")

        r.renew_edit_baselines(["scenes/a.yaml"])

        with pytest.raises(ConfigWriteConflict):
            r.write_entity("scenes/b.yaml", "content_version: 2\nlayer: b\n")

    def test_crlf_shadow_not_rewritten(self, dirs):
        """已有 CRLF 影子时，写入等价的 LF 内容不该刷新文件。"""
        _, local = dirs
        (local / "scenes").mkdir()
        target = local / "scenes" / "a.yaml"
        target.write_bytes(b"key: a\r\n")
        before = target.stat().st_mtime_ns
        _user(dirs).write_entity("scenes/a.yaml", "key: a\n")
        assert target.stat().st_mtime_ns == before


    def test_dev_mode_creates_factory_file_even_if_local_matches(self, dirs):
        """开发模式不能拿 local 影子比对：作者新建系统文件不是空操作。"""
        system, local = dirs
        (local / "scenes").mkdir()
        (local / "scenes" / "a.yaml").write_text("key: a\n", encoding="utf-8")
        _dev(dirs).write_entity("scenes/a.yaml", "key: a\n")
        assert (system / "scenes" / "a.yaml").exists()

    def test_save_merged_skips_identical_overlay(self, dirs):
        _, local = dirs
        self_path = local / "app.yaml"
        (dirs[0] / "app.yaml").write_text("a: 1\n", encoding="utf-8")
        r = _user(dirs)
        r.save_merged("app.yaml", {"a": 2})
        before = self_path.stat().st_mtime_ns
        r.save_merged("app.yaml", {"a": 2})
        assert self_path.stat().st_mtime_ns == before

    def test_save_merged_creates_nothing_when_matching_system(self, dirs):
        _, local = dirs
        (dirs[0] / "app.yaml").write_text("a: 1\n", encoding="utf-8")
        _user(dirs).save_merged("app.yaml", {"a": 1})
        assert not (local / "app.yaml").exists()


class TestOverlayConfigResolver:
    def _make_overlay(self, tmp_path):
        base_sys = tmp_path / "base_sys"
        base_loc = tmp_path / "base_loc"
        pkg_sys = tmp_path / "pkg_sys"
        pkg_loc = tmp_path / "pkg_loc"
        for d in (base_sys, base_loc, pkg_sys, pkg_loc):
            d.mkdir()
        base = ConfigResolver(system_dir=base_sys, local_dir=base_loc, dev_mode=False)
        pkg = ConfigResolver(system_dir=pkg_sys, local_dir=pkg_loc, dev_mode=False)
        return OverlayConfigResolver(base, pkg), base_sys, pkg_sys

    def test_templates_resolved_from_package_first(self, tmp_path):
        overlay, _, pkg_sys = self._make_overlay(tmp_path)
        tpl = pkg_sys / "templates" / "a.png"
        tpl.parent.mkdir(parents=True)
        tpl.write_bytes(b"png")

        assert overlay.exists("templates/a.png") is True
        assert overlay.resolve_read("templates/a.png") == tpl

    def test_templates_fall_back_to_base(self, tmp_path):
        overlay, base_sys, _ = self._make_overlay(tmp_path)
        tpl = base_sys / "templates" / "b.png"
        tpl.parent.mkdir(parents=True)
        tpl.write_bytes(b"png")

        assert overlay.exists("templates/b.png") is True
        assert overlay.resolve_read("templates/b.png") == tpl

    def test_non_templates_ignore_package(self, tmp_path):
        overlay, base_sys, pkg_sys = self._make_overlay(tmp_path)
        pkg_scene = pkg_sys / "scenes" / "only_pkg.yaml"
        pkg_scene.parent.mkdir(parents=True)
        pkg_scene.write_text("k: 1\n", encoding="utf-8")

        base_scene = base_sys / "scenes" / "in_base.yaml"
        base_scene.parent.mkdir(parents=True)
        base_scene.write_text("k: 2\n", encoding="utf-8")

        assert overlay.exists("scenes/only_pkg.yaml") is False
        assert overlay.exists("scenes/in_base.yaml") is True

    def test_missing_path_returns_false(self, tmp_path):
        overlay, _, _ = self._make_overlay(tmp_path)
        assert overlay.exists("templates/missing.png") is False
        assert overlay.exists("scenes/missing.yaml") is False
