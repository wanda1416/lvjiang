# 毕业率计算引擎

> 本层描述如与代码或配置不符，以代码与配置为准。

毕业率计算引擎是一套从 Excel 工作簿到 DPS / 毕业率数值的四层管线。它将策划维护的 Excel 期望表编译为紧凑的节点程序，运行时只需注入战斗属性即可求值，不依赖 Excel 或 openpyxl。

## 四层管线

| 层 | 模块 | 职责 |
|---|---|---|
| **L1 公式解析** | `excel_formula.py` | Excel 公式子集的词法 / 语法分析器（Pratt parser），输出 AST |
| **L2 模型转换** | `graduation_converter.py` | Excel → JSON 工作簿模型；别名解析；v2 编译与验证 |
| **L3 程序编译** | `graduation_program.py` | `ProgramCompiler`：部分求值 + 死代码消除，生成紧凑节点程序 |
| **L4 运行时** | `__init__.py` | `GenericCalculator` + `ProgramRuntime`：注入战斗属性，执行节点程序 |

## 代码文件索引

| 文件 | 路径 |
|---|---|
| 公式解析器 | `src/lvjiang/apps/yysls/core/graduation/excel_formula.py` |
| 模型转换 | `src/lvjiang/apps/yysls/core/graduation/graduation_converter.py` |
| 程序编译器 | `src/lvjiang/apps/yysls/core/graduation/graduation_program.py` |
| 运行时 | `src/lvjiang/apps/yysls/core/graduation/__init__.py` |
| 源表更新检查 | `scripts/yysls/check_graduation_updates.py` |
| JSON 数据目录 | `config/system/yysls/graduation/` |

## 子文档导航

| 文档 | 内容 |
|---|---|
| [01-data-flow.md](01-data-flow.md) | 端到端数据流与各层职责 |
| [02-formula-language.md](02-formula-language.md) | Excel 公式子集规范：词法、语法、函数清单、扩展流程 |
| [03-json-model.md](03-json-model.md) | JSON v3 Schema 契约：字段定义、类型、约束 |
| [04-alias-resolution.md](04-alias-resolution.md) | 别名解析规则：约束求解流程、错误处理、配置依赖 |
| [05-compiler-runtime.md](05-compiler-runtime.md) | 编译器与运行时：部分求值、opcode 语义表、执行模型 |
| [06-operations.md](06-operations.md) | 导入验证、模型版本与缓存契约 |
| [07-skill-rotation.md](07-skill-rotation.md) | 技能轴查看：从原始 Excel 读竞速轴，把 DPS 拆回每个技能 |
| [08-scoring-layer.md](08-scoring-layer.md) | 评分层：`PlanScoringContext` → `Assumptions` → `LoadoutScorer`，五个入口的公共骨架与转律三套口径 |
| [references/leoq7-data-format.md](01-references/01-leoq7-data-format.md) | 装备数据外部交换格式（V2）：导出到 `yysls.leoq7.com` 的传输格式（`export_leoq7()`，实现于 `apps/yysls/core/export/leoq7_export.py`） |
| [references/bingjian-data-format.md](01-references/02-bingjian-data-format.md) | 装备数据外部交换格式（`bingjian-gear` v1）：导出到 `yysls-bingjian.com` 装备库的 JSON、部位与武器词表（`export_bingjian()`，实现于 `apps/yysls/core/export/bingjian_export.py`） |

- [09-transmute-simulation.md](09-transmute-simulation.md)：转律候选、贪心搜索、三满投影与目标保存。
