# 全任务采集与离线工作流模拟（设计）

全任务采集、离线工作流模拟引擎、回归门禁增强（Phase A / P0 / P1）及桌面「任务诊断 → 模拟运行」控制台均已落地，并在真实 Android 设备录制任务（`daily/daily_checkin.wf`）上完成离线真 OCR 与缓存双档闭环验收。
实现入口：[simulation包](../../../../src/lvjiang/runtime/simulation/)（仅源码检出）、
[模拟运行面板](../../../../src/lvjiang/ui/simulation_panel.py)（仅源码检出）、
[CLI](../../../../scripts/simulate_workflows.py)（仅源码检出）、
[回归测试](../../../../tests/core/simulation/)（仅源码检出）。本工具不实现AI接管，也不上传截图。

## 1. 目标、验证边界与三类数据隔离

工具组合真实 `WorkflowEngine`、真实 RapidOCR 与模拟设备。设备只返回当前状态的无损 PNG；只有匹配的
动作或显式虚拟计时边才能迁移。点击错误不会“播放下一张正确图”。相同画面可以对应不同状态，
未录分支、未接入能力、非终态和业务失败均不能记通过。现有单元/契约测试继续保留；它们与场景模拟互补。

离线模拟的根本目的是替代“为了 mock 而 mock”的假单元测试：用一次真实任务跑通时落盘的外部环境数据，
脱离设备后反复用**当前仓库最新代码、最新 `.wf`（含全部多文件子调用）、最新布局/场景/模板资产**执行真实引擎与真实 RapidOCR。
因此严格区分三类数据，绝不混锁：

| 类别 | 包含内容 | 录制期 | 回放 / CI 期 |
|---|---|---|---|
| **被测对象（SUT）** | 当前源码、`WorkflowEngine`、RapidOCR、`config/system/` 与 `config/local/workflows/` 下的完整多文件 `.wf` 树、`scenes/`、`layouts/`、`templates/`、`references/`、`app.yaml`、`ocr.yaml`、`yysls/` | 仅在 `manifest.json` 记哈希作排障溯源 | **永远直连当前工作树最新资产**，fixture 仅存相对入口 `workflow_entry`（如 `daily/daily_checkin.wf`），绝不复制冻结 `task.wf` 或覆盖现行配置 |
| **外部可变输入（Fixture）** | 无损 PNG 帧与动作校验迁移、启动 `profile_snapshot` + 按调用 `profile_history_aggregate`、启动上下文（`params`/`session`/`user_attributes`/`delay_params`/`run_env`/`unattended`）、`start_wall_time` + 虚拟经过时钟、`rng` 种子、`app_*`/`android_app_*` 返回值、`_ui_callback` 回复 | 真实运行期通过引擎端口拦截并落盘 `context.json` | 按录制数据重放；屏幕帧结合动作校验推进，点歪或漏点直接判红 |
| **非决定性副作用（Isolation Mock）** | `equipment_ingest`、`role_attr_ingest`、`app_event`/`notify` UI 弹窗、`save()`、独立 `screenshot`、`profile_triggers` | 正常执行 | 落 per-case 隔离目录或内存 stub，**不污染真实数据、不弹真实 UI** |
## 2. 与识别帧诊断的分工

两条链路复用引擎旁路（GUI诊断仅用capture observer，全量录制另包装capture/input），但**用途、保留策略与产物相反**，不共用队列、编码或丢弃策略：

| 维度 | 识别帧诊断（内存环已实现，诊断包仍规划） | 全任务采集与模拟（本层，已实现首版） |
|---|---|---|
| 目的 | 定位一次偶发失败或人工介入的现场 | 把一次真实跑通固化成可反复回放的回归夹具 |
| 保留策略 | 默认最近100帧、50 MB双限FIFO，允许丢帧并按原因聚合 | 从启用起全量，不轮转；任何丢失标 `complete:false` 并拒绝转换 |
| 图像 | 有损 WebP 诊断副本（候选参数，未校准） | 无损 PNG，保留识别像素 |
| 产物 | 当前仅内存帧与元数据；incident ZIP/查看器尚未实现 | 原始 tape + 人工侧车 → 状态图 fixture → 覆盖报表 |
| 资源 | 内存环，受编码与元数据预算约束 | 流式落盘，磁盘 512MB / 原图 32MB / 单编码 worker |
| 文档归属 | [反馈诊断包设计](../../02-decisions/04-platform/33-feedback-diagnostics-channel.md) | 本页（30-design，已实现） |

## 3. 实现结构

