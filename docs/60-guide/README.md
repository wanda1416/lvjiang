# 律匠用户指南

> 本层描述如与代码或配置不符，以代码与配置为准。

面向普通用户的操作手册：如何启动程序、连接手机、完成配置、运行自动调律，以及管理装备数据和计算毕业率（原 `docs/60-userguide/`，已迁入本层）。

> 工作流 DSL 语法不在本文范围，见 [DSL 语法文档](../40-reference/02-dsl/README.md)。

## 按任务导航

| 我想…… | 去这里 |
|--------|--------|
| 装好程序、连接手机、第一次运行 | [快速开始](04-desktop/01-quick-start.md) |
| 认识主界面、管理用户与 Profile | [主界面与用户管理](04-desktop/02-main-interface.md) |
| 调基础设置、输入与等待参数 | [通用配置](04-desktop/03.01-base-config.md) |
| 编辑场景、排查词条解析失败 | [场景管理](04-desktop/03.02-scene-management.md) |
| 管理参考图与图库分组 | [图库管理](04-desktop/03.03-gallery-management.md) |
| 配置并运行批量任务 | [批量任务](04-desktop/03.04-batch-tasks.md) |
| 排查图像识别与模板匹配问题 | [图像识别排查](04-desktop/03.05-visual-recognition-troubleshooting.md) |
| 管理大世界地图 | [大世界地图管理](04-desktop/03.06-world-map-management.md) |
| 配置并运行自动调律 | [调律配置总览](03-automation/04.01-tuning-config-overview.md)（配置详见 [4.2](03-automation/04.02-default-config.md)～[4.5](03-automation/04.05-game-config.md)，运行见 [4.6](03-automation/04.06-running-tuning.md)、[4.7](03-automation/04.07-agent-tuning.md)） |
| 管理装备数据、算毕业率、算出装 | [装备数据总览](03-automation/05.01-equipment-data-overview.md)（详见 [5.2](03-automation/05.02-equipment-data-acquisition.md)～[5.8](03-automation/05.08-equipment-external-sites.md)） |
| 跑日常任务与工作流脚本 | [工作流与日常任务](03-automation/06-workflows.md)、[系统脚本清单](03-automation/06.07-system-scripts.md) |
| 在手机上使用律匠 | [移动设备（安卓）](02-android/07-mobile-device.md) |
| 自己写脚本 | [脚本工作台与作者须知](04-desktop/08-script-authoring.md)、[DSL 语法](../40-reference/02-dsl/README.md) |
| 遇到问题、提交反馈 | [常见问题与反馈](04-desktop/09-faq-and-feedback.md) |
| 不开界面用命令行跑任务 | [命令行执行脚本](04-desktop/10-command-line.md) |
| 了解云端同步加密、改密风险与备战分享 | [云端同步、加密与备战分享](01-accounts/02-cloud-sync-and-privacy.md) |
| 搞懂在线配置、激活内容与在线授权 | [在线配置、激活内容与在线授权](01-accounts/01-online-config-and-activation.md) |
| 看随包预置图库清单 | [预置图库内容](03-automation/01-preset-gallery.md) |
| 恢复配置迁移失败的环境 | [配置迁移恢复指南](05-recovery/01-config-migration.md) |

## 全部章节

### 桌面端基础（desktop/）

| 章节 | 内容 |
|------|------|
| [1. 快速开始](04-desktop/01-quick-start.md) | 环境要求、安装启动、连接设备、选择连接方案（手游 / 端游 / 手游投屏）、布局适配、第一次运行完整走查、遇到问题怎么自查与反馈 |
| [2. 主界面与用户管理](04-desktop/02-main-interface.md) | 主窗口布局、顶部菜单与热键、任务诊断、用户管理 (F2)、Profile 类型内分组、布局切换、连接方案 |
| [3.1 通用配置](04-desktop/03.01-base-config.md) | 基础设置、Android 连接设置（恢复次数与画面流故障）、输入参数、等待参数 |
| [3.2 场景管理](04-desktop/03.02-scene-management.md) | 场景编辑器 (F3)、视图与多截图、子场景裁剪及模板、跨场景引用、**装备词条解析失败的自助排查**、布局继承机制 |
| [3.3 图库管理](04-desktop/03.03-gallery-management.md) | 图库管理 (F4)、参考图与分组、输入/输出字段、端游/手游空间、图像识别工具 |
| [3.4 批量任务](04-desktop/03.04-batch-tasks.md) | 批量 Tab、可见用户与调度单元、工作流槽位、执行流程与进度 |
| [3.5 图像识别与模板匹配排查](04-desktop/03.05-visual-recognition-troubleshooting.md) | 现场、模板、布局与实际任务结果的核对步骤 |
| [3.6 大世界地图管理](04-desktop/03.06-world-map-management.md) | 大地图与地域目录、探查图片预览、拼接底图与覆盖范围 |
| [8. 脚本工作台与脚本作者须知](04-desktop/08-script-authoring.md) | 脚本工作台操作、指令选择、画布取点取色、单步调试，以及脚本文件与运行性质的约定（面向自己写脚本的用户） |
| [9. 常见问题与反馈](04-desktop/09-faq-and-feedback.md) | 连接/识别/调律/批量/装备/工作流问题、常见误操作、术语速查；反馈受理范围、必填信息、诊断包、日志与隐私脱敏要求 |
| [命令行执行脚本](04-desktop/10-command-line.md) | 不开界面跑任务：list / schema / run、参数、退出码与 JSON 输出 |

