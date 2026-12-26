"""统一任务历史、批量历史契约与逐任务日志归档。

本模块属于宿主内核层（零 SQLite 仓储实现依赖）：
- 提供数据模型（``TaskRunRecord`` / ``BatchRunRecord`` / ``DurationEstimate``）、
  路径规范化与逐任务日志归档（``TaskRunSession`` / ``BatchRunSession``）；
- 实际的 SQLite 持久化由 ``task_history`` 插件在启动时通过
  :func:`register_task_history_backend` 挂载；未加载该插件时，任务与批量执行
  自动降级为仅落盘逐任务日志、不建库不写库，耗时估算返回 ``None``。
"""
from __future__ import annotations

import re
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from loguru import logger

from ... import constants
from ..fs_util import dated_output_dir
from ..timing import ActiveClock


@dataclass(frozen=True)
class TaskRunRecord:
    task_run_id: str
    batch_run_id: str
    username: str
    task_id: str
    task_name: str
    task_scope: str
    source: str
    status: str
    started_at: str
    finished_at: str
    duration_ms: int
    params: Any
    result_path: str
    log_path: str
    error_message: str
    target_id: str = ""
    target_kind: str = ""
    target_label: str = ""
    environment: str = ""
    layout: str = ""
    input_kind: str = ""
    active_duration_ms: int | None = None


@dataclass(frozen=True)
class BatchRunRecord:
    batch_run_id: str
    config_name: str
    status: str
    started_at: str
    finished_at: str
    duration_ms: int
    input_snapshot: Any
    report_path: str
    error_message: str
    task_count: int = 0
    target_id: str = ""
    target_kind: str = ""
    target_label: str = ""
    active_duration_ms: int | None = None


@dataclass(frozen=True)
class DurationEstimate:
    """基于历史完成记录估算的任务耗时。"""

    estimated_ms: int
    sample_count: int
    bucket: str = ""


