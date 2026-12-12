"""列举、阅读与打包新格式诊断会话；不读、不迁移旧的 frames.jsonl 目录。"""

from __future__ import annotations

import hashlib
import json
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .task_diagnostics_dump import (
    MAX_UPLOAD_BYTES,
    PACKAGE_LIVE_DUMP,
    PACKAGE_MEMORY_EXPORT,
    PACKAGE_TASK_DUMP,
    PACKAGE_TYPES,
    SESSION_KIND_BATCH,
    SESSION_KIND_MEMORY_EXPORT,
    SESSION_KINDS,
    build_task_segments,
    default_diagnostics_dump_root,
    format_byte_size,
    infer_session_kind,
    iter_meta_records,
    read_session_header,
)

PACKAGE_TYPE_LABELS = {
    PACKAGE_MEMORY_EXPORT: "最近 N 帧导出",
    PACKAGE_TASK_DUMP: "单次任务",
    PACKAGE_LIVE_DUMP: "批量诊断",
}

ESTIMATED_ZIP_BASE_OVERHEAD = 8_192
ESTIMATED_META_OVERHEAD_PER_FRAME = 600


def estimate_zip_bytes(frame_bytes: int, frame_count: int) -> int:
    """估算打包成 STORE ZIP 后的总字节（含 meta.jsonl、index.txt 与 ZIP 头）。"""
    if frame_count <= 0:
        return 0
    return (
        int(frame_bytes)
        + ESTIMATED_ZIP_BASE_OVERHEAD
        + int(frame_count) * ESTIMATED_META_OVERHEAD_PER_FRAME
    )


def package_type_label(package_type: str, *, frame_count: int | None = None) -> str:
    if package_type == PACKAGE_MEMORY_EXPORT and frame_count is not None:
        return f"最近 {frame_count} 帧导出"
    return PACKAGE_TYPE_LABELS.get(package_type, package_type)


def format_session_label(
    package_type: str,
    *,
    username: str = "",
    task_name: str = "",
    run_mode: str = "",
    batch_run_id: str = "",
    is_multi_task: bool = False,
    frame_count: int | None = None,
    session_kind: str = "",
) -> str:
    """生成诊断包的人读标签：单次任务带 用户-任务，多任务/批量展示 批量诊断，缓存导出带 缓存导出。"""
    is_batch_meta = bool(batch_run_id) or run_mode == "batch" or is_multi_task
    kind = session_kind or infer_session_kind(
        package_type,
        header={
            "username": username,
            "task_name": task_name,
            "run_mode": run_mode,
            "batch_run_id": batch_run_id,
        },
        tasks=([{"task_run_id": "1"}, {"task_run_id": "2"}] if is_multi_task else ()),
    )
    target = "-".join(p for p in (username.strip(), task_name.strip()) if p)
    if kind == SESSION_KIND_MEMORY_EXPORT:
        suffix = f"（最近 {frame_count} 帧）" if frame_count is not None else ""
        if is_batch_meta:
            return f"缓存导出：批量诊断{suffix}"
        if target:
            return f"缓存导出：{target}{suffix}"
        return f"缓存导出{suffix}"
    if kind == SESSION_KIND_BATCH:
        return "批量诊断"
    return f"单次任务：{target}" if target else "单次任务"


def format_session_time(started_at: str) -> str:
    """将 ISO 时间戳格式化为紧凑可读的本地时间。"""
    text = str(started_at or "").strip()
    if not text:
        return ""
    try:
        return datetime.fromisoformat(text).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return text


@dataclass(frozen=True)
class DiagnosticSessionInfo:
    path: Path
    package_type: str
    started_at: str
    frame_count: int
    nbytes: int
    mid_start: bool
    truncated: bool
    writing: bool
    closed: bool
    task_run_id: str
    capture_scope: str
    over_upload_limit: bool
    old_format: bool = False
    username: str = ""
    task_id: str = ""
    task_name: str = ""
    run_mode: str = ""
    batch_run_id: str = ""
    is_multi_task: bool = False
    session_kind: str = ""
    tasks: tuple[dict[str, Any], ...] = ()

    @property
    def is_batch(self) -> bool:
        if self.session_kind in SESSION_KINDS:
            return self.session_kind == SESSION_KIND_BATCH
        return (
            bool(self.batch_run_id)
            or self.run_mode == "batch"
            or self.is_multi_task
            or (
                self.package_type == PACKAGE_LIVE_DUMP
                and self.run_mode != "single"
                and not (self.username or self.task_name)
            )
        )

    @property
    def label(self) -> str:
        if self.old_format:
            return "旧格式，不支持"
        return format_session_label(
            self.package_type,
            username=self.username,
            task_name=self.task_name,
            run_mode=self.run_mode,
            batch_run_id=self.batch_run_id,
            is_multi_task=self.is_multi_task,
            frame_count=self.frame_count,
            session_kind=self.session_kind,
        )

    @property
    def selectable(self) -> bool:
        return (
            not self.old_format
            and not self.writing
            and self.package_type in PACKAGE_TYPES
            and self.frame_count > 0
        )


