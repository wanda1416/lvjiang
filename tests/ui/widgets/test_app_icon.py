"""桌面端应用图标：资产随包、启动时挂得上。

回归目标：源码运行没有窗口图标（全仓无 setWindowIcon、也无位图资产），任务栏
只显示 python.exe 的通用图标。这里锁住「资产在包内能找到」与「挂到 QApplication
上非空」两条最小的可观察契约；打包布局的解析顺序由 ``_candidate_paths`` 覆盖，
真实 PyInstaller 布局由发布流水线验证。
"""
from __future__ import annotations

from pathlib import Path

from PyQt6.QtGui import QGuiApplication, QIcon

from lvjiang.ui.widgets.app_icon import (
    APP_USER_MODEL_ID,
    APP_USER_MODEL_ID_ENV,
    DESKTOP_FILE_NAME,
    DEV_APP_USER_MODEL_ID,
    ICON_FILE,
    apply_app_icon,
    apply_window_icon,
    ico_path,
    icon_path,
    set_linux_desktop_file_name,
    set_windows_app_user_model_id,
    windows_app_user_model_id,
)


def test_icon_asset_ships_inside_package():
    """资产必须落在包目录里，否则源码运行与打包都找不到。"""
    path = icon_path()

    assert path is not None and path.is_file()
    assert path.name == ICON_FILE
    assert path.parent.name == "assets"
    assert path.parent.parent.name == "lvjiang"


def test_apply_app_icon_sets_non_null_window_icon(qapp):
    """挂到应用上的图标非空且有多个尺寸（Windows 会按 DPI 挑）。"""
    previous = qapp.windowIcon()
    try:
        assert apply_app_icon(qapp) is True
        icon = qapp.windowIcon()
        assert not icon.isNull()
        assert icon.availableSizes()
        assert icon_path() is not None
        sizes = {(size.width(), size.height()) for size in icon.availableSizes()}
        assert (256, 256) in sizes
    finally:
        qapp.setWindowIcon(previous)


def test_missing_asset_is_not_fatal(monkeypatch, tmp_path):
    """资产缺失时返回 False 而不抛错：图标缺失不能挡住启动。"""
    monkeypatch.setattr(
        "lvjiang.ui.widgets.app_icon._candidate_paths",
        lambda: iter([tmp_path / "nope" / ICON_FILE]),
    )

    assert icon_path() is None
    assert apply_app_icon(object()) is False


def test_linux_desktop_file_name_matches_packaged_entry(qapp, monkeypatch):
    """Wayland 只按 app_id 找桌面入口，名字必须与随包的 lvjiang.desktop 一致。"""
    monkeypatch.setattr("lvjiang.ui.widgets.app_icon.sys.platform", "linux")

    set_linux_desktop_file_name()

    assert DESKTOP_FILE_NAME == "lvjiang"
    assert QGuiApplication.desktopFileName() == DESKTOP_FILE_NAME


def test_windows_app_user_model_id_is_noop_off_windows(monkeypatch):
    """非 Windows 下直接返回，不去碰 shell32。"""
    monkeypatch.setattr("lvjiang.ui.widgets.app_icon.sys.platform", "linux")

    set_windows_app_user_model_id()


def test_icon_ico_exists_next_to_png():
    """exe 与安装包用 .ico；缺了它打包会回落到默认图标。"""
    png = icon_path()
    assert png is not None
    ico = Path(png).with_suffix(".ico")

    assert ico.is_file()
    assert QIcon(str(ico)).availableSizes()


def test_windows_app_user_model_id_uses_env_override_or_release_default(monkeypatch):
    """开发脚本通过环境变量注入独立 ID，未设置或仅空白时保持发行版默认值。"""
    monkeypatch.delenv(APP_USER_MODEL_ID_ENV, raising=False)
    assert windows_app_user_model_id() == APP_USER_MODEL_ID == "Lvjiang.Desktop"

    monkeypatch.setenv(APP_USER_MODEL_ID_ENV, "   ")
    assert windows_app_user_model_id() == APP_USER_MODEL_ID

    monkeypatch.setenv(APP_USER_MODEL_ID_ENV, DEV_APP_USER_MODEL_ID)
    assert windows_app_user_model_id() == DEV_APP_USER_MODEL_ID == "Lvjiang.Desktop.Dev"


def test_set_windows_app_user_model_id_passes_resolved_id_to_shell32(monkeypatch):
    recorded: list[str] = []

    class _Shell32:
        @staticmethod
        def SetCurrentProcessExplicitAppUserModelID(app_id: str) -> int:  # noqa: N802
            recorded.append(app_id)
            return 0

    class _WinDll:
        shell32 = _Shell32()

    import ctypes

    monkeypatch.setattr("lvjiang.ui.widgets.app_icon.sys.platform", "win32")
    monkeypatch.setattr(ctypes, "windll", _WinDll(), raising=False)
    monkeypatch.setenv(APP_USER_MODEL_ID_ENV, DEV_APP_USER_MODEL_ID)

    set_windows_app_user_model_id()

    assert recorded == [DEV_APP_USER_MODEL_ID]


def test_dev_launch_scripts_inject_dev_app_user_model_id():
    """dev.sh / dev.bat 必须注入独立 dev ID，避免源码版与安装版任务栏合并。"""
    repo_root = Path(__file__).resolve().parents[3]
    dev_sh = (repo_root / "dev.sh").read_text(encoding="utf-8")
    dev_bat = (repo_root / "dev.bat").read_text(encoding="utf-8")

    assert f'{APP_USER_MODEL_ID_ENV}="${{{APP_USER_MODEL_ID_ENV}:-{DEV_APP_USER_MODEL_ID}}}"' in dev_sh
    assert f'{APP_USER_MODEL_ID_ENV}={DEV_APP_USER_MODEL_ID}' in dev_bat


def test_apply_window_icon_sets_window_icon_and_invokes_win32_native_hook(qapp, monkeypatch):
    """主窗口显示前显式同步窗口图标，Windows 原生平台下同步覆盖类级 GCLP_HICON。"""
    from PyQt6.QtWidgets import QMainWindow

    recorded: list[tuple[int, Path]] = []

    def _fake_native(hwnd: int, ico: Path) -> bool:
        recorded.append((hwnd, ico))
    win = QMainWindow()
    try:
        with monkeypatch.context() as mp:
            mp.setattr("lvjiang.ui.widgets.app_icon.sys.platform", "win32")
            mp.setattr(qapp, "platformName", lambda: "windows")
            mp.setattr(
                "lvjiang.ui.widgets.app_icon._apply_win32_native_window_icon",
                _fake_native,
            )
            assert ico_path() is not None
            assert apply_window_icon(win) is True
        assert not win.windowIcon().isNull()
        assert len(recorded) == 1
        assert recorded[0][0] != 0
        assert recorded[0][1].name == "icon.ico"
    finally:
        win.close()
