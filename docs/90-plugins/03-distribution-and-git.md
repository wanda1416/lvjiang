# 外置插件分发、第三方 Git 源与离线同步声明

本文覆盖外置插件的打包分层、版本与能力筛选、第三方 Git 插件源，以及插件参与手机离线包与云端同步的声明面。

## 一、三级目录与 `.zip` / `.bin` 分发形态

| 级别 | 位置 | 加载方式 | 公开发布包 |
|---|---|---|---|
| 内置 | `src/lvjiang/apps/<name>/` | `pkgutil` 包扫描 | 随包携带 |
| 外置默认 | `plugins/<name>/`、`plugins/<name>.zip`、`plugins/installed/<name>/` | 目录扫描；压缩包展开后挂载；受管槽位按 `plugins/state.json` 激活 | 公开构建不携带，由「插件管理」按需下载 |
| 外置任意 | 任意目录 | `-reg <name>@<path>` 显式声明 | 不携带 |

- **`.zip` 展开约定**：压缩包文件名主干即插件 ID，包内含 `<name>/__init__.py` 或直接平铺均可。加载器在导入前展开到同级目录并写入 `.from-archive` 摘要标记；摘要一致直接复用，压缩包更新则重新展开；没有标记的手放同名目录优先级高于 `.zip`。
- **Public / Member 分层**：
  - `tier = "public"`：明文分发，任意用户可免激活下载、安装、启停。支持两种来源：
    1. `config/system/app.yaml` 中 `plugins.public_git_repos` 预置的官方公开 Git 仓库（默认 `ref = ""` 只读主分支，复用 `git_source.py` 的系统 `git` / 免 Git HTTPS 归档通道，push 主分支即随时更新，无需单独打包或会员密钥，且不写入第三方 `git_sources` 列表）；
    2. 静态公开索引 `PLUGIN_PUBLIC_INDEX_URL` 的明文 `.zip`（同名插件同时存在于 `site` 索引与公开 Git 仓库时，按版本号高者优先；版本号相同时 `site` 索引优先于公开 Git 仓库）。
  - `tier = "member"`：AES-GCM 密文 `.bin` 分发，通过授权回执换取一次性解密密钥。
- **索引兼容性与能力筛选（`runtime/plugins/bundle.py`）**：
  - 远端索引 `index.json` 的每个发行版本可携带 `plugin_api`、`min_host_version`、`max_host_version_exclusive`、`required_capabilities` 与 `abi`。
  - 客户端调用 `select_plugin_release(..., host_capabilities=DEFAULT_HOST_CAPABILITY_VERSIONS)` 自动过滤不兼容版本：例如要求 `min_host_version = "0.16.3"` 且 `required_capabilities = {"asset_mutation": 1}` 的插件版本不会向 `0.16.2` 宿主推送。

## 二、插件管理对话框与多来源共存

桌面端「插件管理」对话框（`src/lvjiang/ui/plugins_dialog.py`、`src/lvjiang/ui/plugins_git_tab.py`）提供 **「已安装」「插件中心」「第三方插件」** 三个页签：

- **多来源共存**：同一插件 ID 若同时存在于外置目录（`plugins/<id>/`）与受管槽位（`plugins/installed/<id>/`），`discover_all_manifests()` / `inspect_installed_plugin_candidates()` 会同时列举两者，在「已安装」页签（`启用 / 插件 / ID / 来源 / 版本 / 前置依赖 / 状态` 7 列）分行展示。
- **唯一生效来源**：同一插件 ID 不得同时勾选多个来源，保存时会弹窗拦截并拒绝写入；选中单一来源后写入 `session.json` 的 `plugins.preferred_sources`，下次启动按该首选来源挂载。
- **下载默认不启用**：无论从「插件中心」还是「第三方插件」新下载的插件，完成后均**默认不启用**（自动写入 `session.json` 的 `plugins.disabled`），也不会弹窗询问重启；需由用户前往「已安装」页签主动勾选并保存。

