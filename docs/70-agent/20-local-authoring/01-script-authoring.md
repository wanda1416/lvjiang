# 编写与校验 `.wf` 脚本

> 适用对象：为律匠编写游戏脚本的本机协作 Agent（非本体研发，无需读仓库根 `AGENTS.md`）。
> 所需能力：本机文件读写 + CLI（当前 MCP 尚未开放脚本读写）。若你同时拥有真机 ADB 权限并
> 开发限时活动/玩法脚本，读完本篇后再读 [活动任务：从实机勘查到可批量](02-activity-playbook.md)。

## 1. 交付物与三条不可破的边界

你要交付：

1. 一个或多个 `.wf` 脚本文件，写在 `config/local/workflows/<分类>/<名字>.wf`；
2. 一份给人看的说明：做了什么、怎么验证的、哪几件事需要人确认（格式见第 8 节）。

| # | 边界 | 为什么 |
|---|---|---|
| 1 | **只写 `config/local/workflows/`** | 不碰 `system`/`remote`（随包预置，仅开发模式下才直接改），不碰 `config/session` 里任何用户数据 |
| 2 | **覆盖同名预置脚本前必须明确告知用户**「此后不再收系统更新」 | `local` 是整文件影子：一旦存在同名文件，系统更新不再合并进来；想收回系统版本就删掉 local 那份 |
| 3 | **默认不执行脚本、不自造识别资产** | 需要新模板、新 Region、新参考图时报告「需要什么」，由用户在图库/场景编辑器里制作；执行由用户触发（用户明确授权实机勘查时见 [活动任务手册](02-activity-playbook.md)） |

目录约定：`activity/`、`daily/`、`subcall/` 只是人看的分类，能不能被调度取决于 `#%` 元数据的
`runnable` / `batchable`；子过程库放 `subcall/`、`lib/` 且**不写 `runnable`**；文件名不要以
`_` 开头（发现层将其当临时文件跳过，仅用于实验脚本）。

## 2. 动手前先查四类事实

读文件比猜便宜：**DSL 只认 key，不认中文名**。先查再写，一次写对：

| 你要知道的 | 去读 |
|---|---|
| 现有同类脚本的风格与结构 | `config/system/workflows/`（先看 `subcall/page_detection.wf` 与 `daily/` 完整流程） |
| 场景列表；Region 中文名、是否文本、是否可点 | `config/system/scenes/<分组>/<场景key>.yaml` |
| Region 在目标布局里的坐标、是否绑定模板 | `config/system/layouts/<布局>/<分组>/<场景key>.json` |
| `on group "…"` 分组名与模板录制尺寸 | `config/system/references/<空间>.yaml`、`config/system/templates/templates.yaml` |

## 3. 先选识别通道

| 要判断的东西 | 用什么 | 为什么 |
|---|---|---|
| 有稳定文字的标题、数量、按钮名、物品名 | `scan`（OCR） | 最便宜最稳；主力通道 |
| 纯图标：返回箭头、logo、锁、动作按钮 | `scan`/`find` + `by image` | 无文字可读，靠模板匹配 |
| 图标形状会变（同类不同材料） | `recognize` + `on group` | 形状不变量；模板匹配会挂 |
| 数量不定、位置会动的同色图标 | 图色函数（`find_icons` 等） | 一次找多个连通域，模板只返一个 |
| 位置固定的按钮/空白区 | 直接 `click [scene].[region]` | 不必为「有库」强加识别 |

**返回值形态是最大的坑**：`scan` / `recognize` 默认返回 **dict**（`{区域key: 文本}`，未命中 `{}`）；
写了 `by contains…` / `by image` / `by ...` 才返回 **str**（未命中 `""`）。要用 `if $x` 做真假判断，
必须用 `by` 形式。判断不出来的别猜，先 `screenshot` 看实际画面再选通道。

## 4. 最小骨架与惯用法

```wf
#% name: 判断是否在主页
#% runnable: true
#% batchable: false

# ─── is_on_main ──────────────────────────────────────────
# 是否在主界面。
#
# 参数：无
# 前置：客户端已运行。
# 后置：无副作用（只截图识别）。
# 返回：1=在主界面；0=不在。
def is_on_main()
    scan [game_main_page].[menu, huodong, wulinlu] as $found by contains_any ["菜单", "活动", "武林录"]
    if not $found -> return 0
    return 1
end
```

常用片段：

```wf
# A. OCR 判定 + 点击
scan [game_menu_page].[title, sub_title] as $title by contains "背包"
if $title
    click [game_menu_page].[bag_btn] after wait @page_refresh
end

# B. 模板定位后点击
find as $hit by image "common/back_button" where confidence >= 0.85
if $hit != "" -> click $hit

# C. 子过程复用
import "subcall/login.wf"
call $state = exit_to_login()
```

必须遵守的硬规则与惯用法：

1. `#%` 元数据**必须从第一行开始**，遇到第一个非 `#%` 行（含空行）即结束。
2. 块用 `end` 收尾：`if` / `for` / `loop` / `def` 都要。
3. 引用写 key：`[场景key].[区域key]`；变量先 `eval $x = …` 再读；取子过程结果 `call $r = 过程名(...)`。
4. 每个 `def` 前写注释块（参数 / 前置 / 后置 / 返回），纯判定过程返回 `1`/`0`（用 `to_flag(...)` 归一）。
5. 单行守卫优先用 `if not $x -> return 0`；判定与导航拆成不同过程，出问题才定位得到。

## 5. 元数据头（`#%`）

