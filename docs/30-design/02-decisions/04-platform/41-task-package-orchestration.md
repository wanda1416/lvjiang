# 任务包化调度与执行编排方案

状态：已实现。调度路径按任务包与任务单元派发；调度关闭时的直跑与无头批量路径保留原有语义。

## 背景与问题

当前 Flow 调度把“任务包”和“任务单元”压在同一层 `FlowJob` 上，用
`kind: task | batch` 区分两条派发路径。批量配置组被整体冻结为一份
`BatchRunSpec`，作为一次宿主批量执行提交，导致：

- 批量在调度器眼里不可拆分，运行期间独占车道；新提交的高优任务只能等整批结束；
- 队列里一条批量作业只占一行，子任务进度只存在于左区批量页，调度侧不可见；
- `repeat: once` 的作业完成后直接从工作区删除，只留一条无 UI 的
  `recent_records` 摘要，历史编排不可恢复；
- “待执行队列”只适合展示待派发项，无法承担编排文档与历史记录的职责；
- 单任务与批量各有一套派发、结果归位和生命周期判断，语义容易再次分叉。

现有设计见 [38 Flow 调度工作台](38-flow-schedule-workbench.md)
与 [40 调度插件化](40-flow-schedule-plugin-decoupling.md)。
本方案改变其中两条既定取舍：作业边界不再以“整包批量”为单位；`once` 完成后不再从工作区删除。

## 目标与非目标

### 目标

- 统一调度对象：只有任务包，单一任务只是 `1×1×1` 的任务包。
- 调度器每次只派发一个任务单元，派发后重新参与优先级竞争。
- 工作区持久化全部编排与历史，由用户显式清理；预设保持为不可变模板。
- 生命周期在派发时按运行时会话动态生成，与现有批量的角色切换语义一致。
- 四栏目职责正交：就绪队列、执行任务、历史队列、历史任务。

### 非目标

- 不支持应用崩溃后的自动恢复；应用崩溃按缺陷处理，不做续跑设计。
- 不在本方案内细化 `loop` 的失败重试、退避与熔断；先把主流程跑通。
- 不把调律纳入任务包调度。
- 不改变调度关闭时的直接运行语义。

## 核心概念

| 概念 | 定义 |
|---|---|
| 工作区（Workspace） | 持久化的动态编排文档，承载就绪队列、历史队列与运行结果；系统不自动删除历史 |
| 任务包（TaskPackage） | 一次提交产生的编排单位，包含 `K 轮 × N 用户/单元 × M 任务` 个任务单元，以及包级调度参数与四类生命周期 hook 定义 |
| 任务单元（TaskUnit） | 真正被派发的原子单位：`轮次 × 用户/单元 × 任务`，携带入队时冻结的参数快照 |
| 单一任务包 | 只有一个任务单元的任务包，即原“日常提交” |
| 批量任务包 | 有多个任务单元的任务包，批量配置组只是它的参数来源 |
| 预设（Preset） | 不可变的静态配置模板，实例化为新的任务包；运行与历史不回写预设 |
| 默认调度（DispatchPolicy） | 原“切号配置”，为单一任务包提供默认的调度与生命周期参数 |
| 角色会话（Role Session） | 运行时状态：当前打开的 `包 × 轮次 × 用户`；只用于生成生命周期，不作为调度分组 |

## 数据模型

### 任务包

```text
TaskPackage
  id / name / source(manual | preset | trigger)
  priority / order / condition / enabled / repeat
  policy: DispatchPolicy
  plan: PackagePlan          # 轮次、条目、任务与冻结参数
  units: list[TaskUnit]
  state: ready | dispatching | dispatched | completed | failed
  dispatched_count
  created_at / started_at / finished_at
```

- 优先级只属于任务包；包内顺序固定为 `轮次 → 用户/单元 → 任务`，不由单元单独调优先级。
- `dispatched_count` 记录已派发单元数；全部单元派发完毕后，包从就绪队列转入历史队列。
- 包进入历史队列时，最后一个单元可能仍在执行；最终状态在该单元结束后回填。

### 任务单元

