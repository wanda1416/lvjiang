# 契约 A：插件装配

本文描述插件从被发现、声明配置、注册扩展点，到内容初始化与 UI/任务消费的完整装配顺序，
以及每个 hook 的声明方、调用方、时机与失败边界。框架通用机制与 yysls 插件专属事实分开表述；
框架层不出现任何插件专名。

## 一、装配总顺序

进程启动序列（`src/lvjiang/__main__.py` 的 `_bootstrap`）：

1. 实例锁、日志、状态存储初始化；`init_i18n()` 先于插件加载，避免插件模块级状态固化。
2. `resolve_app_specs()` 把 `-reg` 参数与 `--all-plugins` 展开成插件名册。
3. 从 `session.json` 读取 `plugins.disabled`（`load_disabled_plugins()`，在 `initialize_state_stores()`
   之后、`plan_plugins()` 之前加载）。`plan_plugins()` 会优先拦截命中停用列表的插件（对
   `--all-plugins` 与显式 `-reg` 均生效，直接跳过且不执行其代码），并对其强依赖的下游插件
   执行级联停用（记为 `PluginSkipped`，不记为错误）。
4. `plan_plugins()` 在导入业务代码前读取 `plugin.toml`。没有清单的插件直接拒绝。
   随后执行 `plugin_api` / `min_host_version` / `max_host_version_exclusive` 兼容性校验、
   `environments` 过滤以及按 `requires` / `after` 的拓扑排序。显式 `-reg` 的插件在这一步失败会
   中止启动；`--all-plugins` 自动发现到的单个插件不兼容或缺失依赖时记录 `PluginFailure` 并跳过。
5. `preload_plugin_i18n()` 在导入任何插件业务代码前按清单 `i18n_dir` 加载词表；
   未声明则回退 `config/i18n/apps/<app>`。随后 `load_config_policies()` 写入清单
   `[config_policy]`，并在声明了 `entrypoints.config_policy` 时再调用该函数。
6. `prepare_startup_configuration()` 回滚未完成事务、安装在线配置（须发生在核心能力装配与
   场景注册表之前）。
7. `load_core_plugins()` 按拓扑序把清单 `[core]` 写入贡献缓冲，再调用可选的
   `entrypoints.core(PluginContext)`（无 Qt 依赖），然后原子提交至 `PluginHost`。
8. 桌面端创建 `QApplication` 并重装 i18n 后，`load_ui_plugins()` 把清单 `[ui]` 写入缓冲，
   再调用可选的 `entrypoints.ui(PluginUIContext)`，注入窗口品牌、页签、菜单与主题；
   随后构造 `MainWindow`（`src/lvjiang/ui/main/window.py`），由 `compose_window_title`
   合成标题并触发 `window_ready` 生命周期回调。

即：**发现（第 2 步）→ 清单与依赖（第 4 步）→ 词表与配置声明（第 5 步）→ 核心注册（第 7 步）→ UI（第 8 步）**。

## 二、插件发现（框架）

插件代码位于命名空间包 `lvjiang.apps`（`src/lvjiang/runtime/plugins/__init__.py`，
`src/lvjiang/apps/__init__.py`），宿主只按 `lvjiang.apps.<name>` 这一约定导入，
不认识任何具体插件。发现分三级：

- **内置插件**：`src/lvjiang/apps/<name>/` 子包，由 `pkgutil.iter_modules` 列举得到
  （frozen 环境靠 PyInstaller 的 pkgutil 运行时钩子列举 PYZ 归档），名册与安装目录无关。
- **外置默认目录**：`<PROJECT_ROOT>/plugins/<name>/`，以及同名 zip、受管存储 `installed/`
  中由 `state.json` 激活的版本（来自插件中心或第三方 Git 仓库；Git 缓存目录 `git_repos/`
  不参与直接扫描）。`plan_plugins()` 只读其中的 `plugin.toml`；没有清单就拒绝加载。
  同一 ID 存在多个来源时，`discover_manifest()` 优先读取 `session.json` 的
  `plugins.preferred_sources`（未设置时按默认优先级回退），`_ensure_mounted()` 按命中清单的
  `source` 挂载对应目录。
