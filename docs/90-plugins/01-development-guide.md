# 插件系统架构与开发指南

## 架构概述

律匠采用「通用引擎 + 插件」的架构，统一以宿主 **`0.16.2`**（`plugin_api = 2`）作为基线版本，当前版本为 **`0.16.5`**：

- `src/lvjiang/`：通用视觉 RPA 引擎（截图、OCR、输入、场景、DSL 引擎、通用 GUI、`runtime/plugins/` 宿主容器）
- `src/lvjiang/apps/<name>/`：内置通用插件（`mobile_device`、`script_editor`、`task_history`），随主包分发
- `plugins/yysls-plugins/`：公开业务插件子模块（桌面发行包以 `data/plugins_seed/` 预置并在首次启动时种子化到 `plugins/installed/`，支持插件中心热更新；Android 构建期按 `build.gradle.kts` 暂存 `yysls` / `yysls_tuning` / `yysls_story`）
- `plugins/<name>/`、`plugins/<name>.zip`、`plugins/installed/<name>/` 或 `--plugins-file`（如 `.plugins`）：外置插件目录、受管安装槽位与开发挂载清单
- `config/`、`data/`：全局共享，所有插件共用

启动方式：

```bash
python -m lvjiang                              # 纯通用（场景编辑 + 识别测试）
python -m lvjiang -reg yysls                   # 通用 + 燕云插件（来自受管存储或外置目录）
python -m lvjiang -reg foo -reg bar            # 多插件同时加载
python -m lvjiang -reg foo@../foo              # NAME@PATH：加载任意目录或 .zip 外置插件
python -m lvjiang --plugins-file .plugins      # 从清单文件逐行加载额外外置插件/父目录
python -m lvjiang --all-plugins                # 内置插件 + plugins/ 默认目录与受管存储全部插件
```

## 声明方式与版本基线

每个插件根目录必须有 `plugin.toml`。宿主在导入业务代码之前读取它，校验 `plugin_api`（`2`）、`min_host_version`、`max_host_version_exclusive`、`[required_capabilities]` 与 `environments`，再按 `requires` / `after` 拓扑排序。没有清单的目录直接拒绝。

- **通用插件**默认填写 `min_host_version = "0.16.2"`。
- **使用 `0.16.3` 新增挂载点**（`asset_mutation`、`config_raw_write`、`tools_menu`）的插件，必须填写 `min_host_version = "0.16.3"` 并在 `[required_capabilities]` 中显式声明对应能力版本。
- `id` 与 `name` 是两件东西：`id` 用于菜单登记、依赖声明、`AppEvent.app_id`、私有数据目录与日志定位；`name` 只用于展示。

贡献写在清单里，符号用 `.module:attr`，相对 `lvjiang.apps.<id>`：

- `[config_policy]`：`protected_lists`、`registry_lists`、`versioned_files`、`versioned_dirs`
- `[core]`：工作流、内置函数模块、识别器、Profile 周期、统计、同步文档、离线文件、历史通道、控制面动作、`asset_mutation_listeners`（`0.16.3+`）、`on_startup` / `on_config_reload` / `on_shutdown`
- `[ui]`：窗口品牌、左右页签（稳定 `id` 与 `order`）、菜单、主题、窗口 ready / 关闭守卫 / cleanup

界面符号在建页签或窗口就绪时才导入，无界面启动不会因此带上 PyQt6。需要引用 Python 常量或动态逻辑时，另挂 `[entrypoints]` 的 `config_policy`、`core` 或 `ui`；宿主先写入清单声明，再调用对应入口函数。

主应用创建唯一的通用 `MainWindow`；插件**不能替换主窗口类**，只能通过 builder 注入左/右 Tab 与菜单。显式 `-reg` 决定初始顺序，`requires` / `after` 再做拓扑；页签另按各自的 `order` 排列。

### Builder 约定

- 页签 `builder` 指向类或函数，调用签名是 `(host) -> QWidget`。菜单 builder 签名 `fn(host, menubar) -> None`（新增顶级菜单插在「帮助」菜单之前）。
- 若需向宿主「工具」菜单追加动作（`0.16.3+`），遍历 `menubar.actions()` 查找 `action.data() == "tools"` 获取目标 `QMenu`，不依赖翻译后的菜单文本；同时在清单中声明 `min_host_version = "0.16.3"` 与 `tools_menu = 1`。
- 清单里的界面符号由宿主延迟导入，插件包的导入本身不触发 PyQt6。
- 单个 builder 抛异常只记日志不中断其他插件。
- 增强插件用清单 `requires = ["目标插件 ID"]` 声明加载顺序，缺失时拒绝加载。
- 插件顶级主菜单用 `ui.plugin_menus.add_plugin_menu(menubar, app_id, label)` 按稳定 ID 登记；增强插件用 `require_plugin_menu(menubar, app_id)` 向已存在的菜单追加动作，不依据翻译后的菜单文字查找。

