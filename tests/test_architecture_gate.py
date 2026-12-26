"""源码架构边界与静态门禁防退化测试。

与 ``tests/test_app_dependency_gate.py`` 采用同样的只读 AST 扫描与棘轮机制：
1. 核心分层方向（严格单向 DAG：core ← workflows ← runtime ← ui ← apps）：
   - 全 ``core`` 不得依赖 ``workflows`` / ``runtime`` / ``ui`` / ``PyQt6`` / ``lvjiang.app``；
   - 全 ``workflows`` 不得依赖 ``runtime`` / ``ui`` / ``PyQt6`` / ``lvjiang.app``；
   - 全 ``runtime`` 不得依赖 ``ui`` / ``PyQt6`` / ``lvjiang.app``；
   - ``ui`` 不得回指 ``lvjiang.app``；``core.scene`` 不得回指 ``core.layout``。
2. 顶层 import 零环：排除 ``TYPE_CHECKING`` 分支与函数/类体内延迟导入后，全仓不得存在
   强连通分量（SCC）。
3. 三参数 ``getattr(self, "常量", default)`` 棘轮：只减不增，未列入目录零容忍。
4. ``pyproject.toml`` 类型门禁棘轮：``check_untyped_defs = true`` 全局启用，禁止新增
   ``attr-defined`` / ``has-type`` / ``annotation-unchecked`` 禁用，67 个存量 UI 豁免
   只减不增。
"""

from __future__ import annotations

import ast
import importlib.util
import tomllib
from collections import Counter
from pathlib import Path

from tests.source_scan import parsed, source_files

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
PACKAGE_ROOT = SRC_ROOT / "lvjiang"
PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"

THREE_ARG_GETATTR_SELF_RATCHET: dict[str, int] = {
    "ui/main": 251,
    "apps/yysls": 28,
    "apps/yysls_tuning": 17,
    "ui/scene_editor": 24,
    "workflows": 20,
    "ui/settings": 11,
    "ui/batch": 8,
    "ui/ocr": 8,
    "apps/script_editor": 8,
    "ui/profile": 6,
    "workflows/base": 5,
    "core/android": 2,
    "runtime/ondevice": 3,
    "ui/notices": 3,
    "ui/widgets": 3,
    "workflows/engine": 3,
    "core/scene": 1,
}

MAX_UNTYPED_APP_UI_COUNT = 30

UNTYPED_CORE_UI_RATCHET: frozenset[str] = frozenset({
    "lvjiang.ui.batch.batch_execution",
    "lvjiang.ui.main.adb_device_ops",
    "lvjiang.ui.main.capture_ops",
    "lvjiang.ui.main.menu_ops",
    "lvjiang.ui.main.run_android_recovery",
    "lvjiang.ui.main.run_control",
    "lvjiang.ui.main.run_selectors",
    "lvjiang.ui.main.startup_ops",
    "lvjiang.ui.main.tray_ops",
    "lvjiang.ui.main.ui_state",
    "lvjiang.ui.main.window",
    "lvjiang.ui.map_manager.poi_canvas",
    "lvjiang.ui.notices.my_feedback_dialog",
    "lvjiang.ui.ocr.dialog",
    "lvjiang.ui.profile.settings_dialog",
    "lvjiang.ui.profile.tab",
    "lvjiang.ui.profile.user_info",
    "lvjiang.ui.reference.browser_panel",
    "lvjiang.ui.reference.dialog",
    "lvjiang.ui.reference.meta_schema_panel",
    "lvjiang.ui.scene_editor.canvas_interaction",
    "lvjiang.ui.scene_editor.dialog",
    "lvjiang.ui.scene_editor.layout_ops",
    "lvjiang.ui.scene_editor.recognition_ops",
    "lvjiang.ui.scene_editor.scene_ops",
    "lvjiang.ui.scene_editor.scene_panel_editor",
    "lvjiang.ui.scene_editor.scene_poi_panel",
    "lvjiang.ui.scene_editor.scene_reference_editor",
    "lvjiang.ui.scene_editor.scene_region_panel",
    "lvjiang.ui.scene_editor.scene_tab",
    "lvjiang.ui.scene_editor.scene_view_dialog",
    "lvjiang.ui.scene_editor.screenshot_dialog",
    "lvjiang.ui.scene_editor.script_ops",
    "lvjiang.ui.settings.dialog",
    "lvjiang.ui.users.account_dialog",
    "lvjiang.ui.users.user_manager_dialog",
})


def _module_name(path: Path) -> tuple[str, bool]:
    parts = list(path.relative_to(SRC_ROOT).with_suffix("").parts)
    if parts[-1] == "__init__":
        return ".".join(parts[:-1]), True
    return ".".join(parts), False


