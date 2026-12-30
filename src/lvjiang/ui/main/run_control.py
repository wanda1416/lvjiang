"""运行控制混入类 - 用户/布局选择器、启停控制、工作流通用执行"""

import copy
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from loguru import logger
from PyQt6.QtWidgets import QMessageBox, QWidget

from ...i18n import tr
from ...runtime.execution import (
    ExecutionGate,
    ExecutionRequest,
    GateDenial,
    RunOwner,
    build_device_engine,
    finish_history_safely,
    instantiate_class_workflow,
    normalize_script_failure,
    resolve_effective_params,
    resolve_target_lock_key,
    resolve_window_offset,
    save_task_result,
)
from ...workflows.engine import WorkflowEngine
from ..execution.feedback import (
    apply_idle_start,
    idle_start_state,
    report_start_failure,
    show_running_feedback,
)
from ..widgets.button_styles import apply_execution_button_style
from .execution_access import guarded_finish
from .run_android_recovery import _AndroidRecoveryMixin
from .run_selectors import _RunSelectorsMixin
from .run_worker import (
    WorkflowWorker,
    _AcknowledgedPauseEvent,
    _prepare_modeless_dialog,
    _show_modeless_dialog,
    _StreamRecheckBridge,
    _to_history_snapshot,
    _UIHelper,
    other_task_running_label,
    submission_intercepts,
)
from .run_worker import (
    _PauseMessageBox as _PauseMessageBox,
)

if TYPE_CHECKING:
    from ..batch import BatchTab

from .run_constants import (
    LOCK_REASON_PLAN as LOCK_REASON_PLAN,
)
from .run_constants import (
    PLAN_CUSTOM_LABEL as PLAN_CUSTOM_LABEL,
)
from .run_constants import (
    STATE_PAUSING as STATE_PAUSING,
)
from .run_constants import (
    STATE_PLAN_UNSUPPORTED as STATE_PLAN_UNSUPPORTED,
)
from .run_constants import (
    STATE_START_DENIED as STATE_START_DENIED,
)
from .run_constants import (
    STATE_STOPPING as STATE_STOPPING,
)
from .run_constants import (
    STATE_WAITING_TARGET as STATE_WAITING_TARGET,
)


