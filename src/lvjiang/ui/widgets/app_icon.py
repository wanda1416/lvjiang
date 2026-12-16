"""桌面端应用与窗口图标。

图标资产是 ``lvjiang/assets/icon.png`` / ``icon.ico``：形状与手机端的
``android/app/src/main/res/drawable/ic_launcher.xml`` 完全一致（圆底音叉），
配色按端区分——手机端是主色圆底（#006B5D）+ 白色音叉，桌面端把圆底换成浅一档
的绿（#07C160，微信绿），音叉同为白色。生成脚本见
``scripts/one_off/make_app_icon.py``。

源码运行与 PyInstaller 打包两种布局下 ``__file__`` 的位置不同，因此按
「包目录 → 解包目录 → 仓库源码树」依次尝试，找不到时返回空并保持旧行为
（不因为图标缺失影响启动）。
"""
from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from pathlib import Path

ICON_FILE = "icon.png"

#: Linux 桌面入口文件名（不含 ``.desktop``）。Wayland 下窗口 app_id 必须与它一致，
#: 否则任务栏 / Dock 只显示通用图标。
DESKTOP_FILE_NAME = "lvjiang"

#: Windows 任务栏按 AppUserModelID 归类进程与窗口。不设置时，从源码运行的
#: ``python.exe`` 会沿用解释器的图标，窗口图标只对标题栏和 Alt+Tab 生效。
#: 值一经发布不要修改：改了以后用户已固定在任务栏的入口会变成两个。
APP_USER_MODEL_ID = "Lvjiang.Desktop"

#: 允许开发启动脚本（dev.sh / dev.bat）注入独立 ID，避免源码版与发行版在 Windows 任务栏合并。
APP_USER_MODEL_ID_ENV = "LVJIANG_APP_USER_MODEL_ID"
DEV_APP_USER_MODEL_ID = "Lvjiang.Desktop.Dev"


def windows_app_user_model_id() -> str:
    """当前进程应使用的 Windows AppUserModelID（环境变量优先，缺省为发行版值）。"""
    override = os.environ.get(APP_USER_MODEL_ID_ENV, "").strip()
    return override or APP_USER_MODEL_ID


def _candidate_paths() -> Iterator[Path]:
    """图标可能所在的路径，按可信度从高到低。"""
    # 包目录：源码是 src/lvjiang，PyInstaller 是 _MEIPASS/lvjiang
    yield Path(__file__).resolve().parents[2] / "assets" / ICON_FILE
    bundle_root = getattr(sys, "_MEIPASS", "")
    if bundle_root:
        yield Path(bundle_root) / "lvjiang" / "assets" / ICON_FILE
    if not getattr(sys, "frozen", False):
        # 源码树兜底：src/lvjiang/ui/widgets/app_icon.py → 仓库根
        yield Path(__file__).resolve().parents[3] / "src" / "lvjiang" / "assets" / ICON_FILE


def icon_path() -> Path | None:
    """返回实际可用的图标文件；找不到返回 ``None``。"""
    for candidate in _candidate_paths():
        if candidate.is_file():
            return candidate
    return None


def ico_path() -> Path | None:
    """返回 Windows 用的多尺寸 ``.ico`` 图标；找不到返回 ``None``。"""
    for candidate in _candidate_paths():
        ico = candidate.with_suffix(".ico")
        if ico.is_file():
            return ico
    return None


def _preferred_icon_path() -> Path | None:
    """返回当前平台最合适的图标文件：Windows 优先多尺寸 ``.ico``，其余用 ``.png``。"""
    if sys.platform == "win32":
        ico = ico_path()
        if ico is not None:
            return ico
    return icon_path()


def apply_app_icon(app) -> bool:
    """把图标挂到 QApplication 上（后续创建的窗口自动继承）；返回是否挂上。

    调用方在建好 QApplication、创建任何窗口之前调用。
    """
    path = _preferred_icon_path()
    if path is None:
        return False
    from PyQt6.QtGui import QIcon

    icon = QIcon(str(path))
    if icon.isNull():
        return False
    app.setWindowIcon(icon)
    return True


_WIN32_IMAGE_ICON = 1
_WIN32_LR_LOADFROMFILE = 0x0010
_WIN32_LR_DEFAULTSIZE = 0x0040
_WIN32_SM_CXSMICON = 49
_WIN32_SM_CYSMICON = 50
_WIN32_WM_SETICON = 0x0080
_WIN32_ICON_SMALL = 0
_WIN32_ICON_BIG = 1
_WIN32_GCLP_HICON = -14
_WIN32_GCLP_HICONSM = -34

# 缓存 LoadImageW 载入的进程级原生 HICON 句柄，既避免重复加载泄漏，又确保
# SetClassLongPtrW / WM_SETICON 引用的句柄在进程生命周期内持续有效。
_WIN32_HICON_CACHE: dict[str, tuple[int, int]] = {}