@runtime_checkable
class TaskHistoryRepositoryProtocol(Protocol):
    """任务历史持久化仓储协议（由 ``task_history`` 插件实现并注册）。"""

    db_path: Path

    def schema_version(self) -> int: ...

    def create_task_run(self, record: TaskRunRecord) -> None: ...

    def finish_task_run(
        self,
        task_run_id: str,
        *,
        status: str,
        finished_at: str,
        duration_ms: int,
        result_path: Path | None = None,
        error_message: str = "",
        active_duration_ms: int | None = None,
    ) -> None: ...

    def update_task_params(self, task_run_id: str, params: dict[str, Any]) -> None: ...

    def count_task_runs(
        self,
        *,
        usernames: list[str] | None = None,
        task_ids: list[str] | None = None,
        batch_run_id: str | None = None,
        target_kind: str | None = None,
        status: str | None = None,
        source: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> int: ...

    def task_run_offset(
        self,
        task_run_id: str,
        *,
        usernames: list[str] | None = None,
        task_ids: list[str] | None = None,
        batch_run_id: str | None = None,
        target_kind: str | None = None,
        status: str | None = None,
        source: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> int | None: ...

    def list_task_runs(
        self,
        *,
        usernames: list[str] | None = None,
        task_ids: list[str] | None = None,
        batch_run_id: str | None = None,
        target_kind: str | None = None,
        status: str | None = None,
        source: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        limit: int = 2000,
        offset: int = 0,
    ) -> list[TaskRunRecord]: ...

    def get_task_run(self, task_run_id: str) -> TaskRunRecord | None: ...

    def create_batch_run(self, record: BatchRunRecord) -> None: ...

    def finish_batch_run(
        self,
        batch_run_id: str,
        *,
        status: str,
        finished_at: str,
        duration_ms: int,
        report_path: Path | None = None,
        error_message: str = "",
        active_duration_ms: int | None = None,
    ) -> None: ...

    def count_batch_runs(
        self,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
        target_kind: str | None = None,
        status: str | None = None,
    ) -> int: ...

    def list_batch_runs(
        self,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
        target_kind: str | None = None,
        status: str | None = None,
        limit: int = 1000,
        offset: int = 0,
    ) -> list[BatchRunRecord]: ...

    def filter_options(self) -> tuple[list[str], list[tuple[str, str]]]: ...

    def date_bounds(self) -> tuple[date, date]: ...

    def estimate_task_duration(
        self,
        task_id: str,
        environment: str = "",
        *,
        min_samples: int = 100,
        window: int = 100,
        min_duration_ms: int = 3000,
    ) -> DurationEstimate | None: ...


_RepositoryFactory = Callable[[Path | str | None], TaskHistoryRepositoryProtocol]
_REPOSITORY_FACTORY: _RepositoryFactory | None = None
_DB_PATH_PROVIDER: Callable[[], Path] | None = None


def register_task_history_backend(
    repository_factory: _RepositoryFactory,
    db_path_provider: Callable[[], Path] | None = None,
) -> None:
    """由 ``task_history`` 插件注册执行历史仓储后端（能力 ``execution_history`` v1）。"""
    global _REPOSITORY_FACTORY, _DB_PATH_PROVIDER
    _REPOSITORY_FACTORY = repository_factory
    _DB_PATH_PROVIDER = db_path_provider


def unregister_task_history_backend() -> None:
    """注销已挂载的执行历史仓储后端。"""
    global _REPOSITORY_FACTORY, _DB_PATH_PROVIDER
    _REPOSITORY_FACTORY = None
    _DB_PATH_PROVIDER = None


def has_task_history_backend() -> bool:
    """当前是否已挂载执行历史持久化后端。"""
    return _REPOSITORY_FACTORY is not None


def default_db_path() -> Path:
    """返回任务历史数据库默认路径；由已加载的历史插件提供，未加载时回退到会话目录占位路径。"""
    if _DB_PATH_PROVIDER is not None:
        return _DB_PATH_PROVIDER()
    from ..paths import session_directory

    return session_directory() / "execution_history.db"

def get_task_history_repository(
    db_path: Path | str | None = None,
) -> TaskHistoryRepositoryProtocol | None:
    """获取当前已注册的任务历史仓储实例；未加载 ``task_history`` 插件时返回 ``None``。"""
    if _REPOSITORY_FACTORY is None:
        return None
    return _REPOSITORY_FACTORY(db_path)


def default_log_root() -> Path:
    # 延续既定目录约定；其中现在同时包含 daily 与 dedicated 任务。
    return constants.PROJECT_ROOT / "logs" / "daily"


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def _safe_component(value: str, fallback: str) -> str:
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).strip(" .")
    return value or fallback


def stored_history_path(path: Path | None) -> str:
    if path is None:
        return ""
    try:
        return path.resolve().relative_to(constants.PROJECT_ROOT.resolve()).as_posix()
    except ValueError:
        return str(path.resolve())


def resolve_history_path(value: str) -> Path | None:
    if not value:
        return None
    path = Path(value)
    return path if path.is_absolute() else constants.PROJECT_ROOT / path


class TaskRunSession:
    """一次单任务执行：生成 task_run_id 并归档该线程的日志。

    ``record_history=False`` 或未加载 ``task_history`` 插件时不写任务历史库，
    连数据库文件都不碰；逐任务日志仍按同样路径与命名落盘，复盘不受影响。
    """

    def __init__(
        self, *, username: str, task_id: str, task_name: str,
        task_scope: str, params: Any, source: str, batch_run_id: str = "",
        task_run_id: str = "",
        target_id: str = "", target_kind: str = "", target_label: str = "",
        environment: str = "", layout: str = "", input_kind: str = "",
        repository: TaskHistoryRepositoryProtocol | None = None,
        log_root: Path | None = None,
        started_at: datetime | None = None,
        record_history: bool = True,
        active_clock: ActiveClock | None = None,
    ):
        self.record_history = bool(record_history)
        self.repository: TaskHistoryRepositoryProtocol | None = (
            (repository if repository is not None else get_task_history_repository())
            if self.record_history
            else repository
        )
        self.task_run_id = task_run_id or uuid.uuid4().hex
        self.target_id = target_id
        self.target_kind = target_kind
        self.target_label = target_label
        self.started_at = (started_at.isoformat(timespec="milliseconds")
                           if started_at is not None else _now())
        now = time.monotonic()
        self._started_monotonic = now
        self._active_clock = active_clock
        self._started_active = (
            active_clock.active_time(now) if active_clock is not None else now
        )
        start_time = datetime.fromisoformat(self.started_at)
        user_dir = dated_output_dir(
            (log_root or default_log_root()) / _safe_component(username, "default"),
            start_time,
        )
        user_dir.mkdir(parents=True, exist_ok=True)
        stamp = start_time.strftime("%Y%m%d_%H%M%S_%f")
        self.log_path = user_dir / (
            f"{_safe_component(task_id, 'task')}_{stamp}_"
            f"{self.task_run_id[:8]}.log")
        if not self.record_history or self.repository is None:
            return
        self.repository.create_task_run(TaskRunRecord(
            task_run_id=self.task_run_id, batch_run_id=batch_run_id,
            username=username, task_id=task_id, task_name=task_name,
            task_scope=task_scope, source=source, status="running",
            started_at=self.started_at, finished_at="", duration_ms=0,
            params=params, result_path="", log_path=stored_history_path(self.log_path),
            error_message="", target_id=target_id, target_kind=target_kind,
            target_label=target_label, environment=environment, layout=layout,
            input_kind=input_kind,
        ))

    @contextmanager
    def capture_logs(self) -> Iterator[None]:
        with logger.contextualize(
            task_run_id=self.task_run_id,
            target_id=self.target_id,
            target_kind=self.target_kind,
            target_label=self.target_label,
        ):
            try:
                sink_id = logger.add(
                    str(self.log_path), level="DEBUG", encoding="utf-8",
                    format=(
                        "{time:YYYY-MM-DD HH:mm:ss.SSS} | {level:<8} | "
                        "{message}"),
                    filter=lambda record: record["extra"].get("task_run_id")
                    == self.task_run_id,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"任务独立日志创建失败，继续执行任务: {exc}")
                yield
                return
            try:
                yield
            finally:
                try:
                    logger.remove(sink_id)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"任务独立日志关闭失败: {exc}")

    def finish(self, *, status: str, result_path: Path | None = None,
               error_message: str = "") -> None:
        if not self.record_history or self.repository is None:
            return
        now = time.monotonic()
        wall_ms = max(0, int((now - self._started_monotonic) * 1000))
        if self._active_clock is not None:
            active_ms = min(
                wall_ms,
                max(0, int((self._active_clock.active_time(now) - self._started_active) * 1000)),
            )
        else:
            active_ms = wall_ms
        finished = datetime.now().astimezone()
        self.repository.finish_task_run(
            self.task_run_id, status=status,
            finished_at=finished.isoformat(timespec="milliseconds"),
            duration_ms=wall_ms,
            active_duration_ms=active_ms,
            result_path=result_path, error_message=error_message,
        )


