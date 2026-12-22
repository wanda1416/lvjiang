# 插件系统架构与开发指南

## 架构概述

律匠采用「通用引擎 + 插件」的单包架构：

- `src/`：通用视觉 RPA 引擎（截图、OCR、输入、场景、DSL 引擎、通用 GUI）
- `src/lvjiang/apps/<name>/`：内置插件，随包分发
- `plugins/<name>/` 或 `plugins/<name>.zip`：外置插件默认目录，独立检出（公开仓库不含）
- `config/`、`data/`：全局共享，所有插件共用

启动方式：
```bash
python -m lvjiang                      # 纯通用（场景编辑 + 识别测试）
python -m lvjiang -reg yysls           # 通用 + 内置燕云插件
python -m lvjiang -reg foo -reg bar    # 多插件同时加载
python -m lvjiang -reg foo@../foo      # NAME@PATH：加载任意目录的外置插件
python -m lvjiang --all-plugins        # 内置插件 + plugins/ 默认目录全部插件
```

## 声明方式

有 `plugin.toml` 的插件按清单装配。宿主在导入业务代码之前读取清单，校验 `plugin_api`
（当前接受 1 到 `PLUGIN_API_VERSION`，现为 2）、`min_host_version`、
`max_host_version_exclusive` 与 `environments`，再按 `requires` / `after` 拓扑排序。
三个入口：

- `entrypoints.config_policy`：`register(cfg: ConfigPolicyRegistrar)`，只登记合并策略与版本化路径
- `entrypoints.core`：`register_core(ctx: PluginContext)`，登记工作流、内置函数、识别器、周期、统计、同步、离线文件、历史通道与生命周期；不导入 PyQt
- `entrypoints.ui`：`register_ui(ui: PluginUIContext)`，只在桌面端登记窗口品牌、页签、菜单与主题

没有 `plugin.toml` 时，宿主才导入插件并读取顶层 `hooks: AppHooks`。下面的字段表是这条兼容路径；v2 的 `PluginContext` / `PluginUIContext` 写入同一套贡献。内置燕云、燕云剧情以及外置插件都已经带 `plugin_api = 2` 的清单。

## 兼容声明：AppHooks

没有清单的插件通过 `AppHooks` 数据类向引擎声明扩展点：

```python
# src/lvjiang/runtime/plugins/hooks.py（节选；完整字段见下面的扩展点全表；旧路径 lvjiang.apps.base 保留再导出）
@dataclass
class AppHooks:
    id: str = ""                              # 稳定机器标识：小写 ASCII、不可翻译（如 "yysls"）
    name: str = ""                            # 显示名，可翻译；不参与任何匹配
    requires_app_ids: tuple[str, ...] = ()    # 必须先注册的插件 ID，缺失则整个插件被拒绝
    ...
```

`id` 与 `name` 是两件东西：`id` 用于菜单登记、依赖声明、`AppEvent.app_id`、插件页归属
与日志定位；`name` 只用于展示。把翻译后的显示名当 ID 用，会在切换语言或改名后让引用
全部失效。

主应用创建唯一的通用 MainWindow；插件**不能替换主窗口类**，只能通过
builder 注入左/右 Tab 与菜单。显式 `-reg` 决定初始顺序，`requires` / `after`
再做拓扑；页签还按各自的 `order` 排列。

builder 约定：

- Tab builder 签名 `builder(host: MainWindow) -> QWidget`，菜单 builder 签名
  `fn(host: MainWindow, menubar: QMenuBar) -> None`（插入位置在「帮助」菜单之前）
- builder 必须是顶层轻函数，函数体内延迟 import 实际类（保持「插件 import
  不触发 PyQt6」约定）
- 单个 builder 抛异常只记日志不中断其他插件
- 增强插件用 `requires_app_ids=("目标插件 ID",)` 声明加载顺序。宿主在任何
  启动回调或扩展注册前检查依赖，缺失时拒绝加载。
- 插件主菜单用 `ui.plugin_menus.add_plugin_menu(menubar, app_id, label)`
  按稳定 ID 登记；增强插件用 `require_plugin_menu(menubar, app_id)` 向已存在的
  菜单追加动作，不依据翻译后的菜单文字查找。

