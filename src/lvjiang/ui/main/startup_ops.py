"""启动检查链混入类 - 公告 → 版本更新 → 匿名统计同意 → 统计上报

前四步串行，顺序是有意的：前三步都是模态对话框，只能一个接一个弹；
上报排在最后是因为它没有 UI，不该拖慢前面弹窗的展示时机。每一步无论
成功还是失败都必须推进下一步，任何一环的网络故障都不能卡住启动流程。

在线配置在读取场景之前安装，不在这条界面链里。

各 checker/reporter 都要挂在 self 上防止被 GC（Qt 对象的 Python 端
引用一旦释放，底层线程还没跑完就会被回收）。

依赖主类提供：QMainWindow 自身（作为各对话框的 parent）。
"""


class StartupOpsMixin:
    """启动期检查链混入类"""

    def _startup_chain_closed(self) -> bool:
        """关闭流程一旦开始，就不再新起网络线程。

        公告检查失败会立刻把链推进到版本检查，若此时用户正在关闭窗口，就会在
        收线之后又冒出一个运行中的 QThread；窗口销毁时 Qt 会直接
        ``qFatal``（QThread: Destroyed while thread is still running）把进程打断。
        """
        return bool(getattr(self, "_shutting_down", False))

    def check_update_on_startup(self):
        """启动时先检查公告，处理完成后再检查版本更新。"""
        if self._startup_chain_closed():
            return
        from ...core.telemetry.consent import NetFeature, is_network_feature_enabled
        if not is_network_feature_enabled(NetFeature.ANNOUNCEMENT):
            self._start_update_check_on_startup()
            return
        from ...core.updates.announcement import (
            AnnouncementFetchResult,
            applicable_notices,
            cache_manifest,
            get_last_notice_version,
            mark_notice_version,
            should_prompt_manifest,
        )
        from ..notices.announcement_checker import AnnouncementChecker

        checker = AnnouncementChecker(self)

        def continue_to_update():
            self._start_update_check_on_startup()

        def on_finished(result: AnnouncementFetchResult):
            try:
                if self._startup_chain_closed():
                    return
                manifest = result.manifest
                cache_manifest(manifest, result.etag)
                if should_prompt_manifest(manifest):
                    from ..notices.announcement_dialog import AnnouncementDialog
                    notices = applicable_notices(manifest)
                    dialog = AnnouncementDialog(
                        manifest, notices, self, allow_refresh=False)
                    dialog.exec()
                    # 窗口确实展示并关闭后才推进，避免拉取成功但弹窗失败时吞公告。
                    mark_notice_version(manifest.notice_version)
                elif manifest.notice_version > get_last_notice_version():
                    # 新清单没有覆盖当前客户端，也无需在以后每次启动重复判断。
                    mark_notice_version(manifest.notice_version)
            finally:
                continue_to_update()

        checker.succeeded.connect(on_finished)
        checker.error.connect(lambda _message: continue_to_update())
        checker.finished.connect(checker.deleteLater)
        checker.start()
        self._startup_announcement_checker = checker  # 防止被 GC

    def _start_update_check_on_startup(self):
        """公告检查完成后执行原有的静默版本检查，再串上统计的同意提示与上报。"""
        if self._startup_chain_closed():
            return
        from ...core.telemetry.consent import NetFeature, is_network_feature_enabled
        if not is_network_feature_enabled(NetFeature.UPDATE):
            self._continue_after_update_check()
            return
        from ...core.updates.release import should_prompt_update
        from ..background import UpdateChecker

        checker = UpdateChecker(self)

        def on_finished(release):
            try:
                if self._startup_chain_closed():
                    return
                if not should_prompt_update(release.version):
                    return  # 用户已选择跳过此版本

                from ..notices.update_dialog import UpdateDialog
                dialog = UpdateDialog(release, self)
                dialog.exec()  # 用户选择"继续使用"时直接关闭对话框
            finally:
                self._continue_after_update_check()

        def on_error(_error_msg: str):
            self._continue_after_update_check()  # 启动时检查失败静默忽略

        checker.succeeded.connect(on_finished)
        checker.error.connect(on_error)
        checker.finished.connect(checker.deleteLater)
        # 关闭时只断结果回调。deleteLater 留在 QThread.finished 上。
        self._startup_update_slots = (
            (checker.succeeded, on_finished),
            (checker.error, on_error),
        )
        checker.start()
        self._startup_update_checker = checker  # 防止被 GC

    def _continue_after_update_check(self):
        """更新检查（成功或失败）之后：首启同意提示 → 启动期统计上报。

        同意提示放在这里而不是更早，是因为它是模态对话框，与公告/更新
        弹窗一样只能串行；上报放最后，因为它没有 UI，用户感知不到，
        也不该拖慢前面两个弹窗的展示时机。
        """
        if self._startup_chain_closed():
            return
        from ..notices.telemetry_consent_dialog import maybe_prompt_and_record
        maybe_prompt_and_record(self)
        self._start_feedback_inbox_check_on_startup()


    def _start_feedback_inbox_check_on_startup(self):
        """公告与更新之后检查未读官方回复；失败静默，不得阻断启动。"""
        if self._startup_chain_closed():
            return
        from ...core.telemetry.consent import is_offline_mode
        if is_offline_mode():
            self._start_telemetry_report_on_startup()
            return
        from ..notices.feedback_inbox_checker import FeedbackInboxChecker

        checker = FeedbackInboxChecker(self)

        def continue_chain():
            self._start_telemetry_report_on_startup()

        def on_finished(data):
            try:
                if self._startup_chain_closed():
                    return
                count = int((data or {}).get("count") or 0)
                refresh = getattr(self, "_refresh_my_feedback_menu", None)
                if callable(refresh):
                    refresh(count)
                if count > 0:
                    from typing import cast

                    from PyQt6.QtWidgets import QMessageBox, QWidget

                    from ...i18n import tr
                    from ..widgets.button_styles import exec_styled_message_box
                    box = QMessageBox(
                        QMessageBox.Icon.Information,
                        tr("反馈回复"),
                        tr("你有 {n} 条反馈回复，可在「帮助 → 我的反馈」中查看。").format(n=count),
                        QMessageBox.StandardButton.Open | QMessageBox.StandardButton.Ignore,
                        cast(QWidget, self),
                    )
                    box.setDefaultButton(QMessageBox.StandardButton.Open)
                    box.button(QMessageBox.StandardButton.Open).setText(tr("查看回复"))
                    box.button(QMessageBox.StandardButton.Ignore).setText(tr("稍后"))
                    if exec_styled_message_box(box) == QMessageBox.StandardButton.Open:
                        opener = getattr(self, "_open_my_feedback", None)
                        if callable(opener):
                            items = (data or {}).get("items") or []
                            focus = items[0]["id"] if items and isinstance(items[0], dict) else ""
                            opener(focus_id=focus)
            finally:
                continue_chain()

        checker.succeeded.connect(on_finished)
        checker.error.connect(lambda _message: continue_chain())
        checker.finished.connect(checker.deleteLater)
        checker.start()
        self._startup_feedback_inbox_checker = checker  # 防止被 GC

    def _start_telemetry_report_on_startup(self):
        """启动期的统计上报：心跳（若今天还没发过）+ 积压的调律批次。

        payload 在主线程构造（build_job() 读 UserConfig/i18n/游戏配置等，
        不该在 worker 线程里首次触发懒加载），worker 线程只做 HTTP，
        节流状态与已发批次的清理放回主线程的 finished 槽——工作线程
        绝对不能写 SessionStore，见 core/telemetry/reporter.py 模块 docstring。
        """
        if self._startup_chain_closed():
            return
        from ...core.telemetry.reporter import (
            apply_outcome,
            build_job,
        )
        from ..background import TelemetryReporter

        job = build_job()
        if job.is_empty:
            return

        reporter = TelemetryReporter(job, self)

        def on_finished_ok(outcome):
            apply_outcome(outcome)

        def on_failed(_message: str):
            pass  # 静默：统计失败不影响任何用户可见行为

        reporter.finished_ok.connect(on_finished_ok)
        reporter.failed.connect(on_failed)
        reporter.start()
        self._startup_telemetry_reporter = reporter  # 防止被 GC
