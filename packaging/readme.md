# 律匠发布流程 — AI Agent 操作手册

本文档描述律匠（lvjiang）项目的标准发布流程。AI Agent 在执行 `/release` 或用户要求发布新版本时，应严格按以下步骤操作。

仓库级授权边界、普通提交/推送规则以及发布前提交整理原则见
[`AGENTS.md`](../AGENTS.md)。若需要改写 `master..dev` 历史，必须先按其中的备份、
tree hash 校验和精确 `--force-with-lease` 流程执行；本文件继续作为版本准备、标签、
打包和 GitHub Release 的完整规范。

“准备发布”与“正式发布”是两个阶段：前者完成版本文件、发布说明和验证，不自动授权
合入 `master` 或推送标签；后者才执行下文第四、第五步。若开发者要求二次确认，AI Agent
必须在更新 `master` 和创建标签前停下等待。

---

## 前置条件

- 所有功能代码已提交并推送到 master 分支
- 子模块已同步检出：`git submodule update --init --recursive`（确保 `plugins/yysls-plugins` 就绪；CI 与 Release 工作流均已配置 `submodules: recursive`）
- 本地全量 CI 门禁全部通过（与 `.github/workflows/ci.yml`、`release.yml` 对齐，一律在仓库 `.venv` 内执行）：
  1. **Lint（ruff）**：`python -m ruff check src tests scripts plugins/yysls-plugins`（若检出 `plugins/mcp_server`、`plugins/tests/mcp_server` 一并纳入）
  2. **类型检查（mypy）**：必须**裸跑** `python -m mypy`（不要传单文件路径，传路径会覆盖 `pyproject.toml` 中的 `[tool.mypy] files` 清单，导致漏检其他源码文件）
  3. **文档门禁**：`python scripts/ci/docs_check.py` 与 `python scripts/ci/docs_index.py --check`；若存在 `plugins/mcp_server/build_bundle.py`，同时构建临时发行目录并执行 `python scripts/ci/docs_check.py --bundle <临时目录>`
  4. **配置版本完整性**：`python scripts/ci/add_content_version.py --check`
  5. **全量测试（pytest）**：`python -m pytest tests plugins/yysls-plugins/tests plugins/tests -n auto`（未检出 `plugins/tests` 时仅跑 `tests plugins/yysls-plugins/tests`；子进程环境需保留 `USERPROFILE`/`HOME`）
- 当前工作区无未提交的变更（除待发布的版本号变更外）

---

## 标准发布流程

默认使用 GitHub Actions 发布。功能与发布准备提交合并进 `master` 后，只需在
`master` 当前发布提交上创建并推送语义化版本标签；`.github/workflows/release.yml`
会在隔离的 Windows runner 中完成校验、测试、打包和 GitHub Release 发布。

### 第一步：对比功能差异

对比当前 master 与上一个发布版本之间的 commit 差异，梳理新增功能、修复、重构等内容。

```powershell
# 查看上一个发布版本的 tag 或 commit
git log --oneline docs/50-releases/**/v*.md | Select-Object -First 5

# 对比上一个版本到当前的所有变更（以 0.1.1 为例）
git log 0.1.1..HEAD --oneline
```

### 第二步：编写发布声明

在 `docs/50-releases/` 顶层创建新版本发布文档（如 `docs/50-releases/v0.15.15.md`），
格式参考已有发布文档。**当前发布中的版本一律留在顶层**；等下一个版本发布时，
再把上一版归档到对应的系列子目录（`v0.15/`、`v0.13/`、`v0.10-v0.12/` 等），
这样发布链路始终只处理顶层文件。
发布不得批量刷新全库文档的日期、基线或“最后更新”描述。正文未实际修改的
文档保持原样；版本基线不同于当前应用版本，不构成文档检查失败。

文档首个一级标题必须以 `vX.Y.Z` 开头；自动发布会直接使用该行作为 GitHub
Release 标题，确保发布页面与历史版本维持一致。

**发布声明冻结原则（强制）：**

- 用户确认定稿，或发布准备提交创建后，发布声明即冻结。只有实际阻断发布的问题才允许修改；修改前说明具体阻断点，并限制在必要范围。
- 测试数量、运行耗时、验证勾选、提交数量更新及文字润色均不是阻断性问题。不得为这些内容反复修改发布声明或发布手册，也不得另起提交。
- 发布期间的实际验证结果、CI 状态和产物核验通过执行反馈报告，发布声明不作为进度看板。
- 版本文件、发布声明和必要索引应在定稿前一次整理为发布准备提交；提交用于交付可审阅的变化，不用于记录每次验证或统计更新。
- 标签已推送后，不得为非阻断事项修改发布基线、移动标签或追加发布准备提交。阻断性失败仍按本文失败处理规则执行；Release 已发布后只能递增版本。

