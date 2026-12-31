"""显式删除定义时清引用，但不动总览列。"""
from __future__ import annotations

import json

from lvjiang import constants
from lvjiang.core.config.interface import interface_path
from lvjiang.core.profile import layout
from lvjiang.core.profile.key_rename import purge_deleted_key_references
from lvjiang.core.profile.models import KeyDef, SyncTargetDef
from lvjiang.core.profile.schema import ProfileSchema


def test_purge_drops_references_and_keeps_overview_columns():
    interface = interface_path()
    interface.parent.mkdir(parents=True, exist_ok=True)
    interface.write_text(json.dumps({
        "alert_history": {
            "alice:gone:orange:1": {"at": 1},
            "alice:stay:orange:1": {"at": 2},
        },
        "batch": {"drafts": {"d": {
            "profile_sort_key": "gone",
            "workflow_params": {
                "prepare": {"profile_key": "quota:gone", "other": 1},
                "select_user": {"profile_key": ["quota:gone", "quota:stay"]},
            },
        }}},
    }, ensure_ascii=False), encoding="utf-8")
    constants.BATCH_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    constants.BATCH_CONFIG_PATH.write_text(json.dumps({
        "groups": {"g": {"profile_sort_key": "quota:gone", "name": "组"}},
    }, ensure_ascii=False), encoding="utf-8")
    schema = ProfileSchema(keys_by_model={"quota": [KeyDef(
        key="stay",
        sync_targets=[SyncTargetDef(key="quota:gone"), SyncTargetDef(key="quota:stay")],
    )]})
    layout.save(layout.ProfileLayout(overview=layout.OverviewLayout(
        group_order=["甲"],
        groups={"甲": layout.GroupLayout(columns=["gone", "stay"], name_column_width=90)},
    )))

    from lvjiang.core.config import get_interface_store
    assert list(get_interface_store().get_node("alert_history") or {}) == [
        "alice:gone:orange:1", "alice:stay:orange:1"
    ]

    purge_deleted_key_references({("quota", "gone")}, schema)
    purge_deleted_key_references({("quota", "gone")}, schema)

    assert [target.key for target in schema.get_key("stay").sync_targets] == ["quota:stay"]
    saved_interface_raw = interface.read_text(encoding="utf-8")
    assert saved_interface_raw.endswith("\n")
    saved_interface = json.loads(saved_interface_raw)
    assert list(saved_interface["alert_history"]) == ["alice:stay:orange:1"]
    draft = saved_interface["batch"]["drafts"]["d"]
    assert "profile_sort_key" not in draft
    assert draft["workflow_params"]["prepare"] == {"other": 1}
    assert draft["workflow_params"]["select_user"] == {
        "profile_key": ["quota:stay"]}
    saved_batch_raw = constants.BATCH_CONFIG_PATH.read_text(encoding="utf-8")
    assert saved_batch_raw.endswith("\n")
    saved_batch = json.loads(saved_batch_raw)
    assert "profile_sort_key" not in saved_batch["groups"]["g"]
    assert layout.load().overview.groups["甲"].columns == ["gone", "stay"]

    assert list(get_interface_store().get_node("alert_history") or {}) == ["alice:stay:orange:1"]
