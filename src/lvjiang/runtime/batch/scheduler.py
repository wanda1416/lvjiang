"""批量执行编排器

通用批处理执行器：按批次/条目生命周期调用 wf。
控制层只解释标准结果 status/message/state，不理解 state 内的业务字段。

线程模型：宿主提供线程，单个 BatchScheduler 串行执行，与主窗口
“同一时刻仅一个自动化”约束一致。

批量配置和 BatchScript 不携带用户参数值。BatchScheduler 构造时根据
“任务 ID + 用户”生成全部执行参数快照，运行过程中不再回读配置。

结构：数据结构与进度常量在 :mod:`.models`，生命周期/脚本阶段在
:mod:`.stages`，无人值守恢复在 :mod:`.unattended`；本模块只剩一轮批量的编排、
执行计划冻结与结果落盘。
"""

from __future__ import annotations

import copy
import json
import time
from contextlib import ExitStack, nullcontext
from datetime import datetime
from typing import Any, Callable

from loguru import logger

from ...core.android.recovery import ChannelFaultError
from ...core.config.users import SessionManager
from ...core.timing import ActiveClock
from ...errors import log_failure
from ...i18n import tr
from ...workflows.engine import WorkflowEngine
from ...workflows.errors import WorkflowAbort
from ...workflows.result_protocol import (
    RESULT_FAILED,
    RESULT_SKIPPED,
    RESULT_STOPPED,
    RESULT_SUCCESS,
)
from ..execution import (
    build_device_engine,
    finish_history_safely,
    normalize_script_failure,
    save_task_result,
)
from .config import (
    lifecycle_parameter_definitions,
    validate_unit_workflows,
)
from .models import (
    ST_CHANNEL_FAULT,
    ST_FAILED,
    ST_NOT_RUN,
    ST_PENDING,
    ST_RUNNING,
    ST_SKIPPED,
    ST_STOPPED,
    ST_SUCCESS,
    BatchCheckResult,
    BatchContext,
    BatchEvent,
    BatchRunSpec,
    BatchScript,
    BatchStageResult,
    PlannedTask,
    UnattendedInterrupt,
)
from .report import BatchReport
from .stages import StageExecutionMixin
from .unattended import UnattendedMixin

#: 转出口：外部（ondevice 批量、UI 批量页）按 ``batch.scheduler`` 导入这些
#: 名字，拆分后仍从这里取。
__all__ = [
    "ST_PENDING", "ST_RUNNING", "ST_SUCCESS", "ST_FAILED", "ST_SKIPPED",
    "ST_STOPPED", "ST_CHANNEL_FAULT", "ST_NOT_RUN",
    "RESULT_SUCCESS", "RESULT_FAILED", "RESULT_SKIPPED", "RESULT_STOPPED",
    "BatchEvent", "BatchScript", "PlannedTask", "BatchRunSpec", "BatchContext",
    "BatchStageResult", "BatchCheckResult", "UnattendedInterrupt",
    "BatchScheduler",
]

#: `_is_skipped` 的空集合：避免每次查表都新建一个 frozenset。
_NO_EXCLUSIONS: frozenset[str] = frozenset()

#: 用户声明跳过时写进结果与日志的原因文本。
_SKIP_REASON = tr("用户声明不执行该任务")