class BatchRunSession:
    """一次批量执行：生成 batch_run_id 并保存批量输入快照。"""

    def __init__(self, *, config_name: str, input_snapshot: Any,
                 target_id: str = "", target_kind: str = "",
                 target_label: str = "",
                 repository: TaskHistoryRepositoryProtocol | None = None,
                 record_history: bool = True,
                 active_clock: ActiveClock | None = None):
        self.record_history = bool(record_history)
        self.repository: TaskHistoryRepositoryProtocol | None = (
            (repository if repository is not None else get_task_history_repository())
            if self.record_history
            else repository
        )
        self.batch_run_id = uuid.uuid4().hex
        now = time.monotonic()
        self._started_monotonic = now
        self._active_clock = active_clock
        self._started_active = (
            active_clock.active_time(now) if active_clock is not None else now
        )
        if not self.record_history or self.repository is None:
            return
        self.repository.create_batch_run(BatchRunRecord(
            batch_run_id=self.batch_run_id, config_name=config_name,
            status="running", started_at=_now(), finished_at="",
            duration_ms=0, input_snapshot=input_snapshot, report_path="",
            error_message="", target_id=target_id, target_kind=target_kind,
            target_label=target_label,
        ))

    def finish(self, *, status: str, report_path: Path | None = None,
               error_message: str = "") -> None:
        if not self.record_history or self.repository is None:
            return
        now = time.monotonic()
        wall_ms = max(0, int((now - self._started_monotonic) * 1000))
        if self._active_clock is not None:
            active_ms = min(
                wall_ms,
                max(0, int((self._active_clock.active_time(now) - self._started_active) * 1000)),
            )
        else:
            active_ms = wall_ms
        self.repository.finish_batch_run(
            self.batch_run_id, status=status, finished_at=_now(),
            duration_ms=wall_ms,
            active_duration_ms=active_ms,
            report_path=report_path, error_message=error_message,
        )


def try_create_task_run(**kwargs) -> TaskRunSession | None:
    try:
        return TaskRunSession(**kwargs)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"任务历史创建失败，继续执行任务: {exc}")
        return None


def try_create_batch_run(**kwargs) -> BatchRunSession | None:
    try:
        return BatchRunSession(**kwargs)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"批量历史创建失败，继续执行批量任务: {exc}")
        return None


def try_estimate_task_duration(
    task_id: str,
    environment: str = "",
    *,
    repository: TaskHistoryRepositoryProtocol | None = None,
    min_samples: int = 100,
    window: int = 100,
    min_duration_ms: int = 3000,
) -> DurationEstimate | None:
    """安全查询历史耗时估算；历史插件未启用或库不存在时返回 ``None``，不阻断任务启动。"""
    try:
        if repository is None:
            if not has_task_history_backend() or not default_db_path().exists():
                return None
            repo = get_task_history_repository()
            if repo is None:
                return None
        else:
            repo = repository
        return repo.estimate_task_duration(
            task_id,
            environment,
            min_samples=min_samples,
            window=window,
            min_duration_ms=min_duration_ms,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"历史耗时估算查询失败，降级为无估算: {exc}")
        return None
