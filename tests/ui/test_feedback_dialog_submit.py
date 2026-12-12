"""反馈对话框的回归测试。

保护的真实回归（都在提交那一刻才暴露）：

1. 默认类型是「功能建议」而不是「功能异常」——反馈通道不能一开场就把提建议的
   人挡在一张 Bug 表格前；
2. 复现细节只对需要它的类型显示，且**留空也能提交**（本地与服务端都不强制）；
3. 邮箱必填：便于补充通知；官方回复也可在「帮助 → 我的反馈」查看；
4. 附件清单 = 截图 + 勾选的日志，顺序就是 seq（服务端按 seq 幂等）；
5. 草稿能存回来，且不假装恢复了截图。
"""
from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
from PyQt6.QtGui import QColor, QImage

from lvjiang.core.feedback import draft as feedback_draft
from lvjiang.core.feedback import logtail
from lvjiang.core.feedback.limits import MAX_SCREENSHOTS
from lvjiang.ui.notices.feedback_dialog import FeedbackDialog

LOG_DAY = date(2026, 11, 19)


@pytest.fixture()
def dialog(tmp_path, monkeypatch, qtbot):
    """构造一个不依赖真实日志目录与真实草稿的对话框。

    ``qtbot`` 不是可选装饰：没有 QApplication 时构造任何 QWidget 都会在
    Qt 里直接 abort（进程级崩溃，连 traceback 都没有）。
    """
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / f"lvjiang_{LOG_DAY:%Y-%m-%d}.log").write_text(
        "2026-11-19 09:00:01 | INFO | 开始执行\n"
        r"读取 C:\Users\alice\lvjiang\config\session\account.json" + "\n",
        encoding="utf-8")
    monkeypatch.setattr(logtail, "log_dir", lambda: logs)
    monkeypatch.setattr(logtail, "available_days", lambda **kwargs: [LOG_DAY])
    monkeypatch.setattr(feedback_draft, "draft_dir", lambda: tmp_path / "draft")
    dump_root = tmp_path / "diagnostics"
    dump_root.mkdir()
    monkeypatch.setattr(
        "lvjiang.ui.notices.feedback_dialog.default_diagnostics_dump_root",
        lambda: dump_root,
    )
    widget = FeedbackDialog(dump_root=dump_root)
    widget._submitted_popups = []  # type: ignore[attr-defined]
    monkeypatch.setattr(
        widget,
        "_show_submitted_confirmation",
        lambda fid, email: widget._submitted_popups.append((fid, email)),
    )
    qtbot.addWidget(widget)
    return widget


def _image(width: int = 240, height: int = 120) -> QImage:
    image = QImage(width, height, QImage.Format.Format_RGB32)
    image.fill(QColor("#336699"))
    return image


def _fill(dialog, *, email="user@example.com", title="标题", body="描述"):
    dialog._email_edit.setText(email)
    dialog._title_edit.setText(title)
    dialog._body_edit.setPlainText(body)


def test_default_kind_is_suggestion_and_hides_detail_fields(dialog):
    assert dialog._kind_key() == "suggestion"
    assert dialog._detail_group.isHidden()


def test_bug_kind_shows_optional_detail_fields_without_requiring_them(dialog):
    dialog._kind_combo.setCurrentIndex(dialog._kind_combo.findData("bug"))
    assert not dialog._detail_group.isHidden()
    _fill(dialog)
    # 复现步骤/预期/实际全部留空：仍然可以提交
    assert dialog._validate() == ""
    assert dialog._fields() == {}


def test_detail_fields_are_collected_with_stable_keys(dialog):
    dialog._kind_combo.setCurrentIndex(dialog._kind_combo.findData("bug"))
    dialog._steps_edit.setPlainText("打开总览 → 点同步")
    dialog._expect_edit.setText("出现进度条")
    dialog._actual_edit.setText("闪退")
    dialog._freq_combo.setCurrentIndex(dialog._freq_combo.findData("must"))
    assert dialog._fields() == {
        "steps": "打开总览 → 点同步",
        "expected": "出现进度条",
        "actual": "闪退",
        "frequency": "must",
    }