## 三、第三方 Git 插件源

实现位于 `src/lvjiang/runtime/plugins/git_source.py`，支持从任意 Git 仓库与分支安装、更新和卸载插件：

- **拉取通道与安全加固**：直接调用系统 `git` CLI，原生支持 SSH（如 `git@github.com:user/repo.git`）与 HTTPS 仓库；未检测到系统 `git` 时第三方插件功能不可用。所有 `git` 命令强制禁用 `core.hooksPath`、`protocol.ext.allow`、`submodule.recurse` 与 `core.fsmonitor`，并禁止交互式凭据弹窗。
- **仓库布局与静态扫描**：拉取到 `plugins/git_repos/<repo_id>/` 后仅静态读取 `plugin.toml`（绝不导入插件代码），支持三种布局：
  1. 仓库根目录即插件（`<repo>/plugin.toml`）；
  2. 一级子目录即插件（`<repo>/<id>/plugin.toml`）；
  3. `plugins/` 子目录即插件（`<repo>/plugins/<id>/plugin.toml`）。
- **槽位物化与更新**：安装通过 `store.install_plugin_dir()` 校验版本与能力兼容性、拒绝符号链接逃逸与覆盖内置插件，剔除 `.git/` 与缓存文件后写入 `plugins/installed/<id>/<ver>-<commit8>/` 不可变槽位，并在 `plugins/state.json` 记录 `origin = "git"`、仓库地址、分支与 commit。检查更新通过轻量 `git ls-remote` 对比远端 commit（开发分支同版本号提交也能识别更新）；移除仓库源仅删缓存与源记录，不影响已安装插件。
- **切换分支**：「已添加仓库」表的分支列异步读取远端分支（含「默认分支」项）。选择新分支并确认后调用 `switch_git_source_ref`：先同步并扫描新分支，再原地替换源记录并清理旧分支缓存，失败则保留旧源与旧缓存；同一 URL 的目标分支已作为独立源存在时拒绝重复添加；切换不会自动重装已安装插件（分支变化计入可更新），有插件安装中时禁止切换与刷新。
- **风险确认门禁**：首次点击「第三方插件」页签时会拦截并弹出风险提示，说明插件在律匠进程内执行任意 Python 代码以及管理员权限继承风险；用户确认后持久化到 `session.json` 的 `plugins.third_party_risk_accepted`。

## 四、离线包与云端同步声明面

手机端的配置下发、数据库同步与历史回传均由公共层执行，**公共层不认识任何插件领域词汇**。`system` / `local` 配置文件按层下发（顶层 `layouts/`、`references/` 按所选方案过滤），插件只需在 `plugin.toml` 中声明以下附加项：

| 清单字段 | 路径基准 | 公共层用途 |
|---|---|---|
| `[core.offline].session_files` / `static_session_files` | 相对 `config/session/` | 追加会话级文件到离线包；安装时按白名单处理 |
| `[core.offline].database_files` | `config/session/` 内文件名 | 公共同步器统一对 SQLite 做 backup 与完整性检查 |
| `[core].sync_document_modules` / `sync_user_documents` / `sync_session_documents` | 模块路径 / 相对路径 | 注册账号云同步的文档 kind 与后缀 |
| `[core.history].channels` | 函数（返回 `HistoryChannel` 元组） | 手机历史独立回传通道（不走配置下发） |
| `[core.lifecycle].on_config_reload` | 回调列表 | 手机装完外部配置快照后清掉插件只读缓存（不重注册 UI、不执行任务） |

两条纪律：

1. 声明面只描述「文件/表属于谁」，不在公共层加领域分支，也不在插件内复制打包/同步逻辑。
2. 新增数据库必须明确归类为配置下发（`[core.offline].database_files`）、历史回传（`[core.history].channels`）或纯本地，漏声明不会报错但手机端会缺数据。