```text
TaskUnit
  id / package_id
  sequence: { round_index, entry_index, task_index }
  round / user(或属性单元) / task_id / task_name
  params: {
    effective: {...},       # 冻结后的最终参数
    sources: {...},         # 每个键来自全局任务参数或用户覆盖
    global: {...},          # 全局任务参数快照
    user: {...}             # 用户级覆盖快照
  }
  state: pending | running | completed | failed | skipped
  started_at / finished_at
  task_run_id / error / result_summary
```

单元状态集合不含 `canceled`。包被移除时，未派发单元直接随包删除，不产生取消记录。

### 调度策略

```text
DispatchPolicy
  batch_setup / prepare_item / finish_item / batch_teardown
  recover_unattended / unattended
  params
  mode                    # 仅保留给直跑兼容，调度路径不以它做生命周期决策
```

- 单一任务包使用工作区“默认调度”的策略。
- 批量任务包使用批量配置组自己的四个阶段；配置组为空即对应 hook 为空。
- 来源解析只发生在入队时；解析后统一冻结为 `TaskPackage.policy`，派发器不再区分来源。
- 不做跨来源回退：批量包不因为自身 hook 为空而借用默认调度。

### 运行态

```text
LaneRuntime
  group_open
  group_policy            # 打开当前组上下文的策略快照（含 batch_setup/batch_teardown）
  role_open
  active_package_id       # 打开当前角色会话的包 ID（仅用于 UI 展示与属性单元作用域）
  active_round
  active_entry
  active_user
  role_policy             # 打开当前角色会话的策略快照（用于 finish_item）
  client_state            # 车道共享的物理客户端状态（即传给 wf 的 $batch_state）
```

运行态分为两层嵌套资源状态：**外层组上下文**（`group_open` / `group_policy`）与**内层角色会话**（`role_open` / `active_user` / `role_policy`），以及车道级共享的物理客户端现场 `client_state`，不参与队列分组。

- **同组判定**：两包的 `batch_setup` 与 `batch_teardown`（含合并默认值后的阶段参数）一致——或者双方均为空——即视为**同组**；仅当签名不同时才视为不同组。
- **角色复用**：同组前提下，且两包的角色级生命周期签名（`prepare_item` 与 `finish_item`，含合并默认值后的阶段参数）一致时，同包跨轮同角色、同包同轮同角色以及不同包同角色才直接复用当前会话；若角色级生命周期配置不同（例如无 hook 与有 `prepare_item`/`finish_item`，或工作流/参数不同），即使同一角色也需先 `finish_item` 再 `prepare_item`。复用期间保留打开该会话的 `group_policy` 与 `role_policy`，不被复用包覆盖。

## 入队冻结

任务包进入就绪队列时，解析并冻结：

- 生命周期策略：单一任务包取工作区当前「默认调度」（原切号配置）；批量任务包取批量配置组自己的四阶段。解析结果写入 `TaskPackage.policy`；
- 批量包的展开计划：任务、用户/单元、轮次与参数，派发时不再重新读取批量配置组；
- 全部任务参数：全局任务参数 + 用户级覆盖后的最终值；
- 每个参数的来源，用于界面区分“全局参数”和“用户参数”；
- 包级调度参数：优先级、执行条件、重复方式、无人参与等。

冻结后：

- 再修改默认调度、切号配置、批量配置组、全局任务参数或用户参数，都不影响已入队任务包；
- 派发器只读 `TaskPackage.policy` 与包内单元，不判断任务包来自批量还是默认调度；
- 需要按新配置执行时，重新提交或从历史克隆并显式刷新后重新冻结；
- `batch_check`、用户声明跳过、时间条件仍在派发时求值，因为它们描述的是运行时事实；
- `skip_lifecycle_for_single_item` 属于直跑批量的兼容开关，不进入任务包，也不参与调度生命周期决策。

## 调度算法

调度器每次只处理一个任务单元：

```text
1. 收集当前工作区、当前车道内所有可派发单元：
   包 enabled、单元 pending、包条件与单元条件均满足
2. 排序：包 priority 降序 → 包 order 升序 → 单元 sequence 升序
3. 取第 1 个单元
4. 生成并执行生命周期转场
5. 执行该单元的主任务
6. 记录单元结果；包计数加一
7. 包内全部单元已派发 → 包转入历史队列（最终状态待最后单元结束后回填）
8. 回到 1
```

