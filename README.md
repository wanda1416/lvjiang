**简体中文** | [English](README.en.md)

# 律匠（lvjiang）

> 通用视觉 RPA 引擎 + 插件架构

律匠是一个基于计算机视觉的桌面自动化工具，采用「通用引擎 + 插件」架构。通过桌面窗口的截图识别、OCR 与模拟点击，自动完成各类繁琐的操作流程。工具支持 **PC 端**（Windows 为主、macOS 支持 ADB 模式）与 **Android 手机端**（律匠 APK 独立执行）。**不读取内存、不注入游戏进程、不上传你的游戏数据**，规避反作弊风险。

当前已内置《燕云十六声》装备调律插件，可通过插件机制扩展至更多游戏/场景。

> **当前状态**：支持直接操作游戏 PC 端窗口（含后台截图），也支持通过 **手机投屏**、**Android 模拟器** 或 **ADB** 操作安卓端，以及安装律匠 APK 在手机上独立执行。直接操作端游窗口时，请以管理员身份启动律匠。

<p align="left">
  <img alt="Python" src="https://img.shields.io/badge/Python-3.11%E2%80%933.12-blue">
  <img alt="GUI" src="https://img.shields.io/badge/GUI-PyQt6-41CD52">
  <img alt="Platform" src="https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Android-0078D6">
  <img alt="License" src="https://img.shields.io/badge/License-PolyForm_Noncommercial_1.0.0-0099cc">
</p>

> 📖 **快速入口**：[快速开始](docs/60-guide/04-desktop/01-quick-start.md) | [用户手册](docs/60-guide/README.md) | [🧩 插件中心与挂载点速查](docs/90-plugins/README.md) | [插件开发指南](docs/90-plugins/01-development-guide.md)

---

## ✨ 功能特性

### 通用特性

- **双输入后端**：支持「窗口模式」（捕捉任意 PC 窗口：游戏窗口化、手机投屏、模拟器；可选择前台 SendInput、后台 PostMessage 或后台截图 Graphics Capture）与「ADB 模式」（screencap / scrcpy 视频流截图 + 触控注入 / 设备端代理通道）两种模式。画面流断开后进入等待恢复而不是拿着最后一帧继续识别和点击。
- **开箱即用的连接方案**：内置「手游 / 端游 / 手游投屏」三个预置方案，把图库、环境、布局这三项必须配套的配置绑成一个整体，按运行方式选一次即可；连接方式与方案不匹配时直接拦下执行，避免坐标整体偏移却不报错。
- **视觉识别流水线**：`mss` / scrcpy 截图 → RapidOCR（ONNX）文字识别 → 结构化解析 → 品阶与数值评分。
- **声明式场景与布局**：以 YAML 定义游戏界面的 Scene / Area / Point / Region，配合内置可视化编辑器标注坐标，分辨率自适应缩放；提供图库管理（参考图 / 分组 / 模板匹配）与大地图管理（地域目录 / 探查底图拼接）。
- **工作流 DSL 引擎**：自研 `.wf` 领域特定语言，支持变量、条件、循环、子工作流调用与内置函数，把「扫描 → 识别 → 决策 → 点击」编排成可复用流程。内置 CoordRef 坐标类型体系，支持坐标向量运算；支持 `full by` 全量匹配与短路匹配双模式、panel 范围索引、工作流暂停/恢复。配套脚本工作台（可视化编排、取点取色、单步调试、内置函数浏览）与宏录制、图色原语、脚本分组。
- **命令行执行入口**：`lvjiang-cli`（源码环境用 `python -m lvjiang`）不开界面即可列出脚本、查看参数并执行任务，与 GUI 共用同一套引擎、配置快照与用户锁，适合计划任务与外部编排。
- **拟人化输入**：点击前后随机延迟、坐标随机偏移、区域中心抖动，降低机械化特征。
- **插件化游戏支持**：游戏专属能力以插件形式挂载（内置燕云插件：装备管理、评分、调律、材料识别、毕业率、出装搭配、智能调律、剧情选项文案库等），宿主通用引擎不认识任何具体游戏。
- **账户与多端同步**：登录账户后可把角色名册、文档与玩家档案总览同步到云端，按「初始同步 + 增量对账」只拉云端变化、只推本地改动；手机上可选择与云端对等同步或继续使用 PC 下发的离线包。不登录、不同步时全部数据只留在本机。
- **i18n 国际化**：核心模块 `tr()` 全覆盖，界面语言 12 种（简体中文、繁體中文、English、日本語、한국어、Deutsch、Français、Español、Português、Русский、ไทย、Tiếng Việt），可跟随系统语言，也可在设置里手动切换。
- **编辑器辅助**：随仓提供 VS Code 扩展（`editors/vscode/lvjiang-wf`），为 `.wf` 提供语法高亮、补全、跳转定义与跨文件诊断；编辑辅助只读，不会替你保存或运行脚本。

