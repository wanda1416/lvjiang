---
title: PC 端 Flow 调度任务工作台设计方案
status: active
---

# PC 端 Flow 调度任务工作台设计方案

状态：已实现（前置执行层收口与唯一提交契约见 [执行入口收口与统一并发拦截层](37-execution-convergence-and-gate.md)）。

> 修订：作业/批量的派发分叉与队列语义已由 [任务包化调度](41-task-package-orchestration.md) 取代；
> 本文的三层正交模型、条件门控与运行控制边界继续有效。

## 一、背景与设计原则

当前 PC 端支持「日常 / 批量 / 调律」直接提交运行，并通过 [本地控制面与薄壳 CLI](36-local-control-plane-and-thin-cli.md) 支持外部脚本串联；但跨天无人值守挂机场景（如每天 `05:01` 自动执行 `19×N` 日常批量、闲时叠加「每次 100 条的循环炸鱼」、以及某角色心力超过 `540` 时自动插队清心力）仍缺少统一的原生调度层。

本方案遵循 5 条核心原则：

1. **默认模式不变（提交即运行）**：关闭调度时，左区「日常 / 批量」点击执行仍直连现有统一执行入口，零心智负担。
2. **复用唯一提交契约与无 UI 门禁**：所有作业最终均封装为 [08.1](37-execution-convergence-and-gate.md) 定义的 `ExecutionRequest`，经无 UI 的 `ExecutionGate` 投递执行，绝不另起平行执行通道。
3. **协作式条件门控 + 优先级队列**：长时任务（如炸鱼）拆为原子切片（每次 100 条 + `loop` 重投），调度器只在作业边界做决策，不做运行中硬抢占；按 `(priority 降序, 队列顺序 升序)` 选取满足执行时机的作业。
4. **明确进程归属与平台边界**：
   - **本机 Windows 窗口车道**：常驻 Flow 调度器运行在**已定位该窗口的 GUI 主进程内**（当前无头控制面 `core/control/runner.py` 仅走 `open_adb_target_with_leases` / `run_env="android"`，不驱动 Windows 窗口）。
   - **无头 `lvjiang-cli flow run`**：第一期显式限定驱动 **Android（ADB）目标**；运行常驻 Flow 时将活跃触发器与等待队列纳入 `ControlServer.is_busy()` 活跃态以阻止默认 30 秒空闲退出（遵循既有 `config/session/control.json` + HTTP/SSE 契约），并在 Batch 2 落地时同步修订 [本地控制面与薄壳 CLI](36-local-control-plane-and-thin-cli.md) 的旧边界约定。
5. **GUI 动态持久化与 CLI 固定剧本同源**：对 GUI 而言，Flow 工作台是可随时切换、随时编辑并实时持久化的动态工作区；对 CLI 而言，同一份 `.flow.yaml` 可只读加载执行固定流程。

## 二、总体架构与统一执行路由

```
【调度关闭（默认直跑）】
  日常 / 批量 ─────────────────────────────────────────▶ MainWindow.submit_execution(ExecutionRequest)
                                                               │
【调度开启（Flow 调度模式）】                                   ▼
  日常 / 批量（仅这两类；调律不进首期调度） ─┐             ExecutionGate（core/ 无 UI 唯一门禁）
  触发器（时间 / Profile 数值）            ├──▶ Flow 调度中心 ──┘
  循环切片重投（如 100 条炸鱼）            ─┘   (busy_policy=wait)
```

- **调律边界（显式取舍）**：调律启动（`tuning_tab._start_tuning`）绑定专属配置、`prepare_tuning` 与 `TuningProgressHub`（`configure` 闭包依赖实时 UI 进度组件，类似插件专用入口如 `GatherTab` 均不硬塞进 `kind: task | batch`）。**Batch 3 明确不将调律纳入 Flow 队列**（调律继续走 `ExecutionGate` 互斥直跑；后续如需排程另行定义第三种 `kind: tuning` 快照）。
- **线程边界**：调度循环必须运行在独立后台线程，严禁在 UI 线程轮询或由工作线程直接改表格；所有队列与状态刷新经 Qt 信号排队回 GUI 主线程。

