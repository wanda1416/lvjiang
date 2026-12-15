"""通用 → 插件管理对话框与菜单入口回归测试（离屏）。"""
from __future__ import annotations

from PyQt6.QtWidgets import QMainWindow, QMessageBox

from lvjiang import constants
from lvjiang.core.config import load_disabled_plugins, save_disabled_plugins
from lvjiang.core.config.session import reset_session_store
from lvjiang.runtime.plugins import (
    InstalledPluginInfo,
    LoadedPlugin,
    PluginHost,
)
from lvjiang.runtime.plugins.registrar import PluginContributionBuffer
from lvjiang.ui import plugins_dialog as plugins_dialog_mod
from lvjiang.ui.main.menu_ops import MenuOpsMixin
from lvjiang.ui.plugins_dialog import PluginManagerDialog
from tests.fake_plugin import use_plugin_host


def _seed_host(monkeypatch, tmp_path):
    monkeypatch.setattr(constants, "SESSION_PATH", tmp_path / "session.json")
    reset_session_store()

    host = PluginHost()
    use_plugin_host(monkeypatch, host)
    for pid, name in (("base_app", "基础插件"), ("child_app", "扩展插件"), ("other_app", "独立插件")):
        buf = PluginContributionBuffer(plugin_id=pid)
        host.commit_buffer(
            buf,
            LoadedPlugin(id=pid, name=name, version="1.0.0", source="builtin", api_version=2),
        )

    installed = (
        InstalledPluginInfo(
            id="base_app",
            name="基础插件",
            version="1.0.0",
            source="builtin",
        ),
        InstalledPluginInfo(
            id="child_app",
            name="扩展插件",
            version="1.0.0",
            source="builtin",
            requires=("base_app",),
        ),
        InstalledPluginInfo(
            id="other_app",
            name="独立插件",
            version="2.0.0",
            source="external_zip",
        ),
    )
    monkeypatch.setattr(
        plugins_dialog_mod,
        "inspect_installed_plugins",
        lambda host=None: installed,
    )
    return host


def test_dialog_echoes_saved_disabled_and_handles_dependency_cascade(qtbot, monkeypatch, tmp_path):
    _seed_host(monkeypatch, tmp_path)
    # 预先保存停用 other_app（与当前运行态“全部已加载”不同），打开应回显已保存态。
    save_disabled_plugins(["other_app"])

    dialog = PluginManagerDialog()
    qtbot.addWidget(dialog)

    assert dialog._checkboxes["base_app"].isChecked()
    assert dialog._checkboxes["child_app"].isChecked()
    assert not dialog._checkboxes["other_app"].isChecked()
    assert not dialog._save_btn.isEnabled()

    # 取消勾选 base_app：child_app 状态列应提示级联跳过。
    dialog._checkboxes["base_app"].setChecked(False)
    assert dialog._save_btn.isEnabled()
    child_status = dialog._table.item(dialog._row_by_id["child_app"], 4).text()
    assert "基础插件" in child_status
    assert "一并跳过" in child_status

    # 取消勾选 child_app 后再重新勾选 child_app：应自动勾选前置依赖 base_app。
    dialog._checkboxes["child_app"].setChecked(False)
    dialog._checkboxes["child_app"].setChecked(True)
    assert dialog._checkboxes["base_app"].isChecked()
    assert "基础插件" in dialog._notice_label.text()


