# 编排层选人（Unit → Username）与资源互斥锁域架构方案

> 状态：已实现。

## 1. 背景与问题

当前批量执行与 `flow_schedule` 调度中，属性执行单元（如按 `account` 调度）把三件职责混在一起：

1. **选人耦合在切号脚本里**：`batch/prepare_item_by_attr.wf` 在同一份顶层脚本里既选人又 `call prepare_user`，迫使系统引入 `#% batch_unit_prepare: true`、启动前特殊校验、`option_overrides` 参数劫持与双份准备脚本。
2. **锁粒度被迫粗化且无法表达跨用户资源互斥**：
   - 属性单元在 `BatchScheduler._run_locked_by_attr` 里于准备阶段之前对全体成员逐个 `acquire_user`。
   - `acquire_user` 的锁文件只含用户名；当多目标并发按 `user` 调度或跨包混排时，同一 `account` 下的 `用户 1` 与 `用户 2` 互不知道共享游戏账号，无法阻止多车道并发登录同一 `account` 互相顶号。
   - 但框架本身不能硬编码假定未来每个游戏/插件都以 `account` 为锁域。
3. **免切判定受阻**：`build_unit_plan` 中 `needs_attr_selection = attr_mode and not resolved_user`，用户名未定就直接否定同角色免切。

## 2. 三层正交目标模型

将编排选人、互斥锁域与用户会话切换拆成三个正交层级：

```text
┌──────────────────────────────────────────────────────────────────────┐
│ 1. 编排选人层（Unit -> Username）                                     │
│    - 默认：select_user 为空 -> 恒等映射 unit:username -> username     │
│    - 扩展：声明独立 .wf（如 batch/select_user_by_attr.wf）            │
│    - 调度器进程内纯数据执行，不占目标锁/车道，产出唯一 username       │
├──────────────────────────────────────────────────────────────────────┤
│ 2. 资源互斥锁域层（Username -> set[LockKey]）                         │
│    - 默认：仅锁 { user:<username> }                                   │
│    - 进程级可插拔映射（如声明 exclusive_lock_attrs=("account",)）：   │
│      基于启动时冻结属性展开为 { user:<username>, attr:account:<val> } │
│    - 全执行入口共用组合锁函数；冲突在调度器层延期/defer，不误报跳过   │
├──────────────────────────────────────────────────────────────────────┤
│ 3. 用户会话与执行层（面向唯一确定 Username）                          │
│    - 同角色免切：沿用既有组签名 + 角色签名 + auto 模式                │
│    - 调度流程：批次准备 -> 用户准备 -> 任务脚本 -> 用户收尾 -> 批次收尾│
└──────────────────────────────────────────────────────────────────────┘
```

## 3. 编排层选择器（`select_user` 独立工作流）

### 3.1 配置模型（主仓库 `src/lvjiang/runtime/batch/config.py`）
- `BatchWorkflows` 新增可选槽位 `select_user: str = ""`，纳入 `WORKFLOW_PHASES`（3 行 × 2 列：`批次准备 / 批次收尾`、`用户准备 / 用户收尾`、`用户选择 / 异常恢复`）：
  - `execution_unit_key == "user"`：`select_user == ""` 表示恒等映射 `unit -> username`（默认）。
  - `execution_unit_key != "user"`：必须配置 `select_user`（启动前与静态校验直接拦截）；不保留旧属性准备兼容路径。
- UI 命名：展示为 **用户选择**（EN：`User Selection`）；默认 `user` 单元留空时表现为「默认（直接使用单元用户名）」。

### 3.2 独立工作流 `config/system/workflows/batch/select_user_by_attr.wf`
从原属性准备逻辑中抽离纯选人逻辑，按本仓 DSL 的 `import + call` 约束设计为**具名 `def` + 顶层入口**：
- **文件头声明**：`#% batch_user_selector: true`，声明 `profile_key`（有序列表）与 `tie_mode` 参数。
- **具名动作**：定义 `def select_user_by_attr($batch_unit_members, $profile_key, $tie_mode, $batch_unit_profile_keys, $batch_state)`；文件顶层直接调用该 `def` 并 `return` 结果。
- **输入变量**（调度器注入）：
  - `$batch_unit_key`、`$batch_unit_value`
  - `$batch_unit_members`：已通过 `batch_check` 的**业务可执行**候选成员 `[{username, attributes}, ...]`（锁冲突过滤由调度器前置判定，见第 5 节）
  - `$batch_unit_profile_keys`：本次勾选任务声明的候选 Profile 键列表