def _frame_bytes(session_dir: Path, records: list[dict[str, Any]]) -> tuple[int, int]:
    frames = [item for item in records if item.get("record") == "frame"]
    total = 0
    for item in frames:
        filename = str(item.get("filename") or "")
        path = session_dir / filename if filename else None
        size = int(item.get("webp_bytes") or item.get("nbytes") or 0)
        if path is not None and path.is_file():
            size = path.stat().st_size
        total += size
    return len(frames), total


def inspect_session(
    session_dir: Path, *, writing_dir: Path | None = None,
) -> DiagnosticSessionInfo | None:
    """阅读一个会话目录。无法识别时返回 None。"""
    if not session_dir.is_dir():
        return None
    meta_path = session_dir / "meta.jsonl"
    old_index = session_dir / "frames.jsonl"
    writing = writing_dir is not None and session_dir.resolve() == writing_dir.resolve()
    if not meta_path.is_file():
        if old_index.is_file():
            return DiagnosticSessionInfo(
                path=session_dir,
                package_type="",
                started_at=_mtime_iso(session_dir),
                frame_count=0,
                nbytes=0,
                mid_start=False,
                truncated=False,
                writing=False,
                closed=False,
                task_run_id="",
                capture_scope="",
                over_upload_limit=False,
                old_format=True,
            )
        return None
    records = iter_meta_records(session_dir)
    header = next((item for item in records if item.get("record") == "session"), None)
    ending = next((item for item in records if item.get("record") == "session_end"), None)
    frames = [item for item in records if item.get("record") == "frame"]
    frame_count, nbytes = _frame_bytes(session_dir, records)
    package_type = str((header or {}).get("package_type") or "")
    started_at = str((header or {}).get("started_at") or _mtime_iso(session_dir))
    truncated = bool((ending or {}).get("truncated")) if ending else False

    def _pick_meta(field_name: str) -> str:
        val = str((header or {}).get(field_name) or "").strip()
        if val:
            return val
        for f in frames:
            v = str(f.get(field_name) or "").strip()
            if v:
                return v
        return ""

    username = _pick_meta("username")
    task_id = _pick_meta("task_id")
    task_name = _pick_meta("task_name")
    run_mode = _pick_meta("run_mode")
    batch_run_id = _pick_meta("batch_run_id")

    computed_tasks = build_task_segments(frames)
    recorded_tasks = (
        (ending or {}).get("tasks")
        if ending is not None and isinstance((ending or {}).get("tasks"), list)
        else (header or {}).get("tasks")
    )
    if (
        isinstance(recorded_tasks, list)
        and recorded_tasks
        and all(isinstance(t, dict) for t in recorded_tasks)
    ):
        tasks_list = list(recorded_tasks)
    else:
        tasks_list = computed_tasks

    task_run_ids = {
        str(r.get("task_run_id") or "").strip()
        for r in ([header] if header else []) + frames + tasks_list
        if str(r.get("task_run_id") or "").strip()
    }
    user_task_pairs = {
        (
            str(r.get("username") or "").strip(),
            str(r.get("task_id") or r.get("task_name") or "").strip(),
        )
        for r in ([header] if header else []) + frames + tasks_list
        if str(r.get("username") or "").strip()
        or str(r.get("task_id") or "").strip()
        or str(r.get("task_name") or "").strip()
    }
    is_multi_task = len(task_run_ids) > 1 or len(user_task_pairs) > 1

    session_kind = infer_session_kind(package_type, header=header, tasks=tasks_list)

    if header is None or package_type not in PACKAGE_TYPES:
        # 有 meta.jsonl 但不是本通道认识的包类型，按不可上传处理。
        return DiagnosticSessionInfo(
            path=session_dir,
            package_type=package_type,
            started_at=started_at,
            frame_count=frame_count,
            nbytes=nbytes,
            mid_start=bool((header or {}).get("mid_start")),
            truncated=truncated,
            writing=writing,
            closed=ending is not None,
            task_run_id=str((header or {}).get("task_run_id") or ""),
            capture_scope=str((header or {}).get("capture_scope") or ""),
            over_upload_limit=estimate_zip_bytes(nbytes, frame_count) > MAX_UPLOAD_BYTES,
            old_format=True,
            username=username,
            task_id=task_id,
            task_name=task_name,
            run_mode=run_mode,
            batch_run_id=batch_run_id,
            is_multi_task=is_multi_task,
            session_kind=session_kind,
            tasks=tuple(tasks_list),
        )
    effective_frames = int((ending or {}).get("frame_count") or frame_count)
    effective_bytes = int((ending or {}).get("bytes") or nbytes)
    return DiagnosticSessionInfo(
        path=session_dir,
        package_type=package_type,
        started_at=started_at,
        frame_count=effective_frames,
        nbytes=effective_bytes,
        mid_start=bool(header.get("mid_start")),
        truncated=truncated,
        writing=writing,
        closed=ending is not None,
        task_run_id=str(header.get("task_run_id") or ""),
        capture_scope=str(header.get("capture_scope") or ""),
        over_upload_limit=estimate_zip_bytes(effective_bytes, effective_frames) > MAX_UPLOAD_BYTES,
        username=username,
        task_id=task_id,
        task_name=task_name,
        run_mode=run_mode,
        batch_run_id=batch_run_id,
        is_multi_task=is_multi_task,
        session_kind=session_kind,
        tasks=tuple(tasks_list),
    )


