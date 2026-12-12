---
title: 执行入口收口与统一并发拦截层（Flow 调度前置专项）
status: active
---

# 执行入口收口与统一并发拦截层（Flow 调度前置专项）

状态：已实现，作为 `PC 端 Flow 调度任务工作台设计方案`（已随 `flow_schedule` 插件迁至 `plugins/docs/flow_schedule/`）的前置基础设施专项。

## 一、立项背景与现状问题

对全仓自动化任务启动路径的代码级核查显示，当前执行入口存在三类具体问题：

### 1. 日常与批量只在最底层汇合，存在确定性缺陷与多处重复

日常（`WorkflowWorker`）与批量（`BatchWorker` + `BatchScheduler`）仅在 `DeviceWorkflowEngineBuilder(...).build()` + `WorkflowEngine.execute()` 同步原语层汇合，之上是两套独立包装：

- **失败判定协议不一致（确定性缺陷）**：`workflows/result_protocol.py` 约定顶层 `{"status": "failed"}` 与负数返回对单次运行与批量共用；日常路径（`ui/main/run_control.py`）通过 `return_failure_message` 归一化为失败，但批量 `runtime/batch/stages.py:_run_script` 只返回 `engine.execute()` 的收集结果、不检查 `engine.return_value`——`BatchScheduler` 的**用户模式（`_run_locked`）与属性单元模式（`_run_locked_by_attr`）两条循环**均未检核该返回值及 `result.get("error")`，没抛异常且未停止即记 `ST_SUCCESS`（生命周期阶段走 `_normalize_stage_result`，不受此路径影响）；此外 `runtime/control/runner.py:523`（`_execute_batch`）读取 `summary_holder.get("failed", 0)`，但 `BatchScheduler.finished_all` 汇总字典从未包含 `"failed"` 键，导致无头 CLI 批量失败或通道故障时误报 `ok=True / EXIT_OK`。
- **`RunManager` 终态不一致（确定性缺陷）**：`terminal_state` 全仓仅在 `run_control.py` 写入；`_on_batch_worker_finished` 直接走 `_end_automation`，`terminal_state` 为空且非用户停止时落成 `RunState.COMPLETED`，与批量历史库 `batch_run.finish` 的 `failed` / `channel_fault` 结论矛盾。
- **多处纯重复实现 + 执行期参数拼装分散**：引擎构建（8 处：`run_control.py` 两处 + `runtime/batch/scheduler.py` + `runtime/task_cli.py` + `runtime/control/runner.py` + `runtime/ondevice/workflow_runner.py` + `ui/scripts/workbench.py` + `ui/scene_editor/script_ops.py`）、窗口偏移计算（5 处：`run_control.py` 两处 + `window.py` + 2 处调试入口，且 `script_ops.py` 漏设 `target_hwnd`）、类工作流实例构造（5 处：`run_control.py` 两处 + `runtime/batch/stages.py` + `runtime/control/runner.py` + `runtime/ondevice/task_runner.py`）、结果 JSON 序列化与落盘（4 处）、历史安全收尾（4 个模块）；同时主窗口、批量、`task_cli`、控制面 `runner`、手机端 `task_runner / task_settings` 各自拼装参数快照。

### 2. 调试与辅助入口的并发门禁存在局部漏洞

核查现有调试/录制入口的实际状态：

