"""Opt-in recent recognition frames. No Qt, device wrappers, disk I/O or simulation imports.

Limits apply per task. Only the latest started task is retained by the host;
concurrent active tasks own independent rings until their execution scopes exit.
"""

from __future__ import annotations

import json
import threading
import uuid
from collections import deque
from collections.abc import Callable, Iterable
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loguru import logger


@dataclass(frozen=True)
class DiagnosticOptions:
    enabled: bool = False
    max_frames: int = 100
    max_bytes: int = 50_000_000
    keep_ring: bool = True

    def __post_init__(self) -> None:
        if self.max_frames < 1 or self.max_bytes < 1:
            raise ValueError("Diagnostic limits must be positive")


@dataclass(frozen=True)
class DiagnosticFrame:
    """Immutable compressed pixels and bounded UTF-8 metadata (not total RSS)."""

    webp: bytes
    metadata: bytes

    @property
    def nbytes(self) -> int:
        return len(self.webp) + len(self.metadata)


def _encode_webp(image: Any) -> bytes:
    # Import/encode only inside an explicitly enabled task's single worker.
    import cv2

    ok, encoded = cv2.imencode(".webp", image, [cv2.IMWRITE_WEBP_QUALITY, 80])
    if not ok:
        raise ValueError("WebP encoding failed")
    return encoded.tobytes()