def test_dialog_unsaved_close_guard_and_save_restart_prompt(qtbot, monkeypatch, tmp_path):
    _seed_host(monkeypatch, tmp_path)
    dialog = PluginManagerDialog()
    qtbot.addWidget(dialog)
    dialog.show()

    dialog._checkboxes["other_app"].setChecked(False)
    assert dialog._has_unsaved_changes()

    monkeypatch.setattr(
        plugins_dialog_mod,
        "exec_styled_message_box",
        lambda _box: QMessageBox.StandardButton.Cancel,
    )
    dialog.close()
    assert dialog.isVisible()

    # 保存：先模拟点「稍后重启」，不发射 restart_requested，但配置已落盘。
    restarts: list[bool] = []
    dialog.restart_requested.connect(lambda: restarts.append(True))

    monkeypatch.setattr(
        plugins_dialog_mod,
        "exec_styled_message_box",
        lambda _box: QMessageBox.StandardButton.No,
    )
    dialog._save_btn.click()
    assert load_disabled_plugins() == ("other_app",)
    assert restarts == []

    # 再次修改为与当前运行态不同的状态并保存，点「立即重启」应发射 restart_requested。
    dialog._checkboxes["base_app"].setChecked(False)

    monkeypatch.setattr(
        plugins_dialog_mod,
        "exec_styled_message_box",
        lambda _box: QMessageBox.StandardButton.Yes,
    )
    dialog._save_btn.click()
    assert load_disabled_plugins() == ("base_app", "other_app")
    assert restarts == [True]


def test_runtime_differs_ignores_unloaded_non_skipped_and_detects_reenabled_skipped(
    qtbot, monkeypatch, tmp_path,
):
    monkeypatch.setattr(constants, "SESSION_PATH", tmp_path / "session.json")
    reset_session_store()

    host = PluginHost()
    use_plugin_host(monkeypatch, host)
    host.commit_buffer(
        PluginContributionBuffer(plugin_id="loaded_app"),
        LoadedPlugin(id="loaded_app", name="已加载", version="1.0.0", source="builtin", api_version=2),
    )
    host.record_skipped("skipped_app", "skipped_app", "已由用户配置停用", cause="disabled")
    host.record_failure("failed_app", "failed_app", "compatibility", "不兼容")

    installed = (
        InstalledPluginInfo(id="loaded_app", name="已加载", version="1.0.0", source="builtin"),
        InstalledPluginInfo(id="skipped_app", name="已停用", version="1.0.0", source="builtin"),
        InstalledPluginInfo(id="failed_app", name="失败插件", version="1.0.0", source="builtin"),
        InstalledPluginInfo(id="headless_only", name="无头插件", version="1.0.0", source="builtin"),
    )
    monkeypatch.setattr(plugins_dialog_mod, "inspect_installed_plugins", lambda host=None: installed)
    save_disabled_plugins(["skipped_app", "loaded_app"])

    dialog = PluginManagerDialog()
    qtbot.addWidget(dialog)

    # 恢复 loaded_app 与当前运行态一致（仅 skipped_app 保持停用），不应误判需要重启。
    prompts: list[str] = []
    monkeypatch.setattr(
        plugins_dialog_mod,
        "exec_styled_message_box",
        lambda box: prompts.append(box.windowTitle()) or QMessageBox.StandardButton.No,
    )
    dialog._checkboxes["loaded_app"].setChecked(True)
    dialog._save_btn.click()
    assert load_disabled_plugins() == ("skipped_app",)
    assert prompts == []

    # 重新启用当前被 skipped_by_id 跳过的 skipped_app，应触发重启询问。
    dialog._checkboxes["skipped_app"].setChecked(True)
    dialog._save_btn.click()
    assert load_disabled_plugins() == ()
    assert prompts == ["重启以应用插件变更"]


def test_menu_ops_exposes_plugin_manager_under_general_menu(qtbot):
    class _Win(MenuOpsMixin, QMainWindow):
        def _open_settings_manager(self): pass
        def _open_account_manager(self): pass
        def _open_user_manager(self): pass
        def _open_scene_editor(self): pass
        def _open_reference_manager(self): pass
        def _open_map_manager(self): pass
        def _open_ocr_dialog(self): pass
        def _open_script_editor(self): pass
        def _open_batch_config(self): pass
        def _open_announcements(self): pass
        def _open_docs(self): pass
        def _open_feedback(self): pass
        def _open_sponsor(self): pass
        def _show_about(self): pass

    win = _Win()
    qtbot.addWidget(win)
    win._setup_menu()

    general_menu = next(
        act.menu() for act in win.menuBar().actions() if act.text() == "通用"
    )
    action_texts = [act.text() for act in general_menu.actions()]
    assert "插件管理" in action_texts