- **明确排除的非设备入口**：`ui/scripts/editor_dialog.py:250` 中的 `WorkflowEngine` 仅是 `validate_with_layout`（`capture=None, ocr=None, input_ctrl=None`，`validate_only` 静态校验）、`workflows/profile_triggers.py`（纯 Profile 规则求值）以及 `runtime/simulation/runner.py`（离线模拟子进程），**不操作真实设备、不进 `ExecutionGate`**。
- **真正会操作设备的调试/辅助与插件入口**：
  - `ui/scripts/workbench.py`（`DebugPanel`，脚本编辑对话框将其嵌入调试页）与 `ui/scene_editor/script_ops.py`（场景测试脚本）：经 `WorkflowEngine.execute()` 执行（带 `@user_execution` 装饰器，对非空空闲用户已会持 `acquire_user`，但延后到工作线程内报错而非门禁拒单，且 `access.py:266` 在普通 dict session 上忽略 `engine.users_dir`）；已具备部分同进程让路（主窗口驱动中直接拒绝、登记 `register_auxiliary_activity_probe`、暂停用户经 `authorize_held_user` 借用、安卓设备走 `acquire_auxiliary_target_lease`）。
  - `ui/scripts/record_dialog.py`（`ScriptRecordDialog`，仅 Windows，不调用 `WorkflowEngine`）与 `plugins/yysls_premium/ui/gather.py`（`GatherTab` 走 `run_workflow_implementation`，`GatherRecordingDialog` 直接调用 `host._input.key_down/key_up` 驱动键盘）：`ScriptRecordDialog` 与 `GatherRecordingDialog` 当前没有任何 `target_lease` / `user_lease` 锁。
  - **遗漏入口与全局缺口**：
    1. **Windows 窗口目标没有跨进程 `target_lease`**（当前 `run_control.py` 的 `acquire_target` 仅覆盖 `target.kind == "adb"`）；
    2. **`has_active_auxiliary_task()` 仅在 `_resume_execution()` 检查，`_begin_automation()` 新启动从不检查**；
    3. **MCP / Agent 桥接**（`apps/yysls/ui/tuning/agent_page.py`、`agent_results.py`、`PluginRuntime`）与 **`plugins/yysls_premium/ui/gather.py`** 需纳入统一提交与门禁体系；
    4. **调试/辅助运行未在统一的 `ExecutionGate` 中占槽**，且缺乏“暂停期间放行、恢复前检查是否被新任务抢占”的显式状态契约。

### 3. 主窗口启动耦合界面控件状态，且门禁尚未下沉到无 UI 核心层

- `RunControlMixin._on_run_workflow()`、`_start_workflow()`、`run_workflow_implementation()` 与 `MainWindow.run_batch()` 直接读取顶部下拉框（`layout_combo`、`_selected_run_env()`）与左区表单，无法承接无界面上下文的调度请求；`_on_start()` 仅负责按当前左区 Tab 分发。
- 无头控制面（`runtime/control/runner.py`）没有 `MainWindow` 与 `ExecutionRunManager`，并发门禁必须落在无 UI 的 `core/` 层，供 GUI 与无头控制面共同调用。

> 注：经源码复核，PC 端参数表单控件已在 `ui/widgets/task_param_form.py`（`TaskParamForm`）收口，不再另建新表单组件；`OCREngine` 因 RapidOCR/ONNX 无同实例并发安全契约（`run_control.py:416`），每个运行实例继续持有独立懒加载引擎，不做进程级单实例加锁共享池。

## 二、目标架构：两层收口 + 无 UI 并发拦截层

不采取“把日常硬塞成 1×1 批量”或“让批量循环调 GUI `_start_workflow`”的做法，而是做**底层执行原语 + 顶层无 UI 门禁**两层收口：

```
  日常 / 批量 / 调律 ──▶ [调度开关] ──(开)──▶ Flow 调度中心（仅日常/批量）──┐
                              │                                            │
                             (关)                                          ▼
                              └────────────────────────────────▶ ExecutionGate（core/ 无 UI 唯一门禁）
                                                                      ▲    目标锁(ADB+Windows) / 用户锁 / 运行槽
  CLI 控制面 (on_busy=wait) ──────────────────────────────────────────┤
  调试与录制 (DebugPanel / script_ops / record_dialog) ───────────────┘
                                                                      │ 放行后按 kind 分派
                                                                      ▼
                                                     单任务直跑包装 ◄─┴─► BatchScheduler（批量编排层）
                                                            │                    │ 每步脚本 & 生命周期
                                                            └─────────┬──────────┘
                                                                      ▼
                                                            SingleTaskExecutor
                                                  (引擎构建 / 偏移 / 类构造 / 统一参数合并 /
                                                   失败判定 / 结果落盘 / 历史安全收尾)
```

### 1. 底层收口：`SingleTaskExecutor`（统一单脚本执行原语）

在 `src/lvjiang/runtime/execution/` 抽离无 UI 依赖的同步单脚本执行原语，供日常、批量每步脚本与生命周期阶段、Flow 单任务切号步骤以及调试入口的引擎构造复用：

1. **统一引擎构建**：收敛 `DeviceWorkflowEngineBuilder` 参数组装，仅以显式参数表达 `stop_check`、`pause_event`、`unattended`；
2. **统一窗口偏移计算**：收敛 `adb → (0, 0)` 与 `windows → (hwnd, left, top)`；
3. **统一类工作流实例构造**：收敛 `register_workflow()` 实例化与上下文注入；
4. **统一执行期参数合并（`resolve_effective_params`）**：收敛「默认值 → 全局共享 → 用户独立 → 临时覆写」合并逻辑；
5. **统一结果序列化与落盘**：保留可选 `task_run_id` / `interrupted` 参数位，不破坏既有文件命名契约；
6. **统一历史安全收尾**：收敛“历史库写入异常不拖垮执行”保护逻辑；
7. **统一失败判定协议**：统一按 `return_failure_message` 归一业务失败（独立 Phase B 提交）。

