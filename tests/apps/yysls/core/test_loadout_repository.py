import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import lvjiang.apps.yysls.core.loadout.repository as repository_module
from lvjiang.apps.yysls.core.config import get_game_config
from lvjiang.apps.yysls.core.loadout import LoadoutRepository, resolve_school


def equip(fp="real-fp", type_="环"):
    return {"_fp": fp, "type": type_, "level": 110}


def developed_real_equip() -> dict:
    from lvjiang.apps.yysls.core.equip_parser.models import make_fingerprint

    value = {
        "type": "环",
        "name": "踏雪含光",
        "level": 105,
        "original_level": 105,
        "quality": "gold",
        "is_chengyin": False,
        "base_attr": {"name": "气血最大值", "value": 1000},
        "base_attr_2": None,
        "affix_1": {"name": "最大外功攻击", "value": 80.0},
        "affix_2": {"name": "劲", "value": 60.0},
        "affix_3": {"name": "势", "value": 60.0},
        "affix_4": {"name": "敏", "value": 60.0},
        "affix_5": {"name": "会心率", "value": 5.0},
        "dingyin": {"name": "外功穿透", "value": 10.0},
        "cooldown_expires_at": "",
        "_extra": {"is_mock": False, "affix_count": 5},
    }
    value["_fp"] = make_fingerprint(value)
    return value


def test_default_plan_and_shared_pool(tmp_path: Path):
    repo = LoadoutRepository("alice", tmp_path)
    state = repo.load()
    assert len(state.plans) == 1
    repo.assign_equipment(state.active_plan_id, "ring", equip())
    state = repo.load()
    assert state.active_plan.equipment["ring"] == "real-fp"
    assert state.resolved_equipment()["ring"]["type"] == "环"
    assert not (tmp_path / ".lock/alice.loadouts.json.lock").exists()
    assert not (tmp_path / "alice.loadouts.json.lock").exists()


def test_world_level_is_user_scoped_and_can_follow_season(tmp_path: Path):
    alice = LoadoutRepository("alice", tmp_path)
    bob = LoadoutRepository("bob", tmp_path)

    assert alice.load().effective_world_level(115) == 115
    alice.set_world_level(110)
    assert alice.load().world_level == 110
    assert alice.load().effective_world_level(115) == 110
    assert bob.load().world_level is None

    alice.set_world_level(None)
    assert alice.load().world_level is None
    assert alice.load().effective_world_level(115) == 115


def test_upsert_is_idempotent(tmp_path: Path):
    repo = LoadoutRepository("alice", tmp_path)
    repo.upsert_item(equip())
    repo.upsert_item({**equip(), "level": 111})
    state = repo.load()
    assert list(state.equipment_items) == ["real-fp"]
    assert state.equipment_items["real-fp"]["level"] == 111


def test_same_fingerprint_rescan_updates_cooldown_expiry(tmp_path: Path):
    """冷却不参与指纹，但同一装备重扫时必须覆盖其动态到期时间。"""
    repo = LoadoutRepository("alice", tmp_path)
    repo.upsert_item({
        **equip(),
        "cooldown_expires_at": "2026-09-07T04:00:00.000+00:00",
    })
    repo.upsert_item({
        **equip(),
        "cooldown_expires_at": "2026-09-08T20:00:00.000+00:00",
    })

    stored = repo.load().equipment_items["real-fp"]
    assert stored["cooldown_expires_at"] == (
        "2026-09-08T20:00:00.000+00:00")


def test_set_item_cooldown_preserves_fingerprint_and_updates_timestamp(
    tmp_path: Path, monkeypatch,
):
    repo = LoadoutRepository("alice", tmp_path)
    repo.upsert_item({
        **equip(),
        "cooldown_expires_at": "2026-09-07T04:00:00.000+00:00",
    })
    monkeypatch.setattr(
        repository_module, "_now_iso",
        lambda: "2026-09-06T10:00:00.000+00:00")

    repo.set_item_cooldown(
        "real-fp", "2026-09-11T10:00:00.000+00:00")

    state = repo.load()
    assert list(state.equipment_items) == ["real-fp"]
    stored = state.equipment_items["real-fp"]
    assert stored["_fp"] == "real-fp"
    assert stored["cooldown_expires_at"] == (
        "2026-09-11T10:00:00.000+00:00")
    assert stored["updated_at"] == "2026-09-06T10:00:00.000+00:00"