宿主 API（插件页面通过 host 使用，不摸私有属性）：

- `host.active_user_name() -> str`：当前活跃用户名
- `host.plugin_runtime: PluginRuntimePort`：查询目标、预检启动、切换目标、启动工作流、
  查询运行记录与人工提示、暂停/恢复/停止任务，以及读取热键快照和插件页。
  契约位于 `runtime/plugins/runtime.py`，桌面适配位于 `ui/main/plugin_runtime.py`。
  插件通过适配器访问目标登记、运行管理与界面恢复，不直接读取这些宿主私有入口。
  `run/current_run` 仍返回原运行对象，`engine/worker` 是供进度及结果读取的原对象引用；
  `pages()` 返回全部左栏控件，由插件筛选自己的页面。目前统一的是访问入口，并未隔离对象。
  目标切换仍由宿主保存旧目标草稿并恢复新目标，不能改变默认用户。
  桌面接口在 UI 线程调用；MCP 请求通过 AgentTaskBridge 的队列信号转入 UI 线程。
- `host.is_running` / `host.request_stop()`：自动化运行状态与停止
- `host.append_log(text)`：写运行日志
- `host.run_workflow_implementation(impl_name, flow_name, configure, *, execution_username=None)`：
  启动已注册工作流（通用脚手架 + `configure(wf_instance, engine)` 回调写入专属参数）；
  专属 Tab 可传启动时解析出的执行用户，不传则跟随当前用户
- 信号 `automation_state_changed(str)`（"running"/"not_ready"/"ready"）、
  `user_changed(str)`
- F9 分发：当前左侧 Tab 若实现 `f9_run()` 则交由其处理，否则走通用工作流

### 扩展点全表

字段按用途分四组。**每行都是真实契约**：写错通常不会报错，而是静默不生效，新插件按表
逐项核对即可。控制台（`module: 行号`）为当前实现位置。

**身份与加载顺序**

| 字段 | 默认 | 用途 | 消费方 / 写错的后果 |
|---|---|---|---|
| `id` | `""` | 稳定机器标识，小写 ASCII、不可翻译 | `runtime/plugins/__init__.py:register_hooks` 记入 `registry["app_ids"]`（完整声明存 `registry["hooks"]`，消费方经 `get_registered_hooks()` 读取）；被 `requires_app_ids`、`AppEvent.app_id`、菜单登记引用。留空则插件不进名册，依赖它的插件加载失败 |
| `name` | `""` | 显示名（可翻译） | 日志、插件页标签、窗口标题回退。**不要用它做任何匹配** |
| `requires_app_ids` | `()` | 必须先注册的插件 ID | `register_hooks` 首步校验；缺失时抛 `RuntimeError`，整个插件拒绝注册（不是降级加载） |
| `startup_callbacks` | `[]` | 注册后、其余扩展装配前的无 UI 初始化（一次性数据迁移等） | `register_hooks` 逐个执行；**单个回调异常只记日志**，不阻断本插件其余扩展，也不影响其他插件 |

**UI 注入**（只能注入，不能替换主窗口类）

| 字段 | 默认 | 用途 | 消费方 / 约定 |
|---|---|---|---|
| `window_title` | `None` | 覆盖主窗口标题（v2 推荐 `WindowBranding`） | `ui/main/title.py`；v2 按 `priority` 裁决并由宿主统一拼版本号，v1 默认 `priority=0` |
| `left_tab_builders` | `[]` | `[(label, builder)]`，左栏 Tab | `builder(host) -> QWidget`，函数体内延迟 import PyQt6 |
| `right_tab_builders` | `[]` | `[(label, builder)]`，右栏 Tab | 同上 |
| `menu_builders` | `[]` | `[fn(host, menubar)]`，插入到「帮助」之前 | 弹窗以 `host` 作 parent；按 `ui.plugin_menus` 的 ID 登记定位 |
| `theme_stylesheet_builders` | `[]` | 追加 QSS 片段 | `ui/widgets/theme.py`；只加样式，不改主题判定逻辑 |

