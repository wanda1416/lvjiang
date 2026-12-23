---
title: 本地控制面与纯 Python 薄壳 lvjiang-cli 架构方案
status: active
---

# 本地控制面与纯 Python 薄壳 lvjiang-cli 架构方案

## 背景与问题

1. **发行版体积翻倍**：旧版 `packaging/lvjiang.spec` 将同一份 `pyz = PYZ(a.pure)` 同时内嵌进 `lvjiang.exe` 与 `lvjiang-cli.exe`，导致 `lvjiang-cli.exe` 与主程序体积几乎相同。
2. **多进程抢锁与割裂**：旧版 `lvjiang-cli` 独立执行完整 `_bootstrap()` 并抢占实例锁与设备通道，无法与运行中的 GUI 主实例共享执行通道，也不支持调度插件 `class` 工作流与 `BatchScheduler` 批量配置组。
3. **外部计划任务串联诉求**：用户希望通过 Windows 计划任务 / PowerShell / `cron` 在固定时间（如 05:01）依次串联日常与周常批量任务，不在 `lvjiang` 内部引入重型流水线工作台。后续以 Flow 调度工作台的无头入口承接同一诉求（见核心设计决策第 7 条），不再依赖外部脚本自行编排。

## 核心设计决策

1. **三方各司其职（GUI 主实例 / GUI 只读实例 / CLI 独立无头服务）**：
   - `instance.lock` 只归 GUI 主实例抢占，用于托管全局热键、MCP、账号自动同步与在线配置后台同步。
   - `--headless-server` 强制以只读身份启动（绝不抢 `instance.lock`），由独立的 `control.lock` 保证单无头实例；GUI 主实例与只读实例都不托管 `ControlServer`，避免关/重启窗口打断 CLI 或互相把窗口挤成只读实例。
2. **按目标分车道 FIFO 排队 + 跨进程目标锁**：
   - `ControlServer`（`src/lvjiang/runtime/control/server.py`）按逻辑设备 `target_id` 划分独立车道并维护 FIFO 队列；默认 `--on-busy wait`（排队按序执行），仅显式指定 `--on-busy fail` 时返回 `409 Conflict`。
   - 跨进程目标锁（`core/access.py` 的 `target_lease`，落在 OS 临时运行态目录）由 GUI 主实例、GUI 只读实例、CLI 无头服务及多目录实例平等遵守；`AgentClient.client_id` 改为单连接链 UUID（仅热重连显式继承），且禁止 `lease_busy` 降级到 ADB 输入。
3. **跨平台（Windows / Linux / macOS）统一传输与安全隔离**：
   - 统一绑定 `127.0.0.1:0`（随机空闲端口）+ HTTP/1.1 + SSE，不拆分 Named Pipe / Unix Domain Socket，规避 macOS 104 字节 `sun_path` 上限与 `.sock` 残留问题。
   - 发现文件 `config/session/control.json` 通过临时文件 + 原子 `os.replace()` 写入；POSIX 强制 `0o600` 权限；所有请求校验 32 字节随机 Bearer Token；清理时校验 token 避免旧进程误删新实例文件。
4. **未启动时自动拉起独立无头服务**：
   - 探活（`GET /control/health` + `instance_id` 核对）失败时，`lvjiang-cli` 与 `python -m lvjiang --exec` 自动脱离拉起 `lvjiang --headless-server --all-plugins --idle-exit 30`（不导入 PyQt6，不依赖 `DISPLAY`）。
   - 短空闲驻留（默认 30 秒）使外层脚本紧接着串联的第二个任务可直接复用已预热的 OCR；超时无新任务则自动退出释放内存。
5. **全量自动化工作流统一覆盖**：
   - `src/lvjiang/runtime/control/runner.py` 统一覆盖 `.wf` 脚本、插件 `register_workflow()` 类工作流与 `BatchScheduler` 批量配置组；兼容旧版 `--list` / `--exec`，支持 `--no-history` / `--params-json` / `--result` 与标准退出码（0/2/3/4/5/6/7/8）。
6. **纯 Python 标准库薄壳打包（零新增语言工具链）**：
   - `src/lvjiang/cli_client.py` 仅使用 Python 标准库（由单元测试 AST 守卫强制校验）。
   - `packaging/lvjiang.spec` 为 `packaging/cli_launcher.py` 建立独立最小 `cli_a = Analysis(...)`，排除 `lvjiang`、PyQt6、OCR、OpenCV、numpy 等全部重依赖，与主程序共享 `_internal/` 运行时。
7. **插件动作接入**：
   - 控制面新增 `POST /control/actions/<action>`，由插件在 `plugin.toml` 的 `[[core.control_actions]]` 注册；
     `lvjiang-cli` 提供 `control <action> --payload JSON` 通用透传（严守 `cli_client.py` 纯标准库约束）。
   - Flow 调度动作（`flow_list` / `flow_validate` / `flow_run`）由外置 `flow_schedule` 插件注册；
     同步动作执行期间保持 `ControlServer.is_busy() == True`，避免默认 30 秒空闲退出定时器提前终止
     无头服务，且 `/control/stop` 会向运行中的动作传递停止信号。