class BatchScheduler(StageExecutionMixin, UnattendedMixin):
    """批量执行工作线程

    Signals:
        progress(round_number, run_idx, entry_label, script_id, status):
            进度更新。轮次是显式字段：进度页据此区分「本轮」与「历史轮」，
            不需要再从标签文本里反解，也不需要用标签定位行。
        log(str): 日志行（由 host 转发到日志面板）
        finished_all(dict): 全部结束，携带汇总
    """
    # (round_number, run_idx, 条目标签, script_id, 状态)：run_idx 是条目
    # 序列中的位置，进度表按它直接定位，不靠标签文本匹配（标签会重名）。

    progress: Any
    selected_task_plan: Any
    log: Any
    finished_all: Any
    #: 可选的带外进度通道；宿主不接时为 None，不影响既有语义。
    progress_detail: Any = None
    #: 可选的单任务实时进度通道：(round_number, run_idx, script_id, script_name, ProgressView | None)
    task_progress: Any = None
    _active_engine: WorkflowEngine | None = None
    def __init__(
        self,
        spec: BatchRunSpec,
        ctx: BatchContext,
        session_manager: SessionManager,
        stop_check: Callable[[], bool],
        *,
        task_stop_check: Callable[[], bool] | None = None,
        task_stop_clear: Callable[[], None] | None = None,
    ):
        if not hasattr(self, "progress"):
            self.progress = BatchEvent()
            self.selected_task_plan = BatchEvent()
            self.log = BatchEvent()
            self.finished_all = BatchEvent()
        self._spec = spec
        self._usernames = list(spec.entries)
        self._candidate_usernames = list(spec.candidate_usernames)
        self._scripts = copy.deepcopy(list(spec.scripts))
        #: 用户声明跳过的「用户 × 任务」，启动时冻结（见 BatchRunSpec.excluded）。
        #: 只影响执行：任务列与进度行照旧生成，执行时直接记「跳过」。
        self._excluded = {
            str(user): frozenset(tasks) for user, tasks in spec.excluded.items()
        }
        self._ctx = ctx
        self._session_manager = session_manager
        # 批次级停止（F10 / 主停止按钮）与单任务级停止分开：弹窗里的「停止任务」
        # 只置 task_stop，引擎据此中止当前脚本，调度器继续跑同一条目的下一项。
        self._stop_check = stop_check
        self._task_stop_check = task_stop_check or stop_check
        self._task_stop_clear = task_stop_clear or (lambda: None)
        self._stopped = False
        #: 通道级故障（画面流/ADB/代理不可恢复）导致的中止：与用户停止、
        #: 条目内异常都不同，报告与历史必须分开记。
        self._aborted = False
        self._channel_fault = ""
        self._run_started_at = 0.0
        self._task_plan: dict[tuple[int, str], PlannedTask] = {}
        self._member_task_plan: dict[tuple[str, str], PlannedTask] = {}
        self._unit_members: dict[str, list[str]] = {}
        self._user_attributes: dict[str, dict[str, str]] = {}
        self._workflow_configs: dict[str, dict] = {}
        self._dedicated_configs: dict[tuple[str, str], dict] = {}
        self._lifecycle_params: dict[str, dict] = {}
        #: 最近一次无人值守中止的弹窗文本；恢复后清空（见 _recover_unattended）。
        self._unattended_hit = ""
        self._last_script_return_value: Any = None
        self._diagnostic_task_id = ""
        self._diagnostic_batch_id = ""
        self._last_summary: dict[str, Any] = {}
        self._terminal_status: str = ""
        self._final_user: str = ""
        self._active_task_progress: dict[str, Any] | None = None
        self._active_script_progress_ctx: tuple[int, int, Any] | None = None
        self._build_execution_plan()

    @property
    def _active_clock(self) -> ActiveClock:
        """动态读取 ``self._ctx.active_clock``，兼容安卓端在 ``_plan()`` 之后再绑定的时序。"""
        clock = getattr(self._ctx, "active_clock", None)
        if isinstance(clock, ActiveClock):
            return clock
        clock = ActiveClock()
        self._ctx.active_clock = clock
        return clock

    def current_task_progress(
        self,
        now_monotonic: float | None = None,
        *,
        paused: bool | None = None,
    ) -> tuple[int, int, str, str, Any]:
        """返回当前正在执行的单任务进度视图 ``(round, run_idx, script_id, script_name, ProgressView | None)``。"""
        meta = self._active_task_progress
        if not meta:
            return 0, -1, "", "", None
        from ...workflows.progress import build_progress_view
        clock = self._active_clock
        if paused is None:
            pause_ev = getattr(self._ctx, "pause_event", None)
            is_paused = (pause_ev is not None and not pause_ev.is_set()) or clock.is_paused
        else:
            is_paused = bool(paused) or clock.is_paused
        effective_now = clock.active_time(now_monotonic)
        started = float(meta.get("started_monotonic") or effective_now)
        view = build_progress_view(
            provides_progress=bool(meta.get("provides_progress", False)),
            started_monotonic=started,
            now_monotonic=effective_now,
            progress=meta.get("latest_progress"),
            estimate=meta.get("estimate"),
            paused=is_paused,
        )
        raw_run_idx = meta.get("run_idx")
        return (
            int(meta.get("round_number") or 0),
            int(raw_run_idx) if raw_run_idx is not None else -1,
            str(meta.get("script_id") or ""),
            str(meta.get("script_name") or ""),
            view,
        )
    def _emit_task_progress(
        self,
        *,
        round_number: int = 0,
        run_idx: int = -1,
        script_id: str = "",
        script_name: str = "",
        view: Any = None,
    ) -> None:
        channel = self.task_progress
        if channel is None:
            return
        try:
            channel.emit(round_number, run_idx, script_id, script_name, view)
        except Exception:  # noqa: BLE001
            pass

    def _on_engine_task_progress(self, progress: Any) -> None:
        meta = self._active_task_progress
        if not meta:
            return
        meta["latest_progress"] = progress
        round_number, run_idx, script_id, script_name, view = self.current_task_progress()
        self._emit_task_progress(
            round_number=round_number,
            run_idx=run_idx,
            script_id=script_id,
            script_name=script_name,
            view=view,
        )

    @property
    def final_user(self) -> str:
        """用户模式正常完成且未配置 ``batch_teardown`` 时最后停留的角色。"""
        return self._final_user


    def _abort_channel_fault(self, fault, *, report, label: str, script, run_idx: int,
                             round_number: int, attempt: int, task_run,
                             username: str, started_at=None) -> None:
        """通道级故障：详细记日志、按「通道中断」记账，并中止整批。

        与另外两类失败的区别：任务内异常只废掉当前条目，无人值守中断还会跑
        恢复 wf 继续下一项；通道坏了以后每一项都只会拿旧帧空转，所以这里直接
        整批终止，且不触发无人值守恢复流程。
        """
        detail = str(fault) or "执行通道恢复失败"
        self._aborted = True
        self._channel_fault = detail
        elapsed = max(0.0, time.monotonic() - self._run_started_at)
        message = (
            f"[通道故障] 批量中止：{label} → {script.name}"
            f"（第 {attempt} 次尝试，用户={username or '-'}，启动后 {elapsed:.0f}s）：{detail}")
        logger.error(message)
        self.log.emit(message)
        self._emit_progress(round_number, run_idx, label, script.id, ST_CHANNEL_FAULT)
        report.record_channel_fault(detail)
        report.end_script(ST_CHANNEL_FAULT)
        if task_run is not None:
            try:
                task_run.finish(status="channel_fault",
                                error_message=detail)
            except Exception as history_exc:  # noqa: BLE001
                logger.warning(f"任务历史收尾失败，继续退出批量任务: {history_exc}")
        if started_at is not None:
            try:
                self._save_result(username or "unknown", script, {
                    "error": detail, "exception_type": "ChannelFaultError",
                }, started_at)
            except Exception as output_exc:  # noqa: BLE001
                logger.warning(f"通道故障结果保存失败: {output_exc}")


    def _task_was_stopped(self) -> bool:
        """当前脚本被单独结束（弹窗「停止任务」），而整批没有要求停止。"""
        return self._task_stop_check() and not self._stop_check()

    def _emit_progress(
        self, round_number: int, run_idx: int, label: str,
        script_id: str, status: str, reason: str = "",
    ) -> None:
        """进度格子的唯一出口：状态只有一种「跳过」，原因单独带出去。

        引擎层不细分状态（跳过就是跳过）；哪些原因算跳过由这里给出，宿主
        愿意展示就接 ``progress_detail``，不接也不影响任何既有语义。
        """
        self.progress.emit(round_number, run_idx, label, script_id, status)
        detail = self.progress_detail
        if detail is not None and reason:
            detail.emit(round_number, run_idx, label, script_id, status, reason)


    def _is_skipped(self, username: str, script_id: str) -> bool:
        """该「用户 × 任务」是否被用户在资料里声明不执行。

        跳过是执行性声明：这类组合不调 batch_check、不加载 wf、不求值参数，
        进度与历史里直接记「跳过」。
        """
        return script_id in self._excluded.get(username, _NO_EXCLUSIONS)


    def _excluded_snapshot(self) -> dict[str, list[str]]:
        """写进批次历史的跳过声明，事后核对「这一格为什么是跳过」。"""
        return {user: sorted(tasks) for user, tasks in self._excluded.items()}


    def _history_target_kwargs(self) -> dict[str, str]:
        return {
            "target_id": self._ctx.target_id,
            "target_kind": self._ctx.target_kind,
            "target_label": self._ctx.target_label,
        }


    def _task_history_target_kwargs(self) -> dict[str, str]:
        return {
            **self._history_target_kwargs(),
            "environment": self._ctx.run_env,
            "layout": self._ctx.layout_name,
            "input_kind": self._ctx.input_kind,
        }


    def _build_execution_plan(self) -> None:
        """在工作线程启动前冻结全部任务参数和用户配置。"""
        from ...core.config.wf_configs import get_wf_config
        from ...core.users.document import load_user_metadata
        from ..task_params import merge_task_params

        shared = {
            script.id: get_wf_config(script.id)
            for script in self._scripts
        }
        self._workflow_configs = copy.deepcopy(shared)
        users = {}
        attr_mode = self._spec.execution_unit_key != "user"
        member_names = self._candidate_usernames if attr_mode else self._usernames
        for username in member_names:
            user = load_user_metadata(username, self._session_manager._users_dir)
            users[username] = user
            self._user_attributes[username] = (
                dict(user.attributes) if user is not None else {})
        if attr_mode:
            groups: dict[str, list[str]] = {}
            for username in member_names:
                value = str(self._user_attributes[username].get(
                    self._spec.execution_unit_key, "")).strip()
                if value:
                    groups.setdefault(value, []).append(username)
            self._unit_members = {
                value: list(groups.get(value, [])) for value in self._usernames
            }
        for run_idx, username in enumerate(member_names):
            user = users.get(username)
            for script in self._scripts:
                override = (
                    user.workflow_params.get(script.id)
                    if user is not None and script.id in user.workflow_params
                    else None)
                spec_overrides = self._spec.param_overrides
                applied_spec_override = False
                if spec_overrides:
                    merged_override: dict[str, Any] = (
                        dict(override) if isinstance(override, dict) else {}
                    )
                    star_override = spec_overrides.get("*", {}).get(script.id)
                    if isinstance(star_override, dict) and star_override:
                        merged_override.update(star_override)
                        applied_spec_override = True
                    if attr_mode:
                        entry_value = str(
                            self._user_attributes[username].get(
                                self._spec.execution_unit_key, ""
                            )
                        ).strip()
                        entry_override = (
                            spec_overrides.get(entry_value, {}).get(script.id)
                            if entry_value
                            else None
                        )
                        if isinstance(entry_override, dict) and entry_override:
                            merged_override.update(entry_override)
                            applied_spec_override = True
                    user_override = spec_overrides.get(username, {}).get(script.id)
                    if isinstance(user_override, dict) and user_override:
                        merged_override.update(user_override)
                        applied_spec_override = True
                    if merged_override:
                        override = merged_override
                params, source = merge_task_params(
                    script.parameters or [], shared[script.id], override)
                if applied_spec_override:
                    source = "override"
                if script.class_name:
                    from ...workflows.implementations import get_workflow_class
                    loader = getattr(get_workflow_class(script.class_name), "CONFIG_SNAPSHOT_LOADER", None)
                    if loader is not None:
                        self._dedicated_configs[(username, script.id)] = copy.deepcopy(loader(username, self._session_manager._users_dir))
                planned = PlannedTask(
                    run_idx, username, script, params, source)
                if attr_mode:
                    self._member_task_plan[(username, script.id)] = planned
                else:
                    self._task_plan[(run_idx, script.id)] = planned
        for phase, definitions in lifecycle_parameter_definitions(
            self._spec.workflows,
        ).items():
            params, _source = merge_task_params(
                definitions, self._spec.workflow_params.get(phase, {}), None)
            self._lifecycle_params[phase] = params


    def task_plan_snapshot(self) -> dict[tuple[int, str], PlannedTask]:
        """供进度页展示与本轮执行完全一致的参数快照。"""
        return copy.deepcopy(self._task_plan)


    def run(self):
        self._run_started_at = time.monotonic()
        self._aborted = False
        self._channel_fault = ""
        with logger.contextualize(
            task_run_id=self._ctx.task_run_id,
            target_id=self._ctx.target_id,
            target_kind=self._ctx.target_kind,
            target_label=self._ctx.target_label,
        ):
            self._run_with_context()


    @staticmethod
    def _compute_batch_outcome(
        summary: dict[str, Any], *, aborted: bool, stopped: bool,
    ) -> tuple[str, int]:
        """统计批量失败数并计算唯一终态（completed / failed / interrupted / channel_fault）。"""
        failed_count = sum(
            1 for value in (summary.get("lifecycle") or {}).values()
            if value == RESULT_FAILED
        )
        for entry in (summary.get("entries") or {}).values():
            entry_failed = 0
            if entry.get("prepare") == ST_FAILED:
                entry_failed += 1
            if entry.get("finish") == ST_FAILED:
                entry_failed += 1
            entry_failed += sum(
                1 for status in (entry.get("scripts") or {}).values()
                if status == ST_FAILED
            )
            if entry_failed == 0 and entry.get("error"):
                entry_failed = 1
            failed_count += entry_failed
        has_error = bool(summary.get("error"))
        if (aborted or has_error) and failed_count == 0:
            failed_count = 1
        terminal_status = (
            "channel_fault" if aborted
            else "interrupted" if stopped
            else "failed" if (failed_count > 0 or has_error)
            else "completed"
        )
        return terminal_status, failed_count

    def _run_with_context(self):
        self._execution_lease = None
        self._user_scope = ExitStack()
        self._batch_run = None
        try:
            self._run_locked()
        except Exception as exc:
            log_failure("批量执行失败", exc)
            self._log(f"[批量] 执行或保存失败: {exc}", "error")
            finish_history_safely(
                self._batch_run, context="批量失败",
                status="failed", error_message=str(exc),
            )
            summary: dict[str, Any] = {
                "entries": {}, "stopped": False, "aborted": self._aborted,
                "channel_fault": self._channel_fault, "error": str(exc),
            }
            terminal_status, failed_count = self._compute_batch_outcome(
                summary, aborted=self._aborted, stopped=False,
            )
            summary["failed"] = failed_count
            summary["status"] = terminal_status
            summary["final_user"] = ""
            self._last_summary = summary
            self._terminal_status = terminal_status
            self._final_user = ""
            self.finished_all.emit(summary)
        finally:
            self._active_engine = None
            self._user_scope.close()
            if self._execution_lease is not None:
                self._execution_lease.release()
                self._execution_lease = None


    def _run_locked(self):
        if self._spec.execution_unit_key != "user":
            self._run_locked_by_attr()
            return
        unit_wf_err = validate_unit_workflows(
            "user",
            self._spec.workflows,
            group_name=self._spec.name,
        )
        if unit_wf_err:
            raise ValueError(unit_wf_err)
        from ...core.history.daily import try_create_batch_run
        batch_run = try_create_batch_run(
            config_name=self._spec.name,
            record_history=self._ctx.record_history,
            active_clock=self._active_clock,
            **self._history_target_kwargs(),
            input_snapshot={
                "usernames": list(self._usernames),
                "scripts": [
                    {"task_id": item.id, "task_name": item.name,
                     "scope": item.scope}
                    for item in self._scripts
                ],
                "rounds": self._spec.rounds,
                "workflows": self._spec.workflows.to_dict(),
                "workflow_params": copy.deepcopy(self._lifecycle_params),
                "skip_lifecycle_for_single_item": (
                    self._spec.skip_lifecycle_for_single_item),
                # 用户声明跳过：{用户名: [task id]}，启动时冻结，用于事后核对。
                "excluded": self._excluded_snapshot(),
            },
        )
        batch_run_id = batch_run.batch_run_id if batch_run is not None else ""
        self._diagnostic_batch_id = batch_run_id
        self._batch_run = batch_run
        summary: dict = {
            "batch_run_id": batch_run_id,
            "entries": {}, "stopped": False, "lifecycle": {},
        }
        last_completed_user = ""
        rounds = self._spec.rounds
        visits = [
            (round_number, run_idx, username)
            for round_number in range(1, rounds + 1)
            for run_idx, username in enumerate(self._usernames)
        ]
        total = len(visits)
        use_lifecycle = not (
            len(self._usernames) == 1
            and self._spec.skip_lifecycle_for_single_item
        )
        self._log(f"[批量] 开始：{len(self._usernames)} 用户 × "
                      f"{len(self._scripts)} 脚本 × {rounds} 轮")
        self._log("[批量] 执行用户：" + "、".join(self._usernames))
        self._log("[批量] 执行任务：" + "、".join(
            script.name for script in self._scripts))
        if not use_lifecycle:
            self._log("[批量] 单用户直通：跳过批量生命周期工作流")
        for run_idx, username in enumerate(self._usernames):
            for script in self._scripts:
                planned = self._task_plan[(run_idx, script.id)]
                params_text = json.dumps(planned.params, ensure_ascii=False, sort_keys=True)
                source = (
                    "队列覆盖" if planned.parameter_source == "override"
                    else "用户独立" if planned.parameter_source == "user"
                    else "全局任务"
                )
                self._log(
                    f"[批量计划] 用户={username} 任务={script.name} "
                    f"参数来源={source} 输入参数={params_text}"
                )

        # 初始化报告
        report = BatchReport(
            config_name=self._spec.name,
            scripts=[(s.id, s.name) for s in self._scripts],
            workflows=(self._spec.workflows.to_dict()
                       if use_lifecycle else {}),
            total_rows=total,
            batch_run_id=batch_run_id,
            active_clock=self._active_clock,
        )
        report.start_batch()

        batch_state: dict = {}
        can_run = True
        if use_lifecycle:
            setup = self._run_stage(
                "batch_setup", self._spec.workflows.batch_setup,
                -1, "", batch_state, round_number=0,
            )
            batch_state = setup.state if setup.state is not None else batch_state
            summary["lifecycle"]["batch_setup"] = setup.status
            can_run = setup.status == RESULT_SUCCESS
            if not can_run:
                self._stopped = setup.status == RESULT_STOPPED
                self._log(self._stage_message(tr("批次准备"), setup))
                for round_number, run_idx, username in visits:
                    label = (username if rounds == 1 else
                             f"第 {round_number} 轮 · {username}")
                    summary["entries"][label] = {
                        "prepare": ST_SKIPPED,
                        "finish": ST_SKIPPED,
                        "scripts": {s.id: ST_SKIPPED for s in self._scripts},
                    }
                    report.start_entry(label, username)
                    report.record_prepare(ST_SKIPPED)
                    report.end_entry()
                    for script in self._scripts:
                        self._emit_progress(
                            round_number, run_idx, label, script.id, ST_SKIPPED)

        for visit_index, (round_number, run_idx, username) in enumerate(visits):
            if not can_run:
                break
            if self._stop_check():
                self._stopped = True
                break

            if run_idx == 0:
                # 轮次边界先全量复位成「未执行」，再去做任何条目准备/检查：新一轮
                # 里还没轮到的格子必须和上一轮的成功区分开。「待执行」只在轮到这个
                # 条目、调度器开始跑条目准备时才给（见下面的推进点）。
                self._log(f"[批量] 开始第 {round_number}/{rounds} 轮")
                for pending_idx, pending_user in enumerate(self._usernames):
                    for pending_script in self._scripts:
                        self._emit_progress(
                            round_number, pending_idx, pending_user,
                            pending_script.id, ST_NOT_RUN,
                        )

            label = (username if rounds == 1 else
                     f"第 {round_number} 轮 · {username}")
            if self._execution_lease is not None:
                self._user_scope.close()
                self._execution_lease.release()
                self._execution_lease = None
            if username:
                from ...core.access import AccessDeniedError, acquire_user_resources
                try:
                    self._execution_lease = acquire_user_resources(
                        username,
                        users_dir=self._session_manager._users_dir,
                        frozen_attributes=self._user_attributes.get(username),
                        exclusive_attrs=self._spec.exclusive_attrs,
                    )
                except AccessDeniedError as exc:
                    reason = self._describe_user_conflict(username, exc)
                    entry_result: dict[str, Any] = {
                        "prepare": ST_SKIPPED,
                        "finish": ST_SKIPPED,
                        "skip_reason": reason,
                        "scripts": {
                            script.id: ST_SKIPPED for script in self._scripts
                        },
                    }
                    summary["entries"][label] = entry_result
                    report.start_entry(label, username)
                    report.record_prepare(ST_SKIPPED)
                    report.record_skip_reason(reason)
                    report.end_entry()
                    for script in self._scripts:
                        self._emit_progress(
                            round_number, run_idx, label, script.id, ST_SKIPPED, reason)
                    self._log(f"[批量] {label} 跳过: {reason}")
                    continue
                self._user_scope.enter_context(self._execution_lease.authorized())
            self._log(f"[批量] ── [{visit_index + 1}/{total}] {label} ──")
            entry_result = {
                "prepare": ST_SKIPPED,
                "finish": ST_SKIPPED,
                "scripts": {},
            }
            summary["entries"][label] = entry_result

            report.start_entry(label, username)

            # 每个用户、每轮都重新询问业务 wf 自己声明的可执行性。判定发生在
            # 条目准备之前，因此 profile 已满足条件时不会为了“发现无需执行”
            # 而启动或登录客户端。
            check_results: list[tuple[BatchScript, BatchCheckResult]] = []
            all_declared_skipped = True
            for script in self._scripts:
                if self._stop_check():
                    self._stopped = True
                    break
                if self._is_skipped(username, script.id):
                    # 声明跳过：不加载 wf、不求值参数，按跳过计入检查结果，
                    # 于是「全部跳过 → 整条忽略」沿用下面那条既有路径。
                    check_results.append((script, BatchCheckResult(
                        status=RESULT_SKIPPED, message=_SKIP_REASON)))
                    continue
                all_declared_skipped = False
                planned = self._task_plan[(run_idx, script.id)]
                checked = self._check_script(
                    script, username, params=planned.params)
                check_results.append((script, checked))

            if self._stopped:
                report.end_entry()
                break
            if not any(
                checked.status == RESULT_SUCCESS
                for _script, checked in check_results
            ):
                for script, checked in check_results:
                    ui_status = self._result_to_ui_status(checked.status)
                    entry_result["scripts"][script.id] = ui_status
                    reason = checked.message or checked.status
                    self._emit_progress(
                        round_number, run_idx, label, script.id, ui_status,
                        reason)
                    report.start_script(script.id, script.name)
                    report.end_script(ui_status, reason=reason)
                    self._log(
                        f"[批量] {label} → {script.name} "
                        f"{'跳过' if checked.status == RESULT_SKIPPED else '检查失败'}: "
                        f"{reason}")
                report.record_prepare(ST_SKIPPED)
                report.end_entry()
                self._log(
                    f"[批量] {label} 没有可执行任务（已按用户声明跳过全部任务）"
                    if all_declared_skipped
                    else f"[批量] {label} 没有可执行任务，忽略该用户")
                continue

            # 走到这里说明这一条确定要执行：把它的格子从「未执行」推进到
            # 「待执行」，表示调度器正在为它做条目准备。
            for script in self._scripts:
                self._emit_progress(
                    round_number, run_idx, label, script.id, ST_PENDING)

            prepared = BatchStageResult(state=batch_state)
            if use_lifecycle:
                prepared = self._run_stage(
                    "prepare_item", self._spec.workflows.prepare_item,
                    run_idx, username, batch_state,
                    round_number=round_number,
                )
                batch_state = (prepared.state if prepared.state is not None
                               else batch_state)
                prepare_ui_status = self._result_to_ui_status(prepared.status)
                entry_result["prepare"] = prepare_ui_status
                report.record_prepare(prepare_ui_status)
                if prepared.status != RESULT_SUCCESS:
                    report.end_entry()
                    for s in self._scripts:
                        entry_result["scripts"][s.id] = ST_SKIPPED
                        self._emit_progress(
                            round_number, run_idx, label, s.id, ST_SKIPPED,
                            prepared.message or ST_SKIPPED)
                    self._log(self._stage_message(label, prepared))
                    if prepared.status == RESULT_STOPPED:
                        self._stopped = True
                        break
                    # 条目准备失败就整条跳过，这个用户不会再跑任务，
                    # 所以只需要回到登录主页等下一个用户。
                    self._recover_unattended(
                        run_idx, username, batch_state, pending=False)
                    continue

            # 2. 批量层显式传递用户：按行加载该用户 session，
            #    不触碰全局 active user，与 UI 下拉框彻底无关
            if username:
                session = self._session_manager.load(username)
            else:
                session = {}

            # 3. 顺序执行脚本
            for script_idx, script in enumerate(self._scripts):
                if self._stop_check() or self._aborted:
                    if self._stop_check():
                        self._stopped = True
                    break

                if self._is_skipped(username, script.id):
                    # 用户声明不执行：进度表这一格照旧存在，只是直接记为跳过，
                    # 与用 batch_check 判成跳过时一致——不建任务历史。
                    entry_result["scripts"][script.id] = ST_SKIPPED
                    self._emit_progress(
                        round_number, run_idx, label, script.id, ST_SKIPPED,
                        _SKIP_REASON)
                    report.start_script(script.id, script.name)
                    report.end_script(ST_SKIPPED, reason=_SKIP_REASON)
                    self._log(
                        f"[批量] {label} → {script.name} 跳过: {_SKIP_REASON}")
                    continue

                planned = self._task_plan[(run_idx, script.id)]
                params = copy.deepcopy(planned.params)
                if script.batch_check:
                    checked = self._check_script(
                        script, username, params=params)
                    if checked.status != RESULT_SUCCESS:
                        status = self._result_to_ui_status(checked.status)
                        entry_result["scripts"][script.id] = status
                        reason = checked.message or checked.status
                        self._emit_progress(
                            round_number, run_idx, label, script.id, status,
                            reason)
                        report.start_script(script.id, script.name)
                        report.end_script(status, reason=reason)
                        self._log(
                            f"[批量] {label} → {script.name} "
                            f"{'跳过' if status == ST_SKIPPED else '检查失败'}: "
                            f"{reason}")
                        continue

                self._emit_progress(
                    round_number, run_idx, label, script.id, ST_RUNNING)
                self._log(f"[批量] {label} → {script.name} ...")
                report.start_script(script.id, script.name)
                from ...core.history.daily import try_create_task_run
                task_started_at = datetime.now().astimezone()
                task_run = try_create_task_run(
                    username=username or "unknown", task_id=script.id,
                    task_name=script.name, task_scope=script.scope,
                    params=params, source=self._ctx.history_source, batch_run_id=batch_run_id,
                    started_at=task_started_at,
                    record_history=self._ctx.record_history,
                    active_clock=self._active_clock,
                    repository=(batch_run.repository
                                if batch_run is not None else None),
                    **self._task_history_target_kwargs(),
                )
                try:
                    capture = (task_run.capture_logs()
                               if task_run is not None else nullcontext())
                    with capture:
                        self._diagnostic_task_id = task_run.task_run_id if task_run is not None else ""
                        if task_run is not None:
                            logger.info(
                                f"任务开始: task_run_id={task_run.task_run_id}, "
                                f"batch_run_id={batch_run_id}, task_id={script.id}")
                        try:
                            self._last_script_return_value = None
                            self._active_script_progress_ctx = (
                                round_number,
                                run_idx,
                                batch_run.repository if batch_run is not None else None,
                            )
                            try:
                                result = self._run_script(
                                    script, session, username, params=params,
                                )
                            finally:
                                self._active_script_progress_ctx = None
                            batch_stopped = self._stop_check()
                            task_stopped = self._task_was_stopped()
                            result, failure_msg = normalize_script_failure(
                                result,
                                self._last_script_return_value,
                                stopped=(batch_stopped or task_stopped),
                            )
                            if failure_msg is None and username and not batch_stopped:
                                self._session_manager.save(username, session)
                        except Exception as error:
                            log_failure(
                                f"批量执行 {label}/{script.name} 异常", error)
                            raise
                        if task_run is not None:
                            logger.info(
                                f"任务线程结束: task_run_id={task_run.task_run_id}")
                    if task_stopped:
                        self._task_stop_clear()
                    if batch_stopped:
                        self._stopped = True
                    if failure_msg is not None:
                        result_path = None
                        try:
                            result_path = self._save_result(
                                username or "unknown", script, result, task_started_at)
                        except Exception as output_exc:  # noqa: BLE001
                            logger.warning(f"批量失败结果保存失败: {output_exc}")
                        finish_history_safely(
                            task_run, context="批量任务",
                            status="failed", result_path=result_path,
                            error_message=failure_msg,
                        )
                        entry_result["scripts"][script.id] = ST_FAILED
                        self._emit_progress(
                            round_number, run_idx, label, script.id, ST_FAILED)
                        self._log(
                            f"[批量] {label} → {script.name} 失败: {failure_msg}",
                            "error",
                        )
                        report.end_script(ST_FAILED, result)
                        rec = self._recover_unattended(
                            run_idx, username, batch_state,
                            pending=script_idx + 1 < len(self._scripts))
                        if rec is not None:
                            if rec.state is not None:
                                batch_state = rec.state
                            if rec.status != RESULT_SUCCESS:
                                break
                        continue
                    script_ui_status = (
                        ST_STOPPED if (batch_stopped or task_stopped) else ST_SUCCESS)
                    entry_result["scripts"][script.id] = script_ui_status
                    self._emit_progress(
                        round_number, run_idx, label, script.id, script_ui_status)
                    self._log(
                        f"[批量] {label} → {script.name} "
                        + ("已停止" if batch_stopped
                           else "已停止，继续下一项" if task_stopped else "完成"))
                    report.end_script(script_ui_status, result)
                    try:
                        result_path = self._save_result(
                            username or "unknown", script, result, task_started_at)
                    except Exception as output_exc:  # noqa: BLE001
                        result_path = None
                        logger.warning(f"批量结果保存失败，继续任务收尾: {output_exc}")
                        self._log(
                            f"[批量] {label} → {script.name} 结果 JSON 保存失败: "
                            f"{output_exc}")
                    if task_run is not None:
                        try:
                            task_run.finish(
                                status=("stopped" if task_stopped
                                        else "interrupted" if batch_stopped
                                        else "completed"),
                                result_path=result_path,
                            )
                        except Exception as history_exc:  # noqa: BLE001
                            logger.warning(
                                f"任务历史收尾失败，继续批量任务: {history_exc}")
                    if batch_stopped:
                        break
                except ChannelFaultError as fault:
                    # 通道级故障：后续每一项都只会拿旧帧空转，必须中止整批。
                    # 它跟「任务内异常」和「无人值守中断」都不是一类事，不能
                    # 记一条失败继续下一项，也不该跑无人值守恢复 wf（那时设备
                    # 本身不可用，恢复流程只会连环失败）。
                    self._abort_channel_fault(
                        fault, report=report, label=label, script=script,
                        run_idx=run_idx, round_number=round_number,
                        attempt=script_idx + 1, task_run=task_run,
                        username=username, started_at=task_started_at)
                    break
                except Exception as e:
                    result_path = None
                    try:
                        result_path = self._save_result(
                            username or "unknown", script, {
                                "error": str(e),
                                "exception_type": type(e).__name__,
                            }, task_started_at)
                    except Exception as output_exc:  # noqa: BLE001
                        logger.warning(f"批量失败结果保存失败: {output_exc}")
                    if task_run is not None:
                        try:
                            task_run.finish(
                                status="failed", result_path=result_path,
                                error_message=str(e))
                        except Exception as history_exc:  # noqa: BLE001
                            logger.warning(
                                f"任务历史收尾失败，继续批量任务: {history_exc}")
                    entry_result["scripts"][script.id] = ST_FAILED
                    self._emit_progress(
                        round_number, run_idx, label, script.id, ST_FAILED)
                    self._log(f"[批量] {label} → {script.name} 失败: {e}", "error")
                    report.end_script(ST_FAILED)
                    rec = self._recover_unattended(
                        run_idx, username, batch_state,
                        pending=script_idx + 1 < len(self._scripts))
                    if rec is not None:
                        if rec.state is not None:
                            batch_state = rec.state
                        if rec.status != RESULT_SUCCESS:
                            break

            # 用户中断或通道故障时，关闭尚未结束的脚本记录
            if self._stopped or self._aborted:
                report.finish_pending()

            if use_lifecycle and not self._stopped and not self._aborted:
                # 条目收尾收到通用执行摘要，wf 可据此维护私有状态。
                item_summary = {
                    "prepare": prepared.status,
                    "scripts": {
                        script_id: self._ui_status_to_result(status)
                        for script_id, status in entry_result["scripts"].items()
                    },
                }
                finished = self._run_stage(
                    "finish_item", self._spec.workflows.finish_item,
                    run_idx, username, batch_state, item_summary,
                    round_number=round_number,
                )
                batch_state = (finished.state if finished.state is not None
                               else batch_state)
                finish_ui_status = self._result_to_ui_status(finished.status)
                entry_result["finish"] = finish_ui_status
                report.record_finish(finish_ui_status)
                if finished.status != RESULT_SUCCESS:
                    self._log(self._stage_message(
                        f"{label} 条目收尾", finished))
                if finished.status == RESULT_STOPPED:
                    self._stopped = True

            report.end_entry()

            if not self._stopped and not self._aborted and not entry_result.get("error"):
                last_completed_user = username

            if self._stopped or self._aborted:
                break

        self._stopped = self._stopped or self._stop_check()
        summary["stopped"] = self._stopped
        summary["aborted"] = self._aborted
        summary["channel_fault"] = self._channel_fault
        tag = (tr("（执行通道中断，整批中止）") if self._aborted
               else tr("（用户中断）") if self._stopped else "")
        self._log(f"[批量] 全部结束{tag}", "error" if self._aborted else "info")

        # setup 成功且未被用户停止或执行通道故障中断时才执行 teardown。
        # setup 非 success、用户停止或通道中断时直接终止，不启动后续收尾阶段。
        if use_lifecycle and can_run and not self._stopped and not self._aborted:
            teardown = self._run_stage(
                "batch_teardown", self._spec.workflows.batch_teardown,
                -1, "", batch_state,
                {"stopped": self._stopped, "entries": summary["entries"]},
                round_number=rounds,
            )
            summary["lifecycle"]["batch_teardown"] = teardown.status
            if teardown.status != RESULT_SUCCESS:
                self._log(self._stage_message(tr("批次收尾"), teardown))

        # 6. 生成报告
        report.end_batch(stopped=self._stopped)
        report_path = None
        try:
            report_path = report.write()
            if report_path:
                self._log(f"[批量] 报告已保存: {report_path}")
        except Exception as e:
            logger.error(f"批量报告写入失败: {e}")
            self._log(f"[批量] 报告写入失败（不影响执行结果）: {e}", "warning")

        terminal_status, failed_count = self._compute_batch_outcome(
            summary, aborted=self._aborted, stopped=self._stopped,
        )
        has_teardown = bool(
            use_lifecycle and can_run and self._spec.workflows.batch_teardown
        )
        self._final_user = (
            last_completed_user
            if terminal_status == "completed" and not has_teardown
            else ""
        )
        summary["failed"] = failed_count
        summary["status"] = terminal_status
        summary["final_user"] = self._final_user
        self._last_summary = summary
        self._terminal_status = terminal_status

        finish_history_safely(
            batch_run,
            context="批量",
            status=terminal_status,
            report_path=report_path,
            error_message=self._channel_fault if self._aborted else "",
        )

        self.finished_all.emit(summary)


    def _run_locked_by_attr(self) -> None:
        """属性单元的运行态调度；旧用户执行路径不受影响。"""
        from ...core.access import (
            AccessDeniedError,
            acquire_user_resources,
            is_user_resources_held,
        )
        from ...core.history.daily import try_create_batch_run, try_create_task_run

        unit_key = self._spec.execution_unit_key
        unit_wf_err = validate_unit_workflows(
            unit_key,
            self._spec.workflows,
            group_name=self._spec.name,
        )
        if unit_wf_err:
            raise ValueError(unit_wf_err)
        batch_run = try_create_batch_run(
            config_name=self._spec.name,
            record_history=self._ctx.record_history,
            active_clock=self._active_clock,
            **self._history_target_kwargs(),
            input_snapshot={
                "execution_unit_key": unit_key,
                "units": copy.deepcopy(self._unit_members),
                "usernames": list(dict.fromkeys(
                    name for members in self._unit_members.values()
                    for name in members)),
                "scripts": [{"task_id": s.id, "task_name": s.name,
                             "scope": s.scope} for s in self._scripts],
                "rounds": self._spec.rounds,
                "workflows": self._spec.workflows.to_dict(),
                "workflow_params": copy.deepcopy(self._lifecycle_params),
                "excluded": self._excluded_snapshot(),
            },
        )
        self._batch_run = batch_run
        batch_run_id = batch_run.batch_run_id if batch_run is not None else ""
        self._diagnostic_batch_id = batch_run_id
        summary: dict = {"batch_run_id": batch_run_id, "entries": {},
                         "stopped": False, "lifecycle": {}}
        report = BatchReport(
            config_name=self._spec.name,
            scripts=[(s.id, s.name) for s in self._scripts],
            workflows=self._spec.workflows.to_dict(),
            total_rows=len(self._usernames) * self._spec.rounds,
            batch_run_id=batch_run_id,
            active_clock=self._active_clock,
        )
        report.start_batch()
        batch_state: dict = {}
        setup = self._run_stage(
            "batch_setup", self._spec.workflows.batch_setup,
            -1, "", batch_state)
        batch_state = setup.state if setup.state is not None else batch_state
        summary["lifecycle"]["batch_setup"] = setup.status
        counts = {value: 0 for value in self._usernames}
        next_ready = {value: 0.0 for value in self._usernames}
        deferrals = {value: 0 for value in self._usernames}
        done: set[str] = set()
        attempt = 0
        cursor = 0
        if setup.status != RESULT_SUCCESS:
            self._stopped = setup.status == RESULT_STOPPED
            done.update(self._usernames)
            self._log(self._stage_message(tr("批次准备"), setup))
            for round_number in range(1, self._spec.rounds + 1):
                for run_idx, unit in enumerate(self._usernames):
                    label = f"{unit} · 第 {round_number} 次"
                    skipped_entry = {
                        "prepare": ST_SKIPPED, "finish": ST_SKIPPED,
                        "username": "",
                        "scripts": {script.id: ST_SKIPPED for script in self._scripts},
                    }
                    summary["entries"][label] = skipped_entry
                    report.start_entry(label, "")
                    report.record_prepare(ST_SKIPPED)
                    for script in self._scripts:
                        self._emit_progress(
                            round_number, run_idx, label, script.id, ST_SKIPPED)
                        report.start_script(script.id, script.name)
                        report.end_script(ST_SKIPPED)
                    report.end_entry()

        while (len(done) < len(self._usernames)
               and not self._stopped and not self._aborted
               and not self._stop_check()):
            ready = [value for value in self._usernames
                     if value not in done and next_ready[value] <= time.monotonic()]
            if not ready:
                time.sleep(min(1.0, max(0.0, min(
                    next_ready[value] for value in self._usernames if value not in done
                ) - time.monotonic())))
                continue
            unit = next((value for value in self._usernames[cursor:]
                         if value in ready), ready[0])
            run_idx = self._usernames.index(unit)
            cursor = (run_idx + 1) % len(self._usernames)
            members = self._unit_members.get(unit, [])
            if not members:
                self._log(f"[批量] 单元 {unit} 无用户资料，跳过")
                done.add(unit)
                continue
            attempt += 1
            round_number = counts[unit] + 1
            label = f"{unit} · 第 {round_number} 次 · 尝试 {attempt}"
            self._log(f"[批量] {unit_key}={unit}，第 {round_number}/{self._spec.rounds} 次")
            # 属性单元各自推进轮次，没有全局轮屏障：这里只复位本单元的行，
            # 其它单元仍保留它们自己那一轮的结果。复位成「未执行」，本轮这次
            # 还没轮到的格子才不会挂上一轮的成功。
            for pending_script in self._scripts:
                self._emit_progress(
                    round_number, run_idx, unit, pending_script.id, ST_NOT_RUN)
            report.start_entry(label, "")
            entry: dict = {"prepare": ST_SKIPPED, "finish": ST_SKIPPED,
                           "username": "", "scripts": {}}
            summary["entries"][label] = entry
            last_conflict_user = ""
            try:
                eligible: list[str] = []
                checks_by_member: dict[str, dict[str, BatchCheckResult]] = {}
                for name in members:
                    checks: dict[str, BatchCheckResult] = {}
                    for script in self._scripts:
                        if self._is_skipped(name, script.id):
                            # 声明跳过：不加载 wf、不求值参数。成员的全部
                            # 任务都这样时，下面「无可执行任务」会自动成立。
                            checks[script.id] = BatchCheckResult(
                                status=RESULT_SKIPPED, message=_SKIP_REASON)
                            continue
                        planned_member = self._member_task_plan[
                            (name, script.id)]
                        checks[script.id] = self._check_script(
                            script, name, params=planned_member.params)
                    checks_by_member[name] = checks
                    if any(check.status == RESULT_SUCCESS
                           for check in checks.values()):
                        eligible.append(name)
                if not eligible:
                    all_declared_skipped = all(
                        check.status == RESULT_SKIPPED
                        for checks in checks_by_member.values()
                        for check in checks.values())
                    self._log(
                        f"[批量] {unit} 没有可执行任务"
                        "（已按用户声明跳过全部任务）"
                        if all_declared_skipped
                        else f"[批量] {unit} 内所有用户均无可执行任务")
                    done.add(unit)
                    for script in self._scripts:
                        statuses = [checks[script.id].status
                                    for checks in checks_by_member.values()]
                        status = (ST_FAILED if RESULT_FAILED in statuses
                                  else ST_SKIPPED)
                        entry["scripts"][script.id] = status
                        reasons = [checks[script.id].message
                                   for checks in checks_by_member.values()
                                   if checks[script.id].message]
                        reason = (reasons[0] if reasons else
                                  ("没有可执行用户" if not all_declared_skipped
                                   else _SKIP_REASON))
                        self._emit_progress(
                            round_number, run_idx, label, script.id, status,
                            reason)
                        report.start_script(script.id, script.name)
                        report.end_script(status, reason=reason)
                    report.record_prepare(ST_SKIPPED)
                    continue

                with ExitStack() as locks:
                    conflict_excluded: set[str] = set()
                    last_conflict_exc: AccessDeniedError | None = None
                    selected_lease = None
                    username = ""
                    select_failed_or_skipped = False
                    for _ in range(len(eligible) + 1):
                        available = [
                            name for name in eligible
                            if name not in conflict_excluded
                            and not is_user_resources_held(
                                name,
                                users_dir=self._session_manager._users_dir,
                                frozen_attributes=self._user_attributes.get(name),
                                exclusive_attrs=self._spec.exclusive_attrs,
                            )[0]
                        ]
                        if not available:
                            if last_conflict_exc is not None:
                                raise last_conflict_exc
                            conflict_candidate = next(
                                (n for n in eligible if n not in conflict_excluded),
                                eligible[0],
                            )
                            last_conflict_user = conflict_candidate
                            raise AccessDeniedError(
                                f"单元「{unit}」当前所有可执行成员均处于锁冲突状态"
                            )
                        selected = self._run_select_user(
                            run_idx, unit, available, batch_state, round_number,
                        )
                        if selected.state is not None:
                            batch_state = selected.state
                        if selected.status != RESULT_SUCCESS:
                            msg = selected.message or selected.status
                            self._log(f"[批量] {label} 用户选择: {msg}")
                            sel_ui = self._result_to_ui_status(selected.status)
                            entry["prepare"] = sel_ui
                            report.record_prepare(sel_ui)
                            for script in self._scripts:
                                entry["scripts"][script.id] = ST_SKIPPED
                                self._emit_progress(
                                    round_number, run_idx, label, script.id,
                                    ST_SKIPPED, msg,
                                )
                                report.start_script(script.id, script.name)
                                report.end_script(ST_SKIPPED, reason=msg)
                            if selected.status == RESULT_STOPPED:
                                self._stopped = True
                                done.add(unit)
                            elif selected.status == RESULT_SKIPPED:
                                counts[unit] += 1
                                if counts[unit] >= self._spec.rounds:
                                    done.add(unit)
                            else:
                                done.add(unit)
                            select_failed_or_skipped = True
                            break
                        candidate = selected.username
                        if candidate not in available:
                            raise ValueError(
                                f"用户选择流程 {self._spec.workflows.select_user!r} "
                                f"未返回本单元可执行用户名（得到 {candidate!r}，可用成员为 {available}）"
                            )
                        try:
                            selected_lease = acquire_user_resources(
                                candidate,
                                users_dir=self._session_manager._users_dir,
                                frozen_attributes=self._user_attributes.get(candidate),
                                exclusive_attrs=self._spec.exclusive_attrs,
                            )
                            username = candidate
                            break
                        except AccessDeniedError as exc:
                            conflict_excluded.add(candidate)
                            last_conflict_exc = exc
                            last_conflict_user = candidate
                            continue
                    if select_failed_or_skipped:
                        continue
                    if selected_lease is None or not username:
                        if last_conflict_exc is not None:
                            raise last_conflict_exc
                        raise AccessDeniedError(f"单元「{unit}」暂不可执行")
                    locks.callback(selected_lease.release)
                    locks.enter_context(selected_lease.authorized())

                    for script in self._scripts:
                        self._emit_progress(
                            round_number, run_idx, label, script.id, ST_PENDING)

                    if self._spec.workflows.prepare_item:
                        prepared = self._run_stage(
                            "prepare_item", self._spec.workflows.prepare_item,
                            run_idx, username, batch_state, round_number=round_number,
                        )
                        batch_state = prepared.state if prepared.state is not None else batch_state
                        entry["prepare"] = self._result_to_ui_status(prepared.status)
                        report.record_prepare(entry["prepare"])
                        if prepared.status != RESULT_SUCCESS:
                            self._log(self._stage_message(label, prepared))
                            for script in self._scripts:
                                entry["scripts"][script.id] = ST_SKIPPED
                                self._emit_progress(
                                    round_number, run_idx, label, script.id,
                                    ST_SKIPPED, prepared.message or ST_SKIPPED)
                            if prepared.status == RESULT_STOPPED:
                                self._stopped = True
                                done.add(unit)
                            elif prepared.status == RESULT_SKIPPED:
                                counts[unit] += 1
                                if counts[unit] >= self._spec.rounds:
                                    done.add(unit)
                            else:
                                done.add(unit)
                            self._recover_unattended(
                                run_idx, username, batch_state, pending=False)
                            continue
                    else:
                        prepared = BatchStageResult(status=RESULT_SUCCESS, state=batch_state)
                        entry["prepare"] = ST_SUCCESS
                        report.record_prepare(ST_SUCCESS)
                    deferrals[unit] = 0
                    entry["username"] = username
                    report.set_entry_username(username)
                    self.selected_task_plan.emit(run_idx, {
                        (run_idx, script.id): self._member_task_plan[(username, script.id)]
                        for script in self._scripts
                    })
                    session = self._session_manager.load(username)
                    for script_idx, script in enumerate(self._scripts):
                        if self._stop_check() or self._aborted:
                            if self._stop_check():
                                self._stopped = True
                            break
                        if self._is_skipped(username, script.id):
                            # 声明跳过：连可执行性检查都不做，直接记跳过；与用户
                            # 模式一致，不建任务历史。
                            entry["scripts"][script.id] = ST_SKIPPED
                            self._emit_progress(
                                round_number, run_idx, label, script.id,
                                ST_SKIPPED, _SKIP_REASON)
                            report.start_script(script.id, script.name)
                            report.end_script(ST_SKIPPED, reason=_SKIP_REASON)
                            self._log(
                                f"[批量] {label} → {script.name} "
                                f"跳过: {_SKIP_REASON}")
                            continue
                        planned = self._member_task_plan[(username, script.id)]
                        # 资格筛选只用于选角色；前一个脚本可能已经修改 Profile，
                        # 因此每个脚本执行前都要重新检查当前角色。
                        checked = self._check_script(
                            script, username, params=planned.params)
                        if checked.status != RESULT_SUCCESS:
                            status = self._result_to_ui_status(checked.status)
                            entry["scripts"][script.id] = status
                            reason = checked.message or checked.status
                            self._emit_progress(
                                round_number, run_idx, label, script.id, status,
                                reason)
                            report.start_script(script.id, script.name)
                            report.end_script(status, reason=reason)
                            self._log(
                                f"[批量] {label} → {script.name} "
                                f"{'跳过' if status == ST_SKIPPED else '检查失败'}: "
                                f"{reason}")
                            check_run = try_create_task_run(
                                username=username, task_id=script.id,
                                task_name=script.name, task_scope=script.scope,
                                params=copy.deepcopy(planned.params), source=self._ctx.history_source,
                                batch_run_id=batch_run_id,
                                record_history=self._ctx.record_history,
                                active_clock=self._active_clock,
                                repository=(batch_run.repository
                                            if batch_run is not None else None),
                                **self._task_history_target_kwargs(),
                            )
                            if check_run is not None:
                                try:
                                    check_run.finish(
                                        status=checked.status,
                                        error_message=reason,
                                    )
                                except Exception as history_exc:  # noqa: BLE001
                                    logger.warning(
                                        f"任务历史收尾失败，继续批量任务: {history_exc}")
                            continue
                        self._emit_progress(
                    round_number, run_idx, label, script.id, ST_RUNNING)
                        report.start_script(script.id, script.name)
                        task_started_at = datetime.now().astimezone()
                        task_run = try_create_task_run(
                            username=username, task_id=script.id,
                            task_name=script.name, task_scope=script.scope,
                            params=copy.deepcopy(planned.params), source=self._ctx.history_source,
                            batch_run_id=batch_run_id, started_at=task_started_at,
                            record_history=self._ctx.record_history,
                            active_clock=self._active_clock,
                            repository=(batch_run.repository
                                        if batch_run is not None else None),
                            **self._task_history_target_kwargs(),
                        )
                        try:
                            capture = (task_run.capture_logs()
                                       if task_run is not None else nullcontext())
                            with capture:
                                self._diagnostic_task_id = task_run.task_run_id if task_run is not None else ""
                                self._last_script_return_value = None
                                self._active_script_progress_ctx = (
                                    round_number,
                                    run_idx,
                                    batch_run.repository if batch_run is not None else None,
                                )
                                try:
                                    result = self._run_script(
                                        script, session, username,
                                        params=copy.deepcopy(planned.params),
                                    )
                                finally:
                                    self._active_script_progress_ctx = None
                                batch_stopped = self._stop_check()
                                task_stopped = self._task_was_stopped()
                                result, failure_msg = normalize_script_failure(
                                    result,
                                    self._last_script_return_value,
                                    stopped=(batch_stopped or task_stopped),
                                )
                                if failure_msg is None and not batch_stopped:
                                    self._session_manager.save(username, session)
                            if task_stopped:
                                self._task_stop_clear()
                            if batch_stopped:
                                self._stopped = True
                            if failure_msg is not None:
                                result_path = None
                                try:
                                    result_path = self._save_result(
                                        username, script, result, task_started_at)
                                except Exception as output_exc:  # noqa: BLE001
                                    logger.warning(f"批量失败结果保存失败: {output_exc}")
                                entry["scripts"][script.id] = ST_FAILED
                                report.end_script(ST_FAILED, result)
                                self._emit_progress(
                                    round_number, run_idx, label, script.id, ST_FAILED)
                                self._log(
                                    f"[批量] {label} → {script.name} 失败: {failure_msg}",
                                    "error",
                                )
                                finish_history_safely(
                                    task_run, context="批量任务",
                                    status="failed", result_path=result_path,
                                    error_message=failure_msg,
                                )
                                rec = self._recover_unattended(
                                    run_idx, username, batch_state,
                                    pending=script_idx + 1 < len(self._scripts))
                                if rec is not None:
                                    if rec.state is not None:
                                        batch_state = rec.state
                                    if rec.status != RESULT_SUCCESS:
                                        break
                                continue
                            script_ui_status = (
                                ST_STOPPED if (batch_stopped or task_stopped) else ST_SUCCESS)
                            entry["scripts"][script.id] = script_ui_status
                            report.end_script(script_ui_status, result)
                            self._emit_progress(
                        round_number, run_idx, label, script.id, script_ui_status)
                            self._log(
                                f"[批量] {label} → {script.name} "
                                + ("已停止" if batch_stopped
                                   else "已停止，继续下一项" if task_stopped else "完成"))
                            try:
                                result_path = self._save_result(
                                    username, script, result, task_started_at)
                            except Exception as output_exc:  # noqa: BLE001
                                result_path = None
                                logger.warning(
                                    f"批量结果保存失败，继续任务收尾: {output_exc}")
                                self._log(
                                    f"[批量] {label} → {script.name} "
                                    f"结果 JSON 保存失败: {output_exc}")
                            if task_run is not None:
                                try:
                                    task_run.finish(
                                        status=("stopped" if task_stopped
                                                else "interrupted" if batch_stopped
                                                else "completed"),
                                        result_path=result_path)
                                except Exception as history_exc:  # noqa: BLE001
                                    logger.warning(
                                        f"任务历史收尾失败，继续批量任务: {history_exc}")
                            if batch_stopped:
                                break
                        except ChannelFaultError as fault:
                            self._abort_channel_fault(
                                fault, report=report, label=label, script=script,
                                run_idx=run_idx, round_number=round_number,
                                attempt=script_idx + 1, task_run=task_run,
                                username=username, started_at=task_started_at)
                            break
                        except Exception as exc:  # noqa: BLE001
                            if isinstance(exc, WorkflowAbort):
                                logger.info(
                                    f"属性单元任务被无人值守中止: "
                                    f"{unit}/{script.id}: {exc}")
                            else:
                                logger.exception(
                                    f"属性单元任务失败: {unit}/{script.id}")
                            result_path = None
                            try:
                                result_path = self._save_result(
                                    username, script, {
                                        "error": str(exc),
                                        "exception_type": type(exc).__name__,
                                    }, task_started_at)
                            except Exception as output_exc:  # noqa: BLE001
                                logger.warning(f"批量失败结果保存失败: {output_exc}")
                            entry["scripts"][script.id] = ST_FAILED
                            report.end_script(ST_FAILED)
                            self._emit_progress(
                                round_number, run_idx, label, script.id, ST_FAILED)
                            self._log(f"[批量] {label} → {script.name} 失败: {exc}", "error")
                            if task_run is not None:
                                try:
                                    task_run.finish(
                                        status="failed", result_path=result_path,
                                        error_message=str(exc))
                                except Exception as history_exc:  # noqa: BLE001
                                    logger.warning(
                                        f"任务历史收尾失败，继续批量任务: {history_exc}")
                            rec = self._recover_unattended(
                                run_idx, username, batch_state,
                                pending=script_idx + 1 < len(self._scripts))
                            if rec is not None:
                                if rec.state is not None:
                                    batch_state = rec.state
                                if rec.status != RESULT_SUCCESS:
                                    break
                    if self._stopped or self._aborted:
                        report.finish_pending()
                    if self._stopped or self._aborted:
                        break
                    finished = self._run_stage(
                        "finish_item", self._spec.workflows.finish_item,
                        run_idx, username, batch_state,
                        {"prepare": prepared.status,
                         "scripts": {key: self._ui_status_to_result(value)
                                     for key, value in entry["scripts"].items()}},
                        round_number=round_number,
                    )
                    batch_state = finished.state if finished.state is not None else batch_state
                    entry["finish"] = self._result_to_ui_status(finished.status)
                    report.record_finish(entry["finish"])
                    if finished.status == RESULT_STOPPED:
                        self._stopped = True
                    elif finished.status != RESULT_SUCCESS:
                        self._log(self._stage_message(f"{label} 条目收尾", finished))
                    counts[unit] += 1
                    if counts[unit] >= self._spec.rounds:
                        done.add(unit)
            except AccessDeniedError as exc:
                reason = self._describe_user_conflict(
                    entry.get("username") or last_conflict_user, exc,
                )
                self._log(f"[批量] {unit} 暂不可执行: {reason}")
                entry["prepare"] = ST_SKIPPED
                entry["skip_reason"] = reason
                report.record_prepare(ST_SKIPPED)
                report.record_skip_reason(reason)
                deferrals[unit] += 1
                next_ready[unit] = time.monotonic() + 60
                if deferrals[unit] >= 30:
                    self._log(f"[批量] {unit} 连续 30 次无法取得用户锁，本次停止调度该单元", "warning")
                    for script in self._scripts:
                        entry["scripts"][script.id] = ST_SKIPPED
                        self._emit_progress(
                            round_number, run_idx, label, script.id, ST_SKIPPED)
                        report.start_script(script.id, script.name)
                        report.end_script(ST_SKIPPED)
                    done.add(unit)
            except Exception as exc:  # noqa: BLE001
                logger.exception(f"属性单元执行失败: {unit}")
                self._log(f"[批量] {unit} 执行失败: {exc}")
                entry["error"] = str(exc)
                report.record_error(str(exc))
                done.add(unit)
            finally:
                report.end_entry()

        self._stopped = self._stopped or self._stop_check()
        summary["stopped"] = self._stopped
        summary["aborted"] = self._aborted
        summary["channel_fault"] = self._channel_fault
        if setup.status == RESULT_SUCCESS and not self._stopped and not self._aborted:
            teardown = self._run_stage(
                "batch_teardown", self._spec.workflows.batch_teardown,
                -1, "", batch_state,
                {"stopped": self._stopped, "entries": summary["entries"]},
                round_number=self._spec.rounds)
            summary["lifecycle"]["batch_teardown"] = teardown.status
        report.end_batch(stopped=self._stopped)
        report_path = None
        try:
            report_path = report.write()
        except Exception as exc:  # noqa: BLE001
            logger.error(f"批量报告写入失败: {exc}")
            self._log(f"[批量] 报告写入失败（不影响执行结果）: {exc}", "warning")
        terminal_status, failed_count = self._compute_batch_outcome(
            summary, aborted=self._aborted, stopped=self._stopped,
        )
        self._final_user = ""
        summary["failed"] = failed_count
        summary["status"] = terminal_status
        summary["final_user"] = ""
        self._last_summary = summary
        self._terminal_status = terminal_status
        finish_history_safely(
            batch_run,
            context="批量",
            status=terminal_status,
            report_path=report_path,
            error_message=self._channel_fault if self._aborted else "",
        )
        self.finished_all.emit(summary)


    def _log(self, message: str, level: str = "info") -> None:
        """批量逐项消息：进批量页滚动区，同时写主日志。

        这些消息过去只 emit 到界面控件，任务结束后主日志里只剩「自动化结束」
        一行，事后无法追溯是哪个条目、第几次尝试、为什么被跳过或失败。
        级别由调用方显式给出，不让日志层按关键字猜。
        """
        try:
            getattr(logger, level, logger.info)(str(message))
        except Exception:  # noqa: BLE001 - 记日志失败不能影响批量执行
            pass
        self.log.emit(message)


    def _create_engine(
        self,
        *,
        username: str = "",
        task_id: str = "",
        task_name: str = "",
    ) -> WorkflowEngine:
        """创建新引擎（共享后端引用，每个脚本独立实例）"""
        ctx = self._ctx
        engine = build_device_engine(
            capture=ctx.capture,  # type: ignore[arg-type]
            ocr=ctx.ocr,  # type: ignore[arg-type]
            input_ctrl=ctx.input_ctrl,  # type: ignore[arg-type]
            layout=ctx.layout,  # type: ignore[arg-type]
            run_env=ctx.run_env,
            input_sim=ctx.input_sim,  # type: ignore[arg-type]
            delay_params=ctx.delay_params,
            android_apps=ctx.android_apps,
            android_device=ctx.android_device,
            window_left=ctx.window_left,
            window_top=ctx.window_top,
            stop_check=self._task_stop_check,
            pause_event=ctx.pause_event,
            unattended=self._unattended_active(),
            active_clock=self._active_clock,
        )
        # 生命周期与条目脚本必须复用宿主的主线程 UI broker；否则
        # pause/confirm 会退化为无法被 F10 关闭的系统原生阻塞框。
        engine._ui_callback = (
            self._unattended_ui_callback if self._unattended_active()
            else ctx.ui_callback)
        from types import SimpleNamespace
        engine.execution_target_snapshot = SimpleNamespace(
            id=ctx.target_id, kind=ctx.target_kind, display_name=ctx.target_label)
        engine.window_rebind_hook = ctx.window_rebind_hook
        if ctx.diagnostics is not None:
            engine.execution_scope = ctx.diagnostics.scope(
                task_run_id=self._diagnostic_task_id or ctx.task_run_id,
                batch_run_id=self._diagnostic_batch_id,
                target_scope=ctx.target_id,
                username=username,
                task_id=task_id,
                task_name=task_name,
                run_mode="batch",
                previous=engine.execution_scope)
        self._active_engine = engine
        return engine

    def rebind_target_window(self, window: dict) -> None:
        """运行/暂停期重定位窗口后同步批次上下文与当前引擎。"""
        left, top = window.get("left"), window.get("top")
        if left is not None and top is not None:
            self._ctx.window_left = int(left)
            self._ctx.window_top = int(top)
        engine = self._active_engine
        if engine is not None:
            engine.rebind_target_window(window)


    @staticmethod
    def _save_result(
        role: str, script: BatchScript, result: dict,
        started_at: datetime | None = None,
    ):
        """结果落盘 output/{role}/YYYY-MM/DD/，日期取任务启动时间。"""
        path = save_task_result(role, script.id, result, started_at=started_at)
        if path is not None:
            logger.info(f"批量结果已保存: {path}")
        return path
