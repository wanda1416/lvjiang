# 配置分层：system / local

配置读取只有 system/local 两层；session 存运行数据。
读写入口为 `core/config/resolver.py`。

目录拓扑由 `core/paths.py` 单点声明。调用方使用 `get_config_system_dir()`、
`get_config_local_dir()`、`get_config_updates_dir()`、`get_config_i18n_dir()`、
`session_directory()` 和 `data_directory()`；不得从 system 的父目录推导其他目录。
隔离实例通过 `config_directory(root)` 获得显式配置上下文，再传给路径入口及
`ConfigResolver(config_dir=...)`。resolver 的配置上下文与实际层目录分开保存，
配置锁、修订索引和基底身份按上下文定位，不受 system/local 存储位置影响。
同步包内的逻辑路径仍固定为 config/system、config/local 和 config/session，
打包时显式映射实际文件路径，不要求它们在磁盘上相邻。

| 层 | 目录 | 职责 | 进 git |
|----|------|------|--------|
| system | `config/system/` | 已安装的官方配置；开发仓库维护官方源文件 | 仅源文件 ✅ |
| local | `config/local/` | 用户覆盖层：影子文件 + 键级 diff | ❌ |
| session | `config/session/` | 纯运行态，不经 resolver（见 `core.config.session`） | ❌ |

上表的“进 git”指公开主仓库。开发版把 `config/local/` 单独作为与外置插件
（根目录 `plugins/` 下独立检出的插件仓库）配套的资源仓库：其中可以包含高级功能
所需的场景、布局、脚本和开发数据；公开版仍把同一路径用作用户覆盖层。
`config/session/` 是另一份独立的运行数据仓库。
匿名安装标识虽然落在 local 路径下，仍只属于单机运行态，应排除在 Git 跟踪之外。

**读**：`local > system`，两种模式一致。
**写**：按模式路由——开发模式（`.git` 存在或 `LVJIANG_DEV_MODE=1`）写 system 全量；
用户模式写 local diff。在线安装器单独负责 system 的事务替换，不写 local。
编辑器临时产物（`workflows/_editor_run.wf`、录制草稿、`workflows/_testwf/` 等
`_` 前缀的私人脚本）不属于官方配置，两种模式都固定写 local。文本落盘统一 LF，
与仓库 `.gitattributes` 的 `eol=lf` 一致，不随 Windows 文本模式变成 CRLF。

实体修订缓存与保存冲突检查见
[配置修订缓存与任务读取](03-content-cache.md)。content_version 仅用于内部缓存失效，
实际保存自动递增；界面只展示系统或本地来源。基底身份保存在 session/baseline.json，
仅用于生成和确认 r0、恢复官方预置，不参与在线更新的远端比对，也不参与任务启动判定。

---

## 一、两类文件

### 实体文件（一物一文件）

整文件影子：local 存在同名文件即整个顶掉 system。用户自建的
local 文件可直接删除；system 官方文件不允许用户删除，也不再使用
`.deleted` 墓碑隐藏。

| 位置 | 内容 |
|------|------|
| `scenes/*.yaml` | 场景定义 |
| `workflows/**/*.wf` | 工作流脚本 |
| `layouts/{布局}/{场景}.json` | 布局坐标 |
| `yysls/tuning_rules/*.yaml` | 调律规则 |
| `yysls/base_groups/*.yaml` | 基础规则组（材料/扫描处置） |
| `yysls/gear_sets/*.yaml` | 一搭配一文件，约束随搭配保存，同路径 local 整体覆盖 |
| `yysls/graduation/*.json` | 毕业率方案 |
| `yysls/base_attributes/*.yaml` | 流派/玩法预置基础属性（按等级与阶段，同 `id` 由 local 覆盖 system） |
| `references/**/*.png` | 参考图 |

### 聚合键值文件（一文件多条目）

键级 diff 深合并：dict 递归、列表与标量整键替换。

| 文件 | 顶层键 | 主要消费方 |
|------|--------|-----------|
| `app.yaml` | `input_simulation` / `delay_params` / `envs` | `load_app_config()` |
| `ocr.yaml` | OCR 识别参数与文本规范化规则 | `core/ocr/config.py` / `core/ocr/cleaner.py` |
| `yysls/game_config/*.yaml` | 七份领域配置合并为统一视图 | `apps/yysls/config/game_config_files.py`、`manager.py` |
| `yysls/tune_config.yaml` | `quality_thresholds` / `switches` | `core/tuning_rules/manager.py` |

