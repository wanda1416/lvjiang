"""Explicit per-run host composition; independent of Qt and domain plugins."""

from __future__ import annotations

import hashlib
import json
import re
import time
from contextlib import contextmanager, nullcontext
from datetime import datetime
from pathlib import Path
from typing import Any

from loguru import logger

from .recording import FullTaskRecorder


def _recording_dir_name(task_id: str, workflow: Path | None, root: Path) -> Path:
    raw = (task_id or (workflow.stem if workflow is not None else "") or "task").strip()
    slug = re.sub(r"[^0-9A-Za-z_-]+", "_", raw).strip("_") or "task"
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    candidate = root / f"{slug}_{stamp}"
    suffix = 2
    while candidate.exists():
        candidate = root / f"{slug}_{stamp}_{suffix}"
        suffix += 1
    return candidate


def recording_scope(
    root: Path,
    *,
    task_run_id: str,
    task_id: str = "",
    batch_run_id: str = "",
    target_scope: str = "",
    provenance: str = "recorded",
    params: dict[str, Any] | None = None,
    previous: Any = None,
):
    """Freeze identity at launch; scope invoked only in the task worker."""
    identity = (str(task_run_id), str(batch_run_id), str(target_scope))
    task_name_hint = str(task_id or "")
    captured_params = dict(params) if isinstance(params, dict) else None
    @contextmanager
    def scope(engine: Any, source: Any):
        # A launch option is one-shot even when the host reuses this engine.
        # Never carry the previous task identity into a later unrecorded execute.
        if getattr(engine, "execution_scope", None) is scope:
            engine.execution_scope = previous
        task_id, batch_id, target = identity
        recorder = None
        profile_recorder = None
        old_profile_port = getattr(engine, "profile_port", None)
        start_wall_time = time.time()
        originals = []
        old_observer = getattr(engine, "capture_observer", None)
        status = {
            "state": "initializing",
            "task_run_id": task_id,
            "batch_run_id": batch_id,
            "task_status": "running",
        }
        engine.full_capture_status = status
        try:
            try:
                workflow = Path(source) if isinstance(source, (str, Path)) else None
                directory = _recording_dir_name(task_name_hint, workflow, root)
                context = {}
                layout_bytes: bytes | None = None
                if engine._layout is not None:
                    try:
                        layout_bytes = (
                            json.dumps(
                                engine._layout.to_dict(), ensure_ascii=False, indent=2
                            )
                            + "\n"
                        ).encode("utf-8")
                        if len(layout_bytes) > 2_000_000:
                            raise ValueError("layout budget")
                        context["layout_sha256"] = hashlib.sha256(
                            layout_bytes
                        ).hexdigest()
                    except Exception as exc:
                        layout_bytes = None
                        status["layout_status"] = f"unsupported:{type(exc).__name__}"
                recorder = FullTaskRecorder(
                    directory,
                    workflow=workflow,
                    task_run_id=task_id or None,
                    batch_run_id=batch_id or None,
                    provenance=provenance,
                    context=context,
                )
                if layout_bytes is not None:
                    (directory / "layout.json").write_bytes(layout_bytes)
                    status["layout_status"] = "ready"
                workflow_entry: str | None = None
                if workflow is not None:
                    try:
                        from ...core.config.resolver import get_resolver

                        resolver = get_resolver()
                        resolved_wf = workflow.resolve()
                        for wf_root in (
                            resolver.local_dir / "workflows",
                            resolver.system_dir / "workflows",
                        ):
                            try:
                                workflow_entry = resolved_wf.relative_to(
                                    wf_root.resolve()
                                ).as_posix()
                                break
                            except ValueError:
                                continue
                    except Exception:
                        workflow_entry = None
                if workflow is not None and workflow_entry is None:
                    try:
                        from ...core.config.resolver import get_resolver
                        from .bundle import bundle_workflow

                        resolver = get_resolver()
                        bundle_workflow(
                            workflow,
                            directory / "workflow_bundle",
                            roots=[
                                resolver.local_dir / "workflows",
                                resolver.system_dir / "workflows",
                            ],
                        )
                        status["bundle_status"] = "ready"
                    except Exception as exc:
                        status["bundle_status"] = f"unsupported:{type(exc).__name__}"
                recorder.account_artifacts(
                    sum(
                        path.stat().st_size
                        for path in directory.rglob("*")
                        if path.is_file() and path.name != "manifest.json"
                    )
                )
                status.update(
                    state="recording",
                    directory=str(directory),
                    target_scope_sha256=hashlib.sha256(
                        target.encode("utf-8")
                    ).hexdigest(),
                )
                capture = recorder.wrap_capture(engine._capture)
                input_ctrl = (
                    recorder.wrap_input(engine._input, capture)
                    if engine._input is not None
                    else None
                )
                observe = recorder.observer("e1", capture=capture)
                owners = [engine]
                if workflow is None:
                    owners.append(source)
                facade = getattr(engine, "_workflow", None)
                if facade is not None and all(facade is not owner for owner in owners):
                    owners.append(facade)
                for owner in owners:
                    for attribute, replacement in [
                        ("_capture", capture),
                        ("_input", input_ctrl),
                    ]:
                        originals.append((owner, attribute, getattr(owner, attribute)))
                        setattr(owner, attribute, replacement)

                registry = getattr(engine, "_key_registry", None)
                if registry is not None:
                    # press caches its backend independently of engine._input.
                    registry._backend = input_ctrl

                def observers(meta, image):
                    observe(meta, image)
                    if old_observer is not None:
                        old_observer(meta, image)

                engine.capture_observer = observers
                if old_profile_port is None:
                    from .profile_port import RecordingProfilePort

                    profile_recorder = RecordingProfilePort()
                    run_user = getattr(engine, "run_username", "")
                    if isinstance(run_user, str) and run_user.strip():
                        profile_recorder.capture_user_snapshot(run_user.strip())
                    engine.profile_port = profile_recorder
                if workflow is None:
                    originals.append(
                        (
                            source,
                            "capture_observer",
                            getattr(source, "capture_observer", None),
                        )
                    )
                    source.capture_observer = observe
                logger.info(
                    "全任务采集已开启: task_run_id={}, directory={}", task_id, directory
                )
                recorder.event(
                    "run_identity",
                    task_run_id=task_id,
                    batch_run_id=batch_id,
                    target_scope_sha256=status["target_scope_sha256"],
                )
            except Exception as exc:
                status.update(state="incomplete", reason=f"setup:{type(exc).__name__}")
                logger.warning("全任务采集启动失败，不影响任务: {}", type(exc).__name__)
            with previous(engine, source) if previous is not None else nullcontext():
                yield
            from ...workflows.result_protocol import return_failure_message

            status["task_status"] = (
                "failed" if return_failure_message(engine.return_value) else "completed"
            )
        except BaseException:
            status["task_status"] = "failed"
            raise
        finally:
            try:
                if engine._stop_check():
                    status["task_status"] = "cancelled"
            except Exception:
                # Diagnostics must not mask a business exception/return.
                pass
            registry = getattr(engine, "_key_registry", None)
            if registry is not None:
                # execute normally did this already; keep held-key cleanup inside
                # the recording also for a directly composed host scope.
                registry.release_all()
            for owner, attribute, original in reversed(originals):
                setattr(owner, attribute, original)
            if registry is not None:
                # Includes a registry first created while the wrapper was installed.
                registry._backend = engine._input
            engine.capture_observer = old_observer
            if profile_recorder is not None:
                engine.profile_port = old_profile_port
            facade = getattr(engine, "_workflow", None)
            if facade is not None and all(
                owner is not facade for owner, _, _ in originals
            ):
                # A lazy facade created while wrapped must not retain the closed recorder.
                facade._capture, facade._input = engine._capture, engine._input
            if recorder is not None:
                try:
                    if status["state"] != "incomplete":
                        try:
                            env_ctx: dict[str, Any] = {
                                "start_wall_time": start_wall_time,
                                "unattended": bool(getattr(engine, "unattended", False)),
                            }
                            raw_delays = getattr(engine, "_delay_params", None)
                            if isinstance(raw_delays, dict):
                                clean_delays = {
                                    str(k): float(v)
                                    for k, v in raw_delays.items()
                                    if isinstance(v, (int, float))
                                    and not isinstance(v, bool)
                                }
                                if clean_delays:
                                    env_ctx["delay_params"] = clean_delays
                            raw_session = getattr(engine, "session", None)
                            if isinstance(raw_session, dict):
                                clean_session = {
                                    str(k): v
                                    for k, v in raw_session.items()
                                    if isinstance(v, (str, int, float, bool))
                                    or v is None
                                }
                                if clean_session:
                                    env_ctx["session"] = clean_session
                            ctx_payload: dict[str, Any] = {"environment": env_ctx}
                            if workflow_entry:
                                ctx_payload["workflow_entry"] = workflow_entry
                            if captured_params:
                                clean_params = {
                                    str(k): v
                                    for k, v in captured_params.items()
                                    if isinstance(v, (str, int, float, bool))
                                    or v is None
                                }
                                if clean_params:
                                    ctx_payload["params"] = clean_params
                            run_env_val = getattr(engine, "run_env", "")
                            if run_env_val in {"desktop", "android"}:
                                ctx_payload["run_env"] = run_env_val
                            if profile_recorder is not None:
                                snap = profile_recorder.export_snapshot()
                                if snap["values"] or snap["history_aggregates"]:
                                    ctx_payload["profile_snapshot"] = snap
                            ctx_bytes = (
                                json.dumps(ctx_payload, ensure_ascii=False, indent=2)
                                + "\n"
                            ).encode("utf-8")
                            if len(ctx_bytes) <= 2_000_000:
                                (recorder.directory / "context.json").write_bytes(
                                    ctx_bytes
                                )
                        except Exception as exc:
                            logger.warning(
                                "全任务采集写入 context.json 失败，不影响录制: {}",
                                type(exc).__name__,
                            )
                    recorder.task_status = status["task_status"]
                    recorder.event("task_result", status=status["task_status"])
                    recorder.close()
                    if status["state"] != "incomplete":
                        status.update(
                            state="incomplete"
                            if recorder.status["reason"]
                            else "complete",
                            reason=recorder.status["reason"],
                        )
                except Exception as exc:
                    status.update(
                        state="incomplete", reason=f"close:{type(exc).__name__}"
                    )
                    logger.warning(
                        "全任务采集收尾失败，不影响任务: {}", type(exc).__name__
                    )

            if status["state"] == "incomplete":
                logger.warning(
                    "全任务采集不完整: task_run_id={}, reason={}",
                    task_id,
                    status.get("reason", ""),
                )
            else:
                logger.info(
                    "全任务采集封口: task_run_id={}, directory={}, task_status={}",
                    task_id,
                    status.get("directory", ""),
                    status["task_status"],
                )

    return scope