def test_set_item_cooldown_keeps_existing_cooldown_kind(tmp_path: Path):
    """手动修正到期时间不能把扫描出的"重置调律"改写成"词条转律"。"""
    repo = LoadoutRepository("alice", tmp_path)
    repo.upsert_item({
        **equip(),
        "cooldown_kind": "reset", "cooldown_state": "cooling",
        "cooldown_expires_at": "2026-09-07T04:00:00.000+00:00",
    })

    repo.set_item_cooldown("real-fp", "2026-09-11T10:00:00.000+00:00")
    stored = repo.load().equipment_items["real-fp"]
    assert stored["cooldown_kind"] == "reset"
    assert stored["cooldown_state"] == "cooling"

    repo.set_item_cooldown("real-fp", "")
    stored = repo.load().equipment_items["real-fp"]
    assert stored["cooldown_kind"] == "" and stored["cooldown_state"] == ""

    # 原本没有类型：手动补时间默认按转律记
    repo.set_item_cooldown("real-fp", "2026-09-12T10:00:00.000+00:00")
    assert repo.load().equipment_items["real-fp"]["cooldown_kind"] == "transmute"


def test_set_item_cooldown_rejects_missing_equipment(tmp_path: Path):
    repo = LoadoutRepository("alice", tmp_path)
    repo.load()

    with pytest.raises(ValueError, match="装备已不存在"):
        repo.set_item_cooldown("missing", "")


def test_set_item_lock_status_preserves_fingerprint(tmp_path: Path):
    repo = LoadoutRepository("alice", tmp_path)
    repo.upsert_item(equip())

    repo.set_item_lock_status("real-fp", True)
    assert repo.load().equipment_items["real-fp"]["lock_status"] == "locked"

    repo.set_item_lock_status("real-fp", False)
    state = repo.load()
    assert set(state.equipment_items) == {"real-fp"}
    assert state.equipment_items["real-fp"]["lock_status"] == "unlock"


def test_new_fp_records_both_times_and_existing_fp_refreshes_update(
    tmp_path: Path, monkeypatch,
):
    timestamps = iter([
        "2026-09-01T01:00:00.000+00:00",
        "2026-09-01T02:00:00.000+00:00",
    ])
    monkeypatch.setattr(repository_module, "_now_iso", lambda: next(timestamps))
    repo = LoadoutRepository("alice", tmp_path)

    repo.upsert_item(equip())
    created = repo.load().equipment_items["real-fp"]
    assert created["created_at"] == "2026-09-01T01:00:00.000+00:00"
    assert created["updated_at"] == "2026-09-01T01:00:00.000+00:00"
    assert created["last_seen_at"] == "2026-09-01T01:00:00.000+00:00"

    repo.upsert_item({**equip(), "level": 111})
    updated = repo.load().equipment_items["real-fp"]
    assert updated["created_at"] == created["created_at"]
    assert updated["updated_at"] == "2026-09-01T02:00:00.000+00:00"
    assert updated["last_seen_at"] == "2026-09-01T02:00:00.000+00:00"


def test_legacy_equipment_times_are_empty_and_creation_is_not_fabricated(
    tmp_path: Path, monkeypatch,
):
    repo = LoadoutRepository("alice", tmp_path)
    state = repo.load()
    payload = state.to_dict()
    payload["equipment_items"] = {"real-fp": equip()}
    repo.path.write_text(json.dumps(payload), encoding="utf-8")

    legacy = repo.load().equipment_items["real-fp"]
    assert legacy["created_at"] == ""
    assert legacy["updated_at"] == ""
    assert legacy["last_seen_at"] == ""

    monkeypatch.setattr(
        repository_module, "_now_iso",
        lambda: "2026-09-01T03:00:00.000+00:00")
    repo.upsert_item(equip())
    refreshed = repo.load().equipment_items["real-fp"]
    assert refreshed["created_at"] == ""
    assert refreshed["updated_at"] == "2026-09-01T03:00:00.000+00:00"
    assert refreshed["last_seen_at"] == "2026-09-01T03:00:00.000+00:00"


def test_manual_equipment_change_does_not_refresh_last_seen(
    tmp_path: Path, monkeypatch,
):
    timestamps = iter([
        "2026-09-01T01:00:00.000+00:00",
        "2026-09-10T01:00:00.000+00:00",
    ])
    monkeypatch.setattr(repository_module, "_now_iso", lambda: next(timestamps))
    repo = LoadoutRepository("alice", tmp_path)
    repo.upsert_item(equip())
    repo.set_item_lock_status("real-fp", True)

    stored = repo.load().equipment_items["real-fp"]
    assert stored["updated_at"] == "2026-09-10T01:00:00.000+00:00"
    assert stored["last_seen_at"] == "2026-09-01T01:00:00.000+00:00"


