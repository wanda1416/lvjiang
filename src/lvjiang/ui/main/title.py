"""主窗口标题统一合成器。"""
from __future__ import annotations

from collections.abc import Sequence

from ...i18n import current_language
from ...runtime.plugins.contracts import WindowBranding
from .title_marks import mark_title

DEFAULT_TITLE_ZH = "律匠"
DEFAULT_TITLE_OTHER = "lvjiang"


def _resolve_base_title() -> str:
    return DEFAULT_TITLE_ZH if current_language().startswith("zh") else DEFAULT_TITLE_OTHER


def _resolve_version(version: str | None) -> str:
    if version is not None:
        return version
    try:
        from ..._version import __version__

        return str(__version__ or "")
    except Exception:  # noqa: BLE001
        return ""


def compose_window_title(
    brandings: Sequence[WindowBranding] = (),
    *,
    version: str | None = None,
    readonly: bool = False,
    elevated: bool = False,
) -> str:
    """合成最终主窗口标题（固定为 律匠 / lvjiang，不再受插件 branding 覆写）。"""
    del brandings
    base = _resolve_base_title()

    resolved_version = _resolve_version(version)
    if (
        resolved_version
        and resolved_version != "0.0.0.dev0"
        and not base.endswith(f" v{resolved_version}")
    ):
        base = f"{base} v{resolved_version}"

    if readonly and not base.endswith(" [只读实例]"):
        base = f"{base} [只读实例]"

    if elevated:
        base = mark_title(base, True)
    return base
