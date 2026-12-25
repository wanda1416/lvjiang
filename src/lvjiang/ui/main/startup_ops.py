"""启动检查链混入类 - 公告 → 版本更新 → 匿名统计同意 → 反馈未读 → 统计上报

前几步串行，顺序是有意的：公告、更新与同意提示都是模态对话框，只能一个接一个弹；
上报排在最后是因为它没有 UI，不该拖慢前面弹窗的展示时机。每一步无论成功还是
失败都必须推进下一步，任何一环的网络故障都不能卡住启动流程。

在线配置在读取场景之前安装，不在这条界面链里。

后台网络请求统一走 ``lvjiang.ui.async_ops.AsyncTaskScope``，窗口关闭时由作用域
统一取消并丢弃迟到回调，不再为每个步骤新建 ``QThread``。
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from loguru import logger


class StartupOpsMixin:
    """启动期检查链混入类"""

    def _get_ui_async_scope(self):
        from PyQt6.QtCore import QObject

        from ..async_ops import AsyncTaskScope

        scope = getattr(self, "_ui_async_scope", None)
        if scope is None:
            if not isinstance(self, QObject):
                raise RuntimeError("StartupOpsMixin 需要挂载在 QObject 宿主上")
            scope = AsyncTaskScope(self)
            self._ui_async_scope = scope
        return scope

    def _run_startup_task(
        self,
        fn: Callable[[], Any],
        *,
        key: str,
        on_success: Callable[[Any], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
        dedup_key: str | None = None,
    ) -> None:
        self._get_ui_async_scope().run(
            fn,
            on_success=on_success,
            on_error=on_error,
            key=key,
            lane="network",
            dedup_key=dedup_key,
        )

    def _startup_chain_closed(self) -> bool:
        """关闭流程一旦开始，就不再推进启动检查链。"""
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
            fetch_announcement_manifest,
            get_cached_etag,
            get_last_notice_version,
            load_cached_manifest,
            mark_notice_version,
            should_prompt_manifest,
        )

        cached = load_cached_manifest()
        etag = get_cached_etag()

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

        def on_error(exc: Exception):
            logger.warning(f"[公告] 获取失败: {exc}")
            continue_to_update()

        self._run_startup_task(
            lambda: fetch_announcement_manifest(etag=etag, cached=cached),
            key="startup:announcement",
            dedup_key="announcement:manifest",
            on_success=on_finished,
            on_error=on_error,
        )

    def _start_update_check_on_startup(self):
        """公告检查完成后执行原有的静默版本检查，再串上统计的同意提示与上报。"""
        if self._startup_chain_closed():
            return
        from ...core.telemetry.consent import NetFeature, is_network_feature_enabled
        if not is_network_feature_enabled(NetFeature.UPDATE):
            self._continue_after_update_check()
            return
        from ...core.updates.release import fetch_latest_release, should_prompt_update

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

        def on_error(_exc: Exception):
            self._continue_after_update_check()  # 启动时检查失败静默忽略

        self._run_startup_task(
            fetch_latest_release,
            key="startup:update",
            dedup_key="update:latest",
            on_success=on_finished,
            on_error=on_error,
        )

    def _continue_after_update_check(self):
        """更新检查（成功或失败）之后：首启同意提示 → 反馈未读 → 启动期统计上报。"""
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
        from ...core.feedback import client as feedback_client
        from ...core.feedback import receipts as feedback_receipts

        start_gen: int | None = None
        try:
            from ..users.account_dialog import account_holder
            start_gen = account_holder()._user_feedback_generation
        except Exception:  # noqa: BLE001 — 独立单测未初始化账户服务时允许跳过
            pass

        def fetch_unread():
            receipts = feedback_receipts.receipt_payloads()
            receipt_ids = {str(r["id"]) for r in receipts if r.get("id")}
            has_token = bool(feedback_client.cached_access_token())
            data = feedback_client.unread_my_feedback(
                receipts=receipts,
            )
            return (
                data if isinstance(data, dict) else {"count": 0, "items": []},
                receipt_ids,
                has_token,
            )

        def continue_chain():
            self._start_telemetry_report_on_startup()

        def on_finished(payload):
            try:
                if self._startup_chain_closed():
                    return
                if isinstance(payload, tuple) and len(payload) == 3:
                    data, receipt_ids, has_token = payload
                else:
                    data, receipt_ids, has_token = payload, set(), False
                from ..users.account_dialog import _split_feedback_unread
                total, receipt_unread = _split_feedback_unread(
                    data, receipt_ids, has_token=has_token,
                )
                if total > 0 or receipt_unread > 0:
                    refresh = getattr(self, "_refresh_my_feedback_menu", None)
                    try:
                        from ..users.account_dialog import account_holder
                        effective = account_holder().apply_startup_feedback_unread(
                            total,
                            receipt_unread=receipt_unread,
                            generation=start_gen,
                        )
                        if callable(refresh):
                            refresh(effective)
                    except Exception:  # noqa: BLE001 — 独立单测未初始化账户服务时回落直接使用启动计数
                        if callable(refresh):
                            refresh(total)
            finally:
                continue_chain()

        def on_error(exc: Exception):
            logger.debug("启动时检查反馈回复失败：{}", exc)
            continue_chain()

        self._run_startup_task(
            fetch_unread,
            key="startup:feedback_inbox",
            dedup_key="feedback:unread",
            on_success=on_finished,
            on_error=on_error,
        )

    def _start_telemetry_report_on_startup(self):
        """启动期的统计上报：心跳（若今天还没发过）+ 积压的调律批次。

        payload 在主线程构造（build_job() 读 UserConfig/i18n/游戏配置等，
        不该在 worker 线程里首次触发懒加载），worker 线程只做 HTTP，
        节流状态与已发批次的清理放回主线程回调——工作线程绝对不能写 SessionStore。
        """
        if self._startup_chain_closed():
            return
        from ...core.telemetry.reporter import apply_outcome, build_job, run_report

        job = build_job()
        if job.is_empty:
            return

        self._run_startup_task(
            lambda: run_report(job),
            key="startup:telemetry",
            dedup_key="telemetry:report",
            on_success=apply_outcome,
            on_error=lambda _exc: None,  # 静默：统计失败不影响任何用户可见行为
        )