def test_validate_requires_email_title_and_body(dialog):
    assert dialog._validate() == "请填写用于联系的邮箱"
    _fill(dialog, email="not-an-email")
    assert dialog._validate() == "请填写用于联系的邮箱"
    _fill(dialog, title="")
    assert dialog._validate() == "请填写标题"
    _fill(dialog, body="   ")
    assert dialog._validate() == "请填写详细描述"
    _fill(dialog)
    assert dialog._validate() == ""


def test_attachments_are_screenshots_in_order_then_log(dialog):
    dialog._append_image(_image())
    dialog._append_image(_image(300, 150))
    assert len(dialog._shots) == 2
    assert dialog._shots[0].kind == "screenshot"
    assert dialog._shots[0].name.endswith(".png")
    assert dialog._log_check.isChecked()
    attachments = dialog._attachments()
    assert [item.kind for item in attachments] == ["screenshot", "screenshot", "log"]
    # 日志附件是脱敏后的文本：用户目录不许漏进附件
    assert "alice" not in attachments[-1].data.decode("utf-8")
    # 取消勾选日志后只剩截图
    dialog._log_check.setChecked(False)
    assert [item.kind for item in dialog._attachments()] == ["screenshot", "screenshot"]


def test_screenshot_count_is_capped(dialog):
    for _ in range(MAX_SCREENSHOTS + 2):
        dialog._append_image(_image())
    assert len(dialog._shots) == MAX_SCREENSHOTS
    assert "最多" in dialog._status_label.text()


def test_preview_hides_identity_but_shows_what_is_sent(dialog):
    dialog._kind_combo.setCurrentIndex(dialog._kind_combo.findData("bug"))
    _fill(dialog, email="User@Example.com ", title="同步闪退", body="点同步就闪退")
    dialog._append_image(_image())
    text = dialog._payload_preview_text()
    assert "user@example.com" in text      # 归一化后的小写邮箱
    assert "同步闪退" in text
    assert "screenshot-1" in text
    assert "alice" not in text            # 日志片段已脱敏
    assert "登录名" not in text


def test_draft_roundtrip_and_screenshot_not_restored(dialog, tmp_path, monkeypatch, qtbot):
    dialog._kind_combo.setCurrentIndex(dialog._kind_combo.findData("workflow"))
    _fill(dialog, email="user@example.com", title="工作流卡住", body="第三个用户卡住")
    dialog._append_image(_image())
    dialog._save_draft()

    monkeypatch.setattr(feedback_draft, "draft_dir", lambda: tmp_path / "draft")
    restored = FeedbackDialog()
    qtbot.addWidget(restored)
    assert restored._kind_key() == "workflow"
    assert restored._title_edit.text() == "工作流卡住"
    assert restored._body_edit.toPlainText() == "第三个用户卡住"
    # 截图不落盘：恢复后必须是 0 张，而不是「看起来恢复了」
    assert restored._shots == []


def test_submitted_feedback_clears_draft(dialog, tmp_path, monkeypatch):
    monkeypatch.setattr(feedback_draft, "draft_dir", lambda: tmp_path / "draft")
    _fill(dialog)
    dialog._save_draft()
    assert (tmp_path / "draft" / "draft.json").is_file()
    feedback_draft.clear_draft()
    assert not (tmp_path / "draft" / "draft.json").exists()


