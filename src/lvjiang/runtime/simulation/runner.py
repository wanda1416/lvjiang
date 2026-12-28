"""Isolated subprocess composition root; no runtime/config imports at module load."""

from __future__ import annotations

import argparse
import dataclasses
import json
import math
import os
import random
import subprocess
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any


def _guard(
    runtime: Path,
    fixture: Path,
    *,
    read_additional: tuple[Path, ...] = (),
    write_additional: tuple[Path, ...] = (),
) -> None:
    """Accidental-I/O guard for trusted WF, NOT an OS sandbox for hostile code.

    Python/script imports and unmodelled builtin capabilities are rejected by
    preflight as well. No socket/device subprocess is available to the worker.
    """
    source = Path(__file__).resolve().parents[3]
    read_roots = [
        *read_additional,
        *write_additional,
        runtime,
        fixture,
        source,
        Path(sys.prefix).resolve(),
        Path(sys.base_prefix).resolve(),
        Path("/usr"),
        Path("/lib"),
        Path("/proc"),
        Path("/etc"),
        Path("/sys"),
    ]

    def path_allowed(raw: Any, writing: bool = False) -> bool:
        if isinstance(raw, int) or raw is None:
            return True
        try:
            path = Path(os.fsdecode(raw)).resolve()
        except (TypeError, ValueError):
            return False
        return any(
            path.is_relative_to(p)
            for p in ([runtime, *write_additional] if writing else read_roots)
        )

    def audit(event: str, args: tuple) -> None:
        if event.startswith("socket.") or event in {
            "subprocess.Popen",
            "os.system",
            "os.exec",
            "os.posix_spawn",
            "os.fork",
        }:
            raise PermissionError(f"offline worker forbids {event}")
        if event == "open":
            path, mode, flags = args
            writing = bool(
                (flags or 0)
                & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
            )
            writing = writing or bool(mode and any(c in mode for c in "wax+"))
            if not path_allowed(path, writing):
                raise PermissionError(
                    "offline worker file access outside permitted roots"
                )
        elif event in {
            "os.mkdir",
            "os.remove",
            "os.rmdir",
            "os.chmod",
            "os.truncate",
            "os.utime",
        }:
            if not path_allowed(args[0], True):
                raise PermissionError("offline worker write outside runtime")
        elif event in {"os.rename", "os.link", "os.symlink"}:
            if not all(path_allowed(p, True) for p in args[:2]):
                raise PermissionError("offline worker link/rename outside runtime")
        elif event == "sqlite3.connect" and str(args[0]) != ":memory:":
            if not path_allowed(args[0], True):
                raise PermissionError("offline worker database outside runtime")
        elif event in {"os.listdir", "os.scandir"} and not path_allowed(args[0]):
            raise PermissionError("offline worker directory outside permitted roots")

    sys.addaudithook(audit)


def _preflight(
    workflow: Path,
    libraries: list[Path] | None = None,
    *,
    run_env: str = "",
    require_environment: bool = False,
    allow_profile: bool = False,
) -> None:
    from ...workflows.analysis.workflow_references import (
        _static_env_condition,
        reachable_procs,
    )
    from ...workflows.grammar.ast_nodes import CallProc, Eval, FuncCall, If, Recognize
    from ...workflows.grammar.parser import parse_file
    from .policy import (
        PROFILE_FUNCTIONS,
        PURE_FUNCTIONS,
        TIME_FUNCTIONS,
        UI_FUNCTIONS,
        UNSUPPORTED_NODES,
    )
    from .scenario import SimulationError

    allowed_functions = (
        PURE_FUNCTIONS
        | UI_FUNCTIONS
        | TIME_FUNCTIONS
        | (PROFILE_FUNCTIONS if allow_profile else frozenset())
    )

    programs = [parse_file(path) for path in (libraries or [])] + [parse_file(workflow)]
    program = programs[-1]
    procs = {name: proc for item in programs for name, proc in item.procs.items()}

    def walk(value: Any) -> None:
        if dataclasses.is_dataclass(value) and not isinstance(value, type):
            kind = type(value).__name__
            if kind in UNSUPPORTED_NODES:
                raise SimulationError("unsupported_capability", kind)
            if (
                require_environment
                and isinstance(value, (FuncCall, Eval))
                and value.func_name in {"env", "check_env"}
                and not run_env
            ):
                raise SimulationError(
                    "unsupported_environment", "fixture must declare run_env"
                )
            internal_eval = isinstance(value, Eval) and value.func_name in {
                "__expr__",
                "__literal__",
                "__dict__",
                "__list__",
                "__tuple__",
                "__default__",
                "__arith__",
            }
            if (
                isinstance(value, (FuncCall, Eval))
                and value.func_name not in allowed_functions
                and not internal_eval
            ):
                raise SimulationError("unsupported_capability", value.func_name)
            if isinstance(value, CallProc) and value.name not in procs:
                raise SimulationError("unsupported_capability", value.name)
            if isinstance(value, Recognize) and value.with_func is not None:
                raise SimulationError("unsupported_capability", "recognize transform")
            if isinstance(value, If):
                walk(value.condition)
                env_result = _static_env_condition(value.condition, run_env)
                if env_result is True:
                    walk(value.then_body)
                elif env_result is False:
                    walk(value.else_body)
                else:
                    walk(value.then_body)
                    walk(value.else_body)
                return
            for field in dataclasses.fields(value):
                walk(getattr(value, field.name))
        elif isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, (tuple, list)):
            for item in value:
                walk(item)

    walk(program.body)
    for name in reachable_procs(program.body, procs, run_env):
        walk(procs[name])


