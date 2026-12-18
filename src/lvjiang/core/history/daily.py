"""统一任务历史、批量历史与逐任务日志归档。"""
from __future__ import annotations

import json
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from loguru import logger

from ... import constants
from ..db import Database, Migration, Schema
from ..fs_util import dated_output_dir
from ..timing import ActiveClock


def default_db_path() -> Path:
    return constants.SESSION_PATH.parent / "daily_history.db"


def default_log_root() -> Path:
    # 延续既定目录约定；其中现在同时包含 daily 与 dedicated 任务。
    return constants.PROJECT_ROOT / "logs" / "daily"


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _load_json(value: str | None, default: Any) -> Any:
    try:
        return json.loads(value) if value else default
    except (TypeError, json.JSONDecodeError):
        return default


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


def _migration_1(conn: sqlite3.Connection) -> None:
    """建立 0.13.x 初始任务历史结构。

    不用 ``executescript``：它会先隐式提交外层迁移事务，让「版本读取与迁移同
    一事务」的保护失效。逐条 ``execute`` 才能被 ``BEGIN IMMEDIATE`` 覆盖。
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS batch_runs (
            batch_run_id TEXT PRIMARY KEY,
            config_name TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'running',
            started_at TEXT NOT NULL,
            finished_at TEXT NOT NULL DEFAULT '',
            duration_ms INTEGER NOT NULL DEFAULT 0,
            input_snapshot_json TEXT NOT NULL DEFAULT '{}',
            report_path TEXT NOT NULL DEFAULT '',
            error_message TEXT NOT NULL DEFAULT ''
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS task_runs (
            task_run_id TEXT PRIMARY KEY,
            batch_run_id TEXT REFERENCES batch_runs(batch_run_id),
            username TEXT NOT NULL,
            task_id TEXT NOT NULL,
            task_name TEXT NOT NULL,
            task_scope TEXT NOT NULL DEFAULT 'daily',
            source TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'running',
            started_at TEXT NOT NULL,
            finished_at TEXT NOT NULL DEFAULT '',
            duration_ms INTEGER NOT NULL DEFAULT 0,
            params_json TEXT NOT NULL DEFAULT '{}',
            result_path TEXT NOT NULL DEFAULT '',
            log_path TEXT NOT NULL DEFAULT '',
            error_message TEXT NOT NULL DEFAULT ''
        )
    """)
    for statement in (
        "CREATE INDEX IF NOT EXISTS idx_task_runs_started"
        " ON task_runs(started_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_task_runs_user_started"
        " ON task_runs(username, started_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_task_runs_task_started"
        " ON task_runs(task_id, started_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_task_runs_batch"
        " ON task_runs(batch_run_id, started_at)",
        "CREATE INDEX IF NOT EXISTS idx_batch_runs_started"
        " ON batch_runs(started_at DESC)",
    ):
        conn.execute(statement)


def _migration_2(conn: sqlite3.Connection) -> None:
    """为任务与批次记录增加执行目标快照。"""
    for statement in (
        "ALTER TABLE task_runs ADD COLUMN target_id TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE task_runs ADD COLUMN target_kind TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE task_runs ADD COLUMN target_label TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE task_runs ADD COLUMN environment TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE task_runs ADD COLUMN layout TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE task_runs ADD COLUMN input_kind TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE batch_runs ADD COLUMN target_id TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE batch_runs ADD COLUMN target_kind TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE batch_runs ADD COLUMN target_label TEXT NOT NULL DEFAULT ''",
    ):
        conn.execute(statement)


def _migration_3(conn: sqlite3.Connection) -> None:
    """为任务与批次记录增加扣除暂停后的实际运行耗时。"""
    for statement in (
        "ALTER TABLE task_runs ADD COLUMN active_duration_ms INTEGER DEFAULT NULL",
        "ALTER TABLE batch_runs ADD COLUMN active_duration_ms INTEGER DEFAULT NULL",
    ):
        conn.execute(statement)


_MIGRATIONS = (
    (1, "initial task history schema", _migration_1),
    (2, "track execution target snapshot", _migration_2),
    (3, "track active duration excluding pauses", _migration_3),
)

SCHEMA = Schema(
    [Migration(*row) for row in _MIGRATIONS],
    label="TaskHistoryDB",
)

CURRENT_SCHEMA_VERSION = SCHEMA.current_version


