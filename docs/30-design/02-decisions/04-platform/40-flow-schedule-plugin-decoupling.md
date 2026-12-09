# 任务调度外置插件化与宿主解耦

> 实施状态：Batch 1–5 代码已落地。插件测试、Ruff、mypy 与根仓相关切片通过；外部插件位于
> 独立的 `plugins/` 仓库，根仓不跟踪。
>
> 关联契约：[插件宿主运行接口](22-plugin-runtime.md)、[Flow 调度工作台](38-flow-schedule-workbench.md)、
> [运行控制与作业结果](39-run-control-and-job-outcome.md)。
>
> 修订：调度对象已收敛为 [任务包与任务单元](41-task-package-orchestration.md)；
> 本文的投递路由、运行属主、运行事件契约与插件边界继续有效。

## 背景与现状诊断

当前「任务调度（Flow 调度工作台）」直接内嵌在主仓库中（`src/lvjiang/core/schedule/`、
`src/lvjiang/ui/schedule/`、`config/i18n/*/flow_schedule.yaml`），并与主窗口、日常执行、
批量执行、无头控制面形成多向硬耦合：

1. **投递入口硬分支**：`run_control.py`（日常按钮 + F9）与 `batch_execution.py`（批量按钮
   + F9）直接判断 `is_schedule_mode_enabled()` 并导入 `core.schedule.FlowJob` 调用
   `enqueue_flow_job()`。
2. **运行属主硬编码**：`run_worker.py`、`run_control.py`、`batch_execution.py`、
   `flow_control_tab.py` 直接检查 `metadata["flow_job_instance_id"]` 决定按钮文案、禁用态与
   暂停/停止控制权归属。
3. **主窗口侵入与历史死代码**：
   - `window.py:982-1006` 在左控制区顶部硬编码 `_schedule_mode_bar`（复选框、状态提示、
     `任务调度` 跳转按钮）；
   - `window.py:1284-1311` 直接实例化 `FlowStore` / `FlowCoordinator` / `FlowControlTab`
     并强制 `insertTab(1, ...)`；
   - `window.py:1603-1818` 残留约 215 行未被调用的旧切号/收尾代码（`_finish_flow_item`、
     `_switch_flow_account`、`_run_flow_lifecycle`、`_run_flow_lifecycle_stage`），以及
     `window.py:1291`、`run_control.py:857-866, 1017-1031, 1060, 1122` 的
     `_flow_switch_stop_event` / `_flow_switch_gate_lease` 残留。单任务生命周期现已通过
     `ExecutionRequest.lifecycle`（`window.py:1563`）统一注入，上述代码确认无运行期调用方。
4. **控制面与权限未隔离**：
   - `cli_client.py:767-785, 882-889` 在本地 argparse 中静态定义 `flow list / validate / run`；
   - `core/control/runner.py:636-822`（`list_flows`、`validate_flow`、`_execute_flow`）与
     `core/control/server.py:676-710` 直接依赖 `core.schedule`；
   - 任务调度尚未纳入 `lv1` 权限边界，也未从公开主仓库剥离至外置 `plugins/` 目录。

与此同时，宿主侧已经具备关键前置条件：

- `ExecutionRequest`（`core/execution/gate.py:56`）与 `MainWindow.submit_execution` /
  `submit_execution_ex`（`window.py:1821-1880`）已经收口了 GUI 唯一执行提交入口；
- 外置插件机制成熟：`core/plugins/__init__.py` 按 `plugins/<name>/__init__.py` 自动发现，
  `AppHooks.i18n_directory` 支持插件自带词表，`packaging/package.bat`、
  `packaging/package_unix.py`、`packaging/launcher.py` 已完整支持按 `plugins/` 目录存在与否
  自动发现与打包；
- 已有外置插件范本 `plugins/yysls_premium/`（独立仓库、`lvjiang.apps.*` 挂载、自带 `i18n/`
  与 `tests/`）。

**仓库边界（实施前必须确认）**：`plugins/` 是独立 Git 仓库（`plugins/.git`，
`plugins/README.md` 明确保持独立历史），根仓库 `.gitignore` 的 `/plugins/` 只表示根仓不跟踪。
`plugins/flow_schedule/` 的代码、词表与测试必须在 `plugins` 仓库单独暂存、提交与验证；
根仓库只提交 `src/lvjiang/`、`tests/`、`config/` 的删除与宿主契约改动。

## 目标与边界