def _resolve_import_from(path: Path, node: ast.ImportFrom) -> str:
    module = node.module or ""
    if not node.level:
        return module
    parts = path.relative_to(SRC_ROOT).with_suffix("").parts
    pkg = ".".join(parts[:-1])
    return importlib.util.resolve_name("." * node.level + module, pkg)


def _is_dynamic_import(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Attribute):
        return (
            isinstance(func.value, ast.Name)
            and func.value.id == "importlib"
            and func.attr == "import_module"
        )
    return isinstance(func, ast.Name) and func.id in {"import_module", "__import__"}


def _all_imported_targets(path: Path, source: str | None = None) -> set[str]:
    tree = parsed(path) if source is None else ast.parse(source, filename=str(path))
    assert tree is not None, f"语法错误：{path}"
    targets: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            targets.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = _resolve_import_from(path, node)
            if base:
                targets.add(base)
            for alias in node.names:
                targets.add(f"{base}.{alias.name}" if base else alias.name)
        elif isinstance(node, ast.Call) and _is_dynamic_import(node):
            first = node.args[0] if node.args else None
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                targets.add(first.value)
    return targets


def _matches_prefix(target: str, prefixes: tuple[str, ...]) -> bool:
    return any(target == p or target.startswith(p + ".") for p in prefixes)


def test_core_layer_dependency_boundaries() -> None:
    offenders: list[str] = []
    for path in source_files():
        if PACKAGE_ROOT not in path.parents:
            continue
        mod, _is_pkg = _module_name(path)
        targets = _all_imported_targets(path)

        if mod == "lvjiang.core" or mod.startswith("lvjiang.core."):
            bad = sorted(
                t for t in targets
                if _matches_prefix(
                    t,
                    ("lvjiang.workflows", "lvjiang.runtime", "PyQt6", "lvjiang.ui", "lvjiang.app"),
                )
            )
            offenders.extend(f"{mod} -> {t} (core)" for t in bad)

        if mod == "lvjiang.core.scene" or mod.startswith("lvjiang.core.scene."):
            bad = sorted(t for t in targets if _matches_prefix(t, ("lvjiang.core.layout",)))
            offenders.extend(f"{mod} -> {t} (core.scene)" for t in bad)

        if mod == "lvjiang.workflows" or mod.startswith("lvjiang.workflows."):
            bad = sorted(
                t for t in targets
                if _matches_prefix(t, ("lvjiang.runtime", "PyQt6", "lvjiang.ui", "lvjiang.app"))
            )
            offenders.extend(f"{mod} -> {t} (workflows)" for t in bad)

        if mod == "lvjiang.runtime" or mod.startswith("lvjiang.runtime."):
            bad = sorted(
                t for t in targets
                if _matches_prefix(t, ("PyQt6", "lvjiang.ui", "lvjiang.app"))
            )
            offenders.extend(f"{mod} -> {t} (runtime)" for t in bad)

        if mod == "lvjiang.ui" or mod.startswith("lvjiang.ui."):
            bad = sorted(t for t in targets if t == "lvjiang.app" or t.startswith("lvjiang.app."))
            offenders.extend(f"{mod} -> {t} (ui)" for t in bad)

        if mod == "lvjiang.apps" or mod.startswith("lvjiang.apps."):
            bad = sorted(t for t in targets if t == "lvjiang.app" or t.startswith("lvjiang.app."))
            offenders.extend(f"{mod} -> {t} (apps)" for t in bad)

    assert not offenders, "分层依赖边界违规:\n" + "\n".join(offenders)

def _top_level_imports(path: Path, known_modules: set[str]) -> set[str]:
    tree = parsed(path)
    assert tree is not None, f"语法错误：{path}"
    cur_mod, _ = _module_name(path)
    targets: set[str] = set()

    def visit(node: ast.AST) -> None:
        if isinstance(node, ast.If) and "TYPE_CHECKING" in ast.unparse(node.test):
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in known_modules:
                    targets.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            base = _resolve_import_from(path, node)
            if base in known_modules:
                targets.add(base)
            for alias in node.names:
                sub = f"{base}.{alias.name}" if base else alias.name
                if sub in known_modules:
                    targets.add(sub)
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(tree)
    targets.discard(cur_mod)
    return targets


def _tarjan_scc(graph: dict[str, set[str]]) -> list[list[str]]:
    index = 0
    stack: list[str] = []
    on_stack: set[str] = set()
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    sccs: list[list[str]] = []

    def strong(v: str) -> None:
        nonlocal index
        indices[v] = lowlink[v] = index
        index += 1
        stack.append(v)
        on_stack.add(v)
        for w in graph.get(v, ()):
            if w not in indices:
                strong(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])
        if lowlink[v] == indices[v]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1:
                sccs.append(sorted(comp))

    for v in sorted(graph):
        if v not in indices:
            strong(v)
    return sccs