## 三、三层正交数据模型

为避免批量配置组（通常仅维护 3 组）因组合膨胀，同时兼顾“随时流水插单”和“条件自动触发”，调度层划分为三层正交对象：

| 层级 | 归属与持久化 | 职责 | 典型用例 |
| :--- | :--- | :--- | :--- |
| **1. 预设集（`presets`）** | `config/session/flow/presets/<preset_ws_id>.flow.yaml`（CLI 单文件亦可内嵌 `presets`） | 沉淀带固定 `preset_id` 的批量/单任务快照与常用触发模板，不增加 `batch.json` 配置组数量；供运行工作台按需导入 | 维护「日常 19×N」「周常」「清心力」「炸鱼 100 条」等固定预设集；新建或切换运行工作台时整套复制或勾选导入 |
| **2. 触发器（`triggers`）** | 归属各运行工作台（`config/session/flow/workspaces/<flow_id>.flow.yaml`） | 显式区分**触发时机（何时提交进队列）**与**执行时机（入队后何时允许开跑）**，条件成立时自动实例化指定 `preset` 并投递 | ① 触发时机每天 `00:00` 提交 `daily_19xN`，执行时机设为 `>= 当日 05:00:00`；② 触发时机 `心力 > 540` 提交 `clear_xinli`，执行时机为立即 |
| **3. 运行工作台流水队列（`jobs`）** | 定义态落 `config/session/flow/workspaces/<flow_id>.flow.yaml`；运行态落 `config/session/flow/schedule.json` | 当前工作区实时待执行列表；导入即独立副本，随时增删改排序、改优先级/执行时机、按批量维度编辑快照 | 00:00 后提前在控制台看到 05:00 日常并可临时微调当日条目；低优 `fish_100` 循环填缝 |

### 1. 批量预设快照与状态分层边界（对齐 `06-batch-state-layers.md`）

术语按三层统一：**预设**（一条可投递的快照）⊂ **预设集**（一个 `.flow.yaml`，代码中的 preset workspace，可含多条预设）⊂ **预设库**（`config/session/flow/presets/` 目录，存放多个预设集）。

严格遵守 [批量状态分层](../../01-architecture/06-runtime/06-batch-state-layers.md) 既定边界：

- `execution_unit_key` 与五段生命周期工作流路径**始终归属配置组定义（`batch.json`）**，Flow 预设与草稿**不得重复存储生命周期路径或 `execution_unit_key`**，避免平行事实来源；
- 批量预设与队列项仅保存 `batch_group` ID + 标准 `BatchRunDraft` 字段（`tasks.order/checked`、`users`/`units`、`rounds`、`unattended`、`allow_portrait`、`workflow_params`）；
- **防静默增项规则**：派发批量作业时，**不得**直接调用会按默认勾选追加新候选的 `BatchRunDraft.reconcile()`；改为只做**只剪不增校验**——剔除配置组中已删除/失效的任务或用户并记警告日志，若 `batch_group` 已不存在则直接报错标为不可用；派发瞬间将最终解析结果深拷贝冻结为 `BatchRunSpec` 存入运行态。

### 2. 触发时机与执行时机分离、优先级与完整语义

- **两段时机显式分离（全部使用墙钟时间 `datetime.now()`）**：
  - **触发时机（`trigger.when`）**：决定何时自动向运行工作台提交作业（`daily_time` 或 `profile`）；
  - **执行时机（`job.condition` / `trigger.emit.condition`）**：决定作业入队后何时允许派发，支持 `time_after: "YYYY-MM-DD HH:MM:SS"` 与可选 `time_before: "YYYY-MM-DD HH:MM:SS"`。