- **返回协议**：
  - 成功：`{"status": "success", "username": "<chosen>", "message": "..."}`
  - 跳过：`{"status": "skipped", "message": "本单元没有可执行角色"}`（**仅表示业务上没有可执行角色**，绝不混用为锁冲突）
  - 失败：`{"status": "failed", "message": "..."}`（如 `profile_key` 缺失或非数值类型）
- **运行边界（进程内纯数据调用）**：
  - `select_user` 在调度器进程内通过无设备上下文的离线执行器运行（复用与 `plugins/flow_schedule/runtime/expansion.py:run_unit_batch_check` 及主仓 `stages.py` 离线检查一致的 `WorkflowEngine(capture=None, ocr=None, input_ctrl=None, layout=None)` 模式，抽为共享函数如 `run_select_user_workflow(...)`）。
  - **绝不走 `flow_schedule` 的 `service.py` hook 通道**：不要求目标就绪，不进 `ExecutionGate`，不占用目标锁/车道。

### 3.3 `prepare_item.wf` 用户名注入与参数归属
- **显式注入选中用户名**：调度器在选人完成后注入 `$batch_selected_username`；`config/system/workflows/batch/prepare_item.wf` 优先取 `$batch_selected_username`，不存在时再回退 `$batch_users.$batch_index`。
- **`profile_key` 参数归属**：`batch_tab.py` 与 `flow_schedule/ui/dialogs.py` 的 `option_overrides` 统一为 `("select_user", "profile_key")` 提供候选；参数类型为通用 `list`，旧版单字符串值按单元素列表兼容读取。

## 4. 独立互斥锁域层（`LockResolver` + 全路径收口）

### 4.1 统一执行锁入口与组合租约（主仓库 `src/lvjiang/core/access.py`）
- 新增通用资源锁 `resource_lease(namespace: str, key: str, *, lock_dir: Path | None = None) -> Lease`（复用 `InterProcessLock` + 进程内 `_held` 集合）。`lock_dir` 保持默认 `None`（沿用 `fs_util.py` 的 `SESSION_CONFIG_DIR/.locks`；同安装目录下 GUI、CLI、无头控制面本就共用该锁目录，**不改动 `target_lock_root()`**）。
- 新增原子组合租约 `CompositeLease` 与统一执行锁函数：
  - `acquire_user_resources(username, *, users_dir=None, frozen_attributes=None, lock_dir=None) -> CompositeLease`
- **全执行入口共用**：
  - `ExecutionGate.try_acquire`、`BatchScheduler`、`task_cli._acquire`、`open_adb_target_with_leases`、`execution_access.guarded_launch`、`user_execution` 与端侧执行全部改走 `acquire_user_resources`，杜绝锁键分裂。
  - **`user_write_access` 保持仅锁用户名**：修改某个用户的资料文件时，绝不捎带锁住同账号其他正在执行的角色。

### 4.2 进程级可插拔锁域映射、配置归属与冻结属性
- 定义 `LockKeyResolver = Callable[[str, Path | None, Mapping[str, Any] | None], list[tuple[str, str]]]`：
  - **框架默认**：`default_lock_key_resolver` 返回 `[]`（仅锁 `user:<username>`，**绝不**在 `app.yaml` 中预设任何插件属性或假定 `account`）。
  - **批量配置自动推导**：按属性调度（`BatchRunSpec.execution_unit_key != "user"`）时，`BatchRunSpec.exclusive_attrs` 自动推导为 `(execution_unit_key,)`；`user` 模式为空元组 `()`。
  - **Flow 工作台配置 + 自动推导**：`FlowDefaults.exclusive_attrs: list[str]` 支持在工作台「默认调度」页显式指定（供按用户名调度或纯单任务工作台使用）；留空时 `workspace_exclusive_attrs(ws, package)` 自动从工作台内批量包声明的非 `user` `unit_key` 推导并集。
  - **进程级注册表**：保留 `register_lock_key_resolver(...)` 供插件或测试在需要时扩展，不再把配置挂在 `app.yaml` 或单个 `ExecutionGate` 实例上。
  - **冻结属性优先**：批量运行中传入启动时冻结的用户属性快照（遵循 `02-batch-execution-units.md` 运行中不再回读磁盘用户资料的约束），避免锁域与 `$batch_unit_members` 里的冻结属性分叉；单任务/CLI 未提供快照时再读一次用户属性并随本次执行冻结。
  - 当用户的目标属性为空时，自动退化为仅锁 `user:<username>`。

