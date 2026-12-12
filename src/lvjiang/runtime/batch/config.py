"""批量执行配置的独立持久化存储。"""
from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from uuid import uuid4

from loguru import logger

from ...core.fs_util import atomic_write_text

BATCH_DOCUMENT_TYPE = "lvjiang.batch"
BATCH_CONFIG_VERSION = 2
_WRITE_LOCK = threading.RLock()


class BatchConfigConflict(ValueError):
    """编辑期间磁盘定义改变，需用户确认覆盖。"""
#: 生命周期工作流阶段。运行草稿也用这份列表裁剪参数键。
WORKFLOW_PHASES = (
    "batch_setup", "batch_teardown",
    "prepare_item", "finish_item",
    "select_user",
    # 无人值守恢复：不在正常流程里排程，只在引擎撞到弹窗后由调度器调用。
    "recover_unattended",
)


@dataclass
class BatchWorkflows:
    batch_setup: str = ""
    select_user: str = ""
    prepare_item: str = ""
    finish_item: str = ""
    batch_teardown: str = ""
    recover_unattended: str = ""

    def to_dict(self) -> dict:
        return {
            "batch_setup": self.batch_setup,
            "select_user": self.select_user,
            "prepare_item": self.prepare_item,
            "finish_item": self.finish_item,
            "batch_teardown": self.batch_teardown,
            "recover_unattended": self.recover_unattended,
        }

    @staticmethod
    def from_dict(data: object) -> "BatchWorkflows":
        source = data if isinstance(data, dict) else {}
        return BatchWorkflows(**{
            key: str(source.get(key, ""))
            for key in WORKFLOW_PHASES
        })