### 宿主 API（插件页面通过 `host` 使用，不摸私有属性）

- `host.active_user_name() -> str`：当前活跃用户名。
- `host.plugin_runtime: PluginRuntimePort`：查询目标、预检启动、切换目标、启动工作流、查询运行记录与人工提示、暂停/恢复/停止任务，以及读取热键快照和插件页。契约位于 `runtime/plugins/runtime.py`，桌面适配位于 `ui/main/plugin_runtime.py`。桌面接口在 UI 线程调用；MCP 请求通过 `AgentTaskBridge` 的队列信号转入 UI 线程。
- `host.is_running` / `host.request_stop()`：自动化运行状态与停止。
- `host.append_log(text)`：写运行日志。
- `host.run_workflow_implementation(impl_name, flow_name, configure, *, execution_username=None)`：启动已注册工作流（通用脚手架 + `configure(wf_instance, engine)` 回调写入专属参数）；专属 Tab 可传启动时解析出的执行用户，不传则跟随当前用户。
- 信号：`automation_state_changed(str)`（`"running"` / `"not_ready"` / `"ready"`）、`user_changed(str)`。
- F9 分发：当前左侧 Tab 若实现 `f9_run()` 则交由其处理，否则走通用工作流。

## 插件目录结构

内置与外置插件的包结构相同，区别只在检出位置：

```text
src/lvjiang/apps/<name>/          # 内置插件（随包分发）
plugins/<name>/                   # 外置插件（独立检出，公开仓库不含）
├── plugin.toml                   # 身份、兼容范围、能力要求与贡献声明（必填）
├── __init__.py                   # 包入口，不承担装配
├── i18n/                         # 插件自带词表（清单字段 i18n_dir）
├── core/                         # 插件专属能力（领域模型、配置、仓储、识别器、数据库等）
├── workflows/
│   ├── implementations/          # 复杂工作流实现
│   └── builtins/                 # 插件专属内置函数
├── runtime/                      # 插件与宿主接缝及端侧入口（装配声明、生命周期/变更回调、ondevice），Qt-free
└── ui/                           # 插件专属 UI 组件（Tab 页面、对话框、菜单 builder）
```

分层方向与主框架一致：`core ← workflows ← runtime ← ui`，低层不得反向依赖高层。插件按自身职责只建需要的层（例如 `config_history` 仅包含 `core/` + `runtime/` + `ui/`）；构建期入口脚本（如 `mcp_server/build_bundle.py`）可作为打包例外留在插件根目录。

### 插件运行时数据目录约定

所有内置、外置及第三方插件的**私有运行态数据与配置**统一落在 `config/session/<plugin_id>/`，通过宿主公开入口获取，不再手拼路径：

- **私有数据根**：`lvjiang.runtime.plugins.plugin_data_dir(plugin_id, config=None, ensure=False)`（`PluginHost.plugin_data_dir`、`PluginContext.data_dir`、`PluginUIContext.data_dir` 同义）→ `config/session/<plugin_id>/`。
- **单文件配置路径**：`plugin_config_path(plugin_id, filename="config.json")` → `config/session/<plugin_id>/<filename>`。
- **可重建缓存目录**：`plugin_cache_dir(plugin_id, *parts)` → `config/session/_cache/plugins/<plugin_id>/...`。
- **保留名保护**：`plugin.toml` 的 `id` 禁止使用宿主保留目录名（`users`、`avatars`、`screenshots`、`feedback`、`core`、`system`、`local`、`session`、`plugins`、`logs`、`cache`、`tmp` 及 `_` 开头名）。
- **公共数据不受限**：插件仍可按既有公开 API 读写 `users/`、`profile`、`ConfigResolver` 等宿主共享数据；如插件需要将某个私有文档纳入云同步或离线包，照旧在 `plugin.toml` 的 `sync_document_modules` / `[core.offline].session_files` 中声明相对 `config/session/` 的路径即可。

### 依赖公共层的原则

插件只保留领域规则和领域状态，稳定通用机制由插件依赖公共层：