class RecentFrameHistory:
    """Single encoder, non-waiting admission, frame AND compressed-byte FIFO.

    At most four raw frames, including the one being encoded, and 32 MB of raw
    copies are admitted. Oversized inputs/encoded frames and queue overflow are
    counted, not allowed to block/abort the task. Codec work is outside the lock.
    """

    RAW_LIMIT = 32_000_000
    PENDING_LIMIT = 4

    def __init__(
        self,
        options: DiagnosticOptions,
        identity: dict[str, str],
        *,
        on_frame: Callable[[DiagnosticFrame], Any] | None = None,
    ):
        if not options.enabled:
            raise ValueError("Frame history requires explicit opt-in")
        self.options = options
        self.identity = {key: str(value)[:256] for key, value in identity.items()}
        self.identity["capture_scope"] = uuid.uuid4().hex
        self._on_frame = on_frame
        self._keep_ring = options.keep_ring
        self._condition = threading.Condition()
        self._frames: deque[DiagnosticFrame] = deque()
        self._pending: deque[tuple[bytes, Any]] = deque()
        self._bytes = self._raw_bytes = self._inflight = 0
        self._last_seq = 0
        self._closing = self._discard_results = False
        self._state = "recording"
        self._task_status = "running"
        self._drops = dict.fromkeys(
            (
                "queue_full",
                "raw_oversize",
                "encoded_oversize",
                "codec",
                "close_timeout",
            ),
            0,
        )
        self._evicted = 0
        self._worker = threading.Thread(
            target=self._encode_loop, name="task-diagnostic-encoder", daemon=True
        )
        self._worker.start()

    def observe(self, meta: dict[str, Any], image: Any) -> None:
        # UI previews/backend refreshes never enter this observer. Explicit
        # screenshot export is not recognition; a later from-last recognition
        # can still admit that seq because filtering precedes deduplication.
        source = str(meta.get("source", ""))[:256]
        if source.split("+", 1)[0] == "screenshot":
            return
        seq = int(meta["frame_seq"])
        with self._condition:
            if self._closing or seq <= self._last_seq:
                return
            self._last_seq = seq
            if image.dtype.name != "uint8" or image.ndim != 3 or image.shape[2] != 3:
                self._drops["codec"] += 1
                return
            size = int(image.nbytes)
            if size > self.RAW_LIMIT:
                self._drops["raw_oversize"] += 1
                return
            if (
                self._inflight >= self.PENDING_LIMIT
                or self._raw_bytes + size > self.RAW_LIMIT
            ):
                self._drops["queue_full"] += 1
                return
            metadata = json.dumps(
                {
                    **self.identity,
                    "frame_seq": seq,
                    "source": source,
                    "captured_ns": int(meta["captured_ns"]),
                    "shape": list(image.shape),
                },
                ensure_ascii=False,
            ).encode("utf-8")
            # Borrowed backend pixels are stable only during the callback.
            pixels = image.copy(order="C")
            self._pending.append((metadata, pixels))
            self._inflight += 1
            self._raw_bytes += size
            self._condition.notify()

    def _encode_loop(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: bool(self._pending) or self._closing)
                if not self._pending:
                    self._state = "incomplete" if self._discard_results else "closed"
                    self._condition.notify_all()
                    return
                metadata, image = self._pending.popleft()
            frame = None
            published = None
            try:
                frame = DiagnosticFrame(_encode_webp(image), metadata)
            except Exception:
                with self._condition:
                    self._drops["codec"] += 1
            finally:
                size = int(image.nbytes)
                del image  # Release pixels before allowing another raw admission.
                with self._condition:
                    self._inflight -= 1
                    self._raw_bytes -= size
                    if frame is not None and not self._discard_results:
                        if self._keep_ring:
                            if frame.nbytes > self.options.max_bytes:
                                self._drops["encoded_oversize"] += 1
                            else:
                                self._frames.append(frame)
                                self._bytes += frame.nbytes
                                while (
                                    len(self._frames) > self.options.max_frames
                                    or self._bytes > self.options.max_bytes
                                ):
                                    self._bytes -= self._frames.popleft().nbytes
                                    self._evicted += 1
                        published = frame
                        self._condition.notify_all()
                    else:
                        self._condition.notify_all()
                if published is not None and self._on_frame is not None:
                    try:
                        self._on_frame(published)
                    except Exception:
                        pass
                # Do not keep a raw reference alive while waiting for the next frame.
                del frame, published

    def close(self, task_status: str, *, timeout: float = 2.0) -> None:
        with self._condition:
            if self._closing:
                return
            self._closing = True
            self._task_status = task_status
            self._state = "draining"
            self._condition.notify_all()
        self._worker.join(timeout=timeout)
        with self._condition:
            if self._worker.is_alive():
                self._drops["close_timeout"] += 1
                self._discard_results = True
                for _, image in self._pending:
                    self._raw_bytes -= int(image.nbytes)
                    self._inflight -= 1
                self._pending.clear()
                self._state = "incomplete"

    def clear(self) -> int:
        """清空当前内存缓存帧（不影响正在录制的任务继续采集后续新帧）。"""
        with self._condition:
            cleared = len(self._frames)
            self._frames.clear()
            self._bytes = 0
            return cleared

    def set_keep_ring(self, keep: bool) -> None:
        """中途开关内存环：只影响之后入环的帧，已在环里的帧保留。"""
        with self._condition:
            self._keep_ring = keep

    def frames(self) -> tuple[DiagnosticFrame, ...]:
        """Explicit internal access; callers retaining this tuple own its memory."""
        with self._condition:
            return tuple(self._frames)

    def snapshot(self) -> dict[str, Any]:
        with self._condition:
            return {
                **self.identity,
                "state": self._state,
                "task_status": self._task_status,
                "frames": len(self._frames),
                "retained_bytes": self._bytes,
                "pending": self._inflight,
                "raw_bytes": self._raw_bytes,
                "evicted": self._evicted,
                "dropped": dict(self._drops),
                "max_frames": self.options.max_frames,
                "max_bytes": self.options.max_bytes,
            }


class _LiveScope:
    """One in-flight capture scope, including a standby that has not installed yet."""

    def __init__(self, engine: Any, identity: dict[str, str]) -> None:
        self.engine = engine
        self.identity = identity
        self.original_observer = getattr(engine, "capture_observer", None)
        self.installed: Any = None
        self.history: RecentFrameHistory | None = None