def test_mark_item_seen_refreshes_only_scan_time(
    tmp_path: Path, monkeypatch,
):
    timestamps = iter([
        "2026-09-01T01:00:00.000+00:00",
        "2026-09-10T01:00:00.000+00:00",
    ])
    monkeypatch.setattr(repository_module, "_now_iso", lambda: next(timestamps))
    repo = LoadoutRepository("alice", tmp_path)
    repo.upsert_item(equip())

    assert repo.mark_item_seen("real-fp")
    assert not repo.mark_item_seen("missing")
    stored = repo.load().equipment_items["real-fp"]
    assert stored["updated_at"] == "2026-09-01T01:00:00.000+00:00"
    assert stored["last_seen_at"] == "2026-09-10T01:00:00.000+00:00"


def test_stale_delete_rechecks_scan_time_and_supports_legacy_update_time(
    tmp_path: Path, monkeypatch,
):
    timestamps = iter([
        "2026-09-01T01:00:00.000+00:00",
        "2026-09-10T01:00:00.000+00:00",
    ])
    monkeypatch.setattr(repository_module, "_now_iso", lambda: next(timestamps))
    repo = LoadoutRepository("alice", tmp_path)
    repo.upsert_item(equip("old"))
    repo.upsert_item(equip("recent"))

    state = repo.load()
    state.equipment_items["old"].pop("last_seen_at")
    repo.path.write_text(
        json.dumps(state.to_dict(), ensure_ascii=False), encoding="utf-8")

    deleted = repo.delete_items(
        {"old", "recent"},
        last_seen_before="2026-09-05T00:00:00.000+00:00",
    )

    assert deleted == {"old"}
    assert set(repo.load().equipment_items) == {"recent"}


def test_combo_application_uses_the_same_timestamp_write_path(
    tmp_path: Path, monkeypatch,
):
    import lvjiang.constants
    from lvjiang.apps.yysls.core.combat.equipment import EquipmentInventory

    monkeypatch.setattr(lvjiang.constants, "USERS_DIR", tmp_path)
    monkeypatch.setattr(
        repository_module, "_now_iso",
        lambda: "2026-09-01T04:00:00.000+00:00")
    inventory = EquipmentInventory("alice")

    inventory.apply_combos({"ring": equip()})

    item = LoadoutRepository("alice", tmp_path).load().equipment_items["real-fp"]
    assert item["created_at"] == "2026-09-01T04:00:00.000+00:00"
    assert item["updated_at"] == "2026-09-01T04:00:00.000+00:00"


def test_delete_clears_all_plan_references(tmp_path: Path):
    repo = LoadoutRepository("alice", tmp_path)
    first = repo.load().active_plan_id
    repo.assign_equipment(first, "ring", equip())
    second = repo.create_plan("second", "主功法", "副功法").id
    repo.assign_equipment(second, "ring", equip())
    repo.delete_items({"real-fp"})
    state = repo.load()
    assert all(plan.equipment["ring"] is None for plan in state.plans.values())


def test_referencing_plan_names_follow_plan_order(tmp_path: Path):
    repo = LoadoutRepository("alice", tmp_path)
    first = repo.load().active_plan_id
    repo.configure_plan(first, name="方案一")
    second = repo.create_plan("方案二", "主功法", "副功法").id
    repo.assign_equipment(first, "ring", equip())
    repo.assign_equipment(second, "ring", equip())

    assert repo.load().referencing_plan_names("real-fp") == [
        "方案一", "方案二",
    ]
    assert repo.load().referencing_plan_names("missing") == []


def test_delete_can_preserve_references_from_every_plan(tmp_path: Path):
    repo = LoadoutRepository("alice", tmp_path)
    first = repo.load().active_plan_id
    repo.assign_equipment(first, "ring", equip("active"))
    second = repo.create_plan("second", "主功法", "副功法").id
    repo.assign_equipment(second, "ring", equip("standby"))
    repo.upsert_item(equip("free"))

    deleted = repo.delete_items(
        {"active", "standby", "free"}, preserve_referenced=True)

    state = repo.load()
    assert deleted == {"free"}
    assert set(state.equipment_items) == {"active", "standby"}
    assert state.plans[first].equipment["ring"] == "active"
    assert state.plans[second].equipment["ring"] == "standby"


def test_delete_can_preserve_locked_items_atomically(tmp_path: Path):
    repo = LoadoutRepository("alice", tmp_path)
    repo.upsert_item({**equip("locked"), "lock_status": "locked"})
    repo.upsert_item({**equip("unlocked"), "lock_status": "unlock"})
    repo.upsert_item(equip("unknown"))

    deleted = repo.delete_items(
        {"locked", "unlocked", "unknown"}, preserve_locked=True)

    assert deleted == {"unlocked", "unknown"}
    assert set(repo.load().equipment_items) == {"locked"}


