# 工作流返回协议

> 对应实现：`src/lvjiang/workflows/result_protocol.py`、`src/lvjiang/runtime/execution/single_task.py`、`src/lvjiang/runtime/batch/stages.py`。

本协议统一约束所有 DSL 工作流（单任务脚本、批量业务脚本、批量/Flow 生命周期脚本）的**顶层返回值**，单次运行、批量与 Flow 调度共用同一解析器 `parse_workflow_return()`。

## 一、合法返回值

| 顶层返回值 | 解析结果 `status` | 说明 |
|---|---|---|
| `None`（无顶层 `return`） | `success` | 脚本自然执行到末尾，`returned=False` |
| 整数 `0` | `success` | 显式成功 |
| 整数 `-1` | `failed` | 历史失败别名，默认附带通用失败文案 |
| `{"status": "success", ...}` | `success` | 标准成功；生命周期阶段可附带 `state` / `username` |
| `{"status": "failed", "message": "..."}` | `failed` | 标准失败，推荐使用以透出明确失败原因 |
| `{"status": "skipped", "message": "..."}` | `skipped` | 业务跳过（如额度已满、前置条件已满足） |

## 二、非法返回值（一律判 `failed` 且标记 `protocol_error=True`）

- 除整数 `0` 和 `-1` 之外的任何数字（正整数、`<= -2`、浮点数、`bool`）。
- 缺少 `status` 字段或 `status` 不在 `{"success", "failed", "skipped"}` 内的 `dict`（例如 `"stopped"`、`"partial"`、`"processed"`、`"already_done"`）。
- 字符串、列表等非 `None` / 非 `int` / 非 `dict` 类型。

## 三、职责边界

1. **业务结果 vs 运行控制**：用户停止（F10）、跳过当前、暂停（F11）属于运行控制事件，由宿主通过 `stop_event` / `skip_instance_id` / `pause_event` 表达，不属于工作流业务返回协议；脚本不得返回 `"status": "stopped"`。
2. **业务结果 vs 报表摘要**：`collect $record_result as "result"`（`result_records.wf`）用于给人类展示的明细摘要（如分项完成数、已达上限等），不替代顶层返回协议；同一出口不得双写矛盾结论（如写 `record_finish("processed", ...)` 又 `return -1`）。
3. **部分完成**：框架不设 `partial` 执行状态。脚本按自身业务口径在顶层返回 `success` 或 `failed`，并在 `message` 或 `collect` 摘要中说明具体完成明细。
4. **内部子过程**：`def ... end` 内部函数可使用整数/布尔/业务 dict 返回值，只要不把非法数字或非法 dict 直接透传为顶层 `return`。
