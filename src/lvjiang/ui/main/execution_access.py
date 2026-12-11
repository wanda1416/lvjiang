"""Exception-safe lease lifetime for asynchronous GUI workflow launches."""
from contextlib import nullcontext
from functools import wraps

from ...core.access import AccessDeniedError, acquire_user_resources
from ..execution.feedback import report_start_failure


def guarded_launch(method=None, *, user_selector: str | None = None):
    if method is None:
        return lambda fn: guarded_launch(fn, user_selector=user_selector)

    @wraps(method)
    def launch(self, *args, **kwargs):
        if self._running:
            return method(self, *args, **kwargs)
        scope = (str(kwargs.get("impl_name", args[0] if args else "daily"))
                 if user_selector is None else "daily")
        username = kwargs.get("execution_username")
        if username is None:
            selector = getattr(self, user_selector, None) if user_selector else None
            username = (selector.resolve_username() if selector is not None
                        else self._user_manager.get_active_user_name())
        try:
            lease = acquire_user_resources(username, users_dir=self._session_manager._users_dir)
        except AccessDeniedError as exc:
            if hasattr(self, "_last_start_denial"):
                self._last_start_denial = "busy"
            self.append_log(f"[拒绝] {exc}")
            report_start_failure(self, str(exc), scope)
            show_busy = getattr(self, "_show_user_execution_busy", None)
            if callable(show_busy):
                show_busy(str(exc))
            return None
        except Exception as exc:
            self.append_log(f"[拒绝] {exc}")
            report_start_failure(self, str(exc), scope)
            return None
        self._execution_lease = lease
        self._execution_username_snapshot = username
        self._execution_started = False
        try:
            with lease.authorized():
                return method(self, *args, **kwargs)
        except Exception as exc:
            self.append_log(f"[错误] 启动失败: {exc}")
            self._end_automation("启动失败")
            report_start_failure(self, str(exc), scope)
            return None
        finally:
            if not self._execution_started:
                lease.release()
                self._execution_lease = None
    return launch


def guarded_finish(method):
    @wraps(method)
    def finish(self, *args, **kwargs):
        task_run_id = str(args[0] if args else kwargs.get("task_run_id", ""))
        manager = getattr(self, "_run_manager", None)
        run_context = manager.run(task_run_id) if manager is not None else None
        lease = (
            run_context.lease if run_context is not None
            else getattr(self, "_execution_lease", None)
        )
        try:
            with lease.authorized() if lease is not None else nullcontext():
                return method(self, *args, **kwargs)
        except Exception as exc:
            self.append_log(f"[错误] 执行收尾或保存失败: {exc}")
            worker = run_context.worker if run_context is not None else self.sender()
            self._finish_task_run(worker, status="failed", error_message=str(exc))
        finally:
            try:
                if run_context is None:
                    self._end_automation("工作流")
                else:
                    self._end_automation("工作流", run_context=run_context)
            finally:
                if lease is not None:
                    lease.release()
                    if getattr(self, "_execution_lease", None) is lease:
                        self._execution_lease = None
                    if run_context is not None:
                        run_context.lease = None
    return finish