def list_diagnostic_sessions(
    root: Path | None = None,
    *,
    writing_dir: Path | None = None,
    include_old: bool = True,
) -> list[DiagnosticSessionInfo]:
    """扫描根目录下的会话；新格式在前（按时间新到旧），旧格式可附在后面。"""
    base = root or default_diagnostics_dump_root()
    if not base.is_dir():
        return []
    fresh: list[DiagnosticSessionInfo] = []
    old: list[DiagnosticSessionInfo] = []
    for child in sorted(base.iterdir(), key=_session_sort_key, reverse=True):
        info = inspect_session(child, writing_dir=writing_dir)
        if info is None:
            continue
        if info.old_format:
            if include_old:
                old.append(info)
            continue
        fresh.append(info)
    return fresh + old


def session_frames(session_dir: Path) -> list[dict[str, Any]]:
    """按 meta.jsonl 的 frame 行返回记录（附带解析后的绝对路径）。"""
    frames: list[dict[str, Any]] = []
    for record in iter_meta_records(session_dir):
        if record.get("record") != "frame":
            continue
        filename = str(record.get("filename") or "")
        item = dict(record)
        item["path"] = session_dir / filename if filename else None
        frames.append(item)
    return frames


def pack_diagnostic_session(
    session_dir: Path,
    dest_zip: Path,
    *,
    thin: bool = False,
    max_bytes: int = MAX_UPLOAD_BYTES,
) -> Path:
    """把新格式会话打成 ZIP。旧格式或仍在写入的目录由调用方先拒绝。

    ``thin=True`` 时只装得下的最后一段帧，并在包内标明截断；不会改原目录。
    """
    header = read_session_header(session_dir)
    if header is None or header.get("package_type") not in PACKAGE_TYPES:
        raise ValueError("不是可打包的新格式诊断会话")
    records = iter_meta_records(session_dir)
    frames = [item for item in records if item.get("record") == "frame"]
    ending = next((item for item in records if item.get("record") == "session_end"), None)
    include_overhead = max_bytes >= 1_000_000
    selected, packed_bytes, truncated = _select_frames(
        session_dir, frames, thin=thin, max_bytes=max_bytes,
        include_zip_overhead=include_overhead,
    )
    if not selected:
        raise ValueError("会话里没有可打包的帧")
    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    renumbered = [
        _renumber_frame(item, index)
        for index, item in enumerate(selected, start=1)
    ]
    packed_tasks = build_task_segments(renumbered)
    pack_header = dict(header)
    if truncated:
        pack_header["truncated"] = True
        pack_header["thin_pack"] = True
    packed_kind = infer_session_kind(
        str(pack_header.get("package_type") or ""),
        header=pack_header,
        tasks=packed_tasks,
    )
    pack_header["session_kind"] = packed_kind
    pack_header["tasks"] = packed_tasks
    pack_end = {
        "record": "session_end",
        "ended_at": (ending or {}).get("ended_at") or datetime.now().isoformat(
            timespec="milliseconds"
        ),
        "frame_count": len(renumbered),
        "bytes": packed_bytes,
        "truncated": bool((ending or {}).get("truncated")) or truncated,
        "closed": ending is not None,
        "session_kind": packed_kind,
        "tasks": packed_tasks,
    }
    if ending is None:
        pack_end["unclosed"] = True
    index_lines = _index_text(pack_header, renumbered, pack_end)
    meta_lines = [
        json.dumps(pack_header, ensure_ascii=False),
        *[json.dumps(item, ensure_ascii=False) for item in renumbered],
        json.dumps(pack_end, ensure_ascii=False),
    ]
    with zipfile.ZipFile(dest_zip, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("meta.jsonl", "\n".join(meta_lines) + "\n")
        zf.writestr("index.txt", index_lines)
        for item in renumbered:
            filename = str(item["filename"])
            # selected[index - 1] 与 renumbered 顺序一致，使用原始文件读取。
            zf.write(session_dir / filename, filename)
    if include_overhead and dest_zip.stat().st_size > max_bytes:
        dest_zip.unlink(missing_ok=True)
        raise ValueError("打包后的诊断包超过上传上限，需要显式瘦包")
    return dest_zip


def write_thin_session(
    session_dir: Path,
    *,
    max_bytes: int = MAX_UPLOAD_BYTES,
    dest_dir: Path | None = None,
) -> Path:
    """在本机另写一份不超过上限的瘦包目录，不改原会话。"""
    header = read_session_header(session_dir)
    if header is None or header.get("package_type") not in PACKAGE_TYPES:
        raise ValueError("不是可打包的新格式诊断会话")
    records = iter_meta_records(session_dir)
    frames = [item for item in records if item.get("record") == "frame"]
    ending = next((item for item in records if item.get("record") == "session_end"), None)
    selected, packed_bytes, truncated = _select_frames(
        session_dir, frames, thin=True, max_bytes=max_bytes,
        include_zip_overhead=(max_bytes >= 1_000_000),
    )
    if not selected:
        raise ValueError("没有能放入瘦包的帧")
    parent = dest_dir or session_dir.parent
    parent.mkdir(parents=True, exist_ok=True)
    target = parent / f"{session_dir.name}_thin"
    suffix = 1
    while target.exists():
        target = parent / f"{session_dir.name}_thin_{suffix}"
        suffix += 1
    target.mkdir(parents=True, exist_ok=False)
    renumbered = [
        _renumber_frame(item, index)
        for index, item in enumerate(selected, start=1)
    ]
    thin_tasks = build_task_segments(renumbered)
    pack_header = dict(header)
    pack_header["truncated"] = True
    pack_header["thin_pack"] = True
    pack_header["source_session"] = session_dir.name
    thin_kind = infer_session_kind(
        str(pack_header.get("package_type") or ""),
        header=pack_header,
        tasks=thin_tasks,
    )
    pack_header["session_kind"] = thin_kind
    pack_header["tasks"] = thin_tasks
    meta_lines = [json.dumps(pack_header, ensure_ascii=False)]
    for record in renumbered:
        source = session_dir / str(record["filename"])
        (target / str(record["filename"])).write_bytes(source.read_bytes())
        meta_lines.append(json.dumps(record, ensure_ascii=False))
    meta_lines.append(json.dumps({
        "record": "session_end",
        "ended_at": datetime.now().isoformat(timespec="milliseconds"),
        "frame_count": len(renumbered),
        "bytes": packed_bytes,
        "truncated": True,
        "closed": ending is not None,
        "session_kind": thin_kind,
        "tasks": thin_tasks,
    }, ensure_ascii=False))
    (target / "meta.jsonl").write_text(
        "\n".join(meta_lines) + "\n", encoding="utf-8", newline="\n",
    )
    return target


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fp:
        while True:
            chunk = fp.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def zip_has_new_format(path: Path) -> bool:
    """检查 ZIP 是否含新格式 meta.jsonl（Web 补传拒绝旧包时用）。"""
    try:
        with zipfile.ZipFile(path, "r") as zf:
            if "meta.jsonl" not in zf.namelist():
                return False
            first = zf.read("meta.jsonl").decode("utf-8").splitlines()[:1]
            if not first:
                return False
            header = json.loads(first[0])
            return (
                isinstance(header, dict)
                and header.get("record") == "session"
                and header.get("package_type") in PACKAGE_TYPES
            )
    except (OSError, ValueError, zipfile.BadZipFile):
        return False


def _select_frames(
    session_dir: Path,
    frames: list[dict[str, Any]],
    *,
    thin: bool,
    max_bytes: int,
    include_zip_overhead: bool = False,
) -> tuple[list[dict[str, Any]], int, bool]:
    available: list[tuple[dict[str, Any], int]] = []
    for item in frames:
        filename = str(item.get("filename") or "")
        source = session_dir / filename
        if not filename or not source.is_file():
            continue
        available.append((item, source.stat().st_size))
    if not available:
        return [], 0, False
    total = sum(size for _item, size in available)
    effective_total = (
        estimate_zip_bytes(total, len(available)) if include_zip_overhead else total
    )
    if not thin or effective_total <= max_bytes:
        if effective_total > max_bytes:
            raise ValueError("会话超过上传上限，需要显式瘦包")
        return [item for item, _size in available], total, False
    budget = max(
        0,
        max_bytes - (ESTIMATED_ZIP_BASE_OVERHEAD if include_zip_overhead else 0),
    )
    per_frame_overhead = ESTIMATED_META_OVERHEAD_PER_FRAME if include_zip_overhead else 0
    selected: list[tuple[dict[str, Any], int]] = []
    used = 0
    used_budget = 0
    for item, size in reversed(available):
        cost = size + per_frame_overhead
        if used_budget + cost > budget:
            break
        selected.append((item, size))
        used += size
        used_budget += cost
    selected.reverse()
    return [item for item, _size in selected], used, True


def _renumber_frame(item: dict[str, Any], index: int) -> dict[str, Any]:
    record = dict(item)
    record["record"] = "frame"
    record["index"] = index
    original = str(item.get("filename") or f"{index:04d}.webp")
    # 保留原文件名，避免无谓重编码；瘦包若从中间截取，文件名不必从 0001 重排。
    record["filename"] = original
    return record


def _index_text(
    header: dict[str, Any],
    frames: list[dict[str, Any]],
    ending: dict[str, Any],
) -> str:
    package_type = str(header.get("package_type") or "")
    session_kind = str(header.get("session_kind") or ending.get("session_kind") or "")
    username = str(header.get("username") or "")
    task_name = str(header.get("task_name") or "")
    run_mode = str(header.get("run_mode") or "")
    batch_run_id = str(header.get("batch_run_id") or "")
    tasks = header.get("tasks") or ending.get("tasks") or []
    label = format_session_label(
        package_type,
        username=username,
        task_name=task_name,
        run_mode=run_mode,
        batch_run_id=batch_run_id,
        frame_count=len(frames),
        session_kind=session_kind,
    )
    task_lines: list[str] = []
    if isinstance(tasks, list) and tasks:
        task_lines.append("tasks:")
        for t in tasks:
            if not isinstance(t, dict):
                continue
            task_lines.append(
                f"  #{t.get('start_index', '?')}-{t.get('end_index', '?')} "
                f"({t.get('frame_count', 0)} frames) "
                f"task_id={t.get('task_id', '')} "
                f"task_run_id={t.get('task_run_id', '')} "
                f"username={t.get('username', '')} "
                f"task_name={t.get('task_name', '')}"
            )
    lines = [
        f"package_type: {package_type}",
        *( [f"session_kind: {session_kind}"] if session_kind else [] ),
        f"label: {label}",
        *( [f"username: {username}"] if username else [] ),
        *( [f"task_name: {task_name}"] if task_name else [] ),
        *( [f"run_mode: {run_mode}"] if run_mode else [] ),
        *( [f"batch_run_id: {batch_run_id}"] if batch_run_id else [] ),
        f"started_at: {header.get('started_at', '')}",
        f"ended_at: {ending.get('ended_at', '')}",
        f"frames: {ending.get('frame_count', len(frames))}",
        f"bytes: {ending.get('bytes', 0)} ({format_byte_size(int(ending.get('bytes') or 0))})",
        f"truncated: {bool(ending.get('truncated'))}",
        f"mid_start: {bool(header.get('mid_start'))}",
        f"closed: {bool(ending.get('closed'))}",
        *task_lines,
        "",
        "index\tframe_seq\tsource\tfilename\tcaptured_ns",
    ]
    for index, item in enumerate(frames, start=1):
        lines.append(
            f"{index}\t{item.get('frame_seq', '')}\t{item.get('source', '')}\t"
            f"{item.get('filename', '')}\t{item.get('captured_ns', '')}"
        )
    return "\n".join(lines) + "\n"


def _mtime_iso(path: Path) -> str:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime).isoformat(
            timespec="milliseconds"
        )
    except OSError:
        return ""


def _session_sort_key(path: Path) -> tuple[float, str]:
    try:
        return (path.stat().st_mtime, path.name)
    except OSError:
        return (0.0, path.name)
