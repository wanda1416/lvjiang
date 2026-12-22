# ADR-41：插件分层分发（Public / Member）、Admin 脚本化发布与 MCP 剥离计划

- **状态**：已定稿，分阶段实施中
- **日期**：2026-12-16
- **关联契约**：[契约 A：插件装配](../../../40-reference/03-contracts/01-plugin-assembly.md)

## 一、背景与目标

1. **去重依赖与主包瘦身**：`mcp` 仅服务 Lv1 激活用户的可选本地 MCP 接入，却向主程序带入 20 个发行包（约 28 MB）。将其拆出为可按需下载的会员插件后，主程序 `pyproject.toml` 与 `lvjiang.spec` 可彻底移除 `mcp` 依赖树。
2. **插件分层分发**：将外置插件划分为 **公开插件（`public`）** 与 **会员插件（`member`）**：
   - `public`：明文 `.zip` 分发，任意用户可免激活下载、安装、启停。
   - `member`：AES-GCM 密文 `.bin` 分发，复用现有 Cloudflare Worker `package_keys` 与 Ed25519 激活回执授权换取一次性解密密钥。当前 `plugins/` 下 `flow_schedule`、`yysls_premium` 与 `mcp_server` 的清单 `tier` 为 `member`；`yysls_quiz` 为 `public`。
3. **版本解耦（避免宿主发版牵连全量重打插件）**：插件由自身 `version`、`plugin_api`、`min_host_version`（及可选 `max_host_version_exclusive`）和 `abi` 声明兼容范围。只要宿主 `PLUGIN_API_VERSION` 与 Python 次版本不变，宿主发布新版本无需重新打包已有插件。
4. **桌面打包策略兼容**：GitHub CI 公开构建不含私有 `plugins/` 仓库，正常产出无外置插件的精简主包，用户通过「插件管理」按需下载；本地维护者构建（`package.bat`）继续保留 `if exist plugins` 逻辑，按需内置。
5. **Admin GUI 调用脚本模式**：编译打包与站点发布均沉淀为独立 CLI 脚本（`scripts/plugins/build_plugin.py`、`admin/scripts/publish_plugin.py`），Admin 控制台通过子进程调用脚本并流式展示日志，保证本地 GUI 与 CLI/CI 行为完全一致。

## 二、站点存储结构（对齐 `admin/site/lvjiang/{public,member}`）

```text
admin/site/lvjiang/plugin/
├── public/
│   ├── index.json
│   └── packages/<plugin_id>/<version>/<plugin_id>-<version>-<abi>.zip
└── member/
    ├── index.json
    └── packages/<key_id>.bin
```

- 公开索引地址：`https://wanda1416.github.io/lvjiang/plugin/public/index.json`
- 会员索引地址：`https://wanda1416.github.io/lvjiang/plugin/member/index.json`
- 会员插件复用 Cloudflare Worker 现有 `POST /admin/keys/register` 与客户端授权接口，使用独立 AES-GCM 附加认证数据 `AAD = b"lvjiang-protected-plugin-v1"`，与配置包（`lvjiang-protected-bundle-v1`）物理隔离。

## 三、插件清单与本地存储契约

### 1. `plugin.toml` 扩展字段

```toml
schema_version = 1
id = "flow_schedule"
name = "任务调度"
summary = "多任务队列编排、定时触发与手机端批量投递"
version = "1.0.0"
plugin_api = 2
min_host_version = "0.15.28"
# max_host_version_exclusive = ""   # 默认不封顶；仅在未来某宿主破坏兼容时填写
tier = "member"                     # "public" | "member"
required_features = ["lv1"]         # public 为 []
abi = "py3-none-any"                # 纯 Python 固定 py3-none-any；含原生依赖如 cp312-win_amd64
vendor_dir = ""                     # 含第三方依赖时填 "_vendor"
environments = ["desktop", "headless"]
i18n_dir = "i18n"
```

### 2. 本地不可变版本目录（解决 Windows `.pyd` 文件锁）

```text
<WRITABLE_ROOT>/plugins/
├── downloads/                      # 下载暂存区（.part / .bin）
├── installed/
│   └── <plugin_id>/<version>-<short8>/
│       ├── plugin.toml
│       ├── __init__.py
│       └── _vendor/                # 可选，加载前 sys.path.append
├── state.json                      # active 指针、enabled 状态、pending_gc
└── cache/
    ├── public_index.json
    └── member_index.json
```

升级或卸载含 `.pyd` 的插件时不原地删除旧目录，只切换 `state.json` 指针并将旧目录写入 `pending_gc`，在下次 `_bootstrap()` 加载任何插件前统一清理。

## 四、分阶段实施路线

1. **阶段 1（契约、加密信封与构建/发布脚本）**：
   - 扩展 `PluginManifest` 与 `check_manifest_compatibility()`（支持 `max_host_version_exclusive`、`tier`、`required_features`、`abi`、`vendor_dir`）。
   - 新增 `src/lvjiang/runtime/plugins/bundle.py`（插件包安全校验、AES-GCM 加密/解密、索引解析与版本兼容选包）。
   - 补齐 `plugins/{flow_schedule,yysls_premium,yysls_quiz}/plugin.toml`。前两个与 `mcp_server` 为 `member`，`yysls_quiz` 为 `public`。
   - 新增 `scripts/plugins/build_plugin.py` 与 `admin/scripts/publish_plugin.py`（含 `admin/src/lvjiang/admin/publishing/plugins.py`）。
2. **阶段 2（宿主下载器与插件管理 UI）**：
   - 新增 `src/lvjiang/runtime/plugins/store.py`，接入 `public`/`member` 索引拉取、下载校验、授权解密、不可变目录安装与 `pending_gc`。
   - `loader.py` 接入 `installed/` 挂载、`_vendor/` 挂载与 `required_features` 门禁。
   - 升级 `src/lvjiang/ui/plugins_dialog.py`（已安装 + 插件中心，含下载/更新/卸载/Lv1 引导）。
3. **阶段 3（Admin GUI 控制台集成）**：
   - 在 `admin/src/lvjiang/admin/workbench/` 新增「插件发布」页，以子进程脚本模式调用 `build_plugin.py` 与 `publish_plugin.py`，支持勾选指定插件编译、流式日志、发布前预览与一键推送。
4. **阶段 4（`mcp` 拆出为 `mcp_server` 会员插件与主包瘦身）**：
   - 宿主 `agent_mcp.py` 瘦身为纯标准库协议层，`PluginHost` 增加 MCP 传输工厂扩展点，`agent_page.py` 未安装时引导至插件管理。
   - `scripts/ci/build_agent_bundle.py` 改为纯标准库导出 `tools.json`。
   - 新建 `plugins/mcp_server/`（带 `_vendor/` 依赖裁剪），从主仓 `pyproject.toml` 与 `packaging/lvjiang.spec` 移除 `mcp` 依赖树并收紧 `test_dependency_declarations.py`。
