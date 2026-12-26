"""主窗口标题统一规则：中文为 律匠，其余语言为 lvjiang，且不受插件 branding 覆写。"""
from __future__ import annotations

import pytest

from lvjiang.runtime.plugins.contracts import WindowBranding
from lvjiang.ui.main.title import compose_window_title


@pytest.mark.parametrize(
    ("lang", "expected"),
    [
        ("zh_CN", "律匠 v1.2.3"),
        ("zh_TW", "律匠 v1.2.3"),
        ("en_US", "lvjiang v1.2.3"),
        ("ja_JP", "lvjiang v1.2.3"),
        ("ko_KR", "lvjiang v1.2.3"),
    ],
)
def test_compose_window_title_ignores_plugin_brandings(monkeypatch, lang, expected):
    monkeypatch.setattr("lvjiang.ui.main.title.current_language", lambda: lang)
    title = compose_window_title(
        [WindowBranding(title="某插件自定义标题", priority=100)],
        version="1.2.3",
    )
    assert title == expected


def test_compose_window_title_preserves_readonly_suffix(monkeypatch):
    monkeypatch.setattr("lvjiang.ui.main.title.current_language", lambda: "zh_CN")
    title = compose_window_title(version="1.2.3", readonly=True)
    assert title == "律匠 v1.2.3 [只读实例]"