class RunControlMixin(_RunSelectorsMixin, _AndroidRecoveryMixin):
    """运行控制混入类

    依赖主类提供:
        _user_manager, _session_manager, _layout_manager, _target_window,
        _running, _stop_requested, _capture, _ocr, _input, _overlay,
        user_combo, layout_combo, workflow_combo, btn_run_workflow,
        _param_panel, log_text, statusBar()
    """


    # 运行态属性的类级兜底：实例赋值前直接访问也有明确默认值
    _current_engine = None      # type: ignore[assignment]  # 运行中的 WorkflowEngine（_execute_workflow 赋值）
    _ui_helper = None           # 工作流交互对话框 helper（运行期注入）
    #: 空闲重建画面流的工作桥；None 表示当前没有重建在跑。
    _stream_recheck_bridge: _StreamRecheckBridge | None = None
    #: 通道横幅当前归属的目标；None 表示没有显示。
    _adb_banner_target_id: str | None = None
    _param_panel = None         # 参数面板（MainWindow._setup_ui 构建）
    _left_tabs = None           # 左侧页签（MainWindow._setup_ui 构建）
    _batch_tab: "BatchTab | None" = None  # 批量执行 Tab（MainWindow._build_left_tabs 构建）
    _run_state = "idle"         # idle / running / pausing / paused / stopping
    _pause_event: threading.Event | None = None  # 暂停事件：set=运行，clear=暂停阻塞
    _stop_confirm_pending = False  # 异步停止确认期间防止重复请求及暂停热键抢跑
    _stop_confirmation_dialog: Any = None
    # 进入方案前暂存的自定义组合 (图库, 环境 key, 布局)；切回自定义时还原
    _custom_context: tuple[str, Any, str] | None = None
    _auxiliary_activity_probes: dict[int, tuple[object, Any]] | None = None
    _resume_blocked_dialog: Any = None
    _progress_tick_timer: Any = None
    _task_progress_strip: Any = None
    run_progress_updated: Any = None

    if TYPE_CHECKING:
        def _update_target_progress_cells(self) -> None: ...
        def _apply_tray_state(self) -> None: ...

    @property
    def _running(self) -> bool:
        """当前查看目标是否有运行实例。"""
        manager = getattr(self, "_run_manager", None)
        registry = getattr(self, "_execution_targets", None)
        target_id = registry.active_target_id if registry is not None else None
        if manager is not None and target_id:
            return manager.run_for_target(target_id) is not None
        return self._run_state != 'idle'

    def is_target_actively_driving(self, target_id: str | None) -> bool:
        """目标是否有非暂停状态的运行实例正在活跃驱动。"""
        manager = self._run_manager if hasattr(self, "_run_manager") else None
        if manager is not None:
            if not target_id:
                return False
            run_context = manager.run_for_target(target_id)
            return run_context is not None and run_context.state.value != "paused"
        state = self._run_state if hasattr(self, "_run_state") else "idle"
        return bool(self._running) and state != "paused"

    @property
    def is_actively_driving(self) -> bool:
        """当前查看目标是否正在活跃驱动（已暂停返回 False）。"""
        registry = self._execution_targets if hasattr(self, "_execution_targets") else None
        target_id = registry.active_target_id if registry is not None else None
        if target_id:
            return self.is_target_actively_driving(target_id)
        state = self._run_state if hasattr(self, "_run_state") else "idle"
        return bool(self._running) and state != "paused"

    def can_borrow_paused_user(self, username: str) -> bool:
        """暂停期间同进程调试入口是否可以借用该用户已持有的占用。"""
        if not username:
            return False
        manager = self._run_manager if hasattr(self, "_run_manager") else None
        if manager is None:
            return False
        runs = manager.all_runs()
        if not any(run.state.value == "paused" for run in runs):
            return False
        for run in runs:
            if run.state.value != "paused" and (
                run.username == username or bool(run.metadata.get("batch"))
            ):
                return False
        return True

    def register_auxiliary_activity_probe(self, owner: object, probe: Any) -> None:
        """注册辅助渠道（脚本测试/工作台/录制）的活动检测回调。"""
        probes = self._auxiliary_activity_probes
        if probes is None:
            probes = {}
            self._auxiliary_activity_probes = probes
        probes[id(owner)] = (owner, probe)

    def unregister_auxiliary_activity_probe(self, owner: object) -> None:
        """注销辅助渠道的活动检测回调。"""
        probes = self._auxiliary_activity_probes
        if probes is not None:
            probes.pop(id(owner), None)

    def _get_execution_gate(self) -> ExecutionGate:
        gate = getattr(self, "_execution_gate", None)
        if gate is None:
            gate = ExecutionGate(parallel_enabled=True, lv1_check=None)
            self._execution_gate = gate
        return gate

    def has_active_auxiliary_task(self) -> bool:
        """是否有辅助渠道任务/录制正在运行。"""
        gate = getattr(self, "_execution_gate", None)
        if gate is not None and gate.has_active_auxiliary():
            return True
        probes = self._auxiliary_activity_probes
        if not probes:
            return False
        from PyQt6 import sip
        from PyQt6.QtCore import QObject

        stale: list[int] = []
        active = False
        for key, (owner, probe) in list(probes.items()):
            if isinstance(owner, QObject) and sip.isdeleted(owner):
                stale.append(key)
                continue
            try:
                if probe():
                    active = True
                    break
            except RuntimeError:
                stale.append(key)
        for key in stale:
            probes.pop(key, None)
        return active

    def _project_run_context_for_target(self, target_id: str | None) -> None:
        """把目标对应的运行实例投影到迁移期单任务 UI 字段。"""
        run_context = (
            self._run_manager.run_for_target(target_id) if target_id else None
        )
        self._current_run_context = run_context
        if run_context is None:
            self._current_worker = None
            self._current_engine = None
            self._execution_lease = None
            self._ui_helper = None
            self._pause_event = None
            self._stop_requested = False
            self._run_state = "idle"
            self._running_target_id = None
            self._running_target_snapshot = None
            return
        self._current_worker = run_context.worker
        self._current_engine = run_context.engine
        self._execution_lease = run_context.lease
        self._ui_helper = run_context.ui_helper
        self._pause_event = cast(Any, run_context.pause_event)
        self._stop_requested = run_context.stop_event.is_set()
        self._run_state = run_context.state.value
        self._running_target_id = run_context.target_id
        self._running_target_snapshot = run_context.target_snapshot

    def _sync_projected_run_state(self, run_context, state_value: str) -> None:
        """仅当目标仍是当前查看目标时同步 _run_state 与运行按钮，避免后台目标污染投影。"""
        if run_context is None or run_context is not getattr(self, "_current_run_context", None):
            return
        self._run_state = state_value
        refresh = getattr(self, "_refresh_run_button", None)
        if callable(refresh) and (
            getattr(self, "_user_config", None) is not None
            or getattr(refresh, "__func__", None) is not RunControlMixin._refresh_run_button
        ):
            refresh()

    def _capture_launch_draft(self, target_id: str | None) -> None:
        target = self._execution_targets.get(target_id)
        if target is None:
            return
        save_params = getattr(self, "_save_displayed_params", None)
        if callable(save_params):
            save_params()
        from .execution_targets import LaunchDraft
        selector = getattr(self, "_daily_execution_user_selector", None)
        username = selector.combo.currentData() if selector is not None else None
        flow_cfg = self._get_selected_flow_config()
        parameters: dict[str, Any] = {}
        if flow_cfg and flow_cfg.get("scope", "daily") == "daily":
            parameters = self._collect_displayed_params(
                flow_cfg.get("parameters", []))
        target.launch_draft = LaunchDraft(
            username=str(username) if username is not None else None,
            workflow_id=str(self.workflow_combo.currentData() or ""),
            environment=str(self._env_combo.currentData() or ""),
            layout=str(self.layout_combo.currentData() or ""),
            plan_id=str(self.plan_combo.currentData() or ""),
            reference_space=str(self.reference_space_combo.currentData() or ""),
            parameters=parameters,
        )

    @staticmethod
    def _set_combo_data(combo, value) -> None:
        index = combo.findData(value)
        if index >= 0:
            combo.setCurrentIndex(index)

    def _restore_launch_draft(self, target_id: str, draft_override=None) -> None:
        target = self._execution_targets.get(target_id)
        draft = draft_override or (target.launch_draft if target is not None else None)
        if draft is None:
            return
        selector = getattr(self, "_daily_execution_user_selector", None)
        controls = (
            self.plan_combo, self.reference_space_combo, self._env_combo,
            self.layout_combo, self.workflow_combo,
        )
        for control in controls:
            control.blockSignals(True)
        if selector is not None:
            selector.combo.blockSignals(True)
        try:
            self._set_combo_data(self.plan_combo, draft.plan_id)
            if draft.reference_space:
                index = self.reference_space_combo.findData(draft.reference_space)
                if index >= 0:
                    self.reference_space_combo.setCurrentIndex(index)
            self._set_combo_data(self._env_combo, draft.environment)
            self._set_combo_data(self.layout_combo, draft.layout)
            self._set_combo_data(self.workflow_combo, draft.workflow_id)
            if selector is not None:
                self._set_combo_data(selector.combo, draft.username)
        finally:
            for control in controls:
                control.blockSignals(False)
            if selector is not None:
                selector.combo.blockSignals(False)
        # 草稿可能带着另一个环境（手机 ↔ 端游）。候选集必须先按它重建，
        # 再让参数面板按新脚本绘制，日常下拉、分组、批量页和参数面板才是
        # 同一份事实。上面屏蔽了环境信号，这里不补就只剩参数面板会跟着变。
        self._sync_task_views_to_env(draft.workflow_id or None)
        flow_cfg = self._get_selected_flow_config()
        self._displayed_script_id = flow_cfg["id"] if flow_cfg else None
        for name in ("reference_space_combo", "_env_combo", "layout_combo"):
            setter = getattr(getattr(self, name, None), "set_locked", None)
            if setter is not None:
                setter(LOCK_REASON_PLAN, bool(draft.plan_id))
        self._rebuild_param_panel()
        from ...core.config.wf_configs import TRANSIENT_ID_PREFIX
        if draft_override is not None or (
            flow_cfg is not None
            and str(flow_cfg.get("id") or "").startswith(TRANSIENT_ID_PREFIX)
        ):
            self._apply_launch_draft_parameters(draft.parameters)

    def _apply_launch_draft_parameters(self, values: dict[str, Any]) -> None:
        """把草稿参数应用到参数面板。"""
        if not values:
            return
        form = getattr(self, "_effective_param_form", None)
        if form is None:
            return
        form.set_values(values)
        self._refresh_param_visibility()

    # ─── 自动化状态管理 ────────────────────────────────────

    def _begin_automation(
        self, name: str, *, username: str | None = None,
        execution_scope: str = "daily",
        check_device_busy: bool = True, owner: RunOwner | None = None,
        exclusive_attrs: tuple[str, ...] = (),
    ) -> bool:
        """开始自动化，返回是否成功。若已有自动化在运行则拒绝。"""
        hk = self._user_config.hotkeys
        self._last_start_denial = ""
        if (
            self._running
            or (self._current_worker is not None and self._current_worker.isRunning())
        ):
            self._last_start_denial = "busy"
            self.append_log(self._hotkey_status(
                tr("[拒绝] 已有自动化在运行中，请等待结束"),
                (hk.stop, tr("停止"))))
            self.statusBar().showMessage(self._hotkey_status(
                tr("自动化运行中"), (hk.stop, tr("停止"))))
            logger.warning(f"拒绝启动 {name}：已有自动化在运行")
            return False
        has_aux = getattr(self, "has_active_auxiliary_task", None)
        if callable(has_aux) and has_aux():
            self._last_start_denial = "busy"
            message = tr("请先结束正在运行的调试或录制任务")
            self.append_log(f"[拒绝] {message}")
            self.statusBar().showMessage(message)
            report_start_failure(self, message, execution_scope)
            return False
        target = self._current_execution_target()
        if target is not None and target.kind == "windows" and target.window:
            # hwnd 是窗口身份，坐标原点可能在连接后被用户拖动；冻结运行快照前
            # 必须刷新一次，不能把“已连接”误解成矩形永远不变。
            if not self._refresh_window_rect(target.window):
                target.status = "offline"
                self._red_box_flash_timer.stop()
                self._overlay.hide_border()
                from ...core.app_controller import remove_connected_target
                remove_connected_target(target.id)
                self._refresh_execution_targets_ui()
                self._sync_active_target_compat()
                self._refresh_run_button()
                message = tr("窗口已消失或句柄失效，请重新连接")
                self.statusBar().showMessage(message)
                self.append_log(
                    tr("[启动失败] {name}：{message}").format(
                        name=target.display_name, message=message))
                report_start_failure(self, message, execution_scope)
                return False
            target.width = int(target.window.get("width") or 0)
            target.height = int(target.window.get("height") or 0)
            self._target_window = target.window
        admin_error = self._plan_admin_requirement_error()
        if admin_error:
            self.statusBar().showMessage(admin_error)
            self._show_workflow_start_error(admin_error, scope=execution_scope)
            return False
        aspect_error = self._layout_aspect_error()
        if aspect_error:
            self.statusBar().showMessage(aspect_error)
            self._show_workflow_start_error(aspect_error, scope=execution_scope)
            return False
        if target is None:
            self._last_start_denial = "target_unavailable"
            self._show_workflow_start_error(tr("当前没有可执行目标"), scope=execution_scope)
            return False
        # 设备执行占用是启动成败的硬前提：统一经无 UI ExecutionGate 按
        # target_lease → user_lease 顺序获取（覆盖 ADB 与 Windows 前后台锁），
        # 再探测手机端执行占用。任一步失败都立即释放门禁租约。
        run_username = str(
            getattr(self, "_execution_username_snapshot", "") or ""
            if username is None else username)
        existing_user_lease = getattr(self, "_execution_lease", None)
        target_lock_key = resolve_target_lock_key(
            target.kind,
            getattr(target, "id", "") or "",
            background_mode=bool(getattr(target.input_ctrl, "background_mode", False)),
            window=getattr(target, "window", None),
        )
        gate = RunControlMixin._get_execution_gate(self)
        session_mgr = (
            self._session_manager if hasattr(self, "_session_manager") else None
        )
        users_dir = getattr(session_mgr, "_users_dir", None) if session_mgr is not None else None
        gate_req = ExecutionRequest(
            kind="batch" if execution_scope == "batch" else "task",
            target_id=getattr(target, "id", "") or "",
            username=run_username,
            mode="production",
            source="direct",
            busy_policy="reject",
            target_kind=target.kind,
            target_label=getattr(target, "display_name", "") or getattr(target, "id", ""),
            target_lock_key=target_lock_key,
            users_dir=users_dir,
            exclusive_attrs=tuple(exclusive_attrs),
            label=name,
        )
        gate_decision, gate_lease = gate.try_acquire(
            gate_req,
            acquire_user_lock=bool(run_username and existing_user_lease is None),
        )
        if not gate_decision.allowed or gate_lease is None:
            if gate_decision.denial_code in {
                GateDenial.TARGET_BUSY, GateDenial.USER_BUSY, GateDenial.PARALLEL_DISABLED,
            }:
                self._last_start_denial = "busy"
            if gate_decision.denial_code == GateDenial.USER_BUSY:
                self.append_log(f"[拒绝] {gate_decision.reason}")
                report_start_failure(self, gate_decision.reason, execution_scope)
                show_busy = getattr(self, "_show_user_execution_busy", None)
                if callable(show_busy):
                    show_busy(gate_decision.reason)
            elif gate_decision.denial_code == GateDenial.TARGET_BUSY:
                self._notify_device_busy(gate_decision.reason)
                report_start_failure(self, gate_decision.reason, execution_scope)
            else:
                self.append_log(f"[拒绝] {gate_decision.reason}")
                self.statusBar().showMessage(gate_decision.reason)
                report_start_failure(self, gate_decision.reason, execution_scope)
            return False
        device_busy = self.device_execution_busy() if check_device_busy else ""
        if device_busy:
            self._last_start_denial = "busy"
            gate.release(gate_lease.lease_id)
            self._notify_device_busy(device_busy)
            report_start_failure(self, device_busy, execution_scope)
            return False
        target_snapshot = target.snapshot()
        from ...core.config import load_user_config
        recovery = load_user_config().android_recovery if target.kind == "adb" else None
        self._capture_launch_draft(target.id)
        decision, run_context = self._run_manager.try_begin(
            target=target_snapshot, username=run_username, name=name)
        if run_context is None:
            gate.release(gate_lease.lease_id)
            self.append_log(f"[拒绝] {decision.reason}")
            self.statusBar().showMessage(decision.reason)
            report_start_failure(self, decision.reason, execution_scope)
            return False
        run_context.gate_lease = gate_lease
        run_context.target_lease = gate_lease.target_lease
        run_context.lease = existing_user_lease or gate_lease.user_lease
        self._execution_lease = run_context.lease
        self._current_run_context = run_context
        if recovery is not None:
            run_context.metadata["android_recovery"] = recovery
        if recovery is not None and target.device is not None:
            target.device.recovery = recovery
            configure = getattr(target.input_ctrl, "configure_recovery", None)
            if configure is not None:
                configure(recovery)
        run_context.metadata["execution_scope"] = execution_scope
        run_context.metadata["launch_draft"] = copy.deepcopy(target.launch_draft)
        owner = owner or RunOwner()
        run_context.metadata["owner_id"] = owner.owner_id or "direct"
        run_context.metadata["owner_running_label"] = owner.running_label
        run_context.metadata["owner_control_hint"] = owner.control_hint
        run_context.metadata["owner_meta"] = dict(owner.meta)
        # RapidOCR/ONNX 的同实例并发安全没有契约保证；每个运行实例持有
        # 独立的懒加载引擎，避免多设备推理互相污染。
        from ...core.ocr.engine import OCREngine
        run_context.ocr = OCREngine()
        self._stop_requested = False
        self._run_state = "running"
        registry = getattr(self, "_execution_targets", None)
        self._running_target_id = (
            registry.active_target_id if registry is not None else None)
        self._running_target_snapshot = target_snapshot
        from .execution_runs import RunState
        self._run_manager.set_state(run_context.task_run_id, RunState.RUNNING)
        if hasattr(self, "_cancel_eco_idle_timer"):
            self._cancel_eco_idle_timer(target.id)
        self._emit_run_instance_state(run_context, RunState.RUNNING.value)
        _emit_run_started(self, run_context)
        # 暂停事件：set=运行，clear=暂停阻塞
        signal = getattr(self, "_pause_acknowledged", None)
        notify = (lambda: signal.emit(run_context.task_run_id)) \
            if signal is not None \
            else (lambda: self._on_pause_acknowledged(run_context.task_run_id))
        self._pause_event = _AcknowledgedPauseEvent(
            notify, active_clock=run_context.active_clock,
        )
        self._pause_event.set()  # 初始为运行状态
        run_context.pause_event = self._pause_event
        self._refresh_run_button()
        self._refresh_pause_button()
        self.statusBar().showMessage(self._hotkey_status(
            f"{name} {tr('运行中')}", (hk.pause, tr("暂停")),
            (hk.stop, tr("停止"))))
        logger.info(f"开始自动化: {name}")
        return True

    def _plan_admin_requirement_error(self) -> str:
        """返回当前方案未满足的 Windows 管理员权限要求；空串表示通过。"""
        from ...core import platforms

        # 管理员提升是 Windows 的进程令牌语义。macOS/Linux 的桌面授权需要
        # 各自的能力门禁，不能拿这个开关代替。
        if not platforms.IS_WINDOWS:
            return ""
        plan = self._selected_plan()
        if plan is None or not plan.requires_admin:
            return ""
        elevated = platforms.is_process_elevated()
        if elevated is True:
            return ""
        if elevated is None:
            return tr(
                "无法确认律匠当前是否具有管理员权限。连接方案「{name}」要求管理员权限，"
                "为避免点击或键盘输入失效，本次执行已拒绝。请关闭律匠，以管理员身份重新启动后再试。"
            ).format(name=plan.name)
        return tr(
            "连接方案「{name}」要求管理员权限，但律匠当前未以管理员身份运行。"
            "Windows 会阻止低权限进程向高权限游戏窗口发送点击和键盘输入。"
            "请关闭律匠，右键选择「以管理员身份运行」，然后重新执行。"
        ).format(name=plan.name)

    def _layout_aspect_error(self) -> str:
        """返回画布宽高比不符合布局声明的说明；空串表示通过。

        忽略横竖屏方向：``canvas_aspect_matches`` 会在正常与宽高互换两种朝向
        中任一匹配即放行，因此仍可拦住比例错配（如 16:9 配 20:9 或桌面全屏），
        不会因为手机暂处竖屏或省流待机预填物理竖屏尺寸而误拒启动。

        未声明尺寸、未定位窗口、拿不到截图尺寸时一律放行：门禁只拦已知的错配，
        不拦「还不知道」。
        """
        from ...core.layout.config import (
            canvas_aspect_deviation,
            canvas_aspect_matches,
            parse_aspect_ratio,
        )

        key = self.layout_combo.currentData()
        if not key:
            return ""
        layout = self._layout_manager.load_layout(key)
        if layout is None or not layout.aspect:
            return ""
        capture = getattr(self, "_capture", None)
        if capture is None:
            return ""
        try:
            width, height = capture.get_capture_size()
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"取截图尺寸失败，跳过画布尺寸校验: {exc}")
            return ""
        if canvas_aspect_matches(layout, float(width), float(height)):
            return ""
        expected = parse_aspect_ratio(layout.aspect)
        if expected is None:
            return ""
        canvas = layout.canvas
        canvas_w = canvas.w_ratio * float(width)
        canvas_h = canvas.h_ratio * float(height)
        deviation = canvas_aspect_deviation(expected, canvas_w, canvas_h)
        if deviation is None:
            return ""
        return tr(
            "当前布局画布区域尺寸不符合预定义要求，请修改布局后重试。\n\n"
            "布局「{layout}」要求画布宽高比 {expected}，"
            "当前画布为 {width}×{height}（比例 {actual}），偏差 {deviation}，"
            "超出允许的 {tolerance}。"
        ).format(
            layout=layout.name,
            expected=layout.aspect,
            width=round(canvas_w),
            height=round(canvas_h),
            actual=f"{canvas_w / canvas_h:.4f}",
            deviation=f"{deviation * 100:.2f}%",
            tolerance=f"{layout.aspect_tolerance * 100:.2f}%",
        )

    def _end_automation(self, name: str, *, run_context=None):
        """结束自动化，恢复 UI 状态。由工作流线程实际结束后调用。"""
        context = run_context or getattr(self, "_current_run_context", None)
        is_current = context is getattr(self, "_current_run_context", None)
        was_stopped = (
            context.stop_event.is_set() if context is not None
            else self._stop_requested
        )
        stop_dialog = getattr(self, "_stop_confirmation_dialog", None)
        if is_current and stop_dialog is not None:
            stop_dialog.reject()
        helper = (
            context.ui_helper if context is not None
            else getattr(self, "_ui_helper", None)
        )
        if helper is not None:
            helper.close_active_dialog()
            helper.deleteLater()
            if getattr(self, "_ui_helper", None) is helper:
                self._ui_helper = None
            if context is not None:
                context.ui_helper = None
        if context is not None:
            from .execution_runs import RunState
            terminal_state = str(context.metadata.get("terminal_state") or "")
            if terminal_state == "failed":
                final_state = RunState.FAILED
            elif terminal_state == "interrupted" or was_stopped:
                final_state = RunState.INTERRUPTED
            else:
                final_state = RunState.COMPLETED
            for callback in tuple(
                getattr(context.engine, "run_finished_callbacks", None) or ()
            ):
                try:
                    callback(context.task_run_id, final_state.value)
                except Exception:  # noqa: BLE001
                    logger.exception("运行结束回调执行失败: {}", context.task_run_id)
            self._emit_run_instance_state(context, final_state.value)
            self._run_manager.finish(
                context.task_run_id, final_state,
            )
            gate_lease = getattr(context, "gate_lease", None)
            if gate_lease is not None:
                context.gate_lease = None
                context.target_lease = None
                if getattr(self, "_execution_lease", None) is context.lease:
                    self._execution_lease = None
                context.lease = None
                RunControlMixin._get_execution_gate(self).release(gate_lease.lease_id)
            else:
                t_lease = getattr(context, "target_lease", None)
                if t_lease is not None:
                    context.target_lease = None
                    try:
                        t_lease.release()
                    except Exception:  # noqa: BLE001
                        pass
            self._emit_concurrency_changed()
            if hasattr(self, "_schedule_eco_idle_disconnect"):
                self._schedule_eco_idle_disconnect(context.target_id)
            flow_owner = str(context.metadata.get("owner_id", "") or "")
            batch_worker = context.metadata.get("batch_worker")
            final_user = (
                str(getattr(batch_worker, "final_user", "") or "")
                if batch_worker is not None
                else str(context.username or "")
            )
            if is_current:
                self._stop_requested = False
                self._run_state = "idle"
                self._current_worker = None
                self._current_run_context = None
                self._running_target_id = None
                self._running_target_snapshot = None
            if flow_owner and flow_owner != "direct":
                # 必须在 lease 释放与当前运行上下文清空之后：让插件归位车道并同步读取到空闲快照。
                _emit_run_finished(
                    self,
                    context,
                    final_state.value,
                    error=str(context.metadata.get("terminal_error") or ""),
                    final_user=final_user,
                )
            clear_recovery = getattr(self, "_clear_target_recovery_state", None)
            if callable(clear_recovery):
                clear_recovery(context.target_id)
            dismiss = getattr(self, "_dismiss_connection_recovery_question", None)
            if callable(dismiss):
                dismiss(context.target_id)
            hide_banner = getattr(self, "_hide_channel_banner", None)
            if callable(hide_banner):
                hide_banner(context.target_id)
        if not is_current:
            refresh_targets = getattr(self, "_refresh_execution_targets_ui", None)
            if callable(refresh_targets):
                refresh_targets()
            timer = self._progress_tick_timer if hasattr(self, "_progress_tick_timer") else None
            manager = self._run_manager
            if timer is not None and manager is not None and not manager.is_any_running():
                timer.stop()
            logger.info(f"后台运行实例结束: {name}")
            return
        timer = self._progress_tick_timer if hasattr(self, "_progress_tick_timer") else None
        manager = self._run_manager
        if timer is not None and (manager is None or not manager.is_any_running()):
            timer.stop()
        if context is None:
            self._stop_requested = False
            self._run_state = "idle"
        # 确保 pause_event 为 set 状态，避免下次启动阻塞
        pause_event = getattr(self, '_pause_event', None)
        if pause_event is not None:
            pause_event.set()
        self._current_worker = None
        if context is not None:
            self._current_run_context = None
        self._refresh_current_progress_ui()
        self._running_target_id = None
        self._running_target_snapshot = None
        self._refresh_run_button()
        self._refresh_pause_button()
        if context is None:
            drop_banner = getattr(self, "_drop_channel_banner", None)
            if callable(drop_banner):
                drop_banner()
            else:
                banner = getattr(self, '_adb_banner', None)
                if banner is not None:
                    banner.setVisible(False)
        self.statusBar().showMessage(f"{name} 已结束")
        logger.info(f"自动化结束: {name}")

    def _set_context_controls_locked(self, reason: str, locked: bool) -> None:
        """按锁定原因禁用顶部上下文选择器（仅方案锁使用）。"""
        if reason != LOCK_REASON_PLAN:
            return
        for name in ("reference_space_combo", "_env_combo", "layout_combo"):
            combo = getattr(self, name, None)
            setter = getattr(combo, "set_locked", None)
            if setter is not None:
                setter(reason, locked)

    def _is_stopped(self) -> bool:
        """工作流回调：检查是否请求了停止"""
        run_context = getattr(self, "_current_run_context", None)
        if run_context is not None:
            return run_context.stop_event.is_set()
        return self._stop_requested

    def _resolve_dsl_workflow_path(self, flow_cfg: dict) -> Path | None:
        """解析 DSL 文件；缓存路径失效时按脚本 ID 重新发现一次。"""
        from ...workflows.discovery import resolve_workflow_path

        wf_file = str(flow_cfg.get("wf_file") or "")
        path, resolved_file = resolve_workflow_path(
            wf_file, str(flow_cfg.get("id") or "")
        )
        if path is not None and resolved_file != wf_file:
            flow_cfg["wf_file"] = resolved_file
        return path

    def _show_workflow_start_error(self, message: str, *, scope: str = "daily"):
        """报告启动前错误，但不因提示窗口禁用主界面。"""
        from PyQt6.QtWidgets import QMessageBox, QWidget

        self.append_log(f"[错误] {message}")
        report_start_failure(self, message, scope)
        logger.error(message)
        box = QMessageBox(
            QMessageBox.Icon.Critical,
            tr("无法启动工作流"),
            message,
            QMessageBox.StandardButton.Ok,
            self if isinstance(self, QWidget) else None,  # type: ignore[arg-type]
        )
        _prepare_modeless_dialog(box)
        self._workflow_start_error_dialog = box
        box.finished.connect(
            lambda _code, item=box: setattr(
                self, "_workflow_start_error_dialog", None
            ) if getattr(self, "_workflow_start_error_dialog", None) is item
            else None
        )
        _show_modeless_dialog(box)

    def _show_user_execution_busy(self, message: str) -> None:
        """日常任务选择的用户正被其他进程执行时给出明确提示。"""
        from PyQt6.QtWidgets import QMessageBox, QWidget

        QMessageBox.warning(
            self if isinstance(self, QWidget) else None,  # type: ignore[arg-type]
            tr("用户正在执行任务"), message,
        )

    def _create_ui_callback(self, run_context=None):
        """创建线程安全的任务交互回调。

        _UIHelper 常驻主线程并只展示非模态窗口；工作流线程用
        threading.Event 等待业务结果。这样 confirm/pause/choose/input
        可以暂停自动化步骤，但不会禁用主界面。notify 同时走弹窗
        （native_notify）和告警面板（_ui_callback → alert_panel）双通道。
        """
        import threading

        context = run_context or getattr(self, "_current_run_context", None)
        stop_check = (
            context.stop_event.is_set if context is not None
            else self._is_stopped
        )
        task_stop_callback = None
        if context is not None and context.metadata.get("batch"):
            task_stop_callback = context.task_stop_event.set
        helper = _UIHelper(
            self, stop_check=stop_check,
            task_stop_callback=task_stop_callback,
        )
        if context is not None:
            context.ui_helper = helper
        # 迁移期兼容仍依赖当前运行实例的旧消费者；并发开放前会删除。
        self._ui_helper = helper

        def callback(action: str, **kwargs):
            # 工作流在 F10 后才走到交互语句时直接取消，不再投递弹窗。
            if stop_check():
                return None
            from contextlib import nullcontext

            done_event = threading.Event()
            req = {"action": action, "kwargs": kwargs,
                   "result": None, "done": done_event}
            blocking = action in {"pause", "confirm", "choose", "input"}
            clock_ctx = (
                context.active_clock.paused()
                if blocking and context is not None
                else nullcontext()
            )
            with clock_ctx:
                helper.request.emit(req)
                done_event.wait()
            return req["result"]

        return callback

    def _make_unattended_ui_callback(self, run_context=None):
        """无人值守交互：pause 直接转成 UnattendedInterrupt，其余透传正常回调。

        仅靠 ``engine.unattended`` 不够：``pause()`` 走的是 ``_ui_callback``，
        不会自动读取引擎标志。批量阶段通过这条回调把 pause 改道，调度任务与
        生命周期 hook 也必须一致，否则登录/准备会停在等人。
        """
        from ...runtime.batch.models import UnattendedInterrupt

        normal = self._create_ui_callback(run_context)

        def callback(action: str, **kwargs):
            if action == "pause":
                raise UnattendedInterrupt(str(kwargs.get("message") or "无人值守暂停"))
            return normal(action, **kwargs)

        return callback

    def _run_resume_event(self, run_context=None):
        """返回某个运行实例自己的 ADB 恢复事件。

        不能直接用主窗口的 `_adb_resume_event`：它只在被选中目标自带
        resume_event 时才被覆盖，而窗口目标没有这个字段，于是切到窗口目标后
        它仍然指向上一台设备。那时停止窗口任务或点「恢复」，会把那台设备上
        正在等待重连的任务一起唤醒，让它继续去打已经死掉的连接。
        """
        context = run_context or getattr(self, "_current_run_context", None)
        if context is not None:
            # 窗口目标没有 ADB 等待，它的运行实例就该解析出 None。退回兼容
            # 字段等于把「这个任务没有等待」错当成「用上一台设备的等待」。
            snapshot = getattr(context, "target_snapshot", None)
            return getattr(snapshot, "resume_event", None)
        return getattr(self, "_adb_resume_event", None)

    def _resolve_target_run_context(self, target_id: str | None) -> Any:
        """按目标定位运行实例；显式指定 ``target_id`` 时绝不回退到其他目标。"""
        if target_id:
            return self._run_manager.run_for_target(target_id)
        return self._current_run_context

    def _is_active_target(self, target_id: str | None) -> bool:
        if not target_id:
            return True
        active = self._execution_targets.active_target_id
        return not active or active == target_id

    def _request_soft_stop(self, *, target_id: str | None = None) -> bool:
        """协作式软退出：只置位 ``soft_stop_event``，不触发硬打断，由脚本通过 ``is_exit()`` 主动收尾。"""
        if target_id:
            run_context = self._resolve_target_run_context(target_id)
            if run_context is None or run_context.state.value == STATE_STOPPING:
                return False
            was_paused = run_context.state.value in ("paused", STATE_PAUSING)
        else:
            if not self._running or self._run_state == STATE_STOPPING:
                return False
            run_context = self._current_run_context
            if run_context is None:
                return False
            was_paused = self._run_state in ("paused", STATE_PAUSING)
        run_context.soft_stop_event.set()
        if was_paused:
            run_context.pause_event.set()
            if self._is_active_target(target_id):
                pause_event = self._pause_event
                if pause_event is not None:
                    pause_event.set()
        self.append_log(tr("[操作] 收到协作退出请求，等待任务主动收尾"))
        logger.info("收到协作退出请求，等待任务主动收尾")
        return True

    def _request_stop(
        self,
        *,
        stop_confirmed: bool = False,
        pause_dispatch: bool = True,
        target_id: str | None = None,
    ):
        """统一停止入口：立即进入结束中，再等工作线程收尾。"""
        is_active = self._is_active_target(target_id)
        if target_id and not is_active:
            run_context = self._resolve_target_run_context(target_id)
            if run_context is None:
                self.append_log(tr("[提示] 当前没有正在运行的自动化"))
                return
            if run_context.state.value == STATE_STOPPING:
                return
            was_paused = run_context.state.value in ("paused", STATE_PAUSING)
            run_context.stop_event.set()
            from .execution_runs import RunState
            self._run_manager.set_state(run_context.task_run_id, RunState.STOPPING)
            self._emit_run_instance_state(run_context, RunState.STOPPING.value)
            if pause_dispatch:
                _emit_stop_requested(self, run_context, pause_dispatch=True)
            if was_paused:
                run_context.pause_event.set()
            self.append_log(tr("[操作] 收到停止请求"))
            logger.info("收到停止请求")
            background_helper: Any = run_context.ui_helper
            if background_helper is not None:
                background_helper.close_active_dialog()
            resume_event = self._run_resume_event(run_context)
            if resume_event is not None:
                resume_event.set()
            self._clear_target_recovery_state(run_context.target_id)
            self._dismiss_connection_recovery_question(run_context.target_id)
            self._hide_channel_banner(run_context.target_id)
            return
        # 暂停中点结束先二次确认：暂停/结束热键位置接近，容易手误
        if self._run_state == 'paused' and not stop_confirmed:
            self._confirm_stop_while_paused()
            return
        if not self._running:
            self.append_log(tr("[提示] 当前没有正在运行的自动化"))
            return
        if self._run_state == STATE_STOPPING:
            return
        was_paused = self._run_state in ('paused', STATE_PAUSING)
        self._stop_requested = True
        self._run_state = STATE_STOPPING
        run_context = self._resolve_target_run_context(target_id)
        if run_context is not None:
            run_context.stop_event.set()
            from .execution_runs import RunState
            self._run_manager.set_state(run_context.task_run_id, RunState.STOPPING)
            self._emit_run_instance_state(run_context, RunState.STOPPING.value)
            if pause_dispatch:
                _emit_stop_requested(self, run_context, pause_dispatch=True)
        # 先刷按钮再做日志、唤醒和对话框收尾，避免日志控件重排等
        # 工作让用户产生「没点到」的感觉。
        self._refresh_run_button()
        self._refresh_pause_button()
        # 若处于暂停状态，唤醒工作流线程以便响应停止
        if was_paused:
            pause_event = getattr(self, '_pause_event', None)
            if pause_event is not None:
                pause_event.set()
        self.append_log(tr("[操作] 收到停止请求"))
        logger.info("收到停止请求")
        # 若工作流正阻塞在交互对话框上，主动关闭以便停止生效
        helper: Any = (
            run_context.ui_helper if run_context is not None
            else self._ui_helper
        )
        if helper is not None:
            helper.close_active_dialog()
        # 若工作流正阻塞在 ADB 断连等待上，唤醒以便响应停止
        resume_event = self._run_resume_event(run_context)
        if resume_event is not None:
            resume_event.set()
        if run_context is not None:
            clear_recovery = getattr(self, "_clear_target_recovery_state", None)
            if callable(clear_recovery):
                clear_recovery(run_context.target_id)
            dismiss = getattr(self, "_dismiss_connection_recovery_question", None)
            if callable(dismiss):
                dismiss(run_context.target_id)
            hide_banner = getattr(self, "_hide_channel_banner", None)
            if callable(hide_banner):
                hide_banner(run_context.target_id)
        else:
            drop_banner = getattr(self, "_drop_channel_banner", None)
            if callable(drop_banner):
                drop_banner()
            else:
                banner = getattr(self, '_adb_banner', None)
                if banner is not None:
                    banner.setVisible(False)
        self.statusBar().showMessage(tr("停止中... | 等待当前步骤结束"))
        # 占位主流程（_on_start）没有工作流线程，直接复位
        if self._current_worker is None:
            self._stop_requested = False
            self._run_state = 'idle'
            self._refresh_run_button()
            self._refresh_pause_button()
            self._overlay.set_color("red")
            self.append_log(tr("[操作] 已停止"))

    def _confirm_stop_while_paused(self) -> None:
        """异步确认停止：不启动嵌套事件循环，主界面始终可操作。"""
        if self._stop_confirm_pending:
            return
        from PyQt6.QtWidgets import QMessageBox, QWidget

        box = QMessageBox(
            QMessageBox.Icon.Question,
            tr("确认停止"), tr("任务暂停中，是否直接停止？"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            self if isinstance(self, QWidget) else None,  # type: ignore[arg-type]
        )
        box.setDefaultButton(QMessageBox.StandardButton.No)
        _prepare_modeless_dialog(box)
        self._stop_confirm_pending = True
        self._stop_confirmation_dialog = box
        worker = self._current_worker

        def finished(_code: int) -> None:
            if getattr(self, '_stop_confirmation_dialog', None) is not box:
                return
            self._stop_confirmation_dialog = None
            self._stop_confirm_pending = False
            clicked = box.clickedButton()
            if (clicked is not None
                    and box.standardButton(clicked) == QMessageBox.StandardButton.Yes
                    and self._running and self._current_worker is worker):
                self._request_stop(stop_confirmed=True)

        box.finished.connect(finished)
        _show_modeless_dialog(box)

    # ─── 暂停/恢复 ────────────────────────────────────────

    def _on_pause_resume(self):
        """暂停/恢复按钮点击处理（暂停热键也转发到这里）"""
        # 停止确认弹窗打开期间忽略暂停热键，避免与二次确认竞态
        # （见 _confirm_stop_while_paused 的说明）
        if self._stop_confirm_pending:
            return
        run_state = self._run_state
        if run_state == 'running':
            self._request_pause()
        elif run_state == 'paused':
            self._resume_execution()

    def _request_pause(self):
        """暂停执行：阻塞工作流线程，保留调用栈"""
        if self._run_state != 'running':
            return
        self._run_state = STATE_PAUSING
        run_context = getattr(self, "_current_run_context", None)
        if run_context is not None:
            from .execution_runs import RunState
            self._run_manager.set_state(run_context.task_run_id, RunState.PAUSING)
            self._emit_run_instance_state(run_context, RunState.PAUSING.value)
        pause_event = getattr(self, '_pause_event', None)
        if pause_event is not None:
            pause_event.clear()  # 阻塞工作流线程
        self._refresh_pause_button()
        self._refresh_run_button()  # 广播 "pausing" 状态给其他入口
        # 请求已发出，但要等工作线程第一次观察到 clear，才进入 paused。
        hk = self._user_config.hotkeys
        paused_status = self._hotkey_status(
            tr("暂停中..."), (hk.pause, tr("恢复")), (hk.stop, tr("停止")))
        self.append_log(f"{tr('[操作] ')}{paused_status}")
        self.statusBar().showMessage(paused_status)
        logger.info("工作流暂停中")

    def _on_pause_acknowledged(self, task_run_id: str = "") -> None:
        """主线程槽：工作流已走到暂停检查点，正式进入 paused。"""
        run_context = (
            self._run_manager.run(task_run_id) if task_run_id
            else getattr(self, "_current_run_context", None)
        ) if hasattr(self, "_run_manager") else None
        if run_context is None:
            if task_run_id or self._run_state != STATE_PAUSING:
                return
            self._run_state = 'paused'
            self._refresh_pause_button()
            self._refresh_run_button()
            return
        if run_context.state.value != STATE_PAUSING:
            return
        from .execution_runs import RunState
        self._run_manager.set_state(run_context.task_run_id, RunState.PAUSED)
        gate_lease = getattr(run_context, "gate_lease", None)
        if gate_lease is not None:
            RunControlMixin._get_execution_gate(self).mark_paused(gate_lease.lease_id)
        self._emit_run_instance_state(run_context, RunState.PAUSED.value)
        if run_context is not getattr(self, "_current_run_context", None):
            self._refresh_execution_targets_ui()
            return
        self._run_state = 'paused'
        self._refresh_pause_button()
        self._refresh_run_button()
        self._refresh_current_progress_ui()
        hk = self._user_config.hotkeys
        paused_status = self._hotkey_status(
            tr("已暂停"), (hk.pause, tr("恢复")), (hk.stop, tr("停止")))
        self.append_log(f"{tr('[操作] ')}{paused_status}")
        self.statusBar().showMessage(paused_status)
        logger.info("工作流已暂停")

    def _resume_execution(self):
        """恢复执行：唤醒工作流线程，从暂停点继续"""
        if self._run_state != 'paused':
            return
        run_context = getattr(self, "_current_run_context", None)
        resume_blocked_reason = ""
        if self.has_active_auxiliary_task():
            resume_blocked_reason = tr("请先结束正在运行的任务")
        else:
            gate_lease = (
                getattr(run_context, "gate_lease", None)
                if run_context is not None
                else None
            )
            if gate_lease is not None:
                decision = RunControlMixin._get_execution_gate(self).try_resume(
                    gate_lease.lease_id)
                if not decision.allowed:
                    resume_blocked_reason = decision.reason or tr("请先结束正在运行的任务")
        if resume_blocked_reason:
            self.append_log(f"[{tr('提示')}] {resume_blocked_reason}")
            status_bar = getattr(self, "statusBar", lambda: None)()
            if status_bar is not None:
                status_bar.showMessage(resume_blocked_reason)
            self._show_resume_blocked_notice(resume_blocked_reason)
            return
        self._run_state = 'running'
        if run_context is not None:
            from .execution_runs import RunState
            self._run_manager.set_state(run_context.task_run_id, RunState.RUNNING)
            self._emit_run_instance_state(run_context, RunState.RUNNING.value)
        pause_event = getattr(self, '_pause_event', None)
        if pause_event is not None:
            pause_event.set()  # 唤醒工作流线程
        self._refresh_pause_button()
        self._refresh_run_button()  # 广播 "running" 状态给插件 Tab
        self._refresh_current_progress_ui()
        hk = self._user_config.hotkeys
        self.append_log(tr("[操作] 已恢复，继续执行..."))
        self.statusBar().showMessage(self._hotkey_status(
            tr("已恢复"), (hk.pause, tr("暂停")), (hk.stop, tr("停止"))))
        logger.info("工作流已恢复")

    def _show_resume_blocked_notice(self, message: str) -> None:
        """辅助渠道仍在运行时拒绝恢复，并用非模态弹窗提示用户。"""
        if not isinstance(self, QWidget):
            return
        existing = self._resume_blocked_dialog
        if existing is not None and existing.isVisible():
            existing.raise_()
            existing.activateWindow()
            return
        box = QMessageBox(
            QMessageBox.Icon.Warning,
            tr("无法恢复执行"),
            message,
            QMessageBox.StandardButton.Ok,
            self,
        )
        _prepare_modeless_dialog(box)
        self._resume_blocked_dialog = box
        box.finished.connect(
            lambda _code, item=box: setattr(
                self, "_resume_blocked_dialog", None
            ) if self._resume_blocked_dialog is item else None
        )
        _show_modeless_dialog(box)

    def _refresh_pause_button(self):
        """刷新暂停/恢复按钮状态"""
        # 插件页的运行级按钮跟随同一套运行层状态，在每次状态迁移点同步
        _emit_run_control_changed(self)
        running_ctx = self._current_run_context
        running_meta = (
            getattr(running_ctx, "metadata", None) or {}
            if running_ctx is not None else {})
        owner_id = str(running_meta.get("owner_id", "") or "")
        if owner_id and owner_id != "direct":
            # 插件派发的作业控制权在插件页（与当前模式无关），
            # 左区暂停按钮只作指引。
            btn = getattr(self, 'btn_pause_resume', None)
            if btn is not None:
                btn.setText(tr("暂停"))
                btn.setEnabled(False)
                btn.setToolTip(
                    str(running_meta.get("owner_control_hint") or "")
                    or tr("请在任务调度页控制当前作业"))
                apply_execution_button_style(btn, "disabled")
            return
        btn = getattr(self, 'btn_pause_resume', None)
        if btn is None:
            return
        run_state = self._run_state
        hk = self._user_config.hotkeys
        if other_task_running_label(self, "daily"):
            btn.setText(tr("暂停"))
            btn.setEnabled(False)
            apply_execution_button_style(btn, "disabled")
        elif run_state == 'running':
            btn.setText(self._hotkey_label(tr("暂停"), hk.pause))
            btn.setEnabled(True)
            apply_execution_button_style(btn, "pause")
        elif run_state == STATE_PAUSING:
            btn.setText(tr("暂停中"))
            btn.setEnabled(False)
            apply_execution_button_style(btn, "pausing")
        elif run_state == 'paused':
            btn.setText(self._hotkey_label(tr("恢复"), hk.pause))
            btn.setEnabled(True)
            apply_execution_button_style(btn, "run")
        else:  # idle
            btn.setText(tr("暂停"))
            btn.setEnabled(False)
            apply_execution_button_style(btn, "disabled")

    # ─── 后端就绪判定 ──────────────────────────────────

    def _current_execution_target(self):
        """读取显式执行目标；允许 RunControlMixin 独立测试宿主不提供注册表。"""
        registry = getattr(self, "_execution_targets", None)
        return registry.active() if registry is not None else None

    def _backend_ready(self) -> bool:
        """当前显式执行目标是否就绪。"""
        target = self._current_execution_target()
        if target is None and not hasattr(self, "_execution_targets"):
            if getattr(self, "_backend", None) == "adb":
                return bool(getattr(self, "_device_ready", False))
            return getattr(self, "_target_window", None) is not None
        return bool(target is not None and target.ready)

    def device_execution_busy(self) -> str:
        """设备当前能否立刻交出执行占用；空闲返回空串，被占用返回设备给出的原因。

        设备端的执行占用原本只在每个条目准备时获取，手机端正在跑任务时整批会逐条
        失败并重复同一句原因。这里先取一次再立刻释放，判断依据与真正执行时完全一致
        ——同样是 `control_begin`，所以不会出现“预检放行、真跑被拒”的口径差异。
        窗口模式、纯 ADB 输入等没有该能力的后端直接放行，交给原流程处理。
        """
        target = self._current_execution_target()
        if target is None or getattr(target, "kind", "") != "adb":
            return ""
        target_id = getattr(target, "id", "")
        if isinstance(target_id, str) and target_id:
            from ...core.access import is_target_locked_externally
            if is_target_locked_externally(target_id):
                return tr("该设备正在被其他实例或命令行任务占用")
        input_ctrl = getattr(target, "input_ctrl", None)
        probe = getattr(input_ctrl, "probe_execution_busy", None)
        if callable(probe):
            try:
                return str(probe() or "")
            except Exception as exc:  # 传输类故障交给真正的执行路径报，预检不额外拦截
                logger.warning(f"设备执行占用预检失败，按原流程继续: {exc}")
                return ""
        begin = getattr(input_ctrl, "begin_execution", None)
        end = getattr(input_ctrl, "end_execution", None)
        if not callable(begin) or not callable(end):
            return ""
        from ...core.android.agent import AgentOpError
        try:
            begin()
        except AgentOpError as exc:
            return str(exc)
        except Exception as exc:  # 传输类故障交给真正的执行路径报，预检不额外拦截
            logger.warning(f"设备执行占用预检失败，按原流程继续: {exc}")
            return ""
        try:
            end()
        except Exception as exc:
            logger.warning(f"设备执行占用预检释放失败: {exc}")
        return ""

    def _notify_device_busy(self, reason: str) -> None:
        """设备执行占用被别的任务持有时，启动前弹窗说明原因。

        以前这条冲突要等工作流线程跑到 ``engine.execute → control_begin`` 才暴
        露，用户看到的是"点下去一闪就结束 + 一行 ERROR 日志"，既不知道原因，
        也不知道该去哪儿结束占用。占用检查提前到启动前，用弹窗讲清楚。
        """
        message = tr("设备正在执行其他任务，本次未启动。\n\n{reason}").format(
            reason=reason)
        self.append_log(f"[{tr('提示')}] {reason}")
        self.statusBar().showMessage(tr("设备正在执行其他任务"))
        QMessageBox.warning(cast(QWidget, self), tr("无法开始执行"), message)

    def _plan_allows_backend(self) -> bool:
        """当前方案是否支持当前连接模式（自定义时永远放行）。"""
        plan = self._selected_plan()
        return plan is None or plan.allows(getattr(self, "_backend", None))

    def _backend_label(self) -> str:
        from ...core.config.plans import PLAN_MODE_ADB
        return (tr("ADB 模式")
                if getattr(self, "_backend", None) == PLAN_MODE_ADB
                else tr("窗口模式"))

    def _notify_plan_unsupported(self) -> None:
        """左下角状态栏 + 运行日志说明为什么开始执行是灰的。"""
        plan = self._selected_plan()
        message = tr("当前方案「{name}」不支持{mode}").format(
            name=plan.name if plan else "", mode=self._backend_label())
        self.append_log(f"[{tr('错误')}] {message}")
        self.statusBar().showMessage(message)

    # ─── 通用工作流执行 ────────────────────────────────────

    def _on_run_workflow(
        self, *, flow_config=None, execution_username=None,
        parameter_overrides=None,
        owner: RunOwner | None = None,
        unattended: bool | None = None,
        lifecycle: Any = None,
        exclusive_attrs: tuple[str, ...] = (),
    ):
        """执行选中的工作流（异步）；直跑模式运行中点击则作为停止按钮。"""
        router = getattr(self, "_submission_router", None)
        intercept = owner is None and router is not None and router.is_intercepting()
        # 直跑模式运行中按钮语义是停止；插件派发运行中入口只保留入队。
        if not intercept and self._running:
            self._request_stop()
            return

        if execution_username is None:
            selector = getattr(self, "_daily_execution_user_selector", None)
            resolved_username = (
                selector.resolve_username() if selector is not None
                else self._user_manager.get_active_user_name()
            )
        else:
            resolved_username = execution_username
        self._execution_username_snapshot = resolved_username

        self._save_displayed_params()

        feedback = getattr(self, "_daily_start_feedback", None)
        if feedback is not None:
            feedback.clear_failure()

        # 入队不需要目标已连接：目标在派发时按车道解析。
        if not intercept and not self._backend_ready():
            self._last_start_denial = "target_unavailable"
            target = self._current_execution_target()
            if target is None:
                self.append_log(tr("[错误] 请先连接并选择执行目标"))
                self.statusBar().showMessage(tr("未连接 | 请先连接窗口或设备"))
            elif self._backend == "adb":
                self.append_log(tr("[错误] 请先连接设备"))
                self.statusBar().showMessage(tr("未连接设备 | 请先扫描并连接设备"))
            else:
                self.append_log(tr("[错误] 请先连接窗口"))
                self.statusBar().showMessage(tr("未连接窗口 | 请先扫描窗口并点击连接"))
            return

        # 连接方式确定之后才谈得上方案支不支持。
        if not intercept and not self._plan_allows_backend():
            self._notify_plan_unsupported()
            return

        flow_cfg = flow_config if flow_config is not None else self._get_selected_flow_config()
        if flow_cfg is None:
            self.append_log(tr("[错误] 请选择一个工作流"))
            if feedback is not None:
                feedback.show_failure(tr("请选择一个脚本"))
            return

        # env 限制检查：脚本声明了 env 且当前环境不在列表中，阻止执行
        current_env = self._selected_run_env()
        env_list = flow_cfg.get("env") or []
        if env_list:
            if current_env not in env_list:
                message = tr("当前工作环境 {env} 不在该脚本支持的环境 {envs} 中").format(
                    env=current_env, envs=", ".join(env_list))
                self.append_log(f"[错误] {message}")
                if feedback is not None:
                    feedback.show_failure(message)
                return

        # plugins 依赖检查：脚本声明了 #% plugins 且缺少所需插件，阻止执行
        from ...workflows.discovery import (
            format_missing_plugins_reason,
            missing_plugins_for_script,
        )
        missing_plugins = missing_plugins_for_script(flow_cfg)
        if missing_plugins:
            message = format_missing_plugins_reason(missing_plugins)
            self.append_log(f"[错误] {message}")
            if feedback is not None:
                feedback.show_failure(message)
            return
        flow_name = flow_cfg["name"]
        flow_id = flow_cfg["id"]
        wf_class_name = flow_cfg.get("class", "")
        wf_path: Path | None = None
        if not wf_class_name:
            wf_path = self._resolve_dsl_workflow_path(flow_cfg)
            if wf_path is None:
                wf_file = flow_cfg.get("wf_file") or flow_id
                self._show_workflow_start_error(
                    tr("工作流文件不存在: {path}").format(path=wf_file))
                return

        username = execution_username or self._execution_username_snapshot
        if not username:
            self.append_log(tr("[错误] 请选择有效的执行用户"))
            if feedback is not None:
                feedback.show_failure(tr("请选择有效的执行用户"))
            return

        if flow_config is None and hasattr(self, '_save_daily_config'):
            self._save_daily_config()

        if intercept:
            from ...runtime.plugins.runtime import DailySubmission
            assert router is not None
            registry = getattr(self, "_execution_targets", None)
            router.submit_daily(DailySubmission(
                task_id=flow_id,
                workflow_config=flow_cfg,
                username=username,
                params_override=dict(parameter_overrides or {}),
                target_id=getattr(registry, "active_target_id", "") if registry else "",
            ))
            return

        if not self._begin_automation(
            flow_name, username=username, owner=owner,
            exclusive_attrs=exclusive_attrs,
        ):
            return

        run_context = self._current_run_context
        assert run_context is not None
        stop_check = run_context.stop_event.is_set

        layout_name = self.layout_combo.currentData()
        layout = self._layout_manager.load_layout(layout_name)

        if not layout:
            self.append_log(f"[错误] 无法加载布局: {layout_name}")
            self._end_automation(flow_name)
            report_start_failure(self, tr("无法加载布局：{name}").format(name=layout_name))
            return

        # 场景绑定校验：DSL 脚本由 engine 执行时按 AST 搜集场景自动校验；
        # 内置类脚本不做预校验（缺场景运行到该指令再报错）。

        # Windows 输入始终刷新目标窗口句柄：PostMessage 用它投递消息，
        # SendInput 用它在输入前激活正确窗口。
        # ADB 模式无窗口句柄，且坐标为设备物理像素（原点左上），window_left/top 恒为 0
        target_snapshot = self._running_target_snapshot
        assert target_snapshot is not None
        window_left, window_top = resolve_window_offset(
            target_snapshot.kind, target_snapshot.window, target_snapshot.input_ctrl,
        )

        engine = build_device_engine(
            capture=target_snapshot.capture,
            ocr=run_context.ocr,
            input_ctrl=target_snapshot.input_ctrl,
            layout=layout,
            input_sim=self._user_config.input_sim,
            delay_params=self._user_config.delay_params,
            android_apps=self._user_config.android_apps,
            android_device=target_snapshot.device,
            run_env=current_env,
            window_left=window_left,
            window_top=window_top,
            stop_check=stop_check,
            soft_stop_check=run_context.soft_stop_event.is_set,
            pause_event=self._pause_event,
            unattended=bool(unattended),
            active_clock=run_context.active_clock,
        )
        # session/context 初始化：启动时快照执行用户，全程只依赖此绑定值
        self._bind_engine_user(engine, username)
        from ...core.config.wf_configs import TRANSIENT_ID_PREFIX, get_wf_config
        temporary = flow_id.startswith(TRANSIENT_ID_PREFIX)
        engine.workflow_config_snapshot = (copy.deepcopy(flow_cfg.get("_saved_params", {}))
                                           if temporary else get_wf_config(flow_id))
        engine._ui_callback = (
            self._make_unattended_ui_callback(run_context)
            if bool(unattended) else self._create_ui_callback(run_context)
        )
        engine.window_rebind_hook = (
            lambda window, target_id=run_context.target_id:
            self._on_target_window_rebound(target_id, window)
        )
        # 保存 engine 引用供完成回调使用
        self._current_engine = engine
        self._setup_run_progress(
            run_context,
            engine,
            flow_id=flow_id,
            provides=flow_cfg.get("provides", ()),
            environment=current_env,
            enable_history=True,
        )
        # 面板已在启动前保存；此处只构造该用户的执行快照。
        flow_params, _parameter_source = resolve_effective_params(
            flow_id,
            username,
            flow_cfg.get("parameters", []),
            scope=flow_cfg.get("scope", "daily"),
            users_dir=self._session_manager._users_dir,
            temporary=temporary,
            saved_params=flow_cfg.get("_saved_params", {}),
            overrides=parameter_overrides,
        )
        if flow_config is None and hasattr(self, '_save_daily_config'):
            self._save_daily_config()

        self.append_log(f"[开始] {flow_name} 流程...")
        self.append_log(f"[执行用户] {username}")
        if flow_params:
            self.append_log(f"[参数] {flow_params}")

        # Python 代码工作流 vs DSL 工作流
        if wf_class_name:
            wf_instance = instantiate_class_workflow(
                wf_class_name,
                capture=target_snapshot.capture,
                ocr=run_context.ocr,
                input_ctrl=target_snapshot.input_ctrl,
                layout=layout,
                input_sim=self._user_config.input_sim,
                delay_params=self._user_config.delay_params,
                window_left=window_left,
                window_top=window_top,
                stop_check=stop_check,
                pause_event=self._pause_event,
            )
            def _run_main():
                return engine.execute(wf_instance, initial_variables=flow_params)
        else:
            # DSL 路径已在进入运行态之前完成校验。
            assert wf_path is not None
            def _run_main():
                return engine.execute(wf_path, initial_variables=flow_params)

        if lifecycle is not None:
            def _workflow_fn():
                from ...runtime.execution import run_item_with_lifecycle
                lc_out = run_item_with_lifecycle(
                    engine,
                    _run_main,
                    username=username,
                    lifecycle=lifecycle,
                    stop_check=stop_check,
                )
                run_context.metadata["entered_task"] = lc_out.entered_task
                run_context.metadata["failed_stage"] = lc_out.failed_stage
                run_context.metadata["cleanup_ran"] = lc_out.cleanup_ran
                run_context.metadata["cleanup_ok"] = lc_out.cleanup_ok
                run_context.metadata["cleanup_error"] = lc_out.cleanup_error
                if lc_out.main_exception is not None:
                    raise lc_out.main_exception
                return lc_out.main_result
        else:
            _workflow_fn = _run_main

        self._start_workflow(
            flow_id, flow_name,
            _workflow_fn,
            record_history=True, username=username, params=flow_params,
            task_scope=flow_cfg.get("scope", "daily"),
        )

    # ─── 异步工作流执行 ────────────────────────────────────

    @staticmethod
    def _resolve_hook_display_name(
        *,
        hook_wf: str,
        label: str = "",
        username: str = "",
        variables: dict[str, Any] | None = None,
    ) -> str:
        """解析生命周期 hook 的展示名：优先使用提交时声明的 label，再按阶段+用户兜底。"""
        explicit = label.strip()
        if explicit:
            return explicit
        phase = str((variables or {}).get("batch_phase") or "").strip()
        phase_labels = {
            "batch_setup": tr("批次准备"),
            "batch_teardown": tr("批次收尾"),
            "prepare_item": tr("用户准备"),
            "finish_item": tr("用户收尾"),
            "select_user": tr("用户选择"),
            "recover_unattended": tr("异常恢复"),
        }
        phase_text = phase_labels.get(phase, "")
        if phase_text:
            return f"{phase_text} · {username}" if username else phase_text
        return hook_wf

    def _on_run_workflow_hook(
        self,
        *,
        hook_wf: str,
        username: str,
        variables: dict[str, Any],
        label: str = "",
        owner: RunOwner | None = None,
        unattended: bool = False,
        exclusive_attrs: tuple[str, ...] = (),
    ) -> None:
        """执行一次生命周期 hook（不写任务历史、不保存 session）。"""
        from ...workflows.discovery import resolve_workflow_path
        from ...workflows.metadata import parse_metadata_file

        wf_path, _ = resolve_workflow_path(hook_wf, "")
        if wf_path is None:
            self._last_start_denial = "invalid_hook"
            self.append_log(f"[错误] 生命周期工作流不存在: {hook_wf}")
            return
        if not self._backend_ready():
            self._last_start_denial = "target_unavailable"
            message = tr("当前没有可执行目标")
            self.append_log(f"[错误] {message}")
            self.statusBar().showMessage(tr("未连接 | 请先连接窗口或设备"))
            return
        display_name = self._resolve_hook_display_name(
            hook_wf=hook_wf, label=label, username=username, variables=variables,
        )
        if not self._begin_automation(
            display_name, username=username, execution_scope="daily",
            owner=owner,
            exclusive_attrs=exclusive_attrs,
        ):
            return
        run_context = self._current_run_context
        assert run_context is not None
        stop_check = run_context.stop_event.is_set
        layout_name = self.layout_combo.currentData()
        layout = self._layout_manager.load_layout(layout_name)
        if not layout:
            self._last_start_denial = "layout_unavailable"
            self.append_log(f"[错误] 无法加载布局: {layout_name}")
            self._end_automation(display_name)
            return
        try:
            target_snapshot = self._running_target_snapshot
            assert target_snapshot is not None
            window_left, window_top = resolve_window_offset(
                target_snapshot.kind, target_snapshot.window, target_snapshot.input_ctrl,
            )
            engine = build_device_engine(
                capture=target_snapshot.capture,
                ocr=run_context.ocr,
                input_ctrl=target_snapshot.input_ctrl,
                layout=layout,
                input_sim=self._user_config.input_sim,
                delay_params=self._user_config.delay_params,
                android_apps=self._user_config.android_apps,
                android_device=target_snapshot.device,
                run_env=self._selected_run_env(),
                window_left=window_left,
                window_top=window_top,
                stop_check=stop_check,
                soft_stop_check=run_context.soft_stop_event.is_set,
                pause_event=self._pause_event,
                unattended=bool(unattended),
                active_clock=run_context.active_clock,
            )
            if username:
                self._bind_engine_user(engine, username)
            else:
                engine.session = {}
                engine.run_username = ""
            engine._ui_callback = (
                self._make_unattended_ui_callback(run_context)
                if bool(unattended) else self._create_ui_callback(run_context)
            )
            engine.window_rebind_hook = (
                lambda window, target_id=run_context.target_id:
                self._on_target_window_rebound(target_id, window)
            )
            self._current_engine = engine
            run_context.metadata["hook_run"] = True
            try:
                wf_provides = parse_metadata_file(wf_path).get("provides", ())
            except Exception:  # noqa: BLE001
                wf_provides = ()
            self._setup_run_progress(
                run_context,
                engine,
                flow_id=hook_wf,
                provides=wf_provides,
                environment=self._selected_run_env(),
                enable_history=False,
            )

            def _hook_fn():
                result = engine.execute(wf_path, initial_variables=dict(variables or {}))
                run_context.metadata["hook_return_value"] = copy.deepcopy(
                    getattr(engine, "return_value", None)
                )
                return result

            self._start_workflow(
                hook_wf, display_name, _hook_fn,
                record_history=False, username=username, params=variables,
            )
        except Exception as exc:  # noqa: BLE001 - 启动失败必须释放门禁与运行实例
            logger.exception(f"生命周期 hook 启动失败: {hook_wf}: {exc}")
            self._last_start_denial = "hook_setup_failed"
            self.append_log(f"[错误] 生命周期 hook 启动失败: {hook_wf}: {exc}")
            self._end_automation(display_name)

    def _start_workflow(
        self, flow_id: str, flow_name: str, workflow_fn, *,
        record_history: bool = False, username: str = "", params=None,
        task_scope: str = "daily",
    ):
        """启动工作流线程"""
        run_context = getattr(self, "_current_run_context", None)
        if run_context is None:
            raise RuntimeError("工作流启动时缺少运行上下文")
        run_context.metadata["output_started_at"] = datetime.now().astimezone()
        task_run = None
        if record_history:
            from ...core.history.daily import try_create_task_run
            target = run_context.target_snapshot
            target_kwargs = {
                "target_id": target.id,
                "target_kind": target.kind,
                "target_label": target.display_name,
                "environment": self._selected_run_env(),
                "layout": str(self.layout_combo.currentData() or ""),
                "input_kind": target.input_kind,
            }
            task_run = try_create_task_run(
                username=username or "default", task_id=flow_id,
                task_name=flow_name, task_scope=task_scope,
                params=params if params is not None else {}, source="single",
                task_run_id=run_context.task_run_id,
                started_at=run_context.metadata["output_started_at"],
                active_clock=run_context.active_clock,
                **target_kwargs)
        lease = run_context.lease
        def execute_authorized():
            if lease is None:
                return workflow_fn()
            with lease.authorized():
                return workflow_fn()
        diagnostics = getattr(self, "_task_diagnostics", None)
        request = diagnostics.launch_request() if diagnostics is not None else None
        if request is not None:
            engine = getattr(self, "_current_engine", None)
            if engine is not None:
                engine.execution_scope = request.scope(
                    task_run_id=run_context.task_run_id, target_scope=run_context.target_id,
                    username=username or "", task_id=flow_id or "",
                    task_name=flow_name or "", run_mode="single",
                    previous=engine.execution_scope)
            elif not request.standby:
                logger.warning("任务诊断已开启，但当前没有可用的执行引擎；本次不记录最近帧")
        sim_env_dir = os.environ.get("LVJIANG_SIM_RECORD_DIR", "").strip()
        sim_env_flag = os.environ.get("LVJIANG_SIM_RECORD", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        sim_enabled = bool(
            (diagnostics is not None and diagnostics.sim_record_enabled)
            or sim_env_flag
            or sim_env_dir
        )
        if sim_enabled:
            engine = getattr(self, "_current_engine", None)
            if engine is not None:
                from ... import constants
                from ...runtime.simulation.host import recording_scope
                sim_root = (
                    Path(sim_env_dir)
                    if sim_env_dir
                    else (constants.PROJECT_ROOT / "logs" / "sim")
                )
                engine.execution_scope = recording_scope(
                    sim_root,
                    task_run_id=run_context.task_run_id,
                    task_id=flow_id or "",
                    target_scope=run_context.target_id,
                    params=params if isinstance(params, dict) else None,
                    previous=engine.execution_scope,
                )
            else:
                logger.warning("离线仿真录制已开启，但当前没有可用的执行引擎；本次不录制仿真包")
        worker = WorkflowWorker(
            flow_id,
            execute_authorized,
            task_run=task_run,
            flow_name=flow_name,
        )
        run_context.worker = worker
        run_context.engine = self._current_engine
        worker.finished.connect(
            lambda run_id=run_context.task_run_id:
            self._on_workflow_finished(run_id)
        )
        self._current_worker = worker  # type: ignore[assignment]  # 保持引用防止被垃圾回收
        try:
            worker.start()
        except Exception as exc:
            self._finish_task_run(worker, status="failed", error_message=str(exc))
            raise
        self._execution_started = True

    @guarded_finish
    def _on_workflow_finished(self, task_run_id: str):
        """线程退出后的工作流完成回调（在主线程执行）。"""
        run_context = self._run_manager.run(task_run_id)
        worker = run_context.worker if run_context is not None else None
        if not isinstance(worker, WorkflowWorker) or run_context is None:
            logger.error(f"工作流完成时找不到运行实例: {task_run_id}")
            return
        flow_id = worker.flow_id
        result_or_exception = worker.result_or_exception
        flow_name = getattr(worker, '_flow_name', flow_id) if worker else flow_id
        hook_run = bool(run_context.metadata.get("hook_run"))

        if isinstance(result_or_exception, BaseException):
            from ...runtime.batch.models import UnattendedInterrupt

            unattended_hit = isinstance(result_or_exception, UnattendedInterrupt)
            error_text = (
                f"无人值守中断: {result_or_exception}"
                if unattended_hit else str(result_or_exception)
            )
            run_context.metadata["terminal_state"] = "failed"
            run_context.metadata["terminal_error"] = error_text
            if unattended_hit:
                run_context.metadata["unattended_interrupted"] = True
            self.append_log(f"[错误] {flow_name}流程异常退出: {error_text}")
            logger.error(f"{flow_name}流程异常退出: {error_text}")
            result_path = None
            if not hook_run:
                result_path = self._save_workflow_result(flow_id, {
                    "error": error_text,
                    "exception_type": type(result_or_exception).__name__,
                }, task_run_id=task_run_id, run_context=run_context)
            self._finish_task_run(
                worker, status="failed", result_path=result_path,
                error_message=error_text)
            # 异常不保存 session
        else:
            if hook_run:
                run_context.metadata["hook_return_value"] = copy.deepcopy(
                    getattr(run_context.engine, "return_value", None)
                )
            result, failure = normalize_script_failure(
                result_or_exception,
                getattr(run_context.engine, "return_value", None),
                stopped=run_context.stop_event.is_set(),
            )
            if result is not result_or_exception:
                worker.result_or_exception = result
            # 预检拒绝（{"error": ...}）与脚本返回失败：都不按正常完成处理
            if failure is not None:
                run_context.metadata["terminal_state"] = "failed"
                run_context.metadata["terminal_error"] = failure
                self.append_log(f"[错误] {flow_name}: {failure}")
                logger.error(f"工作流 {flow_id} 失败: {failure}")
                result_path = None
                if not hook_run:
                    result_path = self._save_workflow_result(
                        flow_id, result,
                        task_run_id=task_run_id, run_context=run_context)
                self._finish_task_run(
                    worker, status="failed", result_path=result_path,
                    error_message=failure)
                return
            interrupted = run_context.stop_event.is_set()
            run_context.metadata["terminal_state"] = (
                "interrupted" if interrupted else "completed")
            if interrupted:
                # 中途停止（F10）是常态（如自动调律），已收集的结果
                # 照常落盘输出；仅不保存 session（中断点状态不完整）
                self.append_log(f"[已停止] {flow_name}流程被用户中断")
            elif not hook_run:
                # 正常结束 → 自动保存 session
                self._auto_save_session(run_context)
            result_path = None
            if not hook_run:
                result_path = self._save_workflow_result(
                    flow_id, result, interrupted=interrupted,
                    task_run_id=task_run_id, run_context=run_context)
            self._finish_task_run(
                worker,
                status="interrupted" if interrupted else "completed",
                result_path=result_path,
            )
            if not interrupted and not hook_run:
                self.append_log(f"[完成] {flow_name} 结果已保存")

    @staticmethod
    def _finish_task_run(worker, **kwargs) -> None:
        finish_history_safely(getattr(worker, "task_run", None), context="任务", **kwargs)

    @staticmethod
    def _worker_task_run_id(worker) -> str:
        task_run = getattr(worker, "task_run", None)
        return str(getattr(task_run, "task_run_id", "") or "")

    def _auto_save_session(self, run_context=None):
        """正常结束时自动保存 session（存入启动时绑定的用户名）"""
        engine = (
            run_context.engine if run_context is not None
            else self._current_engine
        )
        if engine is not None and engine.run_username:
            self._session_manager.save(engine.run_username, engine.session)

    def _save_workflow_result(
        self, flow_id: str, result, interrupted: bool = False,
        task_run_id: str = "", run_context=None,
    ):
        """保存工作流结果到 logs/output/{username}/YYYY-MM/DD/。

        中断（F10）的部分结果同样落盘，文件名带 _interrupted 后缀；
        即使结果为空也保留 JSON，确保历史记录始终能定位本次返回值。
        """
        if not isinstance(result, (dict, list)):
            return None
        try:
            from ...constants import OUTPUT_DIR
            # 输出目录归属启动时绑定的用户名，不受运行期间 UI 切换影响
            engine: Any = (
                run_context.engine if run_context is not None
                else self._current_engine
            )
            username = (engine.run_username if engine is not None else "") or "default"
            started_at = datetime.now()
            if run_context is not None:
                started_at = run_context.metadata["output_started_at"]
            save_path = save_task_result(
                username, flow_id, result,
                started_at=started_at,
                task_run_id=task_run_id,
                interrupted=interrupted,
            )
            assert save_path is not None
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"工作流结果保存失败，继续任务收尾: {exc}")
            self.append_log(f"[警告] {flow_id} 结果 JSON 保存失败: {exc}")
            return None
        logger.info(f"工作流结果已保存: {save_path}")
        self.append_log(f"[保存] {flow_id} → logs/output/{save_path.relative_to(OUTPUT_DIR)}")
        return save_path

    # ─── 单任务进度上报与 1s 刷新 ──────────────────────────

    def _setup_run_progress(
        self,
        run_context,
        engine: WorkflowEngine,
        *,
        flow_id: str,
        provides: Any = (),
        environment: str = "",
        enable_history: bool = True,
    ) -> None:
        """为单任务运行上下文绑定进度回调与（未声明显式进度时的）历史耗时估算。"""
        provides_set = frozenset(str(item) for item in (provides or ()) if item)
        run_context.progress_provides = provides_set
        run_context.progress_started_monotonic = run_context.active_clock.active_time()
        run_context.latest_progress = None
        if enable_history and "progress" not in provides_set and flow_id:
            from ...core.history.daily import try_estimate_task_duration
            run_context.progress_estimate = try_estimate_task_duration(
                flow_id, environment=environment,
            )
        else:
            run_context.progress_estimate = None

        signal = self.run_progress_updated
        if signal is not None:
            engine.set_progress_callback(
                lambda prog, run_id=run_context.task_run_id, sig=signal: sig.emit(run_id, prog)
            )
        timer = self._progress_tick_timer
        if timer is not None and not timer.isActive():
            timer.start()
        self._refresh_current_progress_ui()

    def _on_run_progress_updated(self, task_run_id: str, progress: Any) -> None:
        """接收工作流线程上报的 TaskProgress（已排队到 UI 线程）。"""
        manager = self._run_manager
        run_context = manager.run(task_run_id) if manager is not None else None
        if run_context is None:
            return
        prev_progress = run_context.latest_progress
        prev_stage = getattr(prev_progress, "lifecycle_stage", "") if prev_progress is not None else ""
        new_stage = getattr(progress, "lifecycle_stage", "") if progress is not None else ""
        if new_stage == "task" and prev_stage != "task":
            ts = getattr(progress, "updated_monotonic", 0.0) or run_context.active_clock.active_time()
            run_context.progress_started_monotonic = float(ts)
        run_context.latest_progress = progress
        view = run_context.progress_view()
        if view is not None:
            _emit_run_progress(self, run_context, view)
        if run_context is self._current_run_context:
            self._refresh_current_progress_ui()
        self._update_target_progress_cells()

    def _on_batch_task_progress(
        self,
        task_run_id: str,
        round_number: int,
        run_idx: int,
        script_id: str,
        script_name: str,
        view: Any,
    ) -> None:
        """接收批量工作线程上报的单任务进度，更新批量页、多目标列与插件事件。"""
        batch_tab = self._batch_tab
        if batch_tab is not None and callable(getattr(batch_tab, "update_run_task_progress", None)):
            batch_tab.update_run_task_progress(
                task_run_id, round_number, run_idx, script_id, script_name, view,
            )
        manager = self._run_manager
        run_context = manager.run(task_run_id) if manager is not None else None
        if run_context is not None and view is not None:
            _emit_run_progress(self, run_context, view)
        self._update_target_progress_cells()
        current_ctx = self._current_run_context if hasattr(self, "_current_run_context") else None
        if run_context is not None and run_context is current_ctx:
            self._refresh_current_progress_ui()

    def _progress_strip(self):
        return self._task_progress_strip if hasattr(self, "_task_progress_strip") else None

    def _other_run_count(self) -> int:
        """当前查看目标以外仍在运行的实例数。没有当前任务时，全部计入。"""
        manager = self._run_manager if hasattr(self, "_run_manager") else None
        count_of = getattr(manager, "active_count", None)
        if not callable(count_of):
            return 0
        total = int(count_of())
        current_ctx = self._current_run_context if hasattr(self, "_current_run_context") else None
        if current_ctx is not None:
            return max(0, total - 1)
        return total

    def _on_progress_tick(self) -> None:
        """1 秒定时刷新：更新已运行时间、平滑倒计时、历史推算进度与多目标列表。"""
        manager = self._run_manager
        if manager is None or not manager.is_any_running():
            timer = self._progress_tick_timer
            if timer is not None:
                timer.stop()
            widget = self._progress_strip()
            if widget is not None:
                widget.clear()
            return
        self._refresh_current_progress_ui()
        self._update_target_progress_cells()
        self._apply_tray_state()

    def _sync_batch_progress_cell(self, ctx: Any) -> None:
        """把批量当前子任务写进进度表单元格。顶栏另由本方法的调用方投影。"""
        metadata = getattr(ctx, "metadata", None) or {}
        if not metadata.get("batch"):
            return
        batch_tab = self._batch_tab
        progress_getter = getattr(metadata.get("batch_worker"), "current_task_progress", None)
        if (
            not callable(progress_getter)
            or batch_tab is None
            or not callable(getattr(batch_tab, "update_run_task_progress", None))
        ):
            return
        clock = getattr(ctx, "active_clock", None)
        paused = (
            ctx.state.value in (STATE_PAUSING, "paused")
            or bool(getattr(clock, "is_paused", False))
        )
        r_no, r_idx, s_id, s_name, b_view = progress_getter(
            now_monotonic=None, paused=paused,
        )
        batch_tab.update_run_task_progress(
            ctx.task_run_id, r_no, r_idx, s_id, s_name, b_view,
        )

    def _refresh_current_progress_ui(self) -> None:
        """把当前查看目标的进度投影到左侧页签上方的固定顶栏。"""
        ctx = self._current_run_context
        if ctx is not None:
            self._sync_batch_progress_cell(ctx)
        widget = self._progress_strip()
        if widget is None:
            return
        others = self._other_run_count()
        view = ctx.progress_view() if ctx is not None and callable(
            getattr(ctx, "progress_view", None)
        ) else None
        if view is None or ctx is None:
            widget.clear(others=others)
            return
        clock = getattr(ctx, "active_clock", None)
        paused = (
            ctx.state.value in (STATE_PAUSING, "paused")
            or bool(getattr(clock, "is_paused", False))
            or bool(getattr(view, "paused", False))
        )
        display_name = _format_progress_task_name(
            str(getattr(ctx, "name", "") or ""),
            str(getattr(ctx, "username", "") or ""),
        )
        widget.update_progress(
            view, task_name=display_name, paused=paused, others=others,
        )

    # ─── 运行事件广播（插件订阅） ──────────────────────────

    # ─── 运行按钮 ──────────────────────────────────────────

    def _emit_run_instance_state(self, context, state: str) -> None:
        signal = getattr(self, "run_instance_state_changed", None)
        if signal is not None:
            signal.emit(context.task_run_id, context.target_id, state)
        self._emit_concurrency_changed()

    def _emit_concurrency_changed(self) -> None:
        signal = getattr(self, "concurrency_changed", None)
        manager = getattr(self, "_run_manager", None)
        if signal is not None and manager is not None:
            signal.emit(manager.active_count())

    def _describe_running_user(self, username: str) -> str:
        """返回占用该用户的运行实例描述；没有占用返回空串。

        供批量等工作线程把「用户锁冲突」补成具体的目标和运行 ID。只读
        RunManager（内部自带锁），不碰任何控件。
        """
        manager = getattr(self, "_run_manager", None)
        if manager is None or not username:
            return ""
        for run in manager.all_runs():
            if run.username == username:
                return tr("占用目标 {target}，运行 {run_id}").format(
                    target=run.target_snapshot.display_name,
                    run_id=run.task_run_id[:8])
        from ...core.access import user_resource_lock_keys
        session_mgr = getattr(self, "_session_manager", None)
        users_dir = getattr(session_mgr, "_users_dir", None) if session_mgr is not None else None
        gate = self._get_execution_gate()
        leases = gate.active_leases()
        active_attr_keys = tuple(sorted({
            parts[1]
            for lease in leases
            if not lease.paused
            for key in lease.resource_keys
            if key.startswith("attr:")
            for parts in [key.split(":", 2)]
            if len(parts) >= 3 and parts[1]
        }))
        req_keys = frozenset(user_resource_lock_keys(
            username, users_dir=users_dir, exclusive_attrs=active_attr_keys,
        ))
        if req_keys:
            for lease in leases:
                if not lease.paused and lease.resource_keys and (lease.resource_keys & req_keys):
                    target_desc = lease.label or lease.target_id or lease.source
                    return tr("占用目标 {target}，用户 {user}").format(
                        target=target_desc,
                        user=lease.username or username)
        return ""

    def _start_denial(self):
        """返回当前选中目标被并发门禁拒绝的理由；允许启动时返回 None。

        判定只能来自 RunManager（能力真源），UI 不另算一套布尔条件。这里传空
        用户名：用户执行锁属于「点下去才知道」的即时冲突，而目标占用和 Lv1
        是用户按下按钮前就该看到的状态。
        """
        manager = getattr(self, "_run_manager", None)
        registry = getattr(self, "_execution_targets", None)
        target_id = registry.active_target_id if registry is not None else None
        if manager is None or not target_id:
            return None
        decision = manager.can_start(target_id=target_id, username="")
        return None if decision.allowed else decision

    def start_denied_label(self) -> str:
        """并发门禁拒绝时运行按钮应显示的文字；允许启动时返回空串。

        插件页面的运行按钮也订阅同一个状态，文案只在这里定义一次。
        """
        denial = self._start_denial()
        if denial is None:
            return ""
        from .execution_runs import StartDenial
        return (tr("需激活 Lv1")
                if denial.denial_code == StartDenial.LV1_REQUIRED
                else tr("已有任务运行"))

    def _notify_start_denied(self) -> None:
        """左下角状态栏 + 运行日志说明为什么开始执行是灰的。"""
        decision = self._start_denial()
        if decision is None:
            return
        self.append_log(f"[{tr('拒绝')}] {decision.reason}")
        self.statusBar().showMessage(decision.reason)

    def _daily_start_reason(self) -> str:
        if hasattr(self, "_workflow_configs"):
            selected_cfg = self._get_selected_flow_config()
            if selected_cfg is None:
                return tr("请选择一个脚本；列表为空时可刷新脚本或调整展示分组")
            from ...workflows.discovery import (
                format_missing_plugins_reason,
                missing_plugins_for_script,
            )
            missing = missing_plugins_for_script(selected_cfg)
            if missing:
                return format_missing_plugins_reason(missing)
        selector = getattr(self, "_daily_execution_user_selector", None)
        if selector is not None and not selector.resolve_username():
            return tr("请选择有效的执行用户")
        return ""

    def _refresh_daily_start_feedback(self):
        if self._running or other_task_running_label(self, "daily"):
            self.btn_run_workflow.setToolTip("")
            return
        feedback = getattr(self, "_daily_start_feedback", None)
        if feedback is not None:
            feedback.clear_failure()
        action_fn = getattr(self, "execution_start_action_label", None)
        start_label = action_fn() if callable(action_fn) else tr("开始执行")
        apply_idle_start(self.btn_run_workflow, feedback, self, idle_start_state(self),
                         self._hotkey_label(start_label, self._user_config.hotkeys.start),
                         self._daily_start_reason())

    def _refresh_run_button(self):
        """根据运行状态和定位状态刷新运行按钮，并广播状态给插件页面。"""
        run_state = self._run_state
        hk = self._user_config.hotkeys
        if submission_intercepts(self, "daily"):
            # 投递路由器接管：运行控制权在插件页，左区只保留入队入口。
            # 直跑作业运行中不计入接管，按钮保持停止语义。
            state = run_state if self._running else "idle"
            action_fn = getattr(self, "execution_start_action_label", None)
            start_label = action_fn() if callable(action_fn) else tr("加入队列")
            apply_idle_start(self.btn_run_workflow, getattr(self, "_daily_start_feedback", None),
                             self, "idle", self._hotkey_label(start_label, hk.start),
                             RunControlMixin._daily_start_reason(self))
            self.btn_run_workflow.setToolTip("")
        elif label := other_task_running_label(self, "daily"):
            state = run_state
            self.btn_run_workflow.setText(label)
            self.btn_run_workflow.setEnabled(False)
            apply_execution_button_style(self.btn_run_workflow, "disabled")
        elif run_state == STATE_STOPPING:
            state = STATE_STOPPING
            self.btn_run_workflow.setText(tr("停止中"))
            self.btn_run_workflow.setEnabled(False)
            apply_execution_button_style(self.btn_run_workflow, "stopping")
        elif self._running:
            state = run_state  # running 或 paused
            self.btn_run_workflow.setEnabled(True)
            self.btn_run_workflow.setText(self._hotkey_label(tr("停止"), hk.stop))
            apply_execution_button_style(self.btn_run_workflow, "stop")
        else:
            state = idle_start_state(self)
            action_fn = getattr(self, "execution_start_action_label", None)
            start_label = action_fn() if callable(action_fn) else tr("开始执行")
            apply_idle_start(self.btn_run_workflow, getattr(self, "_daily_start_feedback", None),
                             self, state, self._hotkey_label(start_label, hk.start),
                             RunControlMixin._daily_start_reason(self))
        if self._running or other_task_running_label(self, "daily"):
            show_running_feedback(getattr(self, "_daily_start_feedback", None),
                                  other_task_running_label(self, "daily"))
            self.btn_run_workflow.setToolTip("")
        self._refresh_pause_button()
        self.automation_state_changed.emit(state)
        self._emit_concurrency_changed()
        # 运行状态变化统一从这里过（开始/暂停/恢复/结束），连接信息列的颜色
        # 跟着这里刷新，不必在每个状态迁移点各写一遍。宿主可能只带部分混入
        # （测试替身、插件页），缺这个方法时跳过。
        apply_colors = getattr(self, "_apply_execution_target_colors", None)
        if callable(apply_colors):
            apply_colors()
        target_list = getattr(self, "execution_target_list", None)
        if target_list is not None:
            # 目标列表始终可切换查看；运行实例持有自己的冻结快照，切换
            # 只改变主页面投影，不会让正在执行的工作流改道。
            target_list.setEnabled(True)
            target_list.setToolTip("")
            refresh_targets = getattr(self, "_refresh_execution_targets_ui", None)
            if callable(refresh_targets):
                refresh_targets()
        # 运行中只许扫描、不许定位/连接：定位会替换窗口目标并 stop 掉旧目标的
        # capture，而那正是运行中引擎持有的同一个对象
        if hasattr(self, "_apply_locate_lock"):
            self._apply_locate_lock()
        # 任务开始/结束/暂停恢复都会走到这里：顺带刷新"后台模式"开关的锁定态
        # （定位后可自由切换，仅任务运行期间锁定）
        if hasattr(self, "_refresh_bg_mode_lock"):
            self._refresh_bg_mode_lock()

    # ─── 启停控制 ──────────────────────────────────────────

    def _on_start(self):
        """开始执行（F9 快捷键转发）按当前左侧 Tab 分发：
        插件 Tab 实现 ``f9_run()`` 则交由其处理，否则走通用工作流。"""
        intercepting = submission_intercepts(self, "daily")
        # 投递路由器接管时 F9 也是入队：运行控制权在插件页，运行中不短路
        if not intercepting and self._running:
            return
        # 入队只写调度队列，不要求目标已连接/空闲；仅直跑才拦这一层。
        if not intercepting:
            if not self._plan_allows_backend():
                self._notify_plan_unsupported()
                return
            if self._start_denial() is not None:
                self._notify_start_denied()
                return
        tabs = self._left_tabs
        widget = tabs.currentWidget() if tabs is not None else None
        runner = getattr(widget, 'f9_run', None)
        if callable(runner):
            runner()
        else:
            self._on_run_workflow()

    def _on_stop(self):
        """停止执行（转发到统一停止入口）"""
        self._request_stop()

    # ─── 插件工作流执行 ────────────────────────────────────

    def run_workflow_implementation(
        self,
        impl_name: str,
        flow_name: str,
        configure,
        *,
        execution_username: str | None = None,
        history_params=None,
    ):
        """插件页面启动已注册工作流实现的通用入口（异步）。

        通用脚手架：backend/布局校验 → 创建引擎与工作流实例 →
        session 接线 → 回调 ``configure(wf_instance, engine)`` 由插件
        写入专属参数并输出开始日志 → 启动工作流线程。

        内置类工作流不做场景预校验（无 DSL AST 可静态搜集），
        缺场景时运行到对应指令再报错。
        """
        if self._running:
            self._request_stop()
            return

        username = (
            execution_username
            if execution_username is not None
            else self._user_manager.get_active_user_name()
        )
        self._execution_username_snapshot = username
        if not username or username not in self._user_manager.list_users():
            self.append_log(tr("[错误] 请选择有效的执行用户"))
            report_start_failure(self, tr("请选择有效的执行用户"), impl_name)
            return

        if not self._backend_ready():
            if self._current_execution_target() is None:
                self.append_log(tr("[错误] 请先连接并选择执行目标"))
            elif self._backend == "adb":
                self.append_log(tr("[错误] 请先连接设备"))
            else:
                self.append_log(tr("[错误] 请先连接窗口"))
            return

        if not self._begin_automation(
            flow_name, username=username, execution_scope=impl_name,
        ):
            return
        run_context = self._current_run_context
        assert run_context is not None
        stop_check = run_context.stop_event.is_set

        layout_name = self.layout_combo.currentData()
        layout = self._layout_manager.load_layout(layout_name)
        if not layout:
            self.append_log(f"[错误] 无法加载布局: {layout_name}")
            self._end_automation(flow_name)
            report_start_failure(self, tr("无法加载布局：{name}").format(name=layout_name), impl_name)
            return

        # 窗口坐标
        target_snapshot = self._running_target_snapshot
        assert target_snapshot is not None
        window_left, window_top = resolve_window_offset(
            target_snapshot.kind, target_snapshot.window, target_snapshot.input_ctrl,
        )

        engine = build_device_engine(
            capture=target_snapshot.capture,
            ocr=run_context.ocr,
            input_ctrl=target_snapshot.input_ctrl,
            layout=layout,
            input_sim=self._user_config.input_sim,
            delay_params=self._user_config.delay_params,
            android_apps=self._user_config.android_apps,
            android_device=target_snapshot.device,
            run_env=self._selected_run_env(),
            window_left=window_left,
            window_top=window_top,
            stop_check=stop_check,
            soft_stop_check=run_context.soft_stop_event.is_set,
            pause_event=self._pause_event,
            active_clock=run_context.active_clock,
        )
        engine.window_rebind_hook = (
            lambda window, target_id=run_context.target_id:
            self._on_target_window_rebound(target_id, window)
        )
        engine.task_run_id = run_context.task_run_id
        engine.execution_target_snapshot = target_snapshot
        self._bind_engine_user(engine, username)
        from ...core.config.wf_configs import get_wf_config
        engine.workflow_config_snapshot = get_wf_config(impl_name)
        engine._ui_callback = self._create_ui_callback(run_context)
        self._current_engine = engine  # type: ignore[assignment]
        wf_instance = instantiate_class_workflow(
            impl_name,
            capture=target_snapshot.capture,
            ocr=run_context.ocr,
            input_ctrl=target_snapshot.input_ctrl,
            layout=layout,
            input_sim=self._user_config.input_sim,
            delay_params=self._user_config.delay_params,
            window_left=window_left,
            window_top=window_top,
            stop_check=stop_check,
            pause_event=self._pause_event,
        )

        # 插件写入专属参数（如判定器、部位选择等）并输出开始日志
        configure(wf_instance, engine)

        if history_params is None:
            wf_run_ctx = getattr(wf_instance, "run_ctx", {})
            try:
                history_params = _to_history_snapshot(wf_run_ctx)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"任务输入参数快照失败，使用文本快照: {exc}")
                history_params = {"run_context": str(wf_run_ctx)}

        self._start_workflow(
            impl_name, flow_name, lambda: engine.execute(wf_instance),
            record_history=True, username=username,
            params=history_params if history_params is not None else {},
            task_scope="dedicated",
        )

    def _bind_engine_user(self, engine: WorkflowEngine, username: str) -> None:
        """Bind all user-scoped runtime data to the launch-time user snapshot."""
        engine.session = self._session_manager.load(username)
        engine.run_username = username
        from ...core.users.document import load_user_metadata
        user = load_user_metadata(username, self._session_manager._users_dir)
        engine.user_attributes_snapshot = {
            username: dict(user.attributes) if user is not None else {}
        }
        # context 由 execute() 自动初始化为空 dict。
        engine._save_callback = self._session_manager.save_fn(
            username, engine.session)


