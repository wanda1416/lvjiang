"""冲突裁决、页面结构多版本上传/下载与同步报告（只构造对话框，不进入模态循环）。"""
from __future__ import annotations

from PyQt6.QtWidgets import QLabel, QPushButton

from lvjiang.core.profile import schema
from lvjiang.core.sync import definition_sync
from lvjiang.core.sync.layout_sync import RemoteLayout
from lvjiang.ui.profile.definition_conflicts_dialog import (
    build_definition_conflicts_dialog,
)
from lvjiang.ui.profile.layout_transfer import (
    build_layout_upload_dialog,
    build_layout_version_dialog,
)
from lvjiang.ui.users.account_dialog import _CombinedReport


def test_conflict_dialog_shows_both_values_and_records_the_choice(qtbot):
    yaml_path = schema._PROFILE_PATH
    yaml_path.parent.mkdir(parents=True, exist_ok=True)
    yaml_path.write_text("quota: []\n", encoding="utf-8")
    definition_sync._write_json(definition_sync._conflicts_path(yaml_path), {
        "remote_version": 2,
        "remote_sha": "abc",
        "conflicts": [{
            "id": "quota:a:label",
            "kind": "field",
            "section": "quota",
            "key": "a",
            "field": "label",
            "local": "本机名",
            "remote": "云端名",
        }],
        "resolutions": {},
    })

    dialog = build_definition_conflicts_dialog(None)
    assert dialog is not None
    qtbot.addWidget(dialog)
    text = " ".join(label.text() for label in dialog.findChildren(QLabel))
    assert "本机名" in text and "云端名" in text
    _conflict_id, combo = dialog.conflict_combos[0]
    assert combo.itemData(0) == "local"
    assert combo.itemData(1) == "remote"
    combo.setCurrentIndex(1)
    confirm = next(
        button for button in dialog.findChildren(QPushButton) if button.text() == "记下裁决")
    confirm.click()

    assert definition_sync.load_definition_resolutions(yaml_path) == {"quota:a:label": "remote"}


def test_layout_version_dialog_lists_saved_versions(qtbot):
    dialog = build_layout_version_dialog(None, [
        RemoteLayout(sha256="aaaaaaaa", version=3, name="书房", origin_name="甲"),
        RemoteLayout(sha256="bbbbbbbb", version=2, origin_name="乙"),
    ], "2 个分组 / 5 列")
    qtbot.addWidget(dialog)
    combo = dialog.version_combo
    assert combo.count() == 2
    assert combo.itemData(0) == 3
    assert "版本 3（书房）" in combo.itemText(0)


def test_layout_upload_dialog_switches_between_update_and_create(qtbot):
    dialog = build_layout_upload_dialog(None, [
        RemoteLayout(sha256="aaaaaaaa", version=2, name="笔记本", origin_name="甲"),
    ], "1 个分组 / 3 列")
    qtbot.addWidget(dialog)
    assert dialog.update_radio.isChecked()
    assert dialog.name_input.text() == "笔记本"

    dialog.create_radio.setChecked(True)
    assert dialog.name_input.text() == ""
    dialog.name_input.setText("客厅大屏")
    confirm = dialog.confirm_button
    assert confirm is not None
    confirm.click()
    assert dialog.chosen_mode == "create"
    assert dialog.chosen_name == "客厅大屏"