def test_no_top_level_import_cycles() -> None:
    files = [p for p in source_files() if PACKAGE_ROOT in p.parents]
    known_modules = {_module_name(p)[0] for p in files}
    graph = {_module_name(p)[0]: _top_level_imports(p, known_modules) for p in files}
    sccs = _tarjan_scc(graph)
    assert not sccs, "发现顶层 import 循环（SCC）:\n" + "\n".join(map(str, sccs))


def _count_three_arg_getattr_self(tree: ast.AST) -> int:
    count = 0
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) == 3
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id == "self"
            and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[1].value, str)
        ):
            count += 1
    return count


def test_three_arg_getattr_self_ratchet() -> None:
    actual: Counter[str] = Counter()
    for path in source_files():
        if PACKAGE_ROOT not in path.parents:
            continue
        tree = parsed(path)
        assert tree is not None, f"语法错误：{path}"
        n = _count_three_arg_getattr_self(tree)
        if n:
            parts = path.relative_to(PACKAGE_ROOT).parts
            dir_key = "/".join(parts[:2]) if len(parts) > 2 else parts[0]
            actual[dir_key] += n

    actual_dict = dict(actual)
    extra_dirs = sorted(set(actual_dict) - set(THREE_ARG_GETATTR_SELF_RATCHET))
    assert not extra_dirs, f"未列入棘轮的目录新增三参数 getattr(self, ...): {extra_dirs}"

    increased = [
        f"{k}: {actual_dict[k]} > {v}"
        for k, v in THREE_ARG_GETATTR_SELF_RATCHET.items()
        if actual_dict.get(k, 0) > v
    ]
    assert not increased, "三参数 getattr(self, ...) 数量回升:\n" + "\n".join(increased)

    decreased = [
        f"{k}: {actual_dict.get(k, 0)} < {v}"
        for k, v in THREE_ARG_GETATTR_SELF_RATCHET.items()
        if actual_dict.get(k, 0) < v
    ]
    assert not decreased, (
        "以下目录的三参数 getattr(self, ...) 已减少，请收紧 THREE_ARG_GETATTR_SELF_RATCHET:\n"
        + "\n".join(decreased)
    )


def test_mypy_config_ratchet() -> None:
    data = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))
    mypy_cfg = data["tool"]["mypy"]
    assert mypy_cfg.get("check_untyped_defs") is True

    disabled = set(mypy_cfg.get("disable_error_code", []))
    forbidden_disabled = {"attr-defined", "has-type", "annotation-unchecked"} & disabled
    assert not forbidden_disabled, f"禁止在 [tool.mypy] 全局禁用: {sorted(forbidden_disabled)}"

    actual_untyped: set[str] = set()
    for ov in mypy_cfg.get("overrides", []):
        ov_disabled = set(ov.get("disable_error_code", []))
        assert not ({"attr-defined", "has-type"} & ov_disabled), (
            f"overrides 禁止回退启用 attr-defined/has-type 豁免: {ov_disabled}"
        )
        if ov.get("check_untyped_defs") is False:
            mods = ov.get("module", [])
            actual_untyped.update([mods] if isinstance(mods, str) else mods)

    non_ui = sorted(
        m for m in actual_untyped
        if not (m.startswith("lvjiang.ui.") or (m.startswith("lvjiang.apps.") and ".ui." in m))
    )
    assert not non_ui, f"非 UI 模块不得列入 check_untyped_defs 豁免: {non_ui}"

    core_ui = {m for m in actual_untyped if m.startswith("lvjiang.ui.")}
    added = sorted(core_ui - UNTYPED_CORE_UI_RATCHET)
    assert not added, f"pyproject.toml 新增 ui check_untyped_defs 豁免模块: {added}"

    removed = sorted(UNTYPED_CORE_UI_RATCHET - core_ui)
    assert not removed, (
        f"以下 ui 模块已移出 check_untyped_defs 豁免，请同步收紧 UNTYPED_CORE_UI_RATCHET: {removed}"
    )

    app_ui = sorted(m for m in actual_untyped if m.startswith("lvjiang.apps."))
    assert len(app_ui) <= MAX_UNTYPED_APP_UI_COUNT, (
        f"插件 UI check_untyped_defs 豁免数量回升: {len(app_ui)} > {MAX_UNTYPED_APP_UI_COUNT}"
    )
    assert len(app_ui) == MAX_UNTYPED_APP_UI_COUNT, (
        f"插件 UI check_untyped_defs 豁免已减少，请收紧 MAX_UNTYPED_APP_UI_COUNT 至 {len(app_ui)}"
    )