# ─── 运行事件广播（模块级：不依赖宿主一定实现这些辅助方法） ─────────

def _iter_run_event_listeners(host: Any) -> tuple[Any, ...]:
    return tuple(getattr(host, "_run_event_listeners", ()) or ())


def _emit_run_event(host: Any, method: str, event: Any) -> None:
    for listener in _iter_run_event_listeners(host):
        try:
            getattr(listener, method)(event)
        except Exception:  # noqa: BLE001
            logger.exception("运行事件监听器回调失败: {}", method)


def _owner_event_fields(context: Any) -> dict[str, Any]:
    metadata = getattr(context, "metadata", None) or {}
    owner_meta = dict(metadata.get("owner_meta") or {})
    for key in (
        "has_batch_teardown", "entered_task", "failed_stage",
        "cleanup_ran", "cleanup_ok", "cleanup_error",
        "hook_return_value", "unit_skipped", "unattended_interrupted",
    ):
        if key in metadata:
            owner_meta.setdefault(key, metadata[key])
    return {
        "owner_id": str(metadata.get("owner_id", "") or "") or "direct",
        "task_run_id": str(getattr(context, "task_run_id", "") or ""),
        "target_id": str(getattr(context, "target_id", "") or ""),
        "username": str(getattr(context, "username", "") or ""),
        "owner_meta": owner_meta,
    }