- 不存在“用户一组任务”的调度分组；每个 `用户 × 任务 × 轮次` 单元都可以被单独选中。
- 角色会话只在生成生命周期时使用，不影响队列排序与插队。
- 新提交的高优任务包在当前单元结束后即可参与竞争，不需要等前一个包全部结束。
- `loop` 只允许单一任务包；批量包用 `K` 轮或触发器表达重复，不在包上叠加 `loop`。
- 一个任务包在首次派发的车道内推进；跨车道拆分不在本方案范围。
- 工作台显式绑定调度目标（`defaults.target`，默认跟随主界面当前目标）：开启派发前
  校验目标就绪，执行期间目标不可用时单元保持待派发并等待重连，不记失败。

## 生命周期：运行时生成

### 原则

包内只保存四类 hook 的定义与参数；是否执行、执行哪几步，由调度器在每次派发时，
根据“当前活跃会话”和“下一个被选中的单元”动态生成。

判定发生在 `batch_check`、用户声明跳过等逻辑之后：用户单元在打开会话前完成判定，
被跳过的单元只记 `skipped`，不打开会话，也不触发任何生命周期 hook。属性单元必须先由
`prepare_item` 选出成员才能取得该成员的参数，因此 `batch_check` 在 prepare 之后、
任务派发之前执行；跳过时同样只记 `skipped`，不启动任务运行实例。

### 转场规则

记当前车道状态为 `(group_open, group_sig, role_open, role_sig, active_user)`，下一个单元所属包为 `next_package`、目标用户为 `next_user`：

| 条件 | 生成的步骤 |
|---|---|
| 当前未打开组（`not group_open`） | `batch_setup(next_package)` → `prepare_item(next_package, next_user)` |
| 不同组（组签名不同） | `[若 role_open: finish_item(role_policy, active_user)]` → `batch_teardown(group_policy)` → `batch_setup(next_package)` → `prepare_item(next_package, next_user)` |
| 同组，不同角色或角色级签名不同（含属性单元需重选成员） | `[若 role_open: finish_item(role_policy, active_user)]` → `prepare_item(next_package, next_user)` |
| 同组，同角色且角色级签名一致（含同包跨轮、跨包同角色） | 无生命周期步骤，直接执行下一个任务 |
| 没有下一个单元 | `[若 role_open: finish_item(role_policy, active_user)]` → `[若 group_open: batch_teardown(group_policy)]` → 空闲 |

- hook 为空时不执行工作流，但状态机照常更新 `group_open` / `role_open` / `client_state`。
- 同组判定只看 `batch_setup` 与 `batch_teardown`（含其参数）是否一致（均为空也视为一致），与 `package_id`、轮次无关。
- 切号模式 `mode` 默认 `auto`（同角色免切）：仅当上一会话与下一包均为 `auto`，且同组、同角色、生效的 `prepare_item` / `finish_item`（含参数）一致时才免切直连；任一方为 `always`（每次必切）或角色级配置不同时需重新走 `finish_item → prepare_item`；`never`（不切号直跑）保留配置值并在调度期屏蔽 `prepare_item` / `finish_item`；属性单元在尚未为当前 `(package, round, entry)` 选定成员时仍需 `prepare_item` 选人。

### 示例：A → D → B → C

任务包 P1（无 setup/teardown）的角色 R1 有任务 A、B、C；执行完 A 后插入高优单任务包 P2（同样无 setup/teardown）：

- 若 P2 的目标也是角色 R1（同组同角色插队）：

```text
P1 prepare_item(R1) → A → D → B → C → 无下一个单元：finish_item(R1) → 空闲
```

- 若 P2 的目标是角色 R2（同组异角色插队）：

```text
P1 prepare_item(R1) → A
→ P1 finish_item(R1) → P2 prepare_item(R2) → D
→ P2 finish_item(R2) → P1 prepare_item(R1) → B → C
→ 无下一个单元：P1 finish_item(R1) → 空闲
```

