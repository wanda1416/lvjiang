"""系统工作流顶层返回协议静态护栏。

防止系统脚本重新引入非法数字返回、非法 dict 状态或
``record_finish("processed", ...)`` + ``return -1`` 双写矛盾。
"""
from __future__ import annotations

import re
from pathlib import Path

from lvjiang.workflows.result_protocol import VALID_RETURN_STATUSES

_SYSTEM_WF_DIR = Path(__file__).resolve().parents[2] / "config" / "system" / "workflows"
_DICT_STATUS_RE = re.compile(r'^\s*return\s+\{[^}]*"status"\s*:\s*"([^"]*)"')
_NUMERIC_RETURN_RE = re.compile(r"^\s*return\s+([+-]?\d+(?:\.\d+)?)\s*(?:#.*)?$")
_BOOL_RETURN_RE = re.compile(r"^\s*return\s+(true|false|True|False)\s*(?:#.*)?$")


def _iter_top_level_lines(wf_path: Path) -> list[tuple[int, str]]:
    """返回不在 ``def ... end`` 子过程体内的顶层代码行（1-based 行号, 原文）。"""
    top_lines: list[tuple[int, str]] = []
    in_def = False
    def_depth = 0
    block_openers = ("if ", "for ", "loop ", "while ")
    for lineno, raw in enumerate(wf_path.read_text(encoding="utf-8").splitlines(), 1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not in_def:
            if stripped.startswith("def "):
                in_def = True
                def_depth = 1
                continue
            top_lines.append((lineno, raw))
        else:
            if stripped.startswith("def "):
                def_depth += 1
            elif (
                stripped == "loop"
                or (any(stripped.startswith(kw) for kw in block_openers) and "->" not in stripped)
            ):
                def_depth += 1
            elif stripped == "end":
                def_depth -= 1
                if def_depth <= 0:
                    in_def = False
                    def_depth = 0
    return top_lines


def test_system_workflows_top_level_return_protocol_guardrail() -> None:
    """所有系统 wf 的顶层 return 必须符合统一返回协议，且无 processed/-1 双写。"""
    violations: list[str] = []
    for wf_path in sorted(_SYSTEM_WF_DIR.rglob("*.wf")):
        rel = wf_path.relative_to(_SYSTEM_WF_DIR).as_posix()
        if rel.startswith(("subcall/", "lib/")):
            continue
        top_lines = _iter_top_level_lines(wf_path)
        prev_stripped = ""
        for lineno, raw in top_lines:
            stripped = raw.strip()
            sm = _DICT_STATUS_RE.match(raw)
            if sm and sm.group(1) not in VALID_RETURN_STATUSES:
                violations.append(f"{rel}:{lineno}: 顶层返回了非法 dict status: {stripped}")
            if _BOOL_RETURN_RE.match(raw):
                violations.append(f"{rel}:{lineno}: 顶层禁止返回布尔值: {stripped}")
            m = _NUMERIC_RETURN_RE.match(raw)
            if m and m.group(1) not in ("0", "-1"):
                violations.append(f"{rel}:{lineno}: 顶层返回了非法数字 {m.group(1)}（只允许 0 或 -1）")
            if (
                stripped == "return -1"
                and 'record_finish("processed"' in prev_stripped
            ):
                violations.append(
                    f"{rel}:{lineno}: record_finish('processed') 后紧跟 return -1（双写矛盾）"
                )
            prev_stripped = stripped

    assert not violations, "发现违反工作流返回协议的顶层 return：\n" + "\n".join(violations)