### 燕云十六声插件

- **装备数据管理**：玩家档案（SQLite）与装备池，已穿戴 / 背包装备扫描、OCR 词条解析、指纹去重，支持真实 / 模拟装备的穿戴、卸下、复制校正与导出。
- **自动调律**：背包滚动遍历 + fps 数据完整性校验，批量筛选与精调；调律历史与实时总览，支持承音 / 转律 / 双定音模型，并提供装备养成材料（传律石）估算。
- **毕业率分析**：角色基础属性反推与战斗属性聚合，真实 DPS 与毕业率；最优组合 Top 10 搜索（智能剪枝）、出装搭配模拟计算器、技能轴查看、词条收益率与培养 / 转律建议。
- **智能调律（外部 Agent）**：通过 MCP 接入外部 Agent（如 WorkBuddy、QoderWork），分析培养与组合、生成全新调律方案并一键启动。
- **备战方案管理**：草稿编辑与显式保存，按流派规则预筛无效候选。
- **日常任务工作流**：江湖号令、不肝商店、每日签到等日常任务编排。
- **剧情选项文案库**：「燕云 → 自动剧情」维护剧情选项文案，任务运行时按 OCR 相似度自动选择匹配的答案，附带可直接调度的跳过剧情工作流。

### 移动应用（燕云插件专属）

- **手机端独立执行**：律匠 APK 内置 Material 3 四区工作台（工作台 / 任务 / 用户 / 设置），无需 PC 即可在手机上执行单任务与批量任务。
- **手机批量与无人值守**：按配置组勾选任务、用户与单元，支持拖动排序、轮数与无人值守；暂停、继续、结束控制整批。
- **PC ↔ 手机同步**：下发配置（可保留手机任务参数与批量配置），手机任务历史、调律历史、日志与结果单向回传 PC。
- **悬浮控制**：悬浮球三态（logo / 播放 / 暂停），单击直接启动、暂停任务，支持贴边吸附收起，无需切回律匠。

---

## 🧩 插件模式（Plugins 架构）

律匠以 **「通用视觉 RPA 引擎 + 插件」** 为核心形态：宿主负责截图、OCR、输入、场景/布局、DSL 引擎、同步与通用 GUI，**不写死任何具体游戏或垂直工具逻辑**；所有业务能力均通过根目录的 `plugin.toml` 声明并按「配置策略 → 核心能力（零 Qt）→ 桌面 UI」三阶段挂载到 `PluginHost`。

- **三级发现与按需加载**：支持内置插件（`src/lvjiang/apps/<name>/`）、外置默认目录与压缩包/受管槽位（`plugins/<name>/`、`<name>.zip`、`plugins/installed/`），以及任意本地路径显式挂载（`-reg name@path`）。
- **图形化插件管理**：主窗口「插件管理」支持「已安装」「插件中心（Public / Member 分层）」与「第三方 Git 仓库（支持分支切换与静态扫描）」，新下载插件默认不启用，由用户勾选生效。
- **清晰的版本与能力门禁**：统一以宿主 **`0.16.2`**（`plugin_api = 2`）作为插件基线；**`0.16.3`** 开发预览版新增配置/脚本双管线变更监听（`asset_mutation`）、配置层安全直写（`config_raw_write`）与「工具」菜单稳定标识（`tools_menu`），插件可通过 `min_host_version` 与 `[required_capabilities]` 声明强依赖。

> 完整挂载点与最低宿主版本速查表、开发指南及分发规范见 **[`docs/90-plugins/`](docs/90-plugins/README.md)**（[开发指南](docs/90-plugins/01-development-guide.md) · [清单与挂载点契约](docs/90-plugins/02-manifest-and-hooks.md) · [分发与第三方 Git 源](docs/90-plugins/03-distribution-and-git.md)）。

---

## 🧱 技术架构

```
PC 端游窗口 / 手机运行游戏
    ↓ 直接捕捉 / 投屏（视频流 + 反向控制）/ ADB / 设备端代理
PC 端游戏或投屏窗口 / ADB 连接 / 手机律匠 APK
    ↓ 截图
律匠：截屏 → OCR 识别 → 词条解析 → 规则评分 → 决策 → 模拟点击
    ↓ 点击事件经窗口输入 / 投屏协议 / ADB / 无障碍手势投递
PC 端或手机端执行操作
```