- **跨夜与晚启动规则（全部写死）**：
  - **模板变量**：支持 `${today}`（当日 `YYYY-MM-DD`）与 `${tomorrow}`（次日 `YYYY-MM-DD`）；GUI 中用户通过 24:00 制输入 `HH:MM` 设置执行时机时，**提交瞬间即固化为下一个未来绝对时间戳**（如 `23:00` 输 `05:01` 自动固化为次日 `05:01:00`），彻底杜绝 23:00 求值误判。
  - **`daily_time` 晚启动补投**：每条 `daily_time` 触发器提供 `catch_up: true | false`（默认 `true`）；若调度器在 `08:00` 才启动（已过 `00:00`），对照 `schedule.json` 中记录的 `last_triggered_date`：若不等于今天且 `catch_up == true`，则立即补投一次并写 `last_triggered_date = today`；若 `catch_up == false` 则跳过今日等明日。
  - **`time_before` 窗口过期**：当墙钟已超过 `time_before` 且作业尚未开始执行时，调度器自动将其标记为 `expired` 并移出待执行队列，避免死等在队列里。
- **默认优先级梯队与拖拽规则**：
  - 默认三档优先级：**循环填缝 `0`（如 `fish_100`）< 手动普通加入 `1` < 定时/高优触发 `2`**，确保手动临时加入的普通任务天然排在循环炸鱼之前，定时高优任务排在普通任务之前；
  - 调度筛选公式：取所有 `enabled == true` 且满足执行时机的队列项，按 `(-priority, order)` 取第 1 条；
  - **拖拽排序语义**：拖拽与上移/下移**只修改同优先级内的 `order`，绝不暗改 `priority`**（跨优先级调整须显式改优先级数值）。
- **流转语义（`repeat`）与 `once` 失败处置**：
  - 队列 Job 仅保留 `once`（默认）与 `loop` 两种（每日重复统一由 `triggers (daily_time)` 投递）：
  - **`once` 正常完成或失败**：均移出活跃待执行队列，归入近期完成/失败记录（失败时保留错误摘要，**不自动重试**）；**目标/用户被占用不算失败**，作业保留在队列并按 5 秒间隔重试（见下文「忙时重试」）；
  - **`loop` 正常完成**：清零连续失败计数，重置为待执行放回同优先级末尾；
  - **`loop` 失败退避与熔断**：按阶梯退避（`30s → 120s → 300s`）写入运行态 `retry_after`，连续失败达 `max_consecutive_failures`（默认 `3`）时自动熔断禁用并标红原因。
- **忙时重试**：协调器派发时若目标或用户被其他运行占用，不阻塞 UI 线程、也不把作业判失败；作业保留在队列并写 `retry_after = now + 5s`，下一轮继续按 `(-priority, order)` 竞争派发。
- **F10 / 手动停止 vs F11 暂停**：
  - **F10 / 手动停止**：中止当前作业并**同步将调度器切入「暂停派发」状态**，避免 1 秒后自动拉起下一条或重启 `loop` 作业；如需跳过当前项继续后续队列，使用队列行内的「跳过当前项」按钮；
  - **「跳过当前项」**：只中止当前作业、**不暂停派发**；被中断的 `loop` 作业移到同优先级队尾，保证恢复后继续下一条而不是立刻重跑同一条；
  - **F11 暂停/恢复**：仅挂起/恢复当前运行线程（目标游戏继续运行），**属于同一作业中途暂停，绝不清空 `current_user`，也不触发重切号**；调度暂停期间墙钟越过 `time_after` 时，恢复派发后条件应立即为真。

### 3. Profile 数值触发与分频求值

- 复用 `lvjiang.core.profile.service.profile_read_all()` 实时推算 `regen` 数值，自动跳过 `locked == True` 与未采集条目；由于 `profile_read_all()` 返回按 `model_type -> key` 嵌套的结构，求值器需通过 `get_profile_config().get_model_type(key)` 定位对应模型桶；支持 `user`、`users`、`users: "*"` 搭配 `exclude_users`，多用户命中按列表稳定顺序入队。
- **分频求值**：队列时间条件 1 秒纯内存检查；Profile 触发器保留 **30 秒低频轮询**（心力仅随时间恢复、无新写入时不会触发更新事件），同时订阅 `core/profile/events.py` 的 `observe_updates`（回调参数为用户名）在有新写入时即时复核该用户。`profile_action` / `profile_observe` / `sync_write_adapter` / DSL 写入均在提交后触发 `notify_updated()`，`events.py` 以锁保护观察者列表。
- **双重防死循环闸门**：① 在途去重（同 `(trigger_id, matched_user)` 在队列中已有**启用且未熔断**的未完成作业时不重复投递；禁用/熔断的作业不占位，避免永久阻塞后续触发）；② 更新/冷却门禁（记录上次触发时的 `event_at` 与时间戳，在 `event_at` 变化或超过 `cooldown_minutes` 前不重复触发）。

