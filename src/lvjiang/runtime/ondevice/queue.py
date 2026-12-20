"""手机端动态执行组队列执行器与持久化账单。

接收 PC 投递的 ``DeviceQueuePlan``（多组 ``BatchRunSpec``），持久化到
``config/session/device_queue.json``，复用主仓 ``BatchScheduler`` 顺序执行
（原生保留非用户属性单元聚合、``select_user``、``batch_check`` 与无人值守恢复），
并实时落盘单元级结果供 PC 轮询或重启重连后对账回填。
"""
from __future__ import annotations

import copy
import json
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from loguru import logger

from ... import constants
from ...core.config.users import SessionManager
from ...core.fs_util import atomic_write_text
from ...core.json_files import formatted_json
from ...errors import log_failure
from ..batch.config import BatchWorkflows, validate_unit_workflows
from ..batch.exclusions import collect_exclusions
from ..batch.models import (
    ST_CHANNEL_FAULT,
    ST_FAILED,
    ST_NOT_RUN,
    ST_RUNNING,
    ST_SKIPPED,
    ST_STOPPED,
    ST_SUCCESS,
    BatchContext,
    BatchRunSpec,
    BatchScript,
)
from ..batch.scheduler import BatchScheduler
from ..device_queue import (
    QUEUE_FINAL_STATES,
    UNIT_TERMINAL_STATES,
    DeviceQueuePackage,
    DeviceQueuePlan,
    unit_slot_key,
)
from . import batch as ondevice_batch
from . import task_runner

_QUEUE_LOCK = threading.RLock()
_SKIP_TASK_EVENT = threading.Event()
_STOP_MODE = ""  # "", "stop", "cancel_all"
_ACTIVE_QUEUE_ID = ""
_LEDGER_CACHE: dict[str, Any] | None = None
_PLAN_CACHE: dict[str, Any] | None = None

_STATUS_TO_UNIT_STATE = {
    ST_RUNNING: "running",
    ST_SUCCESS: "completed",
    ST_FAILED: "failed",
    ST_SKIPPED: "skipped",
    ST_STOPPED: "stopped",
    ST_CHANNEL_FAULT: "failed",
}


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _json(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _queue_file() -> Path:
    return constants.SESSION_CONFIG_DIR / "device_queue.json"


def _plan_file() -> Path:
    return constants.SESSION_CONFIG_DIR / "device_queue_plan.json"


def _read_json_disk(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else None
    except (OSError, ValueError) as exc:
        logger.warning(f"[ondevice.queue] 读取 {path.name} 失败: {exc}")
        return None


def _write_plan_locked(plan: DeviceQueuePlan) -> None:
    global _PLAN_CACHE
    payload = plan.to_dict()
    _PLAN_CACHE = payload
    path = _plan_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        path,
        formatted_json(payload, default=str),
        prefix=".device_queue_plan_",
    )


def _load_plan_locked(queue_id: str) -> DeviceQueuePlan:
    global _PLAN_CACHE
    raw = _PLAN_CACHE
    if raw is None or str(raw.get("queue_id") or "") != queue_id:
        raw = _read_json_disk(_plan_file())
        _PLAN_CACHE = raw
    if raw is None or str(raw.get("queue_id") or "") != queue_id:
        raise ValueError("设备队列计划文件缺失或不匹配，请重新推送")
    return DeviceQueuePlan.from_dict(raw)


def _write_ledger_locked(ledger: dict[str, Any], *, bump_seq: bool = True) -> None:
    global _LEDGER_CACHE
    if bump_seq:
        ledger["seq"] = int(ledger.get("seq") or 0) + 1
    ledger["updated_at"] = _now_iso()
    _LEDGER_CACHE = ledger
    path = _queue_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        path,
        formatted_json(ledger, default=str),
        prefix=".device_queue_",
    )


def _load_ledger_locked() -> dict[str, Any] | None:
    global _LEDGER_CACHE
    if _LEDGER_CACHE is not None:
        return _LEDGER_CACHE
    disk = _read_json_disk(_queue_file())
    if disk is not None:
        _LEDGER_CACHE = disk
    return disk