**必须包含的章节：**
- ⚠️ 不兼容变动与升级指引（**放在最前面**；本版本无则明确写「本版本无不兼容变动」）
- ✨ 新增功能
- 🔧 修复
- 📦 重构
- 📚 文档
- 📝 变更统计（仅收录定稿前已确认的统计，后续验证结果通过执行反馈报告）
- ⚠️ 免责声明
- 📄 许可证

**⚠️ 不兼容变动章节（最重要，优先级高于其余所有章节）：**

用户升级后第一时间需要知道的是「我原来的东西还能不能用、要不要动手改」。这一节写不全，用户就会在升级后遇到无法自行解释的异常，且往往归因为「新版本坏了」。

**每条必须写清三件事**，缺一不可：

1. **现象** — 用户会观察到什么（而不是内部实现改了什么）
2. **原因** — 一句话说明为什么变
3. **如何调整** — 用户要做的具体操作；若无需操作要明确写「无需操作，自动迁移」

**必须逐项排查的不兼容来源**（对照 `git diff <上一 tag>..HEAD` 逐类确认）：

| 类别 | 排查方式 | 典型后果 |
|------|---------|---------|
| 默认值变更 | `git log -p -- src/lvjiang/core/config/models.py` | 存量用户保留旧值、与新文档不符 |
| 配置结构 / 存储位置迁移 | 搜索本周期新增的迁移函数、`session.json` 节点变化 | 旧配置读不到，设置像是「丢了」 |
| 系统配置语义变更 | `git diff <tag>..HEAD -- config/system` | 同样的输入产出不同结果 |
| 校验变严 | 新增的 raise / 校验函数 | 原本能跑的用户内容被拒 |
| DSL / `.wf` 语法与内置函数 | `git diff <tag>..HEAD -- src/lvjiang/workflows` | 用户自写脚本报错 |
| 键名 / 场景 / 区域重命名 | 布局与场景 yaml 的 key 改名 | 引用旧名的脚本或本地覆盖失效 |
| 快捷键 / 交互默认值 | `HotkeyConfig` 等默认值 | 文档说 A、实际还是 B |
| 数据落盘格式 | profile / 遥测 / 报告字段 | 历史数据读不出或被服务端丢弃 |

**注意 config 分层的三个坑**（这类问题在发布说明里不写清，用户永远排查不出来）：

- `config/local` **无条件**优先于 system。用户自己改过 / 重画过的那份配置，系统修正**到不了他**。凡是修了系统配置的，都要提示「若你改过这项，需要手动同步或删除本地覆盖」。
- 官方配置预置及在线内容的发布核对统一按独立 admin 仓库的
  `docs/40-development/03-config-packaging.md` 执行。
- Android 的 `versionCode` 仅用于应用升级；官方 system 预置以内容摘要更新，个人配置不入包。
- **`config/system` 在升级时按通道清理，各通道能力不同**。它随包分发、用户侧只读
  （用户改动落 `config/local`），所以升级必须做到「与包内容完全一致」而不是「覆盖
  同名文件」——否则上游删除或移动过的文件会永远留在用户机器上：`.wf` 换个目录就变
  成两份同 id 脚本（一份生效一份幽灵，编辑器标红冲突），被删掉的场景、布局、参照图
  继续以旧内容加载。当前状态：

  | 通道 | 清理行为 |
  |------|---------|
  | Windows 安装器 | 只做当前用户安装（`PrivilegesRequired=lowest`，不提供全机安装：应用运行期要写安装目录内的 `config/` 与 `logs/`）。`[InstallDelete]` 在拷文件前清空 `{app}\config\system`、`{app}\config\i18n`、`{app}\config\updates` 与 `{app}\_internal`；`updates` 是下载缓存与 r0 副本，重装后由客户端重建，`config/local`、`config/session` 不动 |
  | Android APK | 新预置代次整目录更新官方 system，保留 local/updates/session/DB；PC 同步校验后分域逐文件安装（system/local 镜像、session 按清单覆盖），不提供整包备份与事务回滚 |
  | Windows 便携版 ZIP | **不清理**，用户必须解压到新目录，见下方打包产物说明 |

  三条通道都保留 `config/local` 和 `config/session` 的个人数据。`config/session/` 为
  纯粹的用户运行时目录，不再随包生成 `baseline.json`；安装器严守不触碰 `config/session`
  的红线，只清理早期遗留的 `config/system-baseline.json`，老版本残留的 `config/session/baseline.json` 会被直接忽略。
  Android 的 PC 同步与应用升级不同：用户确认后会覆盖手机的
  local/session 和 DB，默认保留手机任务参数及手机独有用户（可取消），不回传手机结果。

