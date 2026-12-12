"""诊断帧按会话落盘到 logs/diagnostics/<timestamp>/（异步单写线程，不阻塞 UI）。

目标格式以 ``meta.jsonl`` 为唯一索引：首行 ``session``、随后 ``frame``、
封口 ``session_end``。废弃 ``frames.jsonl``，目录在第一帧成功写入时才创建。
"""

from __future__ import annotations

import json
import queue
import re
import shutil
import threading
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from loguru import logger

from .. import constants
from ..core.feedback.limits import MAX_DIAGNOSTIC_BUNDLE_BYTES
from .task_diagnostics import DiagnosticFrame

_SAFE_SOURCE_RE = re.compile(r"[^0-9A-Za-z._-]+")

PACKAGE_MEMORY_EXPORT = "memory_export"
PACKAGE_TASK_DUMP = "task_dump"
PACKAGE_LIVE_DUMP = "live_dump"
PACKAGE_TYPES = (PACKAGE_MEMORY_EXPORT, PACKAGE_TASK_DUMP, PACKAGE_LIVE_DUMP)

SESSION_KIND_SINGLE = "single"
SESSION_KIND_BATCH = "batch"
SESSION_KIND_MEMORY_EXPORT = "memory_export"
SESSION_KINDS = (SESSION_KIND_SINGLE, SESSION_KIND_BATCH, SESSION_KIND_MEMORY_EXPORT)

# 上传契约（不是写盘配额）：与反馈清单 size 上限一致。
MAX_UPLOAD_BYTES = MAX_DIAGNOSTIC_BUNDLE_BYTES

# 写盘磁盘配额默认 4 GiB；测试可注入更小值。与 64MB 上传上限不是同一个数字。
DEFAULT_DUMP_QUOTA_BYTES = 4 * 1024 * 1024 * 1024

_PROMOTE = object()


