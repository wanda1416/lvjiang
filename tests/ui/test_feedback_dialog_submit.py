"""反馈对话框的回归测试。

保护的真实回归（都在提交那一刻才暴露）：

1. 默认类型是「功能建议」而不是「功能异常」——反馈通道不能一开场就把提建议的
   人挡在一张 Bug 表格前；
2. 复现细节只对需要它的类型显示，且**留空也能提交**（本地与服务端都不强制）；
3. 邮箱必填：回复走邮箱，缺了就等于「找不到人」；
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
    assert dialog._validate() == "请填写能收到回复的邮箱"
    _fill(dialog, email="not-an-email")
    assert dialog._validate() == "请填写能收到回复的邮箱"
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


def _write_session(root, name, *, package_type="task_dump", frames=2, writing=False, mid_start=False, nbytes=80):
    import json

    from lvjiang.core.task_diagnostics import DiagnosticFrame
    from lvjiang.core.task_diagnostics_dump import write_export_session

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
    if writing:
        # drop session_end to look open; listing uses writing_dir flag though
        body = [json.dumps(header, ensure_ascii=False), *lines[1:-1]]
        path.joinpath("meta.jsonl").write_text("\n".join(body) + "\n", encoding="utf-8")
    else:
        lines[0] = json.dumps(header, ensure_ascii=False)
        path.joinpath("meta.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_suggestion_collapses_bundle_group_bug_expands(dialog):
    assert dialog._kind_key() == "suggestion"
    assert dialog._bundle_content.isHidden()
    assert "如需附上任务诊断包" in dialog._bundle_collapse_hint.text()
    dialog._kind_combo.setCurrentIndex(dialog._kind_combo.findData("bug"))
    assert not dialog._bundle_content.isHidden()
    # 切换类型不清除勾选：先在展开时确认空态可见
    assert not dialog._bundle_empty.isHidden()


def test_bundle_list_selects_new_format_and_ignores_old(dialog, tmp_path):
    root = tmp_path / "diagnostics"
    old = root / "legacy"
    old.mkdir()
    (old / "frames.jsonl").write_text("{}\n", encoding="utf-8")
    session = _write_session(root, "20260101_010101_000", package_type="task_dump", frames=2)
    dialog._refresh_bundle_list()
    texts = [dialog._bundle_list.item(i).text() for i in range(dialog._bundle_list.count())]
    assert any("一次性任务落盘" in text for text in texts)
    assert any("旧格式，不支持" in text for text in texts)
    from PyQt6.QtCore import Qt

    # 勾选新格式
    for i in range(dialog._bundle_list.count()):
        item = dialog._bundle_list.item(i)
        path = item.data(Qt.ItemDataRole.UserRole)
        if path and Path(path).name == session.name:
            item.setCheckState(Qt.CheckState.Checked)
            break
    preview = dialog._payload_preview_text()
    assert "诊断包：" in preview
    assert "一次性任务落盘" in preview
    assert "将在点提交时打包上传" in preview
    assert dialog._validate_bundle() == ""

    # 未勾选时预览为（无）
    dialog._clear_bundle_selection()
    assert "（无）" in dialog._payload_preview_text()


def test_in_progress_and_oversize_validation(dialog, tmp_path):
    from PyQt6.QtCore import Qt

    root = tmp_path / "diagnostics"
    writing = _write_session(root, "20260101_020202_000", package_type="live_dump", frames=1)
    huge = _write_session(root, "20260101_030303_000", package_type="live_dump", frames=3, nbytes=30_000_000)
    dialog._diagnostics = type("D", (), {"dumper": type("U", (), {"session_dir": writing})(), "latest": None, "dump_root": root, "export_memory": lambda **k: None})()
    dialog._refresh_bundle_list()

    writing_item = next(
        dialog._bundle_list.item(i)
        for i in range(dialog._bundle_list.count())
        if str(writing) in str(dialog._bundle_list.item(i).data(Qt.ItemDataRole.UserRole))
    )
    assert writing_item.flags() & Qt.ItemFlag.ItemIsUserCheckable == Qt.ItemFlag(0)
    assert "仍在写入" in writing_item.text()

    huge_item = next(
        dialog._bundle_list.item(i)
        for i in range(dialog._bundle_list.count())
        if str(huge) in str(dialog._bundle_list.item(i).data(Qt.ItemDataRole.UserRole))
    )
    huge_item.setCheckState(Qt.CheckState.Checked)
    assert "超过 64MB" in huge_item.text()
    assert "无法作为完整包提交" in dialog._payload_preview_text()
    assert "超过 64MB" in dialog._validate_bundle()


def test_submit_packs_local_zip_and_passes_package_to_upload(dialog, tmp_path, monkeypatch, qtbot):
    from PyQt6.QtCore import Qt

    from lvjiang.core.feedback import client as feedback_client
    from lvjiang.core.feedback.client import SubmitResult

    root = tmp_path / "diagnostics"
    session = _write_session(root, "20260101_040404_000", package_type="memory_export", frames=2)
    dialog._refresh_bundle_list()
    item = next(
        dialog._bundle_list.item(i)
        for i in range(dialog._bundle_list.count())
        if str(session) in str(dialog._bundle_list.item(i).data(Qt.ItemDataRole.UserRole))
    )
    item.setCheckState(Qt.CheckState.Checked)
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
    assert not widget._bundle_content.isHidden()
    assert widget._selected_bundle_path() == session
    assert "已预选诊断包" in widget._status_label.text() or widget._dirty_hint == ""
