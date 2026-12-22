# 单工作流任务内进度统计与展示

> 本文定义单 `.wf` 任务内的进度声明、上报、历史耗时推算与多端 UI 展示方案；
> 关联设计：[主窗口状态机流程](../../01-architecture/04-overview/01-main-window-state-flow.md)、
> [运行控制与作业结果](39-run-control-and-job-outcome.md)、
> [任务历史与批量历史](../02-editor/02-task-history.md)。

## 1. 背景与目标

当前律匠的五类执行入口（桌面日常页、桌面批量页、`flow_schedule` 调度插件、Android 端侧悬浮窗、
CLI/控制面）共用同一套 `WorkflowEngine`，但进入单个 `.wf` 执行后仅有粗粒度的「运行中」状态和
文本日志，存在以下缺口：

- 桌面单任务、多目标列表、批量单元格与 Android 悬浮窗无法看到单任务内部执行到了哪一步或大约还需多久；
- `engine._ui_callback` 是同步阻塞的交互通道（`confirm` / `pause` / `input`），不能复用为高频进度通道；
- `TuningProgressHub` 强耦合自动调律业务与 PyQt6，无法复用于通用 `.wf` 与 Android/CLI。

本计划引入一套**零 Qt 依赖、Python 3.10 兼容、面向未来可扩展**的单任务进度机制，严格划分两套时钟边界：

- **RPA 墙钟（保持不变）**：DSL `clock()`、动作/轮询超时、`RuntimeClock` 与任务历史 `duration_ms` 始终测量目标侧真实时间，不补偿人工 `pause`；
- **活动时钟（`ActiveClock`，扣除人工暂停）**：单任务进度展示（`elapsed_ms`、显式进度速率与 `eta_ms`、历史推算）、历史均值估算与 `active_duration_ms` 跳过暂停与阻塞交互弹窗时间，避免暂停导致 ETA 失真或进度条跳变；

实现：

1. 通过 `#% provides` 能力声明显式区分「脚本自报进度」与「引擎历史推算」；
2. 无声明且历史数据充足的任务零改造即可获得可靠的历史耗时预估；
3. 桌面日常/批量/目标列/状态栏、插件与 Android 悬浮窗共用同一份派生进度视图，视觉清晰区分精确进度与历史预估。

## 2. 能力声明机制（`#% provides`）

现有 `src/lvjiang/workflows/metadata.py` 已有 `#% requires`（脚本向宿主索要的运行前提，用于加载期门禁）。
为保持概念正交且面向未来扩展，新增与之镜像对称的顶层字段 **`#% provides`**，表达**「脚本向宿主承诺提供的能力」**：

```yaml
#% id: gather_zhayu
#% name: 太极炸鱼
#% provides: [progress]
```

### 2.1 注册表与校验边界

- 在 `workflows/metadata.py` 的 `_TOP_LEVEL_FIELDS` 新增 `"provides"`，并新增注册表 `PROVIDED_CAPABILITIES`：
  - 首期仅登记有真实消费点的项：`"progress": "主动上报任务进度（通过 progress / progress_step 上报，引擎不再按历史耗时推算）"`。
  - 严格遵循「只收有消费点的字段」，不提前堆砌无消费点的空能力名；后续需要（如协作式软退出、结构化业务结果、断点续跑）只需向 `PROVIDED_CAPABILITIES` 追加 key 与消费点。
- `_validate_provides()` 与 `_validate_requires()` 对称：必须是非空字符串列表，未登记的能力名直接抛 `WorkflowMetadataError`，绝不静默放行。
- 未来若某个能力需要附带声明级配置，列表项可向后兼容扩展为字符串或单键映射（解析层统一归一化），现有 `#% provides: [progress]` 写法无需迁移。
- Python 类工作流（如 `auto_tuning`）可通过类属性 `PROVIDES = ("progress",)` 汇总进同一份 `workflow_config["provides"]`，使所有宿主统一只认 `provides`。

### 2.2 解析期 / 静态检查 / 运行期三段闭环

