"""公共批量调度器的 Qt 线程适配器。"""
# Re-export the public batch contracts used by desktop callers.
from loguru import logger as logger
from PyQt6.QtCore import QThread, pyqtSignal

from ...runtime.batch.scheduler import (  # noqa: F401
    RESULT_FAILED,
    RESULT_SKIPPED,
    RESULT_STOPPED,
    RESULT_SUCCESS,
    ST_FAILED,
    ST_NOT_RUN,
    ST_PENDING,
    ST_RUNNING,
    ST_SKIPPED,
    ST_STOPPED,
    ST_SUCCESS,
    BatchCheckResult,
    BatchContext,
    BatchRunSpec,
    BatchScheduler,
    BatchScript,
    BatchStageResult,
    PlannedTask,
    UnattendedInterrupt,
)


class BatchWorker(BatchScheduler, QThread):
    #: (轮次, 条目序号, 条目标签, 脚本 ID, 状态)
    progress = pyqtSignal(int, int, str, str, str)
    #: (轮次, 条目序号, 条目标签, 脚本 ID, 状态, 原因) —— 「跳过」的原因带外通道，
    #: 状态本身仍只有一种；宿主不连这条信号也不影响任何既有语义。
    progress_detail = pyqtSignal(int, int, str, str, str, str)
    #: (轮次, 条目序号, 脚本 ID, 脚本名, ProgressView | None)
    task_progress = pyqtSignal(int, int, str, str, object)
    selected_task_plan = pyqtSignal(int, object)
    log = pyqtSignal(str)
    finished_all = pyqtSignal(dict)

    def __init__(self, spec, ctx, session_manager, stop_check, parent=None,
                 *, task_stop_check=None, task_stop_clear=None):
        QThread.__init__(self, parent)
        # Use Qt signals rather than assigning instance event objects.
        BatchScheduler.__init__(
            self, spec, ctx, session_manager, stop_check,
            task_stop_check=task_stop_check, task_stop_clear=task_stop_clear,
        )

    def run(self):
        BatchScheduler.run(self)