- **外置任意目录**：`-reg <name>@<path>` 显式声明，目录名不必等于插件名，由
  `_mount_app` 构造包规格注入 `sys.modules`，失败时撤销挂载避免留下半个包。

插件名必须是合法 ASCII 标识符；非法目录名只记 warning 跳过，不影响其它插件与启动。
`resolve_app_specs` 中显式 `-reg` 保持出现顺序、同名去重，`--all-plugins` 追加扫描结果
（内置在前）。

## 三、配置声明与消费（框架）

### 声明方式

配置策略写在清单 `[config_policy]`：`protected_lists`、`registry_lists`、
`versioned_files`、`versioned_dirs`。需要引用 Python 常量时，另挂
`entrypoints.config_policy = ".config.merge_policy:register"`，宿主把
`ConfigPolicyRegistrar` 传给这个函数。导入模块本身不会登记。

`core.config.resolver` 是 system/local 两层配置的唯一读写入口（`src/lvjiang/core/config/resolver.py`）。
core 本身不认识任何插件领域词汇；哪些路径是登记表（`register_registry_list_paths`，
local 只存 `__added__` / `__removed__` / `__order__` 增量）、哪些列表受保护
（`register_protected_list_paths`，系统条目不可删除）、哪些路径参与在线下发与
`content_version` 递增（`register_versioned_file` / `register_versioned_dir`），
全部由插件策略模块声明，不写进 core 常量表。

### 消费方式

- `load_merged` / `save_merged` 在合并与写回时按上述注册表决定合并语义、删除白名单与
  版本递增；`save_merged` 的入参必须是完整文档，diff 语义把缺失键判成用户删除。
- 配置策略有一个独立于完整装配的轻量入口 `load_config_policies(app_specs)`
  （`src/lvjiang/runtime/plugins/__init__.py`）：只加载各插件的配置声明，不注册 Tab、
  工作流、识别器与内置函数，供离线工具（如内容版本检查脚本）与配置层单测使用。
- 离线包（`src/lvjiang/runtime/offline_bundle.py`）按层收集 `system` / `local`：除顶层
  `layouts/`、`references/` 按方案范围过滤外，配置文件不靠插件通配符挑选。插件额外声明的是
  会话文件（`offline_session_files`）和 session 内数据库（`offline_database_files`）；
  历史库走 `history_channels`，不进配置下发。这些声明在装配后从宿主读取，离线工具不再各自
  加载插件。装完外部配置快照后，`runtime/ondevice/offline.py` 调用已注册的配置重载回调。

### 时机

配置声明在核心注册之前由 `load_config_policies` 装配（见第一节第 5 步），
确保后续的在线配置安装、场景注册表初始化与插件注册都面对完整的合并策略。

## 四、注册与宿主容器（框架）：`PluginHost`

插件只有一种声明：根目录的 `plugin.toml`（`schema_version` 为 1 或 2）。身份、兼容范围、
依赖和词表在顶层；贡献写在 `[core]`、`[ui]`、`[config_policy]`。符号用
`.module:attr`，相对 `lvjiang.apps.<id>`，界面符号在真正建页签时才导入。
仍可声明 `[entrypoints]` 的 `config_policy` / `core` / `ui`，宿主在写入清单声明之后再调用，
用来放清单表达不了的 Python 常量。贡献经 `PluginContributionBuffer` 做跨插件冲突校验后
原子提交到 `PluginHost`（`src/lvjiang/runtime/plugins/host.py`）。

`PluginHost` 维护进程内唯一真相：离线同步、历史回传、配置重载、控制面与主窗口通过
`get_plugin_host()` 与 `get_registered_app_ids()` 访问，不再各自去加载插件。

### hook 失败边界一览

