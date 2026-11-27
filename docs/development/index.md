# 开发者文档

在这里编写自定义扩展，或查阅 DataAgent 源码开发、测试、维护和发布的说明。只需安装和配置现有能力时，从[配置入门](../zh/guides/configuration.md)进入；无需先阅读开发文档。英文正文有对应的[开发者入口](../en/development/index.md)。

| 我想要 | 从这里开始 |
| --- | --- |
| 编写插件、Skill、工具或运行期策略 | [选择扩展机制](../zh/guides/integrate/extensions/overview.md)、[编写插件](../zh/guides/integrate/extensions/plugins.md)、[编写 Skill](../zh/guides/integrate/extensions/skills.md)、[工具](../zh/guides/integrate/extensions/tools.md)、[Hook](../zh/guides/integrate/extensions/hooks.md)和[子代理](../zh/guides/integrate/extensions/subagents.md) |
| 实现人工反馈或澄清流程 | [人工交互与恢复](../zh/guides/integrate/extensions/hitl.md)和[de-agent 策略示例](../zh/guides/integrate/extensions/de-agent-hitl.md) |
| 提交第一个改动 | [贡献指南](../../CONTRIBUTING.md)、[开发环境](setup.md)和[测试](testing.md) |
| 找到要改的模块 | [架构概览](architecture/overview.md)、[启动](architecture/bootstrap.md)、[执行](architecture/execution.md)、[扩展生命周期](architecture/extension-lifecycle.md)和[状态与存储](architecture/state-and-storage.md) |
| 修改 HTTP 或协议适配 | [HTTP 实现与测试](reference/rest-api.md)、[AG-UI 协议](../zh/reference/events.md)和[A2A 参考](../zh/reference/a2a.md) |
| 调试运行时 | [开发环境中的调试说明](setup.md#debug-backend)、[可观测性](architecture/observability.md)和[安全边界](architecture/security-boundaries.md) |
| 理解长对话摘要、文件卸载与溢出恢复 | [上下文管理](architecture/context-management.md)和[上下文压缩机制](architecture/context-compression.md) |
| 维护 Core | [Core 维护](core-maintenance.md) |
| 查 Home 文件用途、会话状态与轨迹 | [Home 目录与文件](architecture/home-layout.md)、[状态与存储](architecture/state-and-storage.md)和[执行 Trace](architecture/execution-traces.md) |
| 构建和验证交付产物 | [现行发布流程](release.md) |
| 从旧版迁移配置和任务 | [main_legacy 与 main 迁移对照](archive/main-legacy-migration.md) |

安装启动、配置 Skill/MCP/插件、调用 API 或使用 SDK，请参阅[使用与集成](../zh/index.md)或 [Use and Integration](../en/index.md)。
