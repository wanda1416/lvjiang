# 离线 WF 模拟的回归门禁增强（计划）

> 状态：实施中。本文收敛从「真实任务一次落盘」到「脱离设备接入全量 CI 回归」的边界、
> 引擎环境 Hook 点与分阶段增强项；首版框架设计与已实现契约见
> [全任务采集与离线工作流模拟（设计）](../30-design/01-architecture/09-workflows/06-workflow-simulation.md)。

## 1. 目标与核心边界：SUT 永远最新，只录外部环境

离线 WF 模拟的根本目的是**替代「为了 mock 而 mock」的假单元测试**：用一次真实任务跑通时落盘的外部环境数据，
脱离设备后反复用**当前仓库最新代码、最新 `.wf`、最新布局/场景/模板资产**执行真实引擎与真实 RapidOCR，
验证后续改动是否破坏已有任务兼容性。

因此必须严格区分三类数据，绝不混锁：

| 类别 | 包含内容 | 录制期 | 回放 / CI 期 |
|------|----------|--------|--------------|
| **被测对象（SUT）** | 当前源码、`WorkflowEngine`、RapidOCR、`config/system/` 下的 `.wf`、`scenes/`、`layouts/`、`templates/`、`references/`、`game_config.yaml`、调律规则 | 仅在 `manifest.json` 记哈希作排障溯源 | **永远加载当前工作树最新资产**，绝不锁旧副本覆盖现行配置 |
| **外部可变输入（Fixture）** | 屏幕帧（无损 PNG）、Profile 运行时值快照、`profile_history_aggregate` 调用返回值、启动上下文（`params`/`session`/`user_attributes`/`workflow_config`/`delay_params`/`run_env`/`unattended`）、墙钟起点与随机种子、`app_*`/`android_app_*` 返回值、人工交互回复 | 真实运行期通过引擎端口拦截并落盘 | 按录制数据重放；屏幕帧结合动作校验推进，点歪或漏点直接判红 |
| **非决定性副作用（Isolation Mock）** | 装备入库（`equipment_ingest`）、角色属性入库（`role_attr_ingest`）、表单 UI 弹窗、`save()`、独立 `screenshot`、进度回调、`profile_triggers` | 正常执行 | 落 per-case 隔离目录或内存 stub，**不污染真实数据、不弹真实 UI** |

### Profile 混合策略

- **常规 Profile 读写**（`profile_get/set/inc/observe/locked/all/cap/model`）：采用**启动快照 + 隔离内存/临时库副本**。
  单用户运行时数据仅千条级，体积很小；写操作只落隔离副本、后续读能看到本次写入，且支持任务结束后校验最终记账结果。
- **历史聚合统计**（`profile_history_aggregate`）：不搬历史库，采用**按调用记录 `(args) -> return_value`**，回放时原样返回。

## 2. 引擎统一环境 Hook 点（Phase A，优先实施）

现有 `WorkflowEngine` 已具备 `capture`、`capture_observer`、`input_ctrl`、`runtime_clock`（单调时钟）、
`_ui_callback`、`_save_callback`、`user_attributes_snapshot` 与 `users_dir`。为承接真实任务完整录制与离线回放，
需统一收口其余 4 处外部环境读写点（默认全部直通真实实现，保持现行行为零变化）：

1. **`engine.profile_port`（`ProfilePort`）**
   - 收口 `workflows/builtins/profile.py` 全部 Profile 读写与历史聚合调用。
   - 录制时包 `RecordingProfilePort`（启动导出快照 + 记历史聚合调用）；回放时换 `ReplayProfilePort`（隔离副本 + 历史聚合重放，并隔离 `profile_triggers`）。
2. **`engine.app_controller` / `engine.android_app_controller`**
   - 将 `builtins/system.py` 中 `_apps()` / `_android_apps()` 改为优先使用注入控制器（不因缺少真 `_android_device` 而拒绝注入的模拟控制器），支持录制 `app_is_running`/`app_start`/`app_stop`/`android_app_*` 返回值并在离线回放重放。
3. **墙钟与随机源收口（`runtime_clock.wall_time()` + `engine.rng`）**
   - 为 `RuntimeClock` 增加可选 `wall_time()`，收口 `builtins/general.py` 的 `clock()`、`datetime()`，后续接入 Profile 周期边界；录制时记录 `start_wall_time`，回放按 `start_wall_time + 虚拟经过时间` 推进。
   - 在引擎注入可固定种子的 `rng: random.Random`，收口 `base/coords.py`、`base/actions.py`、`engine/actions.py` 中的 `random.uniform`。
