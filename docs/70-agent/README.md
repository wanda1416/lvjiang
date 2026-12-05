# 律匠 Agent 使用入口

> 本目录只放**给 AI Agent 执行任务时直接阅读的操作契约**；内部架构设计见
> [架构与设计](../30-design/01-architecture/README.md)，终端用户界面步骤见
> [操作指南](../60-guide/README.md)。

## 一、按你手里的能力选入口（只读对应域）

| 你的能力面 | 典型任务 | 必读顺序 | 边界 |
|---|---|---|---|
| **仅 MCP 工具**（WorkBuddy / QoderWork 等外部接入） | 查用户与装备、分析培养与组合、生成调律配置、启动调律 | 1. [上下文、权限与首轮调用](10-mcp-tuning/01-context-and-rules.md)<br>2. [方案与装备培养分析](10-mcp-tuning/02-analysis.md)<br>3. [生成独立调律配置与启动](10-mcp-tuning/03-generation.md) | 需 Lv1 激活；无脚本读写、无 Profile 工具、无 Shell/任意文件访问 |
| **本机文件 + CLI**（编码/脚本协作 Agent） | 编写与校验 `.wf` 脚本、操作 Profile 数据 | 1. [编写与校验 `.wf` 脚本](20-local-authoring/01-script-authoring.md)<br>2. [Profile 读写操作](20-local-authoring/03-profile-operations.md) | 只写 `config/local/workflows/`；不执行脚本、不自造识别资产 |
| **本机 + 真机 ADB**（实机勘查协作 Agent） | 限时活动/玩法脚本从实机勘查到可批量 | 先读 [编写与校验 `.wf` 脚本](20-local-authoring/01-script-authoring.md)，再读 [活动任务：从实机勘查到可批量](20-local-authoring/02-activity-playbook.md) | 允许按用户要求实机勘查与试跑；仍只改用户点名范围 |

## 二、跨层资料怎么查

MCP 文档工具按逻辑分类暴露公开层（分类键与磁盘目录解耦）：先调 `list_docs(category)`
或 `search_docs(query, category)`，省略 `category` 可跨层搜索。

| 需要什么 | MCP 逻辑分类 | 磁盘目录 |
|---|---|---|
| 游戏机制、流派与调律评价 | `10-game` | [10-domain/01-yysls/](../10-domain/01-yysls/README.md)（仅源码检出） |
| 软件架构与 `.wf` DSL 语法 | `30-architecture` | [30-design/01-architecture/](../30-design/01-architecture/README.md)、[40-reference/02-dsl/](../40-reference/02-dsl/README.md) |
| 教用户在界面点击与设置 | `60-userguide` | [60-guide/](../60-guide/README.md) |
| Agent 操作契约 | `70-agent` | 本目录 |

实时业务数据与有效规则通过 `get_game_config`、`get_tuning_config` 核对；文档描述的软件能力与
当前 MCP 工具可调用范围分别判断。
