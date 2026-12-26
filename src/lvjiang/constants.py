"""通用常量定义。

燕云专属常量（如 ``EQUIP_SLOT_NAMES``）请放到 ``lvjiang.apps.yysls.constants``。
"""

import os
import sys
import types
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING


def _project_root() -> Path:
    """项目根目录（config/ data/ logs/ 等可写数据的总根）

    桌面端：仓库根（src/ 的父级；本文件位于 src/lvjiang/ 下，故上溯两层）。

    打包端（PyInstaller）：__file__ 落在 _internal/ 解包目录，不能当根用；
    根 = exe 所在目录（config/system、data/adb 随包放在 exe 旁）。

    安卓端（Chaquopy）：__file__ 落在 APK 解压目录，只读且路径随版本变，
    不能当根用。AndroidPlatform 会把 HOME 指到应用 filesDir，故改用
    $HOME/lvjiang；APK 官方预置初始化到这里，PC 可选择同步覆盖。

    LVJIANG_ROOT 环境变量可在各端显式覆盖（测试/多实例隔离用）。
    """
    override = os.environ.get("LVJIANG_ROOT")
    if override:
        return Path(override)
    if getattr(sys, "frozen", False):  # PyInstaller 打包
        exe_dir = Path(sys.executable).parent
        # Windows 始终保持 exe 同级目录（便携版与安装版行为不变）。
        if sys.platform == "win32":
            return exe_dir
        # macOS .app Bundle（位于 /Applications 或 App Translocation）为只读，
        # 切到标准用户目录；Linux 若处于只读安装目录（AppImage / /opt）同理，
        # 可写目录（tar.gz 解压到用户目录）保持绿色便携语义。
        if sys.platform == "darwin":
            if exe_dir.name == "MacOS" and exe_dir.parent.name == "Contents":
                return Path.home() / "Library" / "Application Support" / "lvjiang"
            if not os.access(exe_dir, os.W_OK):
                return Path.home() / "Library" / "Application Support" / "lvjiang"
            return exe_dir
        if not os.access(exe_dir, os.W_OK):
            xdg = os.environ.get("XDG_DATA_HOME")
            base = Path(xdg) if xdg else (Path.home() / ".local" / "share")
            return base / "lvjiang"
        return exe_dir
    if hasattr(sys, "getandroidapilevel"):
        return Path(os.environ["HOME"]) / "lvjiang"
    return Path(__file__).parent.parent.parent


PROJECT_ROOT: Path = _project_root()

# system/local/updates/i18n 的目录关系统一由 core.paths 声明。
#
# 以下路径全部按父级动态派生，而非 import 期静态冻结：
# - 修改 PROJECT_ROOT / CONFIG_DIR / SESSION_CONFIG_DIR / DATA_DIR / CAPTURE_DIR
#   时，所有下级路径自动级联跟随，杜绝「只 patch 了父目录、子路径仍指向真实
#   config/session」的路径树分裂；
# - 测试里通过 monkeypatch.setattr(constants, "SESSION_CONFIG_DIR", ...) 覆写
#   某一节点时，仅该节点及其下级切到覆写值；undo 恢复到当前派生值时自动清除
#   覆写，不污染后续测试的动态派生。
#
# 业务源码禁止在模块顶层 ``from lvjiang.constants import SESSION_CONFIG_DIR``
# 等值拷贝导入（已由 tests/test_architecture_gate.py 门禁守卫）；统一通过
# ``core.paths.session_directory()`` / ``plugin_session_dir()`` 或在调用点读取
# ``constants.<ATTR>``。

if TYPE_CHECKING:
    CONFIG_DIR: Path
    SESSION_CONFIG_DIR: Path
    SESSION_PATH: Path
    BATCH_CONFIG_PATH: Path
    WORKFLOW_CONFIG_PATH: Path
    USERS_DIR: Path
    AVATARS_DIR: Path
    OUTPUT_DIR: Path
    DATA_DIR: Path
    CAPTURE_DIR: Path
    VIDEO_DIR: Path
    PICTURE_DIR: Path