> 场景与布局注册表不再是聚合文件：`scenes.yaml` / `layouts.yaml` 已退役，
> 改为目录化结构（分组/布局定义文件 + 同名内容子目录 + `_meta.json` 顺序），
> 由 namespace 优先级链 `system > local`（> 插件）合并，见
> [34-scene/01-scene-layout-definition.md](../../30-design/01-architecture/07-scene/01-scene-layout-definition.md)
> 的「存储结构」一节。

游戏配置目录现有七个文件；出装搭配独立放在 `yysls/gear_sets/`，不并入统一视图，
见 [04-build-calculator.md](../../30-design/01-architecture/06-runtime/04-build-calculator.md)：

| 文件 | 内容 |
|------|------|
| `basic.yaml` | 基础配置、字体/装备卡片展示配置 |
| `seasons.yaml` | 等级、赛季 |
| `affixes.yaml` | 词组、别名、词条上限与可用部位 |
| `equipment.yaml` | 装备基础属性、命名系列、武器类型 |
| `martial_arts.yaml` | 武学 |
| `schools.yaml` | 流派 |
| `playstyles.yaml` | 玩法 |

武学、流派、玩法都是 `名称 → 定义` 的**映射**，键序就是展示顺序（YAML 与
Python 都保留插入序），不另设 `order`。顺序属于配置内容而不是用户偏好：系统
配置（开发）模式写的就是 system，列表可以拖动调整；用户模式写的是 local 覆盖，
而键序不参与 diff，所以用户侧不给排序入口（拖动只会改出一份存不下来的顺序）。
用户改动按 key 覆盖进 local（`schools.鸣金·虹.attr: 裂石` 这样的键级 diff），
新增条目排在末尾，系统后续新增照常进合并视图。列表型系统内容里只有
`weapon_types` / `level_configs` / `season_configs` 走整键替换，因此它们才需要
在 `PROTECTED_LIST_PATHS` 登记身份。

场景与布局的目录化结构与合并语义（namespace 区间恒序、local `_meta.json`
排序补丁、字段级补丁只保留给 `local/layouts/{key}.yaml`）见
[34-scene/01-scene-layout-definition.md](../../30-design/01-architecture/07-scene/01-scene-layout-definition.md)。
要点：目录是归属与存在的唯一事实源；`scenes/*.yaml`（顶层）只有分组定义；
`disabled` 场景是场景文件自身的字段，只从场景管理 UI 隐藏，定义仍注册并可被
旧布局、工作流引用；`layouts/{key}` 是不可变的存储标识，同时用于
`layouts/{key}/`、`templates/{key}/`、会话激活值和运行方案；`name` 只用于
UI 展示。key 和 name 都必须全局唯一，另存为不允许覆盖已有 key。

### 例外：telemetry/ 不是覆盖层镜像

`config/local/telemetry/`（install_id + 调律事件本地缓冲，见
`core/telemetry/paths.py`）不是 local 对 system 的覆盖，是纯本地运行态
——system 层没有对应内容。选它而不是 `config/session/`，是因为用户会
把 `config/session/` 打包发给作者排查问题（见
docs/60-guide/04-desktop/09-faq-and-feedback.md），标识落在那里会让匿名性
失效；而这个目录又不适合套用 local 的影子/diff 语义（没有系统内容可
覆盖）。resolver 的 `enumerate_entities`/`load_merged` 只按已知
`rel_dir` 枚举，不会遍历到这个目录，代码层面无冲突，纯粹是文档提醒：
新增同类"纯本地状态"目录时不要往这层套。

### 例外：参考图空间

`references/{空间}.yaml` **不走 resolver 的聚合接口**，
`core/reference_db.py` 自带一套条目级 diff（`references` + `deleted` 列表，
`meta_schema` 整列表替换）。新增同类配置前先确认是否该并入 resolver。