def reset_queue_state() -> None:
    """清空内存缓存与控制标记（测试隔离用）。"""
    global _STOP_MODE, _ACTIVE_QUEUE_ID, _LEDGER_CACHE, _PLAN_CACHE
    with _QUEUE_LOCK:
        _SKIP_TASK_EVENT.clear()
        _STOP_MODE = ""
        _ACTIVE_QUEUE_ID = ""
        _LEDGER_CACHE = None
        _PLAN_CACHE = None


def _validate_package(
    pkg: DeviceQueuePackage,
    catalog: dict[str, dict[str, Any]],
    available_users: set[str],
) -> None:
    from ...core.config.resolver import get_root_resolver
    from .task_settings import validate_for_run

    missing_scripts = [sid for sid in pkg.script_ids if sid not in catalog]
    if missing_scripts:
        raise ValueError(
            f"任务组「{pkg.name}」包含手机端不可批量执行的任务：{', '.join(missing_scripts)}"
        )
    wf = BatchWorkflows.from_dict(pkg.workflows)
    unit_err = validate_unit_workflows(pkg.execution_unit_key, wf, group_name=pkg.name)
    if unit_err:
        raise ValueError(unit_err)
    resolver = get_root_resolver()
    for phase, name in wf.to_dict().items():
        if name and resolver.resolve_read(f"workflows/{name}") is None:
            raise ValueError(f"任务组「{pkg.name}」缺少生命周期工作流：{phase} ({name})")
    if pkg.execution_unit_key == "user":
        missing_users = [u for u in pkg.entries if u not in available_users]
        if missing_users:
            raise ValueError(
                f"任务组「{pkg.name}」包含手机未同步的用户：{', '.join(missing_users)}"
            )
        candidates = list(pkg.entries)
    else:
        raw_candidates = pkg.candidate_usernames or tuple(sorted(available_users))
        candidates = [u for u in raw_candidates if u in available_users]
        if not candidates:
            raise ValueError(f"任务组「{pkg.name}」没有可用的手机候选用户")
    for username in candidates:
        entry_value = ""
        if pkg.execution_unit_key != "user":
            from ...core.users.document import load_user_metadata

            meta = load_user_metadata(username, constants.USERS_DIR)
            entry_value = (
                str(meta.attributes.get(pkg.execution_unit_key, "")).strip()
                if meta is not None
                else ""
            )
        for sid in pkg.script_ids:
            merged_override: dict[str, Any] = {}
            star = pkg.param_overrides.get("*", {}).get(sid)
            if isinstance(star, dict):
                merged_override.update(star)
            if entry_value:
                entry_ov = pkg.param_overrides.get(entry_value, {}).get(sid)
                if isinstance(entry_ov, dict):
                    merged_override.update(entry_ov)
            user_ov = pkg.param_overrides.get(username, {}).get(sid)
            if isinstance(user_ov, dict):
                merged_override.update(user_ov)
            validate_for_run(catalog[sid], username, merged_override or None)

def _build_initial_ledger(plan: DeviceQueuePlan) -> dict[str, Any]:
    pkg_records: list[dict[str, Any]] = []
    for pkg in plan.packages:
        units: dict[str, dict[str, Any]] = {}
        for r_idx in range(pkg.rounds):
            for e_idx, entry in enumerate(pkg.entries):
                for sid in pkg.script_ids:
                    slot = unit_slot_key(r_idx, e_idx, sid)
                    units[slot] = {
                        "round_index": r_idx,
                        "entry_index": e_idx,
                        "entry": entry,
                        "task_id": sid,
                        "unit_id": pkg.unit_ids.get(slot, ""),
                        "username": entry if pkg.execution_unit_key == "user" else "",
                        "status": "pending",
                        "reason": "",
                        "started_at": "",
                        "finished_at": "",
                    }
        pkg_records.append(
            {
                "package_id": pkg.package_id,
                "name": pkg.name,
                "state": "pending",
                "started_at": "",
                "finished_at": "",
                "error": "",
                "units": units,
            }
        )
    return {
        "schema_version": plan.schema_version,
        "queue_id": plan.queue_id,
        "name": plan.name or f"设备队列 ({len(plan.packages)} 组)",
        "state": "queued",
        "seq": 0,
        "created_at": plan.created_at or _now_iso(),
        "started_at": "",
        "finished_at": "",
        "current_package_index": -1,
        "current_package_id": "",
        "current_package_name": "",
        "current_entry": "",
        "current_task": "",
        "message": "已接收设备执行队列",
        "packages": pkg_records,
    }