- 若 P2 配置了不同的 `batch_setup` / `batch_teardown`（不同组插队）：

```text
P1 batch_setup → P1 prepare_item(R1) → A
→ P1 finish_item(R1) → P1 batch_teardown
→ P2 batch_setup → P2 prepare_item(R2) → D
→ P2 finish_item(R2) → P2 batch_teardown
→ P1 batch_setup → P1 prepare_item(R1) → B → C
→ 无下一个单元：P1 finish_item(R1) → P1 batch_teardown → 空闲
```

## 四栏目

| 栏目 | 粒度 | 持久化 | 职责与操作 |
|---|---|---|---|
| 就绪队列 | 任务包，可展开查看剩余单元 | 工作区 | 调优先级、改条件、编辑待派发参数、移除任务包；移除即删除 |
| 执行任务 | 当前正在执行的单个单元，按车道展示 | 仅运行态 | 查看来源包、用户、任务、阶段与耗时；只能停止/跳过，不可移除 |
| 历史队列 | 已全部派发的任务包 | 工作区 | 查看单元结果、克隆恢复、清理；不自动删除 |
| 历史任务 | 本次启动后执行过的单元流水 | 仅本次运行 | 查看结果与错误摘要、清空会话视图；不替代包历史 |

### 移除任务包

移除不是“取消”，也不是“运行结果”：

- 任务包与所有未派发单元从就绪队列直接删除，派发器视角不再存在；
- 不写 `canceled` 单元，也不向历史队列插入取消记录；
- 正在执行的单元不受影响，跑完后照常进入历史任务；
- 已经执行过的单元保留在历史任务中，因为那是真实发生的事实；
- 生命周期仍按“当前会话 vs 下一个被选中单元”生成；没有下一个则收尾后空闲；
- 移除不会强制在当前任务结束后立刻 teardown，收尾时机由下一次派发决定。

### 执行任务

执行任务不可从队列移除。它的来源包即使已被删除，当前单元仍完整展示并接受停止/跳过控制。

## 失败语义

- 单元失败记 `failed`，进入历史任务展示，不重跑该单元；
- 任务包继续派发后续单元，不因单个任务失败停止；
- 不新增失败重试、退避或熔断设计；`loop` 的失败处理留到主流程跑通后再定；
- 应用崩溃不属于调度恢复场景，按缺陷处理；软件重启（冷启动）**彻底清空车道运行态**（关闭 `group_open` / `role_open`、清空 `active_user` 与 `client_state`，绝不假设游戏画面停留在上次关机状态），只把遗留的 `running` 单元收敛回 `pending`，历史包因此重新可派发时移回就绪队列，避免永久阻塞。
- 单个单元的 `batch_check` 异常只把该单元记 `failed`；调度周期自身连续异常达到阈值时
  暂停派发并留审计记录，相同异常按冷却时间去重，避免每秒刷屏空转。

## 历史与恢复

- 工作区持久化任务包、单元结果与冻结快照；
- 历史队列保存已全部派发的包，包含每个单元的最终结果；
- 历史任务只是本次会话的视图，用于快速查看执行流水，不作为唯一结果来源；
- 系统不自动删除历史；用户可清理单个包、单个运行或全部历史；
- 从历史恢复一律克隆成新的任务包（新 id），保留原历史不变；
- 克隆默认使用原冻结快照；需要按当前参数执行时，重新提交或显式刷新后冻结。

## 直接运行

调度关闭时保留现有直接运行：

- 日常直接运行、批量直接运行仍走现有执行入口；
- 批量直接运行继续使用 `BatchScheduler` 与整包生命周期；
- `skip_lifecycle_for_single_item` 只在直跑批量路径继续生效；
- 直接运行不进入四栏目，也不生成任务包历史。

## 与现有实现的关系

- `FlowCoordinator` 删除 `kind == "task" | "batch"` 的派发分叉，统一按任务单元派发；
- 批量配置组通过现有 `build_batch_run_spec_prune_only` 输入展开为任务包与单元，但不再把整份
  `BatchRunSpec` 作为一次宿主执行提交；
