"""配置组定义层：只存"配置组是什么"，运行态一律不进 batch.json。"""
import json

from lvjiang.runtime.batch.config import (
    BATCH_DOCUMENT_TYPE,
    BatchConfig,
    BatchConfigItem,
    BatchConfigStore,
    BatchWorkflows,
    lifecycle_parameter_definitions,
)


def test_batch_workflows_round_trip_new_lifecycle():
    workflows = BatchWorkflows(
        batch_setup="batch/setup.wf",
        prepare_item="batch/prepare_item.wf",
        finish_item="batch/finish_item.wf",
        batch_teardown="batch/teardown.wf",
        recover_unattended="batch/recover_to_login.wf",
    )
    assert BatchWorkflows.from_dict(workflows.to_dict()) == workflows


def test_group_round_trip_preserves_definition(tmp_path):
    path = tmp_path / "batch.json"
    group = BatchConfigItem(
        name="日常",
        task_ids=["b", "a"],
        usernames=["用户B", "用户A"],
        default_task_ids=["a"],
        default_usernames=["用户A"],
        skip_lifecycle_for_single_item=False,
    )
    store = BatchConfigStore(path)
    store.save(BatchConfig({group.id: group}))

    restored = store.load().by_name("日常")
    assert restored is not None
    assert restored.id == group.id, "稳定 ID 必须随盘往返，草稿和历史都按它关联"
    assert restored.task_ids == ["b", "a"]
    assert restored.usernames == ["用户B", "用户A"]
    assert restored.default_task_ids == ["a"]
    assert restored.default_usernames == ["用户A"]
    assert restored.skip_lifecycle_for_single_item is False


def test_legacy_unit_and_sort_fields_are_ignored_on_load():
    """旧版 batch.json 中的 execution_unit_key/profile_sort_key/default_units 静默忽略。"""
    item = BatchConfigItem.from_dict("旧组", {
        "task_ids": ["a"],
        "usernames": ["用户A"],
        "execution_unit_key": "account",
        "profile_sort_key": "weekly_work",
        "profile_sort_direction": "desc",
        "default_units": {"account": ["acc1"]},
    })
    assert not hasattr(item, "execution_unit_key")
    assert not hasattr(item, "profile_sort_key")
    assert not hasattr(item, "profile_sort_direction")
    assert not hasattr(item, "default_units")
    dumped = item.to_dict()
    for field in ("execution_unit_key", "profile_sort_key", "profile_sort_direction", "default_units"):
        assert field not in dumped


def test_legacy_workflow_params_are_ignored_and_dropped_on_save():
    """旧版把生命周期参数固化在定义层；现在参数属于运行草稿。

    不做迁移：读取时忽略旧字段，重新保存配置组时自然不再写出。
    """
    item = BatchConfigItem.from_dict("组", {
        "task_ids": ["a"],
        "workflow_params": {"prepare_item": {"count": 3}},
    })
    assert not hasattr(item, "workflow_params")
    assert "workflow_params" not in item.to_dict()


def test_definition_has_no_runtime_fields():
    """轮数、本次勾选、无人值守都属于运行草稿，不该在定义层出现。

    它们回到定义层就意味着主页面的一次临时选择又会写回配置组——那是这次
    分层要解决的问题本身。
    """
    item = BatchConfigItem(name="组")
    for field in ("rounds", "unattended", "selected_task_ids",
                  "selected_usernames", "selected_units"):
        assert not hasattr(item, field), field
    assert "rounds" not in item.to_dict()
    assert "unattended" not in item.to_dict()


def test_defaults_are_pruned_to_visible_items():
    """可见范围缩小后，失效的默认勾选不能留着——否则「恢复默认」会勾出不存在的条目。"""
    item = BatchConfigItem.from_dict("组", {
        "task_ids": ["a"],
        "usernames": ["用户A"],
        "default_task_ids": ["a", "b"],
        "default_usernames": ["用户A", "用户B"],
    })

    assert item.default_task_ids == ["a"]
    assert item.default_usernames == ["用户A"]


def test_single_user_lifecycle_skip_defaults_true_and_rejects_invalid_value():
    assert BatchConfigItem.from_dict(
        "默认", {}).skip_lifecycle_for_single_item is True
    assert BatchConfigItem.from_dict(
        "关闭", {"skip_lifecycle_for_single_item": False}
    ).skip_lifecycle_for_single_item is False
    assert BatchConfigItem.from_dict(
        "非法", {"skip_lifecycle_for_single_item": "false"}
    ).skip_lifecycle_for_single_item is True


