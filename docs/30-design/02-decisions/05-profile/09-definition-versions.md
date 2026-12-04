# 定义版本与冲突裁决

> 状态：已实现。

定义（`config/session/profile.yaml`）和页面结构（`config/session/profile.json`）是两条通道：

- 定义进分钟同步：服务端只追加历史版本，客户端优先快进，双边分叉时按上次成功同步的云端版本做 key 级三方合并；可在「用户数据模型定义」右上角查看并切换历史版本。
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

客户端在 `account.json` 的 `profile_sync` 里记 `definition_sha` 和 `definition_version`，不再在本地额外缓存基线副本或建 `_backup-*` 目录。

同步流程：

1. 本机 `sha` 等于云端 `sha`：只更新本地记下的版本号，不上传。
2. 本机未改（`local_sha == definition_sha`）：直接快进拉取云端最新版。
3. 云端未改（`remote_version == definition_version` 或 `remote_sha == definition_sha`）：直接带 `expected_version` 上传（1 次 PUT）。
4. 双边分叉：按记下的 `definition_version` 向服务端拉取那一份不可变正文作为基线（没有记录或查不到时退化为空文档 `{}`，保留双方各自新增），做 key 级三方合并：

| 基线 | 本机 | 云端 | 结果 |
|---|---|---|---|
| 有 | 没改 | 改了字段或删除 key | 自动采用云端 |
| 有 | 改了 | 没改 | 留下本机并上传 |
| 有 | 改了 | 也改了同一标量 | 留下本机，记冲突，不上传 |
| 有 | 改了 | 删了 key | 留下本机，记冲突，不上传 |
| 有 | 删了 | 没改 / 也删了 | 删除，并上传 |
| 有 | 删了 | 又改过 | 留下云端，记冲突，不上传 |
| 无 | 有 / 无 | 无 / 有 | 各自保留，同名同字段不同标量则冲突 |

`sources` / `uses` 按集合合并：两边新增都留，只有相对基线删掉的才删。未加载插件留下的小节（例如 `season`）和带 `key` 的条目留在原文里。

网络错误（离线、超时、5xx）或 409 只记一笔并停止，不覆盖本机文件，也不提前删除未上传成功的冲突裁决。镜像端（`allow_push=False`）仍是整份拉取最新版，不合并、不上传。

冲突记在 `_sync/definition_conflicts.json`，按云端版本和冲突 id 保存选择：`local` 或 `remote`。自动同步不弹窗，在账号页点「裁决定义冲突」记下选择，下一轮同步生效。

恢复一份旧定义的办法是在「用户数据模型定义」右上角点「历史版本」，选择并切换到目标版本后，将其作为新的最新版追加到云端并落盘。

## 3. 删除定义时的引用

定义编辑器确认保存、或者同步/恢复历史版本把本机还在的 key 删掉时，清掉仍指向它的引用：其它定义的 `sync_targets`、`interface.json` 草稿里的 `workflow_params.profile_key` 和 `profile_sort_key`、`batch.json` 里的 `profile_sort_key`、告警标识 `username:key:level:current`。写回 `interface.json` 后同步刷新 `InterfaceStore`。总览列留在 `profile.json`，不删。