def test_delete_all_mock_preserves_real_and_clears_plan_references(
    tmp_path: Path,
):
    repo = LoadoutRepository("alice", tmp_path)
    plan_id = repo.load().active_plan_id
    repo.upsert_item(equip("real-fp"))
    repo.assign_equipment(plan_id, "ring", equip("mock_ring"))
    repo.assign_equipment(plan_id, "head", equip("mock_head", "冠胄"))

    count = repo.delete_all_mock()

    state = repo.load()
    assert count == 2
    assert set(state.equipment_items) == {"real-fp"}
    assert state.active_plan.equipment["ring"] is None
    assert state.active_plan.equipment["head"] is None


def test_update_equipped_mock_removes_orphan_old_fp(tmp_path: Path):
    """编辑已装备模拟装备：新数据写入后，无引用的旧指纹被清理。"""
    repo = LoadoutRepository("alice", tmp_path)
    plan_id = repo.load().active_plan_id
    old = {"type": "剑", "name": "模拟剑 2", "level": 110,
           "_extra": {"is_mock": True}}
    old_fp = repo.assign_equipment(plan_id, "main_weapon", old)
    assert old_fp.startswith("mock_")

    edited = {**old, "level": 100}  # 词条外字段变化 → 新指纹
    new_fp = repo.update_equipped_mock(plan_id, "main_weapon", old_fp, edited)
    state = repo.load()
    assert new_fp != old_fp
    assert state.active_plan.equipment["main_weapon"] == new_fp
    assert new_fp in state.equipment_items
    assert old_fp not in state.equipment_items  # 旧孤儿被清理


def test_update_equipped_mock_keeps_shared_old_fp(tmp_path: Path):
    """旧指纹仍被其他方案引用时不清理，宁脏勿丢。"""
    repo = LoadoutRepository("alice", tmp_path)
    first = repo.load().active_plan_id
    old = {"type": "剑", "name": "模拟剑 2", "level": 110,
           "_extra": {"is_mock": True}}
    old_fp = repo.assign_equipment(first, "main_weapon", old)
    second = repo.create_plan("second", "主功法", "副功法").id
    repo.assign_equipment(second, "main_weapon", {**old})

    new_fp = repo.update_equipped_mock(
        first, "main_weapon", old_fp, {**old, "level": 100})
    state = repo.load()
    assert state.plans[second].equipment["main_weapon"] == old_fp
    assert old_fp in state.equipment_items  # 被共用，不清理
    assert state.plans[first].equipment["main_weapon"] == new_fp


def test_update_equipped_mock_noop_edit_keeps_single_item(tmp_path: Path):
    """编辑未改变指纹时，不应误删自身。"""
    repo = LoadoutRepository("alice", tmp_path)
    plan_id = repo.load().active_plan_id
    old = {"type": "剑", "name": "模拟剑 2", "level": 110,
           "_extra": {"is_mock": True}}
    old_fp = repo.assign_equipment(plan_id, "main_weapon", old)

    new_fp = repo.update_equipped_mock(
        plan_id, "main_weapon", old_fp, {**old, "name": "改名不影响指纹"})
    state = repo.load()
    assert new_fp == old_fp
    assert old_fp in state.equipment_items
    assert state.active_plan.equipment["main_weapon"] == new_fp


def test_noop_mock_edit_preserves_creation_and_refreshes_update(
    tmp_path: Path, monkeypatch,
):
    timestamps = iter([
        "2026-09-01T01:00:00.000+00:00",
        "2026-09-01T02:00:00.000+00:00",
    ])
    monkeypatch.setattr(repository_module, "_now_iso", lambda: next(timestamps))
    repo = LoadoutRepository("alice", tmp_path)
    plan_id = repo.load().active_plan_id
    old = {"type": "剑", "name": "模拟剑", "level": 110,
           "_extra": {"is_mock": True}}
    fp = repo.assign_equipment(plan_id, "main_weapon", old)

    repo.update_equipped_mock(plan_id, "main_weapon", fp, {**old})

    item = repo.load().equipment_items[fp]
    assert item["created_at"] == "2026-09-01T01:00:00.000+00:00"
    assert item["updated_at"] == "2026-09-01T02:00:00.000+00:00"


def test_real_development_migrates_every_plan_and_resets_transmute_cooldown(
    tmp_path: Path,
):
    repo = LoadoutRepository("alice", tmp_path)
    first = repo.load().active_plan_id
    old = developed_real_equip()
    old_fp = repo.assign_equipment(first, "ring", old)
    second = repo.create_plan("second", "主功法", "副功法").id
    repo.assign_equipment(second, "ring", old)
    created_at = repo.load().equipment_items[old_fp]["created_at"]

    changed = json.loads(json.dumps(old, ensure_ascii=False))
    changed["affix_2"] = {
        "name": "会意率", "value": 4.0, "is_transferred": True,
    }
    new_fp = repo.update_real_development(old_fp, changed)

    state = repo.load()
    assert new_fp != old_fp
    assert old_fp not in state.equipment_items
    assert all(plan.equipment["ring"] == new_fp for plan in state.plans.values())
    stored = state.equipment_items[new_fp]
    assert stored["created_at"] == created_at
    assert stored["affix_2"]["is_transferred"] is True
    expires_at = datetime.fromisoformat(stored["cooldown_expires_at"])
    remaining = expires_at - datetime.now(expires_at.tzinfo)
    days = get_game_config().get_equipment_cooldown_days()
    assert timedelta(days=days, hours=-1) < remaining <= timedelta(days=days)


