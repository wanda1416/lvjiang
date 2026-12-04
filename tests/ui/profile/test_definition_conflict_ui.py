"""冲突裁决、页面结构多版本上传/下载及定义历史版本对话框（只构造，不进入模态循环）。"""
from __future__ import annotations

import base64
import gzip

from PyQt6.QtWidgets import QLabel, QPushButton

from lvjiang.core.profile import schema
from lvjiang.core.sync import definition_sync
from lvjiang.core.sync.definition_sync import DefinitionVersion
from lvjiang.core.sync.layout_sync import RemoteLayout
from lvjiang.ui.profile.definition_conflicts_dialog import (
    build_definition_conflicts_dialog,
)
from lvjiang.ui.profile.definition_history_dialog import (
    build_definition_history_dialog,
)
from lvjiang.ui.profile.layout_transfer import (
    build_layout_upload_dialog,
    build_layout_version_dialog,
)
from lvjiang.ui.profile.settings_dialog import ProfileDefinitionDialog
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
    confirm = next(
        button for button in dialog.findChildren(QPushButton) if button.text() == "上传")
    confirm.click()
    assert dialog.chosen_mode == "create"
    assert dialog.chosen_name == "客厅大屏"


def test_definition_history_dialog_previews_and_selects_version(qtbot):
    raw_v1 = base64.b64encode(gzip.compress(b"quota:\n- key: alpha\n  label: \xe7\x94\xb2\n")).decode("ascii")
    versions = [
        DefinitionVersion(version=2, sha256="2" * 64, origin_name="甲"),
        DefinitionVersion(version=1, sha256="1" * 64, origin_name="乙"),
    ]
    dialog = build_definition_history_dialog(
        None,
        versions,
        current_version=2,
        fetch_detail=lambda ver: DefinitionVersion(
            version=ver, sha256="1" * 64, payload_base64=raw_v1, zipped=True),
    )
    qtbot.addWidget(dialog)
    assert dialog.version_list.count() == 2
    assert "最新" in dialog.version_list.item(0).text()
    assert "当前" in dialog.version_list.item(0).text()

    dialog.version_list.setCurrentRow(1)
    assert "alpha" in dialog.preview_edit.toPlainText()
    dialog.confirm_button.click()
    assert dialog.chosen_version == 1


def test_profile_definition_dialog_has_top_right_history_button(qtbot):
    schema._PROFILE_PATH.parent.mkdir(parents=True, exist_ok=True)
    schema._PROFILE_PATH.write_text("quota: []\n", encoding="utf-8")
    dialog = ProfileDefinitionDialog(None)
    qtbot.addWidget(dialog)
    assert dialog._history_button.text() == "历史版本"


def test_combined_report_counts_the_definition_channel():
    documents = type("Report", (), {"pushed": 0, "pulled": 0, "errors": []})()
    profile = type("Report", (), {"pushed": 1, "pulled": 0, "errors": []})()
    definition = type("Report", (), {"pushed": 2, "pulled": 0, "errors": ["需要裁决"]})()
    report = _CombinedReport(documents, profile, definition=definition)
    _name, pushed, pulled, failed = report.rows()[0]
    assert (pushed, pulled, failed) == (2, 0, 1)
    assert report.distinct_errors() == ["需要裁决"]