def _emit_run_started(host: Any, context: Any) -> None:
    from ...runtime.plugins.runtime import RunStartedEvent
    _emit_run_event(host, "on_run_started", RunStartedEvent(
        **_owner_event_fields(context)))


def _emit_run_finished(
    host: Any, context: Any, status: str, *,
    error: str = "", final_user: str = "",
) -> None:
    from ...runtime.plugins.runtime import RunFinishedEvent
    _emit_run_event(host, "on_run_finished", RunFinishedEvent(
        **_owner_event_fields(context),
        status=status, error=error, final_user=final_user,
    ))


def _emit_stop_requested(host: Any, context: Any, *, pause_dispatch: bool) -> None:
    from ...runtime.plugins.runtime import StopRequestedEvent
    fields = _owner_event_fields(context)
    _emit_run_event(host, "on_stop_requested", StopRequestedEvent(
        owner_id=fields["owner_id"],
        task_run_id=fields["task_run_id"],
        pause_dispatch=pause_dispatch,
        owner_meta=fields["owner_meta"],
    ))


def _emit_run_control_changed(host: Any) -> None:
    from ...runtime.plugins.runtime import RunControlChangedEvent
    context = getattr(host, "_current_run_context", None)
    run_state = str(getattr(host, "_run_state", "idle"))
    lifecycle_active = (
        context is None and run_state in ("running", STATE_PAUSING, "paused"))
    metadata = (getattr(context, "metadata", None) or {}) if context is not None else {}
    _emit_run_event(host, "on_run_control_changed", RunControlChangedEvent(
        owner_id=str(metadata.get("owner_id", "") or "") or "direct",
        task_run_id=str(getattr(context, "task_run_id", "") or "") if context else "",
        run_state=run_state,
        lifecycle_active=lifecycle_active,
        owner_meta=dict(metadata.get("owner_meta") or {}),
    ))