| 模块 | 职责 |
|---|---|
| [recording.py](../../../../src/lvjiang/runtime/simulation/recording.py)（仅源码检出） | `FullTaskRecorder` 与 `compile_tape`：准入复制、有界队列、单编码 worker、自动落盘 `context.json`、原地 `--auto` 自动编译与人工侧车编译 |
| [scenario.py](../../../../src/lvjiang/runtime/simulation/scenario.py)（仅源码检出） | `Scenario.load` 校验与 `SimulatedDevice`：状态图、动作匹配（严格 `box` / 宽容档 / `mismatch_policy: stay`）、虚拟时间推进与期望断言 |
| [runner.py](../../../../src/lvjiang/runtime/simulation/runner.py)（仅源码检出） | 每 case 独立子进程/运行根、挂载当前工作树 `config/system/` 与多文件 `.wf` 树、审计门禁、无人值守弹窗门禁、watchdog、逐帧事件流与结果汇总 |
| [diff_overlay.py](../../../../src/lvjiang/runtime/simulation/diff_overlay.py)（仅源码检出） | `ReplayActionMismatch` 失败时生成红绿 Diff 标注图（`mismatch_diff.png`）：期望落点/容差框、实际请求坐标与顶部信息条 |
| [ocr_cache.py](../../../../src/lvjiang/runtime/simulation/ocr_cache.py)（仅源码检出） | 本地两档 OCR 缓存（按模型 hash、OCR 清洗版本、布局 hash、`image_sha256`、`crop_rect` 寻址，任一变动自动失效） |
| [catalog.py](../../../../src/lvjiang/runtime/simulation/catalog.py)（仅源码检出） | 静态能力预检、fixture/入口哈希关联、覆盖报表（catalog v2） |
| [bundle.py](../../../../src/lvjiang/runtime/simulation/bundle.py)（仅源码检出） | 外部独立 `.wf` 的受控依赖打包与哈希清单（工作树内 `.wf` 默认直连 `workflow_entry`，无需冻结） |
| [policy.py](../../../../src/lvjiang/runtime/simulation/policy.py)（仅源码检出） | 纯函数白名单与不可用节点名单（见 §8） |
| [host.py](../../../../src/lvjiang/runtime/simulation/host.py)（仅源码检出） | 宿主 `recording_scope` 装配（接入 GUI 录制与环境变量 `LVJIANG_SIM_RECORD=1`），绑定 `FullTaskRecorder` 与外部环境录制端口 |
| [simulation_panel.py](../../../../src/lvjiang/ui/simulation_panel.py)（仅源码检出） | 任务诊断「模拟运行」GUI 控制台：全量录制开关、统一目录浏览、一键原地编译、离线回放与右侧实时逐帧/Diff 画面预览 |

引擎侧共提供以下可选注入接缝（未开启录制/模拟时默认全部直通真实实现，现行行为零变化）：

1. **`capture_observer` 与 `runtime_clock`（含 `wall_time()`）**：前者旁路采集新帧/复用事件，后者统一收口单调等待、睡眠及 `clock()`/`datetime()` 墙钟（录制记 `start_wall_time`，回放按 `start_wall_time + 虚拟经过时间` 推进）。
2. **`profile_port`（`ProfilePort`）**：统一收口 `workflows/builtins/profile.py` 全部读写与历史聚合调用。常规 Profile 采用「启动全量快照 + per-case 隔离副本」，`profile_history_aggregate` 采用「按调用记录 `(args) -> return_value` 原样重放」，并隔离 `profile_triggers`。
3. **`app_controller` / `android_app_controller`**：收口 `app_is_running`/`app_start`/`app_stop`/`android_app_*` 调用，录制返回值并在离线回放重放。
4. **`rng`（`random.Random`）与副作用隔离**：收口坐标/延迟随机源以支持可复现回放；`equipment_ingest`/`role_attr_ingest` 依赖隔离 `users_dir`，模拟 `_ui_callback` 将 `app_event`/`notify` 记为非阻塞旁路事件。
## 4. 原始记录与显式装配

`FullTaskRecorder`与诊断方案的100帧FIFO分开：全任务模式保存从启用起全部后端取图，不轮转删除开头。
用无损PNG保存识别像素，不用诊断WebP替代识别输入。默认磁盘512,000,000 bytes、自有原图
32,000,000 bytes、有界队列32项、一个编码worker。队列还承载元数据；这些是可调上限，不是总RSS。
原始后端缓冲、编码临时对象、PNG bytes、OCR及Python运行时另计。准入复制有成本，编码/磁盘不在识别线程等待。