### 2. 顶层唯一契约：`ExecutionRequest` 与无 UI `ExecutionGate`

本文档是 `ExecutionRequest` 与 `ExecutionGate` 的**唯一权威定义**（`08` 直接引用，不再另起平行契约）：

```python
@dataclass(frozen=True)
class ExecutionRequest:
    kind: Literal["task", "batch", "implementation", "auxiliary"]
    target_id: str
    username: str = ""
    task_id: str = ""
    batch_spec: Any = None
    params_override: dict[str, Any] = field(default_factory=dict)
    unattended: bool = False
    mode: Literal["production", "debug_test"] = "production"
    source: Literal["direct", "flow", "cli", "debug", "mcp"] = "direct"
    busy_policy: Literal["reject", "wait"] = "reject"
    flow_id: str = ""
    job_instance_id: str = ""
    flow_has_batch_teardown: bool = False
    target_kind: str = ""
    target_label: str = ""
    target_lock_key: str = ""
    users_dir: Path | None = None
    label: str = ""
    flow_config: Any = None
    impl_name: str = ""
    configure: Any = None
    history_params: Any = None
    prechecked_device_busy: bool = False
```

`kind` 中的 `implementation` 供插件工作流入口复用同一契约，`auxiliary` 供调试/录制入口
占槽；目标相关字段（`target_kind` / `target_label` / `target_lock_key`）由调用方在提交前
解析，`users_dir` 用于把用户锁限定到正确的用户目录。

- **门禁检测与忙时策略分离**：`ExecutionGate` 放在无 UI 的 `src/lvjiang/runtime/execution/gate.py`，负责原子化的冲突检测与锁获取（统一无死锁加锁顺序 `target_lease → user_lease` + 进程内目标/用户槽位），返回结构化判定（`allowed` / `denial_code` / 冲突来源）：
  - **Windows 跨进程 `target_lease` 粒度**：**后台模式**（`background_mode=True`）按进程加锁（`windows:pid:<pid>`，客户端重启触发 `_on_target_window_rebound` 时同步迁移锁）；**前台模式**（`background_mode=False`）锁整机桌面（`windows:desktop`），防止多任务抢占键鼠焦点。
  - **暂停放行与恢复前抢占检查**：主任务处于 `PAUSED`（F11）状态时，`ExecutionGate` **允许**其他任务、调试或录制请求通过；F11 恢复前必须先经 `ExecutionGate.try_resume()` 复检——若暂停期间启动的新任务或辅助操作仍在占用该目标或用户，阻断恢复并提示当前占用方。空闲态下辅助任务占槽并阻断 `_begin_automation()` 新启动。
  - **作用域与边界**：不引入跨进程 target epoch 过度探测；Lv1 多目标门禁作为 GUI 侧策略注入 `ExecutionGate`，不强加于无头 `ControlServer`。
  - **GUI 直跑 / 调律 / 调试测试 / 采集录制（`busy_policy="reject"`）**：冲突时立即拒绝并明确提示占用来源；
  - **CLI 控制面 / Flow 调度中心（`busy_policy="wait"`）**：冲突时等待目标释放后自动派发，**绝不破坏 CLI 既有的 `--on-busy wait` 语义**；CLI 在请求内等待，GUI 的 Flow 调度中心不阻塞 UI 线程，由协调器在作业边界按固定间隔（5 秒）重试并保留作业。
- **模式隔离**：

| 模式 | 调用来源 | 过 `ExecutionGate` | 忙时策略 | 进 Flow 队列 | 写生产历史 | 占用期间阻塞其他任务 |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: |
| **`production`** | GUI 日常/批量/调律 | 是 | `reject` | 按调度开关（调律除外） | 是 | 是 |
| **`production`** | Flow 调度中心 / CLI 控制面 | 是 | `wait` | — | 是 | 是 |
| **`debug_test`** | `DebugPanel` / `scene_editor/script_ops` / `record_dialog` | **是** | **`reject`** | **否** | **否** | **是（调试时 Flow/CLI 自动等待）** |

