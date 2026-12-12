# 分层依赖、异步任务与统一传输层

本文记录 `lvjiang.runtime` 拆分、`core.tasks` / `ui.async_ops` 两级异步原语与
`core.net` 单一 HTTP 栈的三条契约。门禁实现见 `tests/test_architecture_gate.py`。

## 一、四层单向依赖

依赖方向固定为 `core ← workflows ← runtime ← ui ← apps`，箭头指向被依赖方：

| 层 | 职责 | 禁止依赖 |
|------|------|----------|
| `core` | 平台原语与领域数据：配置、存储、识别、路径、网络、并发原语 | `workflows`、`runtime`、`ui`、`PyQt6`、`lvjiang.app` |
| `workflows` | DSL 解析、引擎、内置函数、跨场景脚本 | `runtime`、`ui`、`PyQt6`、`lvjiang.app` |
| `runtime` | 执行编排：批量调度、单任务、控制面、端侧、仿真、插件加载、离线包 | `ui`、`PyQt6`、`lvjiang.app` |
| `ui` | 桌面界面与 Qt 桥接 | `lvjiang.app`（装配入口） |
| `apps` | 插件包 | `lvjiang.app` |

`core` 内允许依赖 `workflows` 的只有历史遗留的双向互依白名单，且由门禁做只减不增校验。
原先 `core.plugins` / `core.batch` 等编排模块整体迁入 `runtime`，因此 `core` 不能再直接
调用插件钩子；三处反转（历史通道、删除用户清理、遥测插件 ID）改为「核心层暴露注册口，
装配入口显式接线」，不再用运行时导入顺序隐式生效。

## 二、异步任务的两级分层

| 层 | 位置 | 职责 |
|------|------|------|
| 纯 Python 执行层 | `core.tasks` | 分通道线程池（`network` / `io` / `compute` / `default`）、协作取消令牌、在途去重、退出收线 |
| Qt 桥接层 | `ui.async_ops` | 作用域（`AsyncTaskScope`）、代次号丢弃乱序结果、主线程 `QueuedConnection` 投递、宿主销毁即取消 |

约定：

- **通道选择**：网络请求用 `network`，磁盘与子进程用 `io`，纯计算用 `compute`；
  未指定时默认 `network`。单个通道并发上限见 `LANE_MAX_WORKERS`，弱网下不要把
  纯本地任务塞进 `network`，否则会和启动链、弹窗共用同一队列。
- **去重键**：`dedup_key` 的作用域在通道内；`AsyncTaskScope` 会附加自己的作用域前缀，
  因此同一对话框内的重复触发复用同一次在途任务，不同对话框之间互不取消。
  跨组件共享同一网络响应不在该机制范围内，需要时由调用方自己缓存。
- **结果回调**：`on_success` / `on_error` / `on_done` 一律在主线程执行；被取消或被更新
 代次取代的任务不再回调 `on_success`，但 `on_done` 仍会执行，用于恢复按钮与忙态。
- **退出**：`shutdown_all(wait=False)` 只取消与关闭池，线程池线程在解释器收尾阶段仍会被
  atexit join，因此池内任务必须有有限超时。结果靠回调交付、从不被等待且可能阻塞在
  C/套接字调用的任务（全局热键启动、画面流重建）用 `core.tasks.spawn_daemon_thread`
  起独立 daemon 线程，不进入通道计数，也不拖住退出。

## 三、单一 HTTP 栈

`core.net` 是同步网络通道的唯一入口，实现完全建立在 httpx 之上：

| 能力 | 归属 |
|------|------|
| 连接池与 Keep-Alive、超时、代理（含 `no_proxy`）、重定向、跨域剥离 `Authorization` | httpx |
| 交错并发建连（RFC 8305，250ms 错峰 + 地址族短期记忆） | 本仓 `happy_eyeballs_connect`，经 `httpcore` 的 `network_backend` 注入 |

httpx 的同步后端走 `socket.create_connection`，按 DNS 顺序串行试地址；IPv6 黑洞或
代理 TUN Fake-IP 下首次连接要等满超时才回退 IPv4。该场景只在直连路径出现，命中环境
代理时仍交给 httpx 的代理传输（与改造前行为一致）。

对外保留 `urlopen` / `open_bytes` 两个入口与 `urllib.error` 异常口径：4xx/5xx 以及未
跟随的 3xx（含 304）一律抛 `HTTPError` 且携带可读 body，超时抛 `TimeoutError`，其它
网络失败抛 `URLError`。`open_bytes(ssl_context=...)` 只用于测试注入自签 CA。

`core.ai` 保留 `httpx.AsyncClient`：AI 连接与 MCP 需要异步流式，anyio 后端默认已启用
Happy Eyeballs，不复用同步栈。

## 相关

- [工作流仿真](../../01-architecture/09-workflows/06-workflow-simulation.md)
- [执行入口收口与统一并发拦截层](37-execution-convergence-and-gate.md)
- [本地控制面与薄壳 CLI](36-local-control-plane-and-thin-cli.md)