def test_layout_upload_dialog_prefers_newest_local_version(qtbot, monkeypatch):
    from lvjiang.ui.profile import layout_transfer

    monkeypatch.setattr("lvjiang.core.sync.layout_sync.stable_instance_id", lambda: "pc-local")
    versions = [
        RemoteLayout(sha256="1" * 8, version=3, name="新版", origin_instance_id="pc-local"),
        RemoteLayout(sha256="2" * 8, version=2, name="旧版", origin_instance_id="pc-local"),
    ]
    dialog = build_layout_upload_dialog(None, versions, "1 个分组 / 1 列")
    qtbot.addWidget(dialog)
    assert dialog.version_combo.currentIndex() == 0
    assert dialog.version_combo.currentData() == 3

    versions_other_first = [
        RemoteLayout(sha256="0" * 8, version=4, name="他机", origin_instance_id="pc-other"),
        RemoteLayout(sha256="1" * 8, version=3, name="新版", origin_instance_id="pc-local"),
        RemoteLayout(sha256="2" * 8, version=2, name="旧版", origin_instance_id="pc-local"),
    ]
    dialog2 = build_layout_upload_dialog(None, versions_other_first, "1 个分组 / 1 列")
    qtbot.addWidget(dialog2)
    assert dialog2.version_combo.currentIndex() == 1
    assert dialog2.version_combo.currentData() == 3
    _ = layout_transfer


def test_upload_overwrite_prompt_fetches_payload_for_summary(monkeypatch, tmp_path):
    import base64
    import gzip
    import json

    from PyQt6.QtWidgets import QDialog, QMessageBox

    from lvjiang.core.profile import layout
    from lvjiang.core.sync import layout_sync
    from lvjiang.ui.profile import layout_transfer

    local_path = tmp_path / "profile.json"
    layout.save(layout.ProfileLayout(overview=layout.OverviewLayout(
        group_order=["本机"],
        groups={"本机": layout.GroupLayout(columns=["a"])},
    )), path=local_path)
    monkeypatch.setattr(layout, "layout_path", lambda: local_path)
    monkeypatch.setattr(layout_transfer, "is_android", lambda: False)
    monkeypatch.setattr(layout_transfer, "access_token", lambda: "tok")

    remote_meta = RemoteLayout(
        sha256="other-sha", version=2, name="他机版",
        origin_instance_id="pc-other", origin_name="他机",
    )
    remote_payload = json.dumps({
        "version": 1,
        "overview": {"group_order": ["远端甲", "远端乙"], "groups": {
            "远端甲": {"columns": ["x", "y"]},
            "远端乙": {"columns": ["z"]},
        }},
    }, ensure_ascii=False).encode("utf-8")
    detailed = RemoteLayout(
        sha256="other-sha", version=2, name="他机版",
        origin_instance_id="pc-other", origin_name="他机",
        payload_base64=base64.b64encode(gzip.compress(remote_payload)).decode("ascii"),
        zipped=True,
    )

    monkeypatch.setattr(layout_sync, "fetch_version_catalog", lambda tok: [remote_meta])
    monkeypatch.setattr(layout_sync, "fetch_version", lambda tok, ver: detailed if ver == 2 else None)

    class _FakeDialog:
        chosen_mode = "update"
        chosen_version = 2
        chosen_name = "他机版"

        def exec(self):
            return QDialog.DialogCode.Accepted

    monkeypatch.setattr(layout_transfer, "build_layout_upload_dialog", lambda *a, **kw: _FakeDialog())
    asked: list[str] = []

    def fake_warning(parent, title, text, *args, **kwargs):
        asked.append(text)
        return QMessageBox.StandardButton.No

    monkeypatch.setattr(QMessageBox, "warning", fake_warning)
    assert layout_transfer.upload_page_structure(None) is False
    assert len(asked) == 1
    assert "2 个分组 / 3 列" in asked[0]
    assert "无法解析" not in asked[0]


def test_combined_report_counts_the_definition_channel():
    documents = type("Report", (), {"pushed": 0, "pulled": 0, "errors": []})()
    profile = type("Report", (), {"pushed": 1, "pulled": 0, "errors": []})()
    definition = type("Report", (), {"pushed": 2, "pulled": 0, "errors": ["需要裁决"]})()
    report = _CombinedReport(documents, profile, definition=definition)
    _name, pushed, pulled, failed = report.rows()[0]
    assert (pushed, pulled, failed) == (2, 0, 1)
    assert report.distinct_errors() == ["需要裁决"]
