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

### 阶段 2：Mixin 宿主机群分流治理

按内聚度分两档推进，避免一刀切重写：

- **A 档（补宿主 `Protocol`，快速移出豁免；核心与引擎部分已落地）**：
  - 已完成 `core.profile`（`_ProfileDBHost`）、`core.batch`（`_BatchSchedulerHost`）、`workflows.base`（`_BaseWorkflowHost`）、`workflows.engine`（`_WorkflowEngineHost`）、`CaptureSnapshotMixin`、`_StmtMixin`、`EscapeCloseConfirmationMixin`、`CachedStoneStock` 与 `ProfileTab` 等 20 个模块，实现 `core`、`workflows`、`ui/profile`、`ui/widgets` 100% 零豁免（豁免清单由 46 项缩至 26 项，745 / 771 = 96.6% 受检）；
  - 待清理：`apps/yysls` 下 `AutoTuningWorkflow`、`EquipStatusTab`、`CombatAttrsTab` 补宿主 `Protocol`，并将 `layout_strategies` 与 `tuning.executor` 的私有/字符串访问收敛为公开接口。
- **B 档（巨型 UI 上帝类组合化拆解，根治 `getattr(self, ...)`）**：
  - `MainWindow`：沿用既有 `ExecutionTargetRegistry`、`ExecutionRunManager`、`PluginRuntimePort` 模式，将 `_AdbDeviceOpsMixin` + `_AndroidRecoveryMixin` 拆为独立 `AndroidDeviceController(QObject)`，将 `RunControlMixin` + `_RunSelectorsMixin` 拆为 `RunCoordinator(QObject)`；在独立控制器中清零三参数 `getattr(self, ..., None)`，单测直接针对控制器测试而不再构造 `_FakeHost`；剩余轻量 Mixin 补 `MainWindowHost(Protocol)`；
  - `RegionCanvas` 与 `SceneEditorDialog`：抽出 `CanvasState` 与交互策略对象，将 `SceneEditorContext(resolver, registry)` 作为显式成员传递，淘汰 `task_package_ops.bind_package_scope` 对槽函数的 `setattr` 元编程拦截。

- **验收标准**：`[[tool.mypy.overrides]]` 中 `attr-defined` / `has-type` 豁免模块清零；`ui/main` 防御性 `getattr(self, ...)` 基本消除；现有 UI 与核心测试全通过。

### 阶段 3：斩断循环依赖与厘清分层

1. **清零 6 组顶层 import 循环**：将子模块中触发父包 `__init__.py` 的导入改为直接导入叶子模块（覆盖 `core.config`、`core.recognizers`、`core.account`、`core.sync`、`apps.yysls.config`、`apps.yysls.ui.game_settings`）。
2. **三刀斩断 27 模块核心巨环**：
   - `i18n` 与 `core.config` 解耦：语言持久化回调由应用启动入口注入 `i18n`，移除 `i18n` 对 `core.config` 的回引；
   - `core.param_require` 与 `workflows.engine` 解耦：纯表达式求值器下沉至无引擎依赖模块，移除对 `_EvalMixin` 的导入；
   - `core.scene` / `core.layout` / `core.users` / `core.batch` 的纯模型（`models`）与读写服务彻底分离。
3. **斩断 21 模块 `core.profile` ↔ `workflows` 巨环**：`core.profile.triggers` 改为接收注入的触发执行协议，移除对 `workflows.engine.builders` 的导入。
4. **清理剩余边界倒挂**：将应用重启控制迁出 `lvjiang.app` 切断 `ui -> app`；将 `hotkey_native` 的 `QAbstractNativeEventFilter` 薄层迁入 `ui/` 实现 `core` 零 `PyQt6`；将 `core.ondevice.batch` 对 `task_runner` / `task_settings` 的私有访问提升为公开函数。

- **验收标准**：顶层 import 循环降至 0；`core` 底层子包（`config`/`scene`/`layout`/`input`/`ocr`/`profile`）对 `workflows`、`ui`、`PyQt6` 导入均为 0。

### 阶段 4：收紧全量类型门禁与架构防退化

1. 移除 `pyproject.toml` 顶层 `annotation-unchecked` 豁免，按 `core` → `apps` → `ui` → `workflows` 顺序逐步开启 `check_untyped_defs = true`，消化剩余 538 条未检函数体错误。
2. 收窄 `ExecutionTarget`、`ExecutionTargetSnapshot` 等核心运行结构的 `Any` 标注。
3. 新增轻量 AST 架构门禁测试（沿用 `tests/test_app_dependency_gate.py` 的棘轮风格）：
   - 校验底层 `core` 包不得依赖 `workflows`、`ui`、`PyQt6`；
   - 校验源码无新增顶层 import 循环；
   - 校验已完成治理的目录禁止新增三参数 `getattr(self, "常量", ...)`；
   - 校验 `pyproject.toml` 豁免清单不再新增模块。

- **验收标准**：`mypy src`（含 `check_untyped_defs`）与架构门禁测试全部在 CI 稳定通过。