### 4.3 加锁顺序、回滚、跨进程探测与暂停借用（`src/lvjiang/runtime/execution/gate.py`）
- **固定加锁顺序**：始终「先目标锁 → 再按规范化键字典序排序的用户资源组合锁」。任一资源键申请失败时，`CompositeLease` 原子回滚已拿到的键，门禁同步释放目标锁，绝不持目标锁空等用户锁（与 `open_adb_target_with_leases` 契约一致）。
- **跨进程探测**：`is_any_resource_held(lock_keys) -> tuple[bool, str]` 与 `gate.is_user_conflicting(username, *, users_dir=None, frozen_attributes=None) -> tuple[bool, str]` 优先 O(1) 查进程内 `_held`，跨进程探测沿用 `is_target_locked_externally` 的「试锁即释放」语义，探测期间不保留任何一把键。
- **暂停态借用整份交接**：`ExecutionGate.release` 将暂停任务的 `user_lease` 移交给同进程借用者时，**整份 `CompositeLease`（含 `attr:account:*` 等资源键）一并交接**，确保借用期间 `is_user_conflicting` 仍能看到该账号被占用，直到所有借用与主任务全部释放。

## 5. 调度器执行时序与冲突语义

### 5.1 严格区分「锁冲突暂缓」与「业务 `skipped`」
- 锁冲突过滤留在调度器层，**绝不把因锁被剔除后的空名单交给选人脚本去返回 `skipped`**（否则会被当成业务无可执行角色而错误消耗一轮）：
  - 若 `batch_check` 后业务可执行成员本身为空 → 直接记业务 `skipped`（消耗本轮）。
  - 若 `batch_check` 后仍有业务可执行成员，但全部因互斥锁冲突暂不可用 → **不调用 `select_user` 脚本**，主程序批量走现有「60 秒延期、连续 30 次放弃」机制，`flow_schedule` 保持 `pending`（defer）并顺延扫描队列下一项。
  - 若存在未冲突的业务可执行成员 → 将该子集交由 `select_user` 选出 `username`。

### 5.2 主程序批量（`src/lvjiang/runtime/batch/scheduler.py`）与 TOCTOU 语义
1. 进入单元 `entry` → 按 `batch_check` 过滤业务可执行成员 `eligible_members`（为空则直接记业务 `skipped`）。
2. 维护本轮尝试的 `conflict_excluded: set[str] = set()` 循环执行：
   - 计算当前未冲突候选：`available = [m for m in eligible_members if m.username not in conflict_excluded and not is_user_conflicting(m.username, ...)]`。
   - 若 `available` 为空：退出循环，进入现有 **60 秒退避 × 连续 30 次放弃** 机制（不调用 `select_user`，保持待执行、不消耗轮次）。
   - 在调度器进程内离线调用 `select_user` 得到唯一 `username`（若返回 `skipped`/`failed` 直接结算）。
   - 调用 `acquire_user_resources(username, frozen_attributes=...)` 仅锁定该 `username` 及其展开锁域（不再锁死整组全部成员）。
   - **TOCTOU 竞态处理**：若选中后加锁瞬间被并发车道/进程抢占（抛出 `AccessDeniedError`），将 `username` 加入 `conflict_excluded` 并**立即回到循环起点重选剩余可用成员**（最多迭代 `len(eligible_members)` 次）；仅当全部业务可执行成员均被锁冲突耗尽时，才进入 60 秒 × 30 次延期退避。
   - 加锁成功后，注入 `$batch_selected_username` → 执行 `prepare_item`（用户准备）→ 任务脚本 → `finish_item`（用户收尾）→ 释放组合锁。