以下是显式宿主的低层全量集成示意；GUI最近帧诊断不调用`recording_scope`。CLI `--record`全量录制能力保留，尚无真实设备采集：

```python
from pathlib import Path
from lvjiang.runtime.simulation.recording import FullTaskRecorder
from lvjiang.workflows.engine import WorkflowEngine

recorder = FullTaskRecorder(
    Path(output_directory), workflow=Path(workflow_path), task_run_id=existing_task_run_id,
    context={"engine_revision": source_revision},
)
capture = recorder.wrap_capture(existing_capture_backend, engine_epoch="engine-1")
input_ctrl = recorder.wrap_input(existing_input_backend, capture)
engine = WorkflowEngine(
    capture=capture, input_ctrl=input_ctrl, ocr=existing_ocr, layout=existing_layout,
    capture_observer=recorder.observer("engine-1", capture=capture),
)
try:
    engine.execute(workflow_path)
finally:
    recorder.close()  # 有限等待；在任务后台线程收尾，不在Qt主线程调用。
```

- 同时使用`wrap_capture`与`capture_observer`：前者记录后端getter（含wait-stable与lossless），
  后者将引擎`frame_seq/source/reused`关联到后端`device_seq`。只传observer不等于全后端采集。
  scope同时重绑/恢复缓存的KeyStateRegistry；真实按键释放仍在封口前记录。输入包装显式透传target_hwnd写入，不能令窗口重绑只改包装器。
- `engine_epoch + device_seq`标识原始样本；引擎`frame_seq`是消费快照，不是全局录像帧号。
  from-last只记消费，不重复复制；wait-stable新取图不能篡改旧快照的绑定。
- 异步准入前复制BGR uint8原图，编码失败不改变工作流识别输入。录制失败停止准入、标记不完整，
  不轮转、不静默丢帧后声称完整，也不自动停止业务任务。宿主可读`status`显示原因。
- 输入旁路只记录请求坐标、有限参数与分发/失败，不把“调用返回”当作游戏执行成功，不冒称后端随机偏移后的真实落点。
- `context`只接受显式版本/哈希/目标元信息，复用既有task_run_id；不扫描session、凭据或用户数据库。
  一个recorder对应一个显式任务/目标；多个目标必须用不同目录与实例。额度按任务计算，整个批次及历次录制累计另计，当前无自动清理，需主动管理磁盘，不能理解为所有录制合计仅512MB。
- 自动OCR结果/业务状态标注尚未接入；`event()`可由宿主补有界事件，日志不能自动推导可靠状态图。
- 队列/原图/元数据/磁盘/复制/编码异常、收尾超时都会留下`complete:false`及原因；转换器拒绝此记录。
  进程崩溃/磁盘故障不能保证落盘，编码原生调用无法强制取消，不完整记录只能用于人工诊断。

原始目录与编译产物统一合并在 `logs/sim/<task_id>_<YYYYMMDD_HHMMSS>/`（无历史拆分目录）：包含 `manifest.json`、`events.jsonl`、`context.json`、`frames/*.png`，原地编译后直接在同目录生成 `scenario.json`（不重复拷贝 PNG）。内部运行产物默认输出至 `logs/sim/_runs/`，本地 OCR 缓存输出至 `logs/sim/_ocr_cache/`。
清单包含格式版本、完整性、录制 UUID、任务 ID、工作树相对入口 `workflow_entry`、WF 哈希、帧/事件计数、事件流 SHA256 及环境版本；`context.json` 自动落盘启动参数、环境标志、`start_wall_time`、Profile 运行时快照及历史聚合/App 调用记录。
对工作树内的 `.wf`（`config/system/workflows/` 与 `config/local/workflows/`），回放直接通过 `workflow_entry` 挂载当前最新多文件 `.wf` 树，不再复制生成 `task.wf` 或 `workflow_bundle/`；仅对工作树外的独立脚本保留 `workflow_bundle/` 打包支持。

## 5. 工具 → 任务诊断（诊断调试 & 模拟运行）

工具菜单打开非模态「任务诊断」对话框，包含两个页签：

