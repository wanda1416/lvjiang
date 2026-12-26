# 契约 A：插件装配、清单与挂载点

本文定义插件从发现、版本与能力校验、三阶段装配到 UI / 任务消费的完整契约，以及每个挂载点的声明方式、最低宿主版本、调用时机与失败边界。框架通用机制与具体插件事实分开表述；宿主框架层不出现任何插件专名。

> **版本基线**：本契约以宿主 **`0.16.2`**（`PLUGIN_API_VERSION = 2`）为基础，覆盖当前开发预览版 **`0.16.3`** 的新增挂载点，不考虑 `0.16.0` 及以前旧机制。

## 一、装配总顺序

进程启动序列（`src/lvjiang/__main__.py` 的 `_bootstrap`）：

1. 实例锁、日志、状态存储初始化；`init_i18n()` 先于插件加载，避免插件模块级状态固化。
2. `resolve_app_specs()` 把 `-reg` 参数与 `--all-plugins` 展开成插件名册。
3. 从 `session.json` 读取 `plugins.disabled`（`load_disabled_plugins()`，在 `initialize_state_stores()` 之后、`plan_plugins()` 之前加载）。`plan_plugins()` 优先拦截命中停用列表的插件（对 `--all-plugins` 与显式 `-reg` 均生效，直接跳过且不执行代码），并对其强依赖的下游插件执行级联停用（记为 `PluginSkipped`，不记为错误）。
4. `plan_plugins()` 在导入业务代码前读取 `plugin.toml`。没有清单的插件直接拒绝。随后依次执行：
   - `plugin_api`、`min_host_version`、`max_host_version_exclusive` 版本范围校验；
   - `[required_capabilities]` 宿主能力与能力版本校验（对照 `DEFAULT_HOST_CAPABILITY_VERSIONS`）；
   - `environments` 运行环境过滤；
   - 按 `requires` / `after` 拓扑排序。
   显式 `-reg` 的插件在此失败会中止启动；`--all-plugins` 自动发现的单个插件不兼容或缺失依赖时记录 `PluginFailure` 并跳过。
5. `preload_plugin_i18n()` 在导入任何插件业务代码前按清单 `i18n_dir` 加载词表（未声明则回退 `config/i18n/apps/<app>`）。随后 `load_config_policies()` 写入清单 `[config_policy]`，并在声明了 `entrypoints.config_policy` 时再调用该函数。
6. `prepare_startup_configuration()` 回滚未完成事务、安装在线配置（须发生在核心能力装配与场景注册表之前）。
7. `load_core_plugins()` 按拓扑序把清单 `[core]` 写入 `PluginContributionBuffer`，再调用可选的 `entrypoints.core(PluginContext)`（无 Qt 依赖），经跨插件冲突校验后原子提交至 `PluginHost`。
8. 桌面端创建 `QApplication` 并重装 i18n 后，`load_ui_plugins()` 把清单 `[ui]` 写入缓冲，再调用可选的 `entrypoints.ui(PluginUIContext)`，注入窗口品牌、页签、菜单与主题；随后构造 `MainWindow`（`src/lvjiang/ui/main/window.py`），由 `compose_window_title` 合成标题并触发 `on_window_ready` 生命周期回调。

即：**发现（第 2 步）→ 清单与能力校验/拓扑（第 4 步）→ 词表与配置策略（第 5 步）→ 核心注册（第 7 步）→ 桌面 UI（第 8 步）**。

## 二、插件发现（框架）

插件代码位于命名空间包 `lvjiang.apps`（`src/lvjiang/runtime/plugins/__init__.py`、`src/lvjiang/apps/__init__.py`），宿主只按 `lvjiang.apps.<name>` 约定导入，不认识任何具体插件。发现分三级：

- **内置插件**：`src/lvjiang/apps/<name>/` 子包，由 `pkgutil.iter_modules` 列举得到（frozen 环境靠 PyInstaller 运行时钩子列举 PYZ 归档）。
- **外置默认目录**：`<PROJECT_ROOT>/plugins/<name>/`、同名 `<name>.zip`、以及受管存储 `plugins/installed/` 中由 `state.json` 激活的版本（Git 缓存目录 `git_repos/` 不参与直接扫描）。同一 ID 存在多个来源时，`discover_manifest()` 优先读取 `session.json` 的 `plugins.preferred_sources`，`_ensure_mounted()` 按命中清单的 `source` 挂载对应目录。
- **外置任意目录**：`-reg <name>@<path>` 显式声明，目录名不必等于插件名，由 `_mount_app` 构造包规格注入 `sys.modules`，失败时撤销挂载避免留下半个包。

