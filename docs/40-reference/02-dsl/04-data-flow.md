# DSL 感知指令概览

> 基础指令（collect/default/call/log）见 [03.1-basic-commands.md](03.1-basic-commands.md)。

## 三条指令的定位

| 指令 | 识别方式 | 返回值 | 典型用途 |
|------|---------|--------|---------|
| **scan** | OCR 文字识别 / Region 绑定模板 | `{key: 文本}` 或命中 key | 读文字、判断纯图标按钮 |
| **recognize** | ORB 图像匹配 | `{key: 材料名}` 或命中 key | 识别材料类型、道具种类 |
| **find** | OCR 文字定位 / 模板定位（`by image`） | `FoundRegion`（坐标对象） | 找到文字或图标后直接点击 |

一句话区分：
- `scan` / `recognize` → 「这个区域里**写了什么** / **是什么**」
- `find` → 「屏幕上**哪里有这几个字**」

## 共性语法

三条指令共享同一套场景引用和修饰子句体系：

```
# Region 模式
<指令> [scene].[region_list] as $var [by ...] [where ...]

# Panel 模式（scan / recognize）
<指令> [scene].[panel] as $var [by ...]
<指令> [scene].[panel][row][col] as $var

# recognize 特有
recognize ... as rich $var [with <func>] [on group "<name>"]

# scan / find 特有（OCR 结果清洗分组）
<指令> ... [by ...] [where ...] [using "<清洗组>"]
```

`recognize` 默认只进行参考图匹配；`as rich` 才会额外执行图库输出区域 OCR。
`as rich` 与 `by` 返回类型冲突，不能同时使用，解析器会直接报错。

**场景引用**（scene / region / panel 均支持两种形式）：

| 形式 | 示例 | 说明 |
|------|------|------|
| `[name]` | `[equip_detail]` | 配置引用 |
| `$var` | `$scene_name` | 变量引用（运行时解析） |

## 截图来源 from last

三条指令都在 `as $var`（`recognize` rich 为 `as rich $var`）之后支持可选的
`from last`，再接原有 `by` / `where` / `with` 子句：

```text
<指令> [scene].[region] as $result from last
```

- **复用最近一次完整原始截图**，重新裁剪并识别；不增加帧序号，不改变返回值格式。
- 省略时保持「重新截图」行为。
- 无最近帧时抛出可由 `try/catch` 捕获的错误，**不会**重新截图兜底。
- 最近帧可能来自 `wait stable`、图色、`align` 或 `screenshot`；点击与普通 `wait`
  不会更新它——要读取操作后的画面就省略 `from last`。
- 识别日志带 `frame_seq`，可与 `screenshot from last` 的保存日志对应。
- 各指令支持的目标形式不同（区域 / 动态区域 / 子场景 / 面板模式 / 全画布），
  见各自文档。

## 截图来源 from screen / from $var

同一位置可改用 `from screen`；缺省则不干预，走后端默认取帧路径
（scrcpy 流式后端取流最新帧，其它后端按各自的 `capture()` 实现）：

```text
<指令> [scene].[region] as $result from screen
```

- **跳过推送式视频流，直取设备当下画面**。安卓 scrcpy 后端走
  `adb exec-out screencap`；其它后端沿用 `capture_lossless` 的基类默认实现
  （等价于普通截图）。
- 一条语句只直取一次，随后同一语句内的区域裁剪、panel 与模板匹配复用这张帧；
  它同时写入引擎最近帧并递增 `frame_seq`，因此 `screenshot from last` 与
  `from last` 拿到的是同一张图。
- 直取失败（超时、空画面、后端异常）记录警告并回退默认取帧，不中止语句；
  日志区分两条路径。
- 直取帧与默认帧尺寸可能不同（如流被 `max_size` 缩放），布局坐标按比例换算
  不受影响，尺寸差异只记 debug 日志。
- `screenshot` 语句仍只有 `from last` 一种来源子句，不接受 `from screen`。

### 动态来源 from $var

来源可以写成变量，由运行期决定：

```text
$source = "screen"
scan [game_main_page].[menu] as $found from $source by contains "菜单"
```

取值（大小写不敏感）：

| 值 | 含义 |
|---|---|
| `default` | 不干预，走后端默认取帧（推荐作为缺省分支） |
| `last` | 复用引擎最近一帧 |
| `screen` | 直取设备当下画面 |

未定义、空值或其它取值会抛 `WorkflowUserError`，不会静默回退。
静态 `from last` / `from screen` 与 `from $var` 可以共存，按行选择。

## 过滤与后处理子句

`where` 与 `with` 都是**只影响结果、不改变返回类型**的子句：

- `where confidence >= <threshold>`：纯过滤，丢弃低于阈值的命中；`<threshold>`
  可为数字常量或变量引用，取值范围 `[0.0, 1.0]`，越界输出警告。三条指令通用。
- `using "<清洗组>"`：在全局默认清洗之后叠加业务规则组（`scan` / `find` 的 OCR 结果）；
  recognize 的 `with <func>` 是另一件事——它指定 rich dict 的转换函数，只在
  `as rich` 时可用。逐条差异见各指令文档。