空间列表没有名册文件，由**目录扫描**得出：
`config/system/references/*.yaml` ∪ `config/local/references/*.yaml`，
文件名即空间 **key**（`android` / `desktop` …，与布局根、环境、模板命名空间
同名）。落一个 yaml 就是新增一个空间，作者新增的系统空间无需用户删除本地文件
即可见。两层同名 = local 是 system 的覆盖层，不是第二个空间。
key 只用于路径、`actives.space`、`plans[].space` 与比较；界面显示的是 yaml 顶层
`name` 的本地化文本（`{"zh_CN": "手游", "en_US": "Mobile"}`），由
`ReferenceDatabase.space_label()` 解析。

system 层扫出的空间即**系统空间**（`is_system_space()`）：用户模式下可以改其中
内容，但不能删除该空间——图库管理器的空间下拉将其置灰，「删除空间」按钮禁用
并把拒绝原因写进 tooltip。用户要独立的一套图，应当新建自己的空间。

`delete_space()` 的三条闸门（`can_delete_space()` 返回拒绝原因，空串即可删）：
空间必须存在、用户模式不得删系统空间、至少保留一个空间。用户模式只清 local 层；
开发模式两层一起清，避免 system 层删掉后残留 local 覆盖层变成孤儿空间。
删的是激活空间时自动改激活、写 session 并重载。

---

## 二、列表的两种语义

同样是列表，合并方式必须区分，否则不是丢用户改动就是冻住系统更新。

### 枚举设定 → 整键替换（默认）

`quality_thresholds.武器: [gold]`、`delay_params.*.range: [1.0, 1.2]`、
`base_attrs.*._first_affixes` 之类，用户就是要**覆盖**系统值，整键替换正确。

### 注册表 → 存增量（`REGISTRY_LIST_PATHS` 声明）

可增长的条目登记表。local 若存下完整列表，系统后续新增的条目就永远进不了
合并视图，用户除非删掉自己的 local 否则再也看不到更新。

`resolver.py` 的 `REGISTRY_LIST_PATHS` 常量表**只声明 core 自己拥有的路径**
——core.config 不认识任何插件领域词汇。插件私有配置文件的路径由插件自己
经 `register_registry_list_paths()` 注册（「import 即注册」，同
`builtin_modules`/`telemetry_modules` 的 `AppHooks.config_policy_modules`
约定）：

| 文件 | 路径 | 声明方 |
|------|------|--------|
| `app.yaml` | `envs` / `plans`（按身份对齐，见下） | core（`resolver.py` 常量表） |
| `yysls/tune_config.yaml` | `base_rules`（仅为兼容旧 local diff 保留，现已无此键） | 插件（`apps/yysls/config/merge_policy.py`） |

> 场景/布局注册表已目录化（一物一文件 + `_meta.json`），不再走本机制：
> 目录是归属事实源，local `_meta.json` 承担排序补丁，跨层不再有
> `__added__/__removed__/__order__` 增量。

以 `app.yaml` 的 `envs` 为例，local 形如：

```yaml
envs:
  __added__: [my_env]
  __order__: [...]            # 仅在用户调过顺序时才写
```

读取时 `system 基底 − __removed__ + __added__`，再按 `__order__` 排序；
`__order__` 未提到的条目（系统新增的）排末尾并保持 system 相对顺序。

#### 带身份的注册表 → 按条目身份对齐（`REGISTRY_LIST_IDENTITY`）

上面按**整条值**比较。`envs` / `plans` 的条目是 `{key, name}`、`{id, name, …}`
这样的映射，改一个显示名就变成「删一条 + 加一条」，被改的条目合并时挪到末尾，
于是只能退化成写整张 `__order__`，local 还是冻住了整张表。

在 `REGISTRY_LIST_IDENTITY` 里声明身份字段（`envs` → `key`，`plans` → `id`）
后改按身份对齐：

- 同身份条目在 `__added__` 里**原位替换**，新条目追加；
- **永不产生 `__removed__`**——随包分发的预置环境/方案在用户层不可删除，保存时
  缺失的系统条目按原位补回（与受保护列表同一产品约定：系统内容只可改值与新增）；
- 于是 local 只记用户真正动过的条目，系统后续新增的环境/方案照常进合并视图。

```yaml
# 用户只改了 android 的显示名
envs:
  __added__:
  - key: android
    name: {zh_CN: 安卓手机, en_US: Android}
```