def _build_spec_for_package(
    pkg: DeviceQueuePackage,
    catalog: dict[str, dict[str, Any]],
    available_users: set[str],
) -> BatchRunSpec:
    from ...workflows.discovery import script_display_name

    scripts = tuple(
        BatchScript(
            id=sid,
            name=script_display_name(catalog[sid]),
            wf_file=catalog[sid].get("wf_file", ""),
            class_name=catalog[sid].get("class", ""),
            scope=catalog[sid].get("scope", "daily"),
            parameters=catalog[sid].get("parameters"),
            env=catalog[sid].get("env"),
            batch_check=catalog[sid].get("batch_check", ""),
            unit_profile_keys=tuple(
                str(k) for k in (catalog[sid].get("batch_unit_profile_keys") or [])
            ),
        )
        for sid in pkg.script_ids
    )
    if pkg.execution_unit_key == "user":
        candidates = pkg.entries
    else:
        raw_candidates = pkg.candidate_usernames or tuple(sorted(available_users))
        candidates = tuple(u for u in raw_candidates if u in available_users)

    disk_excluded = collect_exclusions(candidates, pkg.script_ids, constants.USERS_DIR)
    merged_excluded: dict[str, set[str]] = {
        u: set(tasks) for u, tasks in disk_excluded.items()
    }
    for u, tasks in pkg.excluded.items():
        merged_excluded.setdefault(u, set()).update(tasks)
    excluded = {
        u: tuple(sorted(tasks)) for u, tasks in merged_excluded.items() if tasks
    }

    wf = BatchWorkflows.from_dict(pkg.workflows)
    unattended = bool(pkg.unattended and wf.recover_unattended)
    return BatchRunSpec(
        group_id=pkg.package_id,
        name=pkg.name,
        entries=pkg.entries,
        candidate_usernames=candidates,
        scripts=scripts,
        execution_unit_key=pkg.execution_unit_key,
        rounds=pkg.rounds,
        workflows=wf,
        workflow_params=copy.deepcopy(pkg.workflow_params),
        skip_lifecycle_for_single_item=pkg.skip_lifecycle_for_single_item,
        switch_mode=pkg.switch_mode,
        unattended=unattended,
        excluded=excluded,
        param_overrides=copy.deepcopy(pkg.param_overrides),
    )


def push(plan_json: str) -> str:
    """接收并校验 PC 投递的动态执行组队列，持久化到磁盘。"""
    with task_runner.CONTROL_LOCK, _QUEUE_LOCK:
        try:
            if task_runner.is_running():
                raise ValueError("手机正在执行任务，请先停止后再推送新队列")
            raw = json.loads(plan_json) if isinstance(plan_json, str) else plan_json
            plan = DeviceQueuePlan.from_dict(raw)
            catalog = ondevice_batch.android_batch_catalog()
            available_users = set(task_runner.local_user_names())
            for pkg in plan.packages:
                _validate_package(pkg, catalog, available_users)
            _write_plan_locked(plan)
            ledger = _build_initial_ledger(plan)
            _write_ledger_locked(ledger, bump_seq=True)
            total_units = sum(len(p["units"]) for p in ledger["packages"])
            return _json(
                {
                    "ok": True,
                    "queue_id": plan.queue_id,
                    "packages": len(plan.packages),
                    "total_units": total_units,
                    "seq": ledger["seq"],
                    "message": f"已接收 {len(plan.packages)} 组任务（共 {total_units} 个单元）",
                }
            )
        except Exception as exc:  # noqa: BLE001
            return _json({"ok": False, "message": str(exc)})