## 返回值总对比表

| 指令 | 目标 | 默认 | `as rich` | `by ...` |
|------|------|------|-----------|----------|
| **scan** | Region | `{key: 文本}` | — | `str`（命中 key） |
| | Panel 整面板 | `{行: {列: 文本}}` | — | `{row, col}` |
| | Panel 单格 | `str` | — | — |
| **recognize** | Region | `{key: 材料名}` | `{key: 富dict}` | `str`（命中 key） |
| | Panel 整面板 | `{行: {列: 材料名}}` | `{行: {列: 富dict}}` | `{row, col}` |
| | Panel 单格 | `str` | `dict` | `str` |
| **find** | 全画布/区域 | — | — | `FoundRegion` 或 `""` |

> `scan` 不支持 `as rich`；`find` 必须带 `by`，没有「无 by」形式。

## 修饰子句速查

| 子句 | 作用 | 方向 | 适用指令 |
|------|------|------|---------|
| `by <mode> <target>` | 短路匹配，返回命中 key 或坐标 | **降级**：dict → str/位置 | scan / recognize / find |
| `by image` | 用布局绑定模板短路匹配，返回 Region key | dict → str | 仅 scan Region |
| `by image [scene].[region]` | 从当前布局读取模板绑定，在 A 指定范围或全画布定位 | — | 仅 find |
| `by image "<模板名>"` | 显式模板定位，返回命中矩形 | — | 仅 find |
| `as rich` | 返回含元数据和输出 OCR 字段的富 dict | **升级**：str → dict | 仅 recognize |
| `with <func>` | 指定 rich dict 的转换函数 | 配合 rich 使用 | 仅 recognize |
| `using "<清洗组>"` | 在全局默认清洗后叠加业务规则组 | **后处理**：不改变类型 | scan / find |
| `where confidence >= <n>` | 过滤低置信度结果（阈值 `[0.0, 1.0]`，超出范围输出警告） | **过滤**：不改变类型 | scan / recognize / find |
| `on group "<name>"` | 限定材料匹配分组 | **过滤**：缩小匹配范围 | 仅 recognize |

**by 的四种匹配模式**（三条指令通用）：

| 模式 | 说明 | target |
|------|------|--------|
| `equals "文本"` | 完全匹配 | 字符串 |
| `contains "文本"` | 包含子串 | 字符串 |
| `equals_any $list` | 等于列表中任一项 | 列表变量 |
| `contains_any $list` | 包含列表中任一项 | 列表变量 |

## 与 click 的配合

| 指令产出 | click 用法 | 说明 |
|---------|-----------|------|
| `scan` 无 by → `$var` = dict | 不可直接 click | dict 是 `{key: 文本}`，用于读取文字内容，不能传给 click |
| `scan` 有 by → `$var` = str | `click [scene].$var` | str 即 region key，引擎从布局解析 region 中心 |
| `recognize` 无 by → `$var` = dict | 不可直接 click | 同上，dict 是 `{key: 材料名}` |
| `recognize` 有 by → `$var` = str | `click [scene].$var` | 同上，str 即 slot key |
| `find` → `$var` = FoundRegion | `click $var` | 直接点击文字的屏幕坐标 |
| Panel by → `$var` = `{row,col}` | `click [scene].[panel][$var.row][$var.col]` | 按行列位置点击对应格 |

## 坐标运算

CoordRef 类型支持向量运算，可用于计算相对位置。CoordRef 值通过变量持有，运算结果可赋给新变量：

```
# 计算两个区域的相对位移
$a = [scene].[region_a]
$b = [scene].[region_b]
$offset = $b - $a                    # Offset

# 平移坐标
$target = $a + $offset               # CoordRef

# 点击计算后的位置
click $target
```

**合法运算**：
- `CoordRef + Offset` → `CoordRef`（保持子类）
- `CoordRef - Offset` → `CoordRef`（保持子类）
- `CoordRef - CoordRef` → `Offset`（隐式降级为中心点）
- `Offset ± Offset` → `Offset`
- `Offset * n` / `Offset / n` → `Offset`（`n` 为 0 直接报错，不返回零向量）
- `tuple → Offset` — 隐式转换（`(dx, dy)` 可直接当位移用）

**禁止运算**：`CoordRef * n` / `CoordRef / n`（位置乘以数字无意义，破坏向量运算法则）

详见 [02-concepts.md — CoordRef 类型体系](02-concepts.md#三coordref-类型体系运行时坐标层)。

## 详细文档

- [04.1-scan.md](04.1-scan.md) — scan 完整语法、返回值、修饰子句
- [04.2-recognize.md](04.2-recognize.md) — recognize 完整语法、返回值、rich/with
- [04.3-find.md](04.3-find.md) — find 完整语法、FoundRegion、搜索区域
- [04.4-image-template.md](04.4-image-template.md) — scan / find 的 `by image` 模板匹配
