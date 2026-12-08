# 功能规划与部分实现边界（plans）

> 本层描述如与代码或配置不符，以代码与配置为准。

本目录只收**还没开始写代码**的纯计划：调研、提案、方案对比、活跃重构路线图与全局待办。开始落地后把文档
`git mv` 进 [design/](../30-design/01-architecture/README.md) 继续演进，定型后再沉淀契约到
[reference/](../40-reference/README.md)。收录边界见[文档规范](../00-meta/01-doc-standard.md)。

一篇计划一个文件，不再按领域分子目录；领域只在「领域」列里标注，避免同一篇文档在多层
索引里被重复登记。某篇的进度看它正文首行，不在索引里重复；已实现的方案见
[设计决策索引](../30-design/02-decisions/README.md)。

| 文档 | 领域 | 内容 |
|------|------|------|
| [01-backlog.md](01-backlog.md) | 全局待办 | 唯一待办来源：仍然有效的功能待办与 P1/P2 详情 |
| [02-in-match-navigation.md](02-in-match-navigation.md) | 平台 | 局内地图目标闭环导航与撤离、大世界地域选择与界碑传送运行时 |
| [03-ai-exception-recovery.md](03-ai-exception-recovery.md) | 平台 | AI 异常导航恢复：有限动作、检查点续跑与独立验收 |
| [04-wf-simulation-hardening.md](04-wf-simulation-hardening.md) | 平台 | 离线 WF 模拟的回归门禁增强：无人值守弹窗门禁、状态覆盖断言、失败 Diff、OCR 缓存 |
| [05-desktop-ui-polish.md](05-desktop-ui-polish.md) | 平台 | 桌面端高密度 UI 收口：真机巡检、文字减压、高 DPI 弹性与横幅/弹窗收敛 |
| [06-macos-support.md](06-macos-support.md) | 平台 | macOS 平台支持计划与进度：Phase 1 真机验证、Phase 2 窗口模式、Gatekeeper 公证 |
| [07-coupling-and-static-typing.md](07-coupling-and-static-typing.md) | 架构 | 主代码解耦与静态扫描恢复：mypy 门禁棘轮、Mixin 拆解与循环依赖清理 |
| [08-flow-schedule-workbench.md](08-flow-schedule-workbench.md) | 平台 | PC 端 Flow 调度任务工作台：条件门控、优先级队列与 GUI/CLI 同源调度 |
| [08.1-execution-convergence-and-gate.md](08.1-execution-convergence-and-gate.md) | 架构 | 执行入口收口与统一并发拦截层：SingleTaskExecutor 底层原语收口、失败判定与终态修复、ExecutionGate 覆盖生产与脚本/场景调试入口 |