**能力注册**（import 即注册的模块，或直接给类/路径）

| 字段 | 默认 | 用途 | 消费方 / 写错的后果 |
|---|---|---|---|
| `recognizer_classes` | `[]` | 识别器协议实现类 | `core.recognizers.register_recognizer`；单个失败只记日志 |
| `workflow_implementations` | `{}` | `{名称: "dotted.path.ClassName"}` | `workflows.implementations.register_workflow`；专属 Tab 通过 `host.run_workflow_implementation` 启动 |
| `builtin_modules` | `[]` | `@builtin_func` 模块路径列表 | 导入触发注册；**与内置函数或别的插件重名会在加载期报错**，见 [02-dsl/07-subworkflows.md](../../../40-reference/02-dsl/07-subworkflows.md) |
| `profile_period_modules` | `[]` | 注册 Profile 自定义周期（赛季/半赛季等） | `core.profile.register_profile_period`；**这里的导入失败会向上抛**（周期语义错会让账本算错，不能静默） |
| `telemetry_modules` | `[]` | 统计事件 schema 模块 | `core.telemetry`；导入失败只记日志 |
| `telemetry_disclosures` | `[]` | 数据用途声明（`TelemetryDisclosure`） | 通用同意框统一呈现；新增采集项必须在此声明 |

**配置、同步与离线包**（详见下节）

| 字段 | 默认 | 用途 | 消费方 |
|---|---|---|---|
| `config_policy_modules` | `[]` | 无清单时列出配置策略模块。有清单时改走 `entrypoints.config_policy` | `ConfigPolicyRegistrar`（`protect_list` / `registry_list` / `versioned_file` / `versioned_dir`） |
| `sync_document_modules` | `[]` | 声明插件用户文档的 kind 与文件后缀 | `core.sync.registry.register_user_document_kind` |
| `i18n_directory` | `None` | 无清单时的词表目录。有清单时用 `i18n_dir`，在导入业务代码前加载 | `preload_plugin_i18n` → `i18n.load_app_i18n`；都未声明时回退 `config/i18n/apps/<app>` |
| `configuration_reload_callbacks` | `[]` | 外部完整配置快照应用后清理插件自己的只读缓存 | `runtime/ondevice/offline.py`（装包后调用） |
| `offline_session_files` | `None` | 额外会话文件，相对 `session` | `runtime/offline_bundle.py` |
| `offline_database_files` | `()` | `session` 内的 SQLite，公共同步器做 backup 与完整性检查 | 同上 |
| `history_channels` | `None` | 手机历史独立回传通道 | `core/history/transfer.py`（聚合各插件的声明） |

### 注册顺序与失败边界

有清单时的顺序见 [契约 A](../../../40-reference/03-contracts/01-plugin-assembly.md)：
先校验清单与依赖，再加载词表和配置策略，然后 `register_core`，桌面端最后 `register_ui`。

没有清单时 `register_hooks` 的顺序是：

1. **依赖校验** —— 缺 `requires_app_ids` 的显式插件抛错，不注册（也不注册它的配置策略）。
2. **配置策略** —— `import config_policy_modules`。
3. **启动回调** —— 执行 `startup_callbacks`，异常只记日志。
4. **UI 与能力** —— 登记 `id`、`window_title`、Tab/菜单/主题 builders，注册识别器、工作流、
   内置函数模块、Profile 周期、统计 schema、同步文档声明。

失败边界：识别器 / 工作流 / 内置函数 / 统计 / 同步声明这几处的 import 或注册失败都只写
`exception` 日志并继续。Profile 周期模块导入失败会从提交处抛出。清单不兼容、入口导入失败、
缺 `hooks`、依赖缺失：显式 `-reg` 的插件中止启动，`--all-plugins` 扫到的插件记失败后跳过。

`load_config_policies(app_ids)` 只装配配置策略，不注入 UI 与工作流：离线工具
（`scripts/ci/add_content_version.py`、配置层单测）需要完整登记表但不需要副作用。
有清单时它调用 `entrypoints.config_policy`，没有清单时才导入 `config_policy_modules`。

## 插件目录结构

内置与外置插件的包结构相同，区别只在检出位置：

