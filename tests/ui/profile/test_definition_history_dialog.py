"""定义历史版本对话框：右区是与上一版的差异，不是整份 YAML。"""
from __future__ import annotations

import base64
import gzip

from lvjiang.core.sync.definition_sync import DefinitionVersion
from lvjiang.ui.profile.definition_history_dialog import (
    build_definition_history_dialog,
)


def _payload(text: str) -> str:
    return base64.b64encode(gzip.compress(text.encode("utf-8"))).decode("ascii")


def test_shows_diff_against_previous_version(qtbot):
    """右区要回答「比上一版改了什么」，不是把整份定义倒出来。"""
    v2_text = ("quota:\n- key: alpha\n  label: 甲\n  soft: true\n"
               "- key: beta\n  label: 乙\n")
    v1_text = "quota:\n- key: alpha\n  label: 甲\n- key: beta\n  label: 乙\n"
    versions = [
        DefinitionVersion(version=2, sha256="2" * 64, origin_name="甲"),
        DefinitionVersion(version=1, sha256="1" * 64, origin_name="乙"),
    ]
    dialog = build_definition_history_dialog(
        None,
        versions,
        current_version=2,
        fetch_detail=lambda ver: DefinitionVersion(
            version=ver, sha256="2" * 64, zipped=True,
            payload_base64=_payload(v2_text if ver == 2 else v1_text)),
    )
    qtbot.addWidget(dialog)
    assert dialog.version_list.count() == 2
    assert "最新" in dialog.version_list.item(0).text()
    assert "当前" in dialog.version_list.item(0).text()

    # 默认选中版本 2：右区是「版本 2 相对版本 1」的字段差异
    preview = dialog.preview_edit.toPlainText()
    assert "修改 1" in preview
    assert "soft" in preview and "true" in preview
    assert "未变化" in preview

    # 版本 1 是最早的一版，没有可对比的上一版
    dialog.version_list.setCurrentRow(1)
    assert "第一个版本" in dialog.preview_edit.toPlainText()

    dialog.confirm_button.click()
    assert dialog.chosen_version == 1


def test_identical_content_versions_skip_download_entirely(qtbot):
    """两版 sha 相同就断定一模一样：一次正文请求都不发。"""
    calls: list[int] = []

    def fetch(version: int) -> DefinitionVersion:
        calls.append(version)
        return DefinitionVersion(
            version=version, sha256="same", zipped=True,
            payload_base64=_payload("quota:\n- key: a\n  label: 甲\n"))

    versions = [
        DefinitionVersion(version=3, sha256="same", origin_name="甲"),
        DefinitionVersion(version=2, sha256="same", origin_name="甲"),
    ]
    dialog = build_definition_history_dialog(
        None, versions, current_version=3, fetch_detail=fetch)
    qtbot.addWidget(dialog)

    assert "与 v2 内容相同" in dialog.version_list.item(0).text()
    assert "完全相同" in dialog.preview_edit.toPlainText()
    assert calls == []


def test_non_adjacent_duplicate_content_is_tagged_with_its_matching_version(qtbot):
    """恢复一次又推回旧内容时，第 3 版和第 1 版内容相同——列表要直说，不然像莫名其妙回退。"""
    versions = [
        DefinitionVersion(version=3, sha256="same-as-v1", origin_name="DESKTOP-PC"),
        DefinitionVersion(version=2, sha256="2" * 64, origin_name="DESKTOP-PC"),
        DefinitionVersion(version=1, sha256="same-as-v1", origin_name=""),
    ]
    dialog = build_definition_history_dialog(
        None, versions, current_version=3,
        fetch_detail=lambda ver: DefinitionVersion(
            version=ver, sha256="x", zipped=True,
            payload_base64=_payload("quota:\n- key: a\n  label: 甲\n")))
    qtbot.addWidget(dialog)

    assert "与 v1 内容相同" in dialog.version_list.item(0).text()
    assert "内容相同" not in dialog.version_list.item(1).text()


def test_splits_into_golden_ratio(qtbot):
    """左列表 : 右差异 = 0.382 : 0.618——平分看着很难看，右区才是要看的东西。"""
    versions = [
        DefinitionVersion(version=2, sha256="2" * 64, updated_at="2026-12-04 01:26:57"),
        DefinitionVersion(version=1, sha256="1" * 64, updated_at="2026-12-03 21:58:59"),
    ]
    dialog = build_definition_history_dialog(None, versions, current_version=2)
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.waitExposed(dialog)

    left = dialog.version_list.width()
    right = dialog.preview_edit.width()
    assert right > left
    ratio = right / (left + right)
    assert 0.60 <= ratio <= 0.64, f"右区占比 {ratio:.3f}，应为黄金分割 0.618"


def test_without_loader_shows_placeholder(qtbot):
    """没有正文加载器时只显示占位文案——这条路径曾在 Qt 槽里抛异常把进程带崩。"""
    versions = [DefinitionVersion(version=1, sha256="1" * 64)]
    dialog = build_definition_history_dialog(None, versions, current_version=1)
    qtbot.addWidget(dialog)

    assert "无预览" in dialog.preview_edit.toPlainText()


def test_footer_copy_button_uses_shared_style(qtbot):
    """底部栏的「复制本版 YAML」不在 QDialogButtonBox 里，必须自己套共享按钮样式。

    漏掉 apply_button_style 时它只落到主题最泛的 QPushButton 规则上，和旁边两个
    标准按钮肉眼可见地不是一套（无字重、无内边距、边框更浅）。
    """
    versions = [DefinitionVersion(version=1, sha256="1" * 64)]
    dialog = build_definition_history_dialog(None, versions, current_version=1)
    qtbot.addWidget(dialog)

    assert dialog.copy_button.property("btnVariant") == "neutral"
    assert dialog.confirm_button.property("btnVariant") == "action"
    assert dialog.cancel_button.property("btnVariant") == "neutral"


def test_row_drops_timestamp_but_keeps_it_in_the_tooltip(qtbot):
    """行里只放版本 / 来源 / 标记，时间与大小改走悬停提示。

    时间塞进行里既挤掉设备名，又让每行都在念同一串数字；它是「偶尔要确认」的信息。
    """
    versions = [DefinitionVersion(
        version=2, sha256="2" * 64, updated_at="2026-12-04 01:26:57",
        origin_name="甲机", platform="windows", size=3906)]
    dialog = build_definition_history_dialog(None, versions, current_version=2)
    qtbot.addWidget(dialog)

    row = dialog.version_list.item(0)
    assert "版本 2" in row.text() and "甲机" in row.text()
    assert "2026-12-04" not in row.text() and "01:26" not in row.text()

    tooltip = row.toolTip()
    assert "2026-12-04 01:26:57" in tooltip
    assert "甲机 · windows" in tooltip
    assert "3906 字节" in tooltip


def test_panes_use_the_roomy_theme_styles(qtbot):
    """两侧的字号都来自主题（列表 versionList、差异 diffPreview）。

    漏了这两个属性就会退回原生小字：列表 9pt、差异区 9pt——正是这次要修的问题。
    """
    versions = [DefinitionVersion(version=1, sha256="1" * 64)]
    dialog = build_definition_history_dialog(None, versions, current_version=1)
    qtbot.addWidget(dialog)

    assert dialog.version_list.property("versionList") is True
    assert dialog.version_list.spacing() >= 4
    assert dialog.preview_edit.property("diffPreview") is True