| 层 | 模块 | 职责 |
|----|------|------|
| 捕获 / 输入 | `src/lvjiang/core/input/capture_base.py`、`core/desktop/`、`core/android/` | 截图与点击的统一抽象，桌面窗口（含后台截图）与 ADB / scrcpy / 设备端代理后端 |
| OCR | `src/lvjiang/core/ocr/engine.py` | RapidOCR（ONNX Runtime）文字识别封装 |
| 场景 / 布局 | `src/lvjiang/core/scene/`、`core/layout/manager.py` | 声明式界面模型加载、坐标换算、区域对齐 |
| 识别器 | `src/lvjiang/core/recognizers/` | 可插拔识别器（OCR / 模板匹配 / 颜色特征 / 参考图） |
| 配置管理 | `src/lvjiang/core/config/` | 应用配置、会话管理、用户数据、工作流配置加载与合并、在线配置安装 |
| 工作流 | `src/lvjiang/workflows/` | `.wf` DSL 语法解析（grammar/）、执行引擎（engine/）、通用内置函数（builtins/） |
| 命令行 | `src/lvjiang/runtime/task_cli.py` | 不开界面的 `--list` / `--exec` 入口，与 GUI 共用引擎、配置快照与用户锁 |
| 账户 / 同步 | `src/lvjiang/core/account/`、`core/sync/` | 账户身份与登录态；定义、用户、文档与总览账本的初始同步与增量对账 |
| 智能调律 | `src/lvjiang/core/ai/`（含 `agent_*.py`） | 外部 Agent 接入（MCP）、文档发现与业务操作契约 |
| 匿名统计 | `src/lvjiang/core/telemetry/` | 匿名调律数据收集、字段白名单校验与传输 |
| 国际化 | `src/lvjiang/i18n/`、`config/i18n/` | `tr()` 运行时翻译、12 种语言表与 Qt 标准对话框翻译装载 |
| 界面 | `src/lvjiang/ui/` | PyQt6 通用主窗口、场景编辑器、识别测试、脚本工作台、批量、移动设备、账户与运行控制 |
| 插件宿主 | `src/lvjiang/runtime/plugins/` | `plugin.toml` 清单解析、版本与能力门禁（`0.16.2` 基线 / `0.16.3` 预览）、三阶段装配容器 `PluginHost` 与第三方 Git 源 |
| 插件 | `src/lvjiang/apps/<name>/`、`plugins/<name>/` | 内置与外置插件（按 `plugin.toml` 挂载识别器、工作流、配置策略、变更钩子与 UI Tab/菜单） |
| 燕云插件 | `src/lvjiang/apps/yysls/` | 装备管理、评分、调律、材料识别、毕业率、出装搭配、智能调律、专属 UI（config/ + core/ + workflows/ + sync/ + ui/） |
| 燕云剧情插件 | `src/lvjiang/apps/yysls_story/` | 剧情选项文案库匹配、`story_*` 内置函数与文案编辑对话框（依赖 yysls，入口在「燕云」菜单） |
| 设备端 | `src/lvjiang/runtime/ondevice/`、`android/` | 安卓独立执行端：无障碍截图/手势桥接、rapidocr 设备端适配、Kotlin 宿主工程 |

更多细节见 [插件中心](docs/90-plugins/README.md)、[架构文档](docs/30-design/01-architecture/README.md) 与 [DSL 语法文档](docs/40-reference/02-dsl/README.md)。

---

## 🖼️ 界面预览

主窗口：日常任务与备战方案（装备属性、模拟装备与毕业率总览）：

![主窗口：日常与备战方案](docs/assets/screenshots/main-battle-prep.png)

批量任务与用户总览（多角色进度与档案数据一览）：

![批量任务与用户总览](docs/assets/screenshots/main-batch-overview.png)

> 游戏配置、调律配置与毕业率分析等界面见 [用户指南](docs/60-guide/README.md)。截图中的用户（角色名）与设备信息均已做打码处理。

---

## 📂 目录结构