4. **领域副作用隔离（`equipment_ingest` / `role_attr_ingest`）**
   - 依赖 `engine.users_dir` 落隔离目录；模拟器的 `_ui_callback` 将 `app_event` / `notify` 作为非阻塞旁路事件记录而非按交互弹窗判失败，保证装备/角色扫描脚本可安全跑通且不污染真实库。

## 3. P0：把已知缺陷变成断言（纯增量，不改现有判定）

### 3.1 无人值守弹窗门禁

- **触发场景**：`environment.unattended = true` 的用例遇到 `confirm` / `input` / `choose`。
- **期望行为**：按 `runtime/batch/unattended.py` 的真实契约复刻——`pause` 记命中并抛中断（不卡死）；
  `confirm`/`input`/`choose` 若未在 fixture 的 `ui_script.responses` 显式授权，**立即判用例失败**，
  错误信息写明弹窗种类、消息与 WF 源码行号；`notify` 与 `app_event` 记为非阻塞旁路事件。
- **验收**：故意把一个 `pause` 改成 `confirm` 的脚本必须被稳定抓出；`ui_script.responses`
  显式授权后同一脚本恢复通过。

### 3.2 状态覆盖断言

- **新增字段**（`scenario.json` 的 `expectations`）：`must_visit` / `forbid`，元素是状态 ID。
- **判定**：`must_visit` 全部命中且 `forbid` 一个都不出现才算 passed；失败原因列出缺失/意外状态。
- **验收**：删掉一条必经边后用例变红且原因指向具体状态 ID。

### 3.3 结果如实标注

- `result.json` 增加独立计数：`cached`（OCR 缓存命中）、`tolerated_mismatch`（宽容/停留档命中）、
  `recording_complete`（已存在）。未开启时字段为 0 而不是缺省。

## 4. P1：从真实录制直出 CI 用例与诊断力

### 4.1 录制上下文自动落盘与顺序动作校验编译

- 录制结束时自动落盘 `context.json`（启动参数、环境标志、`start_wall_time`、Profile 运行时快照与历史聚合/App 调用记录）。
- 新增 tape 自动编译模式：基于 `events.jsonl` 的 `capture` 与动作事件自动生成「顺序状态链 + 动作校验边」（合并连续无变化的轮询帧），回放时直连当前工作树最新 SUT 资产，无需手写侧车 JSON 即可跑通回归。

### 4.2 失败 Diff 标注图

- `ReplayActionMismatch` 失败时输出当前状态原图 + 期望落点 `box`/容差 + 本次实际请求坐标 + 顶部信息条（用例名、状态 ID、WF 文件与行号、偏差数值）。

### 4.3 两档 OCR 缓存（本地加速档）

- `--ocr-cache <dir>`：按 `(模型文件 hash, ocr_cleaner 版本, 布局 hash, image_sha256, crop_rect)` 命中，任一变动自动失效；命中项在结果标 `cached`。
- **门禁**：发版/CI 全量回归一律 `--no-ocr-cache`（真推理）。

### 4.4 宽容匹配档与 `mismatch_policy: stay`

- fixture 可显式开启 `tolerance`（比例容差）或 `match_direction_only`（固定方向滚屏），默认仍走严格 `box`，报告保留原始偏差数值。
- `mismatch_policy: stay` 允许测试点空后自愈路径，但强制配重试上限与步数上限并计入 `tolerated_mismatch`。

## 5. P2：远期扩展

| 项 | 前置条件 | 说明 |
|---|---|---|
| Profile 终态记账断言（`profile_expected`） | `ReplayProfilePort` 落地 | 在任务结束后校验隔离副本中指定 key 的最终值 |
| 图片内容寻址去重 | 真实样本量证明收益 | 只共享 PNG 字节，不合并事件与 `frame_seq` |
| 真实游戏 fixture 存储与脱敏策略 | 首批真实任务跑通后确定 | 避免大体积原图或敏感昵称/UID 直接污染公开主仓 |

## 6. 验收与不做的事

- 每项 Hook 点与门禁增强在关闭录制/模拟时，现行桌面与 Android 真实执行行为零变化。
- **明确不做**：不锁定旧版 SUT 配置掩盖回归、不把纯盲播顺序帧当作门禁、不把比例容差设为默认、不为了通过测试放宽业务断言。