```
src/lvjiang/apps/<name>/          # 内置插件（随包分发）
plugins/<name>/                   # 外置插件（独立检出，公开仓库不含）
├── plugin.toml        # 身份、兼容范围、三阶段入口；宿主导入前读取
├── plugin.py          # register_core / register_ui
├── __init__.py        # 包入口；没有清单时才在这里导出 hooks
├── i18n/              # 插件自带词表（清单字段 i18n_dir）
├── core/              # 插件专属能力（识别器、数据库等）
├── workflows/
│   ├── implementations/  # 复杂工作流实现
│   └── builtins/         # 插件专属内置函数
└── ui/                # 插件专属 UI 组件（Tab 页面、对话框、菜单 builder）
```

`plugins/<name>.zip` 与同名目录等价，是外置插件的分发形态：插件名取文件名主干，
包内保留 `<name>/__init__.py`（把插件目录本身压成 zip）或直接把目录内容压在根上
都可以。加载器在导入前把它展开成压缩包旁的同名目录，之后与手放的目录插件走同一
条挂载路径，所以 `__file__`、自带 i18n 与其它相对资源的读取方式完全不变。展开
目录里带来源标记（`.from-archive`，内容是压缩包摘要）：摘要一致就复用，压缩包换过
就重新展开；没有标记的同名目录是用户自己放的，目录优先。多个插件各放一个 zip，
互不影响，也不需要重新打包客户端；发行构建由 `packaging/build_plugins.py` 把
`plugins/` 下的每个插件目录打成 `<name>.zip` 放进安装目录的 `plugins/`。

插件只保留领域规则和领域状态。已经稳定的通用机制由插件依赖公共层：

- `core.config.document_store.DocumentDirectoryStore`：线程内互斥、版本标记和
  跨文档事务恢复的 JSON 文档目录；插件通过初始化钩子实现自己的旧数据迁移。
- `workflows.ports`：工作流实现使用的场景自动化与子流程引擎 Protocol；插件端
  Protocol 组合这些能力并补充领域常量和状态。
- `ui.widgets.layout_helpers`、`ui.widgets.presentation`：配置布局、主题判断和轻量展示组件。

`core.app_events.AppEvent` 是无 GUI 依赖的公共事件信封；领域主题由插件自己的
`core/events.py` 声明，Qt 路由与去抖仍留在插件 UI。

用户资料的 `User.extra_fields` 保留公共模型未解释的顶层扩展字段。燕云的
`config/analysis_settings.py` 负责按方案 ID 读写毕业率设置；原用户文件位置和
`graduation_analysis` 字段不变，不迁移、不维护另一份数据。公共资料编辑必须保留这些字段。

手机同步的公共数据库只有 Profile 与日常执行历史。插件通过
`offline_database_files`（v2 为 `ctx.offline.add_database_files`）声明额外的
session 内 SQLite，由公共同步器做 backup 与完整性检查。调律历史不走这条：
燕云用 `history_channels`（v2 为 `ctx.history.add_channels`）声明
`tuning_history.db`。公共层不根据调律等领域名称决定需要哪些数据库。

公共模块不直接导入具体业务插件；组合根通过通用注册接口装配声明。
装备、调律、地图等业务步骤及失败语义仍由插件定义；
仅因代码位于插件的 `core` 目录，不构成迁入公共层的理由。

## 开发新插件

### 1. 创建插件目录

```bash
mkdir -p src/lvjiang/apps/mygame     # 内置插件
mkdir -p plugins/mygame              # 或：外置插件（默认目录）
touch src/lvjiang/apps/mygame/__init__.py
```

### 2. 加载插件

插件分三级，宿主主动发现前两级：

| 级别 | 位置 | 加载方式 | 公开发布包 |
|---|---|---|---|
| 内置 | `src/lvjiang/apps/<name>/` | 目录扫描 | 随包携带 |
| 外置默认 | `plugins/<name>/`、`plugins/<name>.zip` | 目录扫描；压缩包展开后挂载 | 打包时目录存在才携带 |
| 外置任意 | 任意目录 | `-reg <name>@<path>` 显式声明 | 不携带 |

