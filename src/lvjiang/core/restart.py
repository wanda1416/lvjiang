"""应用原地重启状态与子进程拉起工具（无 UI/PyQt6 依赖）。"""
from __future__ import annotations

import sys

from .platforms import clean_subprocess_env

_restart_requested = False


def request_application_restart() -> None:
    """标记当前事件循环退出后自动原地重启应用。"""
    global _restart_requested
    _restart_requested = True


def cancel_application_restart() -> None:
    """取消已登记的原地重启（例如主窗口因任务运行中拒绝关闭）。"""
    global _restart_requested
    _restart_requested = False


def is_restart_requested() -> bool:
    """返回是否已登记退出后原地重启。"""
    return _restart_requested


def consume_restart_request() -> bool:
    """读取并清除重启标记；若已请求重启则返回 True。"""
    global _restart_requested
    requested = _restart_requested
    _restart_requested = False
    return requested


def build_restart_command() -> list[str]:
    """构造原地重启命令，兼容 PyInstaller 发行版与源码运行。"""
    if getattr(sys, "frozen", False):
        return [sys.executable, *sys.argv[1:]]
    return [sys.executable, "-m", "lvjiang", *sys.argv[1:]]


def build_restart_env() -> dict[str, str]:
    """清理 PyInstaller 注入的环境变量，防止子进程继承旧 bootloader 状态。"""
    return clean_subprocess_env()


def spawn_restarted_process():
    """在单实例锁释放后以分离进程模式拉起新实例。"""
    import subprocess

    cmd = build_restart_command()
    env = build_restart_env()
    kwargs: dict = {
        "env": env,
        "close_fds": True,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = (
            subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
        )
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(cmd, **kwargs)
