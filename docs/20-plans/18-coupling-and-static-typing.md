# 主代码解耦与静态扫描恢复方案

## 背景与现状基线

对 `lvjiang` 源码包（771 个 Python 文件、229,423 行）的 AST 扫描与 `mypy` 实测显示，当前代码库具备良好的外部边界，但内部存在明显的静态分析盲区与巨型宿主机群耦合。

### 已守住的正向边界

- **插件隔离**：`core` / `workflows` / `ui` / `i18n` 对 `lvjiang.apps` 命名空间的静态或动态导入均为 0，已由 `tests/test_app_dependency_gate.py` 门禁锁死。
- **无头边界基本清晰**：`core` 与 `workflows` 对 `ui` 零导入；`core` 仅 `lvjiang.core.desktop.hotkey_native` 存在一处 `PyQt6` 导入。

### 核心病灶量化汇总

| 维度 | 实测数据 | 主要问题与分布 |
|---|---|---|
| `setattr` 等动态写入 | 47 处（`delattr` 1、`__getattr__` 3、`__setattr__` 1、`__dict__` 4、`exec` 2） | **非静态扫描失效主因**；多数为 dataclass 字段遍历，仅少数循环挂按钮与 `bind_package_scope` 影响分析 |
| 全局禁用 mypy 规则 | 掩盖 **2,012 条**错误（`attr-defined` 1,954、`has-type` 58） | 仅集中于 **81 / 771** 个文件（10.5%），其中 Mixin 占 **1,808 条（89.9%）**；其余 89.5% 干净代码一并丧失属性校验 |
| 未注解函数体盲区 | **1,491 / 10,620** 函数无注解（14.0%） | 开启 `check_untyped_defs` 会再暴露 **538 条**错误（`union-attr` 314、`assignment` 94、`arg-type` 83 等） |
| `getattr` 字符串访问 | **1,097 处**（外加 `hasattr` 123 处） | 三参数 `getattr(self, "常量", None)` 达 **414 处**，高度集中于 `ui/main`（321+ 处），绕过 mypy 与 Ruff `B009` |
| 巨型 Mixin 宿主机群 | **55 个 Mixin**、12 个多继承组装类 | 如 `MainWindow`（11 文件 / 9,550 LOC / 572 个 `self.*` / 135 个跨文件共享属性）、`WorkflowEngine`（5,860 LOC）、`RegionCanvas`（4,401 LOC） |
| 跨对象私有访问 | **650 处** `other._xxx` | 集中于 `mock_dialog`、`core.ondevice.batch`、`layout_strategies`、`workflows.package` |
| 模块循环依赖 | **6 组顶层循环** + **19 组运行期循环** | 1,633 处函数内延迟导入掩盖了 27 模块核心环（`config` / `scene` / `layout` / `users` / `i18n` / `param_require`）与 21 模块 `core.profile` ↔ `workflows` 环 |

## 目标与边界

- **目标**：在不中断业务迭代、不破坏插件隔离与无头契约的前提下，逐步恢复全仓静态类型门禁，消除关键循环依赖，并将过度膨胀的 Mixin 上帝类收敛为显式 `Protocol` 与组合式控制器。
- **边界**：
  - 不改变对外接口、持久化格式与插件装配契约；
  - 不做停工式大重写，每个阶段均以可独立验证、可安全回退的切片交付；
  - `pyproject.toml` 中的 mypy 豁免模块清单作为迁移棘轮，**只减不增**。

## 分阶段实施计划

### 阶段 0：止血与按模块收窄静态门禁（已落地）

- **缺陷修复**：
  - 修复 `OverlayConfigResolver.exists` 调用不存在的 `ConfigResolver.exists` 导致的 `AttributeError`，改为委托 `resolve_read(...) is not None`；
  - 修复 `_ElidedLabel.paintEvent` 在禁用态访问 `self.palette().Disabled` 导致的 `AttributeError`，改为 `QPalette.ColorGroup.Disabled`，并收窄 `_request_dingyin_switch` 类型判定。
