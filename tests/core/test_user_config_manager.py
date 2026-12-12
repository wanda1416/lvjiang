"""UserConfigManager CRUD 测试

覆盖 User 数据类序列化 + UserConfigManager 的增删查改 + 激活用户切换。
"""

import pytest

from lvjiang.core.config.session import reset_session_store
from lvjiang.core.users.document import (
    User,
    UserConfigManager,
    load_user_metadata,
    mutate_user_metadata,
    resolve_active_username,
    save_user_metadata,
)
from tests.case_matrix import case_matrix


@pytest.fixture
def session_env(tmp_path, monkeypatch):
    """隔离的 session 环境"""
    from lvjiang import constants
    session_path = tmp_path / "session.json"
    monkeypatch.setattr(constants, "SESSION_PATH", session_path)
    monkeypatch.setattr(constants, "USERS_DIR", tmp_path / "users")
    reset_session_store()
    yield session_path
    reset_session_store()


# ─── User 数据类 ──────────────────────────────────────────

class TestUser:


    def test_roundtrip(self):
        u = User(name="王五", created_at="2026-08-01T12:00:00")
        u2 = User.from_dict(u.to_dict())
        assert u2.name == u.name
        assert u2.created_at == u.created_at

    def test_metadata_edit_preserves_plugin_extension_fields(self, tmp_path):
        save_user_metadata(User("tester", extra_fields={"sample": {"value": 3}}), tmp_path)
        user = load_user_metadata("tester", tmp_path)
        assert user is not None
        user.avatar = ""
        user.attributes["note"] = "updated"
        save_user_metadata(user, tmp_path)
        assert load_user_metadata("tester", tmp_path).extra_fields == {"sample": {"value": 3}}


# ─── UserConfigManager ────────────────────────────────────

def test_metadata_mutation_saves_nested_workflow_parameter_changes(tmp_path):
    save_user_metadata(User("tester", workflow_params={
        "sample": {"rules": {"enabled": False}},
    }), tmp_path)

    def update(user):
        user.workflow_params["sample"]["rules"]["enabled"] = True

    mutate_user_metadata("tester", update, tmp_path)
    assert load_user_metadata("tester", tmp_path).workflow_params["sample"]["rules"]["enabled"] is True

class TestUserConfigManagerInit:


    def test_active_user_falls_back_to_first_row_when_actives_missing(
            self, session_env):
        """actives 没记用户时按名册第一行返回，不能留空。

        顶部一直按名册第一行展示，若这里给出空串，只认 get_active_user_name()
        的备战方案、装备页就会按空用户名去读 users/*.loadouts.json 而加载不出来。
        """
        import json

        from lvjiang import constants

        constants.USERS_DIR.mkdir(parents=True, exist_ok=True)
        save_user_metadata(User("用户A"), constants.USERS_DIR)
        save_user_metadata(User("用户B"), constants.USERS_DIR)
        session_env.write_text(
            json.dumps({"users": ["用户A", "用户B"]}), encoding="utf-8")
        reset_session_store()
        mgr = UserConfigManager()
        assert mgr.get_active_user_name() == "用户A"
        assert resolve_active_username() == "用户A"

    def test_active_user_falls_back_when_recorded_user_is_gone(self, session_env):
        """actives 记的名字已不在名册时，同样回退名册第一行。"""
        import json

        from lvjiang import constants
        from lvjiang.core.config.interface import get_interface_store

        constants.USERS_DIR.mkdir(parents=True, exist_ok=True)
        save_user_metadata(User("用户A"), constants.USERS_DIR)
        session_env.write_text(json.dumps({"users": ["用户A"]}), encoding="utf-8")
        reset_session_store()
        get_interface_store().set_active("user", "不存在的用户")
        reset_session_store()
        mgr = UserConfigManager()
        assert mgr.get_active_user_name() == "用户A"
        assert resolve_active_username() == "用户A"