- `core.config.document_store.DocumentDirectoryStore`：线程内互斥、版本标记和跨文档事务恢复的 JSON 文档目录。
- `workflows.ports`：工作流实现使用的场景自动化与子流程引擎 Protocol。
- `ui.widgets.layout_helpers`、`ui.widgets.presentation`：配置布局、主题判断和轻量展示组件。
- `core.app_events.AppEvent`：无 GUI 依赖的公共事件信封；领域主题由插件自己的 `core/events.py` 声明，Qt 路由与去抖留在插件 UI。
- `User.extra_fields`：保留公共模型未解释的顶层扩展字段；公共资料编辑必须保留这些字段。
- 公共模块不直接导入具体业务插件；组合根通过通用注册接口装配声明。

## 开发新插件

### 1. 创建插件目录

```bash
mkdir -p src/lvjiang/apps/mygame     # 内置插件
mkdir -p plugins/mygame              # 或：外置插件（默认目录）
touch src/lvjiang/apps/mygame/__init__.py
```

名称必须是合法 Python 标识符（如 `yysls_premium` 而非 `yysls-premium`），非法名称只记 warning 跳过。

### 2. 编写 `plugin.toml`

```toml
# plugins/mygame/plugin.toml
schema_version = 2
id = "mygame"
name = "我的游戏"
version = "1.0.0"
plugin_api = 2
min_host_version = "0.16.2"
environments = ["desktop", "headless", "ondevice"]

[core]
builtin_modules = [".workflows.builtins.items"]
recognizers = [".core.recognizer:MyGameRecognizer"]

[core.workflows]
auto_farm = ".workflows.implementations.auto_farm.AutoFarmWorkflow"

[ui.branding]
title = "律匠 - 我的游戏自动化工具"
priority = 0

[[ui.left_tabs]]
id = "mygame.auto"
label = "自动化"
order = 10
builder = ".ui.auto_tab:AutoTab"
```

若插件依赖 `0.16.3` 新增能力（如监听配置/脚本变更并挂入「工具」菜单），将 `min_host_version` 设为 `"0.16.3"` 并补齐 `[required_capabilities]`，完整示例见 [02-manifest-and-hooks.md](02-manifest-and-hooks.md)。

### 3. 添加识别器（可选）

```python
# plugins/mygame/core/recognizer.py
import numpy as np

class MyGameRecognizer:
    name = "mygame_recognizer"

    def recognize(self, image: np.ndarray, **kwargs) -> dict:
        return {}
```

### 4. 添加内置函数（可选）

```python
# plugins/mygame/workflows/builtins/items.py
from lvjiang.workflows.builtins._registry import builtin_func

@builtin_func("get_item_name")
def _get_item_name(_engine, item_id: str) -> str:
    """根据物品 ID 获取名称"""
    return ITEMS.get(item_id, "未知物品")
```

函数名在全局命名空间里唯一：与内置函数或其他插件重名会在加载阶段直接报错（不静默覆盖），首参命名为 `_engine` 时自动注入引擎实例。

### 5. 添加复杂工作流（可选）

```python
# plugins/mygame/workflows/implementations/auto_farm.py
from lvjiang.workflows.base import BaseWorkflow

class AutoFarmWorkflow(BaseWorkflow):
    """自动 farming 工作流"""

    def execute(self, **params):
        pass
```

## 插件测试与门禁

插件代码的回归网分四层，新增或改动插件时按需补齐：

| 层 | 位置 | 保护什么 |
|---|---|---|
| 发现与加载 | `tests/core/test_plugin_discovery.py`、`tests/core/test_plugin_manifest_and_loader.py` | 三级发现、`plugin.toml` 解析、版本与能力门禁、拓扑排序、`-reg NAME@PATH` 与 `--all-plugins` |
| 无 Qt 契约与变更钩子 | `tests/core/test_plugin_contracts.py`、`tests/core/config/test_mutation_hooks_and_capabilities.py` | 公共插件契约在无 PyQt6 子进程可 import；配置/脚本变更钩子与能力版本校验 |
| 第三方 Git 源与索引 | `tests/core/test_plugin_git_source.py`、`tests/core/test_plugin_bundle_and_index.py` | Git 源安全门禁、多来源共存、索引按宿主版本与能力筛选 |
| 领域行为 | `tests/yysls/`、`plugins/tests/<name>/` | 各插件自身的业务契约与 UI 对话框回归 |

跑法与全局约束：

- 统一 `QT_QPA_PLATFORM=offscreen`；模态弹窗在测试里会被替换，避免阻塞。
- 测试进程装有写门禁（`tests/config_write_guard.py`）：任何对仓库真实 `config/` 的写入都会失败，插件测试必须把配置、数据库、session 全指向 `tmp_path`。
- 外置插件在主仓库根执行：`QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest plugins/tests/<name>`。
- 改完配置声明跑 `python scripts/ci/add_content_version.py --check`。

## 设计决策