| 阶段 | 模块 | 规则 |
|---|---|---|
| 解析期 | `workflows/metadata.py` | 校验 `provides` 列表非空且全为已登记能力名。 |
| 静态检查 | `workflows/analysis/program_check.py` | 仅针对主入口脚本（不含 `subcall/` 库）：<br>1. 声明了 `provides: [progress]` 但可达 AST 中从未调用 `progress` / `progress_step` → 报错/告警；<br>2. 可达 AST 中调用了 `progress` / `progress_step` 但未声明 `provides: [progress]` → 告警提示补齐声明。 |
| 编辑器 UI | `ui/scripts/metadata_panel.py` | 参照现有「所需能力（`requires`）」多选框，新增「提供能力（`provides`）」多选框，由 `PROVIDED_CAPABILITIES` 动态生成。 |
| 运行期 | `workflows/engine/core.py` 及各宿主 | 启动前即根据 `"progress" in provides` 锁定本次运行的进度模式，不产生「先画历史进度条、跑一半突然跳变」的闪烁。 |

## 3. 两层进度策略与兜底态

任务启动时按以下决策树唯一确定进度模式：

| 层级 | 模式 (`mode`) | 触发条件 | 进度比例 (`ratio`) | 剩余耗时 (`eta_ms`) |
|---|---|---|---|---|
| **层 1：精确层** | `explicit` | `#% provides` 声明了 `progress`，且脚本上报了 `total > 0` | `current / total`（真实进度，可达 `1.0`） | 以首次确立 `total` 时刻 `t0` 为锚点：<br>`(now - t0) / current * (total - current)`<br>`current == 0` 时暂不输出；两次上报之间按 1s 本地平滑倒数，下次上报校准 |
| **层 2：历史推算层** | `historical` | 未声明 `progress`（或未上报 `total > 0`），且 `(task_id, environment)` 有效历史样本数 **`>= 100`** | `min(0.95, elapsed / estimated_ms)`（**封顶 95%**） | • `elapsed < estimated_ms`：`estimated_ms - elapsed`（显示 `约剩 mm:ss`）<br>• `elapsed >= estimated_ms`：记录 `overtime_ms = elapsed - estimated_ms`（显示 `超出均时 +mm:ss`） |
| **兜底态（层 0）** | `none` | 未声明确定进度且有效历史样本 **`< 100`** | `None`（不显示进度条） | `None`（不推算，仅显示已运行时间） |

> **说明**：当脚本声明了 `provides: [progress]` 但尚未调用首次 `progress()` 时，不回退查历史库，直接等待首次上报并展示 `运行中 · 已用 mm:ss`；若脚本仅使用纯阶段上报（无 `total`），展示阶段文案与已用时间。

## 4. 层 1：显式进度上报机制

### 4.1 `.wf` 内置函数（不改 `grammar.lark`）

新增 `src/lvjiang/workflows/builtins/progress.py`（纯 Python，不依赖 Qt），提供 5 个简洁内置函数：

- `progress(current, total, stage=None, detail=None, unit=None)`：全量声明或更新主进度（`total <= 0` 或 `null` 表示不定总量；`stage` 传 `null` 保留原阶段）。
- `progress_step(delta=1, stage="", detail=None)`：在已设定的 `total` 与 `unit` 基础上增量推进 `current`，循环体无需反复传参。
- `progress_stage(stage, detail=None)`：仅更新阶段与次级说明，保留当前 `current/total` 不变。
- `progress_detail(detail="")`：仅更新次级说明文案（适合子过程补充当前动作）。
- `progress_reset()`：清空当前进度（用于脚本内部切换全新大阶段）。

### 4.2 作用域、生命周期与跨线程传递

- **声明门控**：未声明 `provides: [progress]` 的主脚本调用 `progress` / `progress_step` 时，引擎不覆盖主进度（仅记 debug 日志），确保声明是唯一真源。
- **子过程防污染**：仅顶层（`_call_depth == 0`）写入主 `current/total`；在 `subcall` 内调用进度函数时，自动降级为更新 `detail`（例如显示为子步骤说明），防止子过程冲掉外层总进度。
- **生命周期隔离（`runtime/execution/single_task.py`）**：`prepare_item → 主任务 → finish_item` 共用同一个 `WorkflowEngine`。在三段切换边界由执行器自动 `reset_progress(lifecycle_stage=...)`；`prepare` 与 `finish` 阶段只展示阶段提示（如「准备账号中」「收尾中」），不套用主任务历史耗时，进入主任务后才开始层 1/层 2 计时。
- **非阻塞旁路与节流**：`WorkflowEngine` 新增 `_progress_callback: Callable[[TaskProgress], None] | None` 与只读快照 `latest_progress`。回调桥做 100–200ms Latest-Wins 节流，但 **`stage` 变化、`total` 首次确立或 `current == total`** 时立即直通；绝不阻塞工作流线程。
- **中断留痕**：任务因 F10 或异常中止时，可将最终 `TaskProgress` 快照附加到任务结果/历史详情，便于排查中断位置。