def _unique_strings(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return list(dict.fromkeys(item for item in value if isinstance(item, str) and item))


@dataclass
class BatchConfigItem:
    """一个配置组的**定义**：可见范围、初始顺序、默认勾选与生命周期结构。

    这里只放"配置组是什么"。"本次要跑哪些、跑几轮、有没有人看守"属于运行草稿
    （`core/batch/run.py`），存在 session 里，由主页面维护——定义层永远不被
    主页面的一次临时选择改写。
    """

    #: 稳定 ID。草稿、执行历史都按它关联；名称只用于展示，可随时改。
    id: str = ""
    name: str = ""
    #: 可见任务及初始顺序（配置组定义的全部候选）
    task_ids: list[str] = field(default_factory=list)
    #: 可见用户及初始顺序
    usernames: list[str] = field(default_factory=list)
    #: 默认勾选：配置组首次使用、或用户点「恢复默认」时勾上哪些
    default_task_ids: list[str] = field(default_factory=list)
    default_usernames: list[str] = field(default_factory=list)
    #: 属性单元的默认勾选，按属性键分开存
    default_units: dict[str, list[str]] = field(default_factory=dict)
    #: 调度单元。它决定主页面候选列表的内容、生命周期契约和准备 wf 的合法性，
    #: 属于配置组定义，不是单次选择。
    execution_unit_key: str = "user"
    #: 右键「按 Profile 排序」用哪个键、什么方向。定义的是排序**能力**，
    #: 排完的实际顺序属于运行草稿。
    profile_sort_key: str = ""
    profile_sort_direction: str = "asc"
    workflows: BatchWorkflows = field(default_factory=BatchWorkflows)
    #: 生命周期参数属于本次执行，存在运行草稿里；定义层不再保存，也不再读取
    #: 旧文件里的 workflow_params 字段——下次保存配置组时自然消失。
    skip_lifecycle_for_single_item: bool = True

    def __post_init__(self) -> None:
        # ID 在构造时就得有：调用方往往先 `configs[item.id] = item` 再保存，
        # 留到 normalize 才生成会让那一步拿到空字符串当 key。
        if not isinstance(self.id, str) or not self.id:
            self.id = uuid4().hex

    def normalize(self) -> None:
        from ...core.users.models import is_valid_username

        if not isinstance(self.id, str) or not self.id:
            self.id = uuid4().hex
        self.task_ids = _unique_strings(self.task_ids)
        self.usernames = [
            name for name in _unique_strings(self.usernames) if is_valid_username(name)
        ]
        visible_tasks = set(self.task_ids)
        visible_users = set(self.usernames)
        # 默认勾选必须是可见项的子集：可见范围缩小后，留着失效的默认值只会在
        # 下次「恢复默认」时勾出已经不存在的条目。
        self.default_task_ids = [
            task_id for task_id in _unique_strings(self.default_task_ids)
            if task_id in visible_tasks
        ]
        self.default_usernames = [
            name for name in _unique_strings(self.default_usernames)
            if name in visible_users
        ]
        value = self.default_units
        self.default_units = {
            key: _unique_strings(items)
            for key, items in value.items()
            if isinstance(key, str) and key and isinstance(items, list)
        } if isinstance(value, dict) else {}
        if not isinstance(self.execution_unit_key, str) or not self.execution_unit_key:
            self.execution_unit_key = "user"
        if not isinstance(self.profile_sort_key, str):
            self.profile_sort_key = ""
        if self.profile_sort_direction not in ("asc", "desc"):
            self.profile_sort_direction = "asc"
        if not isinstance(self.skip_lifecycle_for_single_item, bool):
            self.skip_lifecycle_for_single_item = True

    def to_dict(self) -> dict:
        self.normalize()
        return {
            "id": self.id,
            "name": self.name,
            "task_ids": list(self.task_ids),
            "usernames": list(self.usernames),
            "default_task_ids": list(self.default_task_ids),
            "default_usernames": list(self.default_usernames),
            "default_units": {
                key: list(value) for key, value in self.default_units.items()
            },
            "execution_unit_key": self.execution_unit_key,
            "profile_sort_key": self.profile_sort_key,
            "profile_sort_direction": self.profile_sort_direction,
            "workflows": self.workflows.to_dict(),
            "skip_lifecycle_for_single_item": self.skip_lifecycle_for_single_item,
        }

    @staticmethod
    def from_dict(name: str, data: object) -> "BatchConfigItem":
        """只读取当前配置组字段。"""
        source = data if isinstance(data, dict) else {}
        obsolete = {"selected_task_ids", "selected_usernames", "selected_units"} & source.keys()
        if obsolete:
            logger.warning(
                f"批量配置组 {name} 的旧字段 {', '.join(sorted(obsolete))} 不再读取；"
                "v2 请使用 default_task_ids/default_usernames/default_units")
        raw_workflows = source.get("workflows")
        workflow_source = (
            raw_workflows if isinstance(raw_workflows, dict) else {}
        )
        default_tasks = source.get("default_task_ids")
        default_users = source.get("default_usernames")
        default_units = source.get("default_units")
        item = BatchConfigItem(
            id=str(source.get("id") or "") or uuid4().hex,
            name=name,
            task_ids=_unique_strings(source.get("task_ids")),
            usernames=_unique_strings(source.get("usernames")),
            default_task_ids=_unique_strings(default_tasks),
            default_usernames=_unique_strings(default_users),
            default_units=default_units if isinstance(default_units, dict) else {},
            execution_unit_key=source.get("execution_unit_key", "user"),
            profile_sort_key=source.get("profile_sort_key", ""),
            profile_sort_direction=source.get("profile_sort_direction", "asc"),
            workflows=BatchWorkflows.from_dict(workflow_source),
            skip_lifecycle_for_single_item=(
                source.get("skip_lifecycle_for_single_item", True)
                if isinstance(
                    source.get("skip_lifecycle_for_single_item", True), bool)
                else True
            ),
        )
        item.normalize()
        return item


def lifecycle_parameter_definitions(
    workflows: BatchWorkflows,
) -> dict[str, list[dict]]:
    """读取四个生命周期工作流声明的参数定义。"""
    from ...core.config.resolver import get_root_resolver
    from ...workflows.metadata import metadata_for_script_config

    definitions: dict[str, list[dict]] = {}
    for phase in WORKFLOW_PHASES:
        wf_name = getattr(workflows, phase)
        path = (get_root_resolver().resolve_read(f"workflows/{wf_name}")
                if wf_name else None)
        if path is None:
            definitions[phase] = []
            continue
        metadata, _warning = metadata_for_script_config(path)
        definitions[phase] = list(metadata.get("parameters") or [])
    return definitions


def declares_user_selector(wf_name: str) -> bool:
    """选人 wf 是否声明了 ``#% batch_user_selector: true``。"""
    from ...core.config.resolver import get_root_resolver
    from ...workflows.metadata import metadata_for_script_config

    if not wf_name:
        return False
    path = get_root_resolver().resolve_read(f"workflows/{wf_name}")
    if path is None:
        return False
    metadata, _warning = metadata_for_script_config(path)
    return bool(metadata.get("batch_user_selector", False))


def validate_unit_workflows(
    execution_unit_key: str,
    workflows: BatchWorkflows,
    *,
    group_name: str = "",
) -> str:
    """校验调度单元与用户选择流程的合法性，返回错误文案（空串合法）。"""
    prefix = f"批量配置组「{group_name}」" if group_name else ""
    select_wf = str(workflows.select_user or "").strip()
    if execution_unit_key != "user" and not select_wf:
        return (
            f"{prefix}当前按属性「{execution_unit_key}」调度，"
            "必须配置用户选择流程"
        )
    return ""


@dataclass
class BatchConfig:
    """全部配置组。按**稳定 ID** 索引，名称只用于展示。

    当前活动组属于主页面状态，存在 interface.json 的 `batch.active_group_id`，
    不在这里——"编辑哪个组"和"主页面默认跑哪个组"是两件事，放一起就会出现
    「在配置窗口切一下编辑对象，主页面默认组跟着变」这类越界。
    """

    configs: dict[str, BatchConfigItem] = field(default_factory=dict)
    _file_baseline: bytes | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        # 不变量：按稳定 ID 索引。调用方按名称拼出来的字典在这里自愈——
        # 否则会出现"键是名字、值的 id 是另一个"的半成品，草稿和历史的关联
        # 就会挂在一个随时会变的名字上。
        if any(key != item.id for key, item in self.configs.items()):
            self.configs = {item.id: item for item in self.configs.values()}

    def to_dict(self) -> dict:
        return {
            "document_type": BATCH_DOCUMENT_TYPE,
            "version": BATCH_CONFIG_VERSION,
            # 以条目自己的 ID 为 key：外层字典的 key 万一和它不一致，
            # 落盘后再读回来就会丢掉这个组。
            "groups": {item.id: item.to_dict() for item in self.configs.values()},
        }

    @staticmethod
    def from_dict(data: object) -> "BatchConfig":
        if (
            not isinstance(data, dict)
            or data.get("document_type") != BATCH_DOCUMENT_TYPE
        ):
            return BatchConfig()
        version = data.get("version")
        if version != BATCH_CONFIG_VERSION:
            logger.error("批量配置仅支持 v2，请先在 0.13.15 保存配置或重新配置")
            return BatchConfig()
        configs: dict[str, BatchConfigItem] = {}
        groups = data.get("groups", {})
        if isinstance(groups, dict):
            for key, raw in groups.items():
                if not isinstance(key, str) or not key or not isinstance(raw, dict):
                    continue
                item = BatchConfigItem.from_dict(str(raw.get("name") or key), raw)
                configs[item.id] = item
        return BatchConfig(configs=configs)

    # ─── 按名称查找（界面展示用；内部一律用 ID） ───

    def names(self) -> list[str]:
        return [item.name for item in self.configs.values()]

    def by_name(self, name: str) -> BatchConfigItem | None:
        for item in self.configs.values():
            if item.name == name:
                return item
        return None

    def get(self, group_id: str) -> BatchConfigItem | None:
        return self.configs.get(group_id)

    def first_id(self) -> str:
        return next(iter(self.configs), "")

    def resolve_id(self, group_id: str) -> str:
        """给定 ID 不存在时回退到第一个组，供主页面载入时自愈。"""
        return group_id if group_id in self.configs else self.first_id()

    def add(self, item: BatchConfigItem) -> BatchConfigItem:
        item.normalize()
        self.configs[item.id] = item
        return item


class BatchConfigStore:
    def __init__(self, path: Path | None = None):
        if path is None:
            from ... import constants
            path = constants.BATCH_CONFIG_PATH
        self.path = Path(path)
        self._thread_lock = _WRITE_LOCK

    @staticmethod
    def _mark_dirty() -> None:
        """落盘后标脏：batch.json 是账户级同步文档，待下一轮文档通道上传。"""
        from ...core.sync.dirty import mark_dirty
        from ...core.sync.registry import GLOBAL_LABEL

        mark_dirty(GLOBAL_LABEL, "batch")

    def _read_document_unlocked(self) -> object:
        if not self.path.exists():
            return {}
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.error(f"批量配置读取失败: {self.path}: {exc}")
            return {}

    def load(self) -> BatchConfig:
        with self._thread_lock:
            document = self._read_document_unlocked()
            config = BatchConfig.from_dict(document)
            config._file_baseline = self.path.read_bytes() if self.path.exists() else None
            return config

    def save(self, config: BatchConfig, *, force: bool = False) -> None:
        with self._thread_lock:
            current = self.path.read_bytes() if self.path.exists() else None
            if not force and current != config._file_baseline:
                raise BatchConfigConflict("批量配置已在磁盘更新，请重新加载或确认覆盖；草稿未丢失")
            text = json.dumps(config.to_dict(), ensure_ascii=False, indent=2)
            atomic_write_text(self.path, text, prefix=".batch_")
            config._file_baseline = self.path.read_bytes()
            self._mark_dirty()

    def mutate(self, mutator: Callable[[BatchConfig], None]) -> BatchConfig:
        with self._thread_lock:
            config = self.load()
            mutator(config)
            self.save(config)
            return config


def load_batch_config() -> BatchConfig:
    return BatchConfigStore().load()


def save_batch_config(config: BatchConfig, *, force: bool = False) -> None:
    BatchConfigStore().save(config, force=force)
    logger.info(f"批量配置已保存: {len(config.configs)} 个配置组")


def mutate_batch_config(mutator: Callable[[BatchConfig], None]) -> BatchConfig:
    return BatchConfigStore().mutate(mutator)


def remove_username_from_batch_configs(username: str) -> None:
    def remove(config: BatchConfig) -> None:
        for item in config.configs.values():
            item.usernames = [value for value in item.usernames if value != username]
            item.default_usernames = [
                value for value in item.default_usernames if value != username
            ]

    mutate_batch_config(remove)


from ...core.users.document import register_user_deleted_hook  # noqa: E402

register_user_deleted_hook(remove_username_from_batch_configs)
