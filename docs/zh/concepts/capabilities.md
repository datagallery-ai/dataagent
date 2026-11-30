# 支持的能力与启用条件

首次对话只需配置模型。按业务任务选择下面的能力，再进入对应配置或案例；安装或编写所有扩展不是上手前提。

<a name="business-capabilities"></a>

## 业务能力与启用条件

| 想完成的任务 | 需要的能力与条件 | 配置与验证入口 |
| --- | --- | --- |
| 阅读本机文件并整理结果 | 默认根 Agent、可读输入目录、会话产物目录 | [选择数据来源](../guides/inputs.md)、[查找会话产物与恢复会话](../guides/sessions-and-outputs.md) |
| 使用固定操作说明 | 已安装的 Skill；涉及工具时还需对应工具可用 | [Skill 安装与使用](../guides/skills.md) |
| 自然语言查库并取得 CSV | `nl2sql` 插件、模型、可访问的业务库；schema 可直接提供或来自语义服务 | [用自然语言查订单并导出 CSV](../guides/sqlite-tutorial.md)、[比较各地区销售额并生成报告](../guides/nl2sql-parent.md) |
| 以工具循环查询 SQLite | `nl2sql-react` 插件、支持工具调用的根模型、SQLite 配置 | [内置插件与参数](../reference/builtin-plugins.md) |
| 生成新建表或加列 SQL | `de-agent` 插件、语义元数据与业务规则；数据验证服务按配置准备 | [根据元数据生成建表与加列 SQL](../guides/de-agent-tutorial.md) |
| 使用语义层组织的数据问答能力 | `data-qa` 插件及其所需语义/本体配置 | [内置插件与参数](../reference/builtin-plugins.md) |
| 调用已有远端工具 | 可访问的 MCP 服务与凭据 | [连接 MCP 服务](../guides/integrate/extensions/mcp.md) |

插件参数和连接引擎以[内置插件与参数](../reference/builtin-plugins.md)为准，SQL 方言名称不等于已经实现对应的连接驱动。

<a name="client-capabilities"></a>

## 客户端操作

Web 和 TUI 共用 Server 的会话、配置和产物。下表说明两端可以做什么，以及相应的集成契约。

| 能力 | Web | TUI | Server |
| --- | --- | --- | --- |
| 对话 | 打开 `/data-tasks` 后提问 | 在终端输入问题 | `POST /api/v1/runs` |
| 会话与人工反馈 | 重新打开会话，或回答当前待处理的问题 | 用 `/resume` 打开会话，在对话中回复待处理的问题 | [REST API 参考 · 读取会话](../reference/rest-api.md#session-detail)和 [AG-UI 事件与运行契约 · 等待用户回答](../reference/events.md#hitl) |
| 产物 | 查看当前会话产物 | `/outputs` | [REST API 参考 · 产物](../reference/rest-api.md#outputs) |
| 取消一轮 | 停止当前轮次 | `/stop` 调用取消接口，随后关闭本地流 | `POST /api/v1/runs/{runId}/cancel` |
| 模型与数据输入 | 使用 Server 配置和会话已绑定的输入目录 | 同 Web | [配置模型并验证首次调用](../guides/configuration.md)和[选择数据来源](../guides/inputs.md) |
| Skill、插件与 MCP | 使用 Server 已加载的能力 | 同 Web | [Skill 安装与使用](../guides/skills.md)、[插件安装、启用与配置](../guides/plugins.md)和 [连接 MCP 服务](../guides/integrate/extensions/mcp.md) |
| 健康检查 | 直接访问 Server 地址检查 | 源码启动器会探测配置的 Server | `GET /healthz`、`GET /ready` |
| 身份 | 显示 Server 的本地用户 | 连接已有 Server 时使用同一本地用户 | `GET /api/v1/me` 返回由 `--user` 选择的本地用户 |

程序应查询[REST API 参考 · 健康与身份](../reference/rest-api.md#health-and-identity)确认字段和返回值。

Server 当前没有数据源注册、知识库、工作区配置、模型 Profile 创建或测试、会话改名、删除、分支或 Trace DAG 的 REST 接口。数据库问答需要配置并启用相应插件。详见[选择数据来源 · 支持的输入](../guides/inputs.md#supported-inputs)。