def parse_frame_metadata(frame: DiagnosticFrame) -> dict[str, Any]:
    """解析 DiagnosticFrame.metadata JSON；损坏时返回空字典。"""
    try:
        data = json.loads(frame.metadata.decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def frame_identity(
    frame: DiagnosticFrame, meta: dict[str, Any] | None = None,
) -> tuple[str, int]:
    """返回帧的唯一标识 (capture_scope, frame_seq)。"""
    info = parse_frame_metadata(frame) if meta is None else meta
    scope = str(info.get("capture_scope") or "")
    try:
        seq = int(info.get("frame_seq", 0))
    except (TypeError, ValueError):
        seq = 0
    return (scope, seq)


def default_diagnostics_dump_root() -> Path:
    return constants.PROJECT_ROOT / "logs" / "diagnostics"


def format_byte_size(nbytes: int) -> str:
    """用十进制单位格式化体积，与内存环「50 MB」口径一致。"""
    value = int(nbytes)
    if value < 1_000:
        return f"{value} B"
    if value < 1_000_000:
        return f"{value / 1_000:.1f} KB"
    if value < 1_000_000_000:
        return f"{value / 1_000_000:.1f} MB"
    return f"{value / 1_000_000_000:.2f} GB"


def _choose_session_path(base_dir: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
    candidate = base_dir / stamp
    suffix = 1
    while candidate.exists():
        candidate = base_dir / f"{stamp}_{suffix}"
        suffix += 1
    return candidate


def _safe_source_token(source: str) -> str:
    cleaned = _SAFE_SOURCE_RE.sub("_", source.strip()).strip("._-")
    return (cleaned or "frame")[:48]


_TASK_IDENTITY_FIELDS = (
    "task_run_id",
    "task_id",
    "task_name",
    "username",
    "batch_run_id",
    "run_mode",
    "capture_scope",
)


def build_task_segments(frame_records: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """按文件内连续帧序列聚合任务分段，记录任务身份（含 task_id）与文件内帧编号范围。"""
    segments: list[dict[str, Any]] = []
    current_key: tuple[str, ...] | None = None
    for pos, rec in enumerate(frame_records, start=1):
        try:
            idx = int(rec.get("index") or pos)
        except (TypeError, ValueError):
            idx = pos
        filename = str(rec.get("filename") or "")
        identity = tuple(str(rec.get(field) or "").strip() for field in _TASK_IDENTITY_FIELDS)
        if current_key is not None and identity == current_key:
            seg = segments[-1]
            seg["end_index"] = idx
            seg["frame_count"] = int(seg["frame_count"]) + 1
            if filename:
                seg["end_filename"] = filename
            continue
        seg_dict: dict[str, Any] = {}
        for field_name, value in zip(_TASK_IDENTITY_FIELDS, identity, strict=True):
            if value:
                seg_dict[field_name] = value
        seg_dict["start_index"] = idx
        seg_dict["end_index"] = idx
        seg_dict["frame_count"] = 1
        if filename:
            seg_dict["start_filename"] = filename
            seg_dict["end_filename"] = filename
        segments.append(seg_dict)
        current_key = identity
    return segments


def infer_session_kind(
    package_type: str,
    *,
    header: dict[str, Any] | None = None,
    tasks: Iterable[dict[str, Any]] = (),
) -> str:
    """判定会话类型：single（单次）/ batch（批量或跨任务）/ memory_export（缓存导出）。"""
    if package_type == PACKAGE_MEMORY_EXPORT:
        return SESSION_KIND_MEMORY_EXPORT
    entries: list[dict[str, Any]] = []
    if header:
        entries.append(header)
    entries.extend(tasks)

    task_run_ids: set[str] = set()
    user_tasks: set[tuple[str, str]] = set()
    has_single_hint = False
    for entry in entries:
        batch_id = str(entry.get("batch_run_id") or "").strip()
        run_mode = str(entry.get("run_mode") or "").strip()
        if batch_id or run_mode == "batch":
            return SESSION_KIND_BATCH
        run_id = str(entry.get("task_run_id") or "").strip()
        if run_id:
            task_run_ids.add(run_id)
        uname = str(entry.get("username") or "").strip()
        tid = str(entry.get("task_id") or "").strip()
        tname = str(entry.get("task_name") or "").strip()
        if uname or tid or tname:
            user_tasks.add((uname, tid or tname))
            has_single_hint = True
        if run_mode == "single":
            has_single_hint = True
    if len(task_run_ids) > 1 or len(user_tasks) > 1:
        return SESSION_KIND_BATCH
    if package_type == PACKAGE_LIVE_DUMP and not has_single_hint:
        return SESSION_KIND_BATCH
    return SESSION_KIND_SINGLE


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="milliseconds")


def _environment_snapshot() -> dict[str, str]:
    try:
        from ..core.feedback.payload import collect_environment

        return collect_environment()
    except Exception:  # noqa: BLE001 — 环境快照失败不得挡住落盘
        return {}


def iter_meta_records(session_dir: Path) -> list[dict[str, Any]]:
    """读取 ``meta.jsonl``；缺文件或损坏行会被跳过。"""
    path = session_dir / "meta.jsonl"
    records: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return records
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict):
            records.append(data)
    return records


def read_session_header(session_dir: Path) -> dict[str, Any] | None:
    for record in iter_meta_records(session_dir):
        if record.get("record") == "session":
            return record
    return None


@dataclass
class _DumpSessionState:
    """单次落盘会话的可变状态；与后续新会话隔离，避免超时旧线程串写。"""

    root: Path
    planned_dir: Path
    package_type: str
    mid_start: bool
    quota_bytes: int
    session_meta: dict[str, Any] = field(default_factory=dict)
    session_dir: Path | None = None
    written: int = 0
    written_bytes: int = 0
    errors: int = 0
    truncated: bool = False
    header_written: bool = False


class DiagnosticFrameDumper:
    """将诊断帧异步写入独立会话目录（第一帧成功写入时才创建目录）。

    每次 start() 预定一个 ``logs/diagnostics/<timestamp>/`` 路径：
    - 每帧以原 WebP 字节落盘（``0001_seq0001_<source>.webp``），零重编码；
    - 元数据追加写入 ``meta.jsonl``（UTF-8 / LF），不再写 ``frames.jsonl``。
    """

    def __init__(self, base_dir: Path | None = None) -> None:
        self._base_dir = base_dir
        self._lock = threading.Lock()
        self._queue: queue.Queue[object] | None = None
        self._worker: threading.Thread | None = None
        self._seen: set[tuple[str, int]] = set()
        self._active = False
        self._session: _DumpSessionState | None = None

    def set_base_dir(self, base_dir: Path | None) -> None:
        with self._lock:
            if self._active:
                return
            self._base_dir = base_dir

    @property
    def base_dir(self) -> Path | None:
        with self._lock:
            return self._base_dir

    @property
    def active(self) -> bool:
        with self._lock:
            return self._active

    @property
    def session_dir(self) -> Path | None:
        """已真正创建的会话目录；尚未写出第一帧时为 None。"""
        with self._lock:
            return self._session.session_dir if self._session is not None else None

    @property
    def planned_dir(self) -> Path | None:
        with self._lock:
            return self._session.planned_dir if self._session is not None else None

    @property
    def written_count(self) -> int:
        with self._lock:
            return self._session.written if self._session is not None else 0

    @property
    def written_bytes(self) -> int:
        with self._lock:
            return self._session.written_bytes if self._session is not None else 0

    @property
    def error_count(self) -> int:
        with self._lock:
            return self._session.errors if self._session is not None else 0

    @property
    def truncated(self) -> bool:
        with self._lock:
            return self._session.truncated if self._session is not None else False

    @property
    def package_type(self) -> str:
        with self._lock:
            return self._session.package_type if self._session is not None else PACKAGE_LIVE_DUMP

    @property
    def mid_start(self) -> bool:
        with self._lock:
            return self._session.mid_start if self._session is not None else False

    @property
    def quota_bytes(self) -> int:
        with self._lock:
            return self._session.quota_bytes if self._session is not None else DEFAULT_DUMP_QUOTA_BYTES

    def start(
        self,
        base_dir: Path | None = None,
        *,
        package_type: str = PACKAGE_LIVE_DUMP,
        mid_start: bool = False,
        quota_bytes: int | None = None,
        session_meta: dict[str, Any] | None = None,
    ) -> None:
        """开启一次新的落盘会话；不预先创建目录。若已开启则先停止旧会话。"""
        if package_type not in PACKAGE_TYPES:
            raise ValueError(f"unknown package_type: {package_type}")
        if self.active:
            self.stop()
        root = base_dir or self._base_dir or default_diagnostics_dump_root()
        planned = _choose_session_path(root)
        q: queue.Queue[object] = queue.Queue()
        session = _DumpSessionState(
            root=root,
            planned_dir=planned,
            package_type=package_type,
            mid_start=mid_start,
            quota_bytes=DEFAULT_DUMP_QUOTA_BYTES if quota_bytes is None else int(quota_bytes),
            session_meta=dict(session_meta or {}),
        )
        worker = threading.Thread(
            target=self._write_loop,
            args=(session, q),
            name="task-diagnostic-dumper",
            daemon=True,
        )
        with self._lock:
            self._base_dir = root
            self._session = session
            self._queue = q
            self._worker = worker
            self._seen = set()
            self._active = True
        worker.start()

    def enqueue_frame(self, frame: DiagnosticFrame) -> bool:
        """去重入队一帧；未开启、已截断或已写入过返回 False。"""
        key = frame_identity(frame)
        with self._lock:
            if (
                not self._active
                or self._session is None
                or self._session.truncated
                or self._queue is None
                or key in self._seen
            ):
                return False
            self._seen.add(key)
            self._queue.put(frame)
            return True

    def enqueue_many(self, frames: Iterable[DiagnosticFrame]) -> int:
        added = 0
        for frame in frames:
            if self.enqueue_frame(frame):
                added += 1
        return added

    def promote_to_live_dump(self) -> bool:
        """把进行中的一次性会话提升为完整记录；无活动会话时返回 False。"""
        with self._lock:
            if not self._active or self._session is None or self._queue is None:
                return False
            if self._session.package_type == PACKAGE_LIVE_DUMP:
                return True
            self._session.package_type = PACKAGE_LIVE_DUMP
            self._queue.put(_PROMOTE)
            return True

    def stop(self, *, timeout: float = 5.0) -> Path | None:
        """结束当前落盘会话并等待写线程刷盘退出。

        Returns:
            已写出至少一帧时的会话目录；零帧则目录不会保留，返回 None。
        """
        with self._lock:
            if not self._active:
                return self._session.session_dir if self._session is not None else None
            self._active = False
            q = self._queue
            worker = self._worker
            session = self._session
            self._queue = None
            self._worker = None
        if q is not None:
            q.put(None)
        if worker is not None and worker.is_alive():
            worker.join(timeout=timeout)
        with self._lock:
            return session.session_dir if session is not None else None

    def _write_loop(
        self,
        session: _DumpSessionState,
        q: queue.Queue[object],
    ) -> None:
        session_dir: Path | None = None
        index = 0
        written_records: list[dict[str, Any]] = []
        while True:
            item = q.get()
            if item is None:
                self._finalize(session, session_dir, build_task_segments(written_records))
                return
            if item is _PROMOTE:
                self._rewrite_package_type(session, session_dir, PACKAGE_LIVE_DUMP)
                continue
            if not isinstance(item, DiagnosticFrame):
                continue
            frame = item
            with self._lock:
                if session.truncated:
                    continue
                quota = session.quota_bytes
                used = session.written_bytes
            if used + len(frame.webp) > quota:
                with self._lock:
                    session.truncated = True
                continue
            meta = parse_frame_metadata(frame)
            seq = int(meta.get("frame_seq", 0) or 0)
            source_token = _safe_source_token(str(meta.get("source") or "frame"))
            try:
                if session_dir is None:
                    session_dir = self._create_session_dir(session, meta)
                index += 1
                filename = f"{index:04d}_seq{seq:04d}_{source_token}.webp"
                record = {
                    "record": "frame",
                    "index": index,
                    "filename": filename,
                    "captured_ns": meta.get("captured_ns"),
                    "written_at": _now_iso(),
                    "frame_seq": seq,
                    "source": meta.get("source") or "",
                    "nbytes": frame.nbytes,
                    "webp_bytes": len(frame.webp),
                }
                for key in (
                    "task_run_id",
                    "batch_run_id",
                    "capture_scope",
                    "target_scope",
                    "username",
                    "task_id",
                    "task_name",
                    "run_mode",
                    "shape",
                ):
                    if key in meta:
                        record[key] = meta[key]
                (session_dir / filename).write_bytes(frame.webp)
                with (session_dir / "meta.jsonl").open(
                    "a", encoding="utf-8", newline="\n"
                ) as fp:
                    fp.write(json.dumps(record, ensure_ascii=False) + "\n")
                summary_rec = {
                    "index": index,
                    "filename": filename,
                    **{k: record[k] for k in _TASK_IDENTITY_FIELDS if k in record},
                }
                written_records.append(summary_rec)
                with self._lock:
                    session.written += 1
                    session.written_bytes += len(frame.webp)
                    if used + len(frame.webp) >= quota:
                        session.truncated = True
            except OSError as exc:
                logger.warning("诊断帧落盘失败: {}", exc)
                with self._lock:
                    session.errors += 1

    def _create_session_dir(
        self, session: _DumpSessionState, first_meta: dict[str, Any],
    ) -> Path:
        session.root.mkdir(parents=True, exist_ok=True)
        with self._lock:
            package_type = session.package_type
            mid_start = session.mid_start
            quota = session.quota_bytes
            extra = dict(session.session_meta)
        header: dict[str, Any] = {
            "record": "session",
            "package_type": package_type,
            "started_at": _now_iso(),
            "mid_start": mid_start,
            "quota_bytes": quota,
            "environment": _environment_snapshot(),
        }
        for key in (
            "task_run_id",
            "batch_run_id",
            "capture_scope",
            "target_scope",
            "username",
            "task_id",
            "task_name",
            "run_mode",
        ):
            value = extra.get(key, first_meta.get(key, ""))
            if value not in (None, ""):
                header[key] = value
        for key, value in extra.items():
            if key not in header and value is not None:
                header[key] = value
        header["session_kind"] = infer_session_kind(package_type, header=header)
        candidate = session.planned_dir
        suffix = 1
        while candidate.exists():
            candidate = session.planned_dir.parent / f"{session.planned_dir.name}_{suffix}"
            suffix += 1
        candidate.mkdir(parents=True, exist_ok=False)
        with (candidate / "meta.jsonl").open("w", encoding="utf-8", newline="\n") as fp:
            fp.write(json.dumps(header, ensure_ascii=False) + "\n")
        with self._lock:
            session.planned_dir = candidate
            session.session_dir = candidate
            session.header_written = True
        return candidate

    def _rewrite_package_type(
        self,
        session: _DumpSessionState,
        session_dir: Path | None,
        package_type: str,
    ) -> None:
        with self._lock:
            session.package_type = package_type
        if session_dir is None:
            return
        path = session_dir / "meta.jsonl"
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            return
        lines = raw.splitlines()
        if not lines:
            return
        try:
            header = json.loads(lines[0])
        except ValueError:
            return
        if not isinstance(header, dict) or header.get("record") != "session":
            return
        header["package_type"] = package_type
        lines[0] = json.dumps(header, ensure_ascii=False)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")

    def _finalize(
        self,
        session: _DumpSessionState,
        session_dir: Path | None,
        task_segments: list[dict[str, Any]],
    ) -> None:
        with self._lock:
            written = session.written
            written_bytes = session.written_bytes
            truncated = session.truncated
            package_type = session.package_type
        if session_dir is None or written == 0:
            self._discard_empty(session, session_dir)
            return
        meta_path = session_dir / "meta.jsonl"
        header_dict: dict[str, Any] | None = None
        existing_lines: list[str] = []
        try:
            existing_lines = meta_path.read_text(encoding="utf-8").splitlines()
            if existing_lines:
                parsed = json.loads(existing_lines[0])
                if isinstance(parsed, dict) and parsed.get("record") == "session":
                    header_dict = parsed
        except (OSError, ValueError):
            header_dict = None
        session_kind = infer_session_kind(
            package_type, header=header_dict, tasks=task_segments,
        )
        ending = {
            "record": "session_end",
            "ended_at": _now_iso(),
            "frame_count": written,
            "bytes": written_bytes,
            "truncated": truncated,
            "session_kind": session_kind,
            "tasks": task_segments,
        }
        try:
            if header_dict is not None:
                header_dict["session_kind"] = session_kind
                header_dict["tasks"] = task_segments
                existing_lines[0] = json.dumps(header_dict, ensure_ascii=False)
                existing_lines.append(json.dumps(ending, ensure_ascii=False))
                meta_path.write_text(
                    "\n".join(existing_lines) + "\n", encoding="utf-8", newline="\n",
                )
            else:
                with meta_path.open("a", encoding="utf-8", newline="\n") as fp:
                    fp.write(json.dumps(ending, ensure_ascii=False) + "\n")
        except OSError as exc:
            logger.warning("诊断会话封口失败: {}", exc)
            with self._lock:
                session.errors += 1

    def _discard_empty(self, session: _DumpSessionState, session_dir: Path | None) -> None:
        with self._lock:
            session.session_dir = None
        if session_dir is None or not session_dir.exists():
            return
        try:
            entries = list(session_dir.iterdir())
        except OSError:
            return
        # 零帧：删除空目录，或只留下无 frame 的 meta 头。
        useful = [
            path
            for path in entries
            if path.name != "meta.jsonl" and path.suffix.lower() == ".webp"
        ]
        if useful:
            return
        try:
            shutil.rmtree(session_dir)
        except OSError as exc:
            logger.warning("删除空诊断会话目录失败: {}", exc)


def write_export_session(
    frames: Iterable[DiagnosticFrame],
    *,
    base_dir: Path,
    session_meta: dict[str, Any] | None = None,
    quota_bytes: int | None = None,
) -> Path | None:
    """同步把一组帧写成 ``memory_export`` 会话；空输入不建目录。"""
    material = list(frames)
    if not material:
        return None
    dumper = DiagnosticFrameDumper(base_dir=base_dir)
    dumper.start(
        package_type=PACKAGE_MEMORY_EXPORT,
        session_meta=session_meta,
        quota_bytes=quota_bytes,
    )
    dumper.enqueue_many(material)
    return dumper.stop()