def _load_win32_hicons(ico: Path) -> tuple[int, int] | None:
    """从多尺寸 ``.ico`` 加载 Windows 原生大/小 HICON 句柄。"""
    if sys.platform != "win32":
        return None
    key = str(ico)
    cached = _WIN32_HICON_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        load_image = user32.LoadImageW
        load_image.argtypes = [
            wintypes.HINSTANCE,
            wintypes.LPCWSTR,
            wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        load_image.restype = wintypes.HANDLE

        get_metrics = user32.GetSystemMetrics
        get_metrics.argtypes = [ctypes.c_int]
        get_metrics.restype = ctypes.c_int

        hicon_big = int(
            load_image(
                None,
                key,
                _WIN32_IMAGE_ICON,
                0,
                0,
                _WIN32_LR_LOADFROMFILE | _WIN32_LR_DEFAULTSIZE,
            )
            or 0
        )
        sm_w = max(16, int(get_metrics(_WIN32_SM_CXSMICON)))
        sm_h = max(16, int(get_metrics(_WIN32_SM_CYSMICON)))
        hicon_small = int(
            load_image(
                None,
                key,
                _WIN32_IMAGE_ICON,
                sm_w,
                sm_h,
                _WIN32_LR_LOADFROMFILE,
            )
            or 0
        )
        if not hicon_big and not hicon_small:
            return None
        pair = (hicon_big or hicon_small, hicon_small or hicon_big)
        _WIN32_HICON_CACHE[key] = pair
        return pair
    except (AttributeError, OSError):
        return None


def _apply_win32_native_window_icon(hwnd: int, ico: Path) -> bool:
    """把多尺寸 ``.ico`` 写入窗口类（GCLP_HICON）和窗口本身（WM_SETICON）。

    源码运行（``dev.bat``）通过 ``python.exe`` 启动并注入独立 AppUserModelID
    （``Lvjiang.Desktop.Dev``）时，进程无内嵌图标资源且无开始菜单快捷方式；
    Qt 窗口类默认把 ``GCLP_HICON`` 填成系统 ``IDI_APPLICATION``，Windows 11
    任务栏在启动期回退读取类图标时就会显示成默认白窗口图标。同时更新类级和
    窗口级句柄即可彻底消除回退。
    """
    if sys.platform != "win32" or not hwnd:
        return False
    hicons = _load_win32_hicons(ico)
    if hicons is None:
        return False
    hicon_big, hicon_small = hicons
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        set_class_long = getattr(user32, "SetClassLongPtrW", user32.SetClassLongW)
        set_class_long.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
        set_class_long.restype = ctypes.c_ssize_t

        send_message = user32.SendMessageW
        send_message.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        send_message.restype = ctypes.c_ssize_t

        set_class_long(hwnd, _WIN32_GCLP_HICON, hicon_big)
        set_class_long(hwnd, _WIN32_GCLP_HICONSM, hicon_small)
        send_message(hwnd, _WIN32_WM_SETICON, _WIN32_ICON_BIG, hicon_big)
        send_message(hwnd, _WIN32_WM_SETICON, _WIN32_ICON_SMALL, hicon_small)
        return True
    except (AttributeError, OSError):
        return False


def apply_window_icon(window) -> bool:
    """在顶层窗口 ``show()`` 前加固窗口图标（含 Windows 类级 HICON）。"""
    path = _preferred_icon_path()
    if path is None:
        return False
    from PyQt6.QtGui import QIcon
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance()
    icon = app.windowIcon() if isinstance(app, QApplication) else QIcon()
    if icon.isNull():
        icon = QIcon(str(path))
    if icon.isNull():
        return False
    window.setWindowIcon(icon)

    if sys.platform != "win32":
        return True
    if isinstance(app, QApplication) and app.platformName() in {"offscreen", "minimal"}:
        return True
    ico = ico_path()
    if ico is None:
        return True
    try:
        hwnd = int(window.winId())
    except (AttributeError, RuntimeError, TypeError, ValueError):
        return True
    _apply_win32_native_window_icon(hwnd, ico)
    return True


def set_linux_desktop_file_name() -> None:
    """让 Linux 桌面按 ``lvjiang.desktop`` 匹配窗口与图标。

    Wayland 下客户端无法设置顶层窗口图标，compositor 只按窗口 app_id 查找同名
    桌面入口；Qt 默认取可执行文件名，显式声明后与随包安装的入口保持一致。
    """
    if not sys.platform.startswith("linux"):
        return
    from PyQt6.QtGui import QGuiApplication

    QGuiApplication.setDesktopFileName(DESKTOP_FILE_NAME)


def set_windows_app_user_model_id() -> None:
    """让 Windows 任务栏使用本程序的图标与分组。

    必须在创建第一个窗口之前设置；非 Windows 或接口不可用时静默跳过。
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            windows_app_user_model_id())
    except (AttributeError, OSError):
        # 老系统或受限环境没有该接口：只是任务栏图标回退，不影响功能。
        pass