- **诊断调试**：两个开关（「开启内存记录截屏」「开启任务实时落盘」）与「开始落盘 / 停止落盘」按钮，默认全关；内存上限默认 100 帧、50 MB（十进制 50,000,000 bytes）。只存本进程，不写用户配置；重启恢复关闭。详情见[反馈与任务诊断合流](../../../30-design/02-decisions/04-platform/33-feedback-diagnostics-channel.md)。
- **模拟运行**（[simulation_panel.py](../../../../src/lvjiang/ui/simulation_panel.py)（仅源码检出））：
  - **全量录制开关**：开启后，下次真实任务运行通过 `host.recording_scope` 全量无损录制到 `logs/sim/<task_id>_<YYYYMMDD_HHMMSS>/`（也支持环境变量 `LVJIANG_SIM_RECORD=1`）。
  - **一键原地编译与离线回放**：直接列举 `logs/sim/` 下的用例目录，支持 `--auto` 原地编译（默认 `box_pad = 60 px` 适配真机点击随机偏移，CLI 默认仍为 `0` 严格校验）、可选 OCR 缓存与离线运行。
  - **实时逐帧预览**：回放子进程通过事件流实时推送当前状态帧，右侧预览区随步骤逐帧刷新当前画面；若发生动作不匹配失败，自动切换展示 `mismatch_diff.png` 红绿标注图。
- 设置在下次单任务/批次启动时冻结；后续切页、关闭对话框、中途启停或修改限额不影响已运行的目标、任务与本批次后续脚本。关闭时不构造录制/诊断 scope 或设备包装，现行任务执行零开销。
最近帧实现位于[task_diagnostics.py](../../../../src/lvjiang/runtime/task_diagnostics.py)（仅源码检出）：

- 仅旁路任务引擎实际消费的原始识别画面，不截ROI、不画标注，不采集UI预览或遍历后端视频帧。独立`screenshot`导出不计入；随后`from last`用于识别时仍可收录该帧。压缩副本绝不替换识别输入。
- 每次执行独立capture_scope，绑定现有task_run_id、batch_run_id和目标；每scope以frame_seq去重，重复消费不重复压缩。批量使用history子任务ID；生命周期/恢复脚本沿用所属运行ID并以capture_scope区分，不伪造历史。
- 每任务独立WebP内存环（quality80，待真实样本校准），按FIFO淘汰直到帧数与「压缩图+UTF-8帧元数据」字节数**同时不超限**；恰好100帧或50 MB可保留。单帧压缩后大于整个配额则丢弃该帧，不清空已有帧。
- 一个编码worker；准入即复制稳定BGR uint8原图，最多4个原图（含编码中）且合计不超过32,000,000 bytes。原图超限、队满、编码失败均计数降级，不等待编码/队列空位，不改变业务结果。复制本身有开销。
- 计数器、队列、元数据均有界；源码对象/编码器临时内存、Python对象开销另计，50 MB不是总RSS。并行任务各有预算；宿主只保留最近启动任务的缓存，其他任务退出后释放，不能把每任务配额当全程序内存上限。
- worker在任务线程退出前最多等待2秒收尾，超时丢弃排队帧及迟到结果并标记incomplete，不能强杀原生编码调用。业务completed/failed/cancelled单独记录；采集错误不改变返回值、不自动确认弹窗。
- 当前通过宿主`_task_diagnostics.latest.snapshot()`查看有界元数据/丢帧统计，`frames()`取得只读WebP和关联元数据；调用方若额外保留这些对象，其内存自负。封口日志记录任务ID、scope、帧数、字节和丢帧原因。
- 不落盘、不生成ZIP、不上传；退出即清空。异常包与反馈上传已收口到 [反馈诊断包设计](../../02-decisions/04-platform/33-feedback-diagnostics-channel.md)。此有损缓存不适合作为全任务模拟fixture。
- 离屏Qt真实WorkflowWorker/BatchScheduler、真实引擎与合成OCR场景已验证装配；未连接真机，未测量Windows录制负载/游戏小字质量。

## 6. 录完后编译（自动编译与人工侧车）

支持两种编译模式，均不修改原始 `manifest.json` / `events.jsonl` / `frames/*.png`，默认原地写入同目录 `scenario.json`：

1. **自动编译（推荐，真机录制直出回归用例）**：
   基于 `events.jsonl` 中的 `capture` 与动作事件自动生成「顺序状态链 + 动作校验边」，自动为连续无等待截图补齐推进边（适配 3D 动态画面轮询），并自动合入录制落盘的 `context.json` 与 `workflow_entry`（直连当前工作树多文件 `.wf` 树）：

```bash
.venv/bin/python -B scripts/simulate_workflows.py compile logs/sim/<task_id>_<ts> --auto --box-pad 60
.venv/bin/python -B scripts/simulate_workflows.py run logs/sim/<task_id>_<ts> --output logs/sim/_runs --no-ocr-cache
```

