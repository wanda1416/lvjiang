# 插件中心（Plugins）

> 本层描述如与代码或配置不符，以 `src/lvjiang/runtime/plugins/` 代码实现为准。

律匠采用 **「通用视觉 RPA 引擎 + 插件」** 架构。宿主不内置具体游戏或垂直工具逻辑，所有业务能力均通过插件根目录的 `plugin.toml` 静态声明并按三阶段挂载到 `PluginHost`。

## 版本基线说明

- **最低宿主基线：`0.16.2`**（`plugin_api = 2`）。不考虑 `0.16.0` 及以前旧机制（`0.16.0` 未完善、`0.16.1` 为临时过渡版），所有新老插件的通用挂载点统一以 **`0.16.2`** 为基准。
- **当前开发预览版：`0.16.3`**。新增资产变更事件管线（`asset_mutation`）、配置层直写（`config_raw_write`）、「工具」菜单稳定标识（`tools_menu`）、动态菜单快捷键登记（`menu_shortcuts`）与可插拔执行历史后端（`execution_history`）五项能力。
- **能力门禁原则**：凡使用 `0.16.3` 新增挂载点的插件，**必须**在 `plugin.toml` 中同时声明 `min_host_version = "0.16.3"` 与 `[required_capabilities]`，确保低版本宿主与插件中心索引在加载/安装前即精准拦截。

## 宿主能力与最低版本速查（`[required_capabilities]`）

真相源：`src/lvjiang/runtime/plugins/contracts.py`（`HOST_CAPABILITY_SPECS`）。插件可在 `plugin.toml` 中通过 `[required_capabilities]` 声明强依赖，或在运行期调用 `ctx.supports(cap, min_version=1)` / `ui.supports(cap, min_version=1)` 动态探测。

| 能力名（capability） | 能力版本 | 最低宿主版本 | 对应挂载点 / 宿主 API | 典型用途 |
|---|---:|---|---|---|
| `window_branding` | `1` | **`0.16.2`** | `[ui.branding]` / `ui.set_branding(...)` | 声明主窗口标题、短名与仲裁优先级 |
| `tab_id` | `1` | **`0.16.2`** | `[[ui.left_tabs]]` / `[[ui.right_tabs]]` 的 `id` | 为插件页签提供语言无关的稳定标识 |
| `tab_order` | `1` | **`0.16.2`** | `[[ui.left_tabs]]` / `[[ui.right_tabs]]` 的 `order` | 控制多插件页签在左右栏的排序位置 |
| `control_action_meta` | `1` | **`0.16.2`** | `[[core.control_actions]]`（`summary`、`headless_supported`） | 注册本地控制面动作与无头模式元数据 |
| `window_lifecycle` | `1` | **`0.16.2`** | `[ui.lifecycle]`（`on_window_ready` / `on_window_closing` / `on_window_cleanup`） | 挂载主窗口就绪、关闭拦截与资源清理 |
| `plugin_state` | `1` | **`0.16.2`** | `ctx.data_dir` / `plugin_data_dir()` / `plugin_config_path()` / `plugin_cache_dir()` | 读写 `config/session/<plugin_id>/` 插件私有运行态数据 |
| `config_policy_registrar` | `1` | **`0.16.2`** | `[config_policy]` / `entrypoints.config_policy` | 声明受保护列表、登记表增量合并、版本化文件/目录 |
| `asset_mutation` | `1` | **`0.16.3`** | `[core].asset_mutation_listeners` / `ctx.mutations.on_change(...)` | 订阅配置与脚本双管线写入/删除/还原后的 `AssetMutationEvent` |
| `config_raw_write` | `1` | **`0.16.3`** | `ConfigResolver.resolve_layer_path()` / `write_raw_layer()` | 按层定位并安全直写 `system` / `local` 原始文件（供历史恢复等使用） |
| `tools_menu` | `1` | **`0.16.3`** | `menubar` 上 `menuAction().data() == "tools"` 的宿主「工具」菜单 | 向宿主「工具」菜单追加跨语言稳定的工具入口 |
| `menu_shortcuts` | `1` | **`0.16.3`** | `host.register_menu_action(...)` / `ui.menu_shortcuts.register_menu_item(...)` | 向宿主「设置 → 快捷键」登记插件菜单项默认键位与冲突校验 |
| `execution_history` | `1` | **`0.16.3`** | `core.history.daily.register_task_history_backend(...)` / `host.register_task_history_opener(...)` | 挂载单任务/批量执行历史 SQLite 仓储、耗时估算后端与跨插件历史窗口打开器 |