def _worker(
    fixture: Path,
    directory: Path,
    *,
    record: bool = False,
    ocr_cache: Path | None = None,
) -> int:
    # Before importing constants, configuration, OCR, plugins, or engine.
    runtime = directory / "runtime"
    runtime.mkdir()
    # 挂载当前工作树最新系统资产与完整多文件 .wf 树（SUT：app.yaml / ocr.yaml / scenes / layouts /
    # references / templates / workflows / yysls）到隔离 runtime/config/system；不写回真实工作树，
    # 也不锁定旧版脚本或静态视觉资产。
    repo_root = Path(__file__).resolve().parents[4]
    repo_system = repo_root / "config" / "system"
    if repo_system.is_dir():
        import shutil

        shutil.copytree(
            repo_system,
            runtime / "config" / "system",
            dirs_exist_ok=True,
        )
    repo_local_wf = repo_root / "config" / "local" / "workflows"
    if repo_local_wf.is_dir():
        import shutil

        shutil.copytree(
            repo_local_wf,
            runtime / "config" / "local" / "workflows",
            dirs_exist_ok=True,
        )
    for name in (
        "LVJIANG_ROOT",
        "HOME",
        "USERPROFILE",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
        "TMPDIR",
        "TEMP",
        "TMP",
    ):
        os.environ[name] = str(runtime)
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    sys.dont_write_bytecode = True
    os.chdir(runtime)
    write_extra = (ocr_cache.resolve(),) if ocr_cache is not None else ()
    _guard(directory, fixture, write_additional=write_extra)
    ocr: Any = None
    device = recorder = None
    scenario = None
    execution_path: Path | None = None
    current_line = [0]
    report: dict[str, Any] = {
        "fixture": str(fixture),
        "status": "failed",
        "cached": 0,
        "tolerated_mismatch": 0,
        "recording_complete": False,
    }
    try:
        from loguru import logger

        from ...core.config.models import InputSimConfig
        from ...core.layout.models import Layout
        from ...core.ocr.engine import OCREngine
        from ...workflows.engine import WorkflowEngine
        from ...workflows.result_protocol import return_failure_message
        from .scenario import Scenario, SimulatedDevice, SimulationError

        logger.remove()
        logger.add(
            directory / "workflow.log", rotation="1 MB", retention=2, encoding="utf-8"
        )
        scenario = Scenario.load(fixture)
        execution_path = scenario.workflow
        libraries = []
        if "workflow_entry" in scenario.spec:
            # SUT = 当前工作树完整多文件 .wf 树（主脚本 + 全部 subcall / lib）
            library_root = runtime / "config" / "system" / "workflows"
            local_wf_root = runtime / "config" / "local" / "workflows"
            entry_rel = Path(scenario.spec["workflow_entry"])
            local_candidate = local_wf_root / entry_rel
            execution_path = (
                local_candidate if local_candidate.is_file() else (library_root / entry_rel)
            )
            if not execution_path.is_file():
                raise SimulationError("unsupported_workflow", str(entry_rel))
            if library_root.is_dir():
                libraries.extend(sorted(library_root.rglob("*.wf")))
            if local_wf_root.is_dir():
                libraries.extend(sorted(local_wf_root.rglob("*.wf")))
        elif "workflow_bundle" in scenario.spec:
            import shutil

            from .bundle import verify_bundle

            bundle_dir = fixture / scenario.spec["workflow_bundle"]
            bundle = verify_bundle(bundle_dir)
            library_root = runtime / "config" / "system" / "workflows"
            for name in bundle["files"]:
                target = library_root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(bundle_dir / "workflows" / name, target)
                libraries.append(target)
            execution_path = library_root / bundle["entry"]
        _preflight(
            execution_path,
            libraries,
            run_env=scenario.spec.get("run_env", ""),
            require_environment=True,
            allow_profile="profile_snapshot" in scenario.spec,
        )
        environment = scenario.spec.get("environment", {})
        rng_seed = int(environment.get("rng_seed", 0))
        random.seed(rng_seed)  # Per-process only; no shared random state between cases.
        with (directory / "events.jsonl").open("w", encoding="utf-8", newline="\n") as trace:
            device = SimulatedDevice(scenario, trace)
            ocr_opts = {"intra_op_num_threads": 1, "inter_op_num_threads": 1}
            if ocr_cache is not None:
                import hashlib

                from .ocr_cache import CachedOCREngine

                layout_sha = hashlib.sha256(
                    json.dumps(
                        scenario.spec.get("layout", {}), sort_keys=True, ensure_ascii=False
                    ).encode("utf-8")
                ).hexdigest()

                def _on_cache_hit() -> None:
                    assert device is not None
                    device.cached_ocr_hits += 1

                ocr = CachedOCREngine(
                    ocr_cache,
                    layout_sha256=layout_sha,
                    on_hit=_on_cache_hit,
                    rapidocr_options=ocr_opts,
                )
            else:
                ocr = OCREngine(rapidocr_options=ocr_opts)
            capture: Any = device
            input_ctrl: Any = device
            observer = None
            if record:
                from .recording import FullTaskRecorder

                recorder = FullTaskRecorder(
                    directory / "recording",
                    workflow=scenario.workflow,
                    provenance=scenario.spec["provenance"],
                )
                if "workflow_bundle" in scenario.spec:
                    import shutil

                    shutil.copytree(
                        fixture / scenario.spec["workflow_bundle"],
                        directory / "recording" / "workflow_bundle",
                    )
                recorder.account_artifacts(
                    sum(
                        path.stat().st_size
                        for path in (directory / "recording").rglob("*")
                        if path.is_file() and path.name != "manifest.json"
                    )
                )
                capture = recorder.wrap_capture(device)
                input_ctrl = recorder.wrap_input(device, capture)
                observer = recorder.observer("e1", capture=capture)
            profile_port = None
            if "profile_snapshot" in scenario.spec:
                from .profile_port import ReplayProfilePort

                profile_port = ReplayProfilePort.from_snapshot(
                    scenario.spec["profile_snapshot"]
                )
            engine = WorkflowEngine(
                capture=capture,
                input_ctrl=input_ctrl,
                capture_observer=observer,
                ocr=ocr,
                layout=Layout.from_dict("simulation", scenario.spec.get("layout", {})),
                input_sim=InputSimConfig(
                    click_random_offset=0,
                    before_click_wait=(0, 0),
                    after_click_wait=(0, 0),
                ),
                runtime_clock=device,
                run_env=scenario.spec.get("run_env", ""),
                unattended=True,
                stop_check=lambda: device.stopped,
                profile_port=profile_port,
                rng=random.Random(rng_seed),
            )
            engine._suppress_native_notify = True
            engine.users_dir = runtime / "config" / "session" / "users"
            from ...core.config import load_app_config, parse_delay_params

            base_delays = parse_delay_params(load_app_config().get("delay_params"))
            override_delays = environment.get("delay_params")
            if isinstance(override_delays, dict) and override_delays:
                base_delays.update(parse_delay_params(override_delays))
            engine._delay_params = base_delays
            engine.session = environment.get("session", {})
            if isinstance(engine.session, dict) and engine.session.get("username"):
                engine.run_username = str(engine.session["username"])

            assert device is not None
            sim_device = device

            class DeclaredFields(dict):
                def get(self, key, default=None):
                    if key not in self:
                        sim_device.fail(
                            "unsupported_environment",
                            "attribute field not declared; use explicit null for known absence",
                        )
                    return super().get(key, default)

            class DeclaredAttributes(dict):
                def __contains__(self, key):
                    if not super().__contains__(key):
                        sim_device.fail(
                            "unsupported_environment", "attribute user not declared"
                        )
                    return True

            engine.user_attributes_snapshot = DeclaredAttributes(
                {
                    key: DeclaredFields(value)
                    for key, value in environment.get("attributes", {}).items()
                }
            )
            engine.unattended = environment.get("unattended", True)

            def _on_statement(line: int, _variables: Any) -> None:
                current_line[0] = line
                sim_device.event("statement", line=line)

            engine.statement_hook = _on_statement

            ui_responses = list(
                scenario.spec.get("ui_script", {}).get("responses", [])
            )

            def _sim_ui_callback(kind: str, **kwargs: Any) -> Any:
                msg = str(kwargs.get("message") or kwargs.get("prompt") or "")
                if kind in {"notify", "app_event"}:
                    sim_device.event(
                        "ui_bypass",
                        ui_kind=kind,
                        line=current_line[0],
                        message=msg[:200],
                    )
                    return None
                for idx, entry in enumerate(ui_responses):
                    if entry["kind"] != kind:
                        continue
                    needle = entry.get("message_contains")
                    if needle is not None and needle not in msg:
                        continue
                    consumed = ui_responses.pop(idx)
                    sim_device.event(
                        "ui_response",
                        ui_kind=kind,
                        line=current_line[0],
                        message=msg[:200],
                    )
                    return consumed["value"]
                if kind == "pause" and engine.unattended:
                    sim_device.event(
                        "unattended_pause",
                        line=current_line[0],
                        message=msg[:200],
                    )
                    sim_device.fail(
                        "unattended_pause",
                        f"kind=pause line={current_line[0]} message={msg}",
                    )
                sim_device.fail(
                    "unsupported_interaction",
                    f"unattended={engine.unattended} kind={kind} line={current_line[0]} message={msg}",
                )

            engine._ui_callback = _sim_ui_callback
            output = engine.execute(
                execution_path, initial_variables=scenario.spec.get("params", {})
            )
            device.assert_finished()
            failure = return_failure_message(engine.return_value)
            if failure:
                raise SimulationError("business_failure", failure)
            if (
                "expected_return" in scenario.spec
                and engine.return_value != scenario.spec["expected_return"]
            ):
                raise SimulationError("unexpected_return", str(engine.return_value))
            # Do not dump arbitrary plugin state/variables into the report.
            report.update(
                status="passed",
                final_state=device.state,
                virtual_seconds=device.time,
                events=device.events,
                return_value=engine.return_value,
                output_keys=list(output)[:32],
                provenance=scenario.spec["provenance"],
                visited_states=sorted(device.visited_states),
                visited_edges=sorted(device.visited_edges),
                declared_edges=len(scenario.spec["edges"]),
                cached=device.cached_ocr_hits,
                tolerated_mismatch=device.tolerated_mismatches,
                coverage_scope="declared_fixture_only",
            )
    except Exception as exc:
        code = getattr(exc, "code", "runtime_error")
        if device is not None and device.failure is not None:
            code = device.failure.code
        report.update(
            status="unsupported" if str(code).startswith("unsupported") else "failed",
            code=code,
            error=str(exc)[:2048],
        )
        if device is not None:
            report.update(
                final_state=device.state,
                virtual_seconds=device.time,
                events=device.events,
                cached=device.cached_ocr_hits,
                tolerated_mismatch=device.tolerated_mismatches,
            )
            if device.last_mismatch is not None and scenario is not None:
                try:
                    from .diff_overlay import render_mismatch_diff
                    from .scenario import confined

                    entry = scenario.spec["states"][device.state]
                    diff_path = render_mismatch_diff(
                        confined(scenario.root, entry["frame"]),
                        directory / "mismatch_diff.png",
                        case_name=fixture.name,
                        state_id=device.state,
                        workflow_name=(
                            execution_path.name
                            if execution_path is not None
                            else scenario.workflow.name
                        ),
                        line=current_line[0],
                        mismatch=device.last_mismatch,
                    )
                    if diff_path is not None:
                        report["mismatch_diff"] = diff_path.name
                except Exception:
                    pass
    finally:
        if recorder is not None:
            recorder.task_status = (
                "completed" if report["status"] == "passed" else "failed"
            )
            recorder.event("task_result", status=report["status"])
            recorder.close()
            report["recording_complete"] = not bool(recorder.status["reason"])
        if ocr is not None:
            ocr.close()
    temporary = directory / "result.json.part"
    temporary.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    os.replace(temporary, directory / "result.json")
    return 0 if report["status"] == "passed" else 1