宿主先读目录或压缩包里的 `plugin.toml`，没有清单时才把「子目录 + 导出 `hooks` 的
`__init__.py`」或「`<name>.zip`」当成旧式插件。名称必须是合法 Python 标识符
（因此用 `yysls_premium` 而非 `yysls-premium`），非法名称只记 warning 跳过，不影响
其它插件与主程序启动。压缩包的插件名取文件名主干，与目录插件同名时目录优先，因此
分发时一个插件一个包即可，多个插件互不影响。

本地 `dev.sh` / `dev.bat` 与主程序一致：不传 `-reg` 就是纯通用模式，`--all`
交给宿主扫描内置根与 `plugins/` 默认目录，不在这里维护名册。

### 3. 写出清单和入口

```toml
# src/lvjiang/apps/mygame/plugin.toml
schema_version = 1
id = "mygame"
name = "我的游戏"
version = "1.0.0"
plugin_api = 2
min_host_version = "0.16.0"
environments = ["desktop", "headless", "ondevice"]

[entrypoints]
core = "lvjiang.apps.mygame.plugin:register_core"
ui = "lvjiang.apps.mygame.plugin:register_ui"
```

```python
# src/lvjiang/apps/mygame/plugin.py
from lvjiang.runtime.plugins import PluginContext, PluginUIContext, TabContribution, WindowBranding


def _build_auto_tab(host):
    from .ui.auto_tab import AutoTab   # 函数体内延迟 import，避免插件 import 触发 PyQt6
    return AutoTab(host)


def register_core(ctx: PluginContext) -> None:
    ctx.recognizers.register(MyGameRecognizer)
    ctx.workflows.register(
        "auto_farm",
        "lvjiang.apps.mygame.workflows.implementations.auto_farm.AutoFarmWorkflow",
    )
    ctx.builtins.register_module("lvjiang.apps.mygame.workflows.builtins.items")


def register_ui(ui: PluginUIContext) -> None:
    ui.set_branding(WindowBranding(title="律匠 - 我的游戏自动化工具", priority=0))
    ui.add_left_tab(TabContribution(id="mygame.auto", label="自动化", builder=_build_auto_tab))
```

没有 `plugin.toml` 的旧插件仍在 `__init__.py` 导出 `hooks = AppHooks(...)`。宿主只在发现不到清单时走这条路径，字段见上面的兼容声明表。

### 4. 添加识别器（可选）

```python
# src/lvjiang/apps/mygame/core/recognizer.py
from lvjiang.core.recognizers._registry import Recognizer

class MyGameRecognizer:
    name = "mygame_recognizer"
    
    def recognize(self, image: np.ndarray, **kwargs) -> dict:
        # 实现识别逻辑
        return result
```

### 5. 添加内置函数（可选）

```python
# src/lvjiang/apps/mygame/workflows/builtins/items.py
from lvjiang.workflows.builtins._registry import builtin_func

@builtin_func("get_item_name")
def _get_item_name(_engine, item_id: str) -> str:
    """根据物品 ID 获取名称"""
    return ITEMS.get(item_id, "未知物品")
```

函数名在全局命名空间里唯一：与内置函数或其他插件重名会在加载阶段直接报错（不静默覆盖），
首参命名为 `_engine` 时自动注入引擎实例。

### 6. 添加复杂工作流（可选）

```python
# src/lvjiang/apps/mygame/workflows/implementations/auto_farm.py
from lvjiang.workflows.base import BaseWorkflow

class AutoFarmWorkflow(BaseWorkflow):
    """自动 farming 工作流"""
    
    def execute(self, **params):
        # 实现工作流逻辑
        pass
```

## 插件测试与门禁

插件代码的回归网分三层，新增插件时按这三层补齐：