- **架构目标**：拆分独立外置插件 `plugins/flow_schedule/`，斩断日常、批量、任务调度三者的
  直接耦合，做到公开主仓库 `src/lvjiang/` **零 `flow_schedule` / `core.schedule` /
  `ui.schedule` 引用**（`ExecutionRequest.source="flow"` 保留为通用来源标签，宿主不据此分支）。
- **产品与权限目标**：
  - 移除左控制区顶部的 `_schedule_mode_bar`；「调度模式」复选框收归插件自身「任务调度」Tab
    第一行 `top_row`（`flow_control_tab.py:292-322`，`工作台` 标签之前）；
  - 批量页「存为预设」通过宿主 `batch_action_builders` 插槽挂载，无插件时整行不渲染；
  - **插件不识别授权状态**：装上插件即可使用，授权变化不影响调度页签、批量动作、控制面动作
    或后台调度线程；
  - 插件以标准 Python 源码形式置于 `plugins/flow_schedule/`，不引入反编译/二进制编译链路。
- **兼容性边界**：
  - 持久化路径 `config/session/flow/`（`workspaces/`、`presets/`、`schedule.json`）与 YAML
    Schema 保持不变，老用户数据无缝继承；
  - 不破坏 `tests/test_app_dependency_gate.py` 与 `tests/test_architecture_gate.py` 既有门禁；
  - 插件测试不进入根仓 `tests/`；在根仓用显式路径运行
    `pytest plugins/flow_schedule/tests`，与 `yysls_premium` 的既有约定一致。

## 目标契约设计

宿主只新增/完善以下通用抽象，不出现任何 `flow` / `schedule` 领域词。

### 1. `SubmissionRouter`（统一投递路由器）

- 归属：`src/lvjiang/core/plugins/runtime.py`（协议定义）与
  `src/lvjiang/ui/main/plugin_runtime.py`（宿主接入）。
- 职责：
  - 日常页（含 F9）和批量页只构造通用投递载荷，不再关心直跑还是入队：
    - `DailySubmission`：`task_id`、`workflow_config`、`username`、`params_override`、
      `target_id`、`launch_draft`；
    - `BatchSubmission`：`batch_group`、`draft_snapshot`、`users`、`units`、`rounds`、
      `target_id`、`launch_draft`。
  - 宿主默认路由器直接走现有直跑路径；
  - 插件在「调度模式」勾选时注册路由器接管提交，并声明：
    - `is_intercepting() -> bool`；
    - `start_action_label() -> str`；
    - `requires_connected_target() -> bool`（入队态返回 `False`）；
    - `submit_daily(payload: DailySubmission) -> bool`；
    - `submit_batch(payload: BatchSubmission) -> bool`。
  - 路由器状态变化时调用宿主 `notify_submission_router_changed()`，由宿主统一刷新日常/批量
    主按钮文案与占用态。

**入队态与按钮判定真值表**（替换现有 `is_schedule_mode_enabled()` /
`_dispatching_from_flow` 两个分散判据）：

| 场景 | router 接管 | 当前运行属主 | 左区主按钮 | 左区占用文案 | 运行控制 |
|---|---|---|---|---|---|
| 空闲直跑 | 否 | 无 | 开始执行 | 无 | 左区 |
| 空闲入队 | 是 | 无 | 加入队列 | 无 | 无 |
| 直跑运行中 | 否 | `direct` | 停止 | 按 `execution_scope` 显示 | 左区 |
| 插件派发运行中 | 是 | `flow_schedule` | 加入队列 | `owner_running_label` | 任务调度页 |
| 插件已卸载但作业仍在跑 | 无路由器 | `flow_schedule` | 加入队列 | `owner_running_label` | 禁用并显示 `owner_control_hint` |

“插件派发运行中”不能再让批量页回到「加入队列」文案，也不能误判为批量页自己的直跑；
判定统一为 `router.is_intercepting() and current_run.owner_id != "direct"`。

### 2. `RunOwner`（通用运行属主）

- 归属：`src/lvjiang/core/execution/gate.py`（扩展 `ExecutionRequest`）与
  `src/lvjiang/ui/main/run_worker.py` / `run_control.py` / `batch_execution.py`。
- 新增字段：
  - `owner_id: str = ""`（空或 `"direct"` 表示左区直跑，插件派发时传插件 ID）；
  - `owner_running_label: str = ""`（左区占用文案）；
  - `owner_control_hint: str = ""`（左区暂停按钮禁用提示）；
  - `owner_meta: dict[str, Any] = field(default_factory=dict)`（宿主透传至
    `run_context.metadata["owner_meta"]`，不解析内部结构）。