def _format_progress_task_name(name: str, username: str) -> str:
    """统一日常进度展示标题为「任务名 · 用户名」（已含用户名时不重复拼接）。"""
    clean_name = name.strip()
    clean_user = username.strip()
    if not clean_user:
        return clean_name
    if not clean_name:
        return clean_user
    if clean_name == clean_user or clean_name.endswith(f" · {clean_user}"):
        return clean_name
    return f"{clean_name} · {clean_user}"


def _emit_run_progress(host: Any, context: Any, view: Any) -> None:
    """向实现了可选 ``on_run_progress`` 回调的插件监听器广播进度。"""
    from ...runtime.plugins.runtime import RunProgressEvent
    fields = _owner_event_fields(context)
    payload = view.to_dict() if hasattr(view, "to_dict") else dict(view or {})
    event = RunProgressEvent(
        owner_id=fields["owner_id"],
        task_run_id=fields["task_run_id"],
        target_id=fields["target_id"],
        username=fields["username"],
        progress=payload,
        owner_meta=fields["owner_meta"],
    )
    for listener in _iter_run_event_listeners(host):
        handler = getattr(listener, "on_run_progress", None)
        if not callable(handler):
            continue
        try:
            handler(event)
        except Exception:  # noqa: BLE001
            logger.exception("运行进度监听器回调失败: on_run_progress")
