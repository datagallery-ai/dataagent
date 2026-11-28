# 使用与集成

从这里开始试用、部署和使用 DataAgent，或将它接入自己的系统。

第一次使用，先按[快速开始](quick-start.md)收到一条回复，再选[场景案例](guides/scenarios.md)验证实际任务。已经跑通后，需要哪项能力就配置哪项；Skill、MCP 和插件不是所有任务的共同前置条件。

| 我想要 | 从这里开始 |
| --- | --- |
| 完成第一次提问 | [快速开始](quick-start.md) |
| 选择专用查询或主子代理分析 | [案例概览与选择](guides/scenarios.md) |
| 查询样例数据库并生成 CSV | [NL2SQL 专用查询：SQLite → CSV](guides/sqlite-tutorial.md) |
| 让主代理委派查询、读取结果并生成报告 | [主子代理数据分析](guides/nl2sql-parent.md) |
| 安装或启动 DataAgent | [选择安装方式](guides/deploy-source.md)、[独立包部署](guides/deploy-packages.md)或[自定义镜像部署](guides/deploy-mirrors.md) |
| 在工作台提问和查看结果 | [Web 工作台](guides/web.md)、[TUI](guides/tui.md)、[数据输入](guides/inputs.md)和[会话与产物](guides/sessions-and-outputs.md) |
| 配置模型与输入目录 | [配置入门与模型](guides/configuration.md)和[数据输入](guides/inputs.md) |
| 安装或启用已有能力 | [Skill](guides/skills.md)、[插件](guides/plugins.md)、[MCP](guides/integrate/extensions/mcp.md)和 [SemanticLayer](guides/integrate/extensions/semantic-service.md) |
| 将 DataAgent 接入自己的应用 | [选择接入方式](guides/integrate/index.md)、[Python SDK](guides/integrate/sdk.md)、[HTTP / AG-UI](reference/agent-runtime.md)和 [A2A](guides/integrate/a2a.md) |
| 查询复杂配置的最终值或业务插件参数 | [配置加载与合并](guides/configuration-merge.md)、[配置字段](reference/configuration.md)和[内置插件参数](reference/builtin-plugins.md) |
| 查文件用途、日志或定位故障 | [Home 目录与文件](guides/home-layout.md)、[日志查看与定位](guides/logs.md)和[故障排查](guides/troubleshooting.md) |
| 检查会话记录或运行轨迹 | [会话记录与 SQLite](guides/session-storage.md)、[轨迹文件与评测框架对接](guides/trace-evaluation.md)和[轨迹实时导出（OTLP）](guides/trace-export.md) |
| 了解支持的行为和安全边界 | [能力全览](concepts/capabilities.md)、[架构概览](concepts/architecture.md)和[安全说明](concepts/security.md) |
| 求助、反馈或分享场景 | [社区与反馈](community/index.md)和[提交案例](community/scenario-cases.md) |

要编写 Skill、插件、工具、Hook、子代理或修改 DataAgent 源码，请从[开发者文档](../development/index.md)开始。