- 迁移顺序：Batch 1 只新增 `owner_*`；Batch 2 把宿主消费方全部切到 `owner_id` 后删除
  `flow_id` / `job_instance_id` / `flow_has_batch_teardown` 与 `_flow_meta_from_request`；
  Batch 3 插件派发改用 `owner_meta`。

### 3. `RunEventListener`（通用运行事件）

- 归属：`core/plugins/runtime.py`（事件数据类与监听器协议）与
  `ui/main/plugin_runtime.py`（宿主派发）。
- 事件字段必须完整覆盖现有 `FlowRunOutcome`，不得丢失调度语义：

| 通用事件字段 | 来源（现 `FlowRunOutcome` / 运行上下文） |
|---|---|
| `owner_id` | `ExecutionRequest.owner_id` |
| `task_run_id` / `target_id` / `username` | 运行上下文 |
| `status` | `FlowRunOutcome.status` |
| `error` | `FlowRunOutcome.error` |
| `final_user` | `FlowRunOutcome.final_user` |
| `owner_meta` | 插件自定义：`has_batch_teardown`、`entered_task`、`failed_stage`、`cleanup_ran`、`cleanup_ok`、`cleanup_error` |

- 监听器方法：
  - `on_run_started(event)`：通知手动直跑启动（替代 `notify_manual_run`）；
  - `on_run_finished(event)`：在 `ExecutionGate` 租约释放之后回传终态与 `owner_meta`
    （替代 `run_control.py:660-690` 硬调 `coordinator.on_run_finished`）；
  - `on_stop_requested(event)`：携带 `pause_dispatch: bool`（替代
    `run_control.py:881-887` 硬调 `coordinator.pause_dispatch`）；
  - `on_run_control_changed(event)`：携带 `run_state`（`idle/running/pausing/paused/stopping`）、
    `task_run_id`、`owner_id`、`lifecycle_active`（替代
    `run_control.py:1118-1120` 硬调 `sync_run_control`）。

### 4. 扩展 `PluginRuntimePort`

在 `core/plugins/runtime.py` 补齐插件所需的通用能力，`ui/main/plugin_runtime.py` 全部实现：

- `submit_execution_ex(req: ExecutionRequest) -> tuple[bool, str]`（复用主窗口）；
- `set_submission_router(router: SubmissionRouter | None) -> None`；
- `subscribe_run_events(listener: RunEventListener) -> Callable[[], None]`；
- `find_workflow_config(task_id: str) -> dict[str, Any] | None`；
- `users_dir() -> Path`；
- `current_batch_draft() -> BatchDraftSnapshot | None`（返回批量页当前活动配置组与草稿副本，
  无活动批量页时返回 `None`）；
- `show_status_message(text: str, timeout_ms: int = 4000) -> None`；
- `current_run_snapshot() -> RunSnapshot | None`：只读快照，含 `owner_id`、`task_run_id`、
  `target_id`、`username`、`run_state`、`lifecycle_active`、`metadata` 只读副本；
- `control_current(action: Literal["stop", "pause", "resume"]) -> None`：不需要 `task_run_id`，
  同时覆盖普通运行与仅生命周期阶段，供插件页的运行级按钮使用；
- `resolve_lane_target(preferred: str) -> str`：把 YAML 的 `window/auto/default/空` 解析为当前
  活动目标 ID，其余原样返回（迁移 `_flow_lane_key` 的宿主语义）。

### 5. `AppHooks` 插槽与权限通知

- `AppHooks`（`core/plugins/hooks.py`）：
  - **不新增** `left_header_builders`；
  - 复用 `right_tab_builders`，构建器允许返回 `None`，返回 `None` 时宿主静默跳过不建页签
    （`window.py:1319-1325`）；
  - 新增 `batch_action_builders: list[Callable[[Any, Any], Any]]`（入参 `(host, batch_tab)`，
    返回 `QWidget | None`）。宿主在 `BatchTab` 新增 `_add_plugin_batch_actions()`：查询注册表、
    调用构建器，把非空控件放入统一的 `batch_action_row`；容器内无可见控件时整行隐藏。
    `batch_tab.py:177-189` 的硬编码 `preset_row` 改为该通用容器；
  - 新增可选 `cli_subcommand_builders` 与 `control_action_handlers`，用于外置插件向控制面注册
    动作。**CLI 客户端与服务端是不同进程**：`cli_client.py` 不得静态认识 `flow` 子命令，改为
    读取 `/control/catalog` 的动作元数据并走通用 `lvjiang control <action>` 透传；服务端
    `server.py` 增加通用 `/control/actions/<name>` 路由。