## 5. 层 2：历史耗时估算器

在 `src/lvjiang/core/history/` 新增估算查询（复用既有 `daily_history.db` 与索引 `idx_task_runs_task_started`，PC 与 Android 端侧共用）：

1. **样本过滤条件**：
   - `task_id = ? AND environment = ?`
   - `status = 'completed'`（严格排除 `interrupted` / `failed` / `skipped` / `running`）
   - `COALESCE(active_duration_ms, duration_ms) >= 3000`（优先取扣除暂停后的实际运行耗时，旧记录无该列时自动回退 `duration_ms`；剔除前置检查秒退/空跑样本，避免双峰分布拉偏均值）
2. **有效性门槛**：先确认该桶满足条件的有效记录数 **`>= 100`**；不足 100 条直接返回 `None`（进入层 0，不做估算）。
3. **计算口径（最近 100 条的中间 80% 截尾均值）**：
   - 按 `started_at DESC LIMIT 100` 取出最近 100 条有效样本（既保证统计稳定，又能随脚本版本演进自然漂移收敛）；
   - 升序排列后掐头去尾各 `10%`（即取切片 `[10:90]` 共 80 条）求算术平均，得到 `estimated_ms`。
4. **查询时机**：仅在**任务启动时查一次 SQLite**，把 `(estimated_ms, sample_count)` 缓存在运行上下文中；运行期间由 UI 侧 1 秒定时器根据 `elapsed` 刷新显示，不在轮询中重复查库。

## 6. 统一视图模型与跨端数据流

在 `src/lvjiang/workflows/progress.py` 定义纯 Python 的 `TaskProgress`（引擎上报快照）与 `ProgressView`（统一派生视图），由各宿主在展示前统一计算 `ratio` / `eta_ms` / `overtime_ms`，避免多端重复实现公式：

```python
@dataclass(frozen=True)
class ProgressView:
    mode: Literal["explicit", "historical", "none"]
    lifecycle_stage: str = ""            # "" | "prepare" | "task" | "finish"
    current: int | None = None
    total: int | None = None
    unit: str = ""
    stage: str = ""
    detail: str = ""
    estimated_ms: int | None = None
    sample_count: int = 0
    ratio: float | None = None           # 0.0~1.0（historical 封顶 0.95）
    elapsed_ms: int = 0
    eta_ms: int | None = None
    overtime_ms: int = 0
```

跨端传递通道：
- **桌面主窗口**：`ExecutionRunContext` 新增 `progress_state` 字段；`MainWindow` 新增 `run_progress_updated = pyqtSignal(str, object)`（携带 `task_run_id` 与快照，多目标并发不串台），切目标时直接投影该目标的 `RunContext`。
- **插件契约（`runtime/plugins/runtime.py`）**：`RunSnapshot` 增加可选 `progress` 字段，新增 `RunProgressEvent` 事件并通过 `RunEventListener` 的可选回调 `on_run_progress` 广播，供 `flow_schedule` 消费。
- **Android 端侧（`runtime/ondevice/task_runner.py`）**：`_TaskState` 增加 `self._progress: dict[str, Any]`，在 `snapshot()` 中直接输出 `"progress"` 字典，Kotlin 侧沿用现有轮询。

## 7. 多端 UI 展示规范

### 7.1 两层视觉区分约定

| 视觉元素 | 层 1（`explicit` 精确进度） | 层 2（`historical` 历史推算） | 层 0（`none` 无推算） |
|---|---|---|---|
| 进度条 | 主题主色实心条，可到 `100%` | 低饱和度/浅色条，封顶 `95%`；超时切换柔和琥珀色 | 隐藏进度条 |
| 主文案 | `128 / 500 轮 (25%)` + `预计剩余 02:34` | `历史预估 · 00:32 / ~00:59 · 约剩 27s`（超时：`超出均时 +13s`） | `已运行 00:32` |
| 阶段/提示 | 展示 `stage` 与可选 `detail` | Tooltip 展示样本数与均时（如「基于近 100 次完成记录」） | 仅显示 `运行中`（若有 `stage` 则附带） |
| 暂停态 | 冻结剩余时间显示，进度条置灰并标「已暂停」 | 同左 | 显示「已暂停」 |

桌面左侧顶栏是例外：三档都画出同一条轨道，层 0 与空闲时轨道留空，避免页签跟着显隐跳动。Android 悬浮窗仍按上表隐藏层 0 的进度条。

