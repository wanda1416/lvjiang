# 无人值守的改道与恢复

> 产品边界（改道语义、恢复阶段、谁来勾选）见
> [01-batch/03-unattended-batch.md](../../02-decisions/01-batch/03-unattended-batch.md)。
> 本文只描述实现契约：拦截点、注入信号、配置兜底与落点。

## 登录更新恢复

开发分支新增更新分支，尚未完成真机复验。`login_notice_kind` 从提示文字判断
`update`、`online` 或空值，更新优先，`read_login_notice` 只读取一次 `online_label`。
`recover_login_after_update` 确认更新并重启客户端，PC 直接登录默认账号，Android
直接等待启动页；随后复用 `leave_startup_page` 回到登录主页。它保留 account，
重启期间将 role 清空、page_state 设为 0，确认登录主页后才设为 1。

`resolve_role_entry_notice` 返回 0（无阻挡）、1（在线放弃）、2（更新已恢复）或
-1（更新恢复失败）。正常登录保持在线取消/等待策略；异常恢复通过
`select_role_with_policy` 的明确参数保留确认顶下线策略。更新不消耗角色页面重试次数，
并重设在线等待截止时间。

`login_to_main_page` 正常路径保持原返回行为，加载或主页等待阶段检测到更新时返回 2，
由两个调用方重新恢复并选择目标角色。`relogin_current_role` 现在显式接收 batch_state，
避免子过程作用域丢失恢复状态；更新路径不调用账号搜索过程。

强杀重启后的同账号必然在线由工作流在 `$batch_state` 私有字段 `forced_offline_account`
内闭环（无 TTL 假设）：仅当 `ensure_login_page_by_restart` 强杀正在运行且来源账号已知的
客户端时记录；同账号选角成功重登后清除，切换到其他新账号后立即清除，切往其他账号或未知
来源账号时保持正常避让；框架层只透传不透明 `batch_state`，不感知任何账号或在线语义。

## 拦截点只有一个

所有任务交互都经由 `engine._ui_callback` 走到宿主；生命周期脚本与条目脚本
共用同一个回调。无人值守回调仅在 `kind == "pause"` 时抛出
`UnattendedInterrupt`，按异常记失败且不重试。`confirm/input/choose/notify`
及其他事件正常转发到宿主，保留返回值；不会设置异常恢复标记。

自动调律向公共导航的 `nav_main_to_equip`、`nav_equip_to_tune` 传入
`ask_confirm=true`，并传递至背包导航，因此这些路径使用确认而非 pause。
其他调用省略参数时保持异常 pause。重置二次确认缺失也通过 confirm 等待用户；
拒绝时使用既有 `TuningRunState.end_requested` 结束运行，不再操作未知页面。

## 调度器注入的信号

| 变量 | 用途 |
|---|---|
| `batch_recover_pending` | 本条目是否还有未执行的任务；为真时恢复要走第二阶段 |
| `batch_recover_username` | 本轮用户名；重启后重新选账号、以及回写 `batch_state.role` 要用 |
| `batch_recover_candidates` | 起步恢复注入的候选用户名列表（保序去重）；首位缺少凭据时由恢复 wf 自行顺延 |

## 配置层的兜底

界面禁用「没有配置异常恢复工作流却勾选无人值守」的组合；配置层 `normalize()` 会清掉
手改出来的这种组合，调度器启动前再确认一次。三道防线共用一个判据：定义层是否配了
异常恢复工作流。

## 实现位置

| 关注点 | 位置 |
|---|---|
| 配置字段与前置校验 | `runtime/batch/config.py`（`unattended` / `recover_unattended`） |
| 弹窗改道与恢复调度 | `ui/batch/batch_runner.py`（`UnattendedInterrupt`、`_unattended_ui_callback`、`_recover_unattended`） |
| 界面联动 | `ui/batch/batch_config_dialog.py` |
| 随包恢复流程 | `config/system/workflows/batch/recover_to_login.wf` |
