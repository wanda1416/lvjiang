# DSL 内置函数

DSL 可直接调用引擎内置函数，支持基础运算、数据清洗、装备解析、条件判定、背包遍历、玩家档案访问等能力。表达式与赋值语法详见 [01-basics.md](01-basics.md#三变量)。

本地脚本还可以用 `import "lib/xxx.py"` 引入自己写的 Python 函数，调用方式与内置函数
一致，但只允许来自 `config/local/workflows/`，且函数生命周期限于当前任务。写法与安全
边界见 [07-subworkflows.md](07-subworkflows.md#六import-外置-python-脚本)。

## 子文档

| 文件 | 内容 |
|------|------|
| [06.1-basic-functions.md](06.1-basic-functions.md) | 基础函数：算术运算、字典/列表操作、字符串处理 |
| [06.2-system-interaction.md](06.2-system-interaction.md) | 用户交互、系统、应用生命周期、运行环境与后端、玩家档案 |
| [06.3-game-functions.md](06.3-game-functions.md) | 游戏相关函数：装备处理、背包遍历与游标、装备入库、基础属性表单、游戏属性 |
| [06.4-vision-functions.md](06.4-vision-functions.md) | 图色函数：取色、像素规则占比、亮段、色心方位、同色图标、多点找色 |

---

## 速查表

按功能分组列出全部内置函数；分组与注册表一一对应，新增函数落到对应分组即可。

> 分组、简介、参数含义与返回值声明在 `@builtin_func(...)` 装饰器里，运行期由
> `describe_function()` / `signature_params()` 读取；应用内「脚本编辑 → 内置函数」
> 页直接展示这份元数据，本文档的清单与它同源。新增函数时必须写全 `params`，
> 漏了管理界面就只有参数名没有含义。

> 本节列表与注册表一致，核对方式：
>
> ```python
> from lvjiang.workflows import builtins as b
> # 插件函数在加载 plugin.toml 的 [core].builtin_modules 之后才进入注册表，
> # 直接 import 空包不生效。已加载时：
> print(sorted(b.list_functions()))    # 与本文清单逐项对齐
> ```

### 基础运算

| 函数 | 签名 | 说明 |
|---|---|---|
| `mod` | `(a, b) -> int \| float` | 取模，除数为 0 返回 0 |
| `min` | `(a, b, ...) -> int \| float` | 取最小值（支持两个以上参数），跳过无效值 |
| `max` | `(a, b, ...) -> int \| float` | 取最大值（支持两个以上参数），跳过无效值 |
| `abs` | `(a) -> int \| float` | 取绝对值，保持类型 |
| `to_flag` | `(x) -> int` | 按语言真值（与 `if $x` 同口径）压成 `1` / `0`；不解析文本，`"0"` 记 1 |

### 字典/列表操作

| 函数 | 签名 | 说明 |
|---|---|---|
| `len` | `(dict\|list\|str) -> int` | 长度：dict 返回 key 数（含空值），list 返回元素数，str 返回字符数 |
| `keys` | `(dict) -> list` | 返回字典所有 key 的列表，可用于 `for $k in keys($d)` |
| `values` | `(dict) -> list` | 返回字典所有 value 的列表 |
| `has_key` | `(dict, str) -> bool` | 检查字典是否包含指定 key |
| `del_key` | `(dict, str) -> ""` | 删除字典指定 key（不存在不报错），副作用 |
| `remove` | `(list, val) -> ""` | 删除列表中首个匹配元素，副作用 |
| `slice` | `(list, start, end) -> list` | 列表切片（闭区间，与 range 一致） |
| `range` | `(end) / (start, end) -> list` | 生成闭区间整数列表 |
| `count_nonempty` | `(dict/list) -> int` | dict 统计非空字段数，list 统计元素数 |
| `contains` | `(dict, str) -> bool` | 检查字典中是否有任意 value 包含指定文本 |
| `find_key` | `(dict, str) -> str` | 查找 value 包含指定文本的 key，找不到返回 `""` |
| `append` | `(list, val) / (dict, key, val) -> ""` | 向列表追加或向字典写入（副作用操作） |
| `random_choice` | `(list) -> any` | 从列表随机取一个元素；空列表或非列表返回 `""` |

### 字符串处理

| 函数 | 签名 | 说明 |
|---|---|---|
| `concat` | `(*args) -> str` | 拼接所有参数为字符串 |
| `substr` | `(str, start, end?) -> str` | 子串，start/end 为索引（闭区间），end 缺省到末尾，支持负数索引 |
| `split` | `(str, sep) -> list` | 按分隔符拆分，返回列表 |
| `split_lines` | `(str) -> list` | 按实际换行拆分，支持 LF/CRLF/CR，保留中间空行；字面 `\n`（反斜杠 + n）同样按换行处理，供多行参数的脚本默认值使用；null 返回空列表 |
| `replace` | `(str, old, new) -> str` | 替换所有匹配 |
| `join` | `(list, sep?) -> str` | 用分隔符拼接列表；非列表返回 `""`，null 元素按空串 |
| `startswith` | `(str, prefix) -> bool` | 是否以指定前缀开头 |
| `endswith` | `(str, suffix) -> bool` | 是否以指定后缀结尾 |
| `index_of` | `(str, sub) -> int` | 子串首次出现的下标，找不到（含空子串）返回 `-1` |
| `repeat` | `(str, count) -> str` | 重复文本，count ≤ 0 返回 `""`，结果超 1,000,000 字符报错 |
| `trim` | `(str) -> str` | 去除两端空白 |
| `upper` | `(str) -> str` | 转大写 |
| `lower` | `(str) -> str` | 转小写 |
| `to_num` | `(str) -> int \| float` | 字符串转数字，含小数点→float，否则→int，失败返回 0 |
| `extract_int` | `(str) -> int` | 提取文本中第一项非负整数，找不到返回 `-1` |
| `extract_num` | `(str) -> int \| float` | 提取文本中第一项非负数（可含小数点），找不到返回 `-1` |
| `extract_progress` | `(str) -> dict` | 提取 `当前/总量` 进度对，返回 `{valid, current, total}` |

### 正则

| 函数 | 签名 | 说明 |
|---|---|---|
| `match` | `(str, regex) -> bool` | 正则是否匹配（Python `re.search`，部分匹配）；非法正则抛错 |
| `regex_find` | `(str, regex, group?) -> str` | 首个匹配的指定分组，group 缺省 0；无匹配返回 `""`，分组越界报错 |
| `regex_find_all` | `(str, regex) -> list[list]` | 全部匹配，每项 `[整段, 分组1, ...]`；未参与匹配的分组按空串占位 |
| `regex_replace` | `(str, regex, replacement) -> str` | 正则替换全部匹配，支持 `\1` 反向引用 |
| `regex_split` | `(str, regex) -> list` | 按正则拆分；正则含捕获组时分隔符也会出现在结果里 |
| `regex_escape` | `(str) -> str` | 转义为可安全嵌入正则的字面量，用于拼接变量 |

### 装备处理

| 函数 | 签名 | 说明 |
|---|---|---|
| `to_equipment` | `(dict) -> dict` | 解析 OCR 原始数据为标准装备字典，支持链式字段访问 |
| `make_fingerprint` | `(dict) -> str` | 基于装备数据生成 MD5 去重指纹（8 位 hex） |
| `affix_cap` | `(name, level) -> float` | 查询词条数值上限 |
| `chengyin_cap` | `(name, level) -> float` | 查询承音词条数值上限（词组配置里的承音原值） |
| `is_good_equip` | `(dict) -> bool` | 判定装备是否值得保留（高价值词条 ≥ 2） |
| `evaluate` | `(dict) -> dict` | 使用流派规则评估装备，返回评级结果字典 |
| `yysls_rich_parse` | `(dict) -> dict` | `as rich` 的转换函数：解析 `level_text`/`count_text` 并删除原字段 |
| `equipment_lock_status` | `(ref) -> str` | 从紧邻的装备详情截图识别锁定状态，返回 `"locked"` / `"unlock"` / `""` |

### 背包遍历

| 函数 | 签名 | 说明 |
|---|---|---|
| `check_scroll` | `(fingerprint) -> str` | 滚动校验，返回偏移量 `"0"` / `"1"` / `"-1"` |
| `notify_scroll` | `(col, row, fingerprint) -> ""` | 记录已处理装备指纹到滚动管理器 |
| `scroll_advance` | `() -> ""` | 校验通过后推进状态，移除已滚出的行指纹 |

### 背包扫描游标

| 函数 | 签名 | 说明 |
|---|---|---|
| `bag_cursor_init` | `() -> ""` | 初始化背包扫描游标（写入 `context._bag_cursor`），会覆盖既有游标 |
| `bag_cursor_visit` | `(fingerprint) -> str` | 登记行首锚点，返回 `"new"` / `"skip"` / `"end"` |
| `bag_cursor_finish_window` | `(visible_rows, expected_rows) -> str` | 提交一个窗口，返回 `"scroll"`（继续滚动）或 `"end"`（到底） |

### 装备入库与角色属性

| 函数 | 签名 | 说明 |
|---|---|---|
| `scanned_loadout_names` | `() -> dict` | 返回本地已有备战方案名称的快照 |
| `write_bag_item` | `(group_key, dict) -> str` | 把一件背包装备写入用户装备库，返回指纹；类型与分组不匹配时报错 |
| `write_equipped` | `(slot_key, dict) -> str` | 把装备写入本次扫描绑定方案的指定槽位，返回指纹 |
| `set_scanned_loadout_gongjue` | `(gongjue) -> str` | 设置本次扫描绑定方案的弓玦套装，不切换活动方案 |
| `to_role_base_attrs` | `(dict) -> dict` | 解析角色详情页 OCR 原始数据为基础属性字典 |
| `open_base_attr_form` | `(dict) -> null` | 弹出「创建基础属性」面板并预填数值，不阻塞工作流 |
| `ensure_scanned_loadout` | `(name, main_art, sub_art) -> dict` | 按名称匹配游戏方案，不存在则新建备战方案且不切换活动方案；返回 `{ok, name, main_art, sub_art, playstyle, created}` |
| `bind_scanned_loadout` | `(name, main_art, sub_art) -> str` | 按名称与武学匹配唯一本地方案并绑定写入目标，返回方案 ID；名称或武学不一致时报错 |
| `loadout_scan_target` | `(name?, main_art?, sub_art?) -> dict` | 解析直接执行的扫描目标且不切换活动方案，返回 `{name, main_art, sub_art, playstyle}` |
| `mark_equipment_seen` | `(dict) -> bool` | 记录一次真实装备观察以刷新时间元数据，返回是否命中已有装备 |
| `has_scanned_base_attrs` | `(name?, main_art?, sub_art?) -> bool` | 该用户在该备战方案下的基础属性是否已保存；无法确定时返回 false |
| `save_scanned_base_attrs` | `(dict) -> str` | 把识别出的基础属性静默写入已绑定方案所属流派；未绑定方案或结果不完整时报错 |

### 游戏属性

| 函数 | 签名 | 说明 |
|---|---|---|
| `game_attr` | `(attr_name) -> str` | 查询游戏配置里的属性；当前支持 `season_name`（当前赛季名称），未支持的属性名返回 `""` |

### 时间

| 函数 | 签名 | 说明 |
|---|---|---|
| `clock` | `() -> float` | 返回 Unix 时间戳（秒精度 float），可用于计时、超时判断 |
| `datetime` | `(fmt?) -> str` / `(ts, fmt?) -> str` | 格式化时间：无参默认当前时间，首参为数值则作为时间戳，字符串则作为 strftime 格式 |

### 用户交互与系统

| 函数 | 签名 | 说明 |
|---|---|---|
| `confirm` | `(str) -> bool` | 弹出确认对话框（是/否） |
| `pause` | `(str?) -> ""` | 暂停执行直到用户点击确定 |
| `notify` | `(str) -> ""` | 非阻塞通知（5 秒自动关闭），同时写入告警面板 |
| `input` | `(str) -> str \| null` | 弹出输入对话框，取消返回 null |
| `save` | `() -> ""` | 强制保存 session 到磁盘 |
| `panel_rows` | `(scene, panel) -> int` | 返回 panel 实际检测到的行数 |
| `panel_cols` | `(scene, panel) -> int` | 返回 panel 实际检测到的列数 |

### 应用生命周期

| 函数 | 签名 | 说明 |
|---|---|---|
| `app_is_running` | `(name) -> bool` | 按注册目标类型查询应用是否运行 |
| `app_stop` | `(name, timeout=15) -> bool` | 停止应用并等待进程消失 |
| `app_start` | `(name, timeout=30) -> bool` | 启动应用并等待进程出现 |
| `android_app_stop` | `(name, timeout=15) -> bool` | `app_stop` 的等价别名（保留给历史脚本） |
| `android_app_start` | `(name, timeout=30) -> bool` | `app_start` 的等价别名（保留给历史脚本） |
| `android_wait_stable_frame` | `(name, timeout=60, duration=1) -> bool` | 等待期望方向下的连续稳定帧（仅 Android 应用） |

> 应用名是「配置管理 → 应用注册」中的注册项，控制器按当前实际连接目标选择
> Android/PC 绑定，不依据工作流环境。指令形式 `app stop "game" timeout 15` 等价于
> `app_stop("game", 15)`。

### 运行环境与后端

这七个函数回答的是**不同层面**的问题，不能互相替代：

| 函数 | 签名 | 说明 |
|---|---|---|
| `env` | `() -> str` / `(str) -> bool` | **配置的工作环境**（`desktop` / `android`），由 UI 下拉框决定 |
| `check_env` | `(str \| list) -> bool` | 校验当前环境是否在允许列表内，不在则抛出 `WorkflowUserError` 中止工作流 |
| `is_send` | `() -> bool` | 窗口模式且用 SendInput 注入（移动真实光标，需前台） |
| `is_post` | `() -> bool` | 窗口模式且用 PostMessage 注入（不移动光标，不抢焦点） |
| `is_device` | `() -> bool` | **指令实际打给设备端**（ADB / Agent / 无障碍 / Shell） |
| `is_unattended` | `() -> bool` | 无人值守执行（批量勾选无人值守 / CLI headless），界面上有人时为假 |
| `is_exit` | `() -> bool` | 是否收到退出请求（含协作软退出与硬停止；软退出时引擎不立刻中断，供脚本主动收尾回主页） |

- `is_send` / `is_post` / `is_device` **互斥**，且设备端后端一律归 `is_device`；后端未知时三者都为假。
- `env()` 与 `is_device()` 正交：桌面环境下也可能挂着 ADB 后端（PC 连手机跑），此时 `env("desktop")` 与 `is_device()` 同时为真。
- 需要「只有窗口模式才成立」的前提时用 `is_device()` 取反——按键、光标位置、前台焦点这些概念在设备端不存在。
- `env()` 是**查询**，`check_env()` 是**断言**：前者用于分支，后者用于在脚本开头一次性拒绝不该跑的环境。
- `is_unattended()` 与 `pause()` 配套：需要人工介入的弹窗（如二级密码）在无人值守时应自行返回并结束，具体写法见
  [06.2-system-interaction.md](06.2-system-interaction.md)。

```
if is_device()
    log info "设备端执行，跳过键盘快捷键分支"
end
```

### 图色

| 函数 | 签名 | 说明 |
|---|---|---|
| `pixel` | `(ref) -> [r, g, b]` | 取坐标中心点颜色 |
| `bright` | `(ref) -> int` | 中心点亮度 r+g+b（0–765） |
| `color_ratio` | `(rect, "#rrggbb", tol) -> float` / `(rect, "#lo", "#hi") -> float` | 区域内目标色像素占比 |
| `pixel_ratios` | `(rect, rules, step?) -> {name: float}` | 一帧内按多组通道关系统计像素占比 |
| `bright_segs` | `(rect, on_min, off_max) -> int` | 沿区域中线数亮→暗跳变次数 |
| `color_vec` | `(rect, center, c_lo, c_hi, margin, channel?, min_r?, max_r?, step?) -> {deg, count} \| null` | 主导通道像素相对中心的合成方位角 |
| `find_icons` | `(rect, channel, c_min, margin1, margin2?, o_max?, min_area?, min_bbox?, c_max?) -> [FoundRegion]` | 同色连通块（可 click），按面积降序 |
| `find_multi_color` | `(rect, "#anchor", [[dx, dy, "#c"], …], tol?) -> FoundRegion \| ""` | 多点找色 |

> 坐标入参是 `$ref = [scene].[region]` 的求值结果、4 元矩形字面量或 find 产出；
> 距离类参数按画布高比例。详见 [06.4-vision-functions.md](06.4-vision-functions.md)。

### 玩家档案

| 函数 | 签名 | 说明 |
|---|---|---|
| `user_get` | `(username, key) -> any \| null` | 按内部用户名读取用户资料属性，取不到返回 null |
| `profile_get` | `(key) -> float \| str \| null` | 读取 profile 值，自动识别模型；regen key 返回实时计算值 |
| `profile_set` | `(key, value) -> float \| str` | 写入 profile 值；realtime regen 自动规范化时间锚点 |
| `profile_inc` | `(key, delta?) -> float` | 增减 profile 值（delta 默认 1），返回新值；note 模型不支持 |
| `profile_model` | `(key) -> str` | 查询 key 所属模型：`"quota"` / `"regen"` / `"stock"` / `"note"`；未定义返回 `""` |
| `profile_cap` | `(key) -> int \| float` | 只读 key 定义里的上限 `cap`；未定义或定义为无上限返回 `0`（登录前判定额度用） |
| `profile_all` | `() -> dict` | 获取全部 profile 数据，regen 条目返回计算后的当前值 |
| `profile_observe` | `(key, value) -> dict` | 上报外部观测值（仅 quota 模型），同周期内拒绝更小的值 |
| `profile_declare` | `(model_type, key, definition) -> dict` | 声明工作流依赖的 profile key，不存在时按 definition 创建（幂等）；返回 `{ok, created, key}` |
| `profile_history_aggregate` | `(key, operation?, source?, change_types?, direction?, period?) -> float` | 按周期聚合当前用户的历史变动量；`period` 取 `current`（key 自身声明的周期）或周期名，省略为全部历史；支持 sum/count/min/max/avg 与来源/类型/方向过滤 |
| `profile_reject` | `(message)` | 同步变更脚本拒绝当前事务，原始写入及同步子链一起回滚 |
| `profile_locked` | `(key, username?) -> bool` | 该用户是否把这个 key 标记为失效（锁定后引擎忽略其值：读空、写拒绝、不再重置） |

### 自动剧情（燕云插件专属）

由燕云剧情插件（`lvjiang.apps.yysls_story`）在 `plugin.toml` 的
`[core].builtin_modules` 注册；该插件声明 `requires = ["yysls"]`，不加载燕云主插件就没有这三个函数，
宿主通用层不认识任何剧情概念。

| 函数 | 签名 | 说明 |
|---|---|---|
| `story_options` | `(scene, area) -> list[str]` | 返回当前对话的全部选项文本（按画面从上到下） |
| `story_pick` | `(scene, area) -> FoundRegion \| str` | 查全部文案库文件，返回当前画面中正确答案选项的坐标（`FoundRegion`） |
| `story_learn` | `(options, answer, question, scene, group, layer) -> bool` | 把一次「选项集合 + 正确答案」写回指定文案库文件 |
