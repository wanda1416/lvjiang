"""新格式落盘：meta.jsonl、第一帧才建目录、配额、互斥与打包。"""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from lvjiang.runtime import task_diagnostics as diag
from lvjiang.runtime.task_diagnostics_bundle import (
    list_diagnostic_sessions,
    pack_diagnostic_session,
    write_thin_session,
    zip_has_new_format,
)
from lvjiang.runtime.task_diagnostics_dump import (
    PACKAGE_LIVE_DUMP,
    PACKAGE_MEMORY_EXPORT,
    PACKAGE_TASK_DUMP,
    DiagnosticFrameDumper,
    iter_meta_records,
    write_export_session,
)


def _frame(seq: int, *, scope="scope", source="ocr", payload: bytes | None = None):
    webp = payload if payload is not None else b"RIFF" + bytes([seq & 0xFF]) * 64
    meta = json.dumps(
        {
            "frame_seq": seq,
            "source": source,
            "capture_scope": scope,
            "captured_ns": seq * 1_000_000,
            "task_run_id": "run-1",
        }
    ).encode("utf-8")
    return diag.DiagnosticFrame(webp, meta)


def _wait_written(dumper, count: int, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while dumper.written_count < count and time.monotonic() < deadline:
        time.sleep(0.02)
    assert dumper.written_count >= count


def _records(session: Path) -> list[dict]:
    return iter_meta_records(session)


def test_empty_start_stop_leaves_no_folder(tmp_path):
    root = tmp_path / "diagnostics"
    dumper = DiagnosticFrameDumper(base_dir=root)
    dumper.start(package_type=PACKAGE_LIVE_DUMP)
    assert dumper.session_dir is None
    assert dumper.stop() is None
    assert not root.exists() or list(root.iterdir()) == []


def test_writes_meta_jsonl_not_frames_jsonl(tmp_path):
    root = tmp_path / "diagnostics"
    dumper = DiagnosticFrameDumper(base_dir=root)
    dumper.start(package_type=PACKAGE_LIVE_DUMP, session_meta={"task_run_id": "run-1"})
    assert dumper.enqueue_frame(_frame(1))
    _wait_written(dumper, 1)
    session = dumper.stop()
    assert session is not None and session.is_dir()
    assert (session / "meta.jsonl").is_file()
    assert not (session / "frames.jsonl").exists()
    records = _records(session)
    assert records[0]["record"] == "session"
    assert records[0]["package_type"] == PACKAGE_LIVE_DUMP
    assert records[1]["record"] == "frame"
    assert records[1]["frame_seq"] == 1
    assert records[-1]["record"] == "session_end"
    assert records[-1]["frame_count"] == 1
    assert records[-1]["truncated"] is False
    webps = list(session.glob("*.webp"))
    assert len(webps) == 1


def test_quota_stops_and_marks_truncated(tmp_path):
    root = tmp_path / "diagnostics"
    dumper = DiagnosticFrameDumper(base_dir=root)
    payload = b"x" * 80
    dumper.start(package_type=PACKAGE_TASK_DUMP, quota_bytes=150)
    assert dumper.enqueue_frame(_frame(1, payload=payload))
    assert dumper.enqueue_frame(_frame(2, payload=payload))
    assert dumper.enqueue_frame(_frame(3, payload=payload))
    _wait_written(dumper, 1)
    deadline = time.monotonic() + 3.0
    while not dumper.truncated and time.monotonic() < deadline:
        time.sleep(0.02)
    session = dumper.stop()
    assert dumper.truncated
    assert session is not None
    ending = _records(session)[-1]
    assert ending["record"] == "session_end"
    assert ending["truncated"] is True
    assert ending["frame_count"] == 1


def test_empty_memory_export_creates_nothing(tmp_path):
    assert write_export_session([], base_dir=tmp_path / "diagnostics") is None
    assert not (tmp_path / "diagnostics").exists() or list((tmp_path / "diagnostics").iterdir()) == []


def test_memory_export_marks_package_type(tmp_path):
    root = tmp_path / "diagnostics"
    path = write_export_session([_frame(1), _frame(2)], base_dir=root, session_meta={"evicted": 3})
    assert path is not None
    header = _records(path)[0]
    assert header["package_type"] == PACKAGE_MEMORY_EXPORT
    assert header["evicted"] == 3
    assert header["record"] == "session"


def test_service_export_empty_ring_is_noop(tmp_path):
    service = diag.TaskDiagnostics(dump_base_dir=tmp_path / "diagnostics")
    assert service.export_memory() is None
    root = tmp_path / "diagnostics"
    assert not root.exists() or list(root.iterdir()) == []


def test_freeze_requires_any_control(tmp_path):
    service = diag.TaskDiagnostics(dump_base_dir=tmp_path / "diagnostics")
    assert service.freeze() is None
    service.set_memory_enabled(True)
    assert service.freeze() is not None
    service.set_memory_enabled(False)
    assert service.freeze() is None
    service.set_task_dump_armed(True)
    assert service.freeze() is not None
    service.set_task_dump_armed(False)
    assert service.freeze() is None
    service.start_live_dump()
    assert service.freeze() is not None
    service.stop_live_dump()
    assert service.freeze() is None


def _run_scope(service, task_id, frames=1, image=None):
    engine = SimpleNamespace(
        capture_observer=None, return_value=0, _stop_check=lambda: False
    )
    request = service.freeze()
    assert request is not None
    pixels = image if image is not None else np.zeros((8, 8, 3), np.uint8)
    with request.scope(task_run_id=task_id)(engine, None):
        history = service.latest
        for seq in range(1, frames + 1):
            history.observe(
                {"frame_seq": seq, "source": "ocr_scene", "captured_ns": seq},
                pixels,
            )
    return service.latest


def test_memory_only_does_not_auto_dump(tmp_path):
    service = diag.TaskDiagnostics(dump_base_dir=tmp_path / "diagnostics")
    service.set_memory_enabled(True)
    service.set_limits(max_frames=4, max_bytes=10_000_000)
    history = _run_scope(service, "mem-only", frames=6)
    assert history.snapshot()["frames"] == 4
    assert service.export_memory() is not None
    sessions = list_diagnostic_sessions(tmp_path / "diagnostics", include_old=False)
    assert len(sessions) == 1
    assert sessions[0].package_type == PACKAGE_MEMORY_EXPORT
    assert sessions[0].frame_count == 4


def test_task_dump_auto_closes_after_one_scope(tmp_path):
    root = tmp_path / "diagnostics"
    service = diag.TaskDiagnostics(dump_base_dir=root)
    service.set_task_dump_armed(True)
    _run_scope(service, "task-a", frames=2)
    deadline = time.monotonic() + 3.0
    while service.dumper.active and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not service.task_dump_armed
    assert not service.dumper.active
    sessions = list_diagnostic_sessions(root, include_old=False)
    assert len(sessions) == 1
    assert sessions[0].package_type == PACKAGE_TASK_DUMP
    first = sessions[0].path
    service.set_task_dump_armed(False)  # already off
    # 再跑一场且不再打开开关，不应新增目录
    service.set_memory_enabled(True)
    _run_scope(service, "task-b", frames=2)
    sessions = list_diagnostic_sessions(root, include_old=False)
    assert [item.path for item in sessions] == [first]


def test_live_dump_survives_task_end(tmp_path):
    root = tmp_path / "diagnostics"
    service = diag.TaskDiagnostics(dump_base_dir=root)
    service.start_live_dump()
    _run_scope(service, "live-a", frames=1)
    assert service.dumper.active
    _run_scope(service, "live-b", frames=1)
    assert service.dumper.active
    _wait_written(service.dumper, 2)
    path = service.stop_live_dump()
    assert path is not None
    records = [item for item in _records(path) if item["record"] == "frame"]
    assert [item["frame_seq"] for item in records] == [1, 1]
    assert _records(path)[0]["package_type"] == PACKAGE_LIVE_DUMP


def test_live_dump_blocks_second_directory(tmp_path):
    root = tmp_path / "diagnostics"
    service = diag.TaskDiagnostics(dump_base_dir=root)
    service.start_live_dump()
    assert service.set_task_dump_armed(True) is False
    assert not service.task_dump_armed
    service.set_memory_enabled(True)
    _run_scope(service, "one", frames=1)
    _wait_written(service.dumper, 1)
    path = service.dumper.session_dir
    service.stop_live_dump()
    sessions = list_diagnostic_sessions(root, include_old=False)
    assert len(sessions) == 1
    assert sessions[0].path == path


def test_promote_task_dump_to_live_keeps_same_directory(tmp_path):
    root = tmp_path / "diagnostics"
    service = diag.TaskDiagnostics(dump_base_dir=root)
    service.set_task_dump_armed(True)
    engine = SimpleNamespace(
        capture_observer=None, return_value=0, _stop_check=lambda: False
    )
    request = service.freeze()
    with request.scope(task_run_id="promote")(engine, None):
        history = service.latest
        history.observe(
            {"frame_seq": 1, "source": "ocr_scene", "captured_ns": 1},
            np.zeros((8, 8, 3), np.uint8),
        )
        _wait_written(service.dumper, 1)
        original = service.dumper.session_dir
        assert service.dump_mode == PACKAGE_TASK_DUMP
        service.start_live_dump()
        assert service.dump_mode == PACKAGE_LIVE_DUMP
        assert service.dumper.session_dir == original
        assert not service.task_dump_armed
        history.observe(
            {"frame_seq": 2, "source": "ocr_scene", "captured_ns": 2},
            np.zeros((8, 8, 3), np.uint8),
        )
        _wait_written(service.dumper, 2)
    # 提升后不再随任务结束关闭
    assert service.dumper.active
    path = service.stop_live_dump()
    assert path == original
    assert _records(path)[0]["package_type"] == PACKAGE_LIVE_DUMP
    assert [item["frame_seq"] for item in _records(path) if item["record"] == "frame"] == [1, 2]


def test_mid_start_task_dump_marks_header_and_seeds_ring(tmp_path):
    root = tmp_path / "diagnostics"
    service = diag.TaskDiagnostics(dump_base_dir=root)
    service.set_memory_enabled(True)
    engine = SimpleNamespace(
        capture_observer=None, return_value=0, _stop_check=lambda: False
    )
    request = service.freeze()
    with request.scope(task_run_id="mid")(engine, None):
        history = service.latest
        history.observe(
            {"frame_seq": 1, "source": "ocr_scene", "captured_ns": 1},
            np.zeros((8, 8, 3), np.uint8),
        )
        deadline = time.monotonic() + 3.0
        while len(history.frames()) < 1 and time.monotonic() < deadline:
            time.sleep(0.02)
        service.set_task_dump_armed(True)
        _wait_written(service.dumper, 1)
        assert service.dumper.mid_start
        history.observe(
            {"frame_seq": 2, "source": "ocr_scene", "captured_ns": 2},
            np.zeros((8, 8, 3), np.uint8),
        )
        _wait_written(service.dumper, 2)
    path = service.last_session_dir
    assert path is not None
    header = _records(path)[0]
    assert header["mid_start"] is True
    assert "中途开启" in str(header.get("mid_start_note", ""))
    assert header["package_type"] == PACKAGE_TASK_DUMP


def test_dump_only_does_not_fill_memory_ring(tmp_path):
    root = tmp_path / "diagnostics"
    service = diag.TaskDiagnostics(dump_base_dir=root)
    service.set_task_dump_armed(True)
    history = _run_scope(service, "dump-only", frames=3)
    assert history.frames() == ()
    sessions = list_diagnostic_sessions(root, include_old=False)
    assert sessions[0].frame_count == 3


def test_list_marks_old_format_and_pack_rejects_it(tmp_path):
    root = tmp_path / "diagnostics"
    old = root / "old_session"
    old.mkdir(parents=True)
    (old / "frames.jsonl").write_text("{}\n", encoding="utf-8")
    (old / "0001_seq0001_ocr.webp").write_bytes(b"RIFF")
    sessions = list_diagnostic_sessions(root, include_old=True)
    assert len(sessions) == 1
    assert sessions[0].old_format
    assert not sessions[0].selectable
    try:
        pack_diagnostic_session(old, tmp_path / "old.zip")
        raise AssertionError("old format must not pack")
    except ValueError:
        pass


def test_pack_and_thin_session(tmp_path):
    root = tmp_path / "diagnostics"
    frames = [_frame(i, payload=b"x" * 40) for i in range(1, 5)]
    session = write_export_session(frames, base_dir=root)
    zip_path = pack_diagnostic_session(session, tmp_path / "full.zip")
    assert zip_has_new_format(zip_path)
    thin = write_thin_session(session, max_bytes=100)
    info = list_diagnostic_sessions(root, include_old=False)
    thin_info = next(item for item in info if item.path == thin)
    assert thin_info.truncated
    assert thin_info.nbytes <= 100
    assert thin_info.package_type == PACKAGE_MEMORY_EXPORT


def test_freeze_none_but_launch_request_is_standby():
    service = diag.TaskDiagnostics()
    assert service.freeze() is None
    request = service.launch_request()
    assert request.standby is True
    service.set_memory_enabled(True)
    active = service.launch_request()
    assert active.standby is False
    assert service.freeze() is not None


def test_standby_scope_does_not_collect_when_left_off(tmp_path):
    service = diag.TaskDiagnostics(dump_base_dir=tmp_path / "diagnostics")
    request = service.launch_request()
    seen = []

    def original(meta, image):
        seen.append(meta["frame_seq"])

    engine = SimpleNamespace(
        capture_observer=original, return_value=0, _stop_check=lambda: False,
    )
    pixels = np.zeros((8, 8, 3), np.uint8)
    with request.scope(task_run_id="left-off")(engine, None):
        assert service.active_scope() is None
        assert service.latest is None
        engine.capture_observer(
            {"frame_seq": 1, "source": "ocr_scene", "captured_ns": 1}, pixels,
        )
        assert service.active_scope() is None
    assert seen == [1]
    assert engine.capture_observer is original
    assert service.freeze() is None
    root = tmp_path / "diagnostics"
    assert not root.exists() or list(root.iterdir()) == []


def test_mid_start_task_dump_from_all_off_writes_current_task(tmp_path):
    root = tmp_path / "diagnostics"
    service = diag.TaskDiagnostics(dump_base_dir=root)
    request = service.launch_request()
    seen = []

    def original(meta, image):
        seen.append(meta["frame_seq"])

    engine = SimpleNamespace(
        capture_observer=original, return_value=0, _stop_check=lambda: False,
    )
    pixels = np.zeros((8, 8, 3), np.uint8)
    with request.scope(task_run_id="mid-off")(engine, None):
        engine.capture_observer(
            {"frame_seq": 1, "source": "ocr_scene", "captured_ns": 1}, pixels,
        )
        assert service.active_scope() is None
        assert service.set_task_dump_armed(True)
        assert service.active_scope() is not None
        engine.capture_observer(
            {"frame_seq": 2, "source": "ocr_scene", "captured_ns": 2}, pixels,
        )
        engine.capture_observer(
            {"frame_seq": 3, "source": "ocr_scene", "captured_ns": 3}, pixels,
        )
        _wait_written(service.dumper, 2)
    assert seen == [1, 2, 3]
    assert engine.capture_observer is original
    assert not service.task_dump_armed
    sessions = list_diagnostic_sessions(root, include_old=False)
    assert len(sessions) == 1
    assert sessions[0].package_type == PACKAGE_TASK_DUMP
    assert sessions[0].mid_start
    records = _records(sessions[0].path)
    assert [item["frame_seq"] for item in records if item.get("record") == "frame"] == [2, 3]


def test_live_dump_seeds_ring_only_while_memory_stays_on(tmp_path):
    root = tmp_path / "diagnostics"
    pixels = np.zeros((8, 8, 3), np.uint8)

    kept = diag.TaskDiagnostics(dump_base_dir=root / "on")
    kept.set_memory_enabled(True)
    request = kept.launch_request()
    engine = SimpleNamespace(
        capture_observer=None, return_value=0, _stop_check=lambda: False,
    )
    with request.scope(task_run_id="seed-on")(engine, None):
        engine.capture_observer(
            {"frame_seq": 1, "source": "ocr_scene", "captured_ns": 1}, pixels,
        )
        deadline = time.monotonic() + 3.0
        while not kept.latest.frames() and time.monotonic() < deadline:
            time.sleep(0.02)
        kept.start_live_dump()
        engine.capture_observer(
            {"frame_seq": 2, "source": "ocr_scene", "captured_ns": 2}, pixels,
        )
        _wait_written(kept.dumper, 2)
    kept_path = kept.stop_live_dump()
    assert kept_path is not None
    assert [item["frame_seq"] for item in _records(kept_path) if item.get("record") == "frame"] == [1, 2]

    dropped = diag.TaskDiagnostics(dump_base_dir=root / "off")
    dropped.set_memory_enabled(True)
    request = dropped.launch_request()
    engine = SimpleNamespace(
        capture_observer=None, return_value=0, _stop_check=lambda: False,
    )
    with request.scope(task_run_id="seed-off")(engine, None):
        engine.capture_observer(
            {"frame_seq": 1, "source": "ocr_scene", "captured_ns": 1}, pixels,
        )
        deadline = time.monotonic() + 3.0
        while not dropped.latest.frames() and time.monotonic() < deadline:
            time.sleep(0.02)
        dropped.set_memory_enabled(False)
        assert dropped.latest.frames()
        dropped.start_live_dump()
        engine.capture_observer(
            {"frame_seq": 2, "source": "ocr_scene", "captured_ns": 2}, pixels,
        )
        _wait_written(dropped.dumper, 1)
    dropped_path = dropped.stop_live_dump()
    assert dropped_path is not None
    assert [item["frame_seq"] for item in _records(dropped_path) if item.get("record") == "frame"] == [2]


def test_mid_start_live_dump_from_all_off(tmp_path):
    root = tmp_path / "diagnostics"
    service = diag.TaskDiagnostics(dump_base_dir=root)
    request = service.launch_request()
    engine = SimpleNamespace(
        capture_observer=None, return_value=0, _stop_check=lambda: False,
    )
    pixels = np.zeros((8, 8, 3), np.uint8)
    with request.scope(task_run_id="live-mid")(engine, None):
        service.start_live_dump()
        engine.capture_observer(
            {"frame_seq": 1, "source": "ocr_scene", "captured_ns": 1}, pixels,
        )
        _wait_written(service.dumper, 1)
        assert service.dumper.mid_start
        assert service.dumper.active
    assert service.dumper.active  # 完整落盘不随任务结束关闭
    path = service.stop_live_dump()
    assert path is not None
    assert _records(path)[0]["package_type"] == PACKAGE_LIVE_DUMP
    assert _records(path)[0]["mid_start"] is True


def test_max_upload_bytes_matches_limits_and_thin_keeps_contiguous_tail(tmp_path):
    from lvjiang.core.feedback.limits import MAX_DIAGNOSTIC_BUNDLE_BYTES
    from lvjiang.runtime.task_diagnostics_dump import MAX_UPLOAD_BYTES

    assert MAX_UPLOAD_BYTES == MAX_DIAGNOSTIC_BUNDLE_BYTES == 64_000_000

    root = tmp_path / "diagnostics"
    frames = [
        _frame(1, payload=b"a" * 20),
        _frame(2, payload=b"b" * 20),
        _frame(3, payload=b"c" * 80),
        _frame(4, payload=b"d" * 30),
    ]
    session = write_export_session(frames, base_dir=root)
    assert session is not None
    thin = write_thin_session(session, max_bytes=60)
    seqs = [r["frame_seq"] for r in _records(thin) if r.get("record") == "frame"]
    # 必须保持严格连续尾部，不能跳过 frame 3 去捡更早的 frame 1/2
    assert seqs == [4]


def test_batch_standby_dynamic_live_dump_and_task_dump_cleanup(tmp_path):
    root = tmp_path / "diagnostics"
    service = diag.TaskDiagnostics(dump_base_dir=root)
    request = service.launch_request()
    assert request.standby is True
    pixels = np.zeros((8, 8, 3), np.uint8)

    eng1 = SimpleNamespace(capture_observer=None, return_value=0, _stop_check=lambda: False)
    with request.scope(task_run_id="batch-1")(eng1, None):
        service.start_live_dump()
        eng1.capture_observer({"frame_seq": 1, "source": "ocr_scene", "captured_ns": 1}, pixels)
    eng2 = SimpleNamespace(capture_observer=None, return_value=0, _stop_check=lambda: False)
    with request.scope(task_run_id="batch-2")(eng2, None):
        assert eng2.capture_observer is not None
        eng2.capture_observer({"frame_seq": 2, "source": "ocr_scene", "captured_ns": 2}, pixels)
    _wait_written(service.dumper, 2)
    path = service.stop_live_dump()
    assert path is not None
    assert [r["frame_seq"] for r in _records(path) if r.get("record") == "frame"] == [1, 2]

    # 仅开一次性任务落盘跑批量：第 1 个脚本结束后第 2 个脚本不应再安装观察者
    service2 = diag.TaskDiagnostics(dump_base_dir=tmp_path / "diag2")
    service2.set_task_dump_armed(True)
    req2 = service2.launch_request()
    e1 = SimpleNamespace(capture_observer=None, return_value=0, _stop_check=lambda: False)
    with req2.scope(task_run_id="t1")(e1, None):
        e1.capture_observer({"frame_seq": 1, "source": "ocr_scene", "captured_ns": 1}, pixels)
    assert not service2.task_dump_armed
    e2 = SimpleNamespace(capture_observer=None, return_value=0, _stop_check=lambda: False)
    with req2.scope(task_run_id="t2")(e2, None):
        assert e2.capture_observer is None


def test_start_live_dump_when_armed_clears_task_dump_armed(tmp_path):
    service = diag.TaskDiagnostics(dump_base_dir=tmp_path / "diagnostics")
    assert service.set_task_dump_armed(True) is True
    assert service.task_dump_armed is True
    assert service.start_live_dump() is True
    assert service.task_dump_armed is False
    service.stop_live_dump()
    assert service.task_dump_armed is False


def test_single_task_and_batch_metadata_and_labels(tmp_path):
    import zipfile

    from lvjiang.runtime.task_diagnostics_bundle import (
        inspect_session,
        pack_diagnostic_session,
        write_thin_session,
    )
    from lvjiang.runtime.task_diagnostics_dump import (
        SESSION_KIND_BATCH,
        SESSION_KIND_MEMORY_EXPORT,
        SESSION_KIND_SINGLE,
    )

    root = tmp_path / "diagnostics"
    pixels = np.zeros((8, 8, 3), np.uint8)

    # 1. 单次任务：目录名保持纯时间戳，meta.jsonl 记录 session_kind=single 与 tasks 帧分段
    s1 = diag.TaskDiagnostics(dump_base_dir=root / "single")
    s1.set_task_dump_armed(True)
    req1 = s1.launch_request()
    e1 = SimpleNamespace(capture_observer=None, return_value=0, _stop_check=lambda: False)
    with req1.scope(
        task_run_id="run-single-1",
        username="角色A",
        task_id="daily_sign",
        task_name="每日签到",
        run_mode="single",
    )(e1, None):
        e1.capture_observer({"frame_seq": 1, "source": "ocr_scene", "captured_ns": 1}, pixels)
    _wait_written(s1.dumper, 1)
    p1 = s1.last_session_dir
    assert p1 is not None
    assert "角色A" not in p1.name and "每日签到" not in p1.name
    info1 = inspect_session(p1)
    assert info1 is not None
    assert info1.session_kind == SESSION_KIND_SINGLE
    assert info1.label == "单次任务：角色A-每日签到"
    assert not info1.is_batch
    recs1 = _records(p1)
    assert recs1[0]["session_kind"] == SESSION_KIND_SINGLE
    assert recs1[0]["tasks"] == [
        {
            "task_run_id": "run-single-1",
            "task_id": "daily_sign",
            "task_name": "每日签到",
            "username": "角色A",
            "run_mode": "single",
            "capture_scope": recs1[1]["capture_scope"],
            "start_index": 1,
            "end_index": 1,
            "frame_count": 1,
            "start_filename": recs1[1]["filename"],
            "end_filename": recs1[1]["filename"],
        }
    ]
    assert recs1[-1]["session_kind"] == SESSION_KIND_SINGLE
    assert recs1[-1]["tasks"] == recs1[0]["tasks"]

    # 2. 批量诊断：目录名保持纯时间戳，meta.jsonl 记录 session_kind=batch
    s2 = diag.TaskDiagnostics(dump_base_dir=root / "batch")
    s2.set_task_dump_armed(True)
    req2 = s2.launch_request()
    e2 = SimpleNamespace(capture_observer=None, return_value=0, _stop_check=lambda: False)
    with req2.scope(
        task_run_id="run-batch-1",
        batch_run_id="batch-99",
        username="角色A",
        task_id="daily_sign",
        task_name="每日签到",
        run_mode="batch",
    )(e2, None):
        e2.capture_observer({"frame_seq": 1, "source": "ocr_scene", "captured_ns": 1}, pixels)
    _wait_written(s2.dumper, 1)
    p2 = s2.last_session_dir
    assert p2 is not None and "批量诊断" not in p2.name
    info2 = inspect_session(p2)
    assert info2 is not None
    assert info2.session_kind == SESSION_KIND_BATCH
    assert info2.label == "批量诊断"
    assert info2.is_batch

    # 3. 持续落盘跨两个单次任务：记录 2 段任务的帧编号范围，并判定为 batch
    s3 = diag.TaskDiagnostics(dump_base_dir=root / "multi")
    s3.start_live_dump()
    req3 = s3.launch_request()
    ea = SimpleNamespace(capture_observer=None, return_value=0, _stop_check=lambda: False)
    with req3.scope(
        task_run_id="r1", username="角色A", task_id="daily_sign", task_name="每日签到", run_mode="single",
    )(ea, None):
        ea.capture_observer({"frame_seq": 1, "source": "ocr_scene", "captured_ns": 1}, pixels)
        ea.capture_observer({"frame_seq": 2, "source": "ocr_scene", "captured_ns": 2}, pixels)
    eb = SimpleNamespace(capture_observer=None, return_value=0, _stop_check=lambda: False)
    with req3.scope(
        task_run_id="r2", username="角色B", task_id="auto_tuning", task_name="自动调律", run_mode="single",
    )(eb, None):
        eb.capture_observer({"frame_seq": 3, "source": "ocr_scene", "captured_ns": 3}, pixels)
        eb.capture_observer({"frame_seq": 4, "source": "ocr_scene", "captured_ns": 4}, pixels)
    _wait_written(s3.dumper, 4)
    p3 = s3.stop_live_dump()
    assert p3 is not None
    info3 = inspect_session(p3)
    assert info3 is not None
    assert info3.session_kind == SESSION_KIND_BATCH
    assert info3.is_multi_task is True
    assert info3.label == "批量诊断"
    assert len(info3.tasks) == 2
    assert (info3.tasks[0]["task_id"], info3.tasks[0]["start_index"], info3.tasks[0]["end_index"]) == ("daily_sign", 1, 2)
    assert (info3.tasks[1]["task_id"], info3.tasks[1]["start_index"], info3.tasks[1]["end_index"]) == ("auto_tuning", 3, 4)

    # 打包与瘦包均重新计算重编号后的任务分段索引
    packed_zip = pack_diagnostic_session(p3, root / "packed.zip", thin=True, max_bytes=10_000_000)
    with zipfile.ZipFile(packed_zip, "r") as zf:
        packed_meta = [json.loads(line) for line in zf.read("meta.jsonl").decode("utf-8").splitlines() if line]
        index_txt = zf.read("index.txt").decode("utf-8")
    assert packed_meta[0]["session_kind"] == SESSION_KIND_BATCH
    assert packed_meta[0]["tasks"][0]["start_index"] == 1
    assert "session_kind: batch" in index_txt
    assert "task_id=daily_sign" in index_txt

    thin_dir = write_thin_session(p3, max_bytes=10_000_000)
    thin_info = inspect_session(thin_dir)
    assert thin_info is not None and thin_info.tasks[0]["start_index"] == 1

    # 4. 内存导出：session_kind=memory_export，label 为 缓存导出：角色A-每日签到（最近 2 帧）
    s4 = diag.TaskDiagnostics(dump_base_dir=root / "mem")
    s4.set_memory_enabled(True)
    req4 = s4.launch_request()
    em = SimpleNamespace(capture_observer=None, return_value=0, _stop_check=lambda: False)
    with req4.scope(
        task_run_id="r4", username="角色A", task_id="daily_sign", task_name="每日签到", run_mode="single",
    )(em, None):
        em.capture_observer({"frame_seq": 1, "source": "ocr_scene", "captured_ns": 1}, pixels)
        em.capture_observer({"frame_seq": 2, "source": "ocr_scene", "captured_ns": 2}, pixels)
    p4 = s4.export_memory()
    assert p4 is not None and "角色A" not in p4.name
    info4 = inspect_session(p4)
    assert info4 is not None
    assert info4.session_kind == SESSION_KIND_MEMORY_EXPORT
    assert info4.label == "缓存导出：角色A-每日签到（最近 2 帧）"