- 生命周期不再由 `build_item_lifecycle` 静态决定，改为派发时的转场生成器；
- `BatchScheduler` 保留给调度关闭时的直跑批量；
- `FlowJob` 拆分为 `TaskPackage` 与 `TaskUnit`，`AccountSwitchConfig` 扩展为
  `DispatchPolicy` 并补 `batch_setup` / `batch_teardown`；
- 批量配置组本身已有四个阶段，调度路径只读取定义，不读取
  `skip_lifecycle_for_single_item`；
- 宿主运行契约继续提供单任务执行原语；单元执行结果由插件记录，包历史由工作区持久化；
- 宿主契约新增 `kind="hook"`：按工作流名执行一次生命周期 hook，不写任务历史，
  返回值经运行事件回传 `state` / `username`，用于属性单元选人与跨阶段状态传递；
- 单元任务声明的 `batch_check` 由调度器离线判定并直接记 `skipped`：用户单元在打开
  会话前判定，属性单元在 prepare 选出成员后、任务派发前判定；两种情况都不启动任务运行实例，
  也不产生宿主侧的「已完成」任务历史。

## 迁移

- 工作区 schema 升版，旧 `jobs` 在加载时展开为任务包与单元；
- 已被旧实现删除的 `once` 作业无法恢复；`recent_records` 只作技术审计，不冒充用户历史；
- 预设继续作为模板加载，实例化时生成新包；
- 默认调度新增 `batch_setup` / `batch_teardown` 字段，旧配置按空值兼容；
- 迁移按明确版本号驱动、可重复执行，不做启发式猜测。

## 分阶段实施

### 阶段 1：模型与展开

- 新增 `TaskPackage` / `TaskUnit` / `DispatchPolicy` 与工作区 schema；
- 实现单一任务包与批量配置组的单元展开；
- 入队冻结参数并记录来源；
- 验收：`1×1×1` 与 `K×N×M` 包都能生成正确单元与参数快照。

### 阶段 2：派发与生命周期

- 实现按包优先级取单元的派发循环；
- 实现运行时生命周期转场生成器；
- 验收：A/B/C 同角色连跑无生命周期；A→D→B→C 转场顺序符合上文；
- 验收：高优任务包可在任意单元结束后插入。

### 阶段 3：四栏目与历史

- 就绪队列、执行任务、历史队列、历史任务；
- 包移除、克隆恢复、历史清理；
- 验收：移除后不产生 canceled 记录；在途单元继续；历史任务展示真实结果。

### 阶段 4：兼容与收口

- 直跑路径回归；默认调度字段迁移；
- 无头入口与新模型对齐；
- 旧工作区迁移与文档更新。

## 验收标准

- 参数冻结后修改全局/用户参数，不影响已入队任务包；界面能查看参数来源差异。
- 新任务包可在任意单元之间插队，顺序为包优先级、包顺序、单元顺序。
- 同包跨轮同角色与同组跨包同角色任务连跑不执行 prepare/finish/setup/teardown。
- 仅当组级 `batch_setup`/`batch_teardown`（含参数）不同时才执行 `finish → teardown → setup → prepare`；同组异角色仅执行 `finish → prepare`。
- 移除任务包不产生 `canceled` 单元或取消历史；在途单元正常结束。
- 单元失败只记录 `failed`，不重跑，包继续。
- 历史队列持久化包与单元结果；恢复为克隆新包。
- 调度关闭时的直接运行行为不变。

## 暂不处理

- `loop` 的失败重试、退避与熔断细化；
- 应用崩溃后的自动恢复；
- 跨车道拆分同一个任务包；
- 调律纳入任务包；
- 直跑批量与任务包调度的最终统一。

## 风险

- 生命周期由宿主批量阶段拆到调度层，需保证准备/收尾工作流的参数与状态传递一致；
- 单元级派发会增加调度与历史记录数量，需控制工作区文件体量与写入频率；
- 旧工作区迁移涉及任务、批量、预设三种来源，需用真实样本回归；
- 四栏目与包展开会显著改变现有 UI，需要分阶段替换并保留直跑入口。
