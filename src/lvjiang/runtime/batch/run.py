"""批量的运行态：本次执行草稿。

批量有三层状态，边界见 `docs/30-design/02-decisions/batch/04-batch-state-layers.md`：

- **配置组定义** `BatchConfigItem`（`batch.json`）——可见范围、初始顺序、默认勾选、
  调度单元、生命周期 wf。只在「批量配置」窗口里改。
- **运行草稿** `BatchRunDraft`（`interface.json` 根节点的 `batch`）——本次要跑哪些、
  按什么顺序、跑几轮、有没有人看守、生命周期参数怎么填。主页面改它，**永不反写
  定义层**。
- **执行快照** `BatchRunSpec`（内存，见 `core/batch/scheduler.py`）——点开始那一刻
  把上面两层合成一份冻结数据，调度器只认它。

草稿按配置组的**稳定 ID** 隔离：用名称做 key 的话，重命名要搬迁状态，删掉再建
同名还会继承上一个组的草稿。
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from .config import WORKFLOW_PHASES


def _workflow_params(value: object) -> dict[str, dict]:
    """只保留已知阶段的参数映射；其它形状一律丢弃。"""
    if not isinstance(value, dict):
        return {}
    result: dict[str, dict] = {}
    for phase, values in value.items():
        if phase in WORKFLOW_PHASES and isinstance(values, dict) and values:
            result[str(phase)] = dict(values)
    return result


def _switch_mode(value: object) -> str:
    mode = str(value or "auto").strip().lower()
    return mode if mode in {"auto", "always", "never"} else "auto"


def _unique(values: object) -> list[str]:
    if not isinstance(values, list):
        return []
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if isinstance(value, str) and value and value not in seen:
            seen.add(value)
            result.append(value)
    return result


@dataclass
class BatchSelection:
    """一类候选在本次运行中的显示顺序与勾选集合。

    ``order`` 是**全部候选**的本次顺序（含未勾选的），``checked`` 是其中要执行的。
    两者必须分开：合在一起的话，取消勾选就会丢掉它的位置，重新勾上只能落到末尾。
    """

    order: list[str] = field(default_factory=list)
    checked: list[str] = field(default_factory=list)

    def reconcile(self, candidates: list[str], defaults: list[str]) -> None:
        """按定义层的候选与默认勾选协调本次草稿。

        规则（定义变化不该清掉用户刚调好的本次顺序）：

        1. 已不在候选里的条目丢弃——配置组里删掉了，或该属性值不存在了；
        2. 仍在候选里的条目保留草稿中的勾选与顺序；
        3. 新出现的候选按定义层顺序追加，勾选状态取定义层的默认值。

        空草稿走同一条路径：所有候选按定义顺序进来，按默认值勾选——于是
        「配置组第一次使用」和「恢复默认」不需要第二套代码。
        """
        known = set(candidates)
        default_set = set(defaults)
        order = [value for value in _unique(self.order) if value in known]
        checked = {value for value in self.checked if value in known}
        seen = set(order)
        for value in candidates:
            if value in seen:
                continue
            order.append(value)
            seen.add(value)
            if value in default_set:
                checked.add(value)
        self.order = order
        self.checked = [value for value in order if value in checked]

    @classmethod
    def from_defaults(
        cls, candidates: list[str], defaults: list[str],
    ) -> "BatchSelection":
        """按定义层重建：顺序回到初始顺序，勾选回到默认勾选。"""
        default_set = set(defaults)
        return cls(
            order=list(candidates),
            checked=[value for value in candidates if value in default_set],
        )

    def execution_order(self) -> list[str]:
        """本次实际执行顺序：按 order 过滤出勾选项。"""
        checked = set(self.checked)
        return [value for value in self.order if value in checked]

    def to_dict(self) -> dict:
        return {"order": list(self.order), "checked": list(self.checked)}

    @staticmethod
    def from_dict(data: object) -> "BatchSelection":
        source = data if isinstance(data, dict) else {}
        return BatchSelection(
            order=_unique(source.get("order")),
            checked=_unique(source.get("checked")),
        )


def _sort_direction(value: object) -> str:
    return "desc" if str(value or "asc").strip().lower() == "desc" else "asc"


@dataclass
class BatchRunDraft:
    """一个配置组的本次执行草稿。

    ``units`` 按属性键分别保存：调度单元在运行草稿中可随时切换，切回去时还能记得
    上次在那个键下勾了哪些；``users`` 在所有模式下都保存实际用户的顺序与勾选。
    """

    tasks: BatchSelection = field(default_factory=BatchSelection)
    users: BatchSelection = field(default_factory=BatchSelection)
    units: dict[str, BatchSelection] = field(default_factory=dict)
    execution_unit_key: str = "user"
    profile_sort_key: str = ""
    profile_sort_direction: str = "asc"
    rounds: int = 1
    switch_mode: str = "auto"
    unattended: bool = False
    #: 生命周期参数，按阶段存。参数定义仍从 wf 文件头实时读取，这里只存取值；
    #: 换工作流后由快照按实际声明的参数名过滤，不会有残留值生效。
    workflow_params: dict[str, dict] = field(default_factory=dict)

    def entry_selection(self, unit_key: str | None = None) -> BatchSelection:
        """指定或当前调度单元对应的条目选择（用户名或属性值）。"""
        key = str(unit_key or self.execution_unit_key or "user").strip() or "user"
        if key == "user":
            return self.users
        return self.units.setdefault(key, BatchSelection())

    def reconcile(
        self,
        *,
        task_candidates: list[str],
        task_defaults: list[str],
        entry_candidates: list[str],
        entry_defaults: list[str],
        unit_key: str | None = None,
        user_candidates: list[str] | None = None,
        user_defaults: list[str] | None = None,
    ) -> None:
        resolved_key = str(unit_key or self.execution_unit_key or "user").strip() or "user"
        self.execution_unit_key = resolved_key
        self.tasks.reconcile(task_candidates, task_defaults)
        if resolved_key == "user":
            self.users.reconcile(entry_candidates, entry_defaults)
        else:
            if user_candidates is not None:
                self.users.reconcile(
                    user_candidates,
                    user_defaults if user_defaults is not None else user_candidates,
                )
            self.entry_selection(resolved_key).reconcile(
                entry_candidates, entry_defaults,
            )
        if not isinstance(self.profile_sort_key, str):
            self.profile_sort_key = ""
        self.profile_sort_direction = _sort_direction(self.profile_sort_direction)
        if not isinstance(self.rounds, int) or isinstance(self.rounds, bool):
            self.rounds = 1
        self.rounds = min(999, max(1, self.rounds))
        self.switch_mode = _switch_mode(self.switch_mode)
        self.unattended = bool(self.unattended)
        self.workflow_params = _workflow_params(self.workflow_params)

    def to_dict(self) -> dict:
        unit_key = str(self.execution_unit_key or "user").strip() or "user"
        return {
            "tasks": self.tasks.to_dict(),
            "users": self.users.to_dict(),
            "units": {
                key: value.to_dict() for key, value in self.units.items()
            },
            "execution_unit_key": unit_key,
            "profile_sort_key": self.profile_sort_key if isinstance(self.profile_sort_key, str) else "",
            "profile_sort_direction": _sort_direction(self.profile_sort_direction),
            "rounds": self.rounds,
            "switch_mode": _switch_mode(self.switch_mode),
            "unattended": self.unattended,
            "workflow_params": {
                phase: dict(values)
                for phase, values in self.workflow_params.items()
            },
        }

    @staticmethod
    def from_dict(data: object) -> "BatchRunDraft":
        source = data if isinstance(data, dict) else {}
        raw_units = source.get("units")
        units = {
            key: BatchSelection.from_dict(value)
            for key, value in raw_units.items()
            if isinstance(key, str) and key
        } if isinstance(raw_units, dict) else {}
        rounds = source.get("rounds", 1)
        tasks_sel = BatchSelection.from_dict(source.get("tasks"))
        users_sel = BatchSelection.from_dict(source.get("users"))
        raw_unit_key = source.get("execution_unit_key")
        if isinstance(raw_unit_key, str) and raw_unit_key.strip():
            unit_key = raw_unit_key.strip()
        elif units and not users_sel.order:
            unit_key = next(iter(units))
        else:
            unit_key = "user"
        raw_sort_key = source.get("profile_sort_key")
        return BatchRunDraft(
            tasks=tasks_sel,
            users=users_sel,
            units=units,
            execution_unit_key=unit_key,
            profile_sort_key=str(raw_sort_key) if isinstance(raw_sort_key, str) else "",
            profile_sort_direction=_sort_direction(source.get("profile_sort_direction")),
            rounds=rounds if isinstance(rounds, int)
            and not isinstance(rounds, bool) else 1,
            switch_mode=_switch_mode(source.get("switch_mode")),
            unattended=bool(source.get("unattended", False)),
            workflow_params=_workflow_params(source.get("workflow_params")),
        )


# ─── interface.json 根节点的 batch ─────────────────────────
#
# 活动组回答"本实例在看哪个组"，草稿是用户一行行调出来的数据；两者都要
# 持久化，重启后恢复上次页面状态。
#
# 写入必须在 SessionStore 锁内改最新节点；先 get 再整体 update 会让两个实例用
# 各自的旧快照互相覆盖。

_BATCH_NODE = "batch"


def _batch_node() -> dict:
    from ...core.config.interface import get_interface_store

    node = get_interface_store().get_node(_BATCH_NODE, {})
    return node if isinstance(node, dict) else {}


def _mutate_batch_node(mutator: Callable[[dict], None]) -> None:
    from ...core.config.interface import get_interface_store

    def _merge(old: object) -> dict:
        node = dict(old) if isinstance(old, dict) else {}
        mutator(node)
        return node

    get_interface_store().mutate_node(_BATCH_NODE, _merge)


def active_group_id() -> str:
    """主页面当前选中的配置组 ID。

    与运行草稿同在 batch 节点，但语义不同：它回答"本实例在看哪个组"，
    草稿是用户必须保存的数据。不进 batch.json。
    """
    value = _batch_node().get("active_group_id")
    return value if isinstance(value, str) else ""


def set_active_group_id(group_id: str) -> None:
    def _set(section: dict) -> None:
        section["active_group_id"] = str(group_id or "")

    _mutate_batch_node(_set)


def load_draft(group_id: str) -> BatchRunDraft:
    if not group_id:
        return BatchRunDraft()
    drafts = _batch_node().get("drafts")
    raw = drafts.get(group_id) if isinstance(drafts, dict) else None
    return BatchRunDraft.from_dict(raw)


def save_draft(group_id: str, draft: BatchRunDraft) -> None:
    if not group_id:
        return

    def _save(section: dict) -> None:
        drafts = section.get("drafts")
        drafts = dict(drafts) if isinstance(drafts, dict) else {}
        drafts[group_id] = draft.to_dict()
        section["drafts"] = drafts

    _mutate_batch_node(_save)


def forget_drafts(keep_group_ids: list[str]) -> None:
    """删除配置组后清掉它的草稿，避免 session 里堆积孤儿数据。"""
    keep = set(keep_group_ids)

    def _forget(section: dict) -> None:
        drafts = section.get("drafts")
        if not isinstance(drafts, dict):
            return
        section["drafts"] = {
            key: value for key, value in drafts.items() if key in keep
        }

    _mutate_batch_node(_forget)


def forget_draft(group_id: str, replacement_id: str = "") -> None:
    """只删除所属配置组的草稿，并修复指向它的活动引用。"""
    def _remove(section: dict) -> None:
        drafts = dict(section.get("drafts", {}))
        drafts.pop(group_id, None)
        section["drafts"] = drafts
        if section.get("active_group_id") == group_id:
            section["active_group_id"] = replacement_id
    _mutate_batch_node(_remove)


def profile_user_order(order: list[str], key: str, direction: str) -> tuple[list[str], int]:
    """按定义的 Profile 值做一次稳定排序，缺失值放末尾；不写配置。"""
    import math

    from loguru import logger

    from ...core.profile.models import MODEL_QUOTA
    from ...core.profile.schema import get_profile_config
    from ...core.profile.service import profile_read
    schema = get_profile_config()
    if schema.get_key(key) is None:
        raise ValueError("指定排序的数据项已不可用，请在批量配置中重新选择")
    quota = schema.get_model_type(key) == MODEL_QUOTA
    values: dict[str, float | None] = {}
    for username in order:
        try:
            value = profile_read(username, key)
        except Exception as exc:
            logger.warning(f"读取用户 Profile 排序值失败: {username}/{key}: {exc}")
            values[username] = None
            continue
        if value is None and quota:
            values[username] = 0.0
            continue
        try:
            number = float(value) if value is not None else None
        except (TypeError, ValueError):
            number = None
        values[username] = number if number is not None and math.isfinite(number) else None
    descending = direction == "desc"
    result = sorted(order, key=lambda name: (values[name] is None, -(values[name] or 0) if descending else (values[name] or 0)))
    return result, sum(value is None for value in values.values())