### 4. 切号职责一刀切（消除与批量生命周期双重切号）

为避免 Flow 切号与 `BatchScheduler` 的 `prepare_item` 叠成两套：

- **批量作业（`kind: batch`）**：切号与生命周期**完全交给 `BatchScheduler`**，Flow 调度中心**绝不**为批量作业前置调用 `account_switch`；批量作业结束后，**仅当用户模式**正常完成且配置组未设置 `batch_teardown` 时，将批次最后停留的角色回写到 `lane.current_user`（属性单元模式或其余情况强制置 `session_clean = False`）。
- **单任务作业（`kind: task`）**：使用 Flow 自身的 `defaults.account_switch`（可被单条 Job 覆写）：
  - `mode: auto`：仅当 `next_job.user == lane.current_user` 且 `lane.session_clean == True` 时免切直连，否则先跑 `finish_item`（若配置）+ `prepare_item`；
  - `mode: always`：每次必切；
  - `mode: never`：**不执行切号、直接按当前游戏画面运行**（不拦截，适用于明确免切号的通用/当前角色任务）。
  - **切号执行约束**：切号步骤经 `ExecutionGate` 获取目标与用户租约，结束后释放；`engine.execute` 的返回值按统一失败协议检查，失败即中止派发；引擎传入 `stop_check`，F10 可中止切号；`mode: auto` 需要切号但未配置准备流程时判失败，不允许静默按当前角色运行。
- **强制失效规则**：暂不做跨进程外部占用的过度探测，默认假设本车道持续持有会话；仅在发生软件重启、调度器从「暂停派发」恢复（不含 F11 作业中途暂停）、本进程人工直跑、上一作业失败/中止、或批量含 `batch_teardown` 时，强制清空 `lane.current_user` 并置 `session_clean = False`。

### 5. 定义态与运行态的严格落盘边界与单一写入者

- **全部运行态统一归口 `config/session/flow/`**（经 `core/paths.session_directory(config) / "flow"` 解析，不放 `config/local/`，不拆平行顶层目录）：
  - **定义态（`config/session/flow/workspaces/<flow_id>.flow.yaml` 与 `presets/<preset_id>.flow.yaml`）**：只存可编辑配置（`defaults`、`presets`、`triggers`、`jobs` 定义与 `order`）。由**单一写入者（`FlowStore`）**串行化读改写：同一实例内用 `FlowStore.transaction()` 覆盖「load → 求值/外部读取 → save」整段，单次落盘再结合 `core/config.dump_yaml()` + `core.fs_util.atomic_write_text()` + `.locks/` 跨进程锁，杜绝触发器线程与 GUI 拖拽并发覆写；GUI 托管文件由程序规范化重写、不保留手写注释。
  - **运行态（`config/session/flow/schedule.json`）**：严格按 `core/json_files.py` 规范写入（UTF-8、`ensure_ascii=False`、2 空格缩进），加入 `config/session/.gitignore` 忽略且不同步，集中存放所有易变运行字段：`active_flow_id`、调度派发状态（重启默认暂停派发）、各触发器 `last_triggered_date` 与冷却记录、各车道 `LaneSessionState`、每条运行中/退避中作业的 `job_instance_id`、**深拷贝冻结的运行快照**、`retry_after`、连续失败计数与熔断标记，以及近期完成/失败/过期记录。
