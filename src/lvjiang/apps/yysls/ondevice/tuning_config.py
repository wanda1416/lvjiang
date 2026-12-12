"""设备端调律参数配置 — 任务设置的专用适配器。

Kotlin 侧不写死任何规则/玩法/部位清单：get_tuning_config() 把可配置项
（规则注册表 + 开关注册表 + 部位常量）与当前保存值合并后一次性返回，
Activity 只负责按 JSON 渲染表单；save_tuning_config() 校验后写入指定配置用户的
``workflow_params.auto_tuning`` —— 与桌面调律 Tab 同一落点，
auto_tuning._ensure_judge_config() 的回退路径直接消费，工作流零改动。

与 task_runner 相同的跨语言约定：对外函数返回 JSON 文本、自己吞异常。
"""
from __future__ import annotations

import json

from ....i18n import tr


def get_tuning_config(username: str) -> str:
    """可配置项 + 当前保存值合并视图

    Returns:
        JSON 文本::

            {"ok": bool,
             "base_groups": [{"key", "name", "checked"}],
             "rules": [{"key", "name", "enabled",
                        "playstyles": [{"name", "summary", "checked", "switch"}]}],
             "slot_groups": [{"name",
                              "slots": [{"key", "label", "checked", "locked"}]}],
             "switches": [{"key", "name", "checked"}],
             "error": str}
    """
    try:
        from ....runtime.ondevice.plugins import ensure_loaded

        ensure_loaded(("yysls",))

        from ..config.auto_tuning_config import (
            load_user_auto_tuning_config,
        )
        from ..config.tune_slots import (
            DEFAULT_SLOTS,
            LOCKED_SLOTS,
            SLOT_GROUPS,
        )
        from ..core.evaluator import get_tuning_rules
        from ..core.tuning_rules import (
            get_tune_config,
            get_tuning_group_manager,
        )

        tc = load_user_auto_tuning_config(username)

        # 基础规则组：单选，无持久值时取第一个可用
        group_key = tc.get("base_group", "")
        groups = get_tuning_group_manager().get_groups()
        if group_key not in groups:
            group_key = next(iter(groups), "")
        base_groups = [
            {"key": key, "name": group.name,
             "description": group.description,
             "checked": key == group_key}
            for key, group in get_tuning_group_manager().get_groups().items()
        ]

        # 新用户的规则全部不选，必须由用户明确选择后才能启动。
        saved_rules: dict = tc.get("rules") or {}
        rules = []
        for key, rule in get_tuning_rules().items():
            cfg = saved_rules.get(key, {})
            selected = cfg.get("playstyles")  # None = 缺省全勾
            rules.append({
                "key": key,
                "name": rule.name,
                "enabled": bool(cfg.get("enabled", False)),
                "playstyles": [
                    {"name": name, "summary": summary,
                     "checked": selected is None or name in selected,
                     "switch": rule.playstyles[name].switch}
                    for name, summary in rule.playstyle_options.items()
                ],
            })

        selected_slots = tc.get("selected_slots") or list(DEFAULT_SLOTS)
        slot_groups = [
            {
                "name": group_name,
                "slots": [
                    {"key": slot_key, "label": slot_label,
                     "checked": slot_key not in LOCKED_SLOTS
                     and slot_key in selected_slots,
                     "locked": slot_key in LOCKED_SLOTS}
                    for slot_key, slot_label in slots
                ],
            }
            for group_name, slots in SLOT_GROUPS
        ]

        saved_switches = tc.get("switches", {})
        switches = [
            {"key": key, "name": name,
             "checked": bool(saved_switches.get(key, False))}
            for key, name in get_tune_config().switches.items()
        ]

        return json.dumps(
            {"ok": True, "base_groups": base_groups, "rules": rules,
             "slot_groups": slot_groups,
             "switches": switches, "error": ""},
            ensure_ascii=False,
        )
    except Exception as e:
        return json.dumps(
            {"ok": False, "base_groups": [], "rules": [], "slot_groups": [],
             "switches": [],
             "error": f"{type(e).__name__}: {e}"},
            ensure_ascii=False,
        )


