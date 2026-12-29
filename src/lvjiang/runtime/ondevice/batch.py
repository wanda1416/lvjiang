"""手机批量页面、准备计划及后台执行适配器。"""
from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import asdict
from uuid import uuid4

from loguru import logger

from ...core.config.users import SessionManager
from ...core.history.daily import get_task_history_repository, resolve_history_path
from ...errors import log_failure
from ..batch.config import load_batch_config, validate_unit_workflows
from ..batch.run import (
    BatchRunDraft,
    active_group_id,
    load_draft,
    save_draft,
    set_active_group_id,
)
from ..batch.scheduler import (
    ST_FAILED,
    ST_NOT_RUN,
    ST_SKIPPED,
    ST_SUCCESS,
    BatchContext,
    BatchRunSpec,
    BatchScheduler,
    BatchScript,
)
from . import task_runner


def _json(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _groups():
    return load_batch_config().configs


def android_batch_catalog() -> dict[str, dict]:
    """返回手机端可批量执行的脚本目录（要求支持 android 且声明 batchable）。"""
    from ...workflows.discovery import list_exposed_scripts
    from .plugins import ensure_loaded

    ensure_loaded()
    return {
        t["id"]: t
        for t in list_exposed_scripts("android", device_entry=True)
        if t.get("batchable") and (not t.get("env") or "android" in t["env"])
    }


def bind_engine_to_batch_context(engine, ctx: BatchContext) -> None:
    """将手机执行引擎与运行态钩子统一绑定到 ``BatchContext``。"""
    ctx.capture, ctx.ocr, ctx.input_ctrl, ctx.layout = (
        engine._capture,
        engine._ocr,
        engine._input,
        engine._layout,
    )
    ctx.input_sim, ctx.delay_params = engine._input_sim, engine._delay_params
    ctx.android_apps, ctx.android_device = engine._android_apps, engine._android_device
    ctx.pause_event, ctx.ui_callback = (
        task_runner.get_pause_gate(),
        task_runner.get_task_ui_callback(),
    )
    ctx.layout_name = engine._layout.key
    ctx.task_run_id = uuid4().hex
    ctx.active_clock = task_runner.get_task_state().active_clock


def attach_thread_log_sink(
    state,
    *,
    forward_android_app_message: bool = False,
) -> int:
    """挂载当前线程专属日志汇，供批量与设备队列执行器复用。"""
    thread_id = threading.get_ident()

    def _capture_log(msg):
        text = msg.record["message"]
        state.log(text, msg.record["level"].name)
        if forward_android_app_message and text.startswith("[AndroidApp]"):
            state.set_message(text)

    return logger.add(
        _capture_log,
        filter=lambda record: record["thread"].id == thread_id,
    )


def _state(group_id: str = ""):
    from ...core.users.document import load_user_metadata
    from ...workflows.discovery import script_display_name
    tasks = android_batch_catalog()
    groups = _groups()
    key = group_id or active_group_id()
    if key not in groups:
        key = next(iter(groups), "")
    item = groups.get(key)
    if item is None:
        raise ValueError("尚无批量配置组，可新建配置或从电脑同步")
    available_users = set(task_runner.local_user_names())
    usernames = [name for name in item.usernames if name in available_users]
    draft = load_draft(key)
    unit_key = str(draft.execution_unit_key or "user").strip() or "user"
    members: dict[str, list[str]] = {}
    if unit_key == "user":
        entries = usernames
        defaults = item.default_usernames
    else:
        for name in usernames:
            metadata = load_user_metadata(name)
            value = str(metadata.attributes.get(unit_key, "")).strip() if metadata else ""
            if value:
                members.setdefault(value, []).append(name)
        entries = list(members)
        defaults = entries
    candidates = [i for i in item.task_ids if i in tasks]
    draft.reconcile(
        task_candidates=candidates,
        task_defaults=item.default_task_ids,
        entry_candidates=entries,
        entry_defaults=defaults,
        unit_key=unit_key,
        user_candidates=usernames,
        user_defaults=item.default_usernames,
    )
    if not item.workflows.recover_unattended:
        draft.unattended = False
    view = {"ok": True, "group_id": key, "groups": [{"id": g.id, "name": g.name} for g in groups.values()],
            "name": item.name, "unit_key": unit_key, "entry_candidates": entries, "draft": draft.to_dict(),
            "tasks": [{"id": i, "name": script_display_name(tasks[i])} for i in draft.tasks.order],
            "entries": [{"id": i, "name": i, "members": members.get(i, [i])}
                        for i in draft.entry_selection(unit_key).order],
            "workflows": item.workflows.to_dict(), "can_unattended": bool(item.workflows.recover_unattended),
            "readonly": task_runner.is_running(),
            "unavailable_tasks": [i for i in item.task_ids if i not in tasks],
            "unavailable_users": len(item.usernames) - len(usernames)}
    from pathlib import Path

    from ...core.config.resolver import get_root_resolver
    from ...workflows.metadata import metadata_for_script_config
    labels = {}
    for phase, name in item.workflows.to_dict().items():
        path = get_root_resolver().resolve_read(f"workflows/{name}") if name else None
        meta, _ = metadata_for_script_config(path) if path else ({}, "")
        labels[phase] = meta.get("name") or (Path(name).stem if name else "")
    view["workflow_names"] = labels
    from ..batch.config import lifecycle_parameter_definitions
    from ..task_params import merge_task_params, parameters_for_values
    lifecycle: dict[str, dict] = {}
    for phase, definitions in lifecycle_parameter_definitions(
            item.workflows).items():
        if not definitions:
            continue
        params, _ = merge_task_params(
            definitions, draft.workflow_params.get(phase, {}), None)
        lifecycle[phase] = {
            "definitions": parameters_for_values(definitions, params),
            "values": params,
        }
    view["lifecycle"] = lifecycle
    if unit_key == "user" and draft.profile_sort_key:
        from ...core.profile.schema import get_profile_config
        try:
            definition = get_profile_config().get_key(draft.profile_sort_key)
        except (OSError, ValueError) as exc:
            logger.warning(f"批量指定排序的资料定义不可用：{exc}")
            definition = None
        view["profile_sort"] = {"enabled": definition is not None, "label": definition.label if definition else "指定排序数据项不可用"}
    view["definition_token"] = _definition_token(item)
    view["draft"]["definition_token"] = view["definition_token"]
    return item, draft, tasks, usernames, view


def _validate_workflow_params(item, draft: BatchRunDraft) -> None:
    """按当前工作流定义校验并裁剪本次参数，丢弃已不再声明的键。"""
    from ..batch.config import lifecycle_parameter_definitions
    from ..task_params import merge_task_params, parameters_for_values
    from .task_settings import validate_parameter_value
    phase_names = {
        "batch_setup": "批次准备",
        "select_user": "用户选择",
        "prepare_item": "条目准备",
        "finish_item": "条目收尾",
        "batch_teardown": "批次收尾",
        "recover_unattended": "异常恢复",
    }
    cleaned: dict[str, dict] = {}
    for phase, definitions in lifecycle_parameter_definitions(
            item.workflows).items():
        source = draft.workflow_params.get(phase, {})
        if not definitions or not isinstance(source, dict) or not source:
            continue
        params, _ = merge_task_params(definitions, source, None)
        visible = {
            definition["name"]
            for definition in parameters_for_values(definitions, params)
        }
        kept: dict = {}
        for definition in definitions:
            key = definition["name"]
            if key not in source:
                continue
            try:
                kept[key] = validate_parameter_value(definition, params.get(key))
            except (ValueError, TypeError):
                if key in visible:
                    raise ValueError(
                        f"{phase_names.get(phase, phase)} · "
                        f"{definition.get('label', key)}：参数不符合当前定义"
                    ) from None
        if kept:
            cleaned[phase] = kept
    draft.workflow_params = cleaned


def view(group_id: str = "") -> str:
    with task_runner.CONTROL_LOCK:
        try:
            return _json(_state(group_id)[-1])
        except Exception as exc:
            return _json({"ok": False, "message": str(exc), "groups": []})


def save(group_id: str, payload: str, reset: bool = False) -> str:
    with task_runner.CONTROL_LOCK:
        try:
            if task_runner.is_running():
                raise ValueError("结束执行后可修改批量选择")
            item, draft, tasks, users, current = _state(group_id)
            if reset:
                draft = BatchRunDraft()
            else:
                values = json.loads(payload)
                if values.get("definition_token") != current["definition_token"]:
                    raise ValueError("配置组已变更，请重新加载后编辑")
                draft = BatchRunDraft.from_dict(values)
                if draft.unattended and not item.workflows.recover_unattended:
                    raise ValueError("配置组未设置异常恢复工作流，不能开启无人值守")
            unit_key = str(draft.execution_unit_key or "user").strip() or "user"
            entry_candidates = current["entry_candidates"]
            if unit_key != current.get("unit_key"):
                if unit_key == "user":
                    entry_candidates = users
                else:
                    from ...core.users.document import load_user_metadata

                    vals: dict[str, None] = {}
                    for uname in users:
                        meta = load_user_metadata(uname)
                        val = str(meta.attributes.get(unit_key, "")).strip() if meta else ""
                        if val:
                            vals[val] = None
                    entry_candidates = list(vals)
            draft.reconcile(
                task_candidates=[i for i in item.task_ids if i in tasks],
                task_defaults=item.default_task_ids,
                entry_candidates=entry_candidates,
                entry_defaults=(item.default_usernames if unit_key == "user" else entry_candidates),
                unit_key=unit_key,
                user_candidates=users,
                user_defaults=item.default_usernames,
            )
            _validate_workflow_params(item, draft)
            save_draft(item.id, draft)
            set_active_group_id(item.id)
            return view(item.id)
        except Exception as exc:
            return _json({"ok": False, "message": str(exc)})


def _plan(group_id: str):
    from ... import constants
    from ...workflows.discovery import script_display_name
    from .task_settings import validate_for_run
    item, draft, catalog, users, current = _state(group_id)
    unit_key = str(draft.execution_unit_key or "user").strip() or "user"
    entries = draft.entry_selection(unit_key).execution_order()
    selected = draft.tasks.execution_order()
    if not entries or not selected:
        raise ValueError("请至少选择一个任务和一个执行单元")
    unit_wf_err = validate_unit_workflows(
        unit_key, item.workflows, group_name=item.name,
    )
    if unit_wf_err:
        raise ValueError(unit_wf_err)
    from ...core.config.resolver import get_root_resolver
    for phase, name in item.workflows.to_dict().items():
        if name and get_root_resolver().resolve_read(f"workflows/{name}") is None:
            raise ValueError(f"生命周期工作流不存在：{phase}")
    scripts = [BatchScript(id=i, name=script_display_name(catalog[i]), wf_file=catalog[i].get("wf_file", ""),
                           class_name=catalog[i].get("class", ""), scope=catalog[i].get("scope", "daily"),
                           parameters=catalog[i].get("parameters"), env=catalog[i].get("env"),
                           batch_check=catalog[i].get("batch_check", ""),
                           unit_profile_keys=tuple(
                               str(key) for key in (
                                   catalog[i].get("batch_unit_profile_keys") or []))) for i in selected]
    candidates = entries if unit_key == "user" else draft.users.execution_order()
    for username in candidates:
        for i in selected:
            validate_for_run(catalog[i], username, None)
    from ..batch.exclusions import collect_exclusions
    # 「用户声明跳过」在准备阶段读一次并冻结；手机端与桌面端共用同一份声明。
    excluded = collect_exclusions(candidates, selected, constants.USERS_DIR)
    spec = BatchRunSpec.build(item, draft, entries=entries, scripts=scripts,
                              candidate_usernames=candidates, excluded=excluded)
    ctx = BatchContext(capture=None, ocr=None, input_ctrl=None, layout=None, run_env="android",
                       target_id="ondevice", target_kind="android", target_label="手机独立执行",
                       history_source="ondevice")
    worker = BatchScheduler(spec, ctx, SessionManager(constants.USERS_DIR), task_runner.get_task_state().should_stop)
    from .offline import configuration_status
    environment = configuration_status()
    fingerprint = {"environment": {key: environment.get(key) for key in ("ready", "source", "layout", "synced_at")}, "definition": item.to_dict(), "draft": draft.to_dict(),
                   "spec": asdict(spec), "users": worker._user_attributes,
                   "plans": [asdict(p) for p in (*worker._task_plan.values(), *worker._member_task_plan.values())],
                   "params": worker._workflow_configs, "dedicated": list(worker._dedicated_configs.items()), "lifecycle": worker._lifecycle_params}
    token = hashlib.sha256(json.dumps(fingerprint, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()
    return worker, token, current


def prepare(group_id: str) -> str:
    with task_runner.CONTROL_LOCK:
        try:
            if task_runner.is_running():
                raise ValueError("已有执行正在运行，请先结束")
            worker, token, current = _plan(group_id)
            set_active_group_id(worker._spec.group_id)
            return _json({"ok": True, "token": token, "group_id": worker._spec.group_id,
                          "name": worker._spec.name, "entries": len(worker._spec.entries),
                          "tasks": len(worker._spec.scripts), "rounds": worker._spec.rounds,
                          "message": "已准备，回到游戏后从悬浮窗启动"})
        except Exception as exc:
            return _json({"ok": False, "message": str(exc)})


def start(group_id: str, token: str) -> str:
    with task_runner.CONTROL_LOCK:
        try:
            if task_runner.is_running():
                raise ValueError("已有执行正在运行，请先结束")
            worker, fresh, _ = _plan(group_id)
            if not token or fresh != token:
                raise ValueError("配置或参数已变化，请重新准备批量执行")
            from . import a11y
            if not a11y.is_ready():
                raise ValueError("请先开启无障碍服务")
            _recover_interrupted()
            state = task_runner.get_task_state()
            state.begin("batch:" + group_id, worker._spec.name)
            state.set_batch({"group_id": group_id, "rows": [], "total": len(worker._spec.entries) * len(worker._spec.scripts) * worker._spec.rounds})
            thread = threading.Thread(target=_run, args=(worker,), name="lvjiang-batch", daemon=True)
            state.bind_thread(thread)
            thread.start()
            return _json({"ok": True, "message": "批量执行已启动"})
        except Exception as exc:
            return _json({"ok": False, "message": str(exc)})


def _run(worker):
    sink = None
    state = task_runner.get_task_state()
    try:
        engine = task_runner.acquire_engine()
        task_runner.reset_engine_state(engine)
        bind_engine_to_batch_context(engine, worker._ctx)
        sink = attach_thread_log_sink(state, forward_android_app_message=True)
        rows = {}
        for number in range(1, worker._spec.rounds + 1):
            for index, entry in enumerate(worker._spec.entries):
                label = entry if worker._spec.rounds == 1 else f"第 {number} 轮 · {entry}"
                for script in worker._scripts:
                    # 初始一律「未执行」：还没轮到的格子不该显示成"待执行"，
                    # 后者只表示调度器正在为这一条做条目准备。
                    rows[(index, number, script.id)] = {"entry": label, "task_id": script.id, "task_name": script.name, "status": ST_NOT_RUN}
        state.set_batch({"rows": list(rows.values()),
                         "rounds": worker._spec.rounds, "processed": 0})
        def progress(round_number, index, label, task_id, status):
            # 轮次由调度器显式给出，不再从标签文本里反解。
            key = (index, round_number, task_id)
            previous = rows.get(key, {})
            rows[key] = {
                "entry": previous.get("entry") or label,
                "task_id": task_id,
                "task_name": previous.get("task_name") or next(
                    (s.name for s in worker._scripts if s.id == task_id), task_id),
                "status": status,
            }
            state.set_batch({"rows": list(rows.values()), "current_entry": label,
                             "current_task": rows[key]["task_name"], "round": round_number, "rounds": worker._spec.rounds, "processed": sum(r["status"] in {ST_SUCCESS, ST_FAILED, ST_SKIPPED} for r in rows.values())})
            state.set_message(f"{label} · {rows[key]['task_name']} · {status}")
        worker.progress.connect(progress)
        def log(message):
            state.log(message)
            state.set_message(message)
        worker.log.connect(log)
        worker.finished_all.connect(lambda result: state.finish(
            task_runner.STATE_STOPPED if state.should_stop() or result.get("stopped") else task_runner.STATE_FAILED if result.get("error") or any(
                r["status"] == "失败" for r in rows.values()) or any(e.get("prepare") == "失败" or e.get("finish") == "失败" for e in result.get("entries", {}).values()) or any(v == "failed" for v in result.get("lifecycle", {}).values()) else task_runner.STATE_DONE,
            result.get("error") or "批量执行已结束", result))
        state.set_progress_provider(
            lambda now_monotonic=None, paused=None, w=worker:
            w.current_task_progress(now_monotonic=now_monotonic, paused=paused)[4]
        )
        worker.run()
    except Exception as exc:
        log_failure("手机批量执行失败", exc)
        state.finish(task_runner.STATE_STOPPED if state.should_stop() else task_runner.STATE_FAILED, str(exc))
    finally:
        state.set_progress_provider(None)
        if sink is not None:
            logger.remove(sink)
        task_runner.get_pause_gate().set()


def recover_interrupted_history() -> None:
    """收口上次进程异常中断遗留在历史库中的 ``running`` 批量/任务记录。"""
    from datetime import datetime
    repo = get_task_history_repository()
    if repo is None:
        return
    for record in repo.list_batch_runs(target_kind="android", status="running"):
        if record.target_id != "ondevice":
            continue
        repo.finish_batch_run(record.batch_run_id, status="failed", finished_at=datetime.now().isoformat(),
                              duration_ms=record.duration_ms, error_message="上次批量未正常结束，结果待核对")
    for task_record in repo.list_task_runs(source="ondevice", status="running"):
        repo.finish_task_run(task_record.task_run_id, status="failed", finished_at=datetime.now().isoformat(),
                             duration_ms=task_record.duration_ms, error_message="上次批量任务中断，结果待核对")


_recover_interrupted = recover_interrupted_history

def history(run_id: str = "") -> str:
    with task_runner.CONTROL_LOCK:
        try:
            if not task_runner.is_running():
                _recover_interrupted()
            repo = get_task_history_repository()
            if repo is None:
                return _json({"ok": False, "message": "任务历史插件未启用"})
            records = [r for r in repo.list_batch_runs(target_kind="android", limit=100) if r.target_id == "ondevice"]
            if not run_id:
                return _json({"ok": True, "records": [asdict(r) for r in records]})
            record = next((r for r in records if r.batch_run_id == run_id), None)
            if record is None:
                raise ValueError("批次记录不可用，请刷新")
            path = resolve_history_path(record.report_path)
            return _json({"ok": True, "record": asdict(record),
                          "tasks": [asdict(r) for r in repo.list_task_runs(batch_run_id=run_id)],
                          "report": path.read_text(encoding="utf-8")[:32000] if path and path.is_file() else ""})
        except Exception as exc:
            return _json({"ok": False, "message": str(exc)})


def editor(group_id: str = "") -> str:
    """配置定义编辑器；读取与切换编辑对象均不修改活动选择。"""
    with task_runner.CONTROL_LOCK:
        try:
            from ...core.config.resolver import get_root_resolver
            from ...core.profile.schema import get_profile_config
            from ...core.users.document import load_user_metadata
            from ...workflows.discovery import discover_scripts, script_display_name
            from ...workflows.file_tree import list_workflow_files
            from ...workflows.metadata import metadata_for_script_config
            from ..batch.config import BatchConfigItem
            from .plugins import ensure_loaded
            ensure_loaded()
            groups = _groups()
            item = groups.get(group_id) if group_id else None
            if group_id and item is None:
                raise ValueError("配置组已删除，请重新加载")
            definition = item.to_dict() if item else BatchConfigItem(name="").to_dict()
            tasks = {i["id"]: i for i in discover_scripts() if i.get("batchable")}
            names = task_runner.local_user_names()
            fields = {"user": "用户名"}
            attributes = {}
            for name in names:
                user = load_user_metadata(name)
                attributes[name] = user.attributes if user else {}
                for key, value in attributes[name].items():
                    if value:
                        fields.setdefault(key, key)
            workflows = []
            for file in list_workflow_files():
                path = get_root_resolver().resolve_read(f"workflows/{file.rel_path}")
                if path is None:
                    continue
                meta, _ = metadata_for_script_config(path)
                workflows.append({"id": file.rel_path, "name": meta.get("name") or path.stem})
            try:
                profile_keys = [{"id": key.key, "name": key.label} for key in get_profile_config().get_all_keys()]
            except (OSError, ValueError) as exc:
                logger.warning(f"批量指定排序的资料定义不可用：{exc}")
                profile_keys = []
            return _json({"ok": True, "groups": [{"id": g.id, "name": g.name} for g in groups.values()],
                          "definition": definition, "token": _definition_token(item) if item else "",
                          "tasks": [{"id": i, "name": script_display_name(task)} for i, task in tasks.items()],
                          "users": [{"id": name, "name": name, "attributes": attributes[name]} for name in names],
                          "profile_keys": profile_keys,
                          "unit_keys": [{"id": key, "name": label} for key, label in fields.items()],
                          "workflows": workflows, "readonly": task_runner.is_running()})
        except Exception as exc:
            return _json({"ok": False, "message": str(exc)})


def _definition_token(item) -> str:
    return hashlib.sha256(_json(item.to_dict()).encode("utf-8")).hexdigest()


def lifecycle_preview(workflows: str, values: str) -> str:
    with task_runner.CONTROL_LOCK:
        try:
            from ..batch.config import BatchWorkflows, lifecycle_parameter_definitions
            from ..task_params import merge_task_params, parameters_for_values
            from .task_settings import validate_parameter_value
            wf = BatchWorkflows.from_dict(json.loads(workflows))
            source = json.loads(values)
            result = {}
            for phase, definitions in lifecycle_parameter_definitions(wf).items():
                params, _ = merge_task_params(definitions, source.get(phase, {}), None)
                for definition in definitions:
                    key = definition["name"]
                    if key in params:
                        try:
                            params[key] = validate_parameter_value(definition, params[key])
                        except (ValueError, TypeError):
                            pass  # 草稿尚未填写完；保存时严格校验。
                result[phase] = {"definitions": parameters_for_values(definitions, params), "values": params}
            return _json({"ok": True, "phases": result})
        except Exception as exc:
            return _json({"ok": False, "message": str(exc)})


def save_definition(group_id: str, token: str, payload: str) -> str:
    with task_runner.CONTROL_LOCK:
        try:
            from ..batch.config import (
                BatchConfigItem,
                mutate_batch_config,
            )
            if task_runner.is_running():
                raise ValueError("结束执行后可修改配置组")
            current = _groups().get(group_id) if group_id else None
            if group_id and (current is None or _definition_token(current) != token):
                raise ValueError("配置组已变化，请重新加载后编辑")
            data = json.loads(payload)
            name = str(data.get("name", "")).strip()
            if not name:
                raise ValueError("请输入配置组名称")
            item = BatchConfigItem.from_dict(name, data)
            if group_id:
                item.id = group_id
            else:
                item.id = uuid4().hex
            catalog = json.loads(editor(group_id))
            tasks = {x["id"] for x in catalog.get("tasks", [])} | set(current.task_ids if current else [])
            users = {x["id"] for x in catalog.get("users", [])} | set(current.usernames if current else [])
            if set(item.task_ids) - tasks or set(item.usernames) - users:
                raise ValueError("任务或用户已变化，请重新加载")
            paths = {x["id"] for x in catalog.get("workflows", [])}
            if any(path and path not in paths for path in item.workflows.to_dict().values()):
                raise ValueError("生命周期工作流不可用，请重新选择")
            def merge(config):
                live = config.get(group_id) if group_id else None
                if group_id and (live is None or _definition_token(live) != token):
                    raise ValueError("配置组已变化，请重新加载后编辑")
                if any(g.name == name and g.id != item.id for g in config.configs.values()):
                    raise ValueError("配置组名称已存在")
                config.configs[item.id] = item
            mutate_batch_config(merge)
            # 保存定义不重建本次草稿，不改变活动组。
            return _json({"ok": True, "group_id": item.id, "message": "配置组已保存"})
        except Exception as exc:
            return _json({"ok": False, "message": str(exc)})


def delete_definition(group_id: str, token: str) -> str:
    with task_runner.CONTROL_LOCK:
        try:
            from ..batch.config import mutate_batch_config
            from ..batch.run import forget_draft
            if task_runner.is_running():
                raise ValueError("结束执行后可删除配置组")
            def remove(config):
                item = config.get(group_id)
                if item is None or _definition_token(item) != token:
                    raise ValueError("配置组已变化，请重新加载")
                del config.configs[group_id]
            updated = mutate_batch_config(remove)
            forget_draft(group_id, updated.first_id())
            return _json({"ok": True, "message": "配置组已删除"})
        except Exception as exc:
            return _json({"ok": False, "message": str(exc)})


def sort_users(group_id: str) -> str:
    with task_runner.CONTROL_LOCK:
        try:
            from ..batch.run import profile_user_order
            if task_runner.is_running():
                raise ValueError("结束执行后可调整顺序")
            item, draft, _, _, _ = _state(group_id)
            if draft.execution_unit_key != "user" or not draft.profile_sort_key:
                raise ValueError("当前配置组没有设置用户指定排序")
            draft.users.order, missing = profile_user_order(draft.users.order, draft.profile_sort_key, draft.profile_sort_direction)
            save_draft(item.id, draft)
            set_active_group_id(item.id)
            return _json({"ok": True, "message": "已调整本次用户顺序" + (f"，{missing} 个缺失值放在末尾" if missing else "")})
        except Exception as exc:
            return _json({"ok": False, "message": str(exc)})
