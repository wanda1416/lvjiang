"""BatchScheduler Mixin 的宿主类型契约（仅用于静态检查，运行期退化为 object）。"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from ...core.config.users import SessionManager
    from ...workflows.engine import WorkflowEngine
    from .models import BatchContext, BatchRunSpec, BatchStageResult

    class _BatchSchedulerHost(Protocol):
        _spec: BatchRunSpec
        _ctx: BatchContext
        _session_manager: SessionManager
        _user_attributes: dict[str, dict[str, str]]
        _usernames: list[str]
        _dedicated_configs: dict[tuple[str, str], dict]
        _workflow_configs: dict[str, dict]
        _lifecycle_params: dict[str, dict]
        _unit_members: dict[str, list[str]]
        _stop_check: Callable[[], bool]
        _task_stop_check: Callable[[], bool]
        _task_stop_clear: Callable[[], None]

        def _create_engine(
            self,
            *,
            username: str = "",
            task_id: str = "",
            task_name: str = "",
        ) -> WorkflowEngine: ...

        def _log(self, message: str, level: str = "info") -> None: ...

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
        ) -> BatchStageResult: ...

    _BatchMixinBase = _BatchSchedulerHost
else:
    _BatchMixinBase = object
