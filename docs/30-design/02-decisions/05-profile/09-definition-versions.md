# 定义版本与冲突裁决

> 状态：已实现。

定义（`config/session/profile.yaml`）和页面结构（`config/session/profile.json`）是两条通道：

- 定义进分钟同步：服务端只追加历史版本，客户端优先快进，双边分叉时按上次成功同步的云端版本做 key 级三方合并；可在总览工具栏「历史版本」查看并切换。
- 页面结构手动上传/下载：服务端按**多版本槽位**管理（不自动同步），支持上传时选择「更新已有版本」或「新建一个版本」，下载时从已保存版本中选择一份。

相关决策：[页面结构](06-overview-layout-sync.md)、[账本同步](08-profile-sync.md)。

## 1. 服务端

两张版本表：`profile_definition_versions`（只追加历史，主键 `(account_id, version)`，最新版为 `MAX(version)`）与 `profile_layout_versions`（多版本槽位，主键 `(account_id, version)`，支持 `name` 与 `updated_at`，最近更新优先）。

服务端不解析 YAML 或 JSON，payload 原样存放。

- 定义写入：用一条 `INSERT … SELECT MAX(version)+1 … WHERE MAX(version)=expected`；`changes` 不是 1 直接返回 409 `{error:"conflict", definition: meta}`。未带 `expected_version` 的旧客户端还受「历史摘要守卫」约束：若上传的 `sha256` 已出现在该账号历史版本中，直接回 409 让其拉回最新版，防止双旧机乒乓或把新版本回滚成旧版（旧机真正的新修改仍可追加并标 `legacy=1`）。
- 页面结构写入：
  - `target_version`：带可选 `expected_sha` 原地更新该槽位（不新建版本），摘要不符返回 409，版本不存在返回 404。
  - `create_new: true`：分配 `MAX(version)+1` 新建槽位，可附带 `name`。
  - 两者都缺席时兼容旧客户端：原地更新最近一份，无则建 `version=1`。
- `GET` 不带参数：最新一份，含 payload；`action=list`：版本列表（含 `size`，不含 payload）；`version=N`：读取指定版本（无则 404，非正整数 400）。
- `/api/sync/state` 的 `definition_sha256` 取定义最新行、`layout_sha256` 取页面结构最近更新行；没有行时版本字段为 null。

迁移 `0030_profile_versions.sql` 把旧单行表的每一列拷进 `version=1`，不删旧表。部署完成后立刻执行 `server/scripts/drop_profile_singleton.sql`。账号注销、清空同步、导出都走版本表。

## 2. 定义同步与合并

客户端在 `account.json` 的 `profile_sync` 里记 `definition_sha` 和 `definition_version`，不再在本地额外缓存基线副本。本机有未同步改动时，同一条记录里还有 `definition_dirty_sha` / `definition_dirty_at`（这份内容开始「未同步」的时刻），只用于两边改同一原语时判新旧。

同步流程：

1. 本机 `sha` 等于云端 `sha`：只更新本地记下的版本号，不上传。
2. 本机未改（`local_sha == definition_sha`）：直接快进拉取云端最新版。
3. 云端未改（`remote_version == definition_version` 或 `remote_sha == definition_sha`）：直接带 `expected_version` 上传（1 次 PUT）。
4. 双边分叉：按记下的 `definition_version` 向服务端拉取那一份不可变正文作为基线（没有记录或查不到时退化为空文档 `{}`），做 key 级三方合并，合并结果直接上传：

| 基线 | 本机 | 云端 | 结果 |
|---|---|---|---|
| 有 | 改了 A | 没动 | 留下本机 A |
| 有 | 没动 | 改了 B | 采用云端 B |
| 有 | 改了 A | 改了 B（不同 key 或不同字段） | 两处都留 |
| 有 | 改了字段 X | 也改了 X | 按改动时刻取晚的一侧；时刻不可比取云端 |
| 有 | 改了 key | 云端删了该 key | 按改动时刻取晚的一侧：本机晚则保留，否则删除 |
| 有 | 删了 key | 改过该 key | 按改动时刻取晚的一侧：本机晚则删除，否则恢复云端 |
| 有 | 删了 key | 没动过它 | 删除 |
| 无 | 有 / 无 | 无 / 有 | 各自保留；同一个 key 两边都新建则按改动时刻取晚的一侧 |

`sources` / `uses` 按集合合并：两边新增都留，只有相对基线删掉的才删。未加载插件留下的小节（例如 `season`）和带 `key` 的条目留在原文里。

不设冲突记录、不设人工裁决：这份定义是低频编辑的配置，两边改不同 key 或不同字段天然各取各的，真撞到同一原语时按上表的时刻规则定胜负。任何被盖掉的内容都留在只追加的历史版本表里，随时能在「历史版本」里切回来。

网络错误（离线、超时、5xx）或 409 只记一笔并停止，不覆盖本机文件。镜像端（`allow_push=False`）仍是整份拉取最新版，不合并、不上传。

恢复一份旧定义：在总览工具栏点「历史版本」，选一份切换后，其内容作为新的最新版追加到云端并落盘。

## 3. 历史版本正文缓存

打开「历史版本」只拉**元数据**（`action:"list"` 不含 payload，服务端上限 100 份）；正文按版本号单独取，取到后按内容寻址缓存两层：

| 层 | 位置 | 上限 | 失效 |
|---|---|---|---|
| 内存 | `_payloads` / `_texts` / `_diffs` | 16 份 gzip、6 份文本、16 份差异 | 进程退出、`reset_definition_cache()` |
| 磁盘 | `config/session/_cache/definition-versions/<sha 前 16 位>.gz` | 100 份（与云端列表上限一致），超出按 mtime 淘汰 | 「清除同步」整目录清空 |

读路径固定为 内存 → 磁盘 → 联网，任一层命中就不再往下走；写只发生在成功解压之后。gzip 的 CRC 就是完整性校验：磁盘文件解不开就删掉并回落联网，任何磁盘错误只记 debug，不影响对话框。正文内容不可变，因此不需要 TTL、也不需要版本号校验。

代价与收益：冷启动第一次打开对话框现在是 3 请求（列表 + 最新版 + 上一版），有磁盘缓存后只剩列表 1 个；重启后点开历史版本不再重复下载。缓存只是"省一次下载"，不改变"列表只给最近 100 版"这个边界——更早的版本只能按版本号恢复。

## 4. 删除定义时的引用

定义编辑器确认保存、或者同步/恢复历史版本把本机还在的 key 删掉时，清掉仍指向它的引用：其它定义的 `sync_targets`、`interface.json` 草稿里的 `workflow_params.profile_key`（列表逐项处理）和 `profile_sort_key`、`batch.json` 里的 `profile_sort_key`、告警标识 `username:key:level:current`。写回 `interface.json` 后同步刷新 `InterfaceStore`。总览列留在 `profile.json`，不删。
