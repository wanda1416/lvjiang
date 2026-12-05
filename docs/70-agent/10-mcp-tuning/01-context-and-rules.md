# MCP 上下文、权限与执行契约

> 适用对象：通过本机 MCP 接入的外部调律 Agent（如 WorkBuddy、QoderWork）。
> 所需能力：仅 MCP 工具（无本地文件、CLI、脚本读写或 Profile 工具权限）。

## 1. 前提与首轮调用顺序

- 所有 MCP 访问（包括初始化、发现、文档和公共配置读取）以 **Lv1 激活**为前提。收到 `lv1_required`
  时，提示用户在律匠设置的「功能激活」中激活 Lv1 后重新接入。
- 连接建立后，**先调用**：`get_capabilities` → `list_users` → `list_targets`（必要时 `read_doc("entry")`）。
- 典型闭环：查上下文 → 扫描或读取用户方案 → 与用户讨论玩法与养成目标 → 培养与组合分析 →
  预览并生成独立调律配置 → 展示建议与结果 → 用户确认后预检并 `start_auto_tuning`。
- 内置 AI 模型设置与 MCP 无关；不要要求用户配置律匠内置模型。

## 2. 动态用户与设备目标

- 开启 MCP 服务即开放本实例已实现能力；没有固定用户绑定、目标白名单或逐项勾选授权。
- **不要把建连时的 `current_user` 当作永久用户**：`current_user` 随主界面变化，每次工具调用必须
  显式传 `user`；换用户处理前重新查询 `list_users`。不存在的用户直接拒绝，不自动创建。
- `list_targets` 返回全部窗口/设备的 `id`、`ready`、`selected`、`busy` 和 `current_target_id`。
  扫描与调律可显式传 `target_id`，省略时按调用当时的当前目标解析。
- 接口返回功能未开通、服务关闭、用户不存在、设备离线或任务占用时，向用户解释具体原因并按需重试；
  **不要让用户重新导出配置、修改连接或逐项勾选授权**，也不要试图停止其他忙碌任务。

## 3. 任务执行、幂等与状态查询

- `start_scan_all_loadouts` 会切换游戏方案并更新装备库、方案及基础属性，当前只覆盖可见网格。
  用任务 ID 查询进度，完成后重读数据；逐方案失败不能说成全部成功。
- 启动类调用必须提供非空 `request_id`：相同参数与 `request_id` 重试幂等返回原任务，改内容换新 ID。
- 客户端断连或停用 MCP 不停止已启动任务；可用 `get_task_status` 查询进度或请求 `pause`/`resume`/`stop`。
  `waiting_user` 出现时先向用户转达 `reason` 与 `recovery` 入口，人工弹窗未处理前不能强行恢复。
- `progress` 提供最新阶段、批次与智能判定反馈；`error` 返回执行失败原因。有调律历史时，
  `tuning_history` 按 `task_id` 与执行用户精确关联，其 `run_id` 可直接传给 `get_tuning_results`。
  历史任务不会自动重放。

## 4. 写入与安全边界

- 新基础组与规则只创建于 `local`，绝不覆盖已有 `system`/`remote`/`local` 定义。
- 生成配置不自动设为默认；只有用户明确要求保存为以后默认选择时，才调用 `update_tuning_config`
  合并自己拥有的字段。原方案与模拟分析副本保持分离。
- 回收、重置、锁定与狗粮消耗按最终规则配置执行，Agent 必须在启动前向用户说明会发生哪些动作。
- MCP 不开放任意路径、Shell、SQL、Python、`.wf` 脚本读写、Profile 读写或账号凭据/API Key。
  未知材料库存不得解释为可用。
- 用户侧 GUI 接入步骤（启用服务、端口、WorkBuddy / QoderWork 路径导出）见
  [使用外部 Agent 智能调律](../../60-guide/03-automation/04.07-agent-tuning.md)。