def test_real_development_preserves_scan_time_across_fingerprint_change(
    tmp_path: Path, monkeypatch,
):
    timestamps = iter([
        "2026-09-01T01:00:00.000+00:00",
        "2026-09-10T01:00:00.000+00:00",
    ])
    monkeypatch.setattr(repository_module, "_now_iso", lambda: next(timestamps))
    repo = LoadoutRepository("alice", tmp_path)
    old = developed_real_equip()
    old_fp = repo.upsert_item(old)
    changed = json.loads(json.dumps(old, ensure_ascii=False))
    changed["affix_2"] = {
        "name": "会意率", "value": 4.0, "is_transferred": True,
    }

    new_fp = repo.update_real_development(old_fp, changed)
    stored = repo.load().equipment_items[new_fp]
    assert stored["updated_at"] == "2026-09-10T01:00:00.000+00:00"
    assert stored["last_seen_at"] == "2026-09-01T01:00:00.000+00:00"


def test_real_development_carries_expired_cooldown_progress(tmp_path: Path):
    repo = LoadoutRepository("alice", tmp_path)
    old = developed_real_equip()
    previous = datetime.now().astimezone() - timedelta(days=1)
    old["cooldown_expires_at"] = previous.isoformat()
    old_fp = repo.upsert_item(old)
    changed = json.loads(json.dumps(old, ensure_ascii=False))
    changed["affix_2"] = {
        "name": "会意率", "value": 4.0, "is_transferred": True,
    }

    new_fp = repo.update_real_development(old_fp, changed)

    stored = repo.load().equipment_items[new_fp]
    expires_at = datetime.fromisoformat(stored["cooldown_expires_at"])
    assert abs(expires_at.timestamp() - (
        previous + timedelta(
            days=get_game_config().get_equipment_cooldown_days())
    ).timestamp()) < 1


def test_non_chengyin_can_set_value_when_retransmuting_fixed_slot(
    tmp_path: Path,
):
    repo = LoadoutRepository("alice", tmp_path)
    old = developed_real_equip()
    old["affix_3"]["is_transferred"] = True
    old_fp = repo.upsert_item(old)
    cultivated = json.loads(json.dumps(old, ensure_ascii=False))
    cultivated["affix_3"] = {
        "name": "会意率", "value": 4.0, "is_transferred": True,
    }

    assert repo.update_real_development(old_fp, cultivated) != old_fp


def test_real_development_allows_dingyin_growth_without_changing_fingerprint(
    tmp_path: Path,
):
    repo = LoadoutRepository("alice", tmp_path)
    old = developed_real_equip()
    old_fp = repo.upsert_item(old)
    cultivated = json.loads(json.dumps(old, ensure_ascii=False))
    cultivated["dingyin"]["value"] = 11.0

    new_fp = repo.update_real_development(old_fp, cultivated)

    assert new_fp == old_fp
    assert repo.load().equipment_items[old_fp]["dingyin"]["value"] == 11.0


def test_real_development_allows_switching_dingyin_affix(
    tmp_path: Path,
):
    repo = LoadoutRepository("alice", tmp_path)
    old = developed_real_equip()
    old_fp = repo.upsert_item(old)
    changed = json.loads(json.dumps(old, ensure_ascii=False))
    changed["dingyin"] = {"name": "属攻穿透", "value": 9.0}

    new_fp = repo.update_real_development(old_fp, changed)

    assert new_fp == old_fp
    assert repo.load().equipment_items[old_fp]["dingyin"] == {
        "name": "属攻穿透", "value": 9.0,
    }


@pytest.mark.parametrize("mutate,error", [
    (lambda item: item.update(name="伪造名称"), "既定属性不可修改"),
    (lambda item: item["affix_1"].update(name="势"), "商角徵羽"),
    (lambda item: item["affix_2"].update(value=1.0),
     "非承音装备不能培养词条数值"),
    (lambda item: item["dingyin"].update(value=1.0), "只能提高定音数值"),
])
def test_real_development_rejects_illegal_changes(
    tmp_path: Path, mutate, error,
):
    repo = LoadoutRepository("alice", tmp_path)
    old = developed_real_equip()
    old_fp = repo.upsert_item(old)
    changed = json.loads(json.dumps(old, ensure_ascii=False))
    mutate(changed)

    with pytest.raises(ValueError, match=error):
        repo.update_real_development(old_fp, changed)