- **id 与车道键**：工作台/预设 id 只允许字母、数字、下划线与连字符（拒绝路径分隔符与 `..`），落文件名前校验；车道键取**实际执行目标**（GUI 为活动目标 id，无头回退 `defaults.target`），人工直跑失效、队列展示与清空绑定角色共用同一键。
- **热编辑与切换 Flow 并发安全**：正在执行的作业读取 `schedule.json`/内存中的冻结快照，与定义态对象完全隔离；运行中切换 Flow 时，旧作业的 `on_run_finished` 回调按 `(flow_id, job_instance_id)` 精确归位到原 Flow，不误写新 Flow。

## 四、统一 Flow 描述语言（YAML Schema）

```yaml
type: lvjiang.flow
version: 1
id: daily_and_fishing
name: 日常与挂机炸鱼

defaults:
  target: window                    # window | auto | android:<24-hex>
  unattended: true
  # 仅作用于 kind: task 单任务；kind: batch 的切号完全由 BatchScheduler 负责
  account_switch:
    mode: auto                      # auto | always | never
    prepare_item: batch/prepare_item.wf
    finish_item: ""
    recover_unattended: batch/recover_to_login.wf
    params: {}

# 可选内嵌预设（从 config/session/flow/presets/<preset_ws_id>.flow.yaml 导入后的独立副本，
# 或 CLI 单文件自包含定义）
presets:
  daily_19xN:
    name: 19号日常组合
    kind: batch
    batch_group: daily_main         # 调度单元与生命周期路径均由 batch.json 定义
    draft:                          # 标准 BatchRunDraft 字段，不含 execution_unit_key
      rounds: 1
      unattended: true
      allow_portrait: false
      tasks:
        order: [task_a, task_b]
        checked: [task_a, task_b]
      users:
        order: [u1, u2]
        checked: [u1, u2]
      units: {}
      workflow_params: {}

  clear_xinli:
    name: 清心力
    kind: task
    task_id: clear_xinli            # 须符合 SCRIPT_ID_RE（不含冒号）
    params: {}

  fish_100:
    name: 炸鱼100条
    kind: task
    task_id: gather_zhayu
    user: fisher_main
    params:
      max_loops: 100

triggers:
  - id: midnight_prepare_daily
    name: 零点预提交当日日常
    enabled: true
    when:
      kind: daily_time
      at: "00:00"
      catch_up: true                # 晚于 00:00 启动且今日未触发时自动补投
    emit:
      preset: daily_19xN
      priority: 2
      repeat: once
      condition:
        time_after: "${today} 05:00:00"

  - id: xinli_guard
    name: 心力超540自动清理
    enabled: true
    when:
      kind: profile
      users: "*"
      exclude_users: []
      key: xinli
      op: ">"
      value: 540
      cooldown_minutes: 60
    emit:
      preset: clear_xinli
      user: "${matched_user}"
      priority: 2
      repeat: once

jobs:
  - id: job_fish_loop
    name: 循环炸鱼100条
    enabled: true
    preset: fish_100
    priority: 0                     # 循环填缝默认 0，低于手动普通提交 (1) 与定时高优 (2)
    repeat: loop                    # 仅支持 once | loop
    max_consecutive_failures: 3
    condition: {}
```

`defaults.unattended` 作用于 `kind: task` 的单任务引擎（派发时随请求传入）；`kind: batch` 的无人值守仍以预设草稿的 `draft.unattended` 为准，两者不互相覆盖。

## 五、PC 端 GUI 交互设计

### 1. 调度模式总开关与左区协同

- 主窗口提供显式「**启用调度**」开关（默认关闭）。
- **关闭时**：左区「日常」「批量」直连 `MainWindow.submit_execution(ExecutionRequest)` 立即执行。
- **开启时**：
  - 左区「日常」「批量」点击提交改为向当前激活工作台的流水队列追加一条 `priority: 1`、`repeat: once`、无条件的 Job（状态栏轻量反馈，不弹窗打断）；
  - 左区「批量」Tab 新增「**保存为预设快照**」入口，将当前草稿保存至指定预设集或当前工作台的内嵌预设；
  - 队列中单任务/预设的参数编辑**直接复用现有 `ui/widgets/task_param_form.py`（`TaskParamForm`）**——该控件本身无持久化逻辑，调用方记录 `baseline = form.collect()` 并只把差量写入作业副本即可（绝不回写 `get_wf_config` 或用户参数），不另建参数表单；批量生命周期参数复用 `ui/batch/lifecycle_params.py`（`LifecycleParamsPanel`）。

