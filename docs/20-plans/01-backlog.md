# TODO

> 状态：持续维护。全局唯一待办来源，各条目状态以正文为准。
>
> 已完成或废弃条目定期清出；2026-10-06 之前的历史段见
> [backlog-history-2026-10-06.md](../80-history/01-meta-archive/03-backlog-history-2026-10-06.md)。
> 当前版本与发布状态见 [发布说明索引](../50-releases/README.md)，不在此维护版本快照；
> 协作授权与验证门禁见根目录 `AGENTS.md`。

## 独立计划（维持规划态）

以下大项各有独立计划文档，不在本文件重复展开细节：

| 主题 | 现状摘要 | 计划文档 |
|------|----------|----------|
| 局内地图目标闭环导航与大世界运行时 | `general_move`、地图管理与小地图朝向诊断已落地；缺 locomotion 原语、大地图缩放/POI 定位、地域选择与界碑传送运行时及导航状态机 | [02-in-match-navigation.md](02-in-match-navigation.md)、[地图未实现清单](../30-design/01-architecture/06-runtime/02-maps.md#尚未实现) |
| AI 异常导航恢复与安全续跑 | 提案阶段，尚未实施；其中批量业务顶层失败协议未接入 `return_failure_message()` 属于独立前置缺陷 | [03-ai-exception-recovery.md](03-ai-exception-recovery.md) |

## P1 高优先级（代码可推进）

### 1. OCR 三态语义分层

`_to_equipment`（`src/lvjiang/apps/yysls/workflows/builtins/equipment.py`）的两条失败路径（输入为空、解析异常）目前均返回 `{}`，导致「OCR 失败但有装备」与「空槽位」无法区分，背包扫描会把 OCR 异常静默当成背包到底而提前终止。

- 拆为三态语义：
  - **可解析**：字段提取成功，正常处理
  - **不可解析但存在数据**：有内容但无法提取语义，记录 error、跳过当前件并继续下一件
  - **空槽位**：完全无内容，正常终止扫描
- 将判空信号从解析结果前移至 scan 层，同步调整 `scan_equipped.wf`、`scan_unequipped.wf`、`subcall/loadout/equipment_scan.wf` 与 `src/lvjiang/apps/yysls_tuning/workflows/implementations/auto_tuning.py` 的门控逻辑。

## P2 功能与工程待办

### 1. 统计报表面板

`config/session/tuning_history.db` 结构化历史、实时总览与历史详情均已齐备，缺跨任务聚合视图（处理装备数、评级分布、材料消耗、狗粮投入）。当前 `src/lvjiang/apps/yysls_tuning/ui/` 下尚无跨任务汇总面板。

### 2. 转律 / 装上执行

已有转律建议、模拟转律与评级潜力计算，但尚未接入游戏内自动点击转律与毕业装备自动穿戴。实施前需先核对当前赛季的转律资格与装备保护规则。

### 3. 货币追踪补完

`scan_wallet.wf` 已完成识别与写入 Profile；缺 `CurrencySnapshot` 历史留存（JSONL）、90 天过期清理与趋势折线图。

### 4. 心力 / 体力跨账号恢复预测报表

基础读取、周期推算、`alert_above` 预警与律准石库存记账（`src/lvjiang/apps/yysls_tuning/workflows/implementations/tuning/stone_stock.py`）均已落地；如需跨账号恢复预测报表与集中超限提醒面板，后续单独明确界面与验收。

### 5. Agent MCP 验收与脚本读写工具面

调律 MCP 与文档访问主链路已实现（架构见 [07-agent-mcp.md](../30-design/01-architecture/05-platform/07-agent-mcp.md)），待 Windows 安装与 WorkBuddy / 真实游戏实机验收。

脚本读写 MCP 工具面尚未开放（现行本机脚本编写契约见 [01-script-authoring.md](../70-agent/20-local-authoring/01-script-authoring.md)），后续按以下边界推进：

- 命名草案：`list_scripts`、`get_script`、`validate_script`、`list_scenes`、`get_layout`、`list_reference_groups`、`list_templates`、`get_dsl_catalog`、`write_script`
- 写入仅限 `config/local/workflows/`（覆盖同名预置前须提示不再接收系统更新），写盘后强制执行 `validate_only` 并在失败时撤回，不代跑脚本、不改识别资产。

### 6. 场景 Panel `regions` 型语法

当前所有 Panel 均为 `type: grid`；文档规划的 `type: regions`（多个已定义 Region 聚合成 Panel 并通过 `[name]` 寻址）尚未在布局 schema、场景加载器、DSL 寻址与场景编辑器中实现（见 [场景布局定义](../30-design/01-architecture/07-scene/01-scene-layout-definition.md) 与 [DSL 概念](../40-reference/02-dsl/02-concepts.md)）。

### 7. 「武学天赋」并入武学配置

武学名册已以 `game_config.yaml` 的 `martial_arts` 为准（见 [基础属性模型](../30-design/01-architecture/03-models/06-base-attr-model.md)）。后续将「武学天赋」页并入武学配置，属性配置页只保留心法与其余来源。

### 8. 脚本工作台二次迭代

文本编辑、可视化调试与配置分层文件树均已满足日常使用，保留三项低优先级打磨：

- 块语句（`loop`/`if`）头节点单步停在块内第一行的文法定位修正
- 参数 schema 扩展（多选、联动下拉；`bool` / `checkgroup` 已实现）
- 变量表超大时调试面板性能优化

### 9. `stats-client` 阶段二 / 三

`ops/stats-client` MVP 已可用，后续按需补齐：交互式筛选联动、报告快照与前后对比、带可信度的结构化「结论卡」。

### 10. 可选远期增量

- **袅袅之音清单**：批量补入账、第二块真实清单板与旧笔记懒迁移，见 [03-linger-checklist.md](../30-design/02-decisions/05-profile/03-linger-checklist.md#5-仍未做)。
- **主代码架构深拆**：`MainWindow` 拆出独立 `AndroidDeviceController` / `RunCoordinator`、`scene_editor` 移除 `bind_package_scope`，以及存量 67 个旧版 UI 模块的 `mypy` `check_untyped_defs` 棘轮收口。
- **macOS 窗口模式与公证**：ADB 模式平台门控与 `.dmg` CI 打包已落地；Quartz 窗口模式（输入后端、窗口枚举、Retina 坐标换算、辅助功能权限引导）与 Gatekeeper 签名/公证按需后置。
- **离线 WF 模拟远期扩展**：基础框架、环境 Hook、P0/P1 门禁与 GUI 控制台均已落地（见 [06-workflow-simulation.md](../30-design/01-architecture/09-workflows/06-workflow-simulation.md)）；`profile_expected` 终态记账断言、图片内容寻址去重（待样本量证明收益）以及真实游戏 fixture 存储与脱敏策略按需后置。

## 外部硬件真机验证（依赖真机 / 作者操作）

以下事项代码侧已基本就位，受限于真机环境，由作者按需实测收口：

- [ ] **设备端手势与坐标核对**：真机验证 `drag … hold` 持续推摇杆、`press "ESC"` 映射到 BACK、不同挖孔/裁边机型的截图与触控坐标一致性（背景见 [android-platform-progress.md](../80-history/01-meta-archive/01-android-platform-progress.md)）。
- [ ] **屏幕标定参照图与跨机验证**：提交正式参照图 `config/system/layouts/android/_reference.png`，并在第二台不同宽高比真机跑通「屏幕标定 → 运行 `.wf`」。
- [ ] **安卓端核心业务流全量回归**：透明配置页存活、只调勾选部位、装备扫描、悬浮窗长时间稳定性，以及江湖号令 / 买心法 / 买不肝 / 百业货运 / 炸鱼 / 签到等全流程真机验收。
- [ ] **macOS ADB 模式真机验收**：在 macOS 实机验证 scrcpy 连接手机、流截图性能、OCR 链路与一条完整调律工作流。