1. **单包 + 插件**：`src/lvjiang` 是唯一 Python 包；内置插件与引擎同仓库，外置插件以独立仓库检出到 `plugins/`，不进公开发布。
2. **显式加载**：`-reg` 逐个显式注册，只有 `--all-plugins` 才按目录扫描加载全部，避免意外加载。
3. **全局 config/data**：所有插件共用一份配置，插件资源按 app 名命名空间；私有运行态数据落 `config/session/<plugin_id>/`。
4. **清单声明**：`plugin.toml` 是唯一装配入口，没有清单直接拒绝加载。
5. **注入式 UI**：插件只能注入 Tab / 菜单，不能替换主窗口类，保证多插件共存。
6. **能力版本门禁**：新增宿主挂载点通过 `HOST_CAPABILITY_SPECS` 显式登记 `version` 与 `since_host`，插件通过 `min_host_version` + `[required_capabilities]` 声明，不靠隐式报错试探。

## 现有插件一览

| 插件 ID | 位置 | 类型 | 依赖 | 最低宿主版本 | 职责 |
|---|---|---|---|---|---|
| `yysls` | `src/lvjiang/apps/yysls/` | 内置 | — | `0.16.2` | 燕云十六声装备解析、评分、自动调律、毕业率与专属 UI |
| `yysls_story` | `src/lvjiang/apps/yysls_story/` | 内置 | `yysls` | `0.16.2` | 剧情选项文案库、`story_*` 内置函数与「燕云 → 自动剧情」对话框 |
| `script_editor` | `src/lvjiang/apps/script_editor/` | 内置 | — | **`0.16.3`** | 统一脚本工作台、`.wf` 编辑器、宏录制与单步调试（「工具 → 脚本编辑」，`Alt+S`） |
| `mobile_device` | `src/lvjiang/apps/mobile_device/` | 内置 | — | **`0.16.3`** | 安卓 APK 安装、离线配置下发、历史回传、设备体检与手势实测（「工具 → 移动设备」，`Alt+D`） |
| `yysls_premium` | `plugins/yysls_premium/` | 外置 | `yysls` | `0.16.2` | 高级采集工作台、录制菜单与 `auto_gather` 工作流 |
| `flow_schedule` | `plugins/flow_schedule/` | 外置 | — | `0.16.2` | 任务调度工作台、任务包化调度与调度投递路由 |
| `yysls_quiz` | `plugins/yysls_quiz/` | 外置 | `yysls` | `0.16.2` | 安卓答题助手页签（截图 OCR + AI 作答） |
| `yysls_gomoku` | `plugins/yysls_gomoku/` | 外置 | — | `0.16.2` | 安卓五子棋助手页签（15×15 棋盘识别与自动落子） |
| `mcp_server` | `plugins/mcp_server/` | 外置 | `yysls` | `0.16.2` | 本机 MCP Server 与外部 Agent 接入桥接 |
| `config_history` | `plugins/config_history/` | 外置 | — | **`0.16.3`** | 配置与脚本双管线修订历史记录、时间线对比与安全恢复（「工具 → 配置历史」） |

## 相关实现边界

- [插件与宿主运行边界](../30-design/02-decisions/04-platform/22-plugin-runtime.md)：`PluginRuntimePort` 的契约与线程约束
- [插件领域数据归属](../30-design/02-decisions/04-platform/21-plugin-data.md)：插件数据与公共 Profile / 同步的边界
- [配置策略装配](../30-design/02-decisions/04-platform/24-config-policy-bootstrap.md)：配置策略的 bootstrap 顺序与门禁
- [插件分层分发与 MCP 剥离](../30-design/02-decisions/04-platform/41-plugin-distribution-and-mcp-decoupling.md)：Public / Member 分发与版本解耦
- [配置分层：system / local](../40-reference/01-config/02-config-layering.md)：插件声明自己的合并策略与受保护列表
- [DSL 模块化与内置函数](../40-reference/02-dsl/07-subworkflows.md)：`@builtin_func` 注册、重名拒绝与 `_engine` 注入
- [插件国际化](../30-design/01-architecture/05-platform/08-i18n.md)：`i18n_dir` 与 `preload_plugin_i18n`
- [公共后台服务](../30-design/01-architecture/05-platform/11-background-services.md)
- [游戏配置加载与查询](../30-design/01-architecture/03-models/01-equipment-models.md#游戏配置加载与查询)
- [布局实现职责](../30-design/01-architecture/07-scene/02-scene-layout-editing.md#布局实现职责)
- [最优组合页面](../30-design/01-architecture/02-graduation/08-scoring-layer.md#最优组合页面边界)