@dataclass(frozen=True)
class DiagnosticRequest:
    """Frozen at a desktop task/batch launch, not at a later worker execution.

    ``standby=True`` 表示启动时三个控件都关：不安装观察者，但记住这场
    正在跑的 scope，以便中途打开开关或「开始落盘」时从这一刻起采集。
    """

    service: TaskDiagnostics
    options: DiagnosticOptions
    standby: bool = False

    def scope(
        self,
        *,
        task_run_id: str,
        batch_run_id: str = "",
        target_scope: str = "",
        username: str = "",
        task_id: str = "",
        task_name: str = "",
        run_mode: str = "",
        previous: Any = None,
    ):
        effective_mode = run_mode or ("batch" if batch_run_id else "")
        identity = {
            "task_run_id": task_run_id,
            "batch_run_id": batch_run_id,
            "target_scope": target_scope,
        }
        for key, value in (
            ("username", username),
            ("task_id", task_id),
            ("task_name", task_name),
            ("run_mode", effective_mode),
        ):
            if value:
                identity[key] = value

        @contextmanager
        def capture_scope(engine: Any, source: Any):
            if getattr(engine, "execution_scope", None) is capture_scope:
                engine.execution_scope = (
                    previous  # Never carry this diagnostic identity into reuse.
                )
            if self.standby:
                should_install = self.service._acquisition_enabled()
                scope_options = DiagnosticOptions(
                    enabled=True,
                    max_frames=self.service.options.max_frames,
                    max_bytes=self.service.options.max_bytes,
                    keep_ring=self.service.memory_enabled,
                )
            else:
                should_install = (
                    self.options.keep_ring or self.service._acquisition_enabled()
                )
                scope_options = self.options
            live = self.service._begin_scope(
                engine, identity, install=should_install, options=scope_options,
            )
            status = "failed"
            try:
                with (
                    previous(engine, source) if previous is not None else nullcontext()
                ):
                    yield
                from ..workflows.result_protocol import return_failure_message

                status = (
                    "failed"
                    if return_failure_message(engine.return_value)
                    else "completed"
                )
            finally:
                self.service._end_scope(live, status)

        return capture_scope