def start(queue_id: str = "") -> str:
    """启动或继续执行手机端已推送的动态执行组队列。"""
    global _STOP_MODE, _ACTIVE_QUEUE_ID
    with task_runner.CONTROL_LOCK, _QUEUE_LOCK:
        try:
            if task_runner.is_running():
                raise ValueError("已有执行正在运行，请先结束")
            ledger = _load_ledger_locked()
            if ledger is None:
                raise ValueError("当前没有已推送的设备执行队列")
            stored_id = str(ledger.get("queue_id") or "")
            if queue_id and queue_id != stored_id:
                raise ValueError(f"设备队列不匹配（期望 {queue_id}，实际 {stored_id}）")
            pending_indices = [
                idx
                for idx, p in enumerate(ledger.get("packages") or [])
                if p.get("state") == "pending"
            ]
            if not pending_indices:
                raise ValueError("当前设备队列没有待执行的任务组")

            from . import a11y

            if not a11y.is_ready():
                raise ValueError("请先开启无障碍服务")

            plan = _load_plan_locked(stored_id)
            catalog = ondevice_batch.android_batch_catalog()
            available_users = set(task_runner.local_user_names())
            for idx in pending_indices:
                _validate_package(plan.packages[idx], catalog, available_users)

            ondevice_batch.recover_interrupted_history()
            _SKIP_TASK_EVENT.clear()
            _STOP_MODE = ""
            _ACTIVE_QUEUE_ID = plan.queue_id
            ledger["state"] = "running"
            if not ledger.get("started_at"):
                ledger["started_at"] = _now_iso()
            ledger["finished_at"] = ""
            ledger["message"] = "设备队列启动中"
            _write_ledger_locked(ledger, bump_seq=True)

            total_units = sum(
                len(p.get("units") or {}) for p in ledger.get("packages") or []
            )
            first_user = next(
                (
                    str(u).strip()
                    for idx in pending_indices
                    for u in plan.packages[idx].candidate_usernames
                    if str(u).strip()
                ),
                "",
            )
            state = task_runner.get_task_state()
            state.begin(f"queue:{plan.queue_id}", ledger["name"], first_user)
            state.set_batch(
                {
                    "queue_id": plan.queue_id,
                    "rows": [],
                    "total": total_units,
                    "processed": 0,
                }
            )
            thread = threading.Thread(
                target=_run_queue,
                args=(plan, pending_indices),
                name="lvjiang-device-queue",
                daemon=True,
            )
            state.bind_thread(thread)
            thread.start()
            return _json(
                {
                    "ok": True,
                    "queue_id": plan.queue_id,
                    "pending_packages": len(pending_indices),
                    "message": "设备执行队列已启动",
                }
            )
        except Exception as exc:  # noqa: BLE001
            return _json({"ok": False, "message": str(exc)})


