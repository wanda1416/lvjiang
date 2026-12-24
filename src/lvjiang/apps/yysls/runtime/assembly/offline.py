"""离线包会话文件声明：由插件装配入口提供给宿主离线打包器。"""
from __future__ import annotations

from ...core.config.session_node import DOCUMENT_FILES


def offline_session_files() -> tuple[str, ...]:
    """返回燕云需要随离线包打包的会话文档相对路径。"""
    return tuple(f"yysls/{name}" for name in DOCUMENT_FILES.values())
