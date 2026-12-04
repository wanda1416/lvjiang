"""冲突裁决、云端排版对话框与同步报告（只构造对话框，不进入模态循环）。"""
from __future__ import annotations

from PyQt6.QtWidgets import QLabel, QPushButton

from lvjiang.core.profile import schema
from lvjiang.core.sync import definition_sync
from lvjiang.core.sync.layout_sync import RemoteLayout
from lvjiang.ui.profile.definition_conflicts_dialog import (
    build_definition_conflicts_dialog,
)
from lvjiang.ui.profile.layout_transfer import (
    build_cloud_layout_dialog,
    build_legacy_layout_dialog,
)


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


def test_cloud_layout_dialog_lists_versions(qtbot):
    dialog = build_cloud_layout_dialog(None, [
        RemoteLayout(sha256="aaaaaaaa", version=3, name="书房", origin_name="甲"),
        RemoteLayout(sha256="bbbbbbbb", version=2, origin_name="乙"),
    ], "2 个分组 / 5 列")
    qtbot.addWidget(dialog)
    combo = dialog.version_combo
    assert combo.count() == 2
    assert combo.itemData(0) == 3
    assert "版本 3（书房）" in combo.itemText(0)
    assert dialog.update_radio.isChecked()
    assert not dialog.name_input.isEnabled()


def test_cloud_layout_dialog_name_only_when_creating(qtbot):
    dialog = build_cloud_layout_dialog(None, [
        RemoteLayout(sha256="aaaaaaaa", version=2, name="笔记本", origin_name="甲"),
    ], "1 个分组 / 3 列")
    qtbot.addWidget(dialog)
    assert dialog.update_radio.isChecked()
    assert not dialog.name_input.isEnabled()
    assert dialog.name_input.text() == ""

    dialog.create_radio.setChecked(True)
    assert dialog.name_input.isEnabled()
    assert dialog.name_input.text() == ""
    dialog.name_input.setText("客厅大屏")
    assert dialog.version_combo.isEnabled() is False

    dialog.download_radio.setChecked(True)
    assert not dialog.name_input.isEnabled()
    assert dialog.version_combo.isEnabled()

    dialog.create_radio.setChecked(True)
    dialog.name_input.setText("客厅大屏")
    confirm = dialog.confirm_button
    assert confirm is not None
    confirm.click()
    assert dialog.chosen_action == "create"
    assert dialog.chosen_name == "客厅大屏"


def test_cloud_layout_dialog_prefers_newest_local_version(qtbot, monkeypatch):
    monkeypatch.setattr("lvjiang.core.sync.layout_sync.stable_instance_id", lambda: "pc-local")
    versions = [
        RemoteLayout(sha256="1" * 8, version=3, name="新版", origin_instance_id="pc-local"),
        RemoteLayout(sha256="2" * 8, version=2, name="旧版", origin_instance_id="pc-local"),
    ]
    dialog = build_cloud_layout_dialog(None, versions, "1 个分组 / 1 列")
    qtbot.addWidget(dialog)
    assert dialog.version_combo.currentIndex() == 0
    assert dialog.version_combo.currentData() == 3

    versions_other_first = [
        RemoteLayout(sha256="0" * 8, version=4, name="他机", origin_instance_id="pc-other"),
        RemoteLayout(sha256="1" * 8, version=3, name="新版", origin_instance_id="pc-local"),
        RemoteLayout(sha256="2" * 8, version=2, name="旧版", origin_instance_id="pc-local"),
    ]
    dialog2 = build_cloud_layout_dialog(None, versions_other_first, "1 个分组 / 1 列")
    qtbot.addWidget(dialog2)
    assert dialog2.version_combo.currentIndex() == 1
    assert dialog2.version_combo.currentData() == 3


def test_cloud_layout_dialog_empty_catalog_create_only(qtbot):
    dialog = build_cloud_layout_dialog(None, [], "0 个分组 / 0 列")
    qtbot.addWidget(dialog)
    assert dialog.create_radio.isChecked()
    assert dialog.create_radio.isEnabled()
    assert not dialog.download_radio.isEnabled()
    assert not dialog.update_radio.isEnabled()
    assert not dialog.version_combo.isEnabled()
    assert dialog.name_input.isEnabled()


def test_cloud_layout_dialog_android_download_only(qtbot):
    dialog = build_cloud_layout_dialog(
        None,
        [RemoteLayout(sha256="aaaaaaaa", version=1, name="手机可读")],
        "1 个分组 / 1 列",
        allow_upload=False,
    )
    qtbot.addWidget(dialog)
    assert dialog.download_radio.isChecked()
    assert dialog.download_radio.isEnabled()
    assert not dialog.update_radio.isEnabled()
    assert not dialog.create_radio.isEnabled()
    assert not dialog.name_input.isEnabled()


def test_legacy_layout_dialog_actions(qtbot):
    dialog = build_legacy_layout_dialog(None, "1 个分组 / 1 列")
    qtbot.addWidget(dialog)
    assert dialog.upload_radio.isChecked()
    dialog.download_radio.setChecked(True)
    dialog.confirm_button.click()
    assert dialog.chosen_action == "download_legacy"

    dialog2 = build_legacy_layout_dialog(None, "1 个分组 / 1 列", allow_upload=False)
    qtbot.addWidget(dialog2)
    assert dialog2.download_radio.isChecked()
    assert not dialog2.upload_radio.isEnabled()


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
        chosen_action = "update"
        chosen_version = 2
        chosen_name = ""

        def exec(self):
            return QDialog.DialogCode.Accepted

    monkeypatch.setattr(
        layout_transfer, "build_cloud_layout_dialog", lambda *a, **kw: _FakeDialog())
    asked: list[str] = []

    def fake_warning(parent, title, text, *args, **kwargs):
        asked.append(text)
        return QMessageBox.StandardButton.No

    monkeypatch.setattr(QMessageBox, "warning", fake_warning)
    assert layout_transfer.manage_page_structure(None) is False
    assert len(asked) == 1
    assert "2 个分组 / 3 列" in asked[0]
    assert "无法解析" not in asked[0]


