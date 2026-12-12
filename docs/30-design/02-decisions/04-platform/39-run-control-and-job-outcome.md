# 运行控制与作业结果

> 关联契约：[工作流返回协议](../../../40-reference/03-contracts/05-workflow-return-protocol.md)、[执行入口收口](37-execution-convergence-and-gate.md)，以及 `Flow 调度工作台`（已随 `flow_schedule` 插件迁至 `plugins/docs/flow_schedule/`）。

## 一、两条正交线：业务结果与用户操作

- **业务结果（wf 顶层返回）**：仅 `success` / `failed` / `skipped` 三种状态（`0` / `None` 等价 `success`，`-1` 等价 `failed`，其余一律协议非法）。
- **用户控制（运行实例事件）**：F10 停止走 `stop_event`，F11 暂停/恢复走 `pause_event`，「跳过当前」走 `skip_instance_id`。
- **调度回执（`FlowRunOutcome.status`）**：仅 `completed` / `failed` / `interrupted` / `busy` 四种。调度层不从 wf 返回值推断用户是否按了停止。

## 二、条目生命周期并入运行实例

Flow 单任务的 `prepare_item → 主任务 → finish_item` 在同一个 `ExecutionRunContext`、`WorkflowWorker` 与 `WorkflowEngine` 内串行执行（实现见 `runtime/execution/single_task.py:run_item_with_lifecycle`）：

1. **单租约贯通**：经 `ExecutionGate` 一次获取目标与用户租约，直到收尾结束才释放，避免阶段切换期间被插队。
2. **上下文共享**：三段共用 `stop_event`、`pause_event`、`session`、`users_dir`、用户属性快照与 `unattended`。
3. **严格配对与早停**：
   - `account_switch.mode == "never"` 时不执行准备与收尾；
   - `prepare_item` 失败或被停止时置 `entered_task=False, failed_stage="prepare"`，不进入主任务也不跑 `finish_item`；
   - 主任务被用户停止（`stop_event` 置位）时不跑 `finish_item`。

## 三、主结果与收尾结果分离

「主任务成功但 `finish_item` 失败」不能简单压成单一的成功或失败，因此 `FlowRunOutcome` 将两层事实拆开记录：

- **业务主结果（`status` / `failed_stage`）**：由 `prepare_item` 与主任务决定。主任务已完成时保持 `completed`，不污染任务历史，也不扣 `loop` 业务作业的 `consecutive_failures`。
- **收尾健康度（`cleanup_ran` / `cleanup_ok` / `cleanup_error`）**：
  - 凡执行过 `finish_item`，无论成功与否，车道均清空 `current_user` 且置 `session_clean = False`（默认已退回登录页或现场未知，下次必须重新切号）；
  - `cleanup_ok=False` 时在近期记录附带 `cleanup_ok: false` 与 `cleanup_error` 便于定位；
  - 失败计数归属**车道级** `LaneSessionState.consecutive_cleanup_failures`：收尾成功清零，连续失败达到 `MAX_CONSECUTIVE_CLEANUP_FAILURES`（默认 3）次时自动暂停该车道派发并告警，避免误熔断无辜业务作业。