2. **人工标注侧车（多分支 / 精细状态图场景）**：
   用绑定原始哈希的侧车文件选择代表帧、声明状态与动作边：

```bash
.venv/bin/python -B scripts/simulate_workflows.py annotation-template /tmp/task-tape /tmp/task-annotations.json
# 人工查看frames与events.jsonl，编辑侧车中的frames/start/edges。
.venv/bin/python -B scripts/simulate_workflows.py compile /tmp/task-tape /tmp/task-case-new --workflow /tmp/source-task.wf --terminal done --annotations /tmp/task-annotations.json --context /tmp/reviewed-fixture-context.json
.venv/bin/python -B scripts/simulate_workflows.py run /tmp/task-case-new --output /tmp/task-case-results-new
```
`--context`为可选、人工审查的≤2,000,000 bytes JSON；不指定时仍可转换。只允许`layout`、`params`、`environment`、`run_env`。
默认复用已校验的录制布局；context可显式覆盖。`params`作为真实引擎初始变量，`environment`只支持`delay_params/session/attributes/unattended`；
延迟为非负有限数值，unattended必须布尔值。`attributes`为按用户名声明的字段快照，真实`user_get`读取该数据；未知用户/字段报unsupported，已知不存在须显式`null`，不回退真实用户文件。
`session`目前仅绑定隔离引擎上下文，不会因此开放被禁止的领域函数。场景用`env/check_env`时必须明确`run_env`，不能空环境走空分支后冒充通过。
例如：`{"params":{"synthetic_input":7},"run_env":"desktop","environment":{"unattended":true,"attributes":{"synthetic-user":{"level":7}}}}`。
这些是合成字段，不是自动提取的真实账户配置。context会成为fixture内容，必须自行确认没有凭据。

侧车是UTF-8 JSON，字段如下（哈希和事件号必须换成实际值；不是可直接执行的完整fixture）：

```json
{
  "format_version": 1,
  "events_sha256": "原始事件流SHA256",
  "workflow_sha256": "录制时WF的SHA256",
  "frames": {"1": "start", "8": "loading", "15": "done"},
  "start": "start",
  "edges": [
    {"source": "start", "target": "loading", "action": "click", "match": {"box": [70, 60, 200, 130], "button": "left"}},
    {"source": "loading", "target": "done", "action": "timer", "after": 1}
  ]
}
```

`frames`键是capture事件的`event_seq`，不是列表下标/日志行猜测，也不是引擎frame_seq；值是人工定义的状态ID。
未选择帧仍留在原始记录，不能据此声称其分支已覆盖。两个语义状态允许选择同一视觉内容。
侧车的图为唯一标注来源，不与原tape的边叠加；错误哈希、缺失事件、缺帧/损坏会拒绝转换。
不提供侧车时可使用采集时显式`state_id/edge()`标注；同状态的不同像素变体会拒绝转换，要求人工选代表或拆状态。
转换记录原manifest/事件/标注哈希、原始总帧数及代表状态数，不修改raw tape。

## 7. 图契约与失败判定

转换后的`scenario.json`字段与动作实现以[scenario.py](../../../../src/lvjiang/runtime/simulation/scenario.py)（仅源码检出）的
`Scenario.load`、`SimulatedDevice`为准。最低要求是版本、来源、WF文件及哈希、状态图、起点与终点。
可显式补`layout/params/expected_return/limits/run_env`；`run_env`只能为空、`desktop`或`android`，不按宿主OS猜设备。
布局/参数仍须人工审查，不允许夹带真实账户凭据。

- 每个state引用带SHA256的PNG；相同画面不必同状态。路径必须在fixture内，元数据、WF、像素、文件与总帧字节均有限额。
- 动作支持click/drag/move/scroll/key_down/key_up/mouse_button，以及显式timer。
  坐标box是包含边界的像素矩形，按该状态真实尺寸验证；不使用“整屏都是有效点击”的全局容差。
- 点击需指定button与box；拖动需起终点box。hold/duration/interval缺省只匹配未指定值，非任意时长通配。
  可显式声明数值或范围，以及状态进入后的min_elapsed/max_elapsed时间窗；多边同时命中报错。
- 等待推进虚拟时间，timer必须正值、同一状态最多一条；纯截图不推进时间。
  纯循环靠事件上限终止，显式等待靠虚拟时限，OCR/native卡住靠父进程墙钟watchdog杀子进程。
