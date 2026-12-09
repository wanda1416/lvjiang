"""一次性验证：$batch_state 字段赋值在修复前后的行为差异。

报错来自 workflows/engine/data_ops.py 的字段赋值实现。直接构造最小引擎实例
（用假设备依赖），执行 finish_item.wf 的 $batch_state 读写语句。
"""
from __future__ import annotations

import tempfile
from pathlib import Path

from lvjiang.workflows.engine import WorkflowEngine

SRC = Path("config/system/workflows/batch/finish_item.wf").read_text(encoding="utf-8")
lines = []
for line in SRC.splitlines():
    stripped = line.strip()
    if stripped.startswith("app stop") or stripped.startswith("call exit_to_login"):
        lines.append(line.replace(stripped, "eval $noop = 1"))
    elif stripped.startswith('import "'):
        continue
    else:
        lines.append(line)
tmp = Path(tempfile.mkdtemp()) / "finish_item_probe.wf"
tmp.write_text("\n".join(lines), encoding="utf-8")


def _make_engine() -> WorkflowEngine:
    class _Stop:
        def is_set(self) -> bool:
            return False

    class _Input:
        background_mode = False

        def stop_check(self) -> bool:
            return False

    return WorkflowEngine(
        capture=object(),
        ocr=object(),
        input_ctrl=_Input(),
        layout=object(),
        stop_check=_Stop().is_set,
    )


def _run(label: str, variables: dict) -> None:
    engine = _make_engine()
    try:
        engine.execute(tmp, initial_variables=variables)
        print(f"[{label}] 成功 return_value={engine.return_value}")
    except Exception as exc:  # noqa: BLE001
        print(f"[{label}] 失败: {type(exc).__name__}: {exc}")


print("== 修复前：只传 username（$batch_state 未定义）==")
_run("修复前", {"username": "alice", "stop_app": False})

print()
print("== 修复后：注入 batch_state 等生命周期变量 ==")
_run("修复后", {
    "username": "alice",
    "stop_app": False,
    "batch_phase": "finish_item",
    "batch_users": ["alice"],
    "batch_index": 0,
    "batch_round": 0,
    "batch_rounds": 1,
    "batch_state": {},
    "batch_item_result": {},
})