def _run_queue(plan: DeviceQueuePlan, pending_indices: list[int]) -> None:
    global _ACTIVE_QUEUE_ID, _STOP_MODE
    sink = None
    state = task_runner.get_task_state()
    try:
        engine = task_runner.acquire_engine()
        catalog = ondevice_batch.android_batch_catalog()
        available_users = set(task_runner.local_user_names())
        sink = ondevice_batch.attach_thread_log_sink(state)

        # 汇总展示行，供悬浮窗复用 batch 进度视图
        display_rows: dict[tuple[str, int, int, str], dict[str, Any]] = {}
        for pkg in plan.packages:
            for r_num in range(1, pkg.rounds + 1):
                for e_idx, entry in enumerate(pkg.entries):
                    label = (
                        f"{pkg.name} · {entry}"
                        if pkg.rounds == 1
                        else f"{pkg.name} · 第{r_num}轮 · {entry}"
                    )
                    for sid in pkg.script_ids:
                        task_name = catalog.get(sid, {}).get("name") or sid
                        display_rows[(pkg.package_id, r_num, e_idx, sid)] = {
                            "entry": label,
                            "task_id": sid,
                            "task_name": task_name,
                            "status": ST_NOT_RUN,
                        }

        for pkg_idx in pending_indices:
            with _QUEUE_LOCK:
                stop_mode = _STOP_MODE
            if stop_mode == "cancel_all":
                _cancel_remaining_locked(plan.queue_id)
                state.finish(task_runner.STATE_STOPPED, "已全部停止并撤销剩余队列")
                return
            if stop_mode == "stop" or state.should_stop():
                _mark_queue_stopped_locked(plan.queue_id)
                state.finish(task_runner.STATE_STOPPED, "已停止当前任务（剩余队列已保留）")
                return

            pkg = plan.packages[pkg_idx]
            _SKIP_TASK_EVENT.clear()
            task_runner.reset_engine_state(engine)

            with _QUEUE_LOCK:
                ledger = _load_ledger_locked()
                if ledger is not None and ledger.get("queue_id") == plan.queue_id:
                    pkg_rec = ledger["packages"][pkg_idx]
                    pkg_rec["state"] = "running"
                    pkg_rec["started_at"] = _now_iso()
                    ledger["current_package_index"] = pkg_idx
                    ledger["current_package_id"] = pkg.package_id
                    ledger["current_package_name"] = pkg.name
                    ledger["message"] = f"正在执行：{pkg.name}"
                    _write_ledger_locked(ledger, bump_seq=True)

            spec = _build_spec_for_package(pkg, catalog, available_users)
            ctx = BatchContext(
                capture=None,
                ocr=None,
                input_ctrl=None,
                layout=None,
                run_env="android",
                target_id="ondevice",
                target_kind="android",
                target_label="手机设备队列",
                history_source="ondevice",
            )
            ondevice_batch.bind_engine_to_batch_context(engine, ctx)
            worker = BatchScheduler(
                spec,
                ctx,
                SessionManager(constants.USERS_DIR),
                state.should_stop,
                task_stop_check=lambda: state.should_stop() or _SKIP_TASK_EVENT.is_set(),
                task_stop_clear=_SKIP_TASK_EVENT.clear,
            )

            pkg_result_holder: dict[str, Any] = {}
            resolved_users_by_entry: dict[int, str] = {}

            def _on_selected_plan(
                run_idx: int,
                plan_map: dict[tuple[int, str], Any],
                _resolved: dict[int, str] = resolved_users_by_entry,
            ) -> None:
                for (_idx, _sid), planned in plan_map.items():
                    uname = str(getattr(planned, "username", "") or "")
                    if uname:
                        _resolved[run_idx] = uname

            def _on_progress(
                round_number: int,
                index: int,
                label: str,
                task_id: str,
                status_text: str,
                _pkg: DeviceQueuePackage = pkg,
                _pkg_idx: int = pkg_idx,
                _resolved: dict[int, str] = resolved_users_by_entry,
            ) -> None:
                row_key = (_pkg.package_id, round_number, index, task_id)
                if row_key in display_rows:
                    display_rows[row_key]["status"] = status_text
                processed = sum(
                    1
                    for r in display_rows.values()
                    if r["status"] in {ST_SUCCESS, ST_FAILED, ST_SKIPPED, ST_STOPPED}
                )
                task_name = display_rows.get(row_key, {}).get("task_name", task_id)
                state.set_batch(
                    {
                        "queue_id": plan.queue_id,
                        "rows": list(display_rows.values()),
                        "current_entry": f"{_pkg.name} · {label}",
                        "current_task": task_name,
                        "total": len(display_rows),
                        "processed": processed,
                    }
                )
                state.set_message(f"{_pkg.name} · {label} · {task_name} · {status_text}")

                slot = unit_slot_key(round_number - 1, index, task_id)
                now = _now_iso()
                with _QUEUE_LOCK:
                    if status_text == ST_STOPPED and not state.should_stop() and not _STOP_MODE:
                        mapped = "skipped"
                    else:
                        mapped = _STATUS_TO_UNIT_STATE.get(status_text, "")
                    if not mapped:
                        return
                    cur = _load_ledger_locked()
                    if cur is None or cur.get("queue_id") != plan.queue_id:
                        return
                    units = cur["packages"][_pkg_idx]["units"]
                    unit_rec = units.get(slot)
                    if unit_rec is not None:
                        unit_rec["status"] = mapped
                        if mapped == "skipped" and not unit_rec.get("reason"):
                            unit_rec["reason"] = "已跳过"
                        if mapped == "running" and not unit_rec.get("started_at"):
                            unit_rec["started_at"] = now
                        if mapped in UNIT_TERMINAL_STATES:
                            unit_rec["finished_at"] = now
                        resolved_user = _resolved.get(index, "")
                        if resolved_user:
                            unit_rec["username"] = resolved_user
                    cur["current_entry"] = label
                    cur["current_task"] = task_name
                    cur["message"] = f"{_pkg.name} · {label} · {task_name} · {status_text}"
                    _write_ledger_locked(cur, bump_seq=True)

            def _on_progress_detail(
                round_number: int,
                index: int,
                _label: str,
                task_id: str,
                _status_text: str,
                reason: str,
                _pkg_idx: int = pkg_idx,
            ) -> None:
                if not reason:
                    return
                slot = unit_slot_key(round_number - 1, index, task_id)
                with _QUEUE_LOCK:
                    cur = _load_ledger_locked()
                    if cur is None or cur.get("queue_id") != plan.queue_id:
                        return
                    unit_rec = cur["packages"][_pkg_idx]["units"].get(slot)
                    if unit_rec is not None:
                        unit_rec["reason"] = reason
                        _write_ledger_locked(cur, bump_seq=True)

            def _on_log(message: str) -> None:
                state.log(message)
                state.set_message(message)

            def _on_finished(
                result: dict[str, Any],
                _holder: dict[str, Any] = pkg_result_holder,
            ) -> None:
                _holder.update(result or {})

            worker.selected_task_plan.connect(_on_selected_plan)
            worker.progress.connect(_on_progress)
            worker.progress_detail = _SignalAdapter(_on_progress_detail)
            worker.log.connect(_on_log)
            worker.finished_all.connect(_on_finished)
            worker.run()

            channel_fault = str(pkg_result_holder.get("channel_fault") or "")
            with _QUEUE_LOCK:
                stop_mode = _STOP_MODE
                cur = _load_ledger_locked()
                if cur is not None and cur.get("queue_id") == plan.queue_id:
                    pkg_rec = cur["packages"][pkg_idx]
                    pkg_rec["finished_at"] = _now_iso()
                    err = channel_fault or str(pkg_result_holder.get("error") or "")
                    pkg_rec["error"] = err
                    unit_statuses = {
                        u.get("status") for u in (pkg_rec.get("units") or {}).values()
                    }
                    if stop_mode == "cancel_all":
                        pkg_rec["state"] = "cancelled"
                    elif stop_mode == "stop" or state.should_stop() or pkg_result_holder.get("stopped"):
                        pkg_rec["state"] = "stopped"
                    elif channel_fault or err or "failed" in unit_statuses:
                        pkg_rec["state"] = "failed"
                    else:
                        pkg_rec["state"] = "completed"
                    if channel_fault:
                        cur["state"] = "failed"
                        cur["finished_at"] = _now_iso()
                        cur["current_package_index"] = -1
                        cur["current_package_id"] = ""
                        cur["current_package_name"] = ""
                        cur["message"] = f"通道故障，队列已中止：{channel_fault}"
                    _write_ledger_locked(cur, bump_seq=True)

            if channel_fault:
                state.finish(task_runner.STATE_FAILED, f"通道故障，队列已中止：{channel_fault}")
                return
            if stop_mode == "cancel_all":
                _cancel_remaining_locked(plan.queue_id)
                state.finish(task_runner.STATE_STOPPED, "已全部停止并撤销剩余队列")
                return
            if stop_mode == "stop" or state.should_stop():
                _mark_queue_stopped_locked(plan.queue_id)
                state.finish(task_runner.STATE_STOPPED, "已停止当前任务（剩余队列已保留）")
                return

        # 全部待执行组结束
        final_state = "completed"
        final_msg = "设备队列执行完成"
        with _QUEUE_LOCK:
            cur = _load_ledger_locked()
            if cur is not None and cur.get("queue_id") == plan.queue_id:
                pkg_states = {p.get("state") for p in cur.get("packages") or []}
                if "failed" in pkg_states:
                    final_state = "failed"
                    final_msg = "设备队列执行结束（存在失败项）"
                elif "stopped" in pkg_states:
                    final_state = "stopped"
                    final_msg = "设备队列执行结束（含已停止项）"
                cur["state"] = final_state
                cur["finished_at"] = _now_iso()
                cur["current_package_index"] = -1
                cur["current_package_id"] = ""
                cur["current_package_name"] = ""
                cur["message"] = final_msg
                _write_ledger_locked(cur, bump_seq=True)
        finish_runner_state = (
            task_runner.STATE_FAILED
            if final_state == "failed"
            else task_runner.STATE_STOPPED
            if final_state == "stopped"
            else task_runner.STATE_DONE
        )
        state.finish(finish_runner_state, final_msg)
    except Exception as exc:  # noqa: BLE001
        log_failure("手机设备队列执行失败", exc)
        with _QUEUE_LOCK:
            cur = _load_ledger_locked()
            if cur is not None and cur.get("queue_id") == plan.queue_id:
                cur["state"] = "failed"
                cur["finished_at"] = _now_iso()
                cur["message"] = str(exc)
                _write_ledger_locked(cur, bump_seq=True)
        state.finish(
            task_runner.STATE_STOPPED if state.should_stop() else task_runner.STATE_FAILED,
            str(exc),
        )
    finally:
        if sink is not None:
            logger.remove(sink)
        task_runner.get_pause_gate().set()
        with _QUEUE_LOCK:
            _SKIP_TASK_EVENT.clear()
            _ACTIVE_QUEUE_ID = ""
            _STOP_MODE = ""


