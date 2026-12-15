"""统一窗口标题合成器回归测试。"""
from __future__ import annotations

from lvjiang import i18n
from lvjiang.runtime.plugins import WindowBranding
from lvjiang.ui.main.title import compose_window_title


def test_compose_window_title_default_and_dev_version():
    assert compose_window_title((), version="0.15.28") == "律匠 - 通用视觉 RPA 引擎 v0.15.28"
    assert compose_window_title((), version="0.0.0.dev0") == "律匠 - 通用视觉 RPA 引擎"


def test_compose_window_title_priority_and_tie_breaking():
    low = WindowBranding(title="律匠 - 低优先级工具", priority=10, short_name="工具A")
    high = WindowBranding(title="律匠 - 高优先级工具", priority=100, short_name="工具B")
    assert compose_window_title([low, high], version="1.2.3") == "律匠 - 高优先级工具 v1.2.3"

    peer = WindowBranding(title="律匠 - 同级工具", priority=100, short_name="工具C")
    assert (
        compose_window_title([high, peer], version="1.2.3")
        == "律匠 - 工具B / 工具C v1.2.3"
    )


def test_compose_window_title_translates_and_marks_readonly_and_elevated(monkeypatch):
    monkeypatch.setitem(i18n._translations, "律匠 - 专属工具", "Lvjiang - Custom")
    monkeypatch.setattr(i18n, "_current_language", "en_US")

    branding = WindowBranding(title="律匠 - 专属工具", priority=100)
    assert (
        compose_window_title([branding], version="2.0.0", readonly=True, elevated=True)
        == "Lvjiang - Custom v2.0.0 [只读实例]（管理员）"
    )


def test_compose_window_title_respects_legacy_embedded_version():
    legacy = WindowBranding(
        title="律匠 - 旧插件标题 v0.9.0",
        priority=0,
        include_version=False,
    )
    assert compose_window_title([legacy], version="0.15.28") == "律匠 - 旧插件标题 v0.9.0"