### 调律配置与运行（automation/）

| 章节 | 内容 |
|------|------|
| [4.1 调律配置 — 页面结构](03-automation/04.01-tuning-config-overview.md) | F6 对话框布局、规则内部结构、规则管理、装备调律验证 |
| [4.2 默认配置含义](03-automation/04.02-default-config.md) | 系统默认规则组的扫描、材料与调律处理，以及预置流派规则 |
| [4.3 三种处理配置项详解](03-automation/04.03-behavior-config.md) | 四种判定语义，以及扫描处理、材料处理、调律处理的配置项 |
| [4.4 流派规则详解](03-automation/04.04-school-rules.md) | 通用会意、会心小外、会心大外、治疗纯奶、治疗火拳 |
| [4.5 游戏配置](03-automation/04.05-game-config.md) | F5 游戏配置：词组配置、装备配置、武学配置、流派配置、玩法配置、等级配置、赛季配置、字体设置 |
| [4.6 运行自动调律](03-automation/04.06-running-tuning.md) | 调律 Tab 三页、启动与停止、运行中行为、调律说明文档解读 |
| [4.7 外部 Agent 智能调律](03-automation/04.07-agent-tuning.md) | WorkBuddy 接入、扫描与培养分析、新配置及一键启动 |
| [5.1 装备数据总览](03-automation/05.01-equipment-data-overview.md) | 备战方案工作区、真实/模拟装备、公共装备池、八个槽位和数据关系 |
| [5.2 装备数据如何产生](03-automation/05.02-equipment-data-acquisition.md) | 已穿戴/背包装备扫描、OCR 解析、指纹去重、用户存储和扫描核对 |
| [5.3 装备管理与编辑](03-automation/05.03-equipment-management.md) | 筛选、穿戴、卸下、模拟装备、复制校正、删除和导出 |
| [5.4 角色基础属性与真实毕业率](03-automation/05.04-base-attributes-and-graduation.md) | 面板属性反推、基础属性编辑、战斗属性聚合、DPS 与真实毕业率、培养建议分析 |
| [5.5 使用流派规则过滤装备](03-automation/05.05-school-rule-filtering.md) | 区分流派规则与毕业率方案，按评级预筛无效候选 |
| [5.6 计算最优毕业率组合](03-automation/05.06-optimal-equipment-combination.md) | 候选构造、假设选项、智能剪枝、全局 Top 10 搜索结果与应用、技能轴查看 |
| [5.7 出装搭配与模拟计算器](03-automation/05.07-build-calculator.md) | 总词条合法分配、角色属性实时推演、玩法出装读写与三级要求 |
| [5.8 外部装备网站（leoq7 / 兵鉴）](03-automation/05.08-equipment-external-sites.md) | 两个网站的分工、导出格式选择、导入步骤、主属性表版本与词条识别注意事项 |
| [6. 工作流与日常任务](03-automation/06-workflows.md) | 日常 Tab 操作、运行控制、专用脚本入口、脚本配置管理、任务历史（写脚本见 [8](04-desktop/08-script-authoring.md)） |
| [6.7 系统脚本与工作流清单](03-automation/06.07-system-scripts.md) | 系统自带脚本的清单与参数、系统脚本与本地副本的覆盖关系 |
| [预置图库内容](03-automation/01-preset-gallery.md) | 随包分发的端游/手游参考图清单：共有规格、逐分组对照、只在一边出现的图、工作流与自动调律实际用到的 label、已知差异 |

### 移动设备（android/）

| 章节 | 内容 |
|------|------|
| [7. 移动设备（安卓）](02-android/07-mobile-device.md) | 手机端 app 安装、设备扫描、设备体检（版本/协议/权限/手势上限/标定）、并发手势实测与往返延迟 |

### 在线配置与账号同步（accounts/）

| 章节 | 内容 |
|------|------|
| [在线配置、激活内容与在线授权](01-accounts/01-online-config-and-activation.md) | 在线配置的获取与生效、功能激活与离线恢复、本地激活与在线授权的区别、关闭撤销与人工恢复、升级与版本口径 |
| [云端同步、端到端加密与备战分享](01-accounts/02-cloud-sync-and-privacy.md) | 加密与仍明文数据对照、改密与重置密码的不可逆说明、备战方案历史快照分享与 1~90 天有效期 |

## 相关文档

| 文档 | 内容 |
|------|------|
| [README](../../README.md)（仅源码检出） | 项目简介、安装、技术架构 |
| [隐私说明](../../PRIVACY.md)（仅源码检出） | 联网行为、匿名调律数据收集发出什么/不发出什么、如何关闭 |
| [自动调律需求](../30-design/02-decisions/06-tuning/01-auto-tuning.md) | 自动调律需求与行为规则细节 |
| [装备与调律机制](../10-domain/01-yysls/01-equipment-system.md) | 游戏客观机制：调律、转律、承音 |
| [调律评价规则](../10-domain/01-yysls/10-tuning-rules/README.md) | 律匠的装备分级与流派判定规格 |
| [DSL 语法](../40-reference/02-dsl/README.md) | 工作流 DSL 语法规范 |
| [主窗口状态流](../30-design/01-architecture/04-overview/01-main-window-state-flow.md) | 定位/连接状态机 |

---

**遇到问题或有建议？欢迎加群反馈：**

进群前请至少看完 [1. 快速开始](04-desktop/01-quick-start.md)；没看完快速开始就来提问的，一律不回复。

![微信交流群](https://wanda1416.github.io/lvjiang/feedback-qrcode.jpg)
