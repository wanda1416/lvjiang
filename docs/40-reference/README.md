# 参考资料（reference）

> 本区描述如与代码或配置不符，以代码与配置为准。

面向接口与数据契约的参考资料：语法规范、配置契约、同步流程与数据模型。

| 子区 | 内容 |
|------|------|
| [dsl/](02-dsl/README.md) | 工作流 DSL 语法、命令、函数与数据通道的接口参考（原 `30-architecture/32-grammar/`） |
| [config/](01-config/01-contract.md) | 契约 B：配置与迁移、配置分层、修订缓存与 `config/session` 数据地图 |
| [contracts/](03-contracts/02-profile-and-account.md) | 契约 C Profile 与账户同步、契约 D 离线安装、契约 E [工作流返回协议](03-contracts/05-workflow-return-protocol.md)、Profile 数据字段模型（契约 A 插件装配已迁至 [docs/90-plugins/](../90-plugins/02-manifest-and-hooks.md)（仅源码检出）） |

相关契约总览见 [docs/README.md](../README.md)（仅源码检出） 的「核心契约」表。
