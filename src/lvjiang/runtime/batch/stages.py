"""批量执行的生命周期与脚本阶段。

控制层只认标准结果协议：一个生命周期 wf / 业务 wf 的返回值要么符合
``status/message/state`` 形状，要么按协议错误中止整批——这里不解析 state 内的
任何业务字段，业务含义留给脚本自己。

本 mixin 的方法通过 ``self`` 使用编排器提供的状态与回调（引擎创建、消息推送、
结果落盘），不持有自己的连接或缓存。
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Mapping

from loguru import logger

from ...core.android.recovery import ChannelFaultError
from ...core.config.resolver import get_root_resolver
from ...i18n import tr
from ...workflows.errors import WorkflowAbort
from ...workflows.package import task_package_runtime_scope
from ...workflows.result_protocol import (
    RESULT_FAILED,
    RESULT_SKIPPED,
    RESULT_STOPPED,
    RESULT_SUCCESS,
    parse_workflow_return,
)
from ._host import _BatchMixinBase
from .models import (
    ST_FAILED,
    ST_PENDING,
    ST_RUNNING,
    ST_SKIPPED,
    ST_STOPPED,
    ST_SUCCESS,
    BatchCheckResult,
    BatchScript,
    BatchStageResult,
)


@dataclass(frozen=True)
class SelectUserResult:
    """编排层离线选人工作流返回结果。"""

    status: str = RESULT_SUCCESS
    username: str = ""
    message: str = ""
    state: dict | None = None
    returned: bool = True
    source: str = ""


def run_select_user_workflow(
    wf_name: str,
    *,
    unit_key: str,
    unit_value: str,
    unit_members: list[dict[str, Any]],
    unit_profile_keys: list[str],
    params: dict[str, Any] | None = None,
    batch_state: dict[str, Any] | None = None,
    batch_users: list[str] | None = None,
    batch_index: int = 0,
    batch_round: int = 0,
    batch_rounds: int = 1,
    users_dir: Path | None = None,
    user_attributes_snapshot: Mapping[str, Mapping[str, Any]] | None = None,
    input_sim: Any = None,
    delay_params: dict[str, Any] | None = None,
    android_apps: dict[str, Any] | None = None,
) -> SelectUserResult:
    """在调度器进程内无设备上下文离线执行选人工作流（绝不占用目标锁或车道）。"""
    from ...core.config import load_user_config
    from ...workflows.engine import WorkflowEngine
    from ...workflows.result_protocol import parse_workflow_return

    if not wf_name:
        return SelectUserResult(status=RESULT_FAILED, message="未配置选人流程")
    wf_path = get_root_resolver().resolve_read(f"workflows/{wf_name}")
    if wf_path is None:
        return SelectUserResult(
            status=RESULT_FAILED,
            message=f"选人工作流不存在: {wf_name}",
        )
    if input_sim is None or delay_params is None:
        user_cfg = load_user_config()
        if input_sim is None:
            input_sim = user_cfg.input_sim
        if delay_params is None:
            delay_params = user_cfg.delay_params
        if android_apps is None:
            android_apps = user_cfg.android_apps

    engine = WorkflowEngine(
        capture=None,
        ocr=None,
        input_ctrl=None,
        layout=None,
        input_sim=input_sim,
        delay_params=delay_params,
        android_apps=android_apps,
    )
    engine.session = {}
    engine.run_username = ""
    if users_dir is not None:
        engine.users_dir = users_dir
    engine.user_attributes_snapshot = copy.deepcopy(dict(user_attributes_snapshot or {}))

    working_state = copy.deepcopy(batch_state) if isinstance(batch_state, dict) else {}
    from ...workflows.metadata import metadata_for_script_config
    from ..task_params import normalize_parameter_values

    metadata, _warning = metadata_for_script_config(wf_path)
    variables: dict[str, Any] = normalize_parameter_values(
        list(metadata.get("parameters") or []),
        copy.deepcopy(params or {}),
    )
    variables.update({
        "batch_phase": "select_user",
        "batch_users": list(batch_users or []),
        "batch_index": batch_index,
        "batch_round": batch_round,
        "batch_rounds": batch_rounds,
        "batch_state": working_state,
        "batch_unit_key": unit_key,
        "batch_unit_value": unit_value,
        "batch_unit_profile_keys": list(unit_profile_keys),
        "batch_unit_members": copy.deepcopy(unit_members),
    })

    try:
        engine.execute(wf_path, initial_variables=variables)
    except Exception as exc:  # noqa: BLE001
        logger.error(f"离线选人流程异常 ({wf_name}): {exc}")
        return SelectUserResult(
            status=RESULT_FAILED,
            message=f"选人流程异常: {exc}",
            state=batch_state,
            source=str(wf_path),
        )

    parsed = parse_workflow_return(getattr(engine, "return_value", None))
    if not parsed.returned:
        return SelectUserResult(
            status=RESULT_FAILED,
            message=f"选人工作流 {wf_name!r} 未返回任何值",
            state=batch_state,
            returned=False,
            source=str(wf_path),
        )
    if parsed.protocol_error:
        return SelectUserResult(
            status=RESULT_FAILED,
            message=parsed.message,
            state=batch_state,
            source=str(wf_path),
        )
    data = parsed.data if isinstance(parsed.data, dict) else {}
    next_state = data.get("state", batch_state)
    if not isinstance(next_state, dict):
        next_state = batch_state
    chosen = data.get("username", "")
    if not isinstance(chosen, str):
        return SelectUserResult(
            status=RESULT_FAILED,
            message="选人流程返回了无效用户",
            state=next_state,
            source=str(wf_path),
        )
    return SelectUserResult(
        status=parsed.status,
        username=chosen,
        message=parsed.message,
        state=next_state,
        returned=True,
        source=str(wf_path),
    )


class StageExecutionMixin(_BatchMixinBase):
    """生命周期阶段与业务脚本的执行、协议校验与状态映射。"""

    @staticmethod
    def _normalize_stage_result(value, current_state: dict) -> BatchStageResult:
        """经统一协议校验 wf 返回值；不解析 state 内任何业务字段。"""
        parsed = parse_workflow_return(value)
        if not parsed.returned:
            return BatchStageResult(state=current_state, returned=False)
        if parsed.protocol_error:
            return BatchStageResult(
                status=RESULT_FAILED,
                message=parsed.message,
                state=current_state,
            )
        if parsed.data is None:
            return BatchStageResult(
                status=parsed.status,
                message=parsed.message,
                state=current_state,
            )
        state = parsed.data.get("state", current_state)
        username = parsed.data.get("username", "")
        if not isinstance(state, dict):
            return BatchStageResult(
                status=RESULT_FAILED,
                message=tr("生命周期 wf 的 state 必须是 dict"),
                state=current_state,
            )
        if not isinstance(username, str):
            return BatchStageResult(
                status=RESULT_FAILED, message=tr("生命周期 wf 返回了无效用户"),
                state=current_state)
        return BatchStageResult(
            status=parsed.status, message=parsed.message, state=state,
            username=username)


    @staticmethod
    def _normalize_check_result(value) -> BatchCheckResult:
        """校验业务 wf 的批量可执行性返回协议。"""
        if not isinstance(value, dict):
            return BatchCheckResult(
                status=RESULT_FAILED,
                message=tr("批量可执行性子过程必须返回 dict"),
            )
        status = value.get("status", RESULT_SUCCESS)
        message = value.get("message", "")
        if status not in {RESULT_SUCCESS, RESULT_SKIPPED}:
            return BatchCheckResult(
                status=RESULT_FAILED,
                message=f"批量可执行性子过程返回了未知 status: {status!r}",
            )
        if not isinstance(message, str):
            message = str(message)
        return BatchCheckResult(status=status, message=message)


    @staticmethod
    def _result_to_ui_status(status: str) -> str:
        return {
            RESULT_SUCCESS: ST_SUCCESS,
            RESULT_SKIPPED: ST_SKIPPED,
            RESULT_FAILED: ST_FAILED,
            RESULT_STOPPED: ST_STOPPED,
        }.get(status, ST_FAILED)


    @staticmethod
    def _ui_status_to_result(status: str) -> str:
        return {
            ST_SUCCESS: RESULT_SUCCESS,
            ST_FAILED: RESULT_FAILED,
            ST_SKIPPED: RESULT_SKIPPED,
            ST_STOPPED: RESULT_STOPPED,
            ST_PENDING: "pending",
            ST_RUNNING: "running",
        }.get(status, RESULT_FAILED)


    def _describe_user_conflict(self, username: str, exc: Exception) -> str:
        """把用户锁冲突补成「哪个用户 · 哪个目标 · 哪个运行实例」。

        用户锁是进程级的，本身不知道目标，所以具体占用情况必须问宿主的
        RunManager。拿不到时退回异常原文，绝不编一个目标名出来。
        """
        detail = str(exc)
        describer = self._ctx.user_conflict_describer
        if describer is None or not username:
            return detail
        try:
            extra = describer(username)
        except Exception as describe_exc:  # noqa: BLE001
            logger.debug(f"查询用户锁占用情况失败: {describe_exc}")
            return detail
        return f"{detail}（{extra}）" if extra else detail


    @staticmethod
    def _stage_message(label: str, result: BatchStageResult) -> str:
        text = result.message or result.status
        return f"[批量] {label}: {text}"

    def _unit_profile_key_candidates(self) -> list[str]:
        """本次勾选任务声明的属性单元选人键候选：按任务顺序、去重保序。

        这是**候选**而不是结论：条目准备工作流拿到它以后由用户选一个（默认
        第一个），所以这里不做冲突判断——一个组同时勾了声明不同键的任务时，
        两个键都出现在下拉框里。
        """
        keys: list[str] = []
        for script in self._spec.scripts:
            for key in script.unit_profile_keys:
                if key and key not in keys:
                    keys.append(key)
        return keys


    def _run_select_user(
        self,
        run_idx: int,
        unit: str,
        available_members: list[str],
        batch_state: dict,
        round_number: int,
    ) -> SelectUserResult:
        """在调度器进程内离线执行 ``select_user`` 选人流程（不占设备与锁）。"""
        unit_members = [
            {
                "username": name,
                "attributes": copy.deepcopy(self._user_attributes.get(name, {})),
            }
            for name in available_members
        ]
        return run_select_user_workflow(
            self._spec.workflows.select_user,
            unit_key=self._spec.execution_unit_key,
            unit_value=unit,
            unit_members=unit_members,
            unit_profile_keys=self._unit_profile_key_candidates(),
            params=self._lifecycle_params.get("select_user", {}),
            batch_state=batch_state,
            batch_users=list(self._usernames),
            batch_index=run_idx,
            batch_round=round_number,
            batch_rounds=self._spec.rounds,
            users_dir=self._session_manager._users_dir,
            user_attributes_snapshot=self._user_attributes,
            input_sim=self._ctx.input_sim,
            delay_params=self._ctx.delay_params,
            android_apps=self._ctx.android_apps,
        )

    def _run_stage(
        self,
        phase: str,
        wf_name: str,
        run_idx: int,
        username: str,
        batch_state: dict,
        item_result: dict | None = None,
        round_number: int = 0,
        extra_variables: dict | None = None,
    ) -> BatchStageResult:
        """执行一个生命周期 wf，并统一校验其返回协议。"""
        if not wf_name:
            return BatchStageResult(state=batch_state)
        wf_path = get_root_resolver().resolve_read(f"workflows/{wf_name}")
        if wf_path is None:
            return BatchStageResult(
                status=RESULT_FAILED,
                message=f"工作流不存在: {wf_name}",
                state=batch_state,
            )

        engine = self._create_engine(
            username=username,
            task_id=phase,
            task_name=phase,
        )
        engine.session = {}
        engine.run_username = username
        engine.users_dir = self._session_manager._users_dir
        engine.user_attributes_snapshot = copy.deepcopy(self._user_attributes)

        # 每阶段获得独立工作副本；只有返回协议中的 state 会被调用方提交。
        # 控制层不读取 state 内部的任何业务字段。
        working_state = copy.deepcopy(batch_state)
        variables: dict = copy.deepcopy(self._lifecycle_params.get(phase, {}))
        variables.update({
            "batch_phase": phase,
            "batch_users": list(self._usernames),
            "batch_index": run_idx,
            "batch_round": round_number,
            "batch_rounds": self._spec.rounds,
            "batch_state": working_state,
            "batch_item_result": item_result or {},
        })
        if username:
            variables["batch_selected_username"] = username
        if extra_variables:
            variables.update(copy.deepcopy(extra_variables))

        try:
            self._task_stop_clear()
            engine.execute(wf_path, initial_variables=variables)
            result = self._normalize_stage_result(engine.return_value, batch_state)
            if not result.returned:
                if self._stop_check():
                    # 停止请求让 _exec_body 提前 return，wf 没机会走到它的 return；
                    # 这是用户按了停止，不是 wf 违反返回协议，不能报成协议错误。
                    result = replace(
                        result, status=RESULT_STOPPED,
                        message=tr("执行被停止"))
                elif self._task_stop_check():
                    # 弹窗「停止任务」只结束当前阶段，批次继续下一项。
                    result = replace(
                        result, status=RESULT_SKIPPED,
                        message=tr("用户结束当前任务，继续下一项"))
            return replace(result, source=str(wf_path))
        except ChannelFaultError:
            raise
        except WorkflowAbort as e:
            # 无人值守改道，不是阶段 wf 出错。按失败记账（这条目不重试，直接
            # 跳到下一个），但日志级别和文案都不该把预期分支说成异常。
            logger.info(
                f"批量阶段被无人值守中止 ({phase}, "
                f"{username or 'batch'}): {e}")
            self._unattended_hit = ""
            return BatchStageResult(
                status=RESULT_FAILED,
                message=f"无人值守中止: {e}",
                state=batch_state,
            )
        except Exception as e:
            logger.error(
                f"批量阶段失败 ({phase}, "
                f"{username or 'batch'}): {e}")
            return BatchStageResult(
                status=RESULT_FAILED,
                message=f"工作流异常: {e}",
                state=batch_state,
            )


    def _check_script(
        self,
        script: BatchScript,
        username: str,
        *,
        params: dict,
    ) -> BatchCheckResult:
        """调用业务 wf 元数据声明的批量可执行性子过程。

        只加载 def/import，不执行 wf 顶层正文。未声明 ``batch_check`` 的任务
        保持原行为；声明错误或检查异常按该任务检查失败处理，避免带病执行。
        """
        if not script.batch_check:
            return BatchCheckResult()
        if not script.wf_file or script.class_name:
            return BatchCheckResult(
                status=RESULT_FAILED,
                message=tr("批量可执行性检查只支持 DSL 工作流"),
            )

        from ...workflows.discovery import resolve_workflow_path
        wf_path, _resolved = resolve_workflow_path(script.wf_file, script.id)
        if wf_path is None:
            return BatchCheckResult(
                status=RESULT_FAILED,
                message=f"工作流文件不存在: {script.wf_file}",
            )

        engine = self._create_engine(
            username=username,
            task_id=script.id,
            task_name=script.name,
        )
        engine.session = {}
        engine.run_username = username
        engine.users_dir = self._session_manager._users_dir
        engine.user_attributes_snapshot = copy.deepcopy(self._user_attributes)
        engine.workflow_config_snapshot = copy.deepcopy(
            self._dedicated_configs.get((username or "", script.id), self._workflow_configs.get(script.id, {})))
        try:
            self._task_stop_clear()
            # 独立任务包（同级 manifest.yaml）的私有场景与布局不在全局布局里，
            # load_subcalls 的两道静态校验会拿全局布局比对，直接报「场景未绑定任何
            # 坐标」。与 _execute_dsl / validate_only 同口径：先进包作用域再加载。
            prev_layout = engine._layout
            with task_package_runtime_scope(wf_path, prev_layout) as active_layout:
                engine._layout = active_layout
                try:
                    engine.load_subcalls(wf_path)
                    value = engine.call_subcall(
                        script.batch_check, [copy.deepcopy(params)])
                finally:
                    engine._layout = prev_layout
            return self._normalize_check_result(value)
        except ChannelFaultError:
            raise
        except Exception as exc:  # noqa: BLE001 — 单个任务的检查不得拖垮整批
            logger.error(
                f"批量可执行性检查失败 ({username}/{script.id}): {exc}")
            return BatchCheckResult(
                status=RESULT_FAILED,
                message=f"可执行性检查异常: {exc}",
            )


    def _run_script(self, script: BatchScript, session: dict,
                    username: str | None, *, params: dict | None = None,
                    round_number: int = 0, run_idx: int = -1,
                    repository: Any = None) -> dict:
        """执行单个脚本，返回 collect 结果

        参数由批量启动时生成的执行计划传入，运行过程中不回读配置。
        用户信息由批量层显式传递（username）：引擎绑定 run_username 与
        save_fn，全程不读全局 active user。
        """
        try:
            engine = self._create_engine(
                username=username or "",
                task_id=script.id,
                task_name=script.name,
            )
        finally:
            self._diagnostic_task_id = ""
        self._task_stop_clear()
        engine.session = session
        engine.run_username = username or ""
        engine.users_dir = self._session_manager._users_dir
        engine.user_attributes_snapshot = copy.deepcopy(self._user_attributes)
        engine.workflow_config_snapshot = copy.deepcopy(
            self._dedicated_configs.get((username or "", script.id), self._workflow_configs.get(script.id, {})))
        if username:
            engine._save_callback = self._session_manager.save_fn(username, session)

        # 正常批量执行总会传入启动时冻结的参数；直接调用时按空参数执行。
        if params is None:
            params = {}

        self._last_script_return_value = None
        pending_ctx = (
            self._active_script_progress_ctx
            if hasattr(self, "_active_script_progress_ctx")
            else None
        )
        if pending_ctx is not None:
            p_round, p_idx, p_repo = pending_ctx
            if round_number == 0:
                round_number = p_round
            if run_idx == -1:
                run_idx = p_idx
            if repository is None:
                repository = p_repo

        def _begin_task_progress(provides: Any) -> None:
            provides_set = frozenset(str(x) for x in (provides or ()) if x)
            provides_progress = "progress" in provides_set
            estimate = None
            if not provides_progress and script.id:
                from ...core.history.daily import try_estimate_task_duration
                estimate = try_estimate_task_duration(
                    script.id,
                    environment=self._ctx.run_env,
                    repository=repository,
                )
            self._active_task_progress: dict[str, Any] | None = {
                "round_number": round_number,
                "run_idx": run_idx,
                "script_id": script.id,
                "script_name": script.name,
                "provides_progress": provides_progress,
                "started_monotonic": self._active_clock.active_time(),
                "estimate": estimate,
                "latest_progress": None,
            }
            if hasattr(engine, "set_progress_callback"):
                engine.set_progress_callback(self._on_engine_task_progress)
            r_no, r_idx, s_id, s_name, view = self.current_task_progress()
            self._emit_task_progress(
                round_number=r_no, run_idx=r_idx,
                script_id=s_id, script_name=s_name, view=view,
            )

        def _end_task_progress() -> None:
            if hasattr(engine, "set_progress_callback"):
                engine.set_progress_callback(None)
            self._active_task_progress = None
            self._emit_task_progress(
                round_number=round_number, run_idx=run_idx,
                script_id=script.id, script_name=script.name, view=None,
            )

        if script.class_name:
            from ..execution import instantiate_class_workflow
            ctx = self._ctx
            wf_instance = instantiate_class_workflow(
                script.class_name,
                capture=ctx.capture,
                ocr=ctx.ocr,
                input_ctrl=ctx.input_ctrl,
                layout=ctx.layout,
                input_sim=ctx.input_sim,
                delay_params=ctx.delay_params,
                window_left=ctx.window_left,
                window_top=ctx.window_top,
                stop_check=self._task_stop_check,
                pause_event=ctx.pause_event,
            )
            _begin_task_progress(getattr(wf_instance, "PROVIDES", ()))
            try:
                result = engine.execute(wf_instance, initial_variables=params)
                self._last_script_return_value = getattr(engine, "return_value", None)
                return result
            finally:
                _end_task_progress()

        # DSL 工作流。批量页的候选快照可能滞后于脚本发现（升级迁移、
        # 「脚本配置」改动），所以和日常页一样按 id 自愈一次再判缺失。
        from ...workflows.discovery import resolve_workflow_path
        from ...workflows.metadata import parse_metadata_file
        wf_path, _resolved = resolve_workflow_path(script.wf_file, script.id)
        if wf_path is None:
            raise FileNotFoundError(f"工作流文件不存在: {script.wf_file}")
        try:
            wf_meta = parse_metadata_file(wf_path)
            wf_provides = wf_meta.get("provides", ())
        except Exception:  # noqa: BLE001
            wf_provides = ()
        _begin_task_progress(wf_provides)
        try:
            result = engine.execute(wf_path, initial_variables=params)
            self._last_script_return_value = getattr(engine, "return_value", None)
            return result
        finally:
            _end_task_progress()