存量 local 若还是整张普通列表，读取时仍整键替换；用户下次保存由
`compute_diff` 自动转成增量形式，不需要迁移脚本。

调律规则与基础规则组**不再有登记表**：存在性由 `yysls/tuning_rules/`、
`yysls/base_groups/` 目录决定，顺序由各文件的 `order`（升序、同序按 key，
预置项 10、20、…，新建默认 10）声明，规则的启停由文件自己的 `disabled`
声明。旧版本 `tune_config.yaml` 里的 `tuning_rules` / `base_rules` 不再读取，
也不自动迁移或修改规则文件。用户应备份旧配置，在对应规则文件设置
`disabled` / `order`，确认后手工移除旧声明；加载时会给出操作提示。

存量 local 里的普通列表仍按整键替换处理——已无法区分「用户主动删了某条」
和「那条当时还不存在」，硬转会误伤；用户下次保存时自动转成增量形式。

### 开发者的私有实体

开发模式默认写 system（随包发布）。`write_entity(..., layer="local")` /
`delete_entity(..., layer=...)` 允许开发者把某个实体明确放在 local——例如
只在自己机器上用的基础规则组（调律配置 → 基础规则页的"保存位置"列，普通
用户看不到这一列）。local 恒高于 system，所以同 key 的 local 组会在这台机器
上覆盖 system 版本；用户模式下 `layer` 只能是 local，不是给用户开的口子。

编辑器生成物是固定例外：上次运行快照 `workflows/_editor_run.wf`、录制草稿和
`workflows/_testwf/` 这类 `_` 前缀的私人脚本，即使开发模式也写 local。它们不是
官方配置；落进 `config/system` 会被 Android / Windows 打包带进预置包，
改变预置内容摘要并触发手机上的基底不匹配。

打包是第二道防线，不依赖「写盘时没出错」：只读 git 索引跟踪的文件（未跟踪草稿
连名字校验和体积统计都不做），并把文本行尾归一为 LF 后再算摘要。工作区残留的
草稿、被外部工具翻成 CRLF 的副本，都不会改变预置摘要。

---

## 三、删除：默认禁止

**system 目录里的东西，local 用户一律不能删除**——除非把自己切成开发模式
（`LVJIANG_DEV_MODE=1` 或仓库带 `.git`），那时他就是 system 身份。
用户该做的是改值、复制、另存为、新建；想停用某项走**激活机制**，
而不是删掉定义本身：

| 想停用 | 正确做法 |
|--------|----------|
| 某条调律规则 | 规则文件里 `disabled: true`。用户模式停用没改过的系统规则时，local 只写一个**停用桩** `{key, disabled: true}`，正文继续跟随系统/远程更新；重新启用 = 删掉这个桩（手动删文件也行）。只有用户已经改过内容（完整 local 影子）时才在影子里改字段 |
| 某个系统布局 | 不选它即可（布局按需切换） |
| 某张系统参考图 | 新建图库空间，放自己的图 |
| 某个脚本不在日常页显示 | 脚本配置里取消勾选（存 session，见下） |

技术上：`compute_diff` 只会为**system 里存在的键**产生 `__deleted__`。
用户自建的条目不在 system 基底里，删除它压根不产生删除标记——因此
「默认禁止 `__deleted__`」恰好只挡住系统内容，用户自建内容仍可自由删除。

**`DELETABLE_PATHS` 目前是空表**——梳理下来系统内容没有一样是该让用户删的。
保留这个扩展点是为了将来真出现例外时有地方声明，不是给现在留口子。
未声明的删除会被拦下并记 warning。

实体文件同样受保护：用户模式下对 system 层实体调 `delete_entity` 会抛
`SystemContentProtected`。用户可以通过停用、取消展示、切换到自建内容或复制到
local 改造来获得所需行为，不允许删除系统预置文件。历史 `.deleted`
文件不再参与解析，可直接清理。

参考图库（`reference_db.py`，自带一套条目级 diff）同样拒绝删除系统条目：
想要一套自己的图请**新建图库空间**，而不是把系统图去掉。

### 列表型系统内容

列表走整键替换，绕开了 `__deleted__` 那条保护——用户存一份少了几项的列表
就把系统条目抹掉了。`PROTECTED_LIST_PATHS` 按**条目身份字段**比对，
系统条目缺失即补回（插回系统列表中的原下标），用户的新增、改值、重排
一概保留。

