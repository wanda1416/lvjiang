"""设备端动态执行组队列协议（主仓通用契约，零插件依赖）。

将“动态执行组（BatchRunSpec 序列）”从静态 ``batch.json`` 解耦，允许 PC 端
（任务调度插件、批量页或 CLI）把多组异构任务（含非用户属性单元与冻结参数）
一次性投递给手机，由手机端复用 ``BatchScheduler`` 顺序离线执行并持久化结果。
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

DEVICE_QUEUE_SCHEMA_VERSION = 1

#: 队列不可变终态集合（不包含可继续或撤销剩余组的 stopped）
QUEUE_FINAL_STATES = frozenset({"completed", "failed", "cancelled"})
UNIT_TERMINAL_STATES = frozenset({"completed", "failed", "skipped", "stopped"})


def unit_slot_key(round_index: int, entry_index: int, task_id: str) -> str:
    """构造队列内唯一单元键：``<0-based round>:<0-based entry>:<task_id>``。"""
    return f"{int(round_index)}:{int(entry_index)}:{str(task_id)}"


@dataclass(frozen=True)
class DeviceQueuePackage:
    """单个动态执行组的可序列化描述，与 ``BatchRunSpec`` 一一对应。"""

    package_id: str
    name: str
    execution_unit_key: str = "user"
    entries: tuple[str, ...] = ()
    candidate_usernames: tuple[str, ...] = ()
    script_ids: tuple[str, ...] = ()
    rounds: int = 1
    workflows: dict[str, str] = field(default_factory=dict)
    workflow_params: dict[str, dict[str, Any]] = field(default_factory=dict)
    param_overrides: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)
    excluded: dict[str, tuple[str, ...]] = field(default_factory=dict)
    skip_lifecycle_for_single_item: bool = True
    switch_mode: str = "auto"
    unattended: bool = False
    allow_portrait: bool = False
    #: 可选不透明映射：``unit_slot_key -> 调用方单元 ID``，供结果回填精准匹配。
    unit_ids: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "package_id": self.package_id,
            "name": self.name,
            "execution_unit_key": self.execution_unit_key,
            "entries": list(self.entries),
            "candidate_usernames": list(self.candidate_usernames),
            "script_ids": list(self.script_ids),
            "rounds": int(self.rounds),
            "workflows": dict(self.workflows),
            "workflow_params": copy.deepcopy(self.workflow_params),
            "param_overrides": copy.deepcopy(self.param_overrides),
            "excluded": {k: list(v) for k, v in self.excluded.items()},
            "skip_lifecycle_for_single_item": bool(self.skip_lifecycle_for_single_item),
            "switch_mode": self.switch_mode,
            "unattended": bool(self.unattended),
            "allow_portrait": bool(self.allow_portrait),
            "unit_ids": dict(self.unit_ids),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> DeviceQueuePackage:
        if not isinstance(raw, dict):
            raise ValueError("动态执行组必须是对象")
        package_id = str(raw.get("package_id") or "").strip()
        if not package_id:
            raise ValueError("动态执行组缺少 package_id")
        name = str(raw.get("name") or package_id).strip()
        unit_key = str(raw.get("execution_unit_key") or "user").strip() or "user"
        entries = tuple(str(x).strip() for x in (raw.get("entries") or ()) if str(x).strip())
        candidates_raw = raw.get("candidate_usernames")
        candidates = (
            tuple(str(x).strip() for x in candidates_raw if str(x).strip())
            if isinstance(candidates_raw, (list, tuple))
            else entries
        )
        script_ids = tuple(
            str(x).strip() for x in (raw.get("script_ids") or ()) if str(x).strip()
        )
        if not entries or not script_ids:
            raise ValueError(f"动态执行组「{name}」缺少有效执行单元或任务")
        rounds = max(1, int(raw.get("rounds") or 1))
        workflows_raw = raw.get("workflows")
        workflows = (
            {str(k): str(v or "") for k, v in workflows_raw.items()}
            if isinstance(workflows_raw, dict)
            else {}
        )
        wf_params_raw = raw.get("workflow_params")
        workflow_params = (
            {
                str(k): copy.deepcopy(v)
                for k, v in wf_params_raw.items()
                if isinstance(v, dict)
            }
            if isinstance(wf_params_raw, dict)
            else {}
        )
        overrides_raw = raw.get("param_overrides")
        param_overrides: dict[str, dict[str, dict[str, Any]]] = {}
        if isinstance(overrides_raw, dict):
            for user_key, tasks_map in overrides_raw.items():
                if not isinstance(tasks_map, dict):
                    continue
                cleaned_tasks = {
                    str(tid): copy.deepcopy(params)
                    for tid, params in tasks_map.items()
                    if isinstance(params, dict)
                }
                if cleaned_tasks:
                    param_overrides[str(user_key)] = cleaned_tasks
        excluded_raw = raw.get("excluded")
        excluded: dict[str, tuple[str, ...]] = {}
        if isinstance(excluded_raw, dict):
            for user_key, task_list in excluded_raw.items():
                if not isinstance(task_list, (list, tuple)):
                    continue
                cleaned = tuple(sorted({str(t).strip() for t in task_list if str(t).strip()}))
                if cleaned:
                    excluded[str(user_key)] = cleaned
        switch_mode = str(raw.get("switch_mode") or "auto").strip().lower()
        if switch_mode not in {"auto", "always", "never"}:
            switch_mode = "auto"
        unit_ids_raw = raw.get("unit_ids")
        unit_ids = (
            {str(k): str(v) for k, v in unit_ids_raw.items() if str(k) and str(v)}
            if isinstance(unit_ids_raw, dict)
            else {}
        )
        return cls(
            package_id=package_id,
            name=name,
            execution_unit_key=unit_key,
            entries=entries,
            candidate_usernames=candidates,
            script_ids=script_ids,
            rounds=rounds,
            workflows=workflows,
            workflow_params=workflow_params,
            param_overrides=param_overrides,
            excluded=excluded,
            skip_lifecycle_for_single_item=bool(
                raw.get("skip_lifecycle_for_single_item", True)
            ),
            switch_mode=switch_mode,
            unattended=bool(raw.get("unattended", False)),
            allow_portrait=bool(raw.get("allow_portrait", False)),
            unit_ids=unit_ids,
        )


@dataclass(frozen=True)
class DeviceQueuePlan:
    """一次投递给手机的动态执行组顺序队列。"""

    queue_id: str
    packages: tuple[DeviceQueuePackage, ...]
    name: str = ""
    created_at: str = ""
    schema_version: int = DEVICE_QUEUE_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": int(self.schema_version),
            "queue_id": self.queue_id,
            "name": self.name,
            "created_at": self.created_at,
            "packages": [pkg.to_dict() for pkg in self.packages],
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> DeviceQueuePlan:
        if not isinstance(raw, dict):
            raise ValueError("设备执行队列必须是 JSON 对象")
        schema = int(raw.get("schema_version") or DEVICE_QUEUE_SCHEMA_VERSION)
        if schema != DEVICE_QUEUE_SCHEMA_VERSION:
            raise ValueError(f"不支持的设备执行队列版本：{schema}")
        queue_id = str(raw.get("queue_id") or "").strip()
        if not queue_id:
            raise ValueError("设备执行队列缺少 queue_id")
        pkgs_raw = raw.get("packages")
        if not isinstance(pkgs_raw, list) or not pkgs_raw:
            raise ValueError("设备执行队列至少需要包含一个动态执行组")
        packages = tuple(DeviceQueuePackage.from_dict(item) for item in pkgs_raw)
        seen_ids: set[str] = set()
        for pkg in packages:
            if pkg.package_id in seen_ids:
                raise ValueError(f"动态执行组 package_id 重复：{pkg.package_id}")
            seen_ids.add(pkg.package_id)
        return cls(
            queue_id=queue_id,
            packages=packages,
            name=str(raw.get("name") or "").strip(),
            created_at=str(raw.get("created_at") or "").strip(),
            schema_version=schema,
        )
