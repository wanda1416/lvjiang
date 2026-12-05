"""主窗口运行控制的 Android 执行通道恢复逻辑。"""

import threading
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, cast

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QMessageBox, QWidget

from ...i18n import tr
from .run_worker import _StreamRecheckBridge

# 顶部上下文选择器的锁定原因。定义在这里而不是 window.py：window 已经
# import 本模块，反向 import 会成环。
LOCK_REASON_BATCH = "batch"
LOCK_REASON_PLAN = "plan"
LOCK_REASON_RUNNING = "running"

# 方案下拉的「不使用方案」项，userData 为空串。
PLAN_CUSTOM_LABEL = "-" + tr('自定义') + " -"

# automation_state_changed 的非常规状态。订阅方必须显式处理——
# 它们的 else 分支都会把未知状态当成「就绪」。
STATE_PLAN_UNSUPPORTED = "plan_unsupported"
#: 目标空闲但并发门禁不允许再起一个任务（当前仅 Lv1 未激活会命中）
STATE_START_DENIED = "start_denied"
STATE_PAUSING = "pausing"
STATE_STOPPING = "stopping"
STATE_WAITING_TARGET = "waiting_target"


class RecoveryPhase(StrEnum):
    """单个运行目标的通道恢复阶段（弹窗、横幅与左侧状态的唯一真源）。"""

    NORMAL = "normal"
    AUTO_RECOVERING = "auto_recovering"
    AWAITING_CONFIRM = "awaiting_confirm"
    RESUMING = "resuming"


@dataclass
class _TargetRecoveryState:
    """按 target_id 维护的恢复态；重连换代后仍由目标级持有，不随旧设备丢失。"""

    phase: RecoveryPhase = RecoveryPhase.NORMAL
    kind: str = "connection"
    detail: str = ""
    channel_reconnected: bool = False


