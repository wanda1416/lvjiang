"""通用引擎启动入口。

用法：
    python -m lvjiang                 # 纯通用（场景编辑 + 识别测试）
    python -m lvjiang -reg yysls      # 通用 + 燕云插件
    python -m lvjiang -reg a -reg b   # 通用 + 多个插件

本模块职责：
1. 锁定 DPI 感知（Windows）
2. 配置 loguru / logging（含 logs/ 文件落盘）
3. 安装崩溃防护（logs/crashes/）
4. 解析命令行参数（-reg）
5. 按顺序加载插件并注册 hooks
6. 调用 run_app() 启动 GUI
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from typing import TYPE_CHECKING

from loguru import logger

from lvjiang.constants import PROJECT_ROOT

if TYPE_CHECKING:
    from loguru import Record

from .i18n import tr


def _configure_dpi() -> None:
    """Windows 下锁定 DPI 感知为 Per-Monitor v2，避免截图坐标偏移。

    必须在任何 import 之前调用，否则 pyautogui/mss 等模块可能在
    QApplication 之前调用 SetProcessDPIAware() 把进程钉死为 System 级别，
    导致 GetWindowRect（窗口定位）与 mss.grab（截图）坐标系错位。
    """
    import ctypes
    try:
        user32 = ctypes.windll.user32
        user32.SetProcessDpiAwarenessContext.restype = ctypes.c_bool
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):  # PER_MONITOR_AWARE_V2
            return
    except (AttributeError, OSError):
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # 回退：Windows 8.1 Per-Monitor v1
    except (AttributeError, OSError):
        pass


class _InterceptHandler(logging.Handler):
    """把残余的标准库 logging 记录转发给 loguru。

    源码内的模块已统一直连 loguru；这条转发为仍在标准 logging 上发日志的
    第三方库兜底，保证它们同样落到 ``logs/``，事后可复盘。
    """

    def emit(self, record: logging.LogRecord) -> None:
        from loguru import logger

        try:
            level: str | int = logger.level(record.levelname).name
        except ValueError:  # 自定义 level 不在 loguru 级别表里
            level = record.levelno

        # 直接用 logging record 自带的调用点覆盖 loguru 的 {name}/{function}/{line}。
        # 不用 opt(depth=...)：回溯层数随 Python 版本变化，写死后会把调用方显示成
        # logging 内部（实测为 ``logging:callHandlers``）。
        def override_callsite(entry: Record) -> None:
            entry["name"] = record.name
            entry["function"] = record.funcName
            entry["line"] = record.lineno

        logger.patch(override_callsite).opt(exception=record.exc_info).log(
            level, record.getMessage()
        )


def _configure_logging(console_level: str = "DEBUG") -> None:
    """配置 loguru（控制台 + logs/ 落盘），标准库 logging 转发到 loguru。

    落盘文件按天命名 ``logs/lvjiang_YYYY-MM-DD.log``；午夜（00:00）换新文件。
    启动时把仍在 7 天保留期内的更早日志归入 ``logs/logs/YYYY-MM/``，再早的删除。
    归档目录不在 FileSink 的文件名模式里，保留期由归档自己执行。

    ``console_level`` 只影响 stderr；文件始终 DEBUG，命令行 ``--quiet`` 用它压控制台。
    """
    from loguru import logger

    logger.remove()  # 移除默认 handler
    logger.add(
        sys.stderr,
        format="<green>{time:HH:mm:ss}</green> | <level>{level:<7}</level> | {message}",
        level=console_level,
    )
    logger.add(
        str(PROJECT_ROOT / "logs" / "lvjiang_{time:YYYY-MM-DD}.log"),
        # 用午夜对齐而不是 "1 day"：后者按「创建满 24 小时」轮转，会让文件名与
        # 内容所属日期错位（例如 08 号文件里混进 09 号上午），归档时按名搬错。
        rotation="00:00",
        encoding="utf-8",
        level="DEBUG",
        enqueue=True,  # 异步写入，防止进程崩溃时缓冲丢失
    )
    # 第三方库仍可能走标准 logging；转发给 loguru 使其同样落 logs/ 文件。
    logging.basicConfig(
        handlers=[_InterceptHandler()],
        level=logging.INFO,
        force=True,
    )


def _archive_old_logs() -> None:
    """归入 7 天内的历史日志，并删除更早的主日志（只在启动时做一次）。"""
    from loguru import logger

    from .core.log_files import archive_old_logs

    logs_dir = PROJECT_ROOT / "logs"
    try:
        archived = archive_old_logs(logs_dir)
    except OSError as e:  # 归档失败不能挡住启动，当天日志照常写入
        logger.warning(f"[logs] 历史日志归档失败: {e}")
        return
    if archived:
        logger.info(f"[logs] 已归档 {len(archived)} 份历史日志到 {logs_dir / 'logs'}")


def _parse_adb_port(raw: str) -> int:
    try:
        port = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"无效的 ADB 端口: {raw!r}") from exc
    if not (1024 <= port <= 65535):
        raise argparse.ArgumentTypeError(f"ADB 端口必须在 1024-65535 之间: {port}")
    return port


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="lvjiang",
        description=tr("通用视觉 RPA 引擎（支持插件扩展）"),
    )
    parser.add_argument(
        "--read-only", action="store_true", help=tr(
            "不注册全局热键（留给另一实例）；不启动 MCP 服务"),
    )
    parser.add_argument(
        "-reg",
        "--register",
        action="append",
        dest="apps",
        metavar="APP",
        help=tr("注册并加载插件：NAME（内置或 plugins/）或 NAME@PATH（任意目录）；可多次使用"),
    )
    parser.add_argument(
        "--all",
        "--all-plugins",
        action="store_true",
        dest="all_plugins",
        help=tr("额外加载内置插件与 plugins/ 默认目录中的全部插件，无需逐个 -reg"),
    )
    parser.add_argument(
        "--headless-server",
        action="store_true",
        dest="headless_server",
        help=tr("无界面启动本地控制面服务（供薄壳 lvjiang-cli 提交任务）"),
    )
    parser.add_argument(
        "--idle-exit",
        type=float,
        default=30.0,
        dest="idle_exit",
        help=tr("无头服务空闲退出秒数（0 表示跑完首单即退，负数表示常驻，默认 30）"),
    )
    parser.add_argument(
        "--adb-server-port",
        type=_parse_adb_port,
        default=None,
        dest="adb_server_port",
        metavar="PORT",
        help=tr("指定 ADB 服务端口（1024-65535，默认 5037；等价于设置 ANDROID_ADB_SERVER_PORT）"),
    )
    return parser.parse_args(argv)


def _bootstrap(
    args: argparse.Namespace, *, console_level: str = "DEBUG", recover: bool = True,
) -> list:
    """GUI 与命令行共用的启动序列（不含 Qt）。

    ``recover`` 为 False 时只读查询（``list`` / ``schema``）不碰配置目录。
    """
    import atexit

    from .core.access import close_instance, initialize_instance
    # --read-only 直接声明只读：不参与抢占，把实例锁留给真正要干活的实例
    initialize_instance(
        PROJECT_ROOT, readonly=bool(getattr(args, "read_only", False)))
    atexit.register(close_instance)
    _configure_dpi()
    _configure_logging(console_level)
    _archive_old_logs()
    adb_port = getattr(args, "adb_server_port", None)
    if adb_port is not None:
        os.environ["ANDROID_ADB_SERVER_PORT"] = str(adb_port)
        logger.info("使用命令行指定的 ADB 服务端口: {}", adb_port)
    from .core.config.interface import initialize_state_stores
    initialize_state_stores()

    # 插件会在 QApplication 创建前加载；先初始化文本翻译，避免插件 hooks
    # 和模块级显示标签永远按默认中文固化。run_app 会在 QApplication 创建后
    # 再初始化一次，以安装 Qt 自带控件的翻译器。
    from .core.config import get_session_store, save_settings
    from .workflows.profile_triggers import install_profile_trigger_executor
    install_profile_trigger_executor()
    from .i18n import configure_language_storage, init_i18n, load_app_i18n
    configure_language_storage(
        loader=lambda: str(
            get_session_store().get_node("settings", {}).get("language", "zh_CN")
        ),
        saver=lambda lang: save_settings({"language": lang}),
    )
    init_i18n()

    # 崩溃防护：必须在所有 C 扩展（mss 等）加载之前安装
    from lvjiang.core.crash_handler import install as install_crash_handler
    install_crash_handler()

    # 延迟导入 PyQt6 / 内部模块，确保 logging 先配置好
    from lvjiang.runtime.plugins import (
        app_name,
        load_app,
        load_config_policies,
        register_hooks,
        resolve_app_specs,
    )

    # -reg 保持出现顺序；--all-plugins 追加内置与 plugins/ 目录扫描结果。
    app_specs = resolve_app_specs(
        getattr(args, "apps", None) or (),
        all_plugins=bool(getattr(args, "all_plugins", False)))

    for spec in app_specs:
        load_app_i18n(app_name(spec))
    load_config_policies(app_specs)

    # 回滚未完成事务，并按已保存开关安装公开包和会员包。
    # 必须发生在加载插件和场景注册表之前。网络失败保留当前磁盘配置。
    if recover:
        try:
            from lvjiang.core.config.remote import prepare_startup_configuration
            prepare_startup_configuration()
        except Exception:  # noqa: BLE001
            logger.exception("应用在线配置失败，本次使用现有配置")

    hooks_list = []
    for spec in app_specs:
        logger.info("加载插件: {}", spec)
        load_app_i18n(app_name(spec))
        hooks = load_app(spec)
        register_hooks(hooks)
        hooks_list.append(hooks)
    return hooks_list


def _query_bootstrap(
    args: argparse.Namespace, *, console_level: str = "DEBUG", recover: bool = True,
) -> list:
    """--list 纯查询入口：跳过插件、崩溃防护、日志与实例锁装配。

    脚本发现（``discover_scripts``）只依赖配置解析器的懒初始化，不需要任何
    插件注册；不加载插件时 class 脚本（自动调律/自动采集）不在查询范围，
    命令行本就不能执行它们。因此直接返回空 hooks，让 ``--list`` 最高优先级
    输出，不打印插件加载等 INFO 噪音。
    """
    return []


def _dry_run_bootstrap(
    args: argparse.Namespace, *, console_level: str = "DEBUG", recover: bool = True,
) -> list:
    """--exec --dry-run 静态校验：强制只读且跳过在线配置安装，绝不抢 GUI 主实例锁。"""
    del recover
    args.read_only = True
    return _bootstrap(args, console_level=console_level, recover=False)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in {"list", "run", "batch", "status", "stop", "flow"}:
        from . import cli_client
        return cli_client.main(argv)

    if "--list" in argv:
        from .runtime.task_cli import cli_main
        return cli_main(argv, bootstrap=_query_bootstrap)

    if "--exec" in argv:
        if "--dry-run" in argv:
            from .runtime.task_cli import cli_main
            return cli_main(argv, bootstrap=_dry_run_bootstrap)
        from . import cli_client
        return cli_client.main(argv)

    args = _parse_args(argv)
    if args.headless_server:
        return _run_headless_server(args)

    hooks_list = _bootstrap(args)

    # run_app 的导入必须排在插件加载之后：`import lvjiang.app` 会连带导入
    # MainWindow → PyQt6 / scene_registry / core.recognizers，其中场景注册表
    # 在模块导入时就会构造一次（第一遍「已加载场景」）。把它放在插件循环前，
    # 会让场景加载和识别器注册都先于插件发生，违背「插件优先」与「延迟导入
    # PyQt6」的约定。
    from .app import run_app
    return run_app(hooks_list)


def _run_headless_server(args: argparse.Namespace) -> int:
    """无 Qt 启动独立本地控制面（供 CLI 提交任务，绝不抢占 GUI 主实例锁）。"""
    import signal

    # 无头服务永远以只读实例身份运行：不抢 instance.lock（绝不把用户新开的 GUI 挤成只读），
    # 也不在 GUI 运行期间替换在线配置。自身单例由独立的 control.lock 保证。
    args.read_only = True
    hooks_list = _bootstrap(args, recover=False)
    import lvjiang.core.layout.references  # noqa: F401

    from .core.access import control_server_lease
    from .core.config.content import rebuild_content
    from .core.config.content_split import prepare_content_split
    from .core.config.resolver import get_resolver
    from .core.scene.registry import initialize_scene_registry
    from .runtime.control import (
        get_active_control_server,
        start_control_server,
        stop_control_server,
    )
    from .runtime.control.runner import resolve_target_lane_key
    from .runtime.plugins import register_config_policies

    ctrl_lease = control_server_lease(PROJECT_ROOT)
    if not ctrl_lease.acquire():
        logger.info("[headless] 已有无头控制面运行中，当前进程退出")
        return 0

    try:
        for hooks in hooks_list:
            register_config_policies(hooks)
        resolver = get_resolver()
        prepare_content_split(resolver)
        rebuild_content(resolver)
        initialize_scene_registry()

        start_control_server(
            mode="headless",
            idle_exit=float(args.idle_exit),
            lane_key_resolver=resolve_target_lane_key,
        )
        srv = get_active_control_server()
        assert srv is not None

        def _handle_sig(_signum, _frame):
            srv.shutdown_event.set()

        for sig in (signal.SIGINT, getattr(signal, "SIGTERM", None)):
            if sig is not None:
                try:
                    signal.signal(sig, _handle_sig)
                except (OSError, ValueError):
                    pass

        try:
            while not srv.shutdown_event.wait(0.5):
                pass
        finally:
            stop_control_server()
    finally:
        ctrl_lease.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