```
lvjiang/
├── src/lvjiang/               # 通用视觉 RPA 引擎（src-layout，唯一可导入包）
│   ├── __main__.py            # 启动入口（python -m lvjiang [-reg <plugin> | --list | --exec]）
│   ├── app.py                 # QApplication 入口
│   ├── _version.py            # 版本号
│   ├── core/                  # 截图 / 输入 / OCR / 场景 / 布局 / 坐标类型
│   │   ├── input/            # 截图与输入抽象、按键名、输入轨迹、时间线、宏/录屏采集
│   │   ├── config/            # 配置加载与会话管理（app.yaml / session / 用户 / 工作流 / 在线配置）
│   │   ├── desktop/           # 桌面投屏窗口后端（截图 + SendInput / PostMessage 点击）
│   │   ├── android/           # ADB / scrcpy 后端
│   │   ├── ondevice/          # 设备端（Chaquopy）无障碍截图/输入与 OCR 适配
│   │   ├── recognizers/       # 可插拔识别器插件包（OCR / 模板 / 颜色 / 参考图）
│   │   ├── account/           # 账户身份与登录态
│   │   ├── sync/              # 云端对等同步（定义 / 用户 / 文档 / 增量对账）
│   │   ├── ai/                # 智能调律：外部 Agent 接入（MCP）与契约
│   │   ├── telemetry/         # 匿名调律数据收集与传输
│   │   ├── license/           # 功能激活与授权
│   │   ├── profile/           # 玩家档案
│   │   ├── task_cli.py        # 命令行 list / exec 入口
│   │   ├── scene/                   # 声明式场景模型加载、注册表与流转
│   │   ├── layout/                  # 布局索引与坐标换算、坐标类型、地图、屏幕标定
│   │   ├── reference_db.py          # 参考图库管理
│   │   ├── platforms.py             # 跨平台统一收口
│   │   └── crash_handler.py         # 崩溃日志收集
│   ├── workflows/             # 工作流 DSL 语法、引擎与通用内置函数
│   │   ├── grammar/           # .wf 语法定义（Lark）与解析器
│   │   ├── engine/            # 执行引擎（控制流 / 数据操作 / 面板识别）
│   │   ├── base/              # DSL 原语基类（识别 / 坐标 / 面板 / 动作）
│   │   ├── builtins/          # 通用内置函数（算术 / 字符串 / 系统）
│   │   └── implementations/   # 插件级工作流实现（背包遍历 / 调律）
│   ├── i18n/                  # 国际化运行时
│   ├── runtime/               # 运行期宿主与编排
│   │   ├── plugins/           # 插件系统宿主：plugin.toml 解析、能力版本门禁、PluginHost、Git 源与分发索引
│   │   ├── ondevice/          # 设备端运行桥接与离线包同步
│   │   └── task_cli.py        # 命令行 list / exec 入口
│   ├── ui/                    # PyQt6 通用图形界面
│   │   ├── scene_editor/      # 场景编辑器（坐标标注 / 区域绘制）
│   │   ├── reference/         # 参考图库管理 UI
│   │   ├── reference_manager/ # 参考图库管理
│   │   ├── batch/             # 批量运行面板
│   │   ├── background/        # 后台任务：在线配置更新与匿名统计上传
│   │   ├── main/              # 主窗口本体与各功能混入（运行控制 / 窗口操作 / 菜单 / 托盘）
│   │   ├── scripts/           # 脚本工作台（编排、取点取色、单步调试）
│   │   ├── macros/            # 宏录制
│   │   ├── map_manager/       # 大地图管理（地域目录 / 底图拼接）
│   │   ├── mobile/            # 手机端同步与设备工具
│   │   ├── profile/           # 用户 / 档案 UI
│   │   ├── ocr/               # 图像识别对话框与画布
│   │   └── notices/           # 公告 / 更新 / 关于 / 反馈
│   └── apps/                  # 内置插件（各插件均以根目录 plugin.toml 声明挂载点）
│       ├── yysls/             # 燕云十六声插件
│           ├── config/        # 配置管理（manager / profile / 毕业率会话 / 玩法）
│           ├── core/          # 核心业务逻辑
│           │   ├── agent/         # 智能调律
│           │   ├── attr_model/    # 战斗属性模型
│           │   ├── combat/        # 战斗属性与装备模型
│           │   ├── damage/        # 木桩测伤 / DPS
│           │   ├── equip_parser/  # 装备词条解析（含定音词条）
│           │   ├── evaluator/     # 评分规则引擎
│           │   ├── graduation/    # 毕业率计算（Excel 公式 → Python）
│           │   ├── loadout/       # 出装搭配
│           │   ├── profile_engine/ # Profile 持久化与再生数学
│           │   ├── recognizer/    # 材料识别
│           │   ├── role_attr_parser/ # 角色面板属性解析
│           │   ├── tuning_history/ # 调律历史
│           │   └── tuning_rules/  # 调律规则解析与判定
│           ├── workflows/     # 燕云专属工作流与内置函数
│           │   ├── builtins/      # 背包 / 装备 / Profile 专属函数
│           │   └── implementations/ # 自动调律 / 背包遍历实现
│           ├── sync/          # 燕云文档同步适配（配置组、玩法、剧本等文档）
│           ├── ondevice/      # 燕云设备端适配
│           ├── telemetry/     # 燕云调律数据收集 schema
│           └── ui/            # 燕云专属 UI Tab
│               ├── game_settings/ # 游戏规则配置面板
│               ├── loadout/       # 装备展示与方案面板
│               ├── tune_settings/ # 调律规则编辑面板
│               └── tuning/        # 调律管理、实时总览与历史详情
│   └── yysls_story/            # 燕云剧情插件（依赖 yysls：剧情文案库匹配 / 内置函数 / 编辑对话框）
├── plugins/                   # 外置插件目录（独立检出 / .zip / installed/ 受管槽位，公开仓库不含）
├── android/                   # 安卓独立执行端（Kotlin + Chaquopy 宿主工程）
├── config/
│   ├── system/                # 随版本发布的配置（在线配置与激活内容也安装到此）
│   │   ├── layouts/           # 布局（{key}.yaml 清单 + {key}/{分组}/{场景}.json 坐标 + _meta.json 顺序）
│   │   ├── scenes/            # 场景（{分组}.yaml 清单 + {分组}/{场景}.yaml 定义 + _meta.json 顺序）
│   │   ├── workflows/         # 工作流脚本（.wf）
│   │   ├── references/        # 参考图库（{空间}.yaml + 同名图片目录）
│   │   ├── templates/         # 预置模板
│   │   ├── yysls/             # 燕云插件专属配置（调律规则 / 玩法等）
│   │   ├── app.yaml           # 应用配置
│   │   └── ocr.yaml           # OCR 识别与文本规范化配置
│   ├── i18n/                  # 界面翻译表（12 种语言，随版本发布）
│   ├── updates/               # 在线配置更新包的下载归档与安装状态（运行期生成）
│   ├── local/                 # 用户覆盖配置（已 .gitignore）
│   └── session/               # 运行时会话数据
├── data/                      # 材料模板图、scrcpy-server、ADB / APK 等资源
├── docs/                      # 分层文档
├── editors/vscode/lvjiang-wf/ # .wf 语法高亮与语言服务的 VS Code 扩展
├── ops/                       # 匿名统计：stats-worker（服务端）与 stats-client（本地控制台）
├── packaging/                 # PyInstaller 打包配置与脚本
├── scripts/                   # 辅助脚本与手动测试
├── tests/                     # pytest 测试（按 core / ui / workflows / apps / yysls 分包）
├── dev.bat                    # Windows 快捷启动脚本
├── dev.sh                     # macOS 快捷启动脚本
└── pyproject.toml             # 项目元数据与依赖
```

