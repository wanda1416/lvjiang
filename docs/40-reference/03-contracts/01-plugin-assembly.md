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
4. `plan_plugins()` 解析其余插件静态清单 `plugin.toml`（无清单时回退到旧版 `AppHooks`），
   执行 `plugin_api` / `min_host_version` 兼容性校验、`environments` 过滤以及按
   `requires` / `after` 的拓扑排序（`--all-plugins` 自动发现模式下单插件不兼容或缺失依赖会
   记录 `PluginFailure` 并隔离跳过，不阻断启动）。
4. `preload_plugin_i18n()` 在导入任何插件业务代码前先加载全部插件词表；随后
   `load_config_policies()` 调用轻量的 `entrypoints.config_policy`（或回退旧版）装配配置策略。
5. `prepare_startup_configuration()` 回滚未完成事务、安装在线配置（须发生在核心能力装配与
   场景注册表之前）。
6. `load_core_plugins()` 按拓扑序调用 `entrypoints.core(PluginContext)`（无 Qt 依赖）并
   原子提交至强类型宿主 `PluginHost`。
7. 桌面端创建 `QApplication` 并重装 i18n 后，`load_ui_plugins()` 调用
   `entrypoints.ui(PluginUIContext)` 注入窗口品牌（`WindowBranding`）、页签、菜单与主题；
   随后构造 `MainWindow`（`src/lvjiang/ui/main/window.py`），由 `compose_window_title`
   合成标题并触发 `window_ready` 生命周期回调。

即：**发现（第 2 步内）→ 配置声明（第 3 步）→ 注册（第 5 步）→ UI/任务消费（第 6 步及运行期）**。

## 二、插件发现（框架）

插件代码位于命名空间包 `lvjiang.apps`（`src/lvjiang/runtime/plugins/__init__.py`，
`src/lvjiang/apps/__init__.py`），宿主只按 `lvjiang.apps.<name>` 这一约定导入，
不认识任何具体插件。发现分三级：

- **内置插件**：`src/lvjiang/apps/<name>/` 子包，由 `pkgutil.iter_modules` 列举得到
  （frozen 环境靠 PyInstaller 的 pkgutil 运行时钩子列举 PYZ 归档），名册与安装目录无关。
- **外置默认目录**：`<PROJECT_ROOT>/plugins/<name>/`，以「子目录 + `__init__.py`」识别，
  不读取任何清单文件；`lvjiang/apps/__init__.py` 会把该目录追加进命名空间包 `__path__`。
- **外置任意目录**：`-reg <name>@<path>` 显式声明，目录名不必等于插件名，由
  `_mount_app` 构造包规格注入 `sys.modules`，失败时撤销挂载避免留下半个包。

插件名必须是合法 ASCII 标识符；非法目录名只记 warning 跳过，不影响其它插件与启动。
`resolve_app_specs` 中显式 `-reg` 保持出现顺序、同名去重，`--all-plugins` 追加扫描结果
（内置在前）。

## 三、配置声明与消费（框架）

### 声明方式

插件的 `AppHooks.config_policy_modules` 列出「import 即注册」的配置策略模块
（`src/lvjiang/runtime/plugins/hooks.py`）。这些模块在导入时调用 `core.config` 的注册函数
声明本插件的合并策略与版本化路径，import 之外不做任何事。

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
- 离线快照同步（`src/lvjiang/runtime/ondevice/offline.py`、`src/lvjiang/runtime/offline_bundle.py`）
  通过 `get_registered_hooks()` 读取各插件声明的 `offline_configuration_patterns` 等字段，
  不各自重新加载插件。

### 时机

配置声明在 `register_hooks` 之前由 `load_config_policies` 装配（见第一节第 3 步），
确保后续的在线配置安装、场景注册表初始化与插件注册都面对完整的合并策略。

## 四、注册与宿主容器（框架）：`PluginHost` 与 `register_hooks`

插件支持两种声明形态：

1. **v2 清单 + 三阶段入口（推荐）**：插件根目录提供 `plugin.toml`，声明 `id`、`version`、
   `plugin_api`、`min_host_version`、`requires`、`after`、`environments`、`i18n_dir` 与
   `[entrypoints]`（`config_policy` / `core` / `ui`）。宿主通过 `ConfigPolicyRegistrar`、
   `PluginContext`、`PluginUIContext` 接收显式注册，经 `PluginContributionBuffer` 做跨插件
   冲突校验后原子提交到 `PluginHost`（`src/lvjiang/runtime/plugins/host.py`）。
2. **v1 兼容适配器（`AppHooks`）**：未提供 `plugin.toml` 的旧插件仍导出 `hooks: AppHooks`，
   由 `register_hooks` 转译为 `PluginContributionBuffer` 并提交到同一 `PluginHost`；
   `get_registry()` 保持兼容只读镜像。

`PluginHost` 维护进程内唯一真相：离线同步、历史回传、配置重载、控制面与主窗口通过
`get_plugin_host()` / `get_registered_hooks()` / `get_registered_app_ids()` 访问，不再各自
`load_app` 取值。

### hook 失败边界一览

| hook / 阶段 | 失败时的行为 | 依据 |
|---|---|---|
| 目录扫描遇到非法名 | warning 跳过该目录 | `runtime/plugins/__init__.py` `_scan_root` |
| `load_app` 导入失败 / 缺 `hooks` | 抛错终止**该插件**的装配；主程序以异常结束本次插件加载，其余已注册插件保持已注册状态（加载循环在 `__main__.py` 内未捕获单个插件的导入异常） | `runtime/plugins/__init__.py` `load_app` |
| `requires_app_ids` 缺失 | 该插件拒绝注册，抛 RuntimeError | `register_hooks` 依赖检查 |
| `config_policy_modules` 单个模块导入失败 | 记日志跳过，其余声明继续 | `register_config_policies` |
| `startup_callbacks` 单个回调失败 | 记日志继续其余回调 | `register_hooks` |
| 识别器 / 工作流注册失败 | 记日志，不中断注册表登记 | `register_hooks` 对应 try 块 |
| 内置函数 / Profile 周期 / 统计 schema / 同步文档模块导入失败 | 记日志跳过（Profile 周期模块例外：导入失败会 `raise`，因其扩展全局共享的 Profile 周期语义，半注册不可接受） | `register_hooks` 对应循环 |
| UI 阶段单个 Tab / 菜单构建器失败 | 记日志跳过该 Tab / 菜单，其余条目与窗口启动不受影响 | `ui/main/window.py` `_add_plugin_tabs`、`ui/main/menu_ops.py` |

设计意图：**发现、声明、注入阶段的单点失败一律在本层隔离并留可行动日志**；只有
「插件依赖未满足」与「Profile 周期半注册」这两类无法安全降级的情况选择快速失败。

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

## 六、yysls 插件专属事实

以下内容属于插件层，不约束其他插件。

- **声明**：`src/lvjiang/apps/yysls/__init__.py` 顶层导出 `hooks = AppHooks(id="yysls", ...)`：
  注入左侧「调律」Tab、右侧「备战方案」「调律管理」Tab、菜单与装备品阶主题样式；
  注册工作流实现 `auto_tuning`、六个内置函数模块、Profile 周期模块、统计 schema 模块与
  一条调律过程数据用途披露；声明配置重载回调（外部快照应用后失效各业务缓存）、
  离线快照路径模式与调律历史回传通道。
- **配置声明**：`src/lvjiang/apps/yysls/config/merge_policy.py` 注册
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
