"""方案（Plan）核心存储与判定测试。

只测 session.json 那一层；app.yaml 的分发层由根 conftest 的
``distributed_plans_store``（autouse）统一挡掉。
"""
from __future__ import annotations

from lvjiang.core.config.interface import load_env, save_env
from lvjiang.core.config.plans import (
    PLAN_MODE_ADB,
    PLAN_MODE_WINDOW,
    Plan,
    get_active_plan,
    get_active_plan_id,
    load_plans,
    save_plans,
    set_active_plan_id,
)
from lvjiang.core.config.session import (
    get_session_store,
    load_settings,
    save_settings,
)


def _plan(name: str, **kwargs) -> Plan:
    return Plan.create(name, **kwargs)


def test_save_and_load_round_trip():
    plan = _plan("端游", space="端游", env="desktop", layout="desktop",
                 modes=[PLAN_MODE_WINDOW], requires_admin=True)

    save_plans([plan])

    loaded = load_plans()
    assert [p.to_dict() for p in loaded] == [plan.to_dict()]
    assert loaded[0].requires_admin is True


def test_missing_or_non_boolean_admin_requirement_defaults_to_false():
    assert Plan.from_dict({"id": "old", "name": "旧方案"}).requires_admin is False
    assert Plan.from_dict({
        "id": "bad", "name": "损坏方案", "requires_admin": "false",
    }).requires_admin is False


def test_allows_rejects_unsupported_backend():
    plan = _plan("端游", modes=[PLAN_MODE_WINDOW])

    assert plan.allows(PLAN_MODE_WINDOW)
    assert not plan.allows(PLAN_MODE_ADB)


def test_corrupt_modes_do_not_lock_the_user_out():
    """配置损坏成非法模式时按「不限制」处理，不能把用户挡在开始执行之外。"""
    get_session_store().set_node("plans", [
        {"id": "a", "name": "坏的", "modes": "windows"},
    ])

    plan = load_plans()[0]

    assert plan.modes == []
    assert plan.allows(PLAN_MODE_ADB)


def test_load_skips_malformed_entries_and_duplicate_ids():
    get_session_store().set_node("plans", [
        {"id": "a", "name": "好的"},
        {"id": "", "name": "缺 id"},
        {"id": "b"},
        "根本不是字典",
        {"id": "a", "name": "重复 id"},
    ])

    assert [p.name for p in load_plans()] == ["好的"]


def test_load_plans_tolerates_wrong_node_type():
    get_session_store().set_node("plans", {"不是": "列表"})

    assert load_plans() == []


def test_active_plan_degrades_when_id_no_longer_exists():
    plan = _plan("端游")
    save_plans([plan])
    set_active_plan_id(plan.id)

    save_plans([])

    assert get_active_plan_id() == plan.id
    assert get_active_plan() is None


def test_rename_keeps_active_reference():
    """id 与 name 分离：改名不该让选中态失效。"""
    plan = _plan("端游")
    save_plans([plan])
    set_active_plan_id(plan.id)

    plan.name = "PC 端"
    save_plans([plan])

    active = get_active_plan()
    assert active is not None and active.name == "PC 端"


def test_save_env_keeps_settings_untouched():
    """工作环境记在 interface.json 的 actives.env，写它不再碰 settings 节点。"""
    save_settings({"font_sizes": {"base": 12}})

    save_env("android")

    assert load_env() == "android"
    assert load_settings()["font_sizes"] == {"base": 12}