class TaskHistoryRepository:
    """短连接 SQLite 仓储，保存单任务与批次两级执行实例。"""

    def __init__(self, db_path: Path | str | None = None):
        self.db_path = Path(db_path) if db_path else default_db_path()
        self._db = Database(
            self.db_path, SCHEMA, foreign_keys=True, row_factory=sqlite3.Row)

    def schema_version(self) -> int:
        return self._db.version()

    def create_task_run(self, record: TaskRunRecord) -> None:
        active_ms = (
            None
            if record.active_duration_ms is None
            else max(0, int(record.active_duration_ms))
        )
        with self._db.transaction() as conn:
            conn.execute("""
                INSERT INTO task_runs (
                    task_run_id, batch_run_id, username, task_id, task_name,
                    task_scope, source, status, started_at, finished_at,
                    duration_ms, params_json, result_path, log_path,
                    error_message, target_id, target_kind, target_label,
                    environment, layout, input_kind, active_duration_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                record.task_run_id, record.batch_run_id or None,
                record.username, record.task_id, record.task_name,
                record.task_scope, record.source, record.status,
                record.started_at, record.finished_at, record.duration_ms,
                _json(record.params), record.result_path, record.log_path,
                record.error_message, record.target_id, record.target_kind,
                record.target_label, record.environment, record.layout,
                record.input_kind, active_ms,
            ))

    def finish_task_run(
        self, task_run_id: str, *, status: str, finished_at: str,
        duration_ms: int, result_path: Path | None = None,
        error_message: str = "", active_duration_ms: int | None = None,
    ) -> None:
        wall_ms = max(0, int(duration_ms))
        active_ms = (
            None
            if active_duration_ms is None
            else min(wall_ms, max(0, int(active_duration_ms)))
        )
        with self._db.transaction() as conn:
            conn.execute("""
                UPDATE task_runs SET status=?, finished_at=?, duration_ms=?,
                    result_path=?, error_message=?, active_duration_ms=?
                WHERE task_run_id=?
            """, (
                status, finished_at, wall_ms,
                stored_history_path(result_path), error_message,
                active_ms, task_run_id,
            ))

    def update_task_params(self, task_run_id: str, params: dict[str, Any]) -> None:
        """引擎初始化后记录最终执行参数，终态记录不再修改。"""
        with self._db.transaction() as conn:
            conn.execute("UPDATE task_runs SET params_json=? WHERE task_run_id=? AND status='running'",
                         (_json(params), task_run_id))

    @staticmethod
    def _task_run_where(
        *,
        usernames: list[str] | None = None,
        task_ids: list[str] | None = None,
        batch_run_id: str | None = None,
        target_kind: str | None = None,
        status: str | None = None,
        source: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        args: list[Any] = []
        if status is not None:
            clauses.append("status=?")
            args.append(status)
        if source is not None:
            clauses.append("source=?")
            args.append(source)
        if usernames:
            clauses.append("username IN (%s)" % ",".join("?" * len(usernames)))
            args.extend(usernames)
        if task_ids:
            clauses.append("task_id IN (%s)" % ",".join("?" * len(task_ids)))
            args.extend(task_ids)
        if batch_run_id:
            clauses.append("batch_run_id=?")
            args.append(batch_run_id)
        if target_kind is not None:
            clauses.append("target_kind=?")
            args.append(target_kind)
        if start_date:
            clauses.append("started_at >= ?")
            args.append(f"{start_date.isoformat()}T00:00:00")
        if end_date:
            clauses.append("started_at < ?")
            args.append(f"{(end_date + timedelta(days=1)).isoformat()}T00:00:00")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        return where, args

    def count_task_runs(
        self, *, usernames: list[str] | None = None,
        task_ids: list[str] | None = None, batch_run_id: str | None = None,
        target_kind: str | None = None, status: str | None = None, source: str | None = None,
        start_date: date | None = None, end_date: date | None = None,
    ) -> int:
        where, args = self._task_run_where(
            usernames=usernames, task_ids=task_ids, batch_run_id=batch_run_id,
            target_kind=target_kind, status=status, source=source,
            start_date=start_date, end_date=end_date,
        )
        with self._db.connection() as conn:
            row = conn.execute("SELECT COUNT(*) FROM task_runs" + where, args).fetchone()
        return int(row[0] or 0) if row is not None else 0

    def task_run_offset(
        self, task_run_id: str, *, usernames: list[str] | None = None,
        task_ids: list[str] | None = None, batch_run_id: str | None = None,
        target_kind: str | None = None, status: str | None = None, source: str | None = None,
        start_date: date | None = None, end_date: date | None = None,
    ) -> int | None:
        """返回指定任务在当前筛选与排序（started_at DESC, rowid DESC）下的 0-based 偏移。"""
        where, args = self._task_run_where(
            usernames=usernames, task_ids=task_ids, batch_run_id=batch_run_id,
            target_kind=target_kind, status=status, source=source,
            start_date=start_date, end_date=end_date,
        )
        with self._db.connection() as conn:
            target = conn.execute(
                "SELECT started_at, rowid FROM task_runs WHERE task_run_id=?",
                (task_run_id,),
            ).fetchone()
            if target is None:
                return None
            started_at, rowid = target[0], target[1]
            prefix = f"{where} AND " if where else " WHERE "
            row = conn.execute(
                "SELECT COUNT(*) FROM task_runs" + prefix
                + "(started_at > ? OR (started_at = ? AND rowid > ?))",
                [*args, started_at, started_at, rowid],
            ).fetchone()
        return int(row[0] or 0) if row is not None else 0

    def list_task_runs(
        self, *, usernames: list[str] | None = None,
        task_ids: list[str] | None = None, batch_run_id: str | None = None,
        target_kind: str | None = None, status: str | None = None, source: str | None = None,
        start_date: date | None = None, end_date: date | None = None,
        limit: int = 2000, offset: int = 0,
    ) -> list[TaskRunRecord]:
        where, args = self._task_run_where(
            usernames=usernames, task_ids=task_ids, batch_run_id=batch_run_id,
            target_kind=target_kind, status=status, source=source,
            start_date=start_date, end_date=end_date,
        )
        args.append(max(1, int(limit)))
        off = max(0, int(offset or 0))
        limit_sql = " LIMIT ?"
        if off > 0:
            limit_sql += " OFFSET ?"
            args.append(off)
        with self._db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM task_runs" + where
                + " ORDER BY started_at DESC, rowid DESC" + limit_sql, args).fetchall()
        return [self._task_from_row(row) for row in rows]

    def get_task_run(self, task_run_id: str) -> TaskRunRecord | None:
        """按稳定 ID 打开历史详情，不受最近列表分页限制。"""
        with self._db.connection() as conn:
            row = conn.execute("SELECT * FROM task_runs WHERE task_run_id=?", (task_run_id,)).fetchone()
        return self._task_from_row(row) if row is not None else None

    def create_batch_run(self, record: BatchRunRecord) -> None:
        active_ms = (
            None
            if record.active_duration_ms is None
            else max(0, int(record.active_duration_ms))
        )
        with self._db.transaction() as conn:
            conn.execute("""
                INSERT INTO batch_runs (
                    batch_run_id, config_name, status, started_at, finished_at,
                    duration_ms, input_snapshot_json, report_path, error_message,
                    target_id, target_kind, target_label, active_duration_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                record.batch_run_id, record.config_name, record.status,
                record.started_at, record.finished_at, record.duration_ms,
                _json(record.input_snapshot), record.report_path,
                record.error_message, record.target_id, record.target_kind,
                record.target_label, active_ms,
            ))

    def finish_batch_run(
        self, batch_run_id: str, *, status: str, finished_at: str,
        duration_ms: int, report_path: Path | None = None,
        error_message: str = "", active_duration_ms: int | None = None,
    ) -> None:
        wall_ms = max(0, int(duration_ms))
        active_ms = (
            None
            if active_duration_ms is None
            else min(wall_ms, max(0, int(active_duration_ms)))
        )
        with self._db.transaction() as conn:
            conn.execute("""
                UPDATE batch_runs SET status=?, finished_at=?, duration_ms=?,
                    report_path=?, error_message=?, active_duration_ms=?
                WHERE batch_run_id=?
            """, (
                status, finished_at, wall_ms,
                stored_history_path(report_path), error_message,
                active_ms, batch_run_id,
            ))

    @staticmethod
    def _batch_run_where(
        *,
        start_date: date | None = None,
        end_date: date | None = None,
        target_kind: str | None = None,
        status: str | None = None,
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        args: list[Any] = []
        if status is not None:
            clauses.append("b.status=?")
            args.append(status)
        if start_date:
            clauses.append("b.started_at >= ?")
            args.append(f"{start_date.isoformat()}T00:00:00")
        if end_date:
            clauses.append("b.started_at < ?")
            args.append(f"{(end_date + timedelta(days=1)).isoformat()}T00:00:00")
        if target_kind is not None:
            clauses.append("b.target_kind=?")
            args.append(target_kind)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        return where, args

    def count_batch_runs(
        self, *, start_date: date | None = None,
        end_date: date | None = None, target_kind: str | None = None,
        status: str | None = None,
    ) -> int:
        where, args = self._batch_run_where(
            start_date=start_date, end_date=end_date,
            target_kind=target_kind, status=status,
        )
        with self._db.connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM batch_runs b" + where, args).fetchone()
        return int(row[0] or 0) if row is not None else 0

    def list_batch_runs(
        self, *, start_date: date | None = None,
        end_date: date | None = None, target_kind: str | None = None,
        status: str | None = None,
        limit: int = 1000, offset: int = 0,
    ) -> list[BatchRunRecord]:
        where, args = self._batch_run_where(
            start_date=start_date, end_date=end_date,
            target_kind=target_kind, status=status,
        )
        args.append(max(1, int(limit)))
        off = max(0, int(offset or 0))
        limit_sql = " LIMIT ?"
        if off > 0:
            limit_sql += " OFFSET ?"
            args.append(off)
        with self._db.connection() as conn:
            rows = conn.execute("""
                SELECT b.*, COUNT(t.task_run_id) AS task_count
                FROM batch_runs b LEFT JOIN task_runs t
                    ON t.batch_run_id=b.batch_run_id
            """ + where + " GROUP BY b.batch_run_id"
                " ORDER BY b.started_at DESC, b.rowid DESC" + limit_sql, args).fetchall()
        return [self._batch_from_row(row) for row in rows]

    def filter_options(self) -> tuple[list[str], list[tuple[str, str]]]:
        with self._db.connection() as conn:
            users = [str(row[0]) for row in conn.execute(
                "SELECT DISTINCT username FROM task_runs ORDER BY username")]
            tasks = [(str(row[0]), str(row[1])) for row in conn.execute("""
                SELECT task_id, MAX(task_name) FROM task_runs
                GROUP BY task_id ORDER BY MAX(task_name), task_id
            """)]
        return users, tasks

    def date_bounds(self) -> tuple[date, date]:
        today = datetime.now().astimezone().date()
        with self._db.connection() as conn:
            row = conn.execute("""
                SELECT MIN(started_at), MAX(started_at) FROM (
                    SELECT started_at FROM task_runs
                    UNION ALL SELECT started_at FROM batch_runs
                )
            """).fetchone()
        try:
            earliest = date.fromisoformat(str(row[0])[:10]) if row and row[0] else today
            latest = date.fromisoformat(str(row[1])[:10]) if row and row[1] else today
        except ValueError:
            return today, today
        return earliest, latest

    @staticmethod
    def _task_from_row(row: sqlite3.Row) -> TaskRunRecord:
        return TaskRunRecord(
            task_run_id=str(row["task_run_id"]),
            batch_run_id=str(row["batch_run_id"] or ""),
            username=str(row["username"]), task_id=str(row["task_id"]),
            task_name=str(row["task_name"]), task_scope=str(row["task_scope"]),
            source=str(row["source"]), status=str(row["status"]),
            started_at=str(row["started_at"]), finished_at=str(row["finished_at"]),
            duration_ms=int(row["duration_ms"]),
            params=_load_json(row["params_json"], {}),
            result_path=str(row["result_path"]), log_path=str(row["log_path"]),
            error_message=str(row["error_message"]),
            target_id=str(row["target_id"]),
            target_kind=str(row["target_kind"]),
            target_label=str(row["target_label"]),
            environment=str(row["environment"]), layout=str(row["layout"]),
            input_kind=str(row["input_kind"]),
            active_duration_ms=(
                None if row["active_duration_ms"] is None
                else int(row["active_duration_ms"])
            ),
        )

    @staticmethod
    def _batch_from_row(row: sqlite3.Row) -> BatchRunRecord:
        return BatchRunRecord(
            batch_run_id=str(row["batch_run_id"]),
            config_name=str(row["config_name"]), status=str(row["status"]),
            started_at=str(row["started_at"]), finished_at=str(row["finished_at"]),
            duration_ms=int(row["duration_ms"]),
            input_snapshot=_load_json(row["input_snapshot_json"], {}),
            report_path=str(row["report_path"]),
            error_message=str(row["error_message"]),
            task_count=int(row["task_count"]),
            target_id=str(row["target_id"]),
            target_kind=str(row["target_kind"]),
            target_label=str(row["target_label"]),
            active_duration_ms=(
                None if row["active_duration_ms"] is None
                else int(row["active_duration_ms"])
            ),
        )

    def estimate_task_duration(
        self,
        task_id: str,
        environment: str = "",
        *,
        min_samples: int = 100,
        window: int = 100,
        min_duration_ms: int = 3000,
    ) -> DurationEstimate | None:
        """基于历史完成记录估算任务耗时（最近 ``window`` 条有效记录的中间 80% 截尾均值）。

        优先取扣除暂停后的 ``active_duration_ms``；旧版本未采集该列时自动回退 ``duration_ms``。
        有效样本不足 ``min_samples`` 条时返回 ``None``，避免少量样本误导用户。
        """
        if not task_id:
            return None
        limit = max(int(min_samples), int(window))
        sql = (
            "SELECT COALESCE(active_duration_ms, duration_ms) AS effective_ms "
            "FROM task_runs "
            "WHERE task_id = ? AND environment = ? "
            "AND status = 'completed' "
            "AND COALESCE(active_duration_ms, duration_ms) >= ? "
            "ORDER BY started_at DESC LIMIT ?"
        )
        with self._db.connect() as conn:
            rows = conn.execute(
                sql, (task_id, environment, int(min_duration_ms), limit),
            ).fetchall()
        if len(rows) < int(min_samples):
            return None
        durations = sorted(int(row["effective_ms"]) for row in rows[: int(window)])
        n = len(durations)
        trim = int(n * 0.1)
        middle = durations[trim: n - trim] if (n - 2 * trim) > 0 else durations
        estimated_ms = int(round(sum(middle) / len(middle)))
        return DurationEstimate(
            estimated_ms=estimated_ms,
            sample_count=n,
            bucket=f"{task_id}:{environment}",
        )


class TaskRunSession:
    """一次单任务执行：生成 task_run_id 并归档该线程的日志。

    ``record_history=False`` 时不写任务历史库（探针、试跑、调试用），连数据库
    文件都不碰；逐任务日志仍按同样路径与命名落盘，复盘不受影响。
    """

    def __init__(
        self, *, username: str, task_id: str, task_name: str,
        task_scope: str, params: Any, source: str, batch_run_id: str = "",
        task_run_id: str = "",
        target_id: str = "", target_kind: str = "", target_label: str = "",
        environment: str = "", layout: str = "", input_kind: str = "",
        repository: TaskHistoryRepository | None = None,
        log_root: Path | None = None,
        started_at: datetime | None = None,
        record_history: bool = True,
        active_clock: ActiveClock | None = None,
    ):
        self.record_history = bool(record_history)
        self.repository = (
            (repository or TaskHistoryRepository()) if self.record_history
            else repository)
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
        if not self.record_history:
            return
        assert self.repository is not None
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
        if not self.record_history:
            return
        assert self.repository is not None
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
                 repository: TaskHistoryRepository | None = None,
                 record_history: bool = True,
                 active_clock: ActiveClock | None = None):
        self.record_history = bool(record_history)
        self.repository = (
            (repository or TaskHistoryRepository()) if self.record_history
            else repository)
        self.batch_run_id = uuid.uuid4().hex
        now = time.monotonic()
        self._started_monotonic = now
        self._active_clock = active_clock
        self._started_active = (
            active_clock.active_time(now) if active_clock is not None else now
        )
        if not self.record_history:
            return
        assert self.repository is not None
        self.repository.create_batch_run(BatchRunRecord(
            batch_run_id=self.batch_run_id, config_name=config_name,
            status="running", started_at=_now(), finished_at="",
            duration_ms=0, input_snapshot=input_snapshot, report_path="",
            error_message="", target_id=target_id, target_kind=target_kind,
            target_label=target_label,
        ))

    def finish(self, *, status: str, report_path: Path | None = None,
               error_message: str = "") -> None:
        if not self.record_history:
            return
        assert self.repository is not None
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
    repository: TaskHistoryRepository | None = None,
    min_samples: int = 100,
    window: int = 100,
    min_duration_ms: int = 3000,
):
    """安全查询历史耗时估算；历史库不可用时返回 ``None``，不阻断任务启动。"""
    try:
        if repository is None and not default_db_path().exists():
            return None
        repo = repository or TaskHistoryRepository()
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