- 授权边界：**插件不识别授权状态**，安装后即可使用。宿主 `core/license` 不提供插件专用的
  订阅接口，插件内也不检查 `has_feature("lv1")`；授权门禁只保留在宿主自身的并发执行等能力上。

## 分批实施过程

每批均需通过 `ruff check`、`mypy --no-incremental src`、相关 `pytest` 切片并独立提交。
`plugins/` 内的提交在 plugins 仓库单独完成。

### Batch 1：清理死代码 + 落地宿主通用契约（不搬业务模块）

- **改动范围**：
  - 删除 `window.py:1603-1818` 死代码及 `window.py:1291`、`run_control.py:857-866, 1017-1031,
    1060, 1122`、`flow_control_tab.py:1457-1462` 中依赖 `_flow_switch_stop_event` /
    `_flow_switch_gate_lease` / `flow_job_instance_id` 的死分支；
  - 同步测试与门禁：
    - 删除 `tests/ui/test_flow_schedule_workbench.py` 中直接调用已删方法的用例
      （`test_flow_account_switch_injects_batch_lifecycle_variables`、
      `test_flow_item_finish_runs_after_job_not_before_dispatch`、
      `test_lifecycle_pause_shares_run_layer_state_machine`）及 `_flow_switch_*` 夹具字段；
    - `tests/test_architecture_gate.py` 的 `THREE_ARG_GETATTR_SELF_RATCHET["ui/main"]` 按本批删除后
      的实际数量收紧（本批删除 9 处，ui/main 由 285 降到 276）；该分支其余目录的棘轮值已在既有
      本地提交中过期，不在本批范围内一并放行。
  - 在 `core/execution/gate.py` 为 `ExecutionRequest` 新增 `owner_id` / `owner_running_label` /
    `owner_control_hint` / `owner_meta`（暂不删除旧 `flow_*` 字段）；
  - 在 `core/plugins/runtime.py` 与 `ui/main/plugin_runtime.py` 落地 `SubmissionRouter`、
    `RunEventListener`、`RunSnapshot`、`BatchDraftSnapshot` 与扩展后的 `PluginRuntimePort`；
  - 在 `core/plugins/hooks.py` 新增 `batch_action_builders`，并在 `MainWindow._add_plugin_tabs`
    支持构建器返回 `None` 时静默跳过。
- **验证**：全量现有 `pytest`、`ruff`、`mypy` 零回归。

### Batch 2：剥离左控制区与日常/批量对调度的硬编码

- **改动范围**：
  - 移除 `window.py:982-1006` 左控制区顶部 `_schedule_mode_bar` 及
    `_refresh_schedule_mode_bar` / `_open_flow_control_tab`；
  - 将「调度模式」复选框迁入 `FlowControlTab._setup_ui` 第一行 `top_row` 最左侧（`工作台`
    标签之前），勾选时注册 `SubmissionRouter`；
  - 改造 `run_worker.py`、`run_control.py`、`batch_execution.py`、`batch_tab.py`：
    - 日常/批量提交（含 F9）改为构造通用载荷并走 `SubmissionRouter`；
    - 占用态与暂停提示改为读 `RunOwner` / `RunSnapshot`；
    - 启动、结束、停止、按钮刷新改为触发 `RunEventListener`；
    - 删除 `_flow_meta_from_request` 与 `ExecutionRequest` 的 `flow_id` /
      `job_instance_id` / `flow_has_batch_teardown`；
    - 批量页「存为预设」改由 `batch_action_builders` 注入；主仓库内过渡适配器提供与现状等价的
      按钮与弹窗，`batch_execution.py` 移除 `_on_save_as_flow_preset`；
  - 过渡适配器把主仓库内现有 `core/schedule` 与 `ui/schedule` 挂到新契约上运行。
- **验收标准**：`run_control.py`、`run_worker.py`、`batch_tab.py`、`batch_execution.py`
  对 `core.schedule` / `flow_job_instance_id` / `_flow_coordinator` /
  `is_schedule_mode_enabled` / `_dispatching_from_flow` 引用归零；按钮状态真值表逐项有测试。

### Batch 3：整块迁出调度模块与控制面/CLI（合并原 Batch 3/4 的迁移部分）

**顺序要求**：先迁控制面与 CLI，再删除 `src/lvjiang/core/schedule/`，两者必须在同一批完成，
避免中间状态 `ImportError`。

