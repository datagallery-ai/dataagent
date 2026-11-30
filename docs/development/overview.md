# 开发者导读：从扩展到源码

在这里编写自定义扩展，或查阅 DataAgent 源码开发、测试、维护和发布的说明。只需安装和配置现有能力时，从[配置模型并验证首次调用](../zh/guides/configuration.md)进入；无需先阅读开发文档。英文正文有对应的[开发者入口](../en/development/index.md)。

| 我想要 | 从这里开始 |
| --- | --- |
| 编写插件、Skill、工具或运行期策略 | [选择扩展开发方式](../zh/guides/integrate/extensions/overview.md)、[编写插件](../zh/guides/integrate/extensions/plugins.md)、[编写 Skill](../zh/guides/integrate/extensions/skills.md)、[编写可供 Agent 调用的工具](../zh/guides/integrate/extensions/tools.md)、[编写 Hook](../zh/guides/integrate/extensions/hooks.md)和[开发子代理](../zh/guides/integrate/extensions/subagents.md) |
| 实现人工反馈或澄清流程 | [实现人工交互与恢复](../zh/guides/integrate/extensions/hitl.md)和[示例：为 de-agent 的 SQL 任务加入人工复核](../zh/guides/integrate/extensions/de-agent-hitl.md) |
| 提交第一个改动 | [贡献指南](../../CONTRIBUTING.md)、[开发环境](setup.md)和[测试](testing.md) |
| 找到要改的模块 | [源码架构总览](architecture/overview.md)、[服务启动流程](architecture/bootstrap.md)、[一轮任务如何执行](architecture/execution.md)、[扩展生命周期](architecture/extension-lifecycle.md)和[状态与存储](architecture/state-and-storage.md) |
| 修改 HTTP 或协议适配 | [HTTP 与协议适配](reference/rest-api.md)、[AG-UI 事件与运行契约](../zh/reference/events.md)和[A2A 参考](../zh/reference/a2a.md) |
| 调试运行时 | [开发环境 · 调试后端](setup.md#debug-backend)、[可观测性](architecture/observability.md)和[安全边界实现](architecture/security-boundaries.md) |
| 理解长对话摘要、文件卸载与溢出恢复 | [上下文与提示](architecture/context-management.md)和[上下文压缩机制](architecture/context-compression.md) |
| 维护 Core | [Core 维护](core-maintenance.md) |
| 查 Home 文件用途、会话状态与轨迹 | [路径解析与会话绑定](architecture/home-layout.md)、[状态与存储](architecture/state-and-storage.md)和[执行轨迹与 OTLP 文件格式](architecture/execution-traces.md) |
| 构建和验证交付产物 | [构建与发布](release.md) |
| 从旧版迁移配置和任务 | [从 main_legacy 迁移配置与任务](archive/main-legacy-migration.md) |

安装启动、配置 Skill/MCP/插件、调用 API 或使用 SDK，请参阅[文档快速入口](../zh/index.md)或 [Use and Integration](../en/index.md)。