class _SignalAdapter:
    """兼容 ``BatchScheduler.progress_detail.emit(...)`` 的最小适配器。"""

    def __init__(self, fn: Any) -> None:
        self._fn = fn

    def emit(self, *args: Any) -> None:
        self._fn(*args)


def _cancel_remaining_locked(queue_id: str) -> bool:
    now = _now_iso()
    with _QUEUE_LOCK:
        cur = _load_ledger_locked()
        if cur is None or cur.get("queue_id") != queue_id:
            return False
        if cur.get("state") in QUEUE_FINAL_STATES:
            return False
        for pkg_rec in cur.get("packages") or []:
            if pkg_rec.get("state") in {"pending", "running"}:
                pkg_rec["state"] = "cancelled"
                pkg_rec["finished_at"] = now
            for unit_rec in (pkg_rec.get("units") or {}).values():
                if unit_rec.get("status") in {"pending", "running"}:
                    unit_rec["status"] = "stopped"
                    unit_rec["finished_at"] = now
        cur["state"] = "cancelled"
        cur["finished_at"] = now
        cur["current_package_index"] = -1
        cur["current_package_id"] = ""
        cur["current_package_name"] = ""
        cur["message"] = "已全部停止并撤销剩余队列"
        _write_ledger_locked(cur, bump_seq=True)
        return True