class _AndroidRecoveryMixin:
    _adb_banner_target_id: str | None
    _stream_recheck_bridge: _StreamRecheckBridge | None

    # ─── Android 执行通道恢复状态机 ────────────────────────

    def _target_recovery_states(self) -> dict[str, _TargetRecoveryState]:
        states = getattr(self, "_target_recovery_state_by_target", None)
        if states is None:
            states = {}
            self._target_recovery_state_by_target = states
        return states

    def _get_target_recovery_state(self, target_id: str) -> _TargetRecoveryState:
        return self._target_recovery_states().get(target_id, _TargetRecoveryState())

    def _clear_target_recovery_state(self, target_id: str) -> None:
        self._target_recovery_states().pop(target_id, None)

    @staticmethod
    def _recovery_banner_text(state: _TargetRecoveryState) -> str:
        """统一生成运行态恢复横幅文案（弹窗与顶部红条语义保持一致）。"""
        if state.phase == RecoveryPhase.RESUMING:
            return tr("⏳ 正在重新检查执行通道并恢复运行，按 F10 可停止任务...")
        if state.channel_reconnected:
            return tr(
                "⚠ 设备已重连，执行通道等待确认：确认游戏画面无误后点击「重新检查」继续；"
                "无法恢复时请按 F10 停止任务"
            )
        if state.kind == "stream":
            return tr("⚠ 画面流中断：处理后点「重新检查」继续；无法恢复请按 F10 停止任务")
        return tr(
            "⚠ 执行通道等待确认：处理问题后点击「重新检查」；"
            "无法恢复时请按 F10 停止任务"
        )

    @staticmethod
    def _recovery_dialog_content(
        target, state: _TargetRecoveryState,
    ) -> tuple[str, str]:
        """按当前恢复阶段生成阻断确认弹窗的标题与正文。"""
        if state.channel_reconnected:
            title = tr("设备已重连，等待确认继续")
            text = tr(
                "{name} 已重新连接成功。\n\n"
                "原中断原因：{error}\n\n"
                "为避免重连期间手机画面已切换导致误操作，请先确认手机已回到正确游戏界面，"
                "再选择是继续运行；选择否停止该目标任务。"
                "关掉本提示不会停止任务，顶部横幅会一直保留。"
            ).format(name=target.display_name, error=state.detail or tr("执行通道曾中断"))
            return title, text
        if state.kind == "stream":
            title = tr("等待画面恢复")
            text = tr(
                "{name} 的画面流中断，自动恢复没有成功。\n{error}\n\n"
                "请检查手机（是否息屏、游戏是否被切走、USB／无线是否正常）后"
                "选择是重新检查；选择否停止该目标任务。"
                "关掉本提示不会停止任务，顶部横幅会一直保留。"
            ).format(name=target.display_name, error=state.detail)
            return title, text
        title = tr("等待设备恢复")
        text = tr(
            "{name} 的连接恢复未完成。\n{error}\n\n"
            "请恢复 ADB／手机代理连接后选择是重新检查；选择否停止该目标任务。"
        ).format(name=target.display_name, error=state.detail)
        return title, text

    def _on_target_reconnected_during_recovery(self, target_id: str) -> None:
        """运行中处于人工确认等待时重连成功：只修通道并刷新提示，不自动放行任务。"""
        target = self._execution_targets.get(target_id)
        if target is None:
            return
        states = self._target_recovery_states()
        state = states.get(target_id)
        if state is None or state.phase == RecoveryPhase.NORMAL:
            state = _TargetRecoveryState(
                phase=RecoveryPhase.AWAITING_CONFIRM,
                kind="connection",
                detail="",
                channel_reconnected=True,
            )
        else:
            state.phase = RecoveryPhase.AWAITING_CONFIRM
            state.channel_reconnected = True
        states[target_id] = state

        dialogs = getattr(self, "_connection_recovery_dialogs", None)
        if dialogs and target_id in dialogs:
            title, text = self._recovery_dialog_content(target, state)
            box = dialogs[target_id]
            try:
                box.setWindowTitle(title)
                box.setText(text)
            except RuntimeError:
                dialogs.pop(target_id, None)

        self._show_channel_banner(target_id, self._recovery_banner_text(state))
        if target_id == self._execution_targets.active_target_id:
            status_bar = getattr(self, "statusBar", None)
            if callable(status_bar):
                status_bar().showMessage(tr(
                    "设备已重连，请确认游戏画面无误后选择继续或点击顶部「重新检查」"))

    def _on_adb_connection_lost(self, target_id: str, error_msg: str, device=None):
        """某台 ADB 设备断连；仅运行目标可以打断当前任务。

        `device` 是发起通知的那条连接。重连替换目标后旧设备仍可能被在飞执行链
        持有：若旧设备已结束等待（`waiting=False`），其晚到的队列信号必须丢弃，
        不得把已恢复的运行任务重新打回 `WAITING_TARGET`；若旧设备仍确实阻塞在
        `wait_for_user`，则不改动新目标的 `connected` 就绪态，仅同步确认等待 UI。
        """
        target = self._execution_targets.get(target_id)
        if target is None:
            return
        run_context = self._run_manager.run_for_target(target_id)
        source_device = device if device is not None else getattr(target, "device", None)
        coordinator = getattr(source_device, "recovery_coordinator", None)
        waiting_kind = str(getattr(coordinator, "waiting_kind", "") or "connection")

        # 已被替换的旧设备若不再处于等待中，说明这是跨线程晚到的过期断连信号，
        # 绝不能把正在新通道上正常跑的任务重新打回等待态。
        if (
            device is not None
            and device is not target.device
            and run_context is not None
            and not getattr(coordinator, "waiting", False)
        ):
            return

        if device is None or device is target.device:
            # 「等待画面流恢复」或「不确定动作确认」时设备本身是好的，不能标成离线——
            # 否则开始/批量启动会被"请先连接设备"挡住。
            target.status = "connected" if waiting_kind in {
                "uncertain_action", "stream"} else "offline"
        self._refresh_execution_targets_ui()
        if run_context is None:
            if target_id == self._execution_targets.active_target_id:
                self._sync_active_target_compat()
                self._refresh_run_button()
            self.append_log(
                f"[警告] 非运行目标 {target.display_name} 已离线: {error_msg}")
            return
        if run_context.stop_event.is_set():
            return

        channel_reconnected = bool(
            device is not None and device is not target.device and target.ready
        )
        state = _TargetRecoveryState(
            phase=RecoveryPhase.AWAITING_CONFIRM,
            kind=waiting_kind,
            detail=error_msg,
            channel_reconnected=channel_reconnected,
        )
        self._target_recovery_states()[target_id] = state

        from .execution_runs import RunState
        self._run_manager.set_state(
            run_context.task_run_id, RunState.WAITING_TARGET)
        self._emit_run_instance_state(
            run_context, RunState.WAITING_TARGET.value)
        sync_state = getattr(self, "_sync_projected_run_state", None)
        if callable(sync_state):
            sync_state(run_context, RunState.WAITING_TARGET.value)
        self._refresh_execution_targets_ui()
        message = tr(
            "[警告] 执行通道等待确认，请处理 {name} 的问题后点击重新检查；"
            "若无法恢复，请按 F10 停止任务后重新连接: {error}").format(
                name=target.display_name, error=error_msg)
        self.append_log(message)
        self._show_connection_recovery_question(
            target, run_context, error_msg, state=state,
        )
        self._show_channel_banner(target_id, self._recovery_banner_text(state))
        if target_id != self._execution_targets.active_target_id:
            return
        self.statusBar().showMessage(tr(
            "设备执行通道等待确认，请处理问题后重新检查；无法恢复时请停止任务"))

    def _on_stream_lost(self, target_id: str, kind: str, detail: str, device=None):
        """画面流故障（来自解码线程）：空闲时挂横幅，运行中先交自动恢复阶梯。

        运行中解码线程刚收到 EOF 时自动重试尚未开始；只有 `recover_stream` 耗尽
        自动重试并真正阻塞在 `wait_for_user(kind="stream")` 时，才由统一入口
        `_on_adb_connection_lost` 置 `WAITING_TARGET`、弹确认框并挂红条，避免还没
        重试就弹窗报错或与自动恢复互相打架。
        """
        target = self._execution_targets.get(target_id)
        if target is None:
            return
        self._abort_recording_for_target(target_id, tr("画面流中断"))
        self.append_log(tr("[警告] {name} 画面流中断：{reason}").format(
            name=target.display_name, reason=detail))
        if target_id == self._execution_targets.active_target_id:
            label = getattr(self, "preview_label", None)
            if label is not None and label.isVisible():
                label.setText(tr("画面已中断，正在恢复…"))
        run_context = self._run_manager.run_for_target(target_id)
        if run_context is None:
            # 空闲时段不弹窗：挂机时不该被反复打扰，横幅与日志足够提示
            self._show_channel_banner(
                target_id,
                tr("⚠ 画面流已中断：点「重新检查」重试，或断开重连设备"))
            self._refresh_execution_targets_ui()
            return
        if run_context.stop_event.is_set():
            return

        states = self._target_recovery_states()
        current_state = states.get(target_id)
        if current_state is not None and current_state.phase == RecoveryPhase.AWAITING_CONFIRM:
            # 原本已在人工确认态（例如重连后的新流又断了）：取消「已重连」标记并同步提示。
            current_state.channel_reconnected = False
            current_state.detail = detail
            self._show_channel_banner(target_id, self._recovery_banner_text(current_state))
            dialogs = getattr(self, "_connection_recovery_dialogs", None)
            if dialogs and target_id in dialogs:
                title, text = self._recovery_dialog_content(target, current_state)
                try:
                    dialogs[target_id].setWindowTitle(title)
                    dialogs[target_id].setText(text)
                except RuntimeError:
                    dialogs.pop(target_id, None)
        else:
            states[target_id] = _TargetRecoveryState(
                phase=RecoveryPhase.AUTO_RECOVERING,
                kind="stream",
                detail=detail,
                channel_reconnected=False,
            )
        self._refresh_execution_targets_ui()
        if target_id != self._execution_targets.active_target_id:
            return
        self.statusBar().showMessage(tr("画面流中断，任务正在等待恢复"))

    def _channel_banner_texts(self) -> dict[str, str]:
        """每条横幅的文案按目标保存。

        切到别的目标时不能继续显示这台设备的提示，切回来又得能恢复——所以文案
        必须按目标记住，而不是只留最后一次设置的那一条。
        """
        texts = getattr(self, "_channel_banner_text_by_target", None)
        if texts is None:
            texts = {}
            self._channel_banner_text_by_target = texts
        return texts

    def _show_channel_banner(self, target_id: str, text: str) -> None:
        """记录并显示通道横幅；非当前查看目标只记录，等切回来再显示。"""
        self._channel_banner_texts()[target_id] = text
        if target_id != self._execution_targets.active_target_id:
            return
        banner = getattr(self, "_adb_banner", None)
        if banner is None:
            return
        label = getattr(self, "_adb_banner_label", None)
        if label is not None:
            label.setText(text)
        btn = getattr(self, "_adb_banner_btn", None)
        if btn is not None:
            try:
                btn.clicked.disconnect()
            except TypeError:
                pass
            btn.clicked.connect(self._resume_adb)
        self._adb_banner_target_id = target_id
        banner.setVisible(True)

    def _hide_channel_banner(self, target_id: str) -> None:
        """收起某目标的横幅。

        按**归属**判断而不是「它此刻是不是当前目标」：目标被移除后
        ``active_target_id`` 会变，按 active 判断会把这些横幅变成谁也收不掉的
        无主残留（断开连接后横幅一直挂着就是这个原因）。
        """
        self._channel_banner_texts().pop(target_id, None)
        if self._adb_banner_target_id != target_id:
            return
        self._drop_channel_banner()

    def _drop_channel_banner(self) -> None:
        """无条件收起横幅：目标已断开/被移除，没有可归属的对象了。"""
        self._adb_banner_target_id = None
        banner = getattr(self, "_adb_banner", None)
        if banner is not None:
            banner.setVisible(False)

    def _sync_channel_banner(self) -> None:
        """按当前查看目标重新应用横幅。

        横幅显示时要求「它就是当前目标」，但切换目标并不重新评估横幅，
        于是看 B 目标时会继续挂着 A 的「画面流已中断」。切目标统一走这里。
        """
        target_id = self._execution_targets.active_target_id
        text = self._channel_banner_texts().get(target_id) if target_id else None
        if text is None:
            self._drop_channel_banner()
            return
        self._show_channel_banner(target_id, text)

    def _show_connection_recovery_question(
        self, target, run_context, error_msg,
        *, kind: str = "connection", channel_reconnected: bool = False,
        state: _TargetRecoveryState | None = None,
    ):
        """设备恢复属于安全交互，不走无人值守工作流弹窗自动处理。"""
        from PyQt6.QtCore import QTimer

        existing: dict[str, Any] | None = getattr(
            self, '_connection_recovery_dialogs', None)
        dialogs: dict[str, Any] = existing if existing is not None else {}
        if existing is None:
            self._connection_recovery_dialogs = dialogs
        effective_state = state or _TargetRecoveryState(
            phase=RecoveryPhase.AWAITING_CONFIRM,
            kind=kind,
            detail=error_msg,
            channel_reconnected=channel_reconnected,
        )
        title, text = self._recovery_dialog_content(target, effective_state)
        if target.id in dialogs:
            dialogs[target.id].setWindowTitle(title)
            dialogs[target.id].setText(text)
            return
        box = QMessageBox(QMessageBox.Icon.Warning, title, text,
                          QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                          cast(QWidget, self))
        box.setDefaultButton(QMessageBox.StandardButton.No)
        box.setWindowModality(Qt.WindowModality.NonModal)
        dialogs[target.id] = box
        timer = QTimer(box)
        timer.setInterval(200)

        dismissed = False

        def current():
            return self._run_manager.run_for_target(target.id) is run_context

        def dismiss_silently() -> None:
            nonlocal dismissed
            if dismissed:
                return
            dismissed = True
            timer.stop()
            dialogs.pop(target.id, None)
            try:
                box.finished.disconnect(finish)
            except (TypeError, RuntimeError):
                pass
            try:
                box.close()
                box.deleteLater()
            except RuntimeError:
                pass

        def finish(answer):
            if dismissed:
                return
            timer.stop()
            dialogs.pop(target.id, None)
            if current() and not run_context.stop_event.is_set():
                from .execution_runs import RunState
                if answer == QMessageBox.StandardButton.Yes:
                    cur_state = self._target_recovery_states().get(target.id)
                    if cur_state is not None:
                        cur_state.phase = RecoveryPhase.RESUMING
                        if target.id in self._channel_banner_texts():
                            self._show_channel_banner(
                                target.id, self._recovery_banner_text(cur_state))
                    if target.resume_event is not None:
                        target.resume_event.set()
                    self.append_log(tr("[操作] 重新检查执行通道"))
                elif answer == QMessageBox.StandardButton.No:
                    run_context.stop_event.set()
                    if run_context.pause_event is not None:
                        run_context.pause_event.set()
                    if target.resume_event is not None:
                        target.resume_event.set()
                    self._clear_target_recovery_state(target.id)
                    self._run_manager.set_state(run_context.task_run_id, RunState.STOPPING)
                    self._emit_run_instance_state(run_context, RunState.STOPPING.value)
                    sync_state = getattr(self, "_sync_projected_run_state", None)
                    if callable(sync_state):
                        sync_state(run_context, RunState.STOPPING.value)
                    self._hide_channel_banner(target.id)
                    refresh_targets = getattr(self, "_refresh_execution_targets_ui", None)
                    if callable(refresh_targets):
                        refresh_targets()
                    self.append_log(tr("[操作] 停止等待恢复的任务"))
                else:
                    # 关窗（X / Esc）只是收起提示：恢复等待没有超时，
                    # 关掉弹窗不能被当成"用户选择停止"。
                    self.append_log(tr(
                        "[提示] 已收起恢复提示，任务仍在等待通道恢复；"
                        "可点顶部横幅「重新检查」或按 F10 停止"))
            box.deleteLater()

        def poll():
            if not current() or run_context.stop_event.is_set():
                dismiss_silently()

        box._dismiss_silently = dismiss_silently  # type: ignore[attr-defined]
        box.finished.connect(finish)
        timer.timeout.connect(poll)
        timer.start()
        box.show()

    def _dismiss_connection_recovery_question(self, target_id: str) -> None:
        """恢复成功后静默关闭该目标的恢复弹窗，不触发 Yes/No/Esc 业务分支。"""
        dialogs = getattr(self, "_connection_recovery_dialogs", None)
        if not dialogs:
            return
        box = dialogs.get(target_id)
        if box is None:
            return
        dismiss = getattr(box, "_dismiss_silently", None)
        if callable(dismiss):
            dismiss()
            return
        dialogs.pop(target_id, None)
        try:
            box.close()
            box.deleteLater()
        except RuntimeError:
            pass

    def _on_adb_connection_restored(self, target_id: str):
        from .execution_runs import RunState
        target = self._execution_targets.get(target_id)
        if target is None:
            return
        target.status = "connected"
        target.input_kind = str(getattr(target.input_ctrl, "kind", "") or "")
        self._clear_target_recovery_state(target_id)
        run_context = self._run_manager.run_for_target(target_id)
        restored_state: RunState | None = None
        if run_context is not None and run_context.state == RunState.WAITING_TARGET:
            if not run_context.stop_event.is_set():
                restored_state = (
                    RunState.PAUSED
                    if run_context.pause_event is not None
                    and not run_context.pause_event.is_set()
                    else RunState.RUNNING
                )
                self._run_manager.set_state(run_context.task_run_id, restored_state)
                self._emit_run_instance_state(run_context, restored_state.value)
                sync_state = getattr(self, "_sync_projected_run_state", None)
                if callable(sync_state):
                    sync_state(run_context, restored_state.value)
        self._dismiss_connection_recovery_question(target_id)
        self._refresh_execution_targets_ui()
        self._hide_channel_banner(target_id)
        if (
            restored_state is not None
            and target_id == self._execution_targets.active_target_id
        ):
            status_bar = getattr(self, "statusBar", None)
            if callable(status_bar):
                status_bar().showMessage(
                    tr("执行通道已恢复，任务处于暂停状态")
                    if restored_state == RunState.PAUSED
                    else tr("执行通道已恢复，任务继续运行")
                )

    def _has_run_waiter(self) -> bool:
        """是否真有一条命令阻塞在恢复等待里。

        ``waiting`` 只在 ``AndroidRecovery.wait_for_user`` 期间为真。任务已经结束
        但 ``_current_run_context`` 还留着旧引用时它为假——此时点「重新检查」只是
        往一个没人等的 Event 上 set 一次，横幅不会动。横幅的空闲分支因此必须能
        分辨「有人在等」和「只是提示」，否则那个按钮点了等于没点。
        """
        target = self._execution_targets.get(self._execution_targets.active_target_id)
        target_dev = getattr(target, "device", None)
        live_fn = getattr(self, "_live_target_devices", None)
        target_id = getattr(target, "id", None)
        devices = (
            live_fn(target_id, extra=target_dev)
            if target_id and callable(live_fn)
            else ([target_dev] if target_dev is not None else [])
        )
        coordinators = [
            coord
            for dev in devices
            if (coord := getattr(dev, "recovery_coordinator", None)) is not None
        ]
        if coordinators:
            return any(bool(getattr(coord, "waiting", False)) for coord in coordinators)
        # 没有恢复协调器（窗口目标、测试替身）：退回按运行实例状态判断。
        from .execution_runs import RunState
        context = getattr(self, "_current_run_context", None)
        return getattr(context, "state", None) == RunState.WAITING_TARGET

    def _resume_adb(self):
        """响应横幅上的「重新检查」。

        有人在等恢复时唤醒它继续原来的重试链；空闲时没有任何等待者，横幅只是
        一条提示，改为**直接重建画面流**——否则这个按钮点了没有任何效果，横幅
        会一直挂在那里直到重启应用。
        """
        # 横幅只为当前查看目标显示，因此唤醒的也必须是该目标的运行实例
        run_context = getattr(self, "_current_run_context", None)
        if run_context is not None:
            dialogs = getattr(self, '_connection_recovery_dialogs', {})
            box = dialogs.get(run_context.target_id)
            if box is not None:
                from PyQt6.QtWidgets import QMessageBox
                box.done(QMessageBox.StandardButton.Yes)
                return
        resume_event = self._run_resume_event(run_context)
        if resume_event is not None and self._has_run_waiter():
            if run_context is not None:
                cur_state = self._target_recovery_states().get(run_context.target_id)
                if cur_state is not None:
                    cur_state.phase = RecoveryPhase.RESUMING
                    if run_context.target_id in self._channel_banner_texts():
                        self._show_channel_banner(
                            run_context.target_id, self._recovery_banner_text(cur_state))
            resume_event.set()
            self.statusBar().showMessage(tr("正在重新检查设备执行通道..."))
            self.append_log(tr("[操作] 重新检查设备执行通道"))
            return
        run_manager = getattr(self, "_run_manager", None)
        run_is_active = (
            run_context is not None
            and (
                run_manager is None
                or run_manager.run_for_target(run_context.target_id) is run_context
            )
        )
        if run_is_active:
            # 运行实例仍存活但当前不在阻塞等待（例如已进入 RESUMING 正在重试），
            # 绝不能跌落到空闲画面流重建与工作线程并发争抢 capture.restart()。
            if self._get_target_recovery_state(run_context.target_id).phase == RecoveryPhase.RESUMING:
                self.statusBar().showMessage(tr("正在重新检查设备执行通道..."))
            return
        self._recheck_active_stream()

    def _recheck_active_stream(self) -> bool:
        """空闲时重建当前目标的画面流；返回是否已接管这次点击。

        横幅在空闲状态下也会显示（避免启动任务后才发现断流），所以必须给它一条
        真的能消掉的路：``restart()`` 会重建整个 scrcpy 会话并清故障标记，成功
        即收起横幅，失败则把原因写回横幅，允许再试。

        ``restart()`` 是阻塞调用（adb push / forward / 等协议头与首帧），必须放到
        工作线程，否则点一下按钮界面就冻住。
        """
        from ...core.android import AndroidStreamCapture

        target_id = self._execution_targets.active_target_id
        target = self._execution_targets.get(target_id) if target_id else None
        if target is None or target.handle is None:
            return False
        capture = target.handle.binding().capture
        if not isinstance(capture, AndroidStreamCapture):
            # 单帧截图没有流可重建；横幅只可能来自上一次 scrcpy 会话，直接收掉。
            self._hide_channel_banner(target_id)
            self.append_log(tr("[操作] 当前目标是单帧截图，没有可重建的画面流，已收起提示"))
            return True
        bridges = self._stream_recheck_bridges()
        if target_id in bridges:
            self.append_log(tr("[画面流] 正在重建中，请稍候"))
            return True

        bridge = _StreamRecheckBridge(target_id)
        bridge.finished.connect(
            lambda tid, ok, detail, cap=capture, br=bridge:
            self._on_stream_recheck_finished(
                tid, ok, detail, capture=cap, bridge=br))
        bridges[target_id] = bridge
        self._stream_recheck_bridge = bridge
        self.statusBar().showMessage(tr("正在重建画面流..."))
        self.append_log(tr("[操作] 重新检查画面流"))

        def work() -> None:
            ok = False
            detail = ""
            try:
                ok = bool(capture.restart())
                if not ok:
                    detail = str(
                        getattr(capture, "last_error", "")
                        or getattr(capture, "last_fault_detail", "") or "")
            except Exception as exc:  # noqa: BLE001 重建失败要回落到横幅，不能炸线程
                detail = str(exc)
            bridge.finished.emit(target_id, ok, detail)

        threading.Thread(target=work, name="stream-recheck", daemon=True).start()
        return True

    def _stream_recheck_bridges(self) -> dict[str, _StreamRecheckBridge]:
        bridges = getattr(self, "_stream_recheck_bridges_by_target", None)
        if bridges is None:
            bridges = {}
            self._stream_recheck_bridges_by_target = bridges
        return bridges

    def _on_stream_recheck_finished(
        self, target_id: str, ok: bool, detail: str, *,
        capture=None, bridge=None,
    ) -> None:
        """空闲重建结果回到主线程：校验当前绑定实例后更新横幅。"""
        bridges = self._stream_recheck_bridges()
        if bridge is None or bridges.get(target_id) is bridge:
            bridges.pop(target_id, None)
        self._stream_recheck_bridge = next(iter(bridges.values()), None)
        target = self._execution_targets.get(target_id)
        if target is None:
            return
        if capture is not None and (
            target.handle is None or target.handle.binding().capture is not capture
        ):
            return
        if ok:
            self.append_log(tr("[画面流] 已恢复"))
            self.statusBar().showMessage(tr("画面流已恢复"))
            self._hide_channel_banner(target_id)
            return
        reason = detail or tr("未知原因")
        self.append_log(tr("[警告] 画面流重建失败：{reason}").format(reason=reason))
        self.statusBar().showMessage(tr("画面流仍未恢复"))
        self._show_channel_banner(
            target_id,
            tr("⚠ 画面流仍不可用：{reason}；可再次点「重新检查」或断开重连设备")
            .format(reason=reason))