| 层 | 位置 | 保护什么 |
|---|---|---|
| 发现与加载 | `tests/core/test_plugin_discovery.py` | 内置名册由 `pkgutil.iter_modules` 列举 apps 子包、与源码目录一致（宿主不写死插件名）、三级扫描、"子目录 + `__init__.py`"与 `<name>.zip` 识别、压缩包展开缓存与目录优先、非法名称只跳过、`-reg NAME@PATH` 挂载、`--all-plugins` 去重追加 |
| 无 Qt 契约 | `tests/core/test_plugin_contracts.py` | 公共插件契约（`AppEvent`、`PluginRuntimePort`、`ProfileProcessor` 等）在屏蔽 PyQt6 的子进程里仍能 import；插件碰到的公共层不得偷偷依赖 Qt |
| 领域行为 | `tests/yysls/`、外置插件自己的 `tests/` | 装备解析、调律规则、采集流程等业务契约 |

跑法与全局约束：

- 统一 `QT_QPA_PLATFORM=offscreen`；不要指望人工点对话框，模态弹窗在测试里一律被换成
  立即抛错。
- 测试进程装了写门禁（`tests/config_write_guard.py`）：任何对仓库真实 `config/` 的写入都会
  失败。插件测试必须把配置、数据库、session 全指向 `tmp_path`，绝不写真实
  `config/session`、`config/local` 或用户数据库。
- 外置插件在主仓库根执行：
  `QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest plugins/<name>/tests`。
- 改完插件目录或插件发现逻辑，至少跑 `tests/core/test_plugin_discovery.py`；
  改配置声明跑 `python scripts/ci/add_content_version.py --check`。
- 打包侧另行校验插件清单与对应 `local` 资源是否随包（见 `plugins/README.md`）。

## 注册机制

配置策略由组合根显式装配：桌面在恢复在线配置前调用
`load_config_policies(app_specs)`，手机在声明 app 组合和应用配置时调用同一入口。
这个轻量入口不执行启动回调、不注入 UI。有清单时调用 `entrypoints.config_policy`；
没有清单时导入 `config_policy_modules`。底层 resolver、修订索引和运行快照只消费
登记结果，不自行发现或加载插件。

### 完整插件注册

`register_core` 提交后，宿主把缓冲里的贡献写入公共注册表：

1. **识别器**：调用 `lvjiang.core.recognizers.register_recognizer()` 注册
2. **工作流**：调用 `lvjiang.workflows.implementations.register_workflow()` 注册
3. **内置函数**：导入声明的模块，触发 `@builtin_func` 装饰器注册
4. **UI 扩展**：`register_ui` 收集的页签与菜单由通用 MainWindow 构建时消费
   （多插件叠加；显式 `-reg` 是初始顺序，`requires` / `after` 再做拓扑，页签另按 `order`）

没有清单的插件由 `register_hooks` 写入同一套注册表。

## 插件参与离线包与同步的声明面

手机端的配置下发、数据库同步与历史回传都由公共层执行，**公共层不认识任何插件领域词汇**。
插件只声明"我这里有什么"，具体是哪些文件、哪些表由公共同步器决定怎么搬：

`system` / `local` 里的配置文件按层下发。顶层 `layouts/`、`references/` 按所选方案过滤，其余文件不靠插件通配符挑选，也不存在 `offline_configuration_patterns`。插件要额外声明的是下面这几项：

| 字段 | 路径基准 | 公共层怎么用 |
|---|---|---|
| `offline_session_files` | 相对 `session` | 追加会话级文件（函数形式，便于按当前状态决定）；下载安装时同样按白名单处理 |
| `offline_database_files` | `session` 内的文件名 | 公共同步器对 SQLite 统一做 backup、安装时按包内实际数据库检查完整性；**不按"调律"等领域名称猜需要哪些库** |
| `sync_document_modules` | Python 模块路径 | 导入即注册插件用户文档的 kind 与后缀（如出装 `.loadouts.json`），账号服务文档通道据此识别 |
| `history_channels` | 函数，返回 `HistoryChannel` 元组 | 手机历史独立回传（如调律历史）：这些库**不属于配置下发**，走自己的通道 |
| `configuration_reload_callbacks` | 回调列表 | 手机装完外部完整配置快照后调用，让插件清掉自己的只读缓存；**不重注册 UI、不执行任务** |

两条纪律：

- 声明面只描述"文件/表属于谁"，不要在公共层加领域分支；反过来，插件也不该自己
  复制一套打包或同步逻辑。
