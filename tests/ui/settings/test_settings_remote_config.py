"""设置页保存在线配置开关，不在当前进程安装；只请求补一轮后台下载并实时反映状态。"""
from types import SimpleNamespace

from PyQt6.QtWidgets import QDialog, QLabel, QMessageBox, QPlainTextEdit, QVBoxLayout

from lvjiang.core import license
from lvjiang.core.config import UserConfig, protected_remote, remote
from lvjiang.ui.settings import dialog as settings_dialog


def test_settings_actions_do_not_install_configuration(qtbot, monkeypatch):
    installed = []
    monkeypatch.setattr(
        "lvjiang.core.config.remote.install_pending",
        lambda **_kwargs: installed.append("install"))
    monkeypatch.setattr(
        "lvjiang.core.config.remote.start_background_sync",
        lambda **_kwargs: installed.append("sync"))
    monkeypatch.setattr(
        "lvjiang.core.config.remote.request_background_sync",
        lambda **_kwargs: installed.append("download"))
    monkeypatch.setattr(
        "lvjiang.core.config.remote.prepare_startup_configuration",
        lambda: installed.append("prepare"))
    enabled = True
    monkeypatch.setattr("lvjiang.core.config.remote.is_enabled", lambda: enabled)
    saved = []
    monkeypatch.setattr(
        "lvjiang.core.telemetry.settings.set_network_feature",
        lambda feature, checked: saved.append((feature, checked)))
    monkeypatch.setattr("lvjiang.core.license.clear_code", lambda: saved.append("clear"))
    monkeypatch.setattr(
        "lvjiang.core.license.refresh_entitlement", lambda: saved.append("refresh"))
    monkeypatch.setattr(
        QMessageBox, "question",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes)

    dialog = settings_dialog.SettingsDialog.__new__(settings_dialog.SettingsDialog)
    QDialog.__init__(dialog)
    qtbot.addWidget(dialog)
    dialog._license_edit = QPlainTextEdit(dialog)
    dialog._license_status = QLabel(dialog)
    dialog._refresh_license_status = lambda: None
    dialog._refresh_privacy_tab_state = lambda: None
    dialog._activation_message = ""
    # 补跑请求由主窗口接住；设置页自己只发信号，不下载、不安装。
    requested = []
    dialog.remote_config_sync_requested.connect(lambda: requested.append(True))

    dialog._on_offline_toggled(True)
    dialog._on_net_feature_toggled("remote_config", False)
    assert requested == []
    dialog._on_net_feature_toggled("remote_config", True)
    dialog._activation_completed(SimpleNamespace(active=True, reason=""))
    dialog._on_offline_toggled(False)
    enabled = False
    dialog._on_offline_toggled(False)
    dialog._on_clear_license()

    # 开启在线配置、激活成功、退出离线模式（且在线配置开启）各请求一轮下载，都不安装。
    assert requested == [True, True, True]
    assert installed == []
    assert ("offline", True) in saved
    assert ("offline", False) in saved
    assert ("remote_config", False) in saved
    assert "clear" in saved and "refresh" in saved


def test_settings_status_tracks_background_download_to_pending_ready(qtbot, monkeypatch):
    issued = license.License(1, "test-license", "none", None, ("lv1",))
    entitlement = license.Entitlement(license=issued, features=frozenset({"lv1"}))
    monkeypatch.setattr(license, "current_serial", lambda: None)
    monkeypatch.setattr(license, "current_entitlement", lambda: entitlement)
    monkeypatch.setattr(license, "load_code", lambda: "test-only-license")
    monkeypatch.setattr(protected_remote, "_access_status", protected_remote.MemberAccessStatus())
    monkeypatch.setattr(settings_dialog, "load_user_config", UserConfig)

    state = {"running": True, "pending": (0, 0), "enabled": True, "installed": 0}
    monkeypatch.setattr(remote, "background_running", lambda: state["running"])
    monkeypatch.setattr(remote, "pending_versions", lambda: state["pending"])
    monkeypatch.setattr(remote, "is_enabled", lambda: state["enabled"])
    monkeypatch.setattr(remote, "installed_member_version", lambda: state["installed"])
    monkeypatch.setattr(remote, "get_config_version", lambda: 0)
    monkeypatch.setattr(remote, "get_last_synced_at", lambda: "")

    def setup(dialog):
        layout = QVBoxLayout(dialog)
        layout.addWidget(dialog._build_license_tab())
        layout.addWidget(dialog._build_privacy_tab())

    monkeypatch.setattr(settings_dialog.SettingsDialog, "_setup_ui", setup)
    monkeypatch.setattr(settings_dialog.SettingsDialog, "_connect_dirty_signals", lambda self: None)
    dialog = settings_dialog.SettingsDialog()
    qtbot.addWidget(dialog)

    assert "正在后台下载" in dialog._member_package_status.text()
    assert "正在后台检查并下载更新" in dialog._remote_config_status.text()

    state["running"] = False
    state["pending"] = (0, 7)
    dialog._license_status_timer.timeout.emit()
    assert "已下载 v7" in dialog._member_package_status.text()
    assert "重启一次即可生效" in dialog._member_package_status.text()
    assert "已下载待安装：会员包 v7" in dialog._remote_config_status.text()

    state["pending"] = (0, 0)
    state["enabled"] = False
    dialog._license_status_timer.timeout.emit()
    assert "未启用在线配置更新" in dialog._member_package_status.text()