同 `REGISTRY_LIST_PATHS`，`resolver.py` 里这张表对 core 保持**空**——core
没有自己的受保护列表。以下三条都是插件私有配置，经
`register_protected_list_paths()` 由 `apps/yysls/config/merge_policy.py`
注册：

| 文件 | 路径 | 身份字段 | 声明方 |
|------|------|----------|--------|
| `yysls/game_config/equipment.yaml` | `weapon_types` | `name` | 插件 |
| `yysls/game_config/seasons.yaml` | `level_configs` | `level` | 插件 |
| `yysls/game_config/seasons.yaml` | `season_configs` | `season_number` | 插件 |

新赛季、新装备等增量内容用户可以自己加条目，不需要删任何系统设定。

开发模式全量写 system、可直删实体，不受以上约束——编排系统配置是开发者的职责。

### UI 侧：不给系统内容留删除入口

后端拦下删除后，用户点了按钮却静默失败是糟糕的体验。设置面板统一经
`apps/yysls/ui/game_settings/factory_guard.py` 判断选中条目是否为系统内容，
是则把删除按钮置灰并在 tooltip 说明替代方案（停用 / 只能改值）。
用户自建的条目不受影响，照常可删。

列表型系统内容（`weapon_types`、`level_configs`、`season_configs`）虽然走整键替换，
后端同样拦得住：`PROTECTED_LIST_PATHS` 按上表声明的条目身份字段把缺失的系统
条目补回，UI 置灰只是额外的一道提示。

---

## 四、用户偏好不进配置层

**顺序、启停、显示名这类用户偏好一律存 session，不写回系统配置。**
写回去会把系统后续新增的条目冻住——`workflows.yaml` 就是栽在这上面，
已于 0.5.4 作废。

日常脚本的三层职责：

| 层 | 由谁决定 | 存哪 |
|----|----------|------|
| 脚本全集 | 目录约定（`workflows/policy.py` 的 `WorkflowDiscoveryPolicy`） | 不可配置 |
| 默认是否展示 | 作者声明：`.wf` 的 `#% hidden: true` / 内置类 `HIDDEN` | 随脚本走 |
| 顺序 / 启停 / 显示名 / 性质 | 用户 | `session.json` 的 `daily.scripts` |

`daily.scripts.visible` 是**覆盖**而非全集，只记与作者声明不同的项，
因此系统新增的脚本自动出现，用户不用做任何事。

> `interface.json` 的 `ui_state` 保存界面状态及批量运行草稿；日常脚本偏好仍放在
> `session.json` 的 `daily.scripts`。

日常页的选择单独保存在 `interface.json` 的 `daily` 节点：`workflow_id` 是明确
选中的脚本 ID，`group` 是展示分组（`null` 为全部，空字符串为未分组）。启动时
先恢复分组，再填充并恢复脚本；分组已不存在则展示全部。筛选或刷新产生的默认
展示项不得反写脚本 ID，关闭窗口也不反写。

---

## 五、`save_merged` 的调用约定

**入参必须是完整文档**，不是「本次要改的那几个键」。

```python
doc = get_resolver().load_merged("app.yaml")   # 先取完整合并视图
doc["input_simulation"] = ...                  # 改需要改的键
get_resolver().save_merged("app.yaml", doc)    # 整个传回去
```

只传部分键会让其余顶层键在用户模式下被判成删除（现已被白名单拦下并记
warning），在开发模式下则会直接从系统配置里消失——后者没有保护，
因为开发者本就有权重排 system。

---

## 六、插件声明自己的合并策略

`REGISTRY_LIST_PATHS`/`PROTECTED_LIST_PATHS` 曾经把 `yysls/*` 的路径直接
写死在 `resolver.py` 的常量表里——`core.config` 因此"认识" `weapon_types`
该按 `name` 判同一性这类纯游戏领域知识。这是
`core` 不该背的债：往下所有插件的私有配置策略都会挤在同一张 core 常量表
里，core 和插件各自维护一套对同一份配置的理解，随时可能对不上。

