# 地图定义与地图管理

> Layer owner：`core/layout/maps.py`（数据模型与读写）、`core/recognizers/heading.py`（小地图朝向解析）、`ui/map_manager/`（对话框）
> Feeds/Affects：场景注册表（每张地图自带一个 HUD 场景）、布局（HUD 实体坐标）、后续的导航状态机与 locomotion 原语
> Stability：第一版；导航运行时尚未接入

## 为什么要单独一层

界面场景描述的是"屏幕上固定位置的控件"，坐标系是屏幕；地图描述的是"一个玩法
的可导航世界"，坐标系是底图（世界）。把撤离点塞进界面场景，缩放一变距离就
没有意义。所以地图是独立实体，只在"入口"处引用界面场景。

## 一张地图的四类文件

```
maps/{key}/map.yaml              地图定义（世界系：POI、导航模式、检测器、UI 引用）
maps/{key}/base.png              底图（二进制资产，摘要写入地图定义）
scenes/map_{key}.yaml            该地图专属 HUD 场景（创建时自动生成，分组"地图"）
layouts/{layout}/map_{key}.json  各布局坐标（场景编辑器标定；地图管理不碰坐标）
```

地图定义走 system / local / remote 三层：system 只读、"复制到本地"后修改；
`maps/*.yaml` 已注册为版本化实体。底图不是独立版本实体，地图定义通过
`base_image_sha256` 锁定与自己配套的图片；摘要不一致时拒绝加载，禁止把远程
YAML 与旧 system 图片静默拼成一张地图。远程下发二进制底图需等目录级资产机制
落地；未来若发布带底图的地图，底图仍需随应用打包。

当前开发版地图资料放在 `config/local/maps/`；配套 HUD 场景、布局坐标和
`scenes.yaml` 中的地图分组也分别放在 `config/local/scenes/`、
`config/local/layouts/` 和 `config/local/scenes.yaml`。`config/system` 不包含这批
地图资料。加载时按 key 合并场景清单，并按实体路径解析 local 文件。
开发模式编辑这批 local 实体时，地图定义、HUD 场景和布局坐标继续写回 local；
保存场景分组也保留 local 独有的分组，不把它复制进 system。

### 小地图区域为什么随地图走

每个玩法的 HUD 布局都可能不同，所以不能指向某个固定场景的 `minimap`。每张地图
自带 `map_{key}` 场景，实体集固定：

| 视图 | 实体 | 类型 | 用途 |
|---|---|---|---|
| base | `minimap` | region | 小地图可视区域，朝向解析的裁剪窗口 |
| base | `minimap_center` | point | 箭头中心 |
| base | `open_map` | region | 打开大地图；桌面靠快捷键时不标坐标、只绑 `activation_key` |
| full | `full_map` | region | 大地图可视区域，"从当前画面截取"底图按它裁剪 |
| full | `close_map` | region | 关闭大地图 |

两个玩法 HUD 完全一样时，`ui.scene` 可以指向同一个场景。

## 地图定义

```yaml
key: duchenxu
name: 渡尘墟
navigation: { mode: closed_loop }      # closed_loop（无寻路）| pathfind（游戏寻路）
north_up: true
base_image: base.png
base_image_sha256: 0123...cdef          # 导入时自动生成
ui:
  scene: map_duchenxu
  minimap: minimap
  minimap_center: minimap_center
  open_map: open_map
  full_map: full_map
  close_map: close_map
detectors:
  player_heading:
    method: concave_arrow
    hsv_lower: [18, 90, 120]           # OpenCV HSV，H 0–180
    hsv_upper: [42, 255, 255]
    window_ratio: 0.5                  # 搜索窗口边长 / 小地图短边
    min_area: 12
pois:
  - { key: exit_a, kind: exit, name: 东撤离点, x: 0.71, y: 0.23 }
```

POI 坐标是**底图归一化坐标**。`kind` 只是标签（`exit` / `spawn` / `poi`…），导航
策略按它选目标。

## 小地图朝向解析（`recognizers/heading.py`）

小地图北朝上、箭头永远居中；箭头是黄色内凹（燕尾）形，尖端方向即朝向。算法只
依赖形状：