### 2. 右区新增「任务调度」Tab

在右区 `运行日志 / 用户总览 / 用户信息`（及插件页签 `备战方案 / 调律管理`）旁新增 `任务调度` Tab（所有新增下拉框强制使用 `AutoWidthComboBox`）：

1. **顶部工作区控制条**：
   - **工作台选择下拉框（`AutoWidthComboBox`）** + 管理菜单（新建空白 / 从预设集新建 / 从预设导入条目 / 复制 / 导入 YAML / 导出 YAML / 删除）；
   - **调度派发启停按钮**（启动调度 / 暂停派发）；
   - **车道状态标签**：显示当前在线角色（支持手动清空以强制下次切号）与运行中作业摘要。
2. **中部待执行流水队列（主视图）**：
   - 支持拖拽与上移/下移（仅调整同优先级内 `order`）；
   - 行内展示：启用复选框、优先级徽标、名称与类型标签、角色或 `N人×M项` 摘要、执行时机（`立即` 或 `>= 12-09 05:00`）、状态（`运行中` / `就绪` / `等待条件` / `冷却退避` / `已熔断`）；
   - 行操作：设执行时机（24:00 制输入 `HH:MM` 自动固化为下一个未来 `YYYY-MM-DD HH:MM:SS`，支持手动改日期/设 `time_before`/清空）、按批量维度编辑独立 `draft`、经 `TaskParamForm` 编辑单任务参数副本、切 `once / loop` 与优先级、跳过当前项、复制、移除。
3. **底部子页签：「预设与导入」「触发规则」「切号配置」**：
   - **预设与导入**：左右两栏结构对齐（各两行：标题行 + 操作行，缺的按钮留空，两栏列表顶端齐平）。左栏标题「**本工作台**」，列出当前运行工作台内嵌的预设快照；右栏标题「**预设配置**」，即预设库（`config/session/flow/presets/`）下的预设集。两侧操作**等价**：都提供**新增 / 编辑 / 删除 / 投递到队列**（按钮、双击与右键菜单同效），差别只在归属——左侧读写当前运行工作台的 `presets`，右侧读写选中的预设集；左侧另有**复制到预设库**把内嵌预设拷进当前预设集（标识冲突时自动加后缀，不覆盖已有条目），右侧另有勾选**导入选中**把库内预设拷进当前工作台。预设集本身支持**新建 / 重命名 / 删除**（重命名只改显示名，预设集 id / 文件名不变），库内单条预设可**重命名预设**（只改 `preset.name`，`preset_id` 不变）；新增预设遇到已存在的 `preset_id` 时拒绝覆盖并提示。删除预设与删除预设集均二次确认。**导入 YAML 前先用 `validate_flow_workspace` 校验**（Schema、引用、id、执行时机格式），有错拒绝落盘并提示；
   - **触发规则**：分别配置**触发时机**（`daily_time` 含 `catch_up` / `profile` 含 `exclude_users` 与冷却）与**执行时机**（立即或 `${today}`/`${tomorrow}` 时间）；
   - **切号配置**：配置单任务默认 `account_switch` 策略、切号工作流及参数。
4. **界面状态持久化**：队列与子页签的**上下分割比例**、预设页两栏的**左右分割比例**分别存 `interface.json` 的 `ui_state.flow_schedule.splitter_sizes` 与 `presets_splitter_sizes`（经 `update_ui_page_state` 浅合并，两个字段互不覆盖），下次打开按保存比例恢复；未记录或记录非法时用布局默认值。

## 六、CLI 与无头控制面接入