现在这两张表在 `resolver.py` 里只声明 core 自己拥有的路径（目前只有
`app.yaml`），插件经 `register_registry_list_paths()` /
`register_protected_list_paths()`（`resolver.py` 里的两个函数）自己注册。
接入方式沿用 `builtin_modules`/`telemetry_modules` 已有的「import 即注册」
约定（见 `runtime/plugins/hooks.py` 的 `AppHooks.config_policy_modules`）：

```python
# apps/yysls/config/merge_policy.py —— import 即触发注册，不做其他事
from ....core.config.resolver import (
    register_protected_list_paths, register_registry_list_paths,
)

register_registry_list_paths("yysls/tune_config.yaml", ("base_rules",))
register_protected_list_paths("yysls/game_config/equipment.yaml", {
    "weapon_types": "name",
})
register_protected_list_paths("yysls/game_config/seasons.yaml", {
    "level_configs": "level", "season_configs": "season_number",
})
```

```python
# apps/yysls/__init__.py —— hooks 声明该模块，插件加载时 register_hooks
# 会 import 一遍，注册动作在 import 时自动发生
hooks = AppHooks(
    ...,
    config_policy_modules=["lvjiang.apps.yysls.config.merge_policy"],
)
```

新增插件若也需要声明自己的注册表列表/受保护列表，照此模式新建一个
`config/merge_policy.py`（或等价模块）并挂到自己的 `config_policy_modules`，
不要往 `resolver.py` 的常量表里加路径。

---

## 关联文档

- 实体模型与指纹：[31-models/01-equipment-models.md](../../30-design/01-architecture/03-models/01-equipment-models.md)
- 调律规则的启用与顺序：[10-game/10-tuning-rules/](../../10-domain/01-yysls/10-tuning-rules/README.md)
- 用户视角的脚本管理：[60-guide/03-automation/06-workflows.md](../../60-guide/03-automation/06-workflows.md)

## 七、运行与界面状态分文件

`config/session/session.json` 由 `SessionStore` 管理基础设置、用户名册与日常脚本偏好。
`config/session/interface.json` 由 `InterfaceStore` 管理以下业务根节点：

| 节点 | 内容 |
|------|------|
| `actives` | 当前用户、布局、空间、环境和方案 |
| `daily` | 当前工作流与展示分组 |
| `ui_state` | 窗口尺寸、分栏、页签、列宽和手机页的回传勾选 |
| `batch` | 批量活动组和运行草稿 |
| `profile` | 总览分组、列定义、顺序和活动组 |
| `alert_info` | 告警面板消息列表 |
| `server_config` | 更新提示、公告、在线配置与遥测状态 |

提醒去重历史由独立告警存储管理，不属于界面配置。
当前格式为 Session v3、Interface v2，不为残留选择节点增加兼容迁移。
初始化入口 `initialize_state_stores()`
必须在 QApplication 和页面构造前执行；读取与一次性迁移同步完成后才允许显示窗口。

`InterfaceStore` 复用 `SessionStore` 的节点读写原语，并使用独立路径、进程内互斥与格式版本。
UI 页面继续统一通过 `load_ui_page_state` / `update_ui_page_state`
读取和浅合并自己的子节点；业务消费者直接使用新存储对应节点，不维护平行缓存。

配置与界面状态对任一实例都可落盘，跨进程由文件锁串行化；实例身份只用于全局热键
注册与 MCP 服务的专属门禁。配置文件不创建侧车锁。长期用户 Session 快照只合并本次修改，
同字段冲突拒绝覆盖；批量定义保存比对加载基线，冲突交由用户确认是否覆盖。

仅新文件不存在时，主节点迁移会在 interface → session 的固定线程锁序内读取旧格式。先原子写入
新文件和 `migration: {source: session, version: 1}` 标记，再删除旧文件四个节点，最后
移除标记。新文件已存在但标记尚在时只重试清理；不存在标记时不回读旧数据。
旧文件损坏不会被空数据覆盖。更完整的边界见
[任务历史与界面状态需求](../../30-design/02-decisions/02-editor/02-task-history.md#5-界面与辅助状态独立存储)。

手机同步包含新文件，配置应用后重置并加载两个存储。Profile key 重命名维护新文件，
失败恢复日志也覆盖新路径。用户元数据内按用户保存的界面状态仍属于 `users/*.json`。
