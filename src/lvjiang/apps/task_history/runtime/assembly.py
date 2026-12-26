"""任务历史插件运行期装配：生命周期钩子、仓储注册与历史回传通道。"""
from __future__ import annotations

from loguru import logger

from lvjiang.core.history.daily import (
    register_task_history_backend,
    unregister_task_history_backend,
)
from lvjiang.core.history.transfer import HistoryChannel, HistoryTable

from ..core.repository import (
    TaskHistoryRepository,
    default_db_path,
    migrate_legacy_history_db,
)


def on_startup() -> None:
    """迁移旧 ``daily_history.db`` 并向宿主挂载执行历史持久化后端。"""
    try:
        migrate_legacy_history_db()
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[task_history] 旧任务历史库迁移失败，将继续启动: {exc}")
    register_task_history_backend(TaskHistoryRepository, default_db_path)


def on_shutdown() -> None:
    """注销宿主执行历史后端绑定。"""
    unregister_task_history_backend()


def history_channels() -> tuple[HistoryChannel, ...]:
    """声明手机端任务与批量历史回传通道（库路径统一收拢于 ``task_history/task_history.db``）。"""
    batches = (
        "status != 'running' AND finished_at != '' "
        "AND target_id='ondevice' AND target_kind='android'"
    )
    tasks = (
        "source='ondevice' AND status != 'running' AND finished_at != '' "
        "AND (batch_run_id IS NULL OR batch_run_id='' "
        f"OR batch_run_id IN (SELECT batch_run_id FROM batch_runs WHERE {batches}))"
    )
    return (
        HistoryChannel(
            "tasks",
            "任务历史",
            "task_history/task_history.db",
            TaskHistoryRepository,
            (
                HistoryTable("batch_runs", ("batch_run_id",), batches, ("report_path",)),
                HistoryTable("task_runs", ("task_run_id",), tasks, ("result_path",)),
            ),
        ),
    )