## 全部挂载点总览（按装配阶段）

插件装配严格按 **阶段 A（配置策略）→ 阶段 B（核心能力，零 Qt）→ 阶段 C（桌面 UI）** 执行，所有声明以 `plugin.toml` 为唯一真相。

| 阶段 | `plugin.toml` 挂载点 | 代码逃生舱 / 运行期 API | 最低宿主版本 | 说明 |
|---|---|---|---|---|
| 顶层元数据 | `id`, `name`, `version`, `plugin_api`, `min_host_version`, `max_host_version_exclusive`, `tier`, `abi`, `environments`, `requires`, `after`, `i18n_dir`, `[required_capabilities]` | — | `0.16.2`（`required_capabilities` 校验于 `0.16.3` 生效） | 导入业务代码前由 `plan_plugins()` 静态解析与拓扑排序 |
| 阶段 A：配置策略 | `[config_policy]`：`versioned_files`, `[[config_policy.versioned_dirs]]`, `[[config_policy.protected_lists]]`, `[[config_policy.registry_lists]]` | `entrypoints.config_policy` (`ConfigPolicyRegistrar`) | `0.16.2` | 在在线配置恢复与场景加载前装配；支持无副作用轻量加载 |
| 阶段 B：核心能力 | `[core.workflows]`, `[core].builtin_modules`, `[core].recognizers` | `ctx.workflows` / `ctx.builtins` / `ctx.recognizers` | `0.16.2` | 注册工作流实现、DSL `@builtin_func` 与识别器 |
| 阶段 B：核心能力 | `[core].profile_period_modules`, `[[core.profile_periods]]`, `[core].telemetry_modules`, `[core].telemetry_schemas`, `[[core.telemetry_disclosures]]` | `ctx.profile_periods` / `ctx.telemetry` | `0.16.2` | 扩展 Profile 周期与匿名统计 schema/同意框披露 |
| 阶段 B：核心能力 | `[core].sync_document_modules`, `[[core.sync_user_documents]]`, `[[core.sync_session_documents]]`, `[core.offline]`, `[core.history]` | `ctx.sync` / `ctx.offline` / `ctx.history` | `0.16.2` | 声明云同步文档、离线包会话/SQLite 与历史回传通道 |
| 阶段 B：核心能力 | `[[core.control_actions]]`, `[core.lifecycle]` (`on_startup` / `on_config_reload` / `on_shutdown`) | `ctx.control_actions` / `ctx.lifecycle` | `0.16.2` | 本地控制面动作与核心生命周期回调 |
| 阶段 B：核心能力 | `[core].asset_mutation_listeners` | `ctx.mutations.on_change(...)` | **`0.16.3`** | 监听配置管线（`config`）与脚本管线（`script`）的原子变更事件 |
| 阶段 C：桌面 UI | `[ui.branding]`, `[[ui.left_tabs]]`, `[[ui.right_tabs]]`, `[ui].menu_builders`, `[ui].theme_stylesheets`, `[ui.lifecycle]` (`on_window_ready` / `on_window_closing` / `on_window_cleanup`) | `entrypoints.ui` (`PluginUIContext`) | `0.16.2`（挂入「工具」菜单需 **`0.16.3`**） | 仅桌面端延迟导入，无界面模式不触发 PyQt6 |

## 文档导航

| 文档 | 内容 | 面向 |
|---|---|---|
| [01-development-guide.md](01-development-guide.md) | 架构概览、目录结构、快速开发新插件、宿主 API、运行时数据目录与测试门禁 | 插件开发者 / AI |
| [02-manifest-and-hooks.md](02-manifest-and-hooks.md) | **契约 A**：完整装配顺序、`plugin.toml` 字段与版本门禁、能力探测、双管线变更钩子与失败边界 | 插件开发者 / 宿主维护者 / AI |
| [03-distribution-and-git.md](03-distribution-and-git.md) | 外置插件打包（`.zip` / `.bin`）、公开/会员分层、第三方 Git 插件源、离线包与云同步声明面 | 发布维护者 / 高级用户 |