- 新增数据库必须同时确认它属于哪一类：配置下发（`offline_*`）、历史回传
  （`history_channels`），还是都不参与。漏声明不会报错，表现是手机上就是缺这份数据。

## 设计决策

1. **单包 + 插件**：`src/lvjiang` 是唯一 Python 包；内置插件与引擎同仓库，
   外置插件以独立仓库检出到 `plugins/`，不进公开发布
2. **显式加载**：`-reg` 逐个显式注册，只有 `--all-plugins` 才按目录扫描加载全部，
   避免自动发现带来的意外加载
3. **全局 config/data**：所有插件共用一份配置，插件资源按 app 名命名空间
4. **清单入口**：`plugin.toml` 声明身份、兼容范围和三阶段入口；没有清单时才用
   `AppHooks`。两种路径都是声明扩展点，不覆盖通用代码
5. **注入式 UI**：插件只能注入 Tab/菜单，不能替换主窗口类，保证多插件共存
6. **插件即数据目录**：外置插件不打进可执行文件，放在 exe 旁 `plugins/` 即被发现，
   新增插件无需重新打包；`plugins/<name>.zip` 是同一条约定的分发形态，一个插件一个
   压缩包，装与卸都只动那一个文件

## 现有插件

### 燕云十六声（yysls）

- **路径**：`src/lvjiang/apps/yysls/`（内置，`plugin.toml` 的 `plugin_api = 2`）
- **入口**：`plugin.py` 的 `register_core` / `register_ui`
- **功能**：装备词条解析、评分规则、自动调律、材料识别
- **工作流**：`auto_tuning`（自动调律）
- **内置函数**：`to_equipment`、`check_scroll`、`scroll_advance` 等

### 燕云剧情（yysls_story）

- **路径**：`src/lvjiang/apps/yysls_story/`（内置，`plugin.toml` 的 `plugin_api = 2`）
- **依赖**：清单 `requires = ["yysls"]`。显式单独加载或排在 `yysls` 之前会在
  计划阶段报错；菜单入口「自动剧情」由本插件注入 `yysls` 创建的「燕云」菜单
- **功能**：剧情选项文案库（`story_options`/`story_pick`/`story_learn` 内置
  函数 + 匹配算法 + 文案编辑对话框）；配置目录 `yysls/auto_plot/`，
  content_version 由 `entrypoints.config_policy` 登记
- **数据迁移**：`register_core` 里的 `ctx.lifecycle.on_startup` 把旧的
  `tools/auto_plot/` 文案库搬进 `yysls/auto_plot/`（同名保留新文件，搬完源消失，天然幂等）

外置插件（如会员功能）检出到 `plugins/<name>/`，形态与内置插件相同；公开发布
的安装包只携带内置插件，外置插件由开发者放在 exe 旁的 `plugins/` 下。

## 相关实现边界

- [插件与宿主运行边界](../../02-decisions/04-platform/22-plugin-runtime.md)：`PluginRuntimePort`
  的契约与线程约束（需求侧）
- [插件领域数据归属](../../02-decisions/04-platform/21-plugin-data.md)：插件数据与公共
  Profile / 同步的边界（需求侧）
- [配置策略装配](../../02-decisions/04-platform/24-config-policy-bootstrap.md)：
  `config_policy_modules` 的 bootstrap 顺序与门禁
- [配置分层：system / local](../../../40-reference/01-config/02-config-layering.md)：插件声明自己的合并策略与受保护列表
- [DSL 模块化与内置函数](../../../40-reference/02-dsl/07-subworkflows.md)：`@builtin_func` 注册、
  重名拒绝与 `_engine` 注入
- [插件国际化](../05-platform/08-i18n.md)：`config/i18n/apps/<app>/<lang>.yaml` 与
  `load_app_i18n`
- [公共后台服务](../05-platform/11-background-services.md)
- [游戏配置加载与查询](../03-models/01-equipment-models.md#游戏配置加载与查询)
- [布局实现职责](../07-scene/02-scene-layout-editing.md#布局实现职责)
- [最优组合页面](../02-graduation/08-scoring-layer.md#最优组合页面边界)