def run_cases(
    fixtures: list[Path],
    output: Path,
    *,
    jobs: int = 2,
    timeout: float = 30,
    record: bool = False,
    ocr_cache: Path | None = None,
) -> list[dict]:
    """Each case is a fresh interpreter and root; a watchdog kills hung cases."""
    if (
        type(jobs) is not int
        or not 1 <= jobs <= 32
        or not math.isfinite(timeout)
        or timeout <= 0
    ):
        raise ValueError("jobs must be 1..32 and timeout must be positive")
    if not fixtures:
        raise ValueError(
            "at least one explicit fixture is required; empty selection is not a pass"
        )
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    resolved_cache = ocr_cache.resolve() if ocr_cache is not None else None
    if resolved_cache is not None:
        resolved_cache.mkdir(parents=True, exist_ok=True)

    def run(item: tuple[int, Path]) -> dict:
        index, fixture = item
        fixture = fixture.resolve()
        directory = output / f"case-{index:04d}-{uuid.uuid4().hex[:8]}"
        directory.mkdir()
        # Never inherit model keys, account tokens, or other unrelated credentials.
        env = {
            k: os.environ[k]
            for k in ("PATH", "SYSTEMROOT", "WINDIR", "LANG")
            if k in os.environ
        }
        env.update(
            PYTHONIOENCODING="utf-8",
            PYTHONDONTWRITEBYTECODE="1",
            QT_QPA_PLATFORM="offscreen",
            PYTHONPATH=str(Path(__file__).resolve().parents[3]),
        )
        with (directory / "worker.log").open("wb") as log:
            try:
                process = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-m",
                        "lvjiang.runtime.simulation",
                        "_worker",
                        str(fixture),
                        str(directory),
                        *(["--record"] if record else []),
                        *(
                            ["--ocr-cache", str(resolved_cache)]
                            if resolved_cache is not None
                            else []
                        ),
                    ],
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    env=env,
                    timeout=timeout,
                    check=False,
                )
                path = directory / "result.json"
                report = (
                    json.loads(path.read_text(encoding="utf-8"))
                    if path.exists()
                    else {
                        "status": "failed",
                        "code": "worker_exit_without_result",
                        "exit_code": process.returncode,
                    }
                )
                if process.returncode and report.get("status") == "passed":
                    report = {"status": "failed", "code": "worker_exit_mismatch"}
            except subprocess.TimeoutExpired:
                report = {"status": "timeout", "code": "wall_timeout"}
                (directory / "result.json").write_text(
                    json.dumps(report) + "\n", encoding="utf-8", newline="\n"
                )
        return {**report, "case_directory": str(directory)}

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        results = list(pool.map(run, enumerate(fixtures)))
    report_path = output / f"run-{uuid.uuid4().hex[:8]}.json"
    report_path.write_text(
        json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="动作驱动的离线WF模拟器；未知分支不是通过"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    run.add_argument("fixtures", type=Path, nargs="+")
    run.add_argument("--output", type=Path, required=True)
    run.add_argument("--jobs", type=int, default=2)
    run.add_argument("--timeout", type=float, default=30)
    run.add_argument(
        "--record",
        action="store_true",
        help="显式全任务采集；保留原fixture的synthetic/recorded来源",
    )
    run.add_argument(
        "--ocr-cache",
        type=Path,
        default=None,
        help="本地加速档 OCR 缓存目录（CI 全量回归请勿开启或传 --no-ocr-cache）",
    )
    run.add_argument(
        "--no-ocr-cache",
        action="store_true",
        help="强制关闭 OCR 缓存，执行真推理（CI 门禁默认）",
    )
    worker = commands.add_parser("_worker", help=argparse.SUPPRESS)
    worker.add_argument("fixture", type=Path)
    worker.add_argument("directory", type=Path)
    worker.add_argument("--record", action="store_true")
    worker.add_argument("--ocr-cache", type=Path, default=None)
    demo = commands.add_parser("demo")
    demo.add_argument("directory", type=Path)
    compile_cmd = commands.add_parser("compile")
    compile_cmd.add_argument("recording", type=Path)
    compile_cmd.add_argument(
        "destination",
        type=Path,
        nargs="?",
        default=None,
        help="输出目录；省略时在录制目录原地生成 scenario.json",
    )
    compile_cmd.add_argument("--workflow", type=Path, default=None)
    compile_cmd.add_argument("--terminal", action="append")
    compile_cmd.add_argument("--annotations", type=Path)
    compile_cmd.add_argument(
        "--auto",
        action="store_true",
        help="基于录制 events.jsonl 自动编译顺序状态链与动作校验边（无需手写 annotations）",
    )
    compile_cmd.add_argument(
        "--box-pad",
        type=int,
        default=0,
        help="自动编译时在录制落点坐标四周扩展的像素容差（默认 0 严格精确）",
    )
    compile_cmd.add_argument(
        "--context",
        type=Path,
        help="Reviewed fixture JSON: layout/params/environment/run_env, never real credentials",
    )
    annotate = commands.add_parser("annotation-template")
    annotate.add_argument("recording", type=Path)
    annotate.add_argument("destination", type=Path)
    pack = commands.add_parser("package")
    pack.add_argument("workflow", type=Path)
    pack.add_argument("destination", type=Path)
    pack.add_argument("--root", type=Path, action="append", required=True)
    catalog = commands.add_parser("catalog")
    catalog.add_argument("--workflows-root", type=Path, required=True)
    catalog.add_argument("--fixtures-root", type=Path, required=True)
    catalog.add_argument("--output", type=Path, required=True)
    discovered = commands.add_parser("run-discovered")
    discovered.add_argument("catalog", type=Path)
    discovered.add_argument("--output", type=Path, required=True)
    discovered.add_argument("--jobs", type=int, default=2)
    discovered.add_argument("--timeout", type=float, default=30)
    args = parser.parse_args(argv)
    if args.command in {"package", "compile", "annotation-template", "catalog"}:
        import tempfile

        # Resolve explicit arguments before changing working directory; no credentials/config discovery.
        reads = []
        for name, value in vars(args).copy().items():
            if isinstance(value, Path):
                resolved = value.resolve()
                setattr(args, name, resolved)
                reads.append(resolved if resolved.is_dir() else resolved.parent)
            elif name == "root" and value:
                args.root = [path.resolve() for path in value]
                reads.extend(args.root)
        output = getattr(args, "output", None) or getattr(args, "destination", None) or args.recording
        output.parent.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="lvjiang-wf-tool-")
        runtime = Path(temporary.name).resolve()
        for name in (
            "LVJIANG_ROOT",
            "HOME",
            "USERPROFILE",
            "XDG_CACHE_HOME",
            "XDG_CONFIG_HOME",
            "TMPDIR",
            "TEMP",
            "TMP",
        ):
            os.environ[name] = str(runtime)
        sys.dont_write_bytecode = True
        # Keep the TemporaryDirectory alive for this CLI invocation; audit prevents root-outside writes.
        _guard(
            runtime, runtime, read_additional=tuple(reads), write_additional=(output,)
        )
        os.chdir(runtime)
    if args.command == "_worker":
        return _worker(
            args.fixture.resolve(),
            args.directory.resolve(),
            record=args.record,
            ocr_cache=args.ocr_cache.resolve() if args.ocr_cache else None,
        )
        from .demo import make_demo

        make_demo(args.directory)
        return 0
    if args.command == "catalog":
        from .catalog import discover

        data = discover(args.workflows_root, args.fixtures_root)
        args.output.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
        )
        return 0
    if args.command == "run-discovered":
        from .catalog import run_discovered

        report = run_discovered(
            args.catalog, args.output, jobs=args.jobs, timeout=args.timeout
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["all_required_passed"] else 1
    if args.command == "package":
        from .bundle import bundle_workflow

        bundle_workflow(args.workflow, args.destination, roots=args.root)
        return 0
    if args.command == "annotation-template":
        from .recording import annotation_template

        annotation_template(args.recording, args.destination)
        return 0
    if args.command == "compile":
        from .recording import compile_tape

        compile_tape(
            args.recording,
            args.destination,
            workflow=args.workflow,
            terminal=args.terminal,
            annotations=args.annotations,
            fixture_context=args.context,
            auto_chain=args.auto,
            box_pad=args.box_pad,
        )
        return 0
    results = run_cases(
        args.fixtures,
        args.output,
        jobs=args.jobs,
        timeout=args.timeout,
        record=args.record,
        ocr_cache=None if args.no_ocr_cache else args.ocr_cache,
    )
    print(json.dumps(results, ensure_ascii=False, indent=2))
    succeeded = all(r["status"] == "passed" for r in results)
    if args.record:
        succeeded = succeeded and all(
            r.get("recording_complete") is True for r in results
        )
    return 0 if succeeded else 1