### 5.3 `flow_schedule` 多目标并发调度（`plugins/flow_schedule/`）
1. **冲突暂缓（defer）与「越过本项」扫描机制（`selection.py`）**：
   - 现有 `select_next_unit` 对每个包只看 `package.next_pending_unit()`；若某单元因锁冲突保持 `pending`，继续调用 `next_pending_unit()` 会卡死在队首。
   - 改造 `select_next_unit` 在单次扫描内维护 `deferred_entries: set[tuple[str, str]]`（按 `(package.id, unit.entry)` 记录被暂缓的条目），遍历包内所有 `UNIT_STATE_PENDING` 单元：
     - **同条目保序**：若 `(package.id, unit.entry)` 已在 `deferred_entries` 中，跳过该条目的后续任务单元，防止同一账号/用户的任务 2 越过尚未执行的任务 1。
     - **跨条目越过**：若某 `user` 单元的 `is_user_conflicting(unit.user)` 命中（或被其他在途车道占用），或某属性单元所有 `eligible` 成员均命中锁冲突，则把 `(package.id, unit.entry)` 加入 `deferred_entries`，**保持单元为 `pending` 并继续扫描同包内下一个其他条目（如 `account B`）或下一个任务包**。
   - 若所有包的待执行单元均被 defer，`select_next_unit` 返回 `chosen=None`，车道不启动无效任务，等待任一车道释放租约时的 `wakeup()` 或下一拍定时器重扫。
   - **Gate 瞬时竞态回退**：若扫描通过但在进入 `ExecutionGate` 加锁瞬间撞锁，门禁释放目标锁并回报 busy，调度器保持该单元 `pending` 等待下一拍重扫，不记失败。
2. **`select_user` 离线入口与锁外回填（`facade.py` + `selection.py` + `expansion.py`）**：
   - **独立离线入口**：在 `plugins/flow_schedule/runtime/expansion.py` 新增 `run_unit_select_user(...)`（与 `run_unit_batch_check` 同构，调用主仓共享的无设备 `WorkflowEngine` 执行器），完全绕开 `service.py` 的设备 hook 链路。
   - **锁外选人回填（赶在 `build_unit_plan` 之前）**：复用 `facade.py` 外层已有的 `PendingBatchCheck` 锁外循环（而非等进 `build_unit_plan` 后再走 `DeferredAttrCheck`）：
     1. `select_next_unit` 对尚未绑定 `resolved_user` 且配置了 `select_user` 的属性单元，先跑完 `mode="attr"`（`batch_check`）并过滤掉锁冲突成员；
     2. 若尚无选人缓存，返回 `PendingBatchCheck(mode="select_user", package=..., unit=..., eligible_members=available)` 并释放协调器锁；
     3. `facade.py` 在**锁外**调用 `run_unit_select_user(...)`，结果写入 `resolved_checks[f"select:{unit.id}"]` 后重入锁再调 `select_next_unit`；
     4. 重入锁后：`skipped`/`failed` 直接结算该单元；`success` 得到 `chosen_user` 后复检未冲突（若锁外期间已冲突则剔除重选或 defer），将其作为 `SelectedUnit.resolved_user` 回填，随后再进入 `start_unit_plan_locked` → `build_unit_plan`。
3. **同角色免切（严格沿用现有签名）**：
   - 因 `resolved_user` 已在进入 `build_unit_plan` 前由锁外 `select_user` 回填，`needs_attr_selection` 自然为 `False`。
   - **免切仍严格沿用既有规则**：组签名一致（`batch_setup` / `batch_teardown` 及参数）、角色签名一致（生效的 `prepare_item` / `finish_item` 及参数）、双方模式均为 `auto`，且 `lane.active_user == next_user`。
## 6. 破坏性变更与清理原则

- **不保留旧兼容与迁移代码**：已彻底移除 `config/system/workflows/batch/prepare_item_by_attr.wf`、`#% batch_unit_prepare`、`declares_unit_prepare`、`carry_over_attr_prepare_draft`、`acquire_users_resources`、`extra_lock_keys` 以及保存时弹窗迁移逻辑。
- **旧属性配置处理**：未配置 `select_user` 的非 `user` 调度配置在启动前与静态校验阶段直接拦截报错，需按新契约重新配置 `用户选择` + `用户准备`。

## 7. 分阶段实施路线与交付约束