def save_tuning_config(payload: str, username: str) -> str:
    """校验并保存调律配置

    Args:
        payload: JSON 对象文本::

            {"base_group": 规则组 key（可缺省）,
             "selected_slots": [部位 key],
             "rules": {规则 key: {"enabled": bool, "playstyles": [玩法名]}},
             "switches": {开关 key: bool}}

    Returns:
        JSON 文本 ``{"ok": bool, "message": str}``。
        校验规则与桌面 _start_tuning 一致，message 可直接 toast。
    """
    try:
        from ....runtime.ondevice.plugins import ensure_loaded

        ensure_loaded(("yysls",))

        from ..config.auto_tuning_config import (
            load_user_auto_tuning_config,
            save_user_auto_tuning_config,
        )
        from ..config.tune_slots import LOCKED_SLOTS, SLOT_LABELS
        from ..core.evaluator import get_tuning_rules
        from ..core.tuning_rules import (
            get_tune_config,
            get_tuning_group_manager,
        )

        data = json.loads(payload)
        if not isinstance(data, dict):
            raise ValueError(tr("payload 必须是 JSON 对象"))

        # 部位：只认已知且未禁用的 key，保持常量声明顺序
        raw_slots = set(data.get("selected_slots") or [])
        selected_slots = [
            key for key in SLOT_LABELS
            if key in raw_slots and key not in LOCKED_SLOTS
        ]
        if not selected_slots:
            return json.dumps(
                {"ok": False, "message": "请至少选择一个调律部位"},
                ensure_ascii=False,
            )

        # 规则：按注册表重建，来路不明的 key / 玩法名直接丢弃
        raw_rules = data.get("rules")
        raw_rules = raw_rules if isinstance(raw_rules, dict) else {}
        rules_cfg: dict[str, dict] = {}
        enabled_count = 0
        for key, rule in get_tuning_rules().items():
            cfg = raw_rules.get(key)
            cfg = cfg if isinstance(cfg, dict) else {}
            entry: dict = {"enabled": bool(cfg.get("enabled", False))}
            declared = list(rule.playstyle_options)
            if declared:
                selected = cfg.get("playstyles")
                entry["playstyles"] = (
                    declared if selected is None
                    else [name for name in declared if name in selected]
                )
                if entry["enabled"] and not entry["playstyles"]:
                    return json.dumps(
                        {"ok": False,
                         "message": f"规则「{rule.name}」需至少勾选一个玩法"},
                        ensure_ascii=False,
                    )
            if entry["enabled"]:
                enabled_count += 1
            rules_cfg[key] = entry
        if not enabled_count:
            return json.dumps(
                {"ok": False, "message": "请至少选择一个调律规则"},
                ensure_ascii=False,
            )

        raw_switches = data.get("switches")
        raw_switches = raw_switches if isinstance(raw_switches, dict) else {}
        switch_keys = get_tune_config().switches
        switches = {key: bool(raw_switches.get(key, False)) for key in switch_keys}

        # 桌面端调试/后台参数不进设备端 UI，保存时保留该用户的原值。
        old = load_user_auto_tuning_config(username)

        # 基础规则组：按注册表校验，非法/缺省回退原值
        raw_group = data.get("base_group")
        group_keys = get_tuning_group_manager().get_groups()
        if isinstance(raw_group, str) and raw_group in group_keys:
            base_group = raw_group
        else:
            base_group = old.get("base_group", "")
        save_user_auto_tuning_config(username, {
            **old,
            "selected_slots": selected_slots,
            "rules": rules_cfg,
            "switches": {**old.get("switches", {}), **switches},
            "base_group": base_group,
        })
        return json.dumps({"ok": True, "message": tr("已保存")}, ensure_ascii=False)
    except Exception as e:
        return json.dumps(
            {"ok": False, "message": f"{type(e).__name__}: {e}"},
            ensure_ascii=False,
        )


def get_settings(username: str) -> dict:
    """专用手机编辑器协议，所有候选仍来自调律权威注册表。"""
    view = json.loads(get_tuning_config(username))
    if not view["ok"]:
        raise ValueError(view["error"])
    values = {
        "base_group": next((group["key"] for group in view["base_groups"] if group["checked"]), ""),
        "selected_slots": [slot["key"] for group in view["slot_groups"] for slot in group["slots"] if slot["checked"]],
        "rules": {rule["key"]: {"enabled": rule["enabled"], "playstyles": [
            item["name"] for item in rule["playstyles"] if item["checked"]]} for rule in view["rules"]},
        "switches": {item["key"]: item["checked"] for item in view["switches"]},
    }
    return {"kind": "tuning", "values": values, "schema": view}


def save_settings(username: str, values: dict) -> None:
    result = json.loads(save_tuning_config(json.dumps(values, ensure_ascii=False), username))
    if not result["ok"]:
        raise ValueError(result["message"])


def validate_for_run(username: str) -> None:
    from ..config.auto_tuning_config import load_user_auto_tuning_config
    from ..config.tune_slots import LOCKED_SLOTS, SLOT_LABELS
    view = get_settings(username)
    schema = view["schema"]
    saved = load_user_auto_tuning_config(username)
    rules = {rule["key"]: rule for rule in schema["rules"]}
    for key, entry in (saved.get("rules") or {}).items():
        if not entry.get("enabled"):
            continue
        if key not in rules:
            raise ValueError("调律规则已变更，请在任务设置中重新选择规则")
        options = {item["name"] for item in rules[key]["playstyles"]}
        selected = entry.get("playstyles")
        if selected is not None and set(selected) - options:
            raise ValueError("调律玩法已变更，请在任务设置中重新选择玩法")
    selected_slots = saved.get("selected_slots") or []
    if not any(slot in SLOT_LABELS and slot not in LOCKED_SLOTS for slot in selected_slots):
        raise ValueError("请先在任务设置中选择调律部位")
    if any(slot not in SLOT_LABELS for slot in selected_slots):
        raise ValueError("调律部位已变更，请在任务设置中重新选择部位")
    enabled = [rule for rule in rules.values() if rule["enabled"]]
    if not enabled:
        raise ValueError("请先在任务设置中启用调律规则")
    if any(rule["playstyles"] and not any(item["checked"] for item in rule["playstyles"]) for rule in enabled):
        raise ValueError("请先为启用的调律规则选择玩法")