| hook / 阶段 | 失败时的行为 | 依据 |
|---|---|---|
| 目录扫描遇到非法名 | warning 跳过该目录 | `runtime/plugins/__init__.py` `_scan_root` |
| 缺少清单、清单不兼容、符号导入失败 | 显式 `-reg` 的插件抛错并中止启动；`--all-plugins` 扫到的插件记 `PluginFailure` 后跳过，已装配的插件保持原状 | `runtime/plugins/loader.py` `_record_or_raise` |
| `requires` 缺失 | 该插件不进入装配计划。显式 `-reg` 时抛 `RuntimeError`；自动发现时记失败并跳过。依赖的是已停用插件时记 `PluginSkipped`，不记故障 | `plan_plugins` |
| `on_startup` 单个回调失败 | 记日志继续其余回调 | `PluginHost._apply_side_effects` |
| 识别器 / 工作流注册失败 | 记日志，不中断注册表登记 | `PluginHost._apply_side_effects` |
| 内置函数 / Profile 周期 / 统计 schema / 同步文档模块导入失败 | 记日志跳过（Profile 周期模块例外：导入失败会 `raise`，因其扩展全局共享的 Profile 周期语义，半注册不可接受） | `PluginHost._apply_side_effects` |
| UI 阶段单个 Tab / 菜单构建器失败 | 记日志跳过该 Tab / 菜单，其余条目与窗口启动不受影响 | `ui/main/window.py` `_add_plugin_tabs`、`ui/main/menu_ops.py` |

设计意图：**自动发现到的单个插件，在发现、声明、注入阶段失败时隔离并留可行动日志**。
显式 `-reg` 的插件失败会中止启动。Profile 周期模块导入失败会从提交处抛出，再按上面的
显式 / 自动发现规则决定是中止还是跳过该插件。

## 五、UI 与任务消费（框架）

- **主窗口**（`src/lvjiang/ui/main/window.py`）：构造时从注册表读 `window_title`；
  左右 Tab 按注册顺序追加（`_add_plugin_tabs`）；插件页面通过宿主公开 API
  （`active_user_name` / `request_stop` / `run_workflow_implementation` 等）与信号交互，
  不触碰主窗口私有属性。
- **菜单**（`src/lvjiang/ui/main/menu_ops.py`）：逐个执行 `menu_builders`，插件菜单插在
  「帮助」之前。
- **主题**（`src/lvjiang/ui/widgets/theme.py`）：拼接 `theme_stylesheet_builders` 返回的 QSS。
- **遥测同意框**（`src/lvjiang/ui/notices/telemetry_consent_dialog.py`、
  `src/lvjiang/ui/settings/dialog.py`）：读取 `telemetry_disclosures` 统一呈现数据用途授权。
- **任务执行**：插件注册的识别器进入 `core.recognizers` 注册表、工作流实现进入
  `core.workflows.implementations`、内置函数经 `@builtin_func` 进入 DSL 内置函数表；
  脚本/任务运行期与通用引擎消费这些注册表，不感知插件来源。
- **外部 Agent 运行接口**：主窗口暴露 `PluginRuntimePort` 适配器
  （`src/lvjiang/runtime/plugins/runtime.py` 协议、`src/lvjiang/ui/main/plugin_runtime.py` 实现），
  向插件页面提供目标选择、任务状态、运行控制与工作流启动的受限通道。
- **插件管理对话框**（`src/lvjiang/ui/plugins_dialog.py`、`src/lvjiang/ui/plugins_git_tab.py`）：
  提供「已安装」「插件中心」「第三方插件」三个页签。「已安装」按 `启用 / 插件 / ID / 来源 / 版本 / 前置依赖 / 状态`
  7 列同时展示同 ID 的全部来源候选，保存时禁止同时勾选相同 ID 并持久化 `plugins.disabled` 与
  `plugins.preferred_sources`；从「插件中心」或「第三方插件」新下载的插件默认未启用且不询问重启，
  需由用户在「已安装」中主动勾选保存。第三方插件经系统 `git` CLI 拉取并静态扫描 `plugin.toml`，
  首次打开须经风险确认（持久化到 `session.json` 的 `plugins.third_party_risk_accepted`），
  未安装 `git` 时不可用。