**🔧 修复章节的收录原则：**

只收录「上一版本已存在、本版本修复」的问题。如果某个 bug 是本版本引入并在同一版本内修复的（即用户从未在上一版本中遇到过），则**不写入发布声明**——它属于开发过程的内部修正，不是用户可感知的变更。

判断方法：追溯 fix commit 对应的引入 commit，如果引入 commit 在上一个版本 tag **之后**，则该 fix 不收录；如果引入 commit 在上一个版本 tag **之前或就是**上一个版本，则收录。

> 注意：这条排除原则**只适用于 🔧 修复章节**。不兼容变动一节按「相对上一发布版本的净差异」写——本周期内引入又调整过的破坏性变更，只要最终状态与上一版本不一致，仍要写。

### 第三步：更新版本号

**需要更新的文件（不可遗漏）：**

| 文件 | 字段 | 说明 |
|------|------|------|
| `pyproject.toml` | `version = "X.Y.Z"` | Python 包版本号 |
| `android/app/build.gradle.kts` | `versionName = "X.Y.Z"` | Android APK 版本名 |
| `android/app/build.gradle.kts` | `versionCode = N` | 每次对外发布递增，含测试/预发布；与配置同步无关 |
| `src/lvjiang/_version.py` | `__version__ = "X.Y.Z"` | 手动改成待发布版本号，与 `pyproject.toml` 一致 |

> **关于 `_version.py`：** 这个文件手动维护并提交。约定是**进入新版本开发时就把三处
> 版本号一起改成待发布版本**（`chore: start X.Y.Z development`），这样开发环境、源码
> 安装和 Android 侧读到的都是真实版本，而不是一个占位值。打包时
> `packaging/inject_version.py` 仍会以 `pyproject.toml` 为准**二次覆写**一次，作为
> 手改遗漏的兜底；两边不一致会打印警告，并以 `pyproject.toml` 为准。

### 第四步：提交并合并发布准备

在打标签之前提交版本号与发布说明，并确保该提交已进入远端 `master`：

```powershell
git add pyproject.toml uv.lock android/app/build.gradle.kts src/lvjiang/_version.py docs/50-releases/
git commit -m "chore(release): prepare vX.Y.Z"
git push
```

如果版本号在开发之初就已经改好，这一步 `_version.py` 不会有变更，属正常情况。

### 第五步：推送标签，自动打包发布（推荐）

确保本地位于已经推送到 `origin/master` 和 `public/master` 的同一发布提交，然后执行：

```powershell
git tag X.Y.Z
git push origin X.Y.Z
git push public X.Y.Z
```

`origin` 与 `public` 必须同时保有同名标签，且两个远端的 `master` 和标签都指向同一
发布提交。`origin` 用于保持私有开发仓库的版本历史完整，`public` 的标签负责触发公开
发布工作流。任一远端推送失败时都应停止并修复一致性，不能把只存在于单个远端的标签
视为发布完成。

Release 工作流先统一校验，再由 Windows 与 Android 各自构建并上传 artifact，最后一个作业
统一创建 Release。

**为什么拆开发布**：如果让 Windows 作业先发布、Android 作业再补传 APK，APK 构建一失败
就会留下一个缺产物的已发布版本——而 Release 一旦发布禁止移动标签，只能递增补丁版本
重发。拆成「两边都产出，最后统一发布」就是要么全有要么没发。

`build-windows`：

1. `validate` 作业使用 `scripts/ci/check_release.py` 校验正式/测试标签与三份源码版本字段完全一致，
   并校验 `uv.lock` 里项目自身版本与 `pyproject.toml` 一致（锁文件落后即失败）；
2. 确认 `docs/50-releases/[<系列>/]v<版本>.md` 存在、一级标题以 `v<版本>` 开头；
   正式标签提交必须属于远端 `master`；
3. 检查配置 `content_version` 完整性，运行 Ruff、mypy 与全量 pytest；
4. 执行 `packaging\\package.bat`，并强制检查 ZIP 和 Inno Setup 安装器均已生成。

`build-android`（Ubuntu runner）：

1. 校验 `versionName` 与标签一致；统一门禁要求 `versionCode` 严格大于全部已有应用标签记录的值（包括测试标签）
   （仅用于应用升级；配置另由 PC 下发）；