- **门禁收窄**：从 `pyproject.toml` 顶层移除 `attr-defined` 与 `has-type` 全局禁用，仅对存量 **79 个**模块在 `[[tool.mypy.overrides]]` 中豁免，使 **692 / 771（89.8%）** 模块立即恢复完整属性检查。
- **验收标准**：`mypy src` 零报错；新增 `OverlayConfigResolver` 与 `_ElidedLabel` 禁用态回归测试通过。

### 阶段 1：清零非 Mixin 静态盲区与动态挂属性（已落地）

针对剩余豁免中的 33 个纯非 Mixin 模块（165 条 `attr-defined` 错误）：

1. **消除无 `__init__` 后补字段**：将 `Scenario` 改造为 `@dataclass`，`runner` 改用 `isinstance` 窄化 AST 节点，消除 `core.simulation` 下 46 条错误。
2. **消除裸 `QDialog()` Expando**：将 `layout_transfer`、`definition_history_dialog`、`definition_conflicts_dialog` 的动态挂属性改为具名 `QDialog` 子类。
3. **消除循环 `setattr` 挂按钮**：`linger.dialog`、`plan_manager_dialog` 改为局部辅助函数显式赋值。
4. **消除函数对象动态挂属性**：`workflows.builtins._registry` 定义 `_BuiltinCallable` 协议；`rapidocr_adapter` 改用 `original is _unclip_cv2` 替代 `_lvjiang_patched`。
5. **补齐抽象协议与替换 `object` 占位**：补全 `CaptureBackend` / `InputBackend`、`_CredentialBackend`、`_ActiveSpaceStore`、`_VideoDecoder`、`_Disconnectable` 等协议与精确返回类型；清理异构元组解包与 `MainWindow._batch_tab` 槽位。

- **验收标准**：`pyproject.toml` 豁免清单由 79 项缩至 46 项（725 / 771 模块受检，94.0%）；`mypy src` 全绿。

### 阶段 2：Mixin 宿主机群分流治理（已落地）

按内聚度分两档推进，避免一刀切重写：

- **A 档与 B 档静态宿主收敛（已落地）**：
  - `core.profile`、`core.batch`、`workflows.base`、`workflows.engine`、`CaptureSnapshotMixin`、`_StmtMixin`、`EscapeCloseConfirmationMixin`、`CachedStoneStock`、`ProfileTab`、`CombatAttrsTab`（含 `layout_strategies.py` 公开接口与死代码清理）、`EquipStatusTab`、`AutoTuningWorkflow`（含 `executor`/`recycler`/`resetter` 公开接口）、`BatchTab`、`MainWindow` 7 个 Mixin（含 `run_constants.py` 常量收口与 Windows/Android 边界清理）及 `ui/scene_editor` 11 个 Mixin（含显式 `SceneEditorContext` 与 `canvas_group.py` 模型窄化）已全部接入宿主类型契约；
  - `pyproject.toml` 中的 `[[tool.mypy.overrides]]` 属性豁免清单已**彻底清零**，全仓 100% 模块恢复 `attr-defined` 与 `has-type` 检查。
- **留待后续独立切片的深拆项**：
  - `MainWindow` 拆出独立 `AndroidDeviceController(QObject)` 与 `RunCoordinator(QObject)`（需同步迁移 26 个裸 Mixin 单元测试）；
  - `bind_package_scope` 彻底移除（需待下游 `core.layout.manager` / `core.scene.registry` / `core.layout.screenshots` 支持显式依赖注入后再推进）。

- **验收标准**：`[[tool.mypy.overrides]]` 中 `attr-defined` / `has-type` 豁免模块清零（已达成）；现有 UI 与核心测试全通过（已达成）。

### 阶段 3：斩断循环依赖与厘清分层（已落地）

