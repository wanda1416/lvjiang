"""界面语言的"随包分发"契约。

真实事故：0.15.11 的安装包里根本没有 `config/i18n`，`available_languages()`
按目录扫描后静默退化成"只有简体中文"，用户只能在语言下拉框里看到中文。
翻译文件本身没问题，是打包清单漏了它。
"""

from __future__ import annotations

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
I18N_DIR = PROJECT_ROOT / "config" / "i18n"


def test_package_script_ships_config_i18n(tmp_path, monkeypatch):
    """打包脚本必须把 config\\i18n 复制到 exe 旁，否则语言下拉框没有英文。"""
    script = (PROJECT_ROOT / "packaging" / "package.bat").read_text(encoding="utf-8")
    assert "xcopy" in script
    assert "config\\i18n" in script
    assert "dist\\lvjiang\\config\\i18n" in script
