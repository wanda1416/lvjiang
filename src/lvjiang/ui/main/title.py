"""主窗口标题统一合成器。"""
from __future__ import annotations

from collections.abc import Sequence

from ...i18n import tr
from ...runtime.plugins.contracts import WindowBranding
from .title_marks import mark_title

DEFAULT_TITLE_KEY = "律匠 - 通用视觉 RPA 引擎"


def _resolve_version(version: str | None) -> str:
    if version is not None:
        return version
    try:
        from ..._version import __version__

        return str(__version__ or "")
    except Exception:  # noqa: BLE001
        return ""


def compose_window_title(
    brandings: Sequence[WindowBranding],
    *,
    version: str | None = None,
    readonly: bool = False,
    elevated: bool = False,
) -> str:
    """根据插件品牌声明、版本号与进程状态标记合成最终主窗口标题。"""
    if not brandings:
        base = tr(DEFAULT_TITLE_KEY)
        include_version = True
    else:
        max_priority = max(item.priority for item in brandings)
        top = [item for item in brandings if item.priority == max_priority]
        unique_titles = list(dict.fromkeys(item.title for item in top if item.title))
        if len(unique_titles) <= 1:
            winner = top[0]
            base = tr(winner.title) if winner.title else tr(DEFAULT_TITLE_KEY)
            include_version = winner.include_version
        else:
            parts = [
                tr(item.short_name or item.title)
                for item in top
                if (item.short_name or item.title)
            ]
            base = f"{tr('律匠')} - {' / '.join(parts)}"
            include_version = True

    resolved_version = _resolve_version(version)
    if (
        include_version
        and resolved_version
        and resolved_version != "0.0.0.dev0"
        and not base.endswith(f" v{resolved_version}")
    ):
        base = f"{base} v{resolved_version}"

    if readonly and not base.endswith(" [只读实例]"):
        base = f"{base} [只读实例]"

    if elevated:
        base = mark_title(base, True)
    return base