### 7.2 各 UI 落点

1. **桌面 · 左侧页签顶栏**：`TaskProgressWidget` 固定在「日常 / 批量 / 插件页签」之上，一行文案加一条始终画出的轨道。空闲显示「就绪」、轨道为空，高度与运行中相同，页签和开始按钮不随任务有无移动。它投影当前选中目标，切到任何左页都还在；当前目标以外仍有任务时，同一行末尾写「另有 N 个任务运行」。明细放在悬停提示里，不换行、不加高。
2. **桌面 · 执行目标列表（`execution_target_list`）**：第 1 列「状态」升级为紧凑内联进度（层 1：`运行中 · 128/500`；层 2：`运行中 · ~54%` / `运行中 · 超时`；层 0：`运行中`），Tooltip 展示完整 `stage`、`detail` 与剩余耗时。
3. **桌面 · 批量执行页（`BatchTab`）**：
   - `ST_RUNNING` 单元格显示紧凑短进度（`运行中 128/500` / `运行中 ~54%`），Tooltip 展示详情；
   - 当前子任务的摘要用左侧顶栏，进度页不再放第二张卡片。回看历史轮时不把正在跑的进度写进那一轮的格子。
4. **桌面 · 托盘与 `flow_schedule`**：最小化托盘 Tooltip 继续展示当前目标的短进度；底部状态栏留给热键和短提示，不再写任务进度。`flow_schedule` 通过 `RunSnapshot.progress` 透传展示，不感知顶栏位置。
5. **Android · 悬浮面板（`FloatService.kt`）**：直接复用运行骨架既有的 `runProgressLabel` 与 `runProgressBar`：
   - 单任务：层 1 主色条 + 步数/剩余时间；层 2 浅色条（封顶 95%）+ 历史预估/剩余或超时；层 0 保持隐藏。
   - 批量任务：`runProgressBar` 固定展示批量总进度，`runProgressLabel` 展示「批量 `processed/total`」，紧下方的独立单行 `runTaskProgressLabel` 展示「当前子任务层 1/层 2 短进度」（避免窄面板折行裁切）。

## 8. 分批实施与验收计划

| 批次 | 范围 | 核心改动 | 验收标准 |
|---|---|---|---|
| **Batch 1** | 能力声明、引擎内核与历史估算 | `workflows/metadata.py`（`provides` + `PROVIDED_CAPABILITIES`）、`analysis/program_check.py`、`workflows/progress.py`、`workflows/builtins/progress.py`、`workflows/engine/core.py`、`runtime/execution/single_task.py`、`core/history/daily.py`（历史估算器） | 1. 元数据解析/拒绝未知能力单测通过；<br>2. 静态检查能抓出「声明未调用」与「调用未声明」；<br>3. 历史估算器满足 `<100` 返回 `None`、`>=100` 过滤 `<3s` 并取近 100 条中间 80% 均值；<br>4. 全部核心模块无 PyQt6 依赖且 Python 3.10 兼容。 |
| **Batch 2** | 桌面 UI、脚本编辑器与插件透传 | `ui/scripts/metadata_panel.py`、`ui/execution/` 进度条控件、`ui/main/execution_runs.py` / `window.py` / `run_control.py`、`ui/batch/`、`runtime/plugins/runtime.py` | 1. 层 1 / 层 2 / 层 0 三态在左侧顶栏、目标列、批量单元格与明暗主题下展示正确；顶栏空闲仍占同一高度；<br>2. 多目标并发切换不串台；<br>3. `prepare_item` / `finish_item` 不误套主任务耗时；<br>4. 12 语言 i18n 覆盖测试通过。 |
| **Batch 3** | Android 端侧与悬浮窗 | `runtime/ondevice/task_runner.py`、`runtime/ondevice/batch.py`、`android/.../ui/FloatService.kt` | 1. 单任务层 1 / 层 2 / 层 0 在悬浮窗正确显隐与配色；<br>2. 批量模式进度条不跳变、两行文案清晰；<br>3. Chaquopy Python 3.10 实机/测试正常。 |
| **Batch 4** | 典型 `.wf` 接入 | 优先为 `gather_zhayu.wf`、`scan_all_loadouts.wf` 添加 `#% provides: [progress]` 与少量上报调用（`daily_jianghu.wf` 因单卡耗时方差大，走历史截尾均值更准） | 静态检查、模拟/单测与实跑均显示准确步数与平滑 ETA；未接入脚本零回归。 |