class TaskDiagnostics:
    """Process-local UI settings; retains only the latest started task's ring.

    Active scopes own their rings independently. No task list/history accumulation
    and no disk writes except through the owned dumper. Opening/closing the dialog
    never changes a running scope or aborts a service-level dump.
    """

    def __init__(self, dump_base_dir: Path | None = None) -> None:
        from .task_diagnostics_dump import DiagnosticFrameDumper

        self.options = DiagnosticOptions()
        self.dump_quota_bytes = None  # None → 使用模块默认配额
        self._last: RecentFrameHistory | None = None
        self._frame_listener: Callable[[DiagnosticFrame], Any] | None = None
        self._lock = threading.Lock()
        self._task_dump_armed = False
        self._dump_mode: str | None = None
        self._last_session_dir: Path | None = None
        self._live_stack: list[_LiveScope] = []
        self._dumper = DiagnosticFrameDumper(base_dir=dump_base_dir)
        self._sim_record_enabled = False

    def configure_dump_root(self, base_dir: Path) -> None:
        self._dumper.set_base_dir(base_dir)

    @property
    def dumper(self):
        return self._dumper

    @property
    def dump_root(self) -> Path:
        from .task_diagnostics_dump import default_diagnostics_dump_root

        return self._dumper.base_dir or default_diagnostics_dump_root()

    @property
    def last_session_dir(self) -> Path | None:
        with self._lock:
            return self._last_session_dir

    @property
    def memory_enabled(self) -> bool:
        return self.options.enabled

    @property
    def sim_record_enabled(self) -> bool:
        with self._lock:
            return self._sim_record_enabled

    def set_sim_record_enabled(self, enabled: bool) -> None:
        with self._lock:
            self._sim_record_enabled = bool(enabled)

    @property
    def task_dump_armed(self) -> bool:
        with self._lock:
            return self._task_dump_armed

    @property
    def dump_mode(self) -> str | None:
        with self._lock:
            return self._dump_mode if self._dumper.active else None

    def set_memory_enabled(self, enabled: bool) -> None:
        self.options = DiagnosticOptions(
            enabled,
            self.options.max_frames,
            self.options.max_bytes,
            keep_ring=enabled,
        )
        history = self.latest
        if history is not None:
            history.set_keep_ring(enabled)
        if enabled:
            self.attach_to_running()

    def set_limits(self, *, max_frames: int, max_bytes: int) -> None:
        self.options = DiagnosticOptions(
            self.options.enabled,
            max_frames,
            max_bytes,
            keep_ring=self.options.keep_ring,
        )

    def set_frame_listener(
        self, listener: Callable[[DiagnosticFrame], Any] | None,
    ) -> None:
        """注册/清除已编码帧的额外监听回调（落盘不再依赖这条路径）。"""
        with self._lock:
            self._frame_listener = listener

    def _emit_frame(self, frame: DiagnosticFrame) -> None:
        if self._dumper.active:
            self._dumper.enqueue_frame(frame)
        with self._lock:
            listener = self._frame_listener
        if listener is not None:
            listener(frame)

    def _acquisition_enabled(self) -> bool:
        return (
            self.options.enabled
            or self._task_dump_armed
            or self._dumper.active
        )

    def freeze(self) -> DiagnosticRequest | None:
        if not self._acquisition_enabled():
            return None
        snapshot = DiagnosticOptions(
            enabled=True,
            max_frames=self.options.max_frames,
            max_bytes=self.options.max_bytes,
            keep_ring=self.options.enabled,
        )
        return DiagnosticRequest(self, snapshot)

    def launch_request(self) -> DiagnosticRequest:
        """任务/批次启动时使用。采集已开则与 freeze() 相同；全关时返回待机请求。

        待机请求不安装观察者，因而全关跑完一场与加本通道之前的执行路径一致；
        但中途打开控件时可以从当前这场继续挂接。
        """
        active = self.freeze()
        if active is not None:
            return active
        return DiagnosticRequest(
            self,
            DiagnosticOptions(
                enabled=True,
                max_frames=self.options.max_frames,
                max_bytes=self.options.max_bytes,
                keep_ring=False,
            ),
            standby=True,
        )

    def _remember(self, history: RecentFrameHistory) -> None:
        with self._lock:
            self._last = history

    def clear_cache(self) -> int:
        """清空最近任务的内存帧缓存；若任务已封口则同时释放历史句柄。"""
        with self._lock:
            history = self._last
        if history is None:
            return 0
        cleared = history.clear()
        if history.snapshot()["state"] in ("closed", "incomplete"):
            with self._lock:
                if self._last is history:
                    self._last = None
        return cleared

    @property
    def latest(self) -> RecentFrameHistory | None:
        with self._lock:
            return self._last

    def active_scope(self) -> RecentFrameHistory | None:
        history = self.latest
        if history is None:
            return None
        if history.snapshot()["state"] in ("recording", "draining"):
            return history
        return None

    def set_task_dump_armed(self, armed: bool) -> bool:
        """打开或关闭一次性任务落盘。完整落盘进行中时开开关是空操作，返回 False。"""
        from .task_diagnostics_dump import PACKAGE_LIVE_DUMP, PACKAGE_TASK_DUMP

        if armed:
            if self._dumper.active and self.dump_mode == PACKAGE_LIVE_DUMP:
                return False
            with self._lock:
                self._task_dump_armed = True
            self.attach_to_running()
            history = self.active_scope()
            if history is not None and not self._dumper.active:
                self._start_dump(
                    PACKAGE_TASK_DUMP, mid_start=True, history=history,
                )
            return True
        with self._lock:
            self._task_dump_armed = False
            mode = self._dump_mode
        if mode == PACKAGE_TASK_DUMP:
            self._stop_dump()
        return True

    def start_live_dump(self, *, seed_frames: tuple[DiagnosticFrame, ...] = ()) -> bool:
        """开始完整连续落盘；若一次性落盘已在进行则提升同一会话。"""
        from .task_diagnostics_dump import PACKAGE_LIVE_DUMP, PACKAGE_TASK_DUMP

        mid_start = self.active_scope() is not None or bool(self._live_stack)
        if self._dumper.active and self.dump_mode == PACKAGE_LIVE_DUMP:
            with self._lock:
                self._task_dump_armed = False
            self.attach_to_running()
            if seed_frames:
                self._dumper.enqueue_many(seed_frames)
            return True
        if self._dumper.active and self.dump_mode == PACKAGE_TASK_DUMP:
            self._dumper.promote_to_live_dump()
            with self._lock:
                self._dump_mode = PACKAGE_LIVE_DUMP
                self._task_dump_armed = False
            self.attach_to_running()
            if seed_frames:
                self._dumper.enqueue_many(seed_frames)
            return True
        with self._lock:
            self._task_dump_armed = False
        history = self.active_scope()
        seeds: list[DiagnosticFrame] = list(seed_frames)
        # 关掉内存记录后环里留下的是更早的帧，不能当成这次落盘的起点。
        if history is not None and self.memory_enabled:
            seeds.extend(history.frames())
        self._start_dump(
            PACKAGE_LIVE_DUMP, mid_start=mid_start, history=history, seed=seeds,
        )
        self.attach_to_running()
        return True

    def stop_live_dump(self) -> Path | None:
        """用户停止完整记录（或其它写盘会话）。"""
        return self._stop_dump()

    def export_memory(
        self, *, extra_frames: tuple[DiagnosticFrame, ...] = (),
    ) -> Path | None:
        """把当时的内存环写成 memory_export 会话；环空且无额外帧则不建目录。"""
        from .task_diagnostics_dump import write_export_session

        frames: list[DiagnosticFrame] = []
        seen: set[int] = set()
        for frame in extra_frames:
            identity = id(frame)
            if identity in seen:
                continue
            seen.add(identity)
            frames.append(frame)
        history = self.latest
        snapshot: dict[str, Any] = {}
        if history is not None:
            snapshot = history.snapshot()
            for frame in history.frames():
                identity = id(frame)
                if identity in seen:
                    continue
                seen.add(identity)
                frames.append(frame)
        if not frames:
            return None
        meta = {
            "dropped": snapshot.get("dropped"),
            "evicted": snapshot.get("evicted"),
            "state": snapshot.get("state"),
            "task_status": snapshot.get("task_status"),
            "task_run_id": snapshot.get("task_run_id") or "",
            "batch_run_id": snapshot.get("batch_run_id") or "",
            "capture_scope": snapshot.get("capture_scope") or "",
            "target_scope": snapshot.get("target_scope") or "",
            "username": snapshot.get("username") or "",
            "task_id": snapshot.get("task_id") or "",
            "task_name": snapshot.get("task_name") or "",
            "run_mode": snapshot.get("run_mode") or "",
        }
        path = write_export_session(frames, base_dir=self.dump_root, session_meta=meta)
        if path is not None:
            with self._lock:
                self._last_session_dir = path
        return path

    def on_capture_scope_started(
        self, history: RecentFrameHistory, *, mid_start: bool = False,
    ) -> None:
        from .task_diagnostics_dump import PACKAGE_TASK_DUMP

        if self._dumper.active:
            return
        if not self._task_dump_armed:
            return
        self._start_dump(PACKAGE_TASK_DUMP, mid_start=mid_start, history=history)

    def on_capture_scope_finished(self, history: RecentFrameHistory) -> None:
        from .task_diagnostics_dump import PACKAGE_TASK_DUMP

        if self.dump_mode == PACKAGE_TASK_DUMP:
            self._stop_dump()
            with self._lock:
                self._task_dump_armed = False

    def attach_to_running(self) -> bool:
        """若当前有待机/已开的 capture scope，把观察者安装到这场任务上。"""
        with self._lock:
            if not self._live_stack:
                return False
            live = self._live_stack[-1]
        if live.history is not None:
            return True
        if not self._acquisition_enabled():
            return False
        snapshot = DiagnosticOptions(
            enabled=True,
            max_frames=self.options.max_frames,
            max_bytes=self.options.max_bytes,
            keep_ring=self.options.enabled,
        )
        return self._install_on_live(live, snapshot, mid_start=True)

    def _begin_scope(
        self,
        engine: Any,
        identity: dict[str, str],
        *,
        install: bool,
        options: DiagnosticOptions,
    ) -> _LiveScope:
        live = _LiveScope(engine, identity)
        with self._lock:
            self._live_stack.append(live)
        if install:
            self._install_on_live(live, options, mid_start=False)
        return live

    def _install_on_live(
        self,
        live: _LiveScope,
        options: DiagnosticOptions,
        *,
        mid_start: bool,
    ) -> bool:
        if live.history is not None:
            return True
        try:
            live.original_observer = getattr(live.engine, "capture_observer", None)
            history = RecentFrameHistory(
                options, live.identity, on_frame=self._emit_frame,
            )
            live.history = history
            self._remember(history)

            def observe(meta, pixels):
                try:
                    history.observe(meta, pixels)
                except Exception as exc:
                    logger.warning(
                        "开发诊断记录失败，不影响任务: {}", type(exc).__name__
                    )
                if live.original_observer is not None:
                    live.original_observer(meta, pixels)

            live.installed = observe
            live.engine.capture_observer = observe
            self.on_capture_scope_started(history, mid_start=mid_start)
            return True
        except Exception as exc:
            logger.warning("开发诊断启动失败，不影响任务: {}", type(exc).__name__)
            return False

    def _end_scope(self, live: _LiveScope, status: str) -> None:
        try:
            if live.engine._stop_check():
                status = "cancelled"
        except Exception:
            pass
        if live.installed is not None and live.engine.capture_observer is live.installed:
            live.engine.capture_observer = live.original_observer
        history = live.history
        if history is not None:
            try:
                history.close(status)
                summary = history.snapshot()
                logger.info(
                    "开发诊断封口: task_run_id={}, capture_scope={}, frames={}, bytes={}, dropped={}, task_status={}",
                    summary["task_run_id"],
                    summary["capture_scope"],
                    summary["frames"],
                    summary["retained_bytes"],
                    summary["dropped"],
                    status,
                )
            except Exception as exc:
                logger.warning(
                    "开发诊断收尾失败，不影响任务: {}", type(exc).__name__
                )
            try:
                self.on_capture_scope_finished(history)
            except Exception as exc:
                logger.warning(
                    "任务落盘收尾失败，不影响任务: {}", type(exc).__name__
                )
        with self._lock:
            if self._live_stack and self._live_stack[-1] is live:
                self._live_stack.pop()
            elif live in self._live_stack:
                self._live_stack.remove(live)

    def _start_dump(
        self,
        package_type: str,
        *,
        mid_start: bool,
        history: RecentFrameHistory | None = None,
        seed: Iterable[DiagnosticFrame] | None = None,
    ) -> None:
        meta: dict[str, Any] = {"mid_start": mid_start}
        if mid_start:
            meta["mid_start_note"] = "中途开启，此前未落盘"
        if history is not None:
            snap = history.snapshot()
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
                value = snap.get(key) or ""
                if value:
                    meta[key] = value
        self._dumper.start(
            self.dump_root,
            package_type=package_type,
            mid_start=mid_start,
            quota_bytes=self.dump_quota_bytes,
            session_meta=meta,
        )
        with self._lock:
            self._dump_mode = package_type
        material = list(seed or ())
        if not material and mid_start and history is not None and self.memory_enabled:
            material.extend(history.frames())
        if material:
            self._dumper.enqueue_many(material)

    def _stop_dump(self) -> Path | None:
        path = self._dumper.stop()
        with self._lock:
            self._dump_mode = None
            if path is not None:
                self._last_session_dir = path
        return path
