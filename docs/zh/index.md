# 文档快速入口

从这里开始试用、部署和使用 DataAgent，或将它接入自己的系统。

第一次使用，先按[完成第一次提问](quick-start.md)收到一条回复，再选[选择案例并准备示例数据](guides/scenarios.md)验证实际任务。已经跑通后，需要哪项能力就配置哪项；Skill、MCP 和插件不是所有任务的共同前置条件。

| 我想要 | 从这里开始 |
| --- | --- |
| 完成第一次提问 | [完成第一次提问](quick-start.md) |
| 选择专用查询或主子代理分析 | [选择案例并准备示例数据](guides/scenarios.md) |
| 查询样例数据库并生成 CSV | [用自然语言查订单并导出 CSV](guides/sqlite-tutorial.md) |
| 让主代理委派查询、读取结果并生成报告 | [比较各地区销售额并生成报告](guides/nl2sql-parent.md) |
| 安装或启动 DataAgent | [选择安装方式](guides/deploy-source.md)、[独立包部署](guides/deploy-packages.md)或[在 Linux 使用自定义下载源部署](guides/deploy-mirrors.md) |
| 在工作台提问和查看结果 | [用 Web 工作台提问](guides/web.md)、[在终端使用 DataAgent](guides/tui.md)、[选择数据来源](guides/inputs.md)和[查找会话产物与恢复会话](guides/sessions-and-outputs.md) |
| 配置模型与输入目录 | [配置模型并验证首次调用](guides/configuration.md)和[选择数据来源](guides/inputs.md) |
| 安装或启用已有能力 | [Skill 安装与使用](guides/skills.md)、[插件安装、启用与配置](guides/plugins.md)、[连接 MCP 服务](guides/integrate/extensions/mcp.md)和 [连接语义层服务](guides/integrate/extensions/semantic-service.md) |
| 将 DataAgent 接入自己的应用 | [选择调用方式：Python、HTTP 或 A2A](guides/integrate/index.md)、[用 Python SDK 调用 Agent](guides/integrate/sdk.md)、[用 HTTP 发起对话并接收 AG-UI 事件](reference/agent-runtime.md)和 [用 A2A 连接 Agent 并管理任务](guides/integrate/a2a.md) |
| 查询复杂配置的最终值或业务插件参数 | [配置加载顺序与覆盖规则](guides/configuration-merge.md)、[配置字段速查](reference/configuration.md)和[内置插件与参数](reference/builtin-plugins.md) |
| 查文件用途、日志或定位故障 | [查找 Home 目录与运行文件](guides/home-layout.md)、[查看日志并定位请求](guides/logs.md)和[故障排查](guides/troubleshooting.md) |
| 检查会话记录或运行轨迹 | [用 SQLite 检查会话记录](guides/session-storage.md)、[用执行轨迹对接评测框架](guides/trace-evaluation.md)和[实时导出执行轨迹](guides/trace-export.md) |
| 了解支持的行为和安全边界 | [支持的能力与启用条件](concepts/capabilities.md)、[客户端、服务与数据如何连接](concepts/architecture.md)和[安全说明](concepts/security.md) |
| 求助、反馈或分享场景 | [联系、反馈与参与贡献](community/index.md)和[提交案例](community/scenario-cases.md) |

要编写 Skill、插件、工具、Hook、子代理或修改 DataAgent 源码，请从[开发者导读：从扩展到源码](../development/index.md)开始。
