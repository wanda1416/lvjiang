"""依赖声明与边界门禁：防止隐式蹭传递依赖或在启动路径引入 MCP 依赖树。"""
from __future__ import annotations

import ast
import os
import subprocess
import sys
import textwrap
import tomllib
from pathlib import Path

from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = ROOT / "src" / "lvjiang"

# 顶层 import 名与 pyproject.toml 中发行包名的映射（仅列不同名者）
_IMPORT_TO_DIST = {
    "PyQt6": "pyqt6",
    "cv2": "opencv-python",
    "rapidocr_onnxruntime": "rapidocr-onnxruntime",
    "windows_capture": "windows-capture",
    "yaml": "pyyaml",
}

# Android Chaquopy Java 桥接包（非 PyPI 依赖）
_ANDROID_JVM_MODULES = {"ai", "com", "java"}

# 主程序 src/lvjiang 不允许蹭任何传递依赖（mcp/pydantic/uvicorn 已完全迁入 mcp_server 插件）
_SCOPED_TRANSITIVE_ALLOWLIST: dict[str, set[str]] = {}


def _declared_runtime_dists() -> set[str]:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = pyproject["project"]["dependencies"]
    return {Requirement(spec).name.lower() for spec in deps}


def _collect_third_party_imports() -> dict[str, set[str]]:
    stdlib = sys.stdlib_module_names
    found: dict[str, set[str]] = {}
    for py_file in sorted(SRC_ROOT.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        rel = py_file.relative_to(ROOT).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top and top not in stdlib and top != "lvjiang":
                        found.setdefault(top, set()).add(rel)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                top = node.module.split(".")[0]
                if top and top not in stdlib and top != "lvjiang":
                    found.setdefault(top, set()).add(rel)
    return found


def test_src_third_party_imports_are_declared_in_pyproject():
    """src/lvjiang 内所有第三方 import 必须在 pyproject.toml 显式声明（或在限定白名单内）。"""
    declared = _declared_runtime_dists()
    found = _collect_third_party_imports()
    violations: list[str] = []

    for mod, files in sorted(found.items()):
        if mod in _ANDROID_JVM_MODULES:
            continue
        if mod in _SCOPED_TRANSITIVE_ALLOWLIST:
            unexpected = sorted(files - _SCOPED_TRANSITIVE_ALLOWLIST[mod])
            if unexpected:
                violations.append(f"{mod} 仅允许出现在限定传输层，违规文件: {unexpected}")
            continue
        dist = _IMPORT_TO_DIST.get(mod, mod).lower().replace("_", "-")
        if dist not in declared:
            violations.append(f"未在 pyproject.toml 声明的直接依赖 {mod!r} (dist={dist!r}): {sorted(files)[:5]}")

    assert "mcp" not in declared, "mcp 必须留在 mcp_server 插件内，不得列为主程序运行依赖"
    assert not violations, "\n".join(violations)


def test_agent_domain_layer_imports_without_mcp_or_pydantic():
    """桌面启动路径上的 Agent 领域层与契约模块不得依赖 mcp / pydantic / starlette / uvicorn。"""
    script = textwrap.dedent(
        """
        import importlib.abc
        import sys

        class BlockMcpStack(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                top = fullname.split(".")[0]
                if top in {"mcp", "pydantic", "starlette", "uvicorn"}:
                    raise ModuleNotFoundError(f"blocked: {top}", name=top)
                return None

        sys.meta_path.insert(0, BlockMcpStack())

        from lvjiang.core.ai import agent_mcp
        from lvjiang.apps.yysls.core.agent import catalog, contracts, service

        assert hasattr(agent_mcp, "JsonSchema")
        assert hasattr(contracts, "GenerationPayload")
        assert hasattr(contracts, "PlanOverrides")
        assert hasattr(contracts, "TuningPatch")
        assert hasattr(service, "AgentService")
        assert callable(catalog.tool_catalog)
        """
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "src")
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