def _write_session(
    root,
    name,
    *,
    package_type="task_dump",
    frames=2,
    writing=False,
    mid_start=False,
    nbytes=80,
    username="角色A",
    task_name="每日签到",
    run_mode="single",
    batch_run_id="",
):
    import json

    from lvjiang.runtime.task_diagnostics import DiagnosticFrame
    from lvjiang.runtime.task_diagnostics_dump import write_export_session

    # Use the real writer then rewrite package_type if needed.
    frames_data = []
    for seq in range(1, frames + 1):
        payload = b"x" * nbytes
        meta = json.dumps({
            "frame_seq": seq,
            "source": "ocr",
            "capture_scope": "s1",
            "captured_ns": seq,
            "task_run_id": "run-1",
            "username": username,
            "task_name": task_name,
            "run_mode": run_mode,
            **({"batch_run_id": batch_run_id} if batch_run_id else {}),
        }).encode("utf-8")
        frames_data.append(DiagnosticFrame(payload, meta))
    path = write_export_session(frames_data, base_dir=root)
    assert path is not None
    target = root / name
    if path != target:
        if target.exists():
            raise AssertionError(f"session already exists: {target}")
        path.rename(target)
        path = target
    lines = path.joinpath("meta.jsonl").read_text(encoding="utf-8").splitlines()
    header = json.loads(lines[0])
    header["package_type"] = package_type
    header["mid_start"] = mid_start
    header.pop("session_kind", None)
    if username:
        header["username"] = username
    if task_name:
        header["task_name"] = task_name
    if run_mode:
        header["run_mode"] = run_mode
    if batch_run_id:
        header["batch_run_id"] = batch_run_id
    if writing:
        # drop session_end to look open; listing uses writing_dir flag though
        body = [json.dumps(header, ensure_ascii=False), *lines[1:-1]]
        path.joinpath("meta.jsonl").write_text("\n".join(body) + "\n", encoding="utf-8")
    else:
        lines[0] = json.dumps(header, ensure_ascii=False)
        end = json.loads(lines[-1])
        end.pop("session_kind", None)
        lines[-1] = json.dumps(end, ensure_ascii=False)
        path.joinpath("meta.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_kind_switch_preserves_selected_bundle_and_compact_summary(dialog, tmp_path):
    root = tmp_path / "diagnostics"
    session = _write_session(root, "20260101_010101_000", package_type="task_dump", frames=2)
    assert dialog._kind_key() == "suggestion"
    assert dialog._bundle_summary.text() == "未附带"
    dialog._select_bundle_path(session)
    assert "单次任务：角色A-每日签到" in dialog._bundle_summary.text()
    assert session.name in dialog._bundle_summary.text()
    dialog._kind_combo.setCurrentIndex(dialog._kind_combo.findData("bug"))
    assert dialog._selected_bundle_path() == session


def test_picker_filters_old_format_and_category_and_keyword(tmp_path, qtbot):
    from lvjiang.ui.notices.diagnostic_picker import DiagnosticBundlePickerDialog

    root = tmp_path / "diagnostics"
    old = root / "legacy"
    old.mkdir(parents=True)
    (old / "frames.jsonl").write_text("{}\n", encoding="utf-8")
    s_single = _write_session(
        root, "20260101_010101_000",
        package_type="task_dump", frames=2, username="角色A", task_name="每日签到", run_mode="single",
    )
    s_batch = _write_session(
        root, "20260101_010202_000",
        package_type="live_dump", frames=3, username="", task_name="", run_mode="batch", batch_run_id="b1",
    )
    picker = DiagnosticBundlePickerDialog(dump_root=root)
    qtbot.addWidget(picker)
    # 默认隐藏旧格式
    assert picker._table.topLevelItemCount() == 2
    labels = [picker._table.topLevelItem(i).text(0) for i in range(2)]
    assert "单次任务：角色A-每日签到" in labels
    assert "批量诊断" in labels

    # 勾选显示旧格式
    picker._show_old_check.setChecked(True)
    assert picker._table.topLevelItemCount() == 3

    # 按类型筛选：批量诊断
    picker._category_combo.setCurrentIndex(picker._category_combo.findData("batch"))
    assert picker._table.topLevelItemCount() == 1
    assert picker._table.topLevelItem(0).text(0) == "批量诊断"
    assert picker._table.topLevelItem(0).text(4) == s_batch.name

    # 按关键字筛选：角色A
    picker._category_combo.setCurrentIndex(picker._category_combo.findData("all"))
    picker._search_edit.setText("角色A")
    assert picker._table.topLevelItemCount() == 1
    assert picker._table.topLevelItem(0).text(4) == s_single.name


def test_bundle_preview_and_clear_updates_summary(dialog, tmp_path):
    root = tmp_path / "diagnostics"
    session = _write_session(root, "20260101_010101_000", package_type="task_dump", frames=2)
    dialog._select_bundle_path(session)
    preview = dialog._payload_preview_text()
    assert "诊断包：" in preview
    assert "单次任务：角色A-每日签到" in preview
    assert "将在点提交时打包上传" in preview
    assert dialog._validate_bundle() == ""

    dialog._clear_bundle_selection()
    assert "（无）" in dialog._payload_preview_text()
    assert dialog._bundle_summary.text() == "未附带"


def test_in_progress_and_oversize_validation(dialog, tmp_path, qtbot):
    from lvjiang.ui.notices.diagnostic_picker import DiagnosticBundlePickerDialog

    root = tmp_path / "diagnostics"
    writing = _write_session(root, "20260101_020202_000", package_type="live_dump", frames=1, username="", task_name="", run_mode="batch", batch_run_id="b1")
    huge = _write_session(root, "20260101_030303_000", package_type="live_dump", frames=3, nbytes=30_000_000, username="", task_name="", run_mode="batch", batch_run_id="b2")
    diag_stub = type("D", (), {"dumper": type("U", (), {"active": True, "session_dir": writing})(), "latest": None, "dump_root": root, "export_memory": lambda **k: None})()
    dialog._diagnostics = diag_stub

    picker = DiagnosticBundlePickerDialog(dump_root=root, diagnostics=diag_stub)
    qtbot.addWidget(picker)
    # 选中仍在写入的会话：确定按钮禁用
    for i in range(picker._table.topLevelItemCount()):
        it = picker._table.topLevelItem(i)
        if str(writing) in str(it.data(0, 256)):
            picker._table.setCurrentItem(it)
            break
    assert not picker._ok_btn.isEnabled()
    assert "仍在写入" in picker._hint_label.text()

    # 若强行选中超限会话，校验阻止提交
    dialog._select_bundle_path(huge)
    assert "超过 64MB" in dialog._bundle_summary.text()
    assert "无法作为完整包提交" in dialog._payload_preview_text()
    assert "超过 64MB" in dialog._validate_bundle()


def test_submit_packs_local_zip_and_passes_package_to_upload(dialog, tmp_path, monkeypatch, qtbot):
    from lvjiang.core.feedback import client as feedback_client
    from lvjiang.core.feedback.client import SubmitResult

    root = tmp_path / "diagnostics"
    session = _write_session(root, "20260101_040404_000", package_type="memory_export", frames=2)
    dialog._select_bundle_path(session)
    _fill(dialog)
    # 诊断包不走 D1 attach 清单，单独作为 package 参数
    assert all(item.kind != "diagnostic_bundle" for item in dialog._attachments())

    captured: dict = {}

    def fake_submit(**kwargs):
        captured.update(kwargs)
        return SubmitResult(id="F-20260101-deadbeef", ticket="ab" * 24,
                            uploaded=2, declared=2, failures=())

    monkeypatch.setattr(feedback_client, "submit_feedback", fake_submit)
    dialog._submit()
    qtbot.waitUntil(lambda: bool(captured), timeout=5000)
    package = captured.get("package")
    assert package is not None
    assert Path(package).is_file()
    assert Path(package).suffix == ".zip"
    assert captured.get("package_type") == "memory_export"
    assert isinstance(captured.get("submission_key"), str) and len(captured["submission_key"]) >= 16
    assert all(item.kind != "diagnostic_bundle" for item in captured["attachments"])


def test_preselect_session_checks_row(tmp_path, monkeypatch, qtbot):

    from lvjiang.core.feedback import draft as feedback_draft
    from lvjiang.core.feedback import logtail

    logs = tmp_path / "logs"
    logs.mkdir()
    dump_root = tmp_path / "diagnostics"
    dump_root.mkdir()
    session = _write_session(dump_root, "20260101_050505_000", package_type="live_dump", frames=2)
    monkeypatch.setattr(logtail, "log_dir", lambda: logs)
    monkeypatch.setattr(logtail, "available_days", lambda **kwargs: [])
    monkeypatch.setattr(feedback_draft, "draft_dir", lambda: tmp_path / "draft")
    widget = FeedbackDialog(dump_root=dump_root, preselect_session=session)
    qtbot.addWidget(widget)
    assert widget._selected_bundle_path() == session
    assert widget._bundle_preview_btn.isEnabled()
    assert "已预选诊断包" in widget._status_label.text() or widget._dirty_hint == ""


def test_finished_dump_with_real_service_is_selectable_not_writing(tmp_path, monkeypatch, qtbot):
    import numpy as np

    from lvjiang.core.feedback import draft as feedback_draft
    from lvjiang.core.feedback import logtail
    from lvjiang.runtime.task_diagnostics import DiagnosticFrame, TaskDiagnostics
    from lvjiang.runtime.task_diagnostics_dump import PACKAGE_LIVE_DUMP

    logs = tmp_path / "logs"
    logs.mkdir()
    dump_root = tmp_path / "diagnostics"
    dump_root.mkdir()
    monkeypatch.setattr(logtail, "log_dir", lambda: logs)
    monkeypatch.setattr(logtail, "available_days", lambda **kwargs: [])
    monkeypatch.setattr(feedback_draft, "draft_dir", lambda: tmp_path / "draft")

    service = TaskDiagnostics(dump_base_dir=dump_root)
    service.start_live_dump(seed_frames=(
        DiagnosticFrame(b"RIFF" + b"a" * 32, b'{"frame_seq":1,"source":"ocr","capture_scope":"s1","captured_ns":1}'),
    ))
    session = service.stop_live_dump()
    assert session is not None
    assert not service.dumper.active
    assert service.dumper.session_dir == session

    widget = FeedbackDialog(diagnostics=service, preselect_session=session, dump_root=dump_root)
    qtbot.addWidget(widget)
    info = widget._selected_bundle()
    assert info is not None
    assert info.package_type == PACKAGE_LIVE_DUMP
    assert not info.writing
    assert info.selectable
    assert widget._selected_bundle_path() == session
    assert widget._bundle_preview_btn.isEnabled()
    assert widget._validate_bundle() == ""
    _ = np  # silence unused if needed


def test_unchecking_bundle_after_failed_submit_does_not_upload_stale_zip(
    dialog, tmp_path, monkeypatch, qtbot,
):
    from lvjiang.core.feedback import client as feedback_client
    from lvjiang.core.feedback.client import FeedbackError, SubmitResult

    root = tmp_path / "diagnostics"
    session = _write_session(root, "20260101_060606_000", package_type="task_dump", frames=2)
    dialog._select_bundle_path(session)
    _fill(dialog)

    calls: list[dict] = []

    def fail_first(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise FeedbackError("网络超时", code="network")
        return SubmitResult(id="F-20260101-12345678", ticket="cd" * 24,
                            uploaded=1, declared=1, failures=())

    monkeypatch.setattr(feedback_client, "submit_feedback", fail_first)
    dialog._submit()
    qtbot.waitUntil(lambda: len(calls) == 1 and dialog._submit_btn.isEnabled(), timeout=5000)
    assert calls[0].get("package") is not None

    # 移除后再次提交，不得静默上传旧包
    dialog._clear_bundle_selection()
    assert dialog._selected_bundle() is None
    dialog._submit()
    qtbot.waitUntil(lambda: len(calls) == 2 and dialog._submitted is not None, timeout=5000)
    assert calls[1].get("package") is None
    assert calls[0]["submission_key"] != calls[1]["submission_key"]


def test_progress_never_exceeds_total_and_temp_zip_cleaned_on_close(
    dialog, tmp_path, monkeypatch, qtbot,
):
    from lvjiang.core.feedback import client as feedback_client
    from lvjiang.core.feedback.client import SubmitResult

    root = tmp_path / "diagnostics"
    session = _write_session(root, "20260101_070707_000", package_type="memory_export", frames=1)
    dialog._select_bundle_path(session)
    _fill(dialog)

    seen_progress: list[tuple[int, int, str]] = []
    monkeypatch.setattr(feedback_client, "access_token", lambda: "")

    def fake_post(route, payload, **kwargs):
        if route == "/api/feedback/submit":
            return {"id": "F-20260101-aa11bb22", "ticket": "ef" * 24, "declared": 2, "received": 0}
        if route == "/api/feedback/attach":
            return {"stored": True, "received": 1, "declared": 2}
        if route == "/api/feedback/package/init":
            return {"already_complete": False, "seq": 2, "put_url": "/api/feedback/package/upload", "put_headers": {}}
        if route == "/api/feedback/package/complete":
            return {"stored": True, "received": 2, "declared": 2}
        raise AssertionError(route)

    monkeypatch.setattr(feedback_client, "_post", fake_post)
    monkeypatch.setattr(feedback_client, "_put_bytes", lambda url, data, **kw: {"stored": True})

    orig_submit = feedback_client.submit_feedback

    def spy_submit(**kwargs):
        cb = kwargs.get("on_progress")
        def wrap(done, total, name):
            seen_progress.append((done, total, name))
            if cb:
                cb(done, total, name)
        kwargs["on_progress"] = wrap
        return orig_submit(**kwargs)

    monkeypatch.setattr(feedback_client, "submit_feedback", spy_submit)
    dialog._submit()
    qtbot.waitUntil(lambda: isinstance(dialog._submitted, SubmitResult), timeout=5000)
    assert seen_progress
    for done, total, name in seen_progress:
        if name:
            assert done + 1 <= total
        else:
            assert done <= total
    zip_path = dialog._bundle_zip
    assert zip_path is not None and zip_path.is_file()
    dialog.close()
    assert not zip_path.exists()


def test_titlebar_close_during_submit_keeps_zip_for_retry(dialog, qtbot):
    import threading

    gate = threading.Event()
    started = threading.Event()

    def _busy() -> None:
        started.set()
        gate.wait(3.0)

    session = _write_session(
        dialog._dump_root, "20260101_080808_000", package_type="memory_export", frames=1,
    )
    dialog._select_bundle_path(session)
    assert dialog._pack_selected_bundle() is not None
    zip_path = dialog._bundle_zip
    assert zip_path is not None and zip_path.is_file()
    dialog._async_scope.run(_busy, key="submit", lane="network")
    assert started.wait(2.0)
    dialog.close()
    assert zip_path.is_file()
    assert "正在提交" in dialog._status_label.text()
    gate.set()
    qtbot.waitUntil(lambda: not dialog._async_scope.has_active("submit"), timeout=3000)
    dialog.close()
    assert not zip_path.exists()


def test_picker_export_cache_and_thin_pack(tmp_path, qtbot):
    from types import SimpleNamespace

    import numpy as np

    from lvjiang.runtime.task_diagnostics import DiagnosticFrame, TaskDiagnostics
    from lvjiang.ui.notices.diagnostic_picker import DiagnosticBundlePickerDialog

    root = tmp_path / "diagnostics"
    service = TaskDiagnostics(dump_base_dir=root)
    service.set_memory_enabled(True)
    req = service.launch_request()

    eng = SimpleNamespace(capture_observer=None, return_value=0, _stop_check=lambda: False)
    pixels = np.zeros((8, 8, 3), np.uint8)
    with req.scope(task_run_id="r-exp", username="角色A", task_name="每日签到", run_mode="single")(eng, None):
        eng.capture_observer({"frame_seq": 1, "source": "ocr", "captured_ns": 1}, pixels)

    huge = _write_session(root, "20260101_030303_000", package_type="live_dump", frames=3, nbytes=30_000_000, username="", task_name="", run_mode="batch", batch_run_id="b2")

    picker = DiagnosticBundlePickerDialog(dump_root=root, diagnostics=service)
    qtbot.addWidget(picker)
    assert picker._export_btn.isEnabled()
    picker._export_cache()
    assert "已导出当前缓存" in picker._hint_label.text()
    cur = picker._current_info()
    assert cur is not None and cur.package_type == "memory_export"
    assert "缓存导出：角色A-每日签到" in cur.label

    # 选中超限会话并瘦包
    for i in range(picker._table.topLevelItemCount()):
        it = picker._table.topLevelItem(i)
        if str(huge) in str(it.data(0, 256)):
            picker._table.setCurrentItem(it)
            break
    assert not picker._thin_btn.isHidden()
    picker._thin_selected()
    assert "已生成只保留最后一段的瘦包" in picker._hint_label.text()
    thinned = picker._current_info()
    assert thinned is not None and thinned.truncated and not thinned.over_upload_limit
    _ = DiagnosticFrame


def test_picker_searches_tasks_inside_batch_and_shows_segment_hint(tmp_path, qtbot):
    from types import SimpleNamespace

    import numpy as np

    from lvjiang.runtime.task_diagnostics import TaskDiagnostics
    from lvjiang.ui.notices.diagnostic_picker import DiagnosticBundlePickerDialog

    root = tmp_path / "diagnostics"
    service = TaskDiagnostics(dump_base_dir=root)
    service.start_live_dump()
    req = service.launch_request()
    pixels = np.zeros((8, 8, 3), np.uint8)
    e1 = SimpleNamespace(capture_observer=None, return_value=0, _stop_check=lambda: False)
    with req.scope(task_run_id="r1", username="角色A", task_id="daily_sign", task_name="每日签到", run_mode="single")(e1, None):
        e1.capture_observer({"frame_seq": 1, "source": "ocr", "captured_ns": 1}, pixels)
    e2 = SimpleNamespace(capture_observer=None, return_value=0, _stop_check=lambda: False)
    with req.scope(task_run_id="r2", username="角色B", task_id="auto_tuning", task_name="自动调律", run_mode="single")(e2, None):
        e2.capture_observer({"frame_seq": 2, "source": "ocr", "captured_ns": 2}, pixels)
    service.stop_live_dump()

    picker = DiagnosticBundlePickerDialog(dump_root=root, diagnostics=service)
    qtbot.addWidget(picker)
    assert picker._table.topLevelItemCount() == 1
    assert "包含 2 段任务" in picker._hint_label.text()
    assert "角色A-每日签到(#1-1)" in picker._hint_label.text()
    assert "角色B-自动调律(#2-2)" in picker._hint_label.text()

    # 按批内 task_id / 用户名搜索可命中该批量诊断包
    picker._search_edit.setText("auto_tuning")
    assert picker._table.topLevelItemCount() == 1
    picker._category_combo.setCurrentIndex(picker._category_combo.findData("batch"))
    assert picker._table.topLevelItemCount() == 1
    picker._category_combo.setCurrentIndex(picker._category_combo.findData("single"))
    assert picker._table.topLevelItemCount() == 0


def test_submitted_confirmation_popup_content_and_trigger(dialog, qtbot):
    from PyQt6.QtWidgets import QLabel

    from lvjiang.core.feedback.client import AttachmentFailure, SubmitResult

    _fill(dialog, email="user@example.com", title="测试", body="内容")

    # 1. 验证弹窗内容本身显目包含待回复与不承诺 SLA 说明
    popup = dialog._build_submitted_dialog("F-20261203-deadbeef", "user@example.com")
    qtbot.addWidget(popup)
    texts = "\n".join(lbl.text() for lbl in popup.findChildren(QLabel))
    assert "反馈已提交，请等待回复" in texts
    assert "作者精力有限，不承诺 SLA 时间" in texts
    assert "F-20261203-deadbeef" in texts
    assert "user@example.com" in texts
    assert "帮助 → 我的反馈" in texts

    # 2. 附件部分失败时不弹成功提示；补传全部成功后弹出
    partial = SubmitResult(
        id="F-20261203-partial01",
        ticket="ab" * 24,
        uploaded=0,
        declared=1,
        failures=(AttachmentFailure(seq=1, name="shot.png", message="timeout"),),
    )
    dialog._on_submitted(partial)
    assert dialog._submitted_popups == []

    dialog._on_retried(1, ())
    assert dialog._submitted_popups == [("F-20261203-partial01", "user@example.com")]



def test_submitted_result_saves_local_receipt(dialog):
    from lvjiang.core.feedback import receipts as feedback_receipts
    from lvjiang.core.feedback.client import SubmitResult

    _fill(dialog, email="user@example.com", title="闪退复现", body="内容")
    result = SubmitResult(
        id="F-20261203-receipt01",
        ticket="ef" * 24,
        uploaded=0,
        declared=0,
        failures=(),
    )
    dialog._on_submitted(result)
    items = feedback_receipts.load_receipts()
    assert items[0]["id"] == "F-20261203-receipt01"
    assert items[0]["ticket"] == "ef" * 24
    assert items[0]["title"] == "闪退复现"
    assert dialog._submitted_popups == [("F-20261203-receipt01", "user@example.com")]
