# 外部 Agent 本机 MCP 与智能调律

> 桌面服务与开发/发行共用文档已实现，WorkBuddy GUI、Windows 打包和真实游戏闭环待实机验收。

## 服务与动态上下文

AgentTuningPage 由“燕云 → 智能调律”的非模态 AgentTuningDialog 承载，管理启用、端口、同步和停用。页面不保存
固定用户、目标白名单、动作授予或独立生成结果编辑器。开启服务就开放已实现
能力，服务关闭后 AgentService.set_enabled(False) 阻止排队中操作继续执行。

get_capabilities 和 list_users 经 Qt 桥读取现有 UserManager 的当前用户与全部
用户，list_targets 读取完整目标注册表及 ready/selected/busy 状态。查询不写默认
或编辑状态。每次工具明确指定 user；任务可指定 target_id，缺省解析当前目标。
不存在的用户拒绝，目标选择沿用宿主草稿保存及运行视图投影，再调用现有执行器。

LocalMCPServer 使用官方 FastMCP、Streamable HTTP 和 uvicorn，仅允许主实例启动，绑定本机固定端口（默认 18765）。AgentConnection 将端口、启用状态、令牌、所选 Agent 的稳定 key 及各 Agent 导出路径保存在客户端目录 `config/session/mcp.json`。安装目录本身隔离状态，整体复制或移动目录保留接入配置，不再创建用户主目录下的私人配置或按安装路径散列寻址；PC 下发白名单不含该本机配置。主窗口构建菜单时创建唯一控制器，已启用的服务延迟到 Qt 事件循环自动启动；关闭对话框不销毁控制器。退出撤销服务与桥接请求，但不修改持久化启用状态；显式停用才取消自启。

AgentSettings 从 app.yaml 的 agents 节点读取目录、server_name 与 download_agent.url，是全局名称、默认路径和协议格式的唯一来源。AI 设置编辑器只保存 agents 节点，保存时读取最新配置以保留其他设置。智能调律选择及路径覆盖属于安装级 AgentConnection，不写回全局默认；程序化刷新选择阻断信号，避免展示触发保存。运行中的导出使用选定 Agent 配置与覆盖路径，下载按钮打开配置链接。共享 JSON 合并在文件锁内读取最新内容，仅更新配置的 server_name 连接项（默认“律匠(lvjiang)”），不再根据安装路径自动生成导出名称，原子写回并保留其他服务及顶层设置。令牌跨重启保持稳定，端口冲突报错要求人工修改，不选择随机端口。读取或导出失败只报告本功能故障，不阻止应用启动。

## 调用时限制与线程

Bearer 校验后，每次请求校验 has_feature("lv1")，包括初始化、发现和所有文档
资源。未激活时 JSON-RPC 错误携带激活提示和 lv1_required；其他 HTTP 请求返回
403 和相同提示。现有连接无法绕过，页面提示 Lv1 且禁用未激活时的启动服务。

不再维护 AgentGrant。已有能力默认开放，服务关闭、设备离线、用户不存在、
运行占用、平台/图库不支持时由接口按调用返回具体原因。动作是否发生由最终
规则配置决定，不增加前置勾选授权。任意文件、凭据和脚本执行仍未开放。

普通工具经 asyncio.to_thread 调用 AgentService，计算作业另返 ID。桥接操作由
Future 和 Qt 信号进入主线程；若调用本来就在主线程则直接执行，避免自等待。
超时或关闭取消未执行请求。执行用户与参数在启动时冻结，不随界面切换改变。

## 数据与新配置

所有用户通过明确 user 参数定位现有仓储，各用户的方案、任务和生成结果仍有
各自归属。读取所有用户不等于混合数据；任务 ID 与 user 必须匹配。
生成 key 由 user/request_id 派生，结果私有内容独立存储，不写入规则 YAML。

新基础组和规则使用公共解析器，独占创建 local 文件，任何层已有 key 都不覆盖。
记录发布失败只清理本次创建内容。启动核对定义修订、派生方案与目标状态；
回收/重置/锁定/材料行为由配置决定。用户默认保存按字段合并并校验基准修订。

## 共享文档与构建

文档继续由原层维护：10-game 为机制，30-architecture 为架构与 DSL，
60-userguide 为操作，70-agent 为接入契约。发布布局由插件声明
（`apps/yysls/core/agent/documents.py` 的 AGENT_DOCUMENT_LAYOUT：DOCUMENT_DIRECTORIES 定义发布四层，
AGENT_DOCUMENTS 只定义常用 ID 别名）；core 的 DocumentLayout.catalog 发现其中全部 Markdown。
list_docs/search_docs 可按 category 筛选，清单带标题、分类、路径和哈希。

开发环境 AgentDocuments(root=PROJECT_ROOT/docs, layout, source_mode=True) 实时读正文，
运行时生成工具 schema，无需打包。发行构建按完全相同路径复制到 dist/lvjiang/docs，
在 70-agent 中输出 manifest 和 schemas/tools.json。独立 ZIP 使用 docs 前缀，
保持四层结构；发行读取核对文档清单、目录和哈希，不开放其他路径。

所有正文原样复制，机制不搬至 Agent 层，用户指南可用于操作教学，架构目录
完整保留 DSL 文档。章节 ID 的目录分隔符使用冒号，以便同样用于 MCP Resource URI。
源码、需求/开发文档、私人配置不会因正文引用而扩大读取范围。安装升级只清理
四个官方文档子目录与旧 agent 目录，不清用户 local/session。

需求见 [MCP 需求](../../../20-plans/09-agent-mcp.md)（仅源码检出），
文件边界见 [文档访问清单](../../../20-plans/10-agent-docs-access.md)（仅源码检出）。
发行文档收录范围的唯一来源见 [插件契约](../../../40-reference/03-contracts/01-plugin-assembly.md)。

## 生成结果与执行闭环

服务将原始启动参数交给 Qt 桥；桥先查内存和持久幂等记录，再解析目标并执行
预检。请求摘要不包含动态设备状态或派生运行快照，省略目标的重试不会随 UI
当前目标改变而变成另一个请求。

预检从生成结果构造方案副本，将规则与副本注入 SmartTuningEvaluator，复用
运行期的模型、完整装备、玩法和 PVP 排除规则。返回每个方案的可用性；所要求的
智能判定未就绪时拒绝启动。基础组明确禁用判定时可执行普通调律。

生成结果对话框只持有查看选择，查看和启动共用 prepare_generated_tuning 的方案检查，
按评价器结果展示参与范围与排除原因；查看不解析或切换设备。以 result_id 调同一服务启动，
不保存默认项、不改写备战方案。MCP 的字段注解在异步包装前按原函数模块解析，生成/覆盖/补丁
结构同时进入运行期和发行 schema，领域解析器仍是业务校验的权威来源。

TuningProgressHub 保存每类最新反馈供主线程查询，不累计日志；宿主将扫描返回码产生的
失败原因归一到任务结果，任务完成时桥将同一失败说明、反馈与终态保存。
历史仓储按 task_run_id + username 查询精确关联，Agent
不依赖“最近一条历史”猜测本次结果。
