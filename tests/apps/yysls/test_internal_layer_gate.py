"""燕云插件内部分层门禁：禁止基础配置层与游戏配置面板反向依赖上层调律/评估/配装模块。"""
from __future__ import annotations

from pathlib import Path

from tests.test_architecture_gate import (
    PACKAGE_ROOT,
    REPO_ROOT,
    _all_imported_targets,
    _matches_prefix,
)


def test_yysls_internal_layer_boundaries() -> None:
    yysls_root = PACKAGE_ROOT / "apps" / "yysls"
    rules: tuple[tuple[Path, tuple[str, ...], str], ...] = (
        (
            yysls_root / "core" / "config",
            (
                "lvjiang.apps.yysls_tuning.core.tuning_rules",
                "lvjiang.apps.yysls_tuning.core.evaluator",
                "lvjiang.apps.yysls.core.loadout",
                "lvjiang.apps.yysls.core.graduation",
            ),
            "yysls.core.config 不得反向依赖上层业务（tuning_rules/evaluator/loadout/graduation）",
        ),
        (
            yysls_root / "ui" / "game_settings",
            ("lvjiang.apps.yysls_tuning.ui.tune_settings",),
            "yysls.ui.game_settings 不得反向依赖 yysls.ui.tune_settings（公共词条选择器请使用 yysls.ui.affix_picker）",
        ),
    )

    offenders: list[str] = []
    for folder, forbidden, reason in rules:
        if not folder.is_dir():
            continue
        for path in sorted(folder.rglob("*.py")):
            hits = sorted(
                target
                for target in _all_imported_targets(path)
                if _matches_prefix(target, forbidden)
            )
            if hits:
                rel = path.relative_to(REPO_ROOT).as_posix()
                offenders.append(f"{rel}: {', '.join(hits)}（{reason}）")

    assert not offenders, "检测到 yysls 内部反向依赖违规:\n" + "\n".join(offenders)
