"""yysls 插件内部分层方向门禁。

按主框架 ``core ← workflows ← runtime ← ui ← apps`` 的单向依赖口径约束插件内部：

- ``core``：不得依赖插件 ``workflows`` / ``runtime`` / ``ui``、宿主 ``lvjiang.workflows`` /
  ``lvjiang.runtime``（``lvjiang.runtime.plugins`` 是插件数据目录公开入口，除外）、
  ``lvjiang.ui`` 与 ``PyQt6``；
- ``workflows``：不得依赖插件 ``runtime`` / ``ui``、宿主 ``lvjiang.runtime`` /
  ``lvjiang.ui`` 与 ``PyQt6``；
- ``runtime``：不得依赖插件 ``ui``、宿主 ``lvjiang.ui`` 与 ``PyQt6``；
- ``ui``：不得回指宿主装配入口 ``lvjiang.app``；
- 任何层都不得依赖 ``lvjiang.app``。

允许跨层向下依赖（如 ui 直接调用 workflows 的启动契约），不要求逐层经过。
"""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

from tests.source_scan import parsed, source_files

REPO_ROOT = Path(__file__).resolve().parents[3]
SRC_ROOT = REPO_ROOT / "src"
YYSLS_ROOT = SRC_ROOT / "lvjiang" / "apps" / "yysls"
PLUGIN_PREFIX = "lvjiang.apps.yysls."


def _module_name(path: Path) -> str:
    parts = list(path.relative_to(SRC_ROOT).with_suffix("").parts)
    if parts[-1] == "__init__":
        return ".".join(parts[:-1])
    return ".".join(parts)


def _matches(target: str, prefix: str) -> bool:
    return target == prefix or target.startswith(prefix + ".")


def _imported_targets(path: Path) -> set[str]:
    tree = parsed(path)
    assert tree is not None, f"语法错误：{path}"
    targets: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            targets.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parts = path.relative_to(SRC_ROOT).with_suffix("").parts
                pkg = ".".join(parts[:-1])
                base = importlib.util.resolve_name("." * node.level + base, pkg)
            if base:
                targets.add(base)
            targets.update(f"{base}.{alias.name}" if base else alias.name for alias in node.names)
        elif isinstance(node, ast.Call):
            func = node.func
            dynamic = (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id == "importlib"
                and func.attr == "import_module"
            ) or (isinstance(func, ast.Name) and func.id in {"import_module", "__import__"})
            if dynamic and node.args:
                first = node.args[0]
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    targets.add(first.value)
    return targets


def _plugin_files() -> list[Path]:
    return [
        path for path in source_files()
        if path == YYSLS_ROOT or YYSLS_ROOT in path.parents
    ]


def test_yysls_layer_dependency_boundaries() -> None:
    offenders: list[str] = []
    for path in _plugin_files():
        module = _module_name(path)
        if not module.startswith(PLUGIN_PREFIX):
            continue
        layer = module[len(PLUGIN_PREFIX):].split(".", 1)[0]
        for target in sorted(_imported_targets(path)):
            if _matches(target, "lvjiang.app"):
                offenders.append(f"{module} -> {target} ({layer}: 回指装配入口)")
            if layer == "core":
                if (
                    _matches(target, "PyQt6")
                    or _matches(target, PLUGIN_PREFIX + "workflows")
                    or _matches(target, PLUGIN_PREFIX + "runtime")
                    or _matches(target, PLUGIN_PREFIX + "ui")
                    or _matches(target, "lvjiang.workflows")
                    or _matches(target, "lvjiang.ui")
                    or (
                        _matches(target, "lvjiang.runtime")
                        and not _matches(target, "lvjiang.runtime.plugins")
                    )
                ):
                    offenders.append(f"{module} -> {target} (core)")
            elif layer == "workflows":
                if (
                    _matches(target, "PyQt6")
                    or _matches(target, PLUGIN_PREFIX + "runtime")
                    or _matches(target, PLUGIN_PREFIX + "ui")
                    or _matches(target, "lvjiang.runtime")
                    or _matches(target, "lvjiang.ui")
                ):
                    offenders.append(f"{module} -> {target} (workflows)")
            elif layer == "runtime":
                if (
                    _matches(target, "PyQt6")
                    or _matches(target, PLUGIN_PREFIX + "ui")
                    or _matches(target, "lvjiang.ui")
                ):
                    offenders.append(f"{module} -> {target} (runtime)")
    assert not offenders, "yysls 插件分层依赖边界违规:\n" + "\n".join(offenders)


def test_yysls_gate_catches_known_shapes(tmp_path: Path) -> None:
    root = tmp_path / "src"
    sample = root / "lvjiang" / "apps" / "yysls" / "core" / "probe.py"
    sample.parent.mkdir(parents=True)
    sample.write_text(
        "from PyQt6.QtCore import QObject\n"
        "from lvjiang.apps.yysls.runtime.assembly import lifecycle\n"
        "import importlib\n"
        "importlib.import_module('lvjiang.apps.yysls_tuning.ui.tuning')\n",
        encoding="utf-8",
    )
    targets = _imported_targets(sample)
    assert "PyQt6.QtCore" in targets
    assert "lvjiang.apps.yysls.runtime.assembly.lifecycle" in targets
    assert "lvjiang.apps.yysls_tuning.ui.tuning" in targets