def test_architecture_gate_matchers() -> None:
    """门禁自检：静态/动态越界导入与三参数 getattr(self, ...) 都能被捕获。"""
    sample_file = PACKAGE_ROOT / "core" / "_probe.py"
    sample_src = (
        "import importlib\n"
        "from PyQt6.QtCore import QObject\n"
        "importlib.import_module('lvjiang.workflows.engine')\n"
    )
    targets = _all_imported_targets(sample_file, sample_src)
    assert _matches_prefix("PyQt6.QtCore", ("PyQt6",))
    assert "PyQt6.QtCore" in targets
    assert "lvjiang.workflows.engine" in targets

    getattr_tree = ast.parse(
        "class X:\n"
        "    def f(self, k):\n"
        "        a = getattr(self, '_x', None)\n"
        "        b = getattr(self, '_y')\n"
        "        c = getattr(self, k, None)\n"
    )
    assert _count_three_arg_getattr_self(getattr_tree) == 1

    path_sample = (
        "from lvjiang.constants import SESSION_CONFIG_DIR\n"
        "def f(d=SESSION_CONFIG_DIR):\n"
        "    return constants.SESSION_PATH.parent / 'a.db'\n"
    )
    path_hits = _find_static_mutable_path_violations(sample_file, path_sample)
    assert any("顶层值拷贝导入" in h for h in path_hits)
    assert any("函数默认参数" in h for h in path_hits)
    assert any("SESSION_PATH.parent" in h for h in path_hits)


_MUTABLE_PATH_CONSTANTS: frozenset[str] = frozenset({
    "CONFIG_DIR",
    "SESSION_CONFIG_DIR",
    "SESSION_PATH",
    "BATCH_CONFIG_PATH",
    "WORKFLOW_CONFIG_PATH",
    "USERS_DIR",
    "AVATARS_DIR",
    "OUTPUT_DIR",
    "DATA_DIR",
    "CAPTURE_DIR",
    "VIDEO_DIR",
    "PICTURE_DIR",
})


def _find_static_mutable_path_violations(path: Path, source: str | None = None) -> list[str]:
    tree = parsed(path) if source is None else ast.parse(source, filename=str(path))
    assert tree is not None, f"语法错误：{path}"
    rel = path.relative_to(REPO_ROOT).as_posix()
    violations: list[str] = []

    def _scan_top_level(stmts: list[ast.stmt]) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.If):
                if "TYPE_CHECKING" in ast.unparse(stmt.test):
                    continue
                _scan_top_level(stmt.body)
                _scan_top_level(stmt.orelse)
            elif isinstance(stmt, ast.ImportFrom):
                base = _resolve_import_from(path, stmt)
                if base == "lvjiang.constants":
                    bad = [a.name for a in stmt.names if a.name in _MUTABLE_PATH_CONSTANTS]
                    if bad:
                        violations.append(
                            f"{rel}:{stmt.lineno} 顶层值拷贝导入可变路径常量 {', '.join(bad)}"
                            "（请改用 core.paths.session_directory()/plugin_session_dir() "
                            "或调用点读取 constants.<ATTR>）"
                        )

    _scan_top_level(tree.body)

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defaults = list(node.args.defaults) + [
                d for d in node.args.kw_defaults if d is not None
            ]
            for default in defaults:
                for sub in ast.walk(default):
                    if isinstance(sub, ast.Name) and sub.id in _MUTABLE_PATH_CONSTANTS:
                        violations.append(
                            f"{rel}:{node.lineno} 函数默认参数固化了可变路径常量 {sub.id}"
                            "（请改为 Path | None = None 并在函数体内动态解析）"
                        )
                    elif (
                        isinstance(sub, ast.Attribute)
                        and sub.attr in _MUTABLE_PATH_CONSTANTS
                        and isinstance(sub.value, ast.Name)
                        and sub.value.id == "constants"
                    ):
                        violations.append(
                            f"{rel}:{node.lineno} 函数默认参数固化了 constants.{sub.attr}"
                            "（请改为 Path | None = None 并在函数体内动态解析）"
                        )
        elif (
            isinstance(node, ast.Attribute)
            and node.attr == "parent"
            and (
                (isinstance(node.value, ast.Name) and node.value.id == "SESSION_PATH")
                or (
                    isinstance(node.value, ast.Attribute)
                    and node.value.attr == "SESSION_PATH"
                )
            )
        ):
            violations.append(
                f"{rel}:{node.lineno} 禁止使用 SESSION_PATH.parent 拼路径"
                "（请改用 core.paths.session_directory() 或 plugin_session_dir()）"
            )

    return violations


def test_no_static_mutable_path_binding() -> None:
    """禁止在源码顶层或函数默认参数中静态绑定可变路径常量，防止路径树分裂。"""
    offenders: list[str] = []
    for path in source_files():
        if PACKAGE_ROOT not in path.parents:
            continue
        if path == PACKAGE_ROOT / "constants.py":
            continue
        offenders.extend(_find_static_mutable_path_violations(path))
    assert not offenders, "检测到静态可变路径绑定违规:\n" + "\n".join(offenders)