| 字段 | 必填 | 取值与校验 |
|---|---|---|
| `id` | 否 | 缺省用文件名；必须以 Unicode 字母开头，不含 `-`，新建时不能以 `_` 开头 |
| `name` | 是 | 展示名，中文短句 |
| `note` | 否 | 给用户看的说明文字，多行用 `\|-`，须排在 `parameters` 之前且块内无空行 |
| `runnable` | 可运行脚本必填 | `true` 才会出现在日常页 |
| `batchable` | 批量脚本必填 | `true` 才能进批量队列 |
| `batch_check` | 否 | 批量前置判定过程名，必须是**存在的过程** |
| `group` | 否 | 分组展示用字符串 |
| `env` | 否 | 仅在声明的环境出现；取值必须来自 `app.yaml` 的 `envs` |
| `parameters` | 否 | 外部参数列表，每项含 `name`/`label`/`type`/`default`/`options`/`env` |

参数 `type` 六选一：`number`（数字默认值）、`select`（`options` 支持 `{value, label}` 或标量列表）、
`bool`（`true`/`false`）、`text`（自由文本，多行用 YAML 块标量）、`checkgroup`（一组勾选项，禁止数字默认值）、
`list`（有序字符串列表，默认值为字符串列表，`options` 可选）。
参数联动用 `require` 声明依赖，不留到运行时判断。

## 6. 命令行预检循环（每条命令都真实可跑）

```bash
# ① 看现有脚本清单（id / name / env / batchable / source）
python -m lvjiang --list --json

# ② 写完做静态预检：不连设备、不需要游戏在跑
python -m lvjiang --exec --file config/local/workflows/xxx.wf --dry-run --json
```

- **判 `ok` 字段，不要判 `code`**：静态检查不通过返回 `code: 5`（与运行期错误同码），用法错误 `2`、环境缺失 `4`。
- `--dry-run` 走 `WorkflowEngine(...).validate_only(path)`，覆盖语法 + import 链 + 命名等待 + 布局引用，报错带 `文件:行号`。
- 预检需本机有可用执行用户，并按**目标布局**校验——默认 `android`，端游/投屏用 `--layout desktop`；
  桌面专属脚本若 `--dry-run` 报环境不匹配，改用 `WorkflowEngine(...).validate_only(path)` 并显式传 `run_env="desktop"`。
- 只过 `parse_file()` 不算过；静态预检通过也**不代表识别真能命中**（需要真机或场景编辑器预览）。
- 元数据门禁可额外跑 `pytest tests/workflows/test_workflow_metadata.py`。

## 7. 常见错误与改法

| 症状 | 根因 | 改法 |
|---|---|---|
| 日常页找不到脚本 | 没写 `runnable`/`batchable`，或文件名 `_` 开头 | 补元数据；去掉 `_` 前缀 |
| 元数据完全不生效 | `#%` 块不在第一行或中间有空行 | 移到第一行并保证连续 |
| `id` 报「必须 Unicode 字母」 | 数字开头、含 `-`、`_` 前缀 | 换合法 id 或省略 `id` |
| 报环境不匹配 | `env` 用了 `app.yaml` 未声明的 key | 改用已声明 key 或删掉 `env` |
| `batch_check` 报错 | 指向的过程不存在或未 import | 补 `def` 或 `import` |
| `if $x` 永远为假 | 默认形态返回 dict（`{}` 为假） | 改 `by ...` 形式拿字符串 |
| `validate_only` 报 Region/场景未绑定 | key 拼错或选错 `--layout` | 查布局 JSON 实际 key 并核对布局 |
| 运行期 `find: 模板 x 不存在` | 模板名错或未带分组前缀 | 用图库管理页实际名字（含分组前缀） |
| 换分辨率后静默不命中 | 模板未登记录制画布尺寸 | 在图库管理页确认「录制画布」，缺失则重截 |
| 改了 local 脚本收不到系统更新 | local 是整文件影子 | 需收回系统版时删掉 local 同名文件 |

## 8. 交付说明的固定格式

```markdown
## 做了什么
<一句话 + 文件路径>

## 验证结果
- `python -m lvjiang --exec --file … --dry-run --json` → `ok: true`（贴原始输出）

## 需要你确认 / 我做不到
- 识别是否真的命中（需要真机，或在场景编辑器里预览）
- 是否需要新截模板 / 新绑 Region / 新增参考图
```

**禁止表述**：「已验证可用」「测试通过」「跑过了」——除非真的连过设备执行过。静态预检通过只等于「语法与引用一致」。

## 9. DSL 细节去哪查（按需读，不必通读）

都在 [DSL 语法目录](../../40-reference/02-dsl/README.md)：

| 要写的东西 | 读哪一篇 |
|---|---|
| 词法、字面量、变量与表达式、引用模型 | `01-basics.md` |
| 场景 / 布局 / Area / Action / Panel | `02-concepts.md` |
| 点击、拖拽、滚轮、按键、时间线 | `03.3-mouse.md`、`03.4-keyboard.md`、`03.7-timeline.md` |
| OCR 扫描、图像识别、坐标定位、模板匹配 | `04.1-scan.md`、`04.2-recognize.md`、`04.3-find.md`、`04.4-image-template.md` |
| 分支、循环、跳转、条件写法 | `05.1-loops-branches.md`、`05.2-flow-jumps.md`、`05.3-conditions.md` |
| 内置函数（算术、字符串、装备、图色…） | `06-functions.md` 及其子篇 |
| `import` / `def` / `call` 与变量隔离 | `07-subworkflows.md` |
| 元数据与外部参数全部字段 | `07.1-metadata.md` |
| 完整示例 | `08-examples.md` |