def _mark_queue_stopped_locked(queue_id: str) -> None:
    now = _now_iso()
    with _QUEUE_LOCK:
        cur = _load_ledger_locked()
        if cur is None or cur.get("queue_id") != queue_id:
            return
        cur["state"] = "stopped"
        cur["finished_at"] = now
        cur["current_package_index"] = -1
        cur["current_package_id"] = ""
        cur["current_package_name"] = ""
        cur["message"] = "已停止当前任务（剩余队列已保留）"
        _write_ledger_locked(cur, bump_seq=True)


def skip_current() -> str:
    """跳过手机队列中当前正在运行的任务单元，继续执行后续单元。"""
    with _QUEUE_LOCK:
        if not task_runner.is_running() or not _ACTIVE_QUEUE_ID:
            return _json({"ok": False, "message": "当前没有运行中的设备队列"})
        _SKIP_TASK_EVENT.set()
        task_runner.get_pause_gate().set()
        return _json({"ok": True, "message": "已请求跳过当前任务"})


def stop() -> str:
    """停止当前正在执行的任务并暂停队列（保留手机上剩余待执行组）。"""
    global _STOP_MODE
    with _QUEUE_LOCK:
        if not task_runner.is_running() or not _ACTIVE_QUEUE_ID:
            return _json({"ok": False, "message": "当前没有运行中的设备队列"})
        _STOP_MODE = "stop"
        task_runner.get_task_state().request_stop()
        return _json({"ok": True, "message": "已请求停止当前任务，剩余队列已保留"})