def test_exact_school_resolution():
    schools = {"流派": {
        "main": {"martial_art": "主功法"},
        "sub": {"martial_art": "副功法"},
    }}
    assert resolve_school("主功法", "副功法", schools) == "流派"
    assert resolve_school("副功法", "主功法", schools) == "流派"


def test_create_plan_requires_both_martial_arts(tmp_path: Path):
    """新建方案必须同时绑定主副武学，不允许无武学方案。"""
    repo = LoadoutRepository("alice", tmp_path)
    with pytest.raises(ValueError):
        repo.create_plan("p", "", "副功法")
    with pytest.raises(ValueError):
        repo.create_plan("p", "主功法", "")
    plan = repo.create_plan("p", "主功法", "副功法")
    assert (plan.main_martial_art, plan.sub_martial_art) == ("主功法", "副功法")


def test_combat_selections_are_independent_per_plan(tmp_path: Path):
    repo = LoadoutRepository("alice", tmp_path)
    first = repo.load().active_plan_id
    second = repo.create_plan("second", "主功法", "副功法").id

    repo.configure_plan(
        first,
        base_attribute="属性甲",
        gongjue="会意",
        graduation_scheme="方案甲",
    )
    repo.configure_plan(
        second,
        base_attribute="属性乙",
        gongjue="精准",
        graduation_scheme="方案乙",
    )

    reloaded = repo.load()
    assert (
        reloaded.plans[first].base_attribute,
        reloaded.plans[first].gongjue,
        reloaded.plans[first].graduation_scheme,
    ) == ("属性甲", "会意", "方案甲")
    assert (
        reloaded.plans[second].base_attribute,
        reloaded.plans[second].gongjue,
        reloaded.plans[second].graduation_scheme,
    ) == ("属性乙", "精准", "方案乙")


def test_legacy_plan_defaults_new_combat_selections_to_empty(tmp_path: Path):
    repo = LoadoutRepository("alice", tmp_path)
    state = repo.load()
    payload = state.to_dict()
    plan = payload["plans"][state.active_plan_id]
    plan.pop("base_attribute")
    plan.pop("gongjue")
    plan.pop("graduation_scheme")
    repo.path.write_text(json.dumps(payload), encoding="utf-8")

    legacy = repo.load().active_plan

    assert (
        legacy.base_attribute,
        legacy.gongjue,
        legacy.graduation_scheme,
    ) == ("", "", "")

    # 旧方案下一次正常写入时，直接按新结构落盘，不迁移任何用户级旧值。
    repo.configure_plan(legacy.id, name="旧方案改名")
    saved = json.loads(repo.path.read_text(encoding="utf-8"))
    saved_plan = saved["plans"][legacy.id]
    assert saved_plan["base_attribute"] == ""
    assert saved_plan["gongjue"] == ""
    assert saved_plan["graduation_scheme"] == ""


def test_cannot_delete_last_plan(tmp_path: Path):
    repo = LoadoutRepository("alice", tmp_path)
    with pytest.raises(ValueError):
        repo.delete_plan(repo.load().active_plan_id)


def test_plan_order_and_management_create_do_not_change_active_plan(tmp_path: Path):
    repo = LoadoutRepository("alice", tmp_path)
    first = repo.load().active_plan_id
    second = repo.create_plan("第二套", "武学甲", "武学乙",
                              activate=False).id
    third = repo.create_plan("第三套", "武学丙", "武学丁",
                             activate=False).id
    assert repo.load().active_plan_id == first
    assert repo.load().ordered_plan_ids() == [first, second, third]

    repo.move_plan(third, -1)
    state = repo.load()
    assert state.ordered_plan_ids() == [first, third, second]
    assert state.active_plan_id == first
    assert json.loads(repo.path.read_text(encoding="utf-8"))["plan_order"] \
        == [first, third, second]

    repo.delete_plan(first)
    state = repo.load()
    assert state.ordered_plan_ids() == [third, second]
    assert state.active_plan_id == third


def test_old_plan_file_uses_existing_order_without_writing(tmp_path: Path):
    repo = LoadoutRepository("alice", tmp_path)
    old = repo.load().to_dict()
    old["plans"]["second"] = {"name": "第二套"}
    old.pop("plan_order")
    repo.path.write_text(json.dumps(old), encoding="utf-8")
    assert repo.load().ordered_plan_ids() == ["default", "second"]
    assert "plan_order" not in json.loads(repo.path.read_text(encoding="utf-8"))