_PATH_OVERRIDES: dict[str, Path] = {}

_DERIVED_PATHS: dict[str, Callable[[types.ModuleType], Path]] = {
    "CONFIG_DIR": lambda m: m.PROJECT_ROOT / "config",
    # 纯运行态（会话/用户/头像/截图，.gitignore）
    "SESSION_CONFIG_DIR": lambda m: m.CONFIG_DIR / "session",
    "SESSION_PATH": lambda m: m.SESSION_CONFIG_DIR / "session.json",
    "BATCH_CONFIG_PATH": lambda m: m.SESSION_CONFIG_DIR / "batch.json",
    # 全局任务参数文档（账户级同步文档，见 core/sync/core_documents.py）
    "WORKFLOW_CONFIG_PATH": lambda m: m.SESSION_CONFIG_DIR / "workflow.json",
    "USERS_DIR": lambda m: m.SESSION_CONFIG_DIR / "users",
    "AVATARS_DIR": lambda m: m.SESSION_CONFIG_DIR / "avatars",
    # 工作流产出（结果 JSON）：与任务日志（logs/daily）、批量报告（logs/batch）、
    # 调律说明（logs/tuning）同根，同一次运行的产出与日志落在同一目录树。
    "OUTPUT_DIR": lambda m: m.PROJECT_ROOT / "logs" / "output",
    # 用户采集产出（录屏/截屏，与场景布局截图、工作流产出分开）
    "DATA_DIR": lambda m: m.PROJECT_ROOT / "data",
    "CAPTURE_DIR": lambda m: m.DATA_DIR / "capture",
    "VIDEO_DIR": lambda m: m.CAPTURE_DIR / "video",
    "PICTURE_DIR": lambda m: m.CAPTURE_DIR / "picture",
}


def _make_derived_path_property(name: str) -> property:
    derive = _DERIVED_PATHS[name]

    def _get(self: types.ModuleType) -> Path:
        override = _PATH_OVERRIDES.get(name)
        return override if override is not None else derive(self)

    def _set(self: types.ModuleType, value: Path) -> None:
        if value == derive(self):
            _PATH_OVERRIDES.pop(name, None)
        else:
            _PATH_OVERRIDES[name] = value

    def _delete(self: types.ModuleType) -> None:
        _PATH_OVERRIDES.pop(name, None)

    return property(_get, _set, _delete)


class _ConstantsModule(types.ModuleType):
    """支持动态级联派生与 monkeypatch 干净回滚的常量模块类。"""

    CONFIG_DIR = _make_derived_path_property("CONFIG_DIR")
    SESSION_CONFIG_DIR = _make_derived_path_property("SESSION_CONFIG_DIR")
    SESSION_PATH = _make_derived_path_property("SESSION_PATH")
    BATCH_CONFIG_PATH = _make_derived_path_property("BATCH_CONFIG_PATH")
    WORKFLOW_CONFIG_PATH = _make_derived_path_property("WORKFLOW_CONFIG_PATH")
    USERS_DIR = _make_derived_path_property("USERS_DIR")
    AVATARS_DIR = _make_derived_path_property("AVATARS_DIR")
    OUTPUT_DIR = _make_derived_path_property("OUTPUT_DIR")
    DATA_DIR = _make_derived_path_property("DATA_DIR")
    CAPTURE_DIR = _make_derived_path_property("CAPTURE_DIR")
    VIDEO_DIR = _make_derived_path_property("VIDEO_DIR")
    PICTURE_DIR = _make_derived_path_property("PICTURE_DIR")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_DERIVED_PATHS))


sys.modules[__name__].__class__ = _ConstantsModule

# 延迟参数与输入模拟参数已拆分到 config.py 的 delay_params / InputSimConfig，
# 由 app.yaml 统一加载，不再在此处定义默认值