1. 以布局标定的 `minimap_center` 为中心按 HSV 取色；未标定时才退化为小地图
   区域中心并显著提示；取离中心最近且面积足够的连通块；
2. 轮廓凸包 + 凸性缺陷：燕尾缺口是最深缺陷，缺陷两端的凸包顶点是两翼，
   **两翼中点 → 离它最远的凸包点（尖端）** 就是朝向（基线是整个箭头长度）；
3. 缺陷不明显时退化为"质心 → 最远凸包点"，置信度 ≤ 0.5；找不到箭头返回
   `None`，调用方必须停止移动。

角度约定：罗盘方位角，0° = 屏幕上方（北），顺时针为正。合成箭头在 0–355°、三种
缩放下最大误差 2.1°；这只是算法单元测试，不等于真机验收。真实截图样本、黄色
干扰物、遮挡及负样本通过离线门禁前，朝向解析只能用于诊断，不能驱动角色移动。
视角光锥不需要识别：移动时箭头 = 跑动方向，镜头朝向可由"箭头方向 − 推杆角"
反推（见需求文档）。

## 地图管理对话框

| 功能 | 落到 |
|---|---|
| 新建 / 复制到本地 / 删除 | `maps/{key}/map.yaml` + `scenes/map_{key}.yaml` + `scenes.yaml` 分组 |
| 导入底图（文件 / 从当前画面截取） | `maps/{key}/base.png`；截取时按当前布局的 `full_map` 裁剪，未标定用整帧并提示 |
| POI 标注 | 画布点击新增、点击标记选中、表格改 key/kind/name/x/y |
| HUD 场景绑定 | 下拉选场景与实体 key；"标定 HUD…"拉起场景编辑器定位到该场景 |
| 小地图朝向 | 载入截图 → 按 `minimap` 裁剪 → 识别 → 叠加图与角度；HSV/窗口参数随地图保存 |

原则：地图管理**不做区域标定**，所有屏幕坐标只有场景编辑器一个入口。

## 尚未实现

- 自动采集整张大地图、跨缩放视口匹配（同一缩放的离线截图拼接已支持，见下文）；
- POI / 玩家位置在大地图上的检测器（当前只有朝向）；
- 导航状态机与 locomotion 原语；
- 地域选择与界碑传送运行时函数；
- 远程下发底图（png 不在版本化实体内，需要时按模板目录的方式补）。

## 大世界地域目录与探查图片

地图定义现支持 `regions: [{key, name}]` 与
`surveys: [{key, name, region, image_sha256}]`。探查图片固定存放在
`maps/{map_key}/surveys/{survey_key}.png`，加载按摘要核对；复制到本地时连同
探查图片复制，删除地图时删除其登记的图片。编辑器的未保存图片先保留在内存，
保存时先检查定义文件基线，再写图片和定义；失败恢复原图片。

地图管理的“地域与探查”页登记地域并添加文件或当前画面；“底图与 POI”页可在
底图和探查图片之间切换。预览选择属于编辑器临时状态，不落盘，探查图片不允许
新增/编辑底图 POI。底图 POI 仍是底图归一化坐标，地域定位后的界碑点击位置仍属
场景/布局坐标，二者不合并。

`core/layout/map_stitching.py` 支持同一缩放、具有重叠地图纹理的截图平移拼接。
调用方必须通过有效像素掩码排除固定 UI。SIFT 匹配与 RANSAC 验证共同纹理，
只接受接近平移的匹配；无法连接全部图片时明确报错。未覆盖像素保留为空白，
选择重叠区域中离遮挡边缘更远的观察值，避免混入固定面板。

`scripts/stitch_map.py` 根据探查清单生成 `base.png`、`coverage.png` 和
`registration.json`（各原始视口在拼接画布中的像素偏移）。覆盖比例只针对本次
图片包围矩形，不表示游戏整图已采集完成。该工具不操作手机、不写地图配置，
生成结果可通过地图管理导入。它尚不支持自动探查、缩放混合拼接或导航运行时。

`base_image_complete` 记录是否经人工确认完成整图探查，默认 false；地图管理明确
显示“局部探查，待补齐”，可在基本信息中确认整图完成。拼接工具不自动将其设为 true。