def cancel_all() -> str:
    """全部停止：中止当前运行并撤销清空全部已提交的剩余队列。"""
    global _STOP_MODE
    with _QUEUE_LOCK:
        if task_runner.is_running() and _ACTIVE_QUEUE_ID:
            _STOP_MODE = "cancel_all"
            task_runner.get_task_state().request_stop()
            return _json({"ok": True, "message": "已请求全部停止并撤销剩余队列"})
        ledger = _load_ledger_locked()
        if ledger is None:
            return _json({"ok": True, "message": "当前没有待撤销的设备队列"})
        if ledger.get("state") in QUEUE_FINAL_STATES:
            return _json({"ok": True, "message": "当前设备队列已处于终态，无需撤销"})
        qid = str(ledger.get("queue_id") or "")
        if qid:
            _cancel_remaining_locked(qid)
        return _json({"ok": True, "message": "已撤销全部待执行队列"})


def status(queue_id: str = "", since_seq: int = 0) -> str:
    """查询设备队列执行状态与单元级结果明细（供 PC 轮询或重连对账）。"""
    with _QUEUE_LOCK:
        ledger = _load_ledger_locked()
        snap = task_runner.get_task_state().snapshot()
        runtime_state = str(snap.get("state") or "idle")
        if ledger is None:
            return _json(
                {
                    "ok": True,
                    "matched": False,
                    "stored_queue_id": "",
                    "runtime_state": runtime_state,
                    "running": task_runner.is_running(),
                }
            )
        stored_id = str(ledger.get("queue_id") or "")
        if queue_id and queue_id != stored_id:
            return _json(
                {
                    "ok": True,
                    "matched": False,
                    "stored_queue_id": stored_id,
                    "runtime_state": runtime_state,
                    "running": task_runner.is_running(),
                }
            )
        # 若进程曾异常退出导致 ledger 仍为 running 但线程已死，收口为 stopped 避免 PC 死等
        if ledger.get("state") == "running" and not task_runner.is_running():
            ledger["state"] = "stopped"
            ledger["finished_at"] = _now_iso()
            ledger["message"] = "上次设备队列未正常结束，结果待核对"
            _write_ledger_locked(ledger, bump_seq=True)

        seq = int(ledger.get("seq") or 0)
        if since_seq and seq <= since_seq:
            return _json(
                {
                    "ok": True,
                    "matched": True,
                    "unchanged": True,
                    "queue_id": stored_id,
                    "seq": seq,
                    "state": ledger.get("state", ""),
                    "runtime_state": runtime_state,
                    "running": task_runner.is_running(),
                }
            )
        payload = copy.deepcopy(ledger)
        payload["ok"] = True
        payload["matched"] = True
        payload["unchanged"] = False
        payload["runtime_state"] = runtime_state
        payload["running"] = task_runner.is_running()
        return _json(payload)


def summary_for_status() -> dict[str, Any] | None:
    """供 ``task_runner.get_status()`` 附带的轻量队列摘要。"""
    with _QUEUE_LOCK:
        ledger = _load_ledger_locked()
        if ledger is None:
            return None
        packages = ledger.get("packages") or []
        completed = sum(1 for p in packages if p.get("state") == "completed")
        pending = sum(1 for p in packages if p.get("state") == "pending")
        return {
            "queue_id": str(ledger.get("queue_id") or ""),
            "name": str(ledger.get("name") or ""),
            "state": str(ledger.get("state") or ""),
            "seq": int(ledger.get("seq") or 0),
            "total_packages": len(packages),
            "completed_packages": completed,
            "pending_packages": pending,
            "current_package_name": str(ledger.get("current_package_name") or ""),
        }