class TestUserConfigManagerCRUD:

    def test_create_user_duplicate_rejected(self, session_env):
        mgr = UserConfigManager()
        mgr.create_user("重复用户")
        assert mgr.create_user("重复用户") is False

    def test_create_user_empty_name_rejected(self, session_env):
        mgr = UserConfigManager()
        assert mgr.create_user("") is False


    def test_delete_user_preserves_data_and_same_name_restores_it(
        self, session_env, tmp_path, monkeypatch,
    ):
        from lvjiang import constants
        from lvjiang.core.users.notes import UserNotesRepository

        monkeypatch.setattr(constants, "USERS_DIR", tmp_path)
        mgr = UserConfigManager()
        mgr.create_user("用户甲")
        mgr.create_user("待删除")
        mgr.update_user_attributes("待删除", {"account": "保留账号"})
        repo = UserNotesRepository("待删除")
        repo.add("私人备忘")
        session_file = tmp_path / "待删除.session.json"
        loadouts_file = tmp_path / "待删除.loadouts.json"
        session_file.write_text('{"score": 42}', encoding="utf-8")
        loadouts_file.write_text('{"revision": 7}', encoding="utf-8")

        assert mgr.delete_user("待删除") is True
        assert repo.path.exists()
        assert (tmp_path / "待删除.json").exists()
        assert session_file.read_text(encoding="utf-8") == '{"score": 42}'
        assert loadouts_file.read_text(encoding="utf-8") == '{"revision": 7}'

        assert mgr.create_user("待删除") is True
        assert mgr.get_user("待删除").attributes == {"account": "保留账号"}
        assert [note.text for note in repo.list_notes()] == ["私人备忘"]

    def test_reload_sees_users_written_directly_to_disk(self, session_env):
        """users_sync 直写 session.json，reload 必须让缓存重读盘才能看到新用户。"""
        import json

        from lvjiang import constants

        constants.USERS_DIR.mkdir(parents=True, exist_ok=True)
        session_env.write_text(json.dumps({"users": []}), encoding="utf-8")
        reset_session_store()
        mgr = UserConfigManager()
        assert mgr.list_users() == []

        # 模拟 users_sync 直写文件（绕过 SessionStore 缓存）
        session_env.write_text(json.dumps({"users": ["云端用户"]}), encoding="utf-8")
        (constants.USERS_DIR / "云端用户.json").write_text(
            json.dumps({"attributes": {}}), encoding="utf-8")

        mgr.reload()
        assert mgr.list_users() == ["云端用户"]
        assert mgr.get_active_user_name() == "云端用户"

    def test_user_metadata_reuses_user_occupancy_without_document_lock(self, session_env):
        from lvjiang.core.fs_util import lock_root

        manager = UserConfigManager()
        manager.create_user("用户A")

        # 用户数据目录里不再出现任何锁文件；执行租约统一落在 session/.locks。
        assert not (session_env.parent / "users/.lock").exists()
        assert not list((session_env.parent / "users").glob("*.lock"))
        assert list(lock_root().glob("execution_*.lock"))
        assert not list(lock_root().glob("metadata_*.lock"))


    def test_delete_last_user_rejected(self, session_env):
        mgr = UserConfigManager()
        mgr.create_user("唯一用户")
        assert mgr.delete_user("唯一用户") is False
        assert "唯一用户" in mgr.list_users()

    def test_empty_roster_creates_no_default_user(self, session_env):
        """新实例空名册不得自动创建 default（0.15.10 起）。"""
        import json

        from lvjiang import constants
        constants.USERS_DIR.mkdir(parents=True, exist_ok=True)
        session_env.write_text(json.dumps({"users": []}), encoding="utf-8")
        reset_session_store()
        mgr = UserConfigManager()
        assert mgr.list_users() == []
        assert mgr.get_active_user_name() == ""
        assert not (constants.USERS_DIR / "default.json").exists()

    def test_delete_active_user_switches(self, session_env):
        mgr = UserConfigManager()
        mgr.create_user("用户A")
        mgr.create_user("用户B")
        mgr.set_active_user("用户B")
        mgr.delete_user("用户B")
        # 激活用户应切换到剩余用户
        active = mgr.get_active_user_name()
        assert active == "用户A"
        assert active in mgr.list_users()

    def test_reorder_users_success(self, session_env):
        mgr = UserConfigManager()
        mgr.create_user("B")
        mgr.create_user("C")
        names = mgr.list_users()
        reversed_names = list(reversed(names))
        assert mgr.reorder_users(reversed_names) is True
        assert mgr.list_users() == reversed_names

    def test_reorder_users_mismatch_rejected(self, session_env):
        mgr = UserConfigManager()
        assert mgr.reorder_users(["错误名称"]) is False
        assert mgr.reorder_users([]) is False


    def test_persistence_across_instances(self, session_env):
        """验证数据持久化到 session.json"""
        mgr1 = UserConfigManager()
        mgr1.create_user("持久用户")
        mgr1.set_active_user("持久用户")

        # 新建实例应能加载
        reset_session_store()
        mgr2 = UserConfigManager()
        assert "持久用户" in mgr2.list_users()
        assert mgr2.get_active_user_name() == "持久用户"

    def test_avatar_filename_persists_and_rejects_unsafe_paths(self, session_env):
        mgr = UserConfigManager()
        mgr.create_user("头像用户")
        name = "头像用户"
        assert mgr.set_user_avatar(name, "avatar_0123456789abcdef.png") is True
        assert mgr.get_user(name).avatar == "avatar_0123456789abcdef.png"
        assert mgr.set_user_avatar(name, "../escape.png") is False

        reset_session_store()
        loaded = UserConfigManager()
        assert loaded.get_user(name).avatar == "avatar_0123456789abcdef.png"

    def test_invalid_avatar_from_disk_falls_back_to_empty(self, session_env):
        import json
        session_env.write_text(json.dumps({"users": ["用户A"]}), encoding="utf-8")
        users_dir = session_env.parent / "users"
        users_dir.mkdir()
        (users_dir / "用户A.json").write_text(json.dumps({
            "document_type": "lvjiang.user", "schema_version": 1,
            "username": "用户A", "created_at": "", "avatar": "../escape.png",
            "attributes": {},
        }), encoding="utf-8")
        reset_session_store()

        assert UserConfigManager().get_user("用户A").avatar == ""

    def test_avatar_update_rolls_back_in_memory_when_save_fails(
        self, session_env, monkeypatch,
    ):
        import lvjiang.core.users.document as user_config

        mgr = UserConfigManager()
        mgr.create_user("头像用户")
        name = "头像用户"
        monkeypatch.setattr(
            user_config, "mutate_user_metadata",
            lambda *_args: (_ for _ in ()).throw(OSError("disk full")))

        with pytest.raises(OSError, match="disk full"):
            mgr.set_user_avatar(name, "avatar_0123456789abcdef.png")

        assert mgr.get_user(name).avatar == ""

    def test_corrupt_metadata_is_rebuilt_so_startup_can_continue(self, session_env):
        import json

        users_dir = session_env.parent / "users"
        users_dir.mkdir(exist_ok=True)
        path = users_dir / "用户A.json"
        path.write_text("{ damaged user data", encoding="utf-8")
        session_env.write_text(json.dumps({
            "version": 2,
            "users": ["用户A"],
        }), encoding="utf-8")
        reset_session_store()

        manager = UserConfigManager()
        assert manager.list_users() == ["用户A"]
        rebuilt = json.loads(path.read_text(encoding="utf-8"))
        assert rebuilt["username"] == "用户A"
        assert rebuilt["attributes"] == {}

    def test_disjoint_updates_from_two_managers_merge(self, session_env):
        first = UserConfigManager()
        first.create_user("合并用户")
        name = "合并用户"
        first.update_user_attributes(name, {"role": "原角色"})
        second = UserConfigManager()

        first.update_user_attributes(name, {"role": "新角色"})
        second.set_user_avatar(name, "avatar_0123456789abcdef.png")

        reset_session_store()
        loaded = UserConfigManager().get_user(name)
        assert loaded.attributes["role"] == "新角色"
        assert loaded.avatar == "avatar_0123456789abcdef.png"

    def test_generic_attribute_editor_can_add_change_and_delete_keys(self, session_env):
        mgr = UserConfigManager()
        mgr.create_user("属性用户")
        name = "属性用户"
        mgr.update_user_attributes(name, {"custom_a": "1", "custom_b": "2"})
        baseline = dict(mgr.get_user(name).attributes)

        assert mgr.replace_user_attributes(
            name, {"custom_a": "changed", "new_key": "任意值"}, baseline
        )
        assert mgr.get_user(name).attributes == {
            "custom_a": "changed", "new_key": "任意值",
        }

    def test_delete_user_removes_it_from_batch_configs(self, session_env):
        from lvjiang.runtime.batch.config import (
            BatchConfig,
            BatchConfigItem,
            load_batch_config,
            save_batch_config,
        )

        mgr = UserConfigManager()
        mgr.create_user("用户甲")
        mgr.create_user("待删除")
        group = BatchConfigItem(
            name="日常", usernames=["用户甲", "待删除"],
            default_usernames=["用户甲", "待删除"])
        save_batch_config(BatchConfig(configs={group.id: group}))

        assert mgr.delete_user("待删除")
        restored = load_batch_config().by_name("日常")
        assert restored is not None
        assert restored.usernames == ["用户甲"]
        assert restored.default_usernames == ["用户甲"], (
            "默认勾选里也不能留下已删除的用户")


class TestUsernameValidation:
    """用户名会直接当文件名（users/{name}.json），也会拼进 profile 告警的
    复合键（{user}:{key}:...）。不校验的话：'../x' 能写出 users 目录之外、
    'a/b' 凭空建子目录、含 ':' 的名字在 Windows 上存不了且会让告警键按 ':'
    切分时错位，把有效记录当过期的删掉。
    """


    @case_matrix("name", [
        "", "../逃逸", "a/b", "a\\b", "含:冒号", "a b", "a.b", "x" * 33, "emoji😀",
    ])
    def test_rejects_unsafe_names(self, name):
        from lvjiang.core.users.document import is_valid_username
        assert not is_valid_username(name)

    def test_create_user_rejects_invalid(self, session_env):
        mgr = UserConfigManager()
        assert mgr.create_user("../逃逸") is False
        assert mgr.create_user("含:冒号") is False
        assert mgr.create_user("正常用户") is True