- **主窗口统一入口**：`MainWindow.submit_execution(req: ExecutionRequest)` 成为 GUI 侧唯一提交入口（MCP/`PluginRuntime` 一并收敛至此）；静态校验（`editor_dialog.validate_with_layout`）、`workflows/profile_triggers.py` 与 `runtime/simulation/runner.py` 明确不经过 `ExecutionGate`。

### 3. 明确保留的业务语义差异（不强行抹平）

以下差异属单任务与批量各自的合理业务语义，本次收口显式保留：

- **用户锁时机**：日常启动前持锁（锁不到拒绝）；批量在 worker 内逐条目取锁（锁不到跳过该条目）。
- **Session 保存时机**：日常正常完成才保存；批量每条目加载、每脚本结束即保存。
- **运行 ID 语义**：日常 `run_context.task_run_id == task_runs.task_run_id`；批量维持 `run_context` / `batch_runs` / 单脚本 `task_runs` 三级分离。
- **停止粒度与批量编排能力**：保留批量独有的 `task_stop_event`、`batch_check`、用户声明跳过、条目准备失败跳过整组、无人值守恢复、通道故障整批中止、轮次与 `批量报告_*.md`。

## 三、分阶段实施与提交拆分

严格遵守「纯机械重构与语义变化分开提交」原则：

- **Phase A — 纯机械收口 `SingleTaskExecutor`（行为零变化）**
  - 新增 `src/lvjiang/runtime/execution/` 收敛重复的引擎构建、窗口偏移、类工作流构造、结果落盘、历史安全收尾与 `resolve_effective_params`（并支持注入已有引擎以便 Phase D 复用）；
  - 将日常（`run_control.py` / `run_worker.py`）、批量（`batch/scheduler.py` / `batch/stages.py`）、控制面（`runtime/control/runner.py`）与调试面板（`workbench.py` / `script_ops.py`）切换为调用该层；
  - 验收覆盖现有桌面单测与安卓离线批量用例（`tests/core/ondevice/test_ondevice_batch.py`），确保零行为变化。
- **Phase B — 语义缺陷修复（独立提交）**
  - 批量 `_run_script` 与 `_run_locked` / `_run_locked_by_attr` 两条循环统一接入 `return_failure_message` 与 `result.get("error")` 失败判定（命中失败时跳过该脚本 `session.save()`，同步修补 `runtime/control/runner.py:_execute_class_workflow`）；
  - 修复 `_on_batch_worker_finished` 向 `ExecutionRunManager` 正确写入 `terminal_state`（`"failed"` / `"interrupted"` / `"completed"`，其中 `channel_fault` 映射为 `RunState.FAILED`）；
  - 修复 `BatchScheduler.finished_all` 补出 `"failed"` / `"status"` 汇总字段及 `runtime/control/runner.py:523` 对批量失败与通道故障的判定；
  - 补齐专项单测验证失败返回值、终态传播与无头批量结论。
- **Phase C — 无 UI `ExecutionGate` 与 `ExecutionRequest` 落地**
  - 在 `runtime/execution/gate.py` 实现无 UI 并发拦截层（统一 `target → user` 锁序、Windows 后台锁进程 / 前台锁桌面及 `_on_target_window_rebound` 迁锁、暂停放行与恢复前抢占复检），由 `MainWindow.submit_execution(req)`、`PluginRuntime` 与 `runtime/task_cli.py` / `runtime/control/runner.py` 共同调用；
  - 将 `DebugPanel`（`ui/scripts/workbench.py`）、`ui/scene_editor/script_ops.py`、`ui/scripts/record_dialog.py` 及 `plugins/yysls_premium/ui/gather.py`（`GatherRecordingDialog`）接入 `ExecutionGate(mode="debug_test", busy_policy="reject")`，并补齐 `_begin_automation()` 对辅助占用的新启动拦截；
  - 补齐并发冲突拦截单测（ADB/Windows 前后台锁冲突、窗口重绑迁锁、暂停放行与恢复抢占拦截、调试占用期间阻止新启动、CLI `on_busy=wait` 语义保持）。
- **Phase D — 跨端单任务包装收敛（独立可选）**
  - 手机端 `runtime/ondevice/workflow_runner.py` / `runtime/ondevice/task_runner.py`（保留长生命周期 `WorkflowEngine` 复用，避免重复加载 OCR 模型）与旧 `runtime/task_cli.py` 逐步复用 `SingleTaskExecutor`（完成前不对外宣称三端单任务已收口）。