def test_manage_page_structure_routes_three_actions(monkeypatch):
    from PyQt6.QtWidgets import QDialog

    from lvjiang.core.sync import layout_sync
    from lvjiang.ui.profile import layout_transfer

    monkeypatch.setattr(layout_transfer, "is_android", lambda: False)
    monkeypatch.setattr(layout_transfer, "access_token", lambda: "tok")
    monkeypatch.setattr(layout_transfer, "_local_summary", lambda: "1 个分组 / 1 列")

    catalog = [
        RemoteLayout(sha256="aaaaaaaa", version=5, name="书房", origin_instance_id="pc-local"),
    ]
    monkeypatch.setattr(layout_sync, "fetch_version_catalog", lambda tok: catalog)

    calls: list[tuple] = []

    def fake_upload(parent, token, **kwargs):
        calls.append(("upload", kwargs))
        return False

    def fake_download(parent, token, **kwargs):
        calls.append(("download", kwargs))
        return True

    monkeypatch.setattr(layout_transfer, "_run_upload", fake_upload)
    monkeypatch.setattr(layout_transfer, "_run_download", fake_download)

    class _Fake:
        def __init__(self, action, version=5, name=""):
            self.chosen_action = action
            self.chosen_version = version
            self.chosen_name = name

        def exec(self):
            return QDialog.DialogCode.Accepted

    # download
    monkeypatch.setattr(
        layout_transfer, "build_cloud_layout_dialog",
        lambda *a, **kw: _Fake("download"))
    remote = RemoteLayout(sha256="aaaaaaaa", version=5, name="书房")
    monkeypatch.setattr(layout_sync, "fetch_version", lambda tok, ver: remote)
    assert layout_transfer.manage_page_structure(None) is True
    assert calls[-1][0] == "download"
    assert calls[-1][1]["remote"] is remote
    assert calls[-1][1]["confirm_latest"] is False

    # update
    calls.clear()
    monkeypatch.setattr(
        layout_transfer, "build_cloud_layout_dialog",
        lambda *a, **kw: _Fake("update"))
    assert layout_transfer.manage_page_structure(None) is False
    assert calls[-1][0] == "upload"
    assert calls[-1][1]["target_version"] == 5
    assert calls[-1][1]["create_new"] is False
    assert calls[-1][1]["target_remote"] is catalog[0]

    # create
    calls.clear()
    monkeypatch.setattr(
        layout_transfer, "build_cloud_layout_dialog",
        lambda *a, **kw: _Fake("create", version=None, name="新屏"))
    assert layout_transfer.manage_page_structure(None) is False
    assert calls[-1][0] == "upload"
    assert calls[-1][1]["create_new"] is True
    assert calls[-1][1]["name"] == "新屏"

    # cancel
    class _Cancel:
        def exec(self):
            return QDialog.DialogCode.Rejected

    monkeypatch.setattr(
        layout_transfer, "build_cloud_layout_dialog", lambda *a, **kw: _Cancel())
    assert layout_transfer.manage_page_structure(None) is False


def test_manage_page_structure_legacy_when_catalog_none(monkeypatch):
    from PyQt6.QtWidgets import QDialog

    from lvjiang.core.sync import layout_sync
    from lvjiang.ui.profile import layout_transfer

    monkeypatch.setattr(layout_transfer, "is_android", lambda: False)
    monkeypatch.setattr(layout_transfer, "access_token", lambda: "tok")
    monkeypatch.setattr(layout_transfer, "_local_summary", lambda: "1 个分组 / 1 列")
    monkeypatch.setattr(layout_sync, "fetch_version_catalog", lambda tok: None)

    calls: list[tuple] = []
    monkeypatch.setattr(
        layout_transfer, "_run_upload",
        lambda *a, **kw: calls.append(("upload", kw)) or False)
    monkeypatch.setattr(
        layout_transfer, "_run_download",
        lambda *a, **kw: calls.append(("download", kw)) or True)

    class _UploadLegacy:
        chosen_action = "upload_legacy"

        def exec(self):
            return QDialog.DialogCode.Accepted

    monkeypatch.setattr(
        layout_transfer, "build_legacy_layout_dialog", lambda *a, **kw: _UploadLegacy())
    assert layout_transfer.manage_page_structure(None) is False
    assert calls[-1][0] == "upload"
    assert calls[-1][1].get("create_new") is False

    class _DownloadLegacy:
        chosen_action = "download_legacy"

        def exec(self):
            return QDialog.DialogCode.Accepted

    monkeypatch.setattr(
        layout_transfer, "build_legacy_layout_dialog",
        lambda *a, **kw: _DownloadLegacy())
    assert layout_transfer.manage_page_structure(None) is True
    assert calls[-1][0] == "download"
    assert calls[-1][1].get("confirm_latest") is True


def test_combined_report_counts_the_definition_channel():
    from lvjiang.ui.users.account_dialog import _CombinedReport

    documents = type("Report", (), {"pushed": 0, "pulled": 0, "errors": []})()
    profile = type("Report", (), {"pushed": 1, "pulled": 0, "errors": []})()
    definition = type("Report", (), {"pushed": 2, "pulled": 0, "errors": ["需要裁决"]})()
    report = _CombinedReport(documents, profile, definition=definition)
    _name, pushed, pulled, failed = report.rows()[0]
    assert (pushed, pulled, failed) == (2, 0, 1)
    assert report.distinct_errors() == ["需要裁决"]
