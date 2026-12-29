"""无 UI 批量执行计划预检与只剪不增构造（供 Flow 调度等无界面入口复用）。"""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Callable

from loguru import logger

from ...core.users.document import list_user_names, load_user_metadata
from ...workflows.discovery import (
    discover_scripts,
    script_display_name,
)
from .config import BatchConfigItem, load_batch_config, validate_unit_workflows
from .exclusions import collect_exclusions
from .models import BatchRunSpec, BatchScript
from .run import BatchRunDraft, BatchSelection


def _coerce_draft(draft_data: BatchRunDraft | dict[str, Any]) -> BatchRunDraft:
    if isinstance(draft_data, BatchRunDraft):
        return copy.deepcopy(draft_data)
    if isinstance(draft_data, dict):
        return BatchRunDraft.from_dict(copy.deepcopy(draft_data))
    raise TypeError(f"不支持的批量草稿类型: {type(draft_data).__name__}")


def _prune_selection(
    selection: BatchSelection,
    valid_candidates: set[str],
    *,
    fallback_order: list[str],
) -> tuple[list[str], list[str]]:
    """只剪不增校验：保留仍有效且勾选的条目，绝不静默追加新候选。"""
    pruned: list[str] = []
    if selection.order:
        checked_set = set(selection.checked)
        for item_id in selection.order:
            if item_id in valid_candidates:
                if item_id in checked_set and item_id not in pruned:
                    pruned.append(item_id)
            else:
                pruned.append(f"__DROP__:{item_id}")
        dropped = [x[9:] for x in pruned if x.startswith("__DROP__:")]
        kept = [x for x in pruned if not x.startswith("__DROP__:")]
        return kept, dropped
    # 空 order（例如新建空白草稿）按传入的 fallback_order 过滤
    kept = [item_id for item_id in fallback_order if item_id in valid_candidates]
    return kept, []


def build_batch_run_spec_prune_only(
    batch_group_id: str,
    draft_data: BatchRunDraft | dict[str, Any],
    *,
    users_dir: Path | None = None,
    config_loader: Callable[[], Any] | None = None,
    script_catalog: dict[str, dict[str, Any]] | None = None,
    available_users: set[str] | None = None,
    rounds: int | None = None,
) -> tuple[BatchRunSpec, list[str]]:
    """根据 ``batch_group_id`` 与独立草稿构造 ``BatchRunSpec``，严格只剪不增。"""
    if not batch_group_id:
        raise ValueError("批量配置组 ID 不能为空")
    cfg = (config_loader or load_batch_config)()
    item: BatchConfigItem | None = next(
        (g for g in cfg.configs.values() if g.id == batch_group_id),
        None,
    )
    if item is None:
        raise ValueError(f"批量配置组不存在: {batch_group_id}")

    draft = _coerce_draft(draft_data)
    warnings: list[str] = []

    catalog = (
        script_catalog
        if script_catalog is not None
        else {str(s["id"]): s for s in discover_scripts() if s.get("id")}
    )
    valid_task_ids = {tid for tid in item.task_ids if tid in catalog}
    selected_task_ids, dropped_tasks = _prune_selection(
        draft.tasks,
        valid_task_ids,
        fallback_order=list(item.default_task_ids or item.task_ids),
    )
    if dropped_tasks:
        msg = f"批量配置组「{item.name}」已剔除失效任务: {', '.join(dropped_tasks)}"
        logger.warning(msg)
        warnings.append(msg)
    if not selected_task_ids:
        raise ValueError(f"批量配置组「{item.name}」没有可执行任务")

    scripts = [
        BatchScript(
            id=tid,
            name=script_display_name(catalog[tid]),
            wf_file=str(catalog[tid].get("wf_file") or ""),
            class_name=str(catalog[tid].get("class") or ""),
            scope=str(catalog[tid].get("scope") or "daily"),
            parameters=catalog[tid].get("parameters"),
            env=catalog[tid].get("env"),
            batch_check=str(catalog[tid].get("batch_check") or ""),
            unit_profile_keys=tuple(
                str(k) for k in (catalog[tid].get("batch_unit_profile_keys") or [])
            ),
        )
        for tid in selected_task_ids
    ]

    users_pool = (
        available_users
        if available_users is not None
        else set(list_user_names())
    )
    valid_users = [u for u in item.usernames if u in users_pool]
    unit_key = str(draft.execution_unit_key or "user").strip() or "user"
    attr_mode = unit_key != "user"
    unit_wf_err = validate_unit_workflows(
        unit_key,
        item.workflows,
        group_name=item.name,
    )
    if unit_wf_err:
        raise ValueError(unit_wf_err)

    if attr_mode:
        selected_users, dropped_users = _prune_selection(
            draft.users,
            set(valid_users),
            fallback_order=list(item.default_usernames or valid_users),
        )
        if dropped_users:
            msg = f"批量配置组「{item.name}」已剔除失效用户: {', '.join(dropped_users)}"
            logger.warning(msg)
            warnings.append(msg)
        if not selected_users:
            raise ValueError(f"批量配置组「{item.name}」没有可执行用户")
        unit_candidates: list[str] = []
        for u in selected_users:
            meta = load_user_metadata(u, users_dir)
            val = (
                str(meta.attributes.get(unit_key, "")).strip()
                if meta is not None else ""
            )
            if val and val not in unit_candidates:
                unit_candidates.append(val)
        unit_sel = draft.units.get(unit_key, BatchSelection())
        entries, dropped_entries = _prune_selection(
            unit_sel,
            set(unit_candidates),
            fallback_order=list(unit_candidates),
        )
        candidate_usernames: list[str] | None = selected_users
    else:
        entries, dropped_entries = _prune_selection(
            draft.users,
            set(valid_users),
            fallback_order=list(item.default_usernames or valid_users),
        )
        candidate_usernames = None

    if dropped_entries:
        msg = f"批量配置组「{item.name}」已剔除失效单元: {', '.join(dropped_entries)}"
        logger.warning(msg)
        warnings.append(msg)
    if not entries:
        raise ValueError(f"批量配置组「{item.name}」没有可执行单元")

    excluded = collect_exclusions(
        candidate_usernames if attr_mode and candidate_usernames is not None else entries,
        selected_task_ids,
        users_dir,
    )
    spec = BatchRunSpec.build(
        item,
        draft,
        entries=entries,
        scripts=scripts,
        candidate_usernames=candidate_usernames,
        excluded=excluded,
        rounds=rounds,
    )
    return spec, warnings