---

## 🔧 环境要求

- **操作系统**：Windows（桌面窗口 / 后台截图模式依赖 Win32 API）、macOS 11+（ADB 模式；窗口模式尚未实现）或 Android 8.0+ 设备（安装律匠 APK）
- **Python**：3.11–3.12（3.11+ 才有 Windows 高精度 `time.sleep`，木桩测伤等精确计时依赖它；RapidOCR 1.4.4 要求 Python <3.13）
- **游戏侧**：《燕云十六声》，并满足以下任一运行方式：
  - **手机端**（手游）：通过 **投屏模式**（PC 端存在可截屏、且支持鼠标点击转发到手机的投屏窗口，以 vivo 自带投屏为参考，不绑定特定品牌）或 **ADB 模式**（手机开启 USB / 无线调试，可选启用 scrcpy 视频流）
  - **PC 端**（端游）：直接捕捉游戏窗口，支持前台 / 后台（PostMessage、后台截图）操作

---

## 🚀 安装

```powershell
# 1. 克隆仓库
git clone git@github.com:wanda1416/lvjiang.git
cd lvjiang

# 2. 创建并激活虚拟环境
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 3. 安装依赖（含开发依赖）
pip install -e ".[dev]"
```

项目亦支持 [uv](https://docs.astral.sh/uv/)：`uv sync` 即可按 `pyproject.toml` 与 `uv.lock` 安装。

核心依赖：`PyQt6`、`mss`、`pynput`、`rapidocr-onnxruntime`、`onnxruntime`、`PyYAML`、`lark`（DSL 解析器）、`loguru`、`av`（scrcpy 模式的 H.264 解码）、`openpyxl`（毕业率 Excel 公式）、`mcp`（智能调律）、`keyring`（授权令牌）、`cryptography`（授权码验签）、`httpx`（联网与同步）、`windows-capture`（Windows 后台截图）。

---

## ▶️ 使用

> 🧑‍💻 **首次使用？** 请参考 [用户指南](docs/60-guide/README.md)——从连接手机、启动程序到运行自动调律的完整步骤。

**Windows 用户** 可直接从 [Releases](https://github.com/wanda1416/lvjiang/releases) 下载最新发行包（免安装 zip 或安装程序 exe），解压/安装后运行 `lvjiang.exe` 即可，无需 Python 环境。**Android 用户** 可下载随版发布的律匠 APK 在手机上独立执行。

> 使用安装程序时建议选择「仅为当前用户安装」，不建议「为所有用户安装」，否则可能被安全软件拦截。

**源码运行**（macOS / Linux / 需要最新功能）：

```powershell
# 方式一：纯通用模式（场景编辑 + 识别测试）
python -m lvjiang

# 方式二：加载燕云插件（通用引擎 + 燕云装备调律）
python -m lvjiang -reg yysls

# 方式三：Windows 快捷脚本（自动设置 PYTHONPATH，不默认加载任何插件）
.\dev.bat                         # 纯通用模式
.\dev.bat -reg yysls              # 通用 + 内置燕云插件
.\dev.bat -reg yysls_premium      # 通用 + plugins/ 下的外置插件
.\dev.bat -reg foo@..\foo         # 通用 + 任意目录的外置插件（NAME@PATH）
.\dev.bat --all                   # 加载内置插件与 plugins/ 下的全部插件
.\dev.bat --all-plugins           # 同 --all
.\dev.bat --admin                 # 启动私有 admin 控制台（需 admin/ 检出）
.\dev.bat --stats                 # 启动 ops/stats-client 本地统计控制台
```

> src-layout 下 `lvjiang` 包位于 `src/` 内：已 `pip install -e .` 则直接可用；否则需先将 `src` 加入 `PYTHONPATH`（`dev.bat` 已处理）。

**命令行运行**（不开界面，适合计划任务与外部编排）：

```powershell
# 列出可运行的脚本
python -m lvjiang --list

# 查看某个脚本的参数定义
python -m lvjiang --list --id haoyun_lianji

# 运行一次（发行包里是 lvjiang-cli.exe，参数相同）
python -m lvjiang --exec --id haoyun_lianji --user 张三 --target adb --yes --json
```

> 完整参数、退出码与 JSON 输出见 [附录 D：命令行执行脚本](docs/60-guide/04-desktop/01-appendix-b-command-line.md)。

启动界面后进入 PyQt6 主窗口，基本流程：

1. **选择连接**：刷新并选择投屏窗口、PC 端游窗口，或连接 ADB 设备。
2. **选择方案**：顶部「方案」下拉框按运行方式选「手游」「端游」或「手游投屏」，图库 / 环境 / 布局随之自动配好。
3. **校准坐标**：在场景编辑器中标注 / 校验各界面区域（首次使用或游戏 UI 变动时）。
4. **管理装备**：扫描当前穿戴 / 背包装备，管理档案、评分、模拟装备与方案。
5. **分析与执行**：计算毕业率组合、出装搭配，或运行批量自动调律 / 智能调律。
6. **手机端（可选）**：下发配置到律匠 APK，在手机上独立执行或回传结果。

> 详细业务流程见 [用户指南](docs/60-guide/README.md) 与 [自动调律流程](docs/30-design/02-decisions/06-tuning/01-auto-tuning.md)。

---

## ⚙️ 配置

配置采用三层分离：系统默认 → 用户覆盖 → 运行时会话，读取恒为合并视图。开启「接收在线配置更新」后，官方修正与激活内容按修订索引累计安装到 `system`，`local` 仍然优先。

| 层 | 路径 | 内容 | 是否提交到代码仓库 |
|---|---|---|---|
| 系统默认 | `config/system/` | 场景 / 工作流（`.wf`）/ 布局 / 输入参数 / 预置连接方案 / 调律规则 / 参考图 | ✅ |
| 用户覆盖 | `config/local/` | 配置键级差异、用户脚本和其他本地实体；开发版还提供与外置插件配套的资源 | ❌ |
| 运行时会话 | `config/session/` | `session.json`（运行状态）、`interface.json`（当前用户 / 布局 / 方案等界面选择）、用户数据与锁文件 | ❌ |
| 更新归档 | `config/updates/` | 下载的在线配置更新包与安装状态，用于增量安装到 `system` 与回退 | ❌ |

任务结果与日志不在 `config/` 下：结果 JSON 在 `logs/output/`，任务 / 批量 / 调律日志分别在 `logs/daily/`、`logs/batch/`、`logs/tuning/`。界面翻译表是独立的一层资源（`config/i18n/`，12 种语言），随版本发布、不参与上述覆盖链。公开版不会自动上传 `config/local/` 或 `config/session/` 的内容。开发者可分别使用独立仓库同步开发版资源和运行数据；匿名安装标识始终不应进入仓库。律匠的联网行为见 [隐私说明](PRIVACY.md)。

`config/system/app.yaml` 示例（输入模拟 + 命名延迟参数）：

```yaml
input_simulation:
  before_click_wait: [0.1, 0.3]     # 点击前随机延迟（秒）
  after_click_wait: [0.1, 0.3]      # 点击后随机延迟（秒）
  mouse_move_duration: [0.5, 0.7]   # 鼠标移动耗时（秒）
  click_random_offset: 5            # 坐标随机偏移像素
  region_jitter_ratio: 0.25         # 区域中心抖动比例

delay_params:
  page_refresh:
    label:
      zh_CN: 页面刷新等待
      en_US: Page Refresh Wait
    range: [2.0, 3.0]
  scroll_settle:
    label:
      zh_CN: 滚动惯性等待
      en_US: Scroll Settle Wait
    range: [3.0, 4.0]
```

配置里的显示名使用 `zh_CN` / `en_US` 双语映射，未提供的语言回退到中文。工作流通过 `wait <key>`（DSL）/ `wait_delay(key)`（代码）按 key 引用命名延迟参数。

---

## 🧪 开发

```powershell
# 运行测试
pytest

# 运行单个测试文件（测试目录按 core / ui / workflows / apps / yysls 分包）
pytest tests/workflows/test_parser.py

# 静态检查
python -m ruff check src tests scripts
python -m mypy
```

测试基线要求干净：`pyproject.toml` 中已将未处理警告升级为错误（`filterwarnings = ["error"]`）。源码内的文本读写一律显式指定 UTF-8，不得依赖系统默认编码。

---

## 📚 文档

文档采用分层编号组织，索引见各目录 README：

| 目录 | 内容 |
|------|------|
| [`PRIVACY.md`](PRIVACY.md) | 隐私说明：联网行为、账户同步、匿名调律数据收集发出什么/不发出什么 |
| [`docs/`](docs/README.md) | 完整文档中心与按读者导航 |
| [`docs/90-plugins/`](docs/90-plugins/README.md) | **插件中心**：宿主挂载点与最低支持版本速查（`0.16.2` / `0.16.3`）、开发指南、装配契约与分发/Git 源 |
| [`docs/50-releases/`](docs/50-releases/README.md) | 发布记录与版本说明 |
| [`docs/60-guide/`](docs/60-guide/README.md) | 用户指南：连接、配置、运行、毕业率与手机端 |
| [`docs/70-agent/`](docs/70-agent/README.md) | 外部 Agent 接入、发现与业务操作契约 |
| [`docs/00-meta/`](docs/00-meta/README.md) | 元信息：路线图、待办、文档组织约定 |
| [`docs/10-domain/01-yysls/`](docs/10-domain/01-yysls/README.md) | 游戏机制事实层：装备系统、流派、伤害、调律 / 转律规则 |
| [`docs/20-plans/`](docs/20-plans/README.md) | 部分实现功能的计划与边界（原 20-requirements 分流） |
| [`docs/30-design/01-architecture/`](docs/30-design/01-architecture/README.md) | 技术架构：主窗口状态机、插件系统 |
| [`docs/30-design/01-architecture/models/`](docs/30-design/01-architecture/03-models/README.md) | 数据模型：装备模型、场景实现、会话与上下文 |
| [`docs/40-reference/02-dsl/`](docs/40-reference/02-dsl/README.md) | 工作流 DSL 语法规范 |
| [`docs/30-design/01-architecture/engine/`](docs/30-design/01-architecture/01-engine/README.md) | 引擎细节：截图与裁剪 |
| [`docs/30-design/01-architecture/scene/`](docs/30-design/01-architecture/07-scene/README.md) | 场景 / 布局定义与编辑 |
| [`docs/30-design/01-architecture/workflows/`](docs/30-design/01-architecture/09-workflows/README.md) | 业务流程编排 |
| [`docs/30-design/01-architecture/graduation/`](docs/30-design/01-architecture/02-graduation/README.md) | 毕业率计算引擎 |
| [`docs/30-design/01-architecture/vision/`](docs/30-design/01-architecture/08-vision/README.md) | 视觉感知子系统：图色 / 模板匹配 / 坐标一致性 |
| [`docs/30-design/01-architecture/platform/`](docs/30-design/01-architecture/05-platform/README.md) | 平台与接入：设备端代理协议、匿名统计 |
| [`docs/30-design/01-architecture/runtime/`](docs/30-design/01-architecture/06-runtime/README.md) | 运行期能力：调律历史、地图管理、多目标并发、出装计算 |
| [`docs/40-development/`](docs/80-history/02-dev/README.md) | 开发日志：按月归档的重构 / 决策记录 |

---

## 🗺️ 路线图

项目按阶段演进：项目骨架 → 坐标校准 → POI 截取与 OCR → UI 状态检测 → 词条解析器 → 输入封装 → 工作流 DSL 与引擎 → 规则引擎配置化 → GUI 完善 → 安卓独立执行端 → 手机端批量与账户同步。当前待办见 [backlog](docs/20-plans/01-backlog.md)，平台计划见 [Android](docs/80-history/01-meta-archive/01-android-platform-progress.md) 与 [macOS](docs/20-plans/16-macos-support.md)；历史阶段快照见 [roadmap](docs/80-history/01-roadmap.md)（仅作存档，不代表当前范围）。

---

## 🤝 贡献

欢迎通过 Issue 与 Pull Request 参与改进。提交前请：

1. 保证 `pytest` 全部通过，代码改动至少运行 `ruff check`（涉及类型时运行 `mypy`）；
2. 遵循现有代码风格与文档分层约定；
3. 涉及新场景 / 工作流时，同步更新 `config/system/` 与对应文档，并递增受影响配置文件的 `content_version`。

---

## 💬 反馈与支持

欢迎通过以下方式反馈问题：

- **微信交流群**：主窗口「帮助 → 反馈与建议」中点击「扫码加群」
- **GitHub Issue**：[github.com/wanda1416/lvjiang/issues](https://github.com/wanda1416/lvjiang/issues)
- **提交规范**：[常见问题与反馈](docs/60-guide/04-desktop/09-faq-and-feedback.md)

**反馈范围说明：**

| 可以帮你的 | 超出能力范围的 |
|-----------|--------------|
| Bug 报告（附带日志/截图） | 一对一使用教学 |
| 功能建议与需求 | 远程协助配置环境 |
| 文档内容过时或无法实操 | 逐个步骤指导操作 |

作者精力有限，无法提供一对一使用教学。[用户指南](docs/60-guide/README.md)和交流群已覆盖绝大多数使用场景，遇到问题请先查阅文档或在群内讨论。正式提交 Bug 时必须提供版本与运行环境、复现步骤、预期与实际结果、连续日志；识别或点击问题还需附截图或录屏。信息不足的问题在补齐前不会进入代码排查。

---

## ☕ 赞助作者

律匠免费使用、源码公开，功能与授权不因赞助而改变。如果它帮你省下了时间，可以自愿请作者喝杯咖啡：

<details>
<summary>微信 / 支付宝收款码（点击展开）</summary>

<p align="left">
  <img alt="微信收款码" src="docs/assets/support/wechat.png" width="220">
  <img alt="支付宝收款码" src="docs/assets/support/alipay.png" width="220">
</p>

</details>

赞助完全自愿：不换取功能、授权或优先支持，也不影响任何既有功能。也可以直接打开[赞助页面](https://lvjiang.wyxj.net/#/support)，或从主窗口「帮助 → 支持作者」查看。

---

## 🔒 数据与隐私

律匠只在少数情况下联网：查公告、查有没有新版本、同步在线配置（0.8.0 起）、功能激活与在线授权（0.15.0 起）、账户与多端同步（0.15.9 起，需你主动登录并点同步）、以及（0.7.0 起）收集匿名调律数据。

- 查公告、查新版本、同步在线配置**只下载不上传**：查公告和查新版本从第一个版本起就是如此；在线配置用来远程修复
  坐标偏移、调律规则这类跑偏问题，默认开启但可在「配置管理 → 网络与隐私」逐项关闭。
- 功能激活与在线授权用于验证授权码与获取激活内容，首次激活需联网；激活成功后可离线使用至到期。
- 账户与多端同步只在你登录后发生：登录后前台自动进行（约每分钟一轮，可随时暂停或退出登录停止），上传的是角色名册、同步文档与玩家档案总览账本，用于多端对等；手机端默认只拉不推。不登录时这些数据只留在本机。
- 匿名调律数据收集需要你在首次启动时明确同意，不同意就一条都不会发；同意之后也能随时在设置里关掉，并一键删除本地未上传的记录。
- 律匠**不主动上传**你的截图、日志、游戏账号或角色名，也不会上传 `config/` 目录里的任何内容；离开本机的游戏相关数据只有你同意后的匿名调律统计，字段白名单见隐私说明第 2 节。

完整说明见 [隐私说明](PRIVACY.md)。服务端代码同样公开：[`ops/stats-worker/`](ops/stats-worker/)

---

## ⚠️ 免责声明

本项目仅供学习与技术研究使用。使用自动化工具操作游戏可能违反相关游戏的用户协议，由此产生的账号封禁等一切后果由使用者自行承担。请在遵守当地法律法规及游戏服务条款的前提下使用，作者不对任何滥用行为负责。

---

## 📄 License

本项目采用 [PolyForm Noncommercial License 1.0.0](LICENSE) 协议发布。

- ✅ 允许：个人学习、研究、修改、非商业分发
- ❌ 禁止：任何形式的商业使用（包括内部商业用途、商业分发、商业服务等）
- 🚫 **不开放商业授权**：无论何种情况，均不允许商业使用，请勿联系作者申请

完整协议文本见 [LICENSE](LICENSE) 文件。

---

Copyright (c) 2026 律匠作者（lvjiang）