2. 从 secret 还原 keystore 并写出 `keystore.properties`，缺 secret 立即失败；
3. `:app:assembleRelease`；
4. 用 `apksigner` 独立核验签名人：必须不是 debug 证书，且指纹与
   `android/release-cert-sha256.txt` 一致。详见 `android/README-signing.md`。

`publish`：

1. 取两个作业的 artifact，确认四个产物（便携 ZIP / 安装器 / APK / Agent ZIP）都在且非空；
2. 生成覆盖四者的 `SHA256SUMS.txt`；
3. 创建 GitHub Release，使用版本发布文档的一级标题和正文，上传四个产物与校验和；b/rc 包标记 Pre-release，正式包标记 Latest。

任何一步失败都不会发布 GitHub Release。临时故障可直接重新运行该 workflow；
需要修改代码时，只能在 Release 尚未发布的前提下删除失败标签，修复并合并后再
重新创建。已经发布的标签禁止移动，后续修复应递增补丁版本。

### 第六步：本地打包（仅用于排障）

运行打包脚本，生成 Windows 发布包：

```powershell
packaging\package.bat
```

打包产物：
- `dist/lvjiang/lvjiang.exe` — 可执行文件
- `dist/lvjiang-vX.Y.Z-win64.zip` — 发布压缩包（便携版）
- `dist/lvjiang-vX.Y.Z-win64-setup.exe` — Windows 安装包（推荐）
- `dist/lvjiang-agent-vX.Y.Z.zip` — 外部 Agent 的公开文档与接口 schema（不包含本机接入令牌或用户数据）；
  仅检出 `plugins/mcp_server` 的开发版生成，公开构建与发布流水线不产出（Agent 能力随插件分发）
- `dist/lvjiang/plugins/<name>.zip` — 外置插件，一个插件一个包（仅开发版检出
  `plugins/` 时生成；公开构建不含，宿主首次加载时展开成同名目录）

APK 由发布流水线产出（`dist/lvjiang-vX.Y.Z.apk`），本地排障用
`cd android && ./gradlew :app:assembleDebug`——debug 变体不需要签名密钥。
本地跑 `assembleRelease` 需要 `android/keystore.properties`，缺它会直接失败
而不是退回 debug 签名。

> **便携版升级必须解压到新目录。** ZIP 由用户自行解压，没有任何一方能删除旧文件，
> 就地覆盖会留下上一版已经删除或移动过的 `config/system` 内容。发布说明里给便携版
> 用户的指引固定是「解压到新目录，再把 `config/local`、`config/session` 拷过去」。
> `config/session/` 不再包含随包预置的 `baseline.json`，直接拷贝不会误伤在线更新；
> 可跳过 `_cache/`、`.locks/` 或旧版 `content.json`、`config.lock`（修订索引会在启动时重建）。
> 安装器和 APK 已各自清理，不需要这条提示。

打包脚本会自动：
1. 从 `pyproject.toml` 读取版本号注入到 `src/lvjiang/_version.py`
2. 调用 PyInstaller 构建
3. 复制配置、ADB、scrcpy 等运行时依赖，并调用 `packaging/preinstall_plugins.py` 从 `plugins/yysls-plugins` 生成预装插件种子目录 `dist/lvjiang/data/plugins_seed`（首次启动自动播种到受管插件库）；若检出 `plugins/mcp_server`，构建明确收录的
   Agent 文档与 schema，放入 `dist/lvjiang/docs` 并输出独立 Agent ZIP（公开构建不含），
   保留 `10-game`、`30-architecture`、`guide`、`70-agent` 的原目录；安装升级清理这些官方文档目录与旧 `agent` 目录
   - **`config/system` 之外还要带 `config/i18n`**：界面语言下拉框扫描
     `config/i18n/*.yaml` 的 `meta.display_name`，漏带时只会显示简体中文且不报错
     （0.15.11 就是这样丢掉英文选项的）。打包后用
     `dir dist\lvjiang\config\i18n` 确认 `zh_CN.yaml`、`en_US.yaml` 都在。