- 只有显式等待/输入持续时间推进虚拟时间；真实OCR的CPU耗时不计入虚拟时间。靠无等待忙轮询/未建模外部异步才能前进的路径不在当前等价保证内。
  动作边表示请求被接受，随后推进其显式持续时间；需要释放边界时用key_down/key_up或mouse_button分边，不推测游戏物理过程。
- 默认零隐式输入延迟、零随机偏移；显式前后延迟区间取中点以便重现。真实随机扰动需另建有证据的fixture范围，不冒充生产时序等价。
- 不知道的输入、错误点击、未支持参数、遗漏分支会记录失败/unsupported，不自动等待后跳到正确图；失败是粘性的，WF捕获异常也不能抹掉。发生 `ReplayActionMismatch` 时，自动生成 `mismatch_diff.png`（原图 + 期望落点/容差框 + 实际请求坐标 + 顶部信息条）。
- 必须终态、无设备失败、符合既有业务返回协议；有 `expected_return` 时还要相等。负数/失败 dict 不因“没抛异常”而成功。
- **P0 回归门禁增强**：
  - **无人值守弹窗门禁**：`environment.unattended = true` 遇到 `pause` 记命中并抛中断；遇到 `confirm`/`input`/`choose` 若未在 `ui_script.responses` 显式授权则立即判失败并指明弹窗种类、消息与 WF 行号；`notify`/`app_event` 记为非阻塞旁路事件。
  - **状态覆盖断言**：`scenario.json` 支持 `expectations.must_visit` 与 `expectations.forbid`，全部命中且无禁入状态才算 passed。
  - **结果如实标注**：`result.json` 固定输出独立计数 `cached`（OCR 缓存命中数）、`tolerated_mismatch`（宽容/停留档命中数）与 `recording_complete`，未开启时为 `0`。
- **P1 加速与宽容档**：
  - **两档 OCR 缓存**：`--ocr-cache <dir>` 按 `(模型 hash, ocr_cleaner 版本, 布局 hash, image_sha256, crop_rect)` 命中加速本地调试；发版/CI 门禁强制 `--no-ocr-cache` 真推理。
  - **宽容匹配与停留策略**：fixture 可显式配置 `tolerance`（比例容差）、`match_direction_only`（方向滚屏）或 `mismatch_policy: stay`（强制配重试/步数上限并计入 `tolerated_mismatch`）；CLI 默认仍为严格 `box`。
## 8. 能力边界：支持什么、明确拒绝什么

模拟worker在导入产品前换LVJIANG_ROOT/HOME/临时/缓存目录，配置、history、日志均进本case运行根。
父进程不向子进程透传账号/模型token等环境项。审计门禁拒绝网络socket、创建外部进程、运行根外写文件/数据库，
读取限于fixture、源码、解释器/系统依赖及本case根；不扫描真实配置。
这是可信WF的意外I/O防护，**不是恶意代码的操作系统级沙箱**，不要运行来历不明脚本或插件。

以下节点在静态预检阶段直接拒绝执行（`policy.UNSUPPORTED_NODES`），不做「猜一个合理结果」的降级：

| 拒绝节点 | 原因 |
|---|---|
| `Paste` | 输入文本未建模，且会把用户内容带进 fixture |
| `Timeline` / `TimelineEntry` / `ReplayInputTrace` | 输入轨迹/并发手势时间线未建模 |
| `Align` | 对齐动作依赖真实画面反馈，无等价模拟 |
| `AndroidAppAction` | Android 应用生命周期未建模 |
| `Place` | 依赖游戏内位置状态，未建模 |

其余受限能力：外部/Python过程、插件转换/副作用工具、剪贴板、未在 `ui_script.responses` 声明的人工交互仍拒绝执行。`ProfilePort`、`app_controller`/`android_app_controller`、`wall_time()` 与 `rng` 已通过隔离端口接入录制与回放；真实游戏接入仍须按能力声明隔离契约，不靠放开任意插件执行或返回固定成功补齐。
已支持受控、完整哈希固定的WF库导入，使用真实引擎原有resolver执行；不替换库函数返回值。路径逃逸、循环、缺库/改库会拒绝。

## 9. 工具入口与命令

在仓库根使用已有 `.venv`；命令中的目录由使用者选择，须为新的临时目录，不放入真实配置目录。
Windows将解释器路径换为 `.venv\Scripts\python.exe`。以下数字均为工具参数，不是实测性能承诺。