插件名必须是合法 ASCII 标识符且不得命中宿主保留目录名（`RESERVED_PLUGIN_SESSION_IDS`）；非法目录名只记 warning 跳过。`resolve_app_specs` 中显式 `-reg` 保持出现顺序、同名去重，`--all-plugins` 追加扫描结果（内置在前）。

## 三、`plugin.toml` 清单与版本/能力门禁

### 顶层字段

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `schema_version` | `int` | 是 | 清单格式版本，固定写 `2` |
| `id` | `str` | 是 | 合法 Python 标识符，且不能是宿主保留目录名 |
| `name` | `str` | 推荐 | 显示名称（中文原文，渲染时经 `tr()` 翻译） |
| `version` | `str` | 是 | 插件自身版本号（PEP 440 / SemVer） |
| `plugin_api` | `int` | 是 | 插件 API 大版本，当前宿主为 `2` |
| `min_host_version` | `str` | 推荐 | 最低兼容宿主版本：基线插件写 `"0.16.2"`，使用新增能力写 `"0.16.3"` |
| `max_host_version_exclusive` | `str` | 否 | 上界排除版本（如 `"0.17.0"`），用于提前声明大版本边界 |
| `tier` | `str` | 否 | `"public"`（默认）或 `"member"` |
| `abi` | `str` | 否 | 默认 `"py3-none-any"` |
| `environments` | `list[str]` | 否 | 默认 `["desktop", "headless", "ondevice"]` |
| `requires` / `after` | `list[str]` | 否 | 硬依赖（缺失拒绝加载）/ 软排序（存在时排在其后） |
| `i18n_dir` | `str` | 否 | 插件自带词表目录（相对插件根） |
| `[required_capabilities]` | `dict[str, int]` | 否 | 声明所需的宿主能力及最低能力版本号（如 `asset_mutation = 1`） |

### 能力注册表与运行期探测

宿主能力在 `src/lvjiang/runtime/plugins/contracts.py` 的 `HOST_CAPABILITY_SPECS` 中统一登记：

- **`0.16.2` 基线能力（`version = 1`）**：`window_branding`、`tab_id`、`tab_order`、`control_action_meta`、`window_lifecycle`、`plugin_state`、`config_policy_registrar`。
- **`0.16.3` 预览新增能力（`version = 1`）**：`asset_mutation`、`config_raw_write`、`tools_menu`、`menu_shortcuts`、`execution_history`。

两种兼容策略并存：

1. **硬依赖（加载期拦截）**：在 `plugin.toml` 的 `[required_capabilities]` 声明 `capability = min_version`，同时把 `min_host_version` 设为引入该能力的最低宿主版本。宿主 `check_manifest_compatibility()` 与插件中心 `select_plugin_release()` 都会执行校验。
2. **可选增强（运行期降级）**：在 `entrypoints.core` 或 `entrypoints.ui` 中调用 `ctx.supports("asset_mutation", min_version=1)` / `ctx.capability_version("asset_mutation")` 探测宿主是否具备目标能力，再决定是否挂载增强逻辑。

### `0.16.3` 完整清单示例（`plugins/config_history/plugin.toml`）

```toml
schema_version = 2
id = "config_history"
name = "配置历史"
summary = "基于元数据组织配置与脚本修订历史，支持时间线对比与安全恢复"
version = "1.0.0"
plugin_api = 2
min_host_version = "0.16.3"
tier = "public"
abi = "py3-none-any"
environments = ["desktop", "headless"]

[required_capabilities]
asset_mutation = 1
config_raw_write = 1
tools_menu = 1

[core]
asset_mutation_listeners = [".runtime.hooks:on_asset_mutation"]

[ui]
menu_builders = [".ui.menus:build_menu"]
```

## 四、各阶段挂载点详解

### 阶段 A：配置策略（`[config_policy]`，`0.16.2+`）

