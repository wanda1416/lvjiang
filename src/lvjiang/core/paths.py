"""客户端目录关系的唯一声明处，不导入配置运行时。"""
from pathlib import Path

from .. import constants

# 声明相对目录而非 import 时解析的绝对目录；集中修改挂载位置也由此完成。
CONFIG_SUBDIRECTORIES: dict[str, Path] = {
    "system": Path("system"),
    "local": Path("local"),
    "updates": Path("updates"),
    "i18n": Path("i18n"),
}

#: session 下存放可重建派生物的目录名；整目录可随时删除。
CACHE_SUBDIR = "_cache"

#: session 根下由宿主保留的子目录/保留名，禁止第三方插件用作 plugin id。
RESERVED_PLUGIN_SESSION_IDS: frozenset[str] = frozenset({
    "users",
    "avatars",
    "screenshots",
    "feedback",
    "core",
    "system",
    "local",
    "session",
    "plugins",
    "logs",
    "cache",
    "tmp",
})


def config_directory(root: Path | None = None) -> Path:
    """客户端默认配置根，或显式安装实例的配置根。"""
    if root is None or root.resolve() == constants.PROJECT_ROOT.resolve():
        return constants.CONFIG_DIR
    return root / "config"


def _config_directory(config: Path | None, name: str) -> Path:
    if config is None or config.resolve() == constants.CONFIG_DIR.resolve():
        return constants.CONFIG_DIR / CONFIG_SUBDIRECTORIES[name]
    # 显式隔离实例不继承默认实例的绝对挂载位置。
    return config / name


def get_config_system_dir(config: Path | None = None) -> Path:
    return _config_directory(config, "system")


def get_config_local_dir(config: Path | None = None) -> Path:
    return _config_directory(config, "local")


def get_config_updates_dir(config: Path | None = None) -> Path:
    return _config_directory(config, "updates")


def get_config_i18n_dir(config: Path | None = None) -> Path:
    return _config_directory(config, "i18n")


def data_directory(root: Path | None = None) -> Path:
    if root is None or root.resolve() == constants.PROJECT_ROOT.resolve():
        return constants.DATA_DIR
    return root / "data"


def session_directory(config: Path | None = None) -> Path:
    """默认使用客户端 session；隔离实例、打包和手机同步可指定配置根。"""
    if config is None or config.resolve() == constants.CONFIG_DIR.resolve():
        return constants.SESSION_CONFIG_DIR
    return config / "session"


def cache_directory(config: Path | None = None, *parts: str) -> Path:
    """客户端缓存根 ``config/session/_cache``：只放可重建的派生文件。

    整目录随时可以删除，删了只影响下次多一次下载或重建；所以这里不放锁、不放
    备份，也不放任何用户数据的唯一副本。session 仓的 ``_*/`` 已忽略它。路径按
    调用时解析，隔离实例与测试自然跟随，不要在 import 期取常量。
    """
    root = session_directory(config) / CACHE_SUBDIR
    return root.joinpath(*parts) if parts else root
def _validate_plugin_session_id(plugin_id: str) -> str:
    pid = str(plugin_id or "").strip()
    if (
        not pid
        or not pid.isascii()
        or not pid.isidentifier()
        or pid.startswith("_")
        or pid in RESERVED_PLUGIN_SESSION_IDS
    ):
        raise ValueError(f"非法的插件会话目录 id: {plugin_id!r}")
    return pid


def plugin_session_dir(
    plugin_id: str,
    config: Path | None = None,
    *,
    ensure: bool = False,
) -> Path:
    """插件私有会话与运行态目录 ``config/session/<plugin_id>/``。

    所有插件的自有配置、状态与数据库统一落在此目录下，与 ``config/system/<id>/``、
    ``config/local/<id>/`` 保持三层同名对称；不影响插件继续通过公共接口读写
    ``users/``、``profile``、``ConfigResolver`` 等宿主共享数据。
    """
    pid = _validate_plugin_session_id(plugin_id)
    path = session_directory(config) / pid
    if ensure:
        path.mkdir(parents=True, exist_ok=True)
    return path


def plugin_cache_dir(
    plugin_id: str,
    config: Path | None = None,
    *parts: str,
    ensure: bool = False,
) -> Path:
    """插件可重建缓存目录 ``config/session/_cache/plugins/<plugin_id>/...``。"""
    pid = _validate_plugin_session_id(plugin_id)
    path = cache_directory(config, "plugins", pid, *parts)
    if ensure:
        path.mkdir(parents=True, exist_ok=True)
    return path