Flow 调度迁出为外置插件后（见 [40](40-flow-schedule-plugin-decoupling.md)），无头入口走通用动作：

- `lvjiang-cli control flow_list`：列出本地 `config/session/flow/workspaces/` 中的全部 Flow 工作台；
- `lvjiang-cli control flow_validate --payload '{"path_or_id": "<id>"}'`：检查 YAML Schema、
  引用的预设、`batch_group`、`task_id` 与切号工作流；
- `lvjiang-cli control flow_run --payload '{"path_or_id": "<id>"}'`：通过无头控制面只读加载指定
  Flow 并启动调度循环；动作执行期间计入 `ControlServer.is_busy()`，阻止 30 秒空闲退出，
  `/control/stop` 可传递停止信号。

无头入口**不接单任务切号**：插件构造的 `FlowCoordinator` 没有 `account_switcher`，
`kind: task` 作业按当前在线角色执行。多用户的 Flow 请走 GUI 调度，或在无头侧保证所有单任务
作业使用同一个已在线角色。

## 七、分批实施计划与验收门禁

每批均以「静态检查（`ruff` / `mypy`）+ 定向单元测试 + 文档同步」为完成门禁（前置依赖 [08.1](37-execution-convergence-and-gate.md) Phase A–C）：

- **Batch 1 — 核心调度内核、存储与前提配套（`src/lvjiang/core/schedule/`）**
  - 实现 `models.py`、`store.py`（单一写入者原子读写 `config/session/flow/` 下的 `workspaces/*.flow.yaml`、`presets/*.flow.yaml` 与 `schedule.json`，后者加入 `config/session/.gitignore`）、`evaluator.py`（墙钟时间门控、`daily_time` `catch_up`、`${today}`/`${tomorrow}`、`time_before` 过期、30s 轮询 + `observe_updates` Profile 触发与双重去重）、`coordinator.py`（`(-priority, order)` 派发、`once/loop` 流转与退避熔断、单任务切号状态机与 F11/暂停派发区分）；
  - 补齐 3 处配套：① 给 `core/profile` 正常写路径接入 `after_commit -> notify_updated(username)` 并给 `events.py` 加锁；② 将无 UI `BatchConfigItem + BatchRunDraft → BatchRunSpec` 构筑预检下沉到 `core/batch/` 并实现“只剪不增校验”；③ 为 `BatchScheduler` 补充只读 `final_user`（仅用户模式正常结束且无 `batch_teardown` 时提供）；
  - 跑定向单测覆盖全部调度边界（不必默认全仓 pytest）。
- **Batch 3 — PC 端调度路由与右区「任务调度」Tab（先打通 PC 真机闭环）**
  - 基于 `08.1` 的 `MainWindow.submit_execution(ExecutionRequest)` 接入「启用调度」开关（覆盖日常与批量，不含调律），队列单任务参数复用 `TaskParamForm`（调用方按基线 diff 写副本）；
  - 新增右区「任务调度」Tab（后台调度线程 + Qt 信号排队刷新 UI、`AutoWidthComboBox` 工作台切换器、动态流水队列拖拽排序、执行时机编辑、按批量维度编辑 `draft`、F10 急停联动）以及「批量」Tab 的「保存为预设快照」入口。
- **Batch 4 — GUI 预设导入、触发规则与切号可视化管理**
  - 补全「任务调度」Tab 内的「预设与导入」「触发规则」「切号配置」管理面板及 YAML 导入/导出；
  - 完成 PC 端到端回归测试。
- **Batch 2 — CLI 与无头控制面接入（Android ADB 目标）**
  - 在 `core/control/` 接入 `FlowCoordinator` 适配器、`flow list / validate` 校验接口与 `ControlServer.is_busy()` 常驻保活，同步修订 [本地控制面与薄壳 CLI](36-local-control-plane-and-thin-cli.md)；
  - 在 `cli_client.py` 与 `__main__.py` 增加 `flow list / validate / run` 子命令（严守纯标准库约束与 AST 守卫测试），完成后按文档生命周期归档定型设计至 `docs/30-design/`。