```bash
.venv/bin/python -B scripts/simulate_workflows.py demo /tmp/wf-demo-new
.venv/bin/python -B scripts/simulate_workflows.py run /tmp/wf-demo-new /tmp/wf-demo-new --output /tmp/wf-results-new --jobs 2 --timeout 30 --record
.venv/bin/python -B scripts/simulate_workflows.py package /path/to/task.wf /tmp/task-bundle-new --root /path/to/local/workflows --root /path/to/system/workflows
.venv/bin/python -B scripts/simulate_workflows.py catalog --workflows-root config/system/workflows --fixtures-root /tmp/reviewed-wf-fixtures --output /tmp/wf-catalog.json
.venv/bin/python -B scripts/simulate_workflows.py run-discovered /tmp/wf-catalog.json --output /tmp/wf-coverage-new --jobs 2 --timeout 30
```

`demo`生成明确标为`synthetic`的640×160画面和WF：识别12345→点击识别位置→确认同画面的加载态→显式等待1秒→识别67890→返回0。
开始态与加载态画面相同，但加载完成必须经过计时边；截图调用本身不前进。
`--record`显式把此次模拟运行的全部后端取图另存到`case-*/recording/`，来源仍是synthetic，不冒充游戏采集。
不加该参数则不录制；采集完整性在`recording_complete`单独报告，不反写任务执行状态。
`run`为每个输入案例建独立Python子进程/运行根、OCR实例、随机状态、日志和结果。
相同fixture也可作为两次独立案例并行运行。`--jobs`限制并行数，实际CPU/RSS需在目标机器测量。

每个`case-*`下有`result.json`、`events.jsonl`、有限轮转的`workflow.log`、`worker.log`与隔离`runtime/`。
父目录`run-*.json`汇总；退出码0要求全部案例`passed`，否则1。
`unsupported`与`timeout`都不是通过。开启`--record`后录制不完整也令CLI退出1，任务结果与录制结果仍分开。结果中的访问状态/边仅代表**此fixture声明的图**，不代表所有业务路径覆盖率。

`package`只复制实际入口/递归WF依赖；独立调用后需在fixture里声明`workflow_bundle`相对路径，入口哈希必须一致。
桌面采集与`compile`已有该步骤，无需手工重复打包。根的顺序就是显式覆盖优先级，不递归发现插件或用户数据。
`catalog`仅静态读取所给WF/fixture根，不执行游戏任务、不扫描session；只对有效且入口SHA匹配的fixture建立关联。
静态能力预检保守检查可达过程/语句，未按任意条件消除所有未走分支；不支持时可进一步为真实分支建模，不能当作通过。
静态能力状态、是否有录制、实际运行结果是不同维度：supported只表示该入口可达语句通过能力检查，不表示游戏已通过或领域上下文已声明。
`run-discovered`在独立子进程并行执行已匹配fixture，输出`coverage.json`：passed/failed/unsupported/timeout/missing_recording及独立capability_counts。
库不当成独立任务；缺记录、无任务、无效fixture或任一非通过结果均使总覆盖失败，返回码1；不是把有fixture的少数全绿就宣称所有WF通过。
入口与依赖哈希都与catalog时的源文件比对；仅入口未变而源库变化的旧fixture会明确拒绝，不拿旧库的通过冒充当前回归。catalog v2固定显式源根、WF文件清单/哈希与fixture整个scenario清单哈希（包含布局/参数/环境/状态图），分发前后重新核对当前源树，变化/缺失均拒绝作为当前源码覆盖。旧catalog须重建；不会因fixture仍与旧catalog一致就放行。
布局是录制/人工声明的场景，不自动读取真实用户当前配置；它是否仍代表实际游戏页面须重新录制或人工复核。

回归中有两条未修改的现有系统库证据：`lib/numeric.wf`真实gcd过程与`subcall/page_detection.wf`真实菜单识别过程。
后者使用仓库内明确合成的「包裹/培养」PNG经过真实RapidOCR，不预设OCR答案；不是游戏截图，也没有宣称真实页面布局/中文OCR已全覆盖。

## 10. 对外部「全量录制 + 并行帧跳转」方案的取舍

