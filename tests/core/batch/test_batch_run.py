"""运行草稿层：本次执行的勾选与顺序，以及定义变化后的协调规则。

这些规则是分层之后最容易悄悄出错的地方：配置组改了可见范围，用户刚在主页面
调好的本次顺序不该被清掉；而定义层删掉的条目必须真的消失。
"""
from lvjiang.runtime.batch.run import (
    BatchRunDraft,
    BatchSelection,
    active_group_id,
    forget_drafts,
    load_draft,
    save_draft,
    set_active_group_id,
)


def test_first_use_takes_definition_order_and_defaults():
    """空草稿 = 配置组第一次使用：按定义顺序列出，按默认勾选打勾。"""
    selection = BatchSelection()
    selection.reconcile(["a", "b", "c"], ["a", "c"])

    assert selection.order == ["a", "b", "c"]
    assert selection.checked == ["a", "c"]
    assert selection.execution_order() == ["a", "c"]


def test_reconcile_keeps_this_run_order_and_appends_new_candidates():
    """定义层新增条目，不能把用户刚排好的本次顺序推翻。"""
    selection = BatchSelection(order=["c", "a", "b"], checked=["c"])

    selection.reconcile(["a", "b", "c", "d"], ["a", "d"])

    assert selection.order == ["c", "a", "b", "d"], "已有条目保持本次顺序"
    assert selection.checked == ["c", "d"], "新条目按定义层默认勾选加入"


def test_reconcile_drops_candidates_that_no_longer_exist():
    """配置组里删掉、或属性值不存在了的条目必须消失，不能留在本次执行里。"""
    selection = BatchSelection(order=["a", "b", "c"], checked=["a", "b"])

    selection.reconcile(["b", "c"], ["c"])

    assert selection.order == ["b", "c"]
    assert selection.checked == ["b"], "仍存在的条目保留原勾选，不被默认值覆盖"


def test_unchecking_keeps_the_position():
    """order 与 checked 分开存的理由：取消勾选不该丢掉位置。"""
    selection = BatchSelection(order=["a", "b", "c"], checked=["a", "b", "c"])
    selection.checked = ["a", "c"]

    selection.reconcile(["a", "b", "c"], ["a", "b", "c"])

    assert selection.order == ["a", "b", "c"]
    assert selection.checked == ["a", "c"], "b 既没被勾上，也没被挪走"


def test_from_defaults_rebuilds_both_order_and_checked():
    """「恢复默认」要同时恢复定义顺序和默认勾选。"""
    selection = BatchSelection.from_defaults(["a", "b", "c"], ["b"])

    assert selection.order == ["a", "b", "c"]
    assert selection.checked == ["b"]


def test_units_are_isolated_per_attribute_key():
    """调度单元换来换去，各自的勾选要分别记得。"""
    draft = BatchRunDraft()
    draft.entry_selection("account").checked = ["acc1"]
    draft.entry_selection("role").checked = ["role1"]

    assert draft.entry_selection("account").checked == ["acc1"]
    assert draft.entry_selection("role").checked == ["role1"]
    assert draft.entry_selection("user") is draft.users


def test_draft_rounds_are_clamped_on_reconcile():
    draft = BatchRunDraft(rounds=0)
    draft.reconcile(
        task_candidates=[], task_defaults=[],
        entry_candidates=[], entry_defaults=[], unit_key="user")
    assert draft.rounds == 1

    draft.rounds = 10_000
    draft.reconcile(
        task_candidates=[], task_defaults=[],
        entry_candidates=[], entry_defaults=[], unit_key="user")
    assert draft.rounds == 999


def test_drafts_are_isolated_per_group_and_survive_round_trip():
    """草稿按配置组的稳定 ID 隔离，不同组互不影响。"""
    save_draft("gid-1", BatchRunDraft(
        tasks=BatchSelection(order=["a"], checked=["a"]),
        rounds=3, unattended=True, allow_portrait=True,
        workflow_params={"prepare_item": {"count": 2}}))
    save_draft("gid-2", BatchRunDraft(rounds=7))

    first = load_draft("gid-1")
    assert first.tasks.checked == ["a"]
    assert first.rounds == 3
    assert first.unattended is True
    assert first.allow_portrait is True
    assert first.workflow_params == {"prepare_item": {"count": 2}}
    assert load_draft("gid-2").rounds == 7
    assert load_draft("gid-2").allow_portrait is False
    assert load_draft("gid-2").workflow_params == {}
    assert load_draft("gid-unknown") == BatchRunDraft(), "没草稿就是空草稿"


def test_draft_drops_unknown_phase_and_malformed_workflow_params():
    """参数键按生命周期阶段裁剪：换 wf 或旧数据里的残留值不能继续生效。"""
    restored = BatchRunDraft.from_dict({
        "rounds": 2,
        "workflow_params": {
            "prepare_item": {"count": 2},
            "recover_unattended": {"skip": True},
            "unknown_phase": {"count": 9},
            "finish_item": {},
            "batch_teardown": "not-a-mapping",
        },
    })

    assert restored.workflow_params == {
        "prepare_item": {"count": 2},
        "recover_unattended": {"skip": True},
    }
    assert restored.to_dict()["workflow_params"] == restored.workflow_params


def test_active_group_is_session_state():
    """主页面当前配置组属于页面状态，不进 batch.json。"""
    assert active_group_id() == ""

    set_active_group_id("gid-1")

    assert active_group_id() == "gid-1"


def test_forget_drafts_prunes_deleted_groups():
    save_draft("gid-1", BatchRunDraft(rounds=2))
    save_draft("gid-2", BatchRunDraft(rounds=3))

    forget_drafts(["gid-2"])

    assert load_draft("gid-1") == BatchRunDraft()
    assert load_draft("gid-2").rounds == 3


def test_two_session_instances_merge_batch_fields_atomically(
    tmp_path, monkeypatch,
):
    """活动组与草稿不能拿各自缓存的整段 batch 状态互相覆盖。"""
    from lvjiang.core.config.interface import InterfaceStore

    path = tmp_path / "interface.json"
    first = InterfaceStore(path)
    second = InterfaceStore(path)
    monkeypatch.setattr(
        "lvjiang.core.config.interface.get_interface_store", lambda: first)
    set_active_group_id("gid-1")

    # second 构造在第一次写入之前，内存缓存是旧的；锁内 mutate 必须重新读取磁盘。
    monkeypatch.setattr(
        "lvjiang.core.config.interface.get_interface_store", lambda: second)
    save_draft("gid-1", BatchRunDraft(rounds=4))

    saved = InterfaceStore(path).get_node("batch")
    assert saved["active_group_id"] == "gid-1"
    assert saved["drafts"]["gid-1"]["rounds"] == 4


def test_profile_sort_is_stable_and_distinguishes_missing_quota(monkeypatch):
    from types import SimpleNamespace

    from lvjiang.core.profile import schema, service
    from lvjiang.core.profile.models import MODEL_QUOTA
    from lvjiang.runtime.batch.run import profile_user_order
    monkeypatch.setattr(schema, "get_profile_config", lambda: SimpleNamespace(get_key=lambda key: object(), get_model_type=lambda key: MODEL_QUOTA if key == "quota" else "stock"))
    values = {"a": 2, "b": None, "c": 2}
    monkeypatch.setattr(service, "profile_read", lambda name, key: values[name])
    assert profile_user_order(["c", "b", "a"], "stock", "desc") == (["c", "a", "b"], 1)
    assert profile_user_order(["c", "b", "a"], "quota", "asc") == (["b", "c", "a"], 0)