4. 压缩为 zip
5. 调用 Inno Setup 生成安装包（需安装 [Inno Setup 6](https://jrsoftware.org/isdl.php)）

> **注意：** 如果未安装 Inno Setup，本地脚本会跳过安装器构建；GitHub Release
> 工作流会把安装器缺失视为失败。打包会按 `pyproject.toml` 覆写
> `src/lvjiang/_version.py`——版本号已经改对时这是空操作；如果产生了 diff，说明
> 之前漏改，应当把这个变更一并提交。

---

## 版本号规范

版本发布与比较采用 PEP 440 的规范子集，正式版本使用 `MAJOR.MINOR.PATCH`。
测试版为 `X.Y.ZbN`，预发布候选为 `X.Y.ZrcN`，N 从 1 开始。
顺序示例：`0.15.0b2 < 0.15.0b10 < 0.15.0rc1 < 0.15.0`。
既有四段正式修订继续支持运行时比较，不作为测试版命名，也不扩展自动正式发布入口。

- **MAJOR**：不兼容的 API 变更
- **MINOR**：向后兼容的功能新增
- **PATCH**：向后兼容的问题修复

### 测试与预发布入口

测试发布也必须明确获得用户授权；普通功能实现不授权修改版本号、versionCode、
创建标签或公开测试源码。测试准备同步三份版本字段、递增 versionCode，并提供
`docs/50-releases/<系列>/vX.Y.ZbN.md` 或 `vX.Y.ZrcN.md`，明确标注测试性质及已验证边界。
不把测试版本说明冒充正式声明。

测试标签可指向独立测试提交，不要求先合入 master，但需要把用户授权公开的源码
提交及同名标签同步到相应远端，不能夹带私有内容。公开标签触发完整 Release 流水线。
公开仓库支持手动运行 Release，输入已存在的测试标签；该入口拒绝正式版本。
工作流文件需先存在于 GitHub 默认分支，网页才提供手动运行入口。

`bN`/`rcN` 自动发布为 GitHub Pre-release，使用 `--prerelease --latest=false`；
正式版维持 `--latest`。普通客户端仍只查询 releases/latest，不自动提示测试包；
安装测试版的用户在同目标正式版上线后可收到升级提示。测试包仍需全部测试、
Windows/Android 构建、签名核验及四项产物检查，不允许绕过失败门禁。
已发布的测试标签也不能复用，修复后递增 b/rc 编号；正式版 APK 的 versionCode
必须超过所有已发布测试包，不能直接沿用测试前的版本码。

测试版本的配置仍按目标三段系列匹配，但 r0 与状态放在完整测试版本目录，
例如 updates/v0.15.0b1，不能与 updates/v0.15.0 混用。详见
[测试与预发布需求](../docs/30-design/02-decisions/04-platform/17-prerelease.md)。

---

## 检查清单

发布前逐项确认：

- [ ] `pyproject.toml` 版本号已更新
- [ ] `src/lvjiang/_version.py` 版本号已更新（通常在进入本版本开发时就已改好）
- [ ] `android/app/build.gradle.kts` versionName 已更新
- [ ] `android/app/build.gradle.kts` versionCode 已按正式发布递增（与 config/布局下发独立）
- [ ] `docs/50-releases/<系列>/vX.Y.Z.md` 发布文档已编写
- [ ] **不兼容变动已逐项排查**（对照上表八类），每条都写了「现象 / 原因 / 如何调整」；确认无不兼容时也已明确写出
- [ ] 文件修订号由实际保存自动递增，不为发布批量提升；在线配置发布按应用系列及 rN 管理，与 content_version 无关。会被 `config/local` 遮蔽的内容已在发布说明里提示用户
- [ ] `python scripts/ci/add_content_version.py --check` 通过（存量/新增文件的版本字段齐全；命令在仓库 `.venv` 内执行，见 `AGENTS.md` 2.11）
- [ ] `uv.lock` 里 `lvjiang` 的版本与 `pyproject.toml` 一致（改动版本号后在仓库 `.venv` 里跑 `uv lock`；不一致时 `check_release.py` 会拦下）
- [ ] 所有变更已提交并推送
- [ ] 发布提交已进入 `origin/master` 和 `public/master`，且两者指向同一提交
- [ ] `X.Y.Z` 标签与 `pyproject.toml` 一致，已同时推送到 `origin` 和 `public`，且指向同一提交
- [ ] GitHub Release 工作流三个作业全部通过（含 Android 版本号校验与签名核验）
- [ ] 云端 `packaging/package.bat` 打包成功，版本注入校验通过
- [ ] GitHub Release 已发布，ZIP、安装器、APK 和 `SHA256SUMS.txt` 已上传

---

## 常见错误

1. **遗漏 Android 版本号**：`android/app/build.gradle.kts` 的 versionName 和 versionCode 必须同步更新
2. **`_version.py` 与 `pyproject.toml` 不一致**：三处版本号应在进入新版本开发时一起改；
   打包脚本的二次覆写只是兜底，靠它会让开发期的日志、统计和「关于」对话框显示上一版本号
3. **versionCode 未递增**：正式发布必须递增 Android 应用版本码；业务配置变更需要用户从 PC 再次同步，不再靠 APK 解压更新
4. **未运行 CI**：发布前必须确保 ruff + mypy + pytest 全量通过