def test_ui_state_uses_user_metadata_and_ignores_existing_loadout_value(tmp_path):
    from lvjiang.core.users.document import User, load_user_metadata, save_user_metadata

    save_user_metadata(User("alice"), tmp_path)
    save_user_metadata(User("bob"), tmp_path)
    repo = LoadoutRepository("alice", tmp_path)
    repo.update(lambda _state: None)
    legacy = json.loads(repo.path.read_text(encoding="utf-8"))
    legacy["ui_state"] = {"equip_filter": {"type": "ring"}}
    repo.path.write_text(json.dumps(legacy), encoding="utf-8")
    before = repo.path.read_bytes()
    assert repo.get_ui_state("equip_filter") == {}

    repo.set_ui_state("equip_filter", {"type": "head"})
    repo.set_ui_state("other_panel", {"collapsed": True})
    bob = LoadoutRepository("bob", tmp_path)
    bob.set_ui_state("equip_filter", {"type": "ring"})
    assert repo.get_ui_state("equip_filter") == {"type": "head"}
    assert repo.get_ui_state("other_panel") == {"collapsed": True}
    assert bob.get_ui_state("equip_filter") == {"type": "ring"}
    assert load_user_metadata("alice", tmp_path).ui_state == {
        "equip_filter": {"type": "head"},
        "other_panel": {"collapsed": True},
    }
    assert repo.path.read_bytes() == before


# ── 模拟转律目标 ──────────────────────────────────────────


def _target_ring() -> dict:
    return developed_real_equip()


def test_set_transmute_targets_keeps_fingerprint_and_update_time(tmp_path: Path):
    repo = LoadoutRepository("alice", tmp_path)
    plan_id = repo.load().active_plan_id
    ring = _target_ring()
    fp = repo.assign_equipment(plan_id, "ring", ring)
    updated_at = repo.load().equipment_items[fp]["updated_at"]

    repo.set_transmute_targets(
        plan_id, {fp: (2, "会意率", 7.0)}, expected_fps={fp})

    stored = repo.load().equipment_items[fp]
    assert stored["affix_2"]["target_transmute_name"] == "会意率"
    assert stored["affix_2"]["target_transmute_value"] == 7.0
    assert stored["affix_2"]["name"] == "劲"
    assert stored["_fp"] == fp
    assert stored["updated_at"] == updated_at
    assert repo.load().active_plan.equipment["ring"] == fp


def test_set_transmute_targets_rejects_stale_plan_snapshot(tmp_path: Path):
    repo = LoadoutRepository("alice", tmp_path)
    plan_id = repo.load().active_plan_id
    fp = repo.assign_equipment(plan_id, "ring", _target_ring())
    with pytest.raises(ValueError, match="重新计算"):
        repo.set_transmute_targets(
            plan_id, {fp: (2, "会意率", 7.0)}, expected_fps={fp, "other"})
    assert "target_transmute_name" not in repo.load().equipment_items[fp]["affix_2"]


def test_set_transmute_targets_replaces_and_clears_without_touching_others(
    tmp_path: Path,
):
    repo = LoadoutRepository("alice", tmp_path)
    plan_id = repo.load().active_plan_id
    fp = repo.assign_equipment(plan_id, "ring", _target_ring())
    other = repo.upsert_item({**equip("other-fp"), "affix_1": {"name": "劲", "value": 1}})
    repo.set_transmute_targets_for_items({other: (1, "会意率", 7.0)})

    repo.set_transmute_targets(plan_id, {fp: (3, "会意率", 7.0)})
    repo.set_transmute_targets(plan_id, {fp: (4, "会心率", 7.0)})
    stored = repo.load().equipment_items[fp]
    assert "target_transmute_name" not in stored["affix_3"]
    assert stored["affix_4"]["target_transmute_name"] == "会心率"

    repo.set_transmute_targets(plan_id, {fp: None})
    stored = repo.load().equipment_items[fp]
    assert all(
        "target_transmute_name" not in stored[f"affix_{i}"] for i in range(1, 6))
    assert repo.load().equipment_items[other]["affix_1"]["target_transmute_name"] == "会意率"


def test_identical_transmute_apply_does_not_rewrite(tmp_path: Path):
    repo = LoadoutRepository("alice", tmp_path)
    plan_id = repo.load().active_plan_id
    fp = repo.assign_equipment(plan_id, "ring", _target_ring())
    repo.set_transmute_targets(plan_id, {fp: (2, "会意率", 7.0)})
    before = repo.path.stat().st_mtime_ns
    repo.set_transmute_targets(plan_id, {fp: (2, "会意率", 7.0)})
    assert repo.path.stat().st_mtime_ns == before


def test_rescan_with_same_fingerprint_keeps_transmute_target(tmp_path: Path):
    repo = LoadoutRepository("alice", tmp_path)
    ring = _target_ring()
    fp = repo.upsert_item(ring)
    repo.set_transmute_targets_for_items({fp: (2, "会意率", 7.0)})

    repo.upsert_item(json.loads(json.dumps(ring, ensure_ascii=False)))

    stored = repo.load().equipment_items[fp]
    assert stored["affix_2"]["target_transmute_name"] == "会意率"


