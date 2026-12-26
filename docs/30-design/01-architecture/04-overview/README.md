# 架构总览

> 本层描述如与代码或配置不符，以代码与配置为准。

主窗口状态流、插件系统边界、毕业率公式模型与配置分层——从这里开始读架构文档。

## 文档索引

| 文件 | 内容 |
|------|------|
| [01-main-window-state-flow.md](01-main-window-state-flow.md) | 主窗口状态机：扫描、定位、执行流程 |
| [90-plugins/](../../../90-plugins/01-development-guide.md)（仅源码检出） | 插件系统架构与开发指南（已迁至顶层 `docs/90-plugins/`）：挂载点速查、`plugin.toml` 声明与版本门禁 |
| [03-graduation-formula-model.md](03-graduation-formula-model.md) | 毕业率公式模型（导航至 36-graduation） |
| [04-config-layering.md](../../../40-reference/01-config/02-config-layering.md) | 配置分层：system/local 读取、session 运行数据、合并与写权限 |
| [05-content-cache.md](../../../40-reference/01-config/03-content-cache.md) | 配置修订缓存、运行快照、保存冲突与基底状态路径 |
| [06-session-data-map.md](../../../40-reference/01-config/04-session-data-map.md) | `config/session` 全量数据划分、读写咽喉模块、锁与存续判断 |
