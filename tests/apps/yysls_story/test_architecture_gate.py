"""yysls_story 插件内部分层方向门禁。"""
from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

from tests.source_scan import parsed, source_files

REPO_ROOT = Path(__file__).resolve().parents[3]
SRC_ROOT = REPO_ROOT / "src"
STORY_ROOT = SRC_ROOT / "lvjiang" / "apps" / "yysls_story"
PREFIX = "lvjiang.apps.yysls_story."


def _module_name(path: Path) -> str:
    parts = list(path.relative_to(SRC_ROOT).with_suffix("").parts)
    if parts[-1] == "__init__":
        return ".".join(parts[:-1])
    return ".".join(parts)


def _matches(target: str, prefix: str) -> bool:
    return target == prefix or target.startswith(prefix + ".")


def _targets(path: Path) -> set[str]:
    tree = parsed(path)
    assert tree is not None
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parts = path.relative_to(SRC_ROOT).with_suffix("").parts
                base = importlib.util.resolve_name("." * node.level + base, ".".join(parts[:-1]))
            if base:
                out.add(base)
            out.update(f"{base}.{alias.name}" if base else alias.name for alias in node.names)
    return out


def test_story_root_only_package_entry():
    root_files = sorted(
        p.name for p in STORY_ROOT.glob("*.py")
    )
    assert root_files == ["__init__.py"], f"根目录只允许包入口：{root_files}"


def test_story_layer_dependency_boundaries() -> None:
    offenders: list[str] = []
    for path in source_files():
        if path != STORY_ROOT and STORY_ROOT not in path.parents:
            continue
        module = _module_name(path)
        if not module.startswith(PREFIX):
            continue
        layer = module[len(PREFIX):].split(".", 1)[0]
        for target in sorted(_targets(path)):
            if _matches(target, "lvjiang.app"):
                offenders.append(f"{module} -> {target}")
            if layer == "core" and (
                _matches(target, "PyQt6")
                or _matches(target, PREFIX + "workflows")
                or _matches(target, PREFIX + "runtime")
                or _matches(target, PREFIX + "ui")
                or _matches(target, "lvjiang.workflows")
                or _matches(target, "lvjiang.runtime")
                or _matches(target, "lvjiang.ui")
            ):
                offenders.append(f"{module} -> {target} (core)")
            elif layer == "workflows" and (
                _matches(target, "PyQt6")
                or _matches(target, PREFIX + "runtime")
                or _matches(target, PREFIX + "ui")
                or _matches(target, "lvjiang.runtime")
                or _matches(target, "lvjiang.ui")
            ):
                offenders.append(f"{module} -> {target} (workflows)")
            elif layer == "runtime" and (
                _matches(target, "PyQt6")
                or _matches(target, PREFIX + "ui")
                or _matches(target, "lvjiang.ui")
            ):
                offenders.append(f"{module} -> {target} (runtime)")
    assert not offenders, "yysls_story 分层依赖边界违规:\n" + "\n".join(offenders)


def test_story_root_init_stays_qt_free():
    targets = _targets(STORY_ROOT / "__init__.py")
    assert not [t for t in targets if _matches(t, "PyQt6") or _matches(t, PREFIX + "ui")]
