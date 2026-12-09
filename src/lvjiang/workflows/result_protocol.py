"""wf 顶层返回值统一协议（单次运行、批量任务与生命周期共用）。

框架只解释标准结构，不认识任何具体任务：

- ``None`` 或整数 ``0``：等价于 ``{"status": "success"}``；
- 整数 ``-1``：等价于 ``{"status": "failed"}``；
- 其他数字（正数、小于 -1、浮点数、``bool``）：协议非法，按 ``failed`` 处理；
- ``dict``：``status`` 仅允许 ``"success"`` / ``"failed"`` / ``"skipped"`` 三选一，
  缺失或其他取值一律按协议非法（``failed``）处理；
- 其他类型（字符串、列表等）：协议非法，按 ``failed`` 处理。

用户停止/跳过属于运行控制事件，不属于 wf 业务返回协议。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..i18n import tr

RESULT_SUCCESS = "success"
RESULT_SKIPPED = "skipped"
RESULT_FAILED = "failed"
#: 批量生命周期内部映射停止事件用的遗留状态名，不属于 wf 业务返回协议。
RESULT_STOPPED = "stopped"

VALID_RETURN_STATUSES = frozenset({
    RESULT_SUCCESS,
    RESULT_SKIPPED,
    RESULT_FAILED,
})


@dataclass(frozen=True)
class WorkflowReturn:
    """统一解析后的 wf 顶层业务结果。"""

    status: str  # success | failed | skipped
    message: str = ""
    returned: bool = True
    protocol_error: bool = False
    data: dict[str, Any] | None = None


def parse_workflow_return(value: object) -> WorkflowReturn:
    """将 wf 顶层返回值解析为标准 ``WorkflowReturn``。"""
    if value is None:
        return WorkflowReturn(status=RESULT_SUCCESS, returned=False)
    if isinstance(value, bool):
        return WorkflowReturn(
            status=RESULT_FAILED,
            message=f"脚本返回非法状态值（{value!r}）：只允许 0、-1 或标准 dict",
            protocol_error=True,
        )
    if isinstance(value, int):
        if value == 0:
            return WorkflowReturn(status=RESULT_SUCCESS)
        if value == -1:
            return WorkflowReturn(
                status=RESULT_FAILED,
                message=tr("脚本返回失败（返回值 {value}）").format(value="-1"),
            )
        return WorkflowReturn(
            status=RESULT_FAILED,
            message=f"脚本返回非法数字状态（{value}）：只允许 0 或 -1",
            protocol_error=True,
        )
    if isinstance(value, float):
        return WorkflowReturn(
            status=RESULT_FAILED,
            message=f"脚本返回非法数字状态（{value}）：只允许整数 0 或 -1",
            protocol_error=True,
        )
    if isinstance(value, dict):
        status = value.get("status")
        if not isinstance(status, str) or status not in VALID_RETURN_STATUSES:
            return WorkflowReturn(
                status=RESULT_FAILED,
                message=f"脚本返回了非法 status: {status!r}（仅允许 success / failed / skipped）",
                protocol_error=True,
            )
        raw_msg = value.get("message")
        message = "" if raw_msg is None else str(raw_msg)
        if status == RESULT_FAILED and not message:
            message = tr("脚本返回失败")
        return WorkflowReturn(status=status, message=message, data=value)
    return WorkflowReturn(
        status=RESULT_FAILED,
        message=f"脚本返回了不支持的类型 {type(value).__name__}：只允许 None、0、-1 或标准 dict",
        protocol_error=True,
    )


def return_failure_message(value: object) -> str | None:
    """顶层返回值表示失败或违反协议时给出错误文案，否则返回 ``None``。"""
    parsed = parse_workflow_return(value)
    if parsed.status != RESULT_FAILED:
        return None
    return parsed.message or tr("脚本返回失败")