1. **清零 6 组顶层 import 循环（已落地）**：将子模块中触发父包 `__init__.py` 的导入改为直接导入叶子模块（覆盖 `core.config`、`core.recognizers`、`core.account`、`core.sync`、`apps.yysls.config`、`apps.yysls.ui.game_settings`），并消除 `core.layout` 包初始化与 `references.py` 之间的环回导入。
2. **斩断 27 模块核心运行期巨环（已落地）**：
   - `i18n` 与 `core.config` 解耦：新增 `configure_language_storage`，由 `__main__.py` / `app.py` 注入语言持久化回调，移除 `i18n` 对 `core.config` 的回引；
   - `core.param_require` 与 `workflows.engine` 解耦：纯表达式求值器下沉至 `workflows/grammar/condition_eval.py`，移除 `core.param_require` 对 `_EvalMixin` 的导入；
   - `core.users.models` 抽离纯校验/模型常量，解除 `core.users` ↔ `core.batch` / `core.config.users` 互引；
   - `core.scene.definition` 改为 `register_layout_cascade_hooks` 回调注册，由 `core.layout.references` 注册、启动入口加载，移除 `core.scene` 对 `core.layout` 的反向依赖；
   - `load_env` / `save_env` 迁至 `core.config.interface`，并通过 `register_session_reset_hook` 解除 `core.config.session` ↔ `interface` 互引。
3. **斩断 21 模块 `core.profile` ↔ `workflows` 巨环与 `core.ocr` → `workflows`（已落地）**：`core.profile.triggers` 改为 `ProfileTriggerExecutor` + `set_trigger_executor` 注入，实现迁至 `workflows/profile_triggers.py`；文字对齐实现迁入 `core/ocr/align.py`（`workflows/align.py` 保留显式重导出）。
4. **清理剩余边界倒挂（已落地）**：重启控制迁入 `core/restart.py` 切断 `ui -> lvjiang.app`；`core/desktop/hotkey_native.py` 剥离 `PyQt6`（事件过滤器迁至 `ui/main/hotkey_native.py`）实现 `core` 零 `PyQt6`；`core.ondevice` 的 `batch.py` / `task_settings.py` 改为调用 `task_runner` 与 `task_settings` 公开函数。

- **验收标准**：顶层 import 循环降至 0；27 模块核心巨环与 21 模块 `core.profile` ↔ `workflows` 巨环彻底打散；`core` 底层子包（`config`/`scene`/`layout`/`input`/`ocr`/`profile`）对 `workflows`、`ui`、`PyQt6` 导入均为 0；全仓 `core` 对 `PyQt6`/`ui`/`app`/`apps` 为 0，`ui` 对 `lvjiang.app` 为 0（已达成）。

### 阶段 4：收紧全量类型门禁与架构防退化（已落地）

1. **全仓开启 `check_untyped_defs` 并建立棘轮（已落地）**：移除 `pyproject.toml` 顶层 `annotation-unchecked` 禁用并全局开启 `check_untyped_defs = true`；消化 `core/`（10 个文件 31 条错误）与 `workflows/grammar/parser/`（3 个文件 96 条错误，新增 `_host.py` 宿主协议）全部未检函数体错误，使 `core` / `workflows` / `i18n` / `apps.yysls` 非 UI 共 **723 / 790（91.5%）** 模块全量受检，仅对存量 **67 个**旧版 UI 模块保留只减不增的 `check_untyped_defs = false` 棘轮。
2. **收窄核心运行结构 `Any` 标注（已落地）**：在 `src/lvjiang/ui/main/execution_targets.py` 中为 `ExecutionTarget`、`ExecutionTargetSnapshot` 与 `ResourceBinding` 的 `capture` / `input_ctrl` / `device` / `agent` / `resume_event` / `connection_bridge` / `last_capture` 补全静态类型与 `ConnectionBridge` 协议。
3. **新增 AST 架构防退化门禁（已落地）**：新增 `tests/test_architecture_gate.py`，以只读 AST 扫描与棘轮锁死四项约束：
   - 底层 `core` 子包不得静态/动态依赖 `workflows`、`ui`、`PyQt6`、`lvjiang.app`，全 `core` 零 `PyQt6`/`ui`/`app`，`core.scene` 零 `core.layout`，`ui` 零 `lvjiang.app`；
   - 全仓顶层 import（排除 `TYPE_CHECKING` 与函数/类体内延迟导入）零 SCC 循环；
   - 三参数 `getattr(self, "常量", ...)` 按目录建立只减不增棘轮；
   - `pyproject.toml` 禁止回退 `attr-defined`/`has-type`/`annotation-unchecked` 禁用，禁止新增 `check_untyped_defs` 豁免模块。

- **验收标准**：`mypy --no-incremental` 零报错、CI 静态检查与 `tests/test_architecture_gate.py` 全部通过（已达成）。