- **插件私有运行时数据目录约定**（`src/lvjiang/core/paths.py`、`src/lvjiang/runtime/plugins/`）：
  - 宿主统一通过 `plugin_data_dir(plugin_id, config=None, ensure=False)`（以及 `PluginHost.plugin_data_dir`、
    `PluginContext.data_dir` / `PluginUIContext.data_dir`）返回插件私有运行时数据根目录
    `config/session/<plugin_id>/`，与 `config/system/<id>/`、`config/local/<id>/` 保持三层同名对称；
    单文件配置便捷入口为 `plugin_config_path(plugin_id, filename="config.json")`；
    可随时清空重建的缓存统一落在 `plugin_cache_dir(plugin_id, *parts)` → `config/session/_cache/plugins/<plugin_id>/`。
  - 宿主在 `parse_manifest_toml()` 与 `plugin_session_dir()` 中同步拦截宿主保留名
    （`RESERVED_PLUGIN_SESSION_IDS`：`users`、`avatars`、`screenshots`、`feedback`、`core`、`system`、
    `local`、`session`、`plugins`、`logs`、`cache`、`tmp` 及 `_` 开头名称），防止第三方插件与宿主目录撞名。
  - 该约定仅约束**插件独有数据**的落点，不影响插件继续通过公共接口读写 `users/`、`profile`、
    `ConfigResolver` 等宿主共享数据。

## 六、yysls 插件专属事实

以下内容属于插件层，不约束其他插件。

- **声明**：`src/lvjiang/apps/yysls/plugin.toml`（`schema_version = 2`）。`[core]` 登记
  工作流 `auto_tuning`、六个内置函数模块、Profile 周期模块、统计 schema 模块与一条调律过程
  数据用途披露，以及配置重载回调、离线会话文件和调律历史回传通道（`history.channels`，
  数据库是 `tuning_history.db`）。`[ui]` 注入左侧「调律」Tab、右侧「备战方案」「调律管理」
  Tab、菜单与装备品阶主题样式。
- **配置声明**：`entrypoints.config_policy` 指向 `src/lvjiang/apps/yysls/config/merge_policy.py`
  的 `register`（清单表格表达不了那里引用的 Python 常量）。该函数登记
  `yysls/game_config/equipment.yaml` 的 `weapon_types`、seasons 的等级/赛季列表为受保护列表；
  把 `yysls/game_config/*.yaml`、`yysls/tune_config.yaml`、`yysls/gear_sets/`、
  `yysls/tuning_rules/`、`yysls/base_groups/`、`yysls/graduation/` 登记为可在线下发的
  版本化文件/目录。毕业率模型的身份写在文件自身（schema_version + 流派/方案/等级/版本），
  发现层按 schema 过滤，不另设方案名清单。
- **Agent 文档布局**：`src/lvjiang/apps/yysls/core/agent/documents.py` 声明
  `DOCUMENT_DIRECTORIES = ("10-domain", "30-design", "40-reference", "60-guide", "70-agent")`（经 `categories` 映射维持对外逻辑分类键 `10-game` / `30-architecture` / `60-userguide` / `70-agent`）、
  稳定别名表 `AGENT_DOCUMENTS`（如 `entry`、`tool-schema`）与 `AGENT_DOCUMENT_LAYOUT`。
  该声明同时是发行文档收录范围的唯一来源（见 `docs/00-meta/01-doc-standard.md`）。
- **Agent 工具装配**：`src/lvjiang/apps/yysls/core/agent/catalog.py` 的 `tool_catalog`
  把 `AgentService`（`src/lvjiang/apps/yysls/core/agent/service.py`，经
  `ConfigResolver.resolve_read` 读配置、`DocumentDirectoryStore` 管生成结果）的只读/操作
  方法与文档工具 `list_docs` / `read_doc` / `search_docs` 组装成一个目录。
  `src/lvjiang/apps/yysls/ui/tuning/agent_page.py` 在用户启动 MCP 服务时用该目录构建
  本地 MCP 服务器，文档源由 `core.ai.agent_docs.AgentDocuments` 按 `AGENT_DOCUMENT_LAYOUT`
  从 `PROJECT_ROOT/docs` 读取（打包态随包文档、源码检出态直读仓库），并提供
  `lvjiang://docs/{doc_id}` 资源与工具 schema 回填。
- **运行前校验**：`src/lvjiang/apps/yysls/core/agent/launch.py` 的 `prepare_tuning` 负责把
  UI 与 Agent 共用的调律运行配置校验、冻结为 `TuningRunContext`，UI 与 Agent 消费同一契约。