def test_real_development_drops_transmute_targets(tmp_path: Path):
    repo = LoadoutRepository("alice", tmp_path)
    plan_id = repo.load().active_plan_id
    old = _target_ring()
    old_fp = repo.assign_equipment(plan_id, "ring", old)
    repo.set_transmute_targets_for_items({old_fp: (2, "会意率", 7.0)})
    changed = json.loads(json.dumps(
        repo.load().equipment_items[old_fp], ensure_ascii=False))
    changed["affix_2"] = {"name": "会意率", "value": 7.0, "is_transferred": True}

    new_fp = repo.update_real_development(old_fp, changed)

    stored = repo.load().equipment_items[new_fp]
    assert all(
        "target_transmute_name" not in stored[f"affix_{i}"] for i in range(1, 6))


def test_mock_edit_clears_target_only_when_that_slot_changes(tmp_path: Path):
    repo = LoadoutRepository("alice", tmp_path)
    mock = {**_target_ring(), "_extra": {"is_mock": True}}
    mock.pop("_fp")
    fp = repo.upsert_item(mock)
    repo.set_transmute_targets_for_items({fp: (2, "会意率", 7.0)})
    stored = repo.load().equipment_items[fp]

    same_slot = json.loads(json.dumps(stored, ensure_ascii=False))
    same_slot["affix_3"] = {"name": "会心率", "value": 5.0}
    kept_fp = repo.update_mock(fp, same_slot)
    assert repo.load().equipment_items[kept_fp]["affix_2"]["target_transmute_name"] == "会意率"

    changed = json.loads(json.dumps(
        repo.load().equipment_items[kept_fp], ensure_ascii=False))
    changed["affix_2"] = {"name": "势", "value": 60.0}
    dropped_fp = repo.update_mock(kept_fp, changed)
    assert "target_transmute_name" not in repo.load().equipment_items[dropped_fp]["affix_2"]


def test_mock_copy_between_users_strips_targets(tmp_path: Path):
    from lvjiang.apps.yysls.core.loadout import copy_mock_items_to_users

    repo = LoadoutRepository("alice", tmp_path)
    mock = {**_target_ring(), "_extra": {"is_mock": True}}
    mock.pop("_fp")
    fp = repo.upsert_item(mock)
    repo.set_transmute_targets_for_items({fp: (2, "会意率", 7.0)})

    copy_mock_items_to_users("alice", ["bob"], {fp}, tmp_path)

    copied = next(iter(LoadoutRepository("bob", tmp_path).load().equipment_items.values()))
    assert "target_transmute_name" not in copied["affix_2"]


def test_plan_school_is_the_single_source_for_current_school():
    """流派只由方案主副武学派生：无序匹配、缺一门为空。"""
    from lvjiang.apps.yysls.core.loadout import LoadoutPlan, LoadoutState, plan_school

    schools = {"鸣金·虹": {"main": {"martial_art": "无名剑法"},
                        "sub": {"martial_art": "无名枪法"}}}
    plan = LoadoutPlan.create("p")
    assert plan_school(plan, schools) == ""
    plan.main_martial_art, plan.sub_martial_art = "无名枪法", "无名剑法"
    assert plan_school(plan, schools) == "鸣金·虹"
    state = LoadoutState(active_plan_id=plan.id, plans={plan.id: plan})
    assert state.active_school(schools) == "鸣金·虹"


def test_combat_prefs_live_in_user_json_without_creating_loadouts(tmp_path):
    """战斗属性偏好只写用户资料，不创建或改动装备数据文件。"""
    from lvjiang.apps.yysls.core.loadout import LoadoutRepository
    from lvjiang.core.users.document import User, load_user_metadata, save_user_metadata

    save_user_metadata(User("tester"), tmp_path)
    repo = LoadoutRepository("tester", tmp_path)
    assert repo.get_combat_prefs() == {}
    assert not repo.path.exists()

    prefs = {"resistance_only": True, "full_chengyin": True, "full_dingyin": False,
             "full_level": True, "simulate_transmute": False}
    repo.set_combat_prefs(prefs)
    assert repo.get_combat_prefs() == prefs
    assert not repo.path.exists()
    user_path = tmp_path / "tester.json"
    before = user_path.read_bytes()

    repo.set_combat_prefs(dict(prefs))
    assert user_path.read_bytes() == before
    repo.set_combat_prefs({**prefs, "full_level": False})
    assert load_user_metadata("tester", tmp_path).ui_state[
        "combat_attrs"]["full_level"] is False
    assert not repo.path.exists()