- **改动范围**：
  - 新建 `plugins/flow_schedule/`（plugins 仓库）：
    - `__init__.py`（导出 `hooks = AppHooks(id="flow_schedule", ...)`）；
    - `core/`（迁入 `src/lvjiang/core/schedule/*`）；
    - `ui/`（迁入 `src/lvjiang/ui/schedule/*`、`_FlowDispatchBridge`、派发逻辑与批量存为预设
      弹窗）；
    - `control/`（迁入 `core/control/runner.py` 的 `list_flows` / `validate_flow` /
      `_execute_flow` 与 flow 动作注册）；
    - `i18n/`（**扁平结构**：`zh_CN.yaml` 基准 + 11 个非中文 `<lang>.yaml`，由
      `AppHooks.i18n_directory` 加载）；
    - `tests/`（迁入 `tests/ui/test_flow_schedule_workbench.py`、
      `tests/core/test_flow_step1_and_protocol_regressions.py`、`tests/core/test_schedule_core.py`、
      `tests/core/test_control_flow_cli.py`）。
  - 删除主仓库 `src/lvjiang/core/schedule/`、`src/lvjiang/ui/schedule/`、
    `config/i18n/*/flow_schedule.yaml`，以及 `window.py`、`_host.py`、`run_control.py` 中所有
    剩余调度属性与导入；
  - `core/control/runner.py` 删除 `kind=flow` 分支与 flow 函数，`core/control/server.py` 删除
    `/control/flows*`，改为通用动作注册；
  - `cli_client.py` 删除静态 `flow` 子命令，改走 `/control/catalog` + 通用
    `lvjiang control <action>`。
- **验收标准**：
  - 删除或移走 `plugins/flow_schedule/` 启动主程序：零报错、零调度 UI、直跑与批量完全正常；
  - 放回插件（`--all-plugins` 或 `-reg flow_schedule`）：任务调度全功能正常；
  - `pytest plugins/flow_schedule/tests` 与根仓相关切片全绿；
  - 根仓 `pytest` 不再收集任何 `core.schedule` / `ui.schedule` 引用。

### Batch 4：插件与授权解耦

- **改动范围**：
  - 插件内不引用 `has_feature("lv1")`，也不订阅授权变化；只要插件被加载即完整注册页签、
    批量动作、控制面动作并启动 `FlowCoordinator`；
  - `right_tab_builders` / `batch_action_builders` 不再因授权状态返回 `None`，
    `cli_client.py` / 控制面动作入口也不校验授权；
  - 宿主 `core/license` 保留自身并发执行等门禁，但不再为插件提供变化订阅接口。
- **验收标准**：插件加载后三处入口（页签、批量动作、控制面动作）立即可用；未加载插件时
  GUI 零调度入口、后台无 `FlowCoordinator` 线程；授权状态变化不影响插件运行。

### Batch 5：测试拆分、架构门禁锁死与打包验证

- **改动范围**：
  - 主仓库 `tests/ui/execution/test_execution_feedback.py` 改用轻量假插件验证
    `SubmissionRouter` + `RunOwner` + `RunEventListener` 契约，并新增
    `AppHooks.batch_action_builders` 与 `None` 静默跳过单测；
  - 验证 `packaging/package.bat`、`packaging/package_unix.py` 与 `scripts/ci/docs_check.py`
    在含/不含 `plugins/flow_schedule/` 两种构建下均正常通过；
  - 确认插件仓自己的 `ruff` / `pytest` 命令写入 `plugins/README.md`。
- **验证**：根仓与 plugins 仓库分别全绿。

## 关键风险与规避

- **右区 Tab 恢复错位**：保存状态新增 `right_tab_key`，恢复时优先按稳定 key 匹配（插件页签
  声明 `ui_page_key`），旧配置没有 key 时回落到索引，避免插件页签增删后静默打开错误页面。
- **历史调度状态遗留**：老用户目录里可能已有 `config/session/flow/schedule.json` 且
  `dispatch_enabled=true`；插件加载后 `FlowCoordinator` 冷启动必须强制暂停派发，升级后不能
  在无人值守时自动开跑。
- **插件 i18n 加载失败**：`load_app_i18n` 只认 `<dir>/<lang>.yaml` 与 `zh_CN.yaml`；不得直接
  复制 `<lang>/flow_schedule.yaml`，必须先合并为扁平词表。
- **i18n 覆盖守卫失效**：`tests/core/test_i18n_literal_coverage.py` 只扫 `src/`，代码迁出后
  插件的 `tr()` 字面量不再受根仓检查；由插件仓测试承接该职责。
- **静态类型检查**：`plugins/` 不在根仓 `mypy` 路径中；宿主新增契约必须带完整类型注解，
  插件仓自行运行 `ruff` / `mypy`。
- **仓库边界**：`plugins/` 改动单独提交、单独推送；不得混入根仓提交，也不得用根仓
  `git add` 越界。