`core.config.resolver` 是 `system` / `local` 两层配置的唯一读写入口（`src/lvjiang/core/config/resolver.py`）。`core` 不认识任何插件领域词汇；以下策略全部由插件声明：

- `versioned_files` / `[[config_policy.versioned_dirs]]`：参与在线下发与 `content_version` 递增的路径。
- `[[config_policy.protected_lists]]`：系统条目不可被用户删除的列表。
- `[[config_policy.registry_lists]]`：登记表列表（`local` 只存 `__added__` / `__removed__` / `__order__` 增量）。
- 逃生舱：`[entrypoints].config_policy = ".runtime.assembly.config_policy:register"`，接收 `ConfigPolicyRegistrar`。
- 轻量入口：`load_config_policies(app_specs)` 只装配配置策略，不注册 Tab、工作流、识别器与内置函数，供离线脚本与配置单测使用。

### 阶段 B：核心能力（`[core]`，零 Qt）

| 清单字段 | 最低宿主版本 | 消费方与语义 |
|---|---|---|
| `[core.workflows]` | `0.16.2` | `{名称 = ".module.ClassName"}`，注册到 `workflows.implementations` |
| `[core].builtin_modules` | `0.16.2` | 导入即触发 `@builtin_func` 注册；重名直接报错 |
| `[core].recognizers` | `0.16.2` | 注册到 `core.recognizers` |
| `[core].profile_period_modules` / `[[core.profile_periods]]` | `0.16.2` | 扩展全局 Profile 周期语义（导入失败必须抛出，不可静默） |
| `[core].telemetry_modules` / `telemetry_schemas` / `[[core.telemetry_disclosures]]` | `0.16.2` | 匿名统计 schema 与通用同意框披露 |
| `[core].sync_document_modules` / `[[core.sync_user_documents]]` / `[[core.sync_session_documents]]` | `0.16.2` | 账号云同步文档 kind 与后缀/相对路径 |
| `[core.offline]`（`database_files` / `session_files` / `static_session_files`） | `0.16.2` | 手机离线包同步的会话文件与 SQLite 数据库 |
| `[core.history]`（`channels`） | `0.16.2` | 独立历史回传通道（不走配置下发） |
| `[[core.control_actions]]` | `0.16.2` | 本地控制面动作（`name` / `handler` / `summary` / `headless_supported`） |
| `[core.lifecycle]`（`on_startup` / `on_config_reload` / `on_shutdown`） | `0.16.2` | 启动、配置快照重载与退出回调 |
| `[core].asset_mutation_listeners` | **`0.16.3`** | 订阅配置与脚本双管线的原子写入/删除/还原事件（见第五节） |

逃生舱：`[entrypoints].core = ".runtime.hooks:register_core"`，接收 `PluginContext`。

### 阶段 C：桌面 UI（`[ui]`，仅桌面端解析）

| 清单字段 | 最低宿主版本 | 消费方与语义 |
|---|---|---|
| `[ui.branding]` | `0.16.2` | `title`、`priority`、`short_name`、`include_version`，由 `ui/main/title.py` 仲裁 |
| `[[ui.left_tabs]]` / `[[ui.right_tabs]]` | `0.16.2` | `id`、`label`、`order`、`builder(host) -> QWidget` |
| `[ui].menu_builders` | `0.16.2`（挂入「工具」菜单需 **`0.16.3`**） | `fn(host, menubar) -> None`；新增顶级菜单插在「帮助」前；挂入宿主「工具」菜单通过 `action.data() == "tools"` 定位 |
| `[ui].theme_stylesheets` | `0.16.2` | 追加 QSS（`ui/widgets/theme.py`） |
| `[ui.lifecycle]`（`on_window_ready` / `on_window_closing` / `on_window_cleanup`） | `0.16.2` | 主窗口就绪、关闭前拦截与销毁清理 |

逃生舱：`[entrypoints].ui = ".ui.menus:register_ui"`，接收 `PluginUIContext`。

## 五、`0.16.3` 双管线资产变更钩子与配置层直写

为避免把 `.wf` 脚本强行耦合进 `ConfigResolver`，宿主在 `src/lvjiang/core/config/mutation_hooks.py` 提供统一的轻量观察者总线，由两条独立写入管线各自触发：