> **关键交付约束**：账号锁扩展与 `flow_schedule` 派发侧的「资源冲突保持 `pending`（defer）」必须在**同一可运行路径**中合流启用，**不得**先单独对 `flow_schedule` 打开账号锁导致同账号第二辆车被直接记成失败。

### Phase 1：主仓库互斥锁域底座 + `flow_schedule` defer 协同
- 主仓库 `src/lvjiang/core/access.py`：`resource_lease`（`lock_dir=None` 沿用 `SESSION_CONFIG_DIR/.locks`）、`CompositeLease`、`acquire_user_resources`、`acquire_users_resources`、`is_any_resource_held`、进程级 `LockKeyResolver` 注册表；`user_write_access` 保持仅锁用户名。
- 主仓库配置与全执行入口收口：`BatchRunSpec.exclusive_attrs` 由 `execution_unit_key` 自动推导；`ExecutionGate`、`BatchScheduler`、`task_cli`、`open_adb_target_with_leases`、`execution_access`、`user_execution` 全量收口到 `acquire_user_resources` / `acquire_users_resources`（框架默认仅锁用户名，不预设插件属性）；完善 `ExecutionGate.release` 暂停借用整份交接与 `is_user_conflicting` 宿主接口。
- 插件仓库 `plugins/flow_schedule/`：新增 `FlowDefaults.exclusive_attrs` 与 `workspace_exclusive_attrs`（工作台配置 + 批量调度单元自动推导），改造 `selection.py` 支持 `deferred_entries` 跨条目越过扫描与 Gate 竞态回退（保持 `pending`）。

### Phase 2：主仓库编排层选择器（`select_user`）
- 新增 `config/system/workflows/batch/select_user_by_attr.wf`（含具名 `def`）与共享无设备执行函数 `run_select_user_workflow(...)`；`prepare_item.wf` 优先读 `$batch_selected_username`。`prepare_item_by_attr.wf` 与 `#% batch_unit_prepare` 已删除。
- 更新 `src/lvjiang/runtime/batch/{config,preflight,stages,scheduler}.py`（含选人后加锁 TOCTOU 排除重选循环）、`src/lvjiang/runtime/ondevice/batch.py`、`src/lvjiang/ui/batch/{batch_config_dialog,batch_tab,lifecycle_params}.py` 及 12 语言 i18n（用户选择槽位、按属性调度未配置选人时拦截，`profile_key` 配在用户选择上）。

### Phase 3：插件仓库 `flow_schedule` 选择器对齐
- `DispatchPolicy` 增加 `select_user` 字段与 UI 展示。
- `expansion.py` 新增 `run_unit_select_user` 离线入口；`selection.py` + `facade.py` 复用 `PendingBatchCheck` 锁外循环在 `build_unit_plan` 前完成选人并回填 `resolved_user`，消除 `needs_attr_selection` 对同角色免切的阻断（严格沿用既有组签名与角色签名判定）。

## 8. 验收标准（可观察结果）

1. **同账号并发防顶号**：同一 `account` 下的两个角色在双目标并发调度时，只有一辆车进入登录与执行，另一辆车保持「待执行（`pending`）」并让出车道继续执行其他账号任务；前者释放后后者自动恢复执行。
2. **不同账号正常并行**：不同 `account` 的任务在多目标并发时互不阻塞，同时执行。
3. **空属性优雅退化**：用户未填写 `account` 属性时，自动退化为只锁用户名，不报错、不误锁其他无 `account` 用户。
4. **属性调度强契约**：按非 `user` 属性调度且未配置 `select_user` 时，主程序批量与 `flow_schedule` 在启动前/校验阶段直接拦截，不走隐式兼容回退。
5. **锁冲突不消耗轮次**：属性单元全部成员因互斥锁被占而暂不可执行时，主程序批量按 60 秒延期重试、`flow_schedule` 保持 `pending`，均不记为终态 `skipped` 也不消耗执行轮数；仅业务上无可执行角色时记 `skipped`。
6. **免切签名不放宽**：按用户包与按账号包选出同一用户名、且组签名与角色签名完全一致时命中同角色免切；用户名相同但准备流程（或参数）不同时仍按规则先收尾再准备。
7. **暂停借用与资料编辑边界**：暂停任务借用期间，同账号仍处于被占用状态；编辑同账号另一用户的资料（`user_write_access`）不被正在执行的角色阻塞。