外部曾提出 v1.0「一次录制 → 状态机建模 → 多进程并行回放」方案。本表落定**采纳/不采纳**与最终实现状态；
暂缓的 P2 远期扩展已收口至 [全局待办（可选远期增量）](../../../20-plans/01-backlog.md#10-可选远期增量)（仅源码检出）：

| 外部建议 | 处置 | 理由与现状 |
|---|---|---|
| 原分辨率、无损录制（不缩放、不转 WebP） | 采纳，已实装 | 布局比例裁剪与灰度模板匹配强依赖原始画布尺寸 |
| 图片按内容寻址去重（sha256/缩略图判同图） | 暂不采纳（P2 远期） | 现状每帧独立 `frames/NNNNNNNNN.png` 且已跑通；去重只共享字节、不合并事件与帧号，收益待样本量证明 |
| MAD/感知哈希自动生成状态节点与边 | 不采纳 | 会把多轮循环合并、把「点了没反应」抹成自动边；现状采用动作事件驱动的 `--auto` 顺序校验边或人工侧车确认（§6） |
| 比例坐标 + 欧氏容差（`x_ratio/tol`）、`match_direction_only` 作默认匹配 | 不采纳为默认；显式宽容档已实装 | CLI 默认严格 `box` 校验；显式宽容档与 `box_pad` 可选开启并保留原始偏差数值 |
| `mismatch_policy: stay`（点空不判失败） | 已实装（显式开关） | 默认失败粘性；开启 `stay` 强制配重试/步数上限并计入 `tolerated_mismatch` |
| `paste` / `key_hold` 动作与输入轨迹回放 | 不采纳 | `Paste`/`Timeline`/`ReplayInputTrace` 在 `UNSUPPORTED_NODES` 硬拒（§8）；输入文本也不该进 fixture |
| `ui_script`：无人值守下误用 `confirm` 即判失败 | 已实装 | 复刻 `unattended.py` 契约，未在 `ui_script.responses` 授权的弹窗直接判失败并定位行号 |
| `must_visit_states` / `forbid_states` 断言 | 已实装 | `expectations.must_visit` / `forbid` 纳入通过判定 |
| 失败红绿 Diff 标注图 | 已实装 | `diff_overlay.py` 生成 `mismatch_diff.png`，GUI 右侧自动展示 |
| 两档 OCR 缓存（`--ocr-cache` / 发布门禁强制真推理） | 已实装 | `ocr_cache.py` 键含模型 hash/清洗版本/布局 hash/图与裁剪框，`result.json` 标 `cached`；CI 门禁走 `--no-ocr-cache` |
| Profile 启动快照隔离与历史聚合重放 | 已实装（`profile_expected` 留 P2） | `ProfilePort` 采用启动快照 + 隔离副本 + `profile_history_aggregate` 按调用重放，不污染真实库 |
| 注入虚拟墙钟与随机源 | 已实装 | `runtime_clock.wall_time()` 按 `start_wall_time + 虚拟经过时间` 推进，`engine.rng` 收口随机源 |
| 「彻底替代现有全 Mock 假测试」 | 不采纳 | 二者互补：mock 覆盖 DSL 控制流与未录分支的异常路径，模拟只覆盖录过的画面路径 |
| GitHub LFS 私有仓作为前置 | 不采纳为前置（P2 远期） | 真实游戏 fixture 存储与脱敏策略待样本规模扩大后统一确定 |
| `sanitize` 一键打码后即可安全提交 | 不采纳为承诺 | 固定区域遮罩会破坏被测识别，且不能保证删尽敏感像素；只能做人工辅助 + 人工复核并注明已遮区域 |
| 12MB / 长边 1280 / Q75、整份夹具 8–18MB、1.5–2 天工期、30 秒抓出、4 Worker 连续 3 轮 100% | 不采纳为事实 | 前者属诊断方案的候选参数，其余均未实测；本文只写工具参数与可复现结论 |


## 11. 验收状态与后续

1. **工具层与门禁回归**：`tests/core/simulation/` 全量通过，覆盖无损录制、配额与完整性校验、动作不匹配粘性失败、无人值守弹窗门禁、`must_visit`/`forbid` 断言、`mismatch_diff.png`、两档 OCR 缓存、宽容匹配与 `stay` 策略及多进程隔离。
2. **真机端到端闭环**：已在真实 Android 设备完成 `daily/daily_checkin.wf` 全量录制（`logs/sim/daily_checkin_20261228_191200/`，15 帧 2800×1260，含真实 `profile_snapshot` 与参数上下文），经 `--auto --box-pad 60` 原地编译后，直连当前工作树多文件 `.wf` 树，在离线真 RapidOCR（`--no-ocr-cache`，`cached: 0`）与本地缓存档（`--ocr-cache`，`cached: 29`）下均 100% 跑通（`status: passed`）。
3. **后续扩展**：剩余可选远期增量（`profile_expected` 终态记账断言、图片内容寻址去重、真实游戏 fixture 存储与脱敏策略）统一登记在 [全局待办](../../../20-plans/01-backlog.md#10-可选远期增量)（仅源码检出），不再单独维护计划文档。