def test_old_session_batch_shape_is_not_accepted(tmp_path):
    path = tmp_path / "batch.json"
    path.write_text(json.dumps({
        "configs": {"旧配置": {"usernames": ["用户A"]}},
        "active_config": "旧配置",
        "script_ids": ["old-task"],
    }), encoding="utf-8")

    assert BatchConfigStore(path).load() == BatchConfig()


def test_saved_document_has_own_type_and_version(tmp_path):
    path = tmp_path / "batch.json"
    BatchConfigStore(path).save(BatchConfig())
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["document_type"] == BATCH_DOCUMENT_TYPE
    assert raw["version"] == 2
    assert "active_group" not in raw, "活动配置组属于主页面状态，存 session"


def test_rename_keeps_identity_and_position():
    """按 ID 索引：重命名不动位置，也不会让草稿、历史的关联断掉。"""
    first = BatchConfigItem(name="甲")
    second = BatchConfigItem(name="乙")
    cfg = BatchConfig()
    cfg.add(first)
    cfg.add(second)

    first.name = "甲改"

    assert cfg.names() == ["甲改", "乙"]
    assert cfg.by_name("甲改") is first
    assert cfg.resolve_id(first.id) == first.id


def test_resolve_id_falls_back_to_first_group():
    cfg = BatchConfig()
    item = cfg.add(BatchConfigItem(name="组"))

    assert cfg.resolve_id("已删除的 ID") == item.id
    assert BatchConfig().resolve_id("任意") == ""


def test_lifecycle_parameter_definitions_reads_workflow_metadata():
    definitions = lifecycle_parameter_definitions(BatchWorkflows(
        prepare_item="batch/prepare_item.wf",
        finish_item="batch/finish_item.wf",
    ))
    assert [item["name"] for item in definitions["prepare_item"]] == [
        "max_roll_account", "skip_online_role", "online_role_max_wait",
        "allow_restart_app",
    ]
    # 只钉结构，不钉文案：标签是会被反复润色的展示文字，钉死它只会在改措辞
    # 时误报，却拦不住"没读到 wf 的参数声明"这个真正的回归。
    finish_params = definitions["finish_item"]
    assert [item["name"] for item in finish_params] == ["stop_app", "stop_app_timeout"]
    assert finish_params[0]["type"] == "bool"
    assert finish_params[0]["default"] is False
    assert finish_params[0]["label"]
    assert finish_params[1]["type"] == "number"
    assert finish_params[1]["default"] == 15
    assert finish_params[1]["require"] == "$stop_app"
    assert finish_params[1]["label"]
def test_v2_does_not_interpret_v1_selection_fields(monkeypatch):
    messages = []
    monkeypatch.setattr("lvjiang.runtime.batch.config.logger.warning", messages.append)
    config = BatchConfig.from_dict({
        "document_type": BATCH_DOCUMENT_TYPE, "version": 2,
        "groups": {"group": {
            "id": "group", "name": "测试组", "task_ids": ["a", "b"],
            "usernames": ["测试用户"], "selected_task_ids": ["a"],
            "selected_usernames": ["测试用户"], "selected_units": {"user": ["旧选择"]},
            "default_task_ids": ["b"],
        }},
    })
    item = config.get("group")
    assert item is not None
    assert item.default_task_ids == ["b"]
    assert item.default_usernames == []
    assert any("v2 请使用 default_" in message for message in messages)


def test_unsupported_batch_version_is_ignored_without_rewriting(tmp_path):
    path = tmp_path / "batch.json"
    data = json.dumps({"document_type": BATCH_DOCUMENT_TYPE, "version": 1, "groups": {}})
    path.write_text(data, encoding="utf-8")
    assert BatchConfigStore(path).load().configs == {}
    assert path.read_text(encoding="utf-8") == data

def test_save_marks_batch_document_dirty(tmp_path, monkeypatch):
    """batch.json 是账户级同步文档：落盘后标脏，待下一轮文档通道上传。"""
    import lvjiang.constants as constants_mod

    monkeypatch.setattr(constants_mod, "SESSION_CONFIG_DIR", tmp_path)
    (tmp_path / "account.json").write_text('{"x": 1}\n', encoding="utf-8")
    from lvjiang.core.sync.dirty import dirty_keys

    store = BatchConfigStore(tmp_path / "batch.json")
    store.save(BatchConfig())
    assert "__global__/batch" in dirty_keys()