1. **配置管线（`pipeline = "config"`）**：`ConfigResolver` 的 `write_entity`、`delete_entity`、`revert_entity_to_system`、`save_merged` 在原子落盘成功后触发 `AssetMutationEvent`。
2. **脚本管线（`pipeline = "script"`）**：脚本工作台保存（`ui/scripts/editor_dialog.py`）与宏录制导出（`ui/scripts/record_dialog.py`）在 `.wf` 写入成功后触发 `AssetMutationEvent`。

关键契约：

- **零开销守卫**：宿主先检查 `has_mutation_listeners()`，无插件订阅时不读取旧文件内容、不构造事件对象。
- **事件体 `AssetMutationEvent`**：包含 `pipeline`（`"config"` / `"script"`）、`action`（`"write"` / `"delete"` / `"revert"`）、`rel_path`、`layer`（`"local"` / `"system"` / `""`）、`file_path`、`before_data`（上限 `MAX_BEFORE_DATA_BYTES = 1 MiB`，超限时为 `None`）、`after_data`、`content_version`、`meta`。
- **失败隔离**：单个监听器抛异常仅记录日志，绝不回滚或阻断主干写入。
- **自动清理**：经 `PluginHost` 注册的监听器均绑定 `owner = plugin_id`，在 `PluginHost.unregister()` / `reset()` 时自动注销。
- **安全直写（`config_raw_write`）**：需要按层恢复原始字节（如历史版本回滚）的插件，调用 `ConfigResolver.resolve_layer_path(rel_path, layer=...)` 与 `ConfigResolver.write_raw_layer(rel_path, data, layer=..., action=...)`，复用宿主的路径穿越校验与原子写回，不自行拼路径写盘。

## 六、Hook 失败边界一览

| hook / 阶段 | 失败时的行为 | 依据 |
|---|---|---|
| 目录扫描遇到非法名或保留名 | warning 跳过该目录 | `runtime/plugins/__init__.py` `_scan_root` |
| 缺少清单、版本/能力不兼容、符号导入失败 | 显式 `-reg` 抛错中止启动；`--all-plugins` 记 `PluginFailure` 后跳过 | `runtime/plugins/loader.py` `_record_or_raise` |
| `requires` 缺失 | 显式 `-reg` 抛 `RuntimeError`；自动发现记失败跳过；若依赖已停用插件则记 `PluginSkipped` | `plan_plugins` |
| `on_startup` / `asset_mutation_listeners` 单个回调失败 | 记日志并继续其余回调，不影响主干 | `PluginHost._apply_side_effects`、`mutation_hooks.emit_mutation` |
| 识别器 / 工作流 / 内置函数 / 统计 / 同步声明失败 | 记日志跳过（`profile_period_modules` 例外：导入失败必须 `raise`） | `PluginHost._apply_side_effects` |
| UI 阶段单个 Tab / 菜单构建器失败 | 记日志跳过该 Tab / 菜单，其余条目与窗口启动不受影响 | `ui/main/window.py`、`ui/main/menu_ops.py` |

## 七、内置 `yysls` 插件专属事实

以下内容属于插件层，不约束其他插件：

- **声明**：`src/lvjiang/apps/yysls/plugin.toml`（`schema_version = 2`、`plugin_api = 2`）。`[core]` 登记工作流 `auto_tuning`、六个内置函数模块、Profile 周期模块、统计 schema 模块与调律过程数据用途披露，以及配置重载回调、离线会话文件和调律历史回传通道（`tuning_history.db`）。`[ui]` 注入左侧「调律」Tab、右侧「备战方案」「调律管理」Tab、菜单与装备品阶主题样式。
- **配置声明**：`entrypoints.config_policy` 指向 `src/lvjiang/apps/yysls/runtime/assembly/config_policy.py:register`，登记 `equipment.yaml` 的 `weapon_types`、`seasons.yaml` 的等级/赛季列表为受保护列表，并将 `game_config/*.yaml`、`tune_config.yaml`、`gear_sets/`、`tuning_rules/`、`base_groups/`、`graduation/` 登记为版本化路径。
- **运行前校验**：`src/lvjiang/apps/yysls/workflows/implementations/tuning/launch.py` 的 `prepare_tuning` 负责把 UI 与外部 Agent 插件共用的调律运行配置冻结为 `TuningRunContext`；Agent/MCP 服务位于外置插件 `plugins/mcp_server`。
