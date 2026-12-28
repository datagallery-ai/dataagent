# YAML 配置说明

[config.yaml](config.yaml) 是覆盖当前全部产品配置字段的可运行示例，并启用两个随附的 Python Hook。
只需要默认配置时，使用 [config.example.yaml](../config.example.yaml)。YAML 支持注释。本文说明怎样运行示例，完整字段见[配置参考](../docs/zh/administration/1.2-configuration-fields.md)。

## 配置文件清单

| 用途 | YAML 文件 | 加载位置 |
| --- | --- | --- |
| 个人产品配置 | `<home>/config.yaml` | bootstrap 自动读取 |
| 显式产品配置 | `--config <path>/config.yaml` | 替代 Home config.yaml，不与它叠加 |
| Home 初始化模板 | `dataagent/bootstrap/templates/config.yaml` | 首次初始化时复制，不覆盖已有目标文件 |
| 最小配置示例 | `config.example.yaml` | 手动复制或显式指定 |
| 完整配置示例 | `examples/config.yaml` | 显式指定，随附 `hooks/` |
| nl2sql 入口 | `examples/nl2sql-entry/config.yaml` | 显式指定；`dataagent.entry` 为 `nl2sql` |
| ask-metrics 指标查询 | `examples/ask-metrics.yaml` | 显式指定；主 Agent 把指标问题委派给 `ask-metrics` 子代理，由语义层编译 SQL |
| SemanticLayer 交互 | [semantic-service/config.yaml](semantic-service/config.yaml) | 配合随附的 [semantic-service 插件](plugins/semantic-service/.plugin.yaml)，通过 TUI 查询语义元数据 |
| NL2SQL 专用查询：SQLite → CSV | [sqlite-tutorial/config.yaml](sqlite-tutorial/config.yaml) | [案例脚本](sqlite-tutorial/run.py)默认直接运行 NL2SQL，验证 CSV 产物；见[专用查询案例](../docs/zh/data-analysis/3.2-sqlite-tutorial.md) |
| 主子代理数据分析 | [sqlite-tutorial/parent/config.yaml](sqlite-tutorial/parent/config.yaml) | [主子案例脚本](sqlite-tutorial/run_parent.py)让主代理委派查询、读取 CSV 并生成报告；见[主子代理案例](../docs/zh/data-analysis/3.3-nl2sql-parent.md) |
| 插件清单 | `<plugin>/.plugin.yaml` | Compiler 读取已启用插件 |
| 子 Agent 声明 | 如 `subagents/statistics.yaml` | 由插件 `subagents` 引用 |
| MCP 服务配置 | `<home>/.mcp.yaml`、启用插件的 `<plugin_root>/.mcp.yaml` | 只加载这两处；使用 `mcpServers`，不参与 config.yaml 合并 |

产品配置版本为 `5`，插件清单版本为 `3`，子 Agent 版本为 `1`。
自动发现只读取规范名 `.yaml`；显式文件路径也支持 `.yml`。

## 启动和配置优先级

从仓库根目录运行：

`npm run start:tui` 连接 `/api/v1/runs`（默认 `http://127.0.0.1:8790`，地址来自 `config.yaml` 的 `server.host` 和 `server.port`）。示例配置用 `--config` 传给它拉起的后端。

在控制面的 `DATAAGENT_HOME/.env` 设置 `LLM_MODEL`、`LLM_BASE_URL`、`LLM_API_KEY`。
复制完整示例到其他目录时，需同时复制 `hooks/`，或修改/移除两个示例 Hook。

nl2sql 入口示例不带 Hook：

```bash
uv run python examples/copy_plugin.py nl2sql examples/nl2sql-entry/plugins/nl2sql-entry
npm run start:tui -- --config examples/nl2sql-entry/config.yaml
```

除模型的 `LLM_MODEL`、`LLM_BASE_URL`、`LLM_API_KEY` 外，再设置 `SEMANTIC_BASE_URL` 和 `NL2SQL_DATABASE_PATH`。
`NL2SQL_DATABASE_PATH` 是 sqlite 文件路径。主配置通过 `plugins.enabled: [nl2sql-entry]` 选中场景副本。
示例的 `server.run_timeout_seconds` 是服务端执行时限，`nl2sql/.plugin.yaml params.model_call_budget` 是单次任务的模型调用上限。
这份文件省略的 `hooks`、`model_calls_per_agent`、`tool_calls_per_agent` 和 `input_workspaces` 来自程序默认值，留在配置里，不装进这张图。

ask-metrics 示例同样不带 Hook：

```bash
npm run start:tui -- --config examples/ask-metrics.yaml
```

除模型的三项外，在同一个 `.env` 中设置 `SEMANTIC_BASE_URL` 和 `ASK_METRICS_DATABASE_PATH`（sqlite 文件路径）。
示例把 `semantic.timeout_seconds` 设为 120，因为一次指标检索包含语义层内部的模型调用。
`ask-metrics/.plugin.yaml params` 没有 `model` 参数：`ask-metrics` 子代理不调用 Agent 配置的模型。
这个示例不设置 `dataagent.entry`，仍由主 Agent 通过 `task` 工具委派问题。

主配置与插件清单分别加载：`plugins.enabled` 选择插件，业务参数来自各自 `.plugin.yaml` 的 `params`，不再提供产品侧覆盖或跨插件参数叠加。文件选择、依赖加载和环境优先级见[配置加载规则](../docs/zh/administration/1.3-configuration-merge.md)。场景副本需要先显式复制代码，命令见文末；旧配置迁移见[指南](../docs/zh/administration/2.5-pkg-northbound-migration.md)。

扩展相关配置可在下一轮请求前刷新；模型、宿主路径、`dataagent.entry` 和服务配置仍需重启，见 [扩展生命周期](../docs/zh/development/2.7-extension-lifecycle.md)。字段定义见 [配置参考](../docs/zh/administration/1.2-configuration-fields.md)。

REST 调用示例见[通过 REST 连接 SQLite 并问数](../docs/zh/reference/3.2-database-query.md#ask-question)，需要文件日志时见[接入 backend.log](../docs/zh/administration/3.2-logs.md#entry-points)。A2A 请求参数、等待/异步任务及认证见 [A2A](../docs/zh/reference/1.4-a2a-integration.md)。

## 产品字段

| 字段 | 默认值 / 含义 |
| --- | --- |
| `schema_version` | `5` |
| `dataagent.model` | `"primary"`；引用 `models` 的配置 ID，不是服务端模型名 |
| `server.run_timeout_seconds` | 默认 `900` 秒，限制 Server 执行阶段。SDK 调用方自行控制整轮时限 |
| `dataagent.limits.model_calls_per_agent` | `128`；每个 Agent 每次调用的模型循环上限，非整棵子 Agent 树的预算；不覆盖摘要器所有内部调用 |
| `dataagent.limits.tool_calls_per_agent` | `128`；每个 Agent 每次调用的工具次数上限；主/子 Agent 独立计数，新一轮重置；超限抛错 |
| `dataagent.input_workspaces` | `[]`；可选只读输入列表，在 Home 或显式配置声明；空列表不创建默认输入目录 |
| `dataagent.entry` | `null`；编译型子代理名。设置后图只有该子代理。本示例保持 `null`，仍装配 Deep Agents 根。入口示例见 [nl2sql-entry/config.yaml](nl2sql-entry/config.yaml) |
| `dataagent.hooks` | 默认空；六事件分组，见下一节 |
| `models.<id>.provider` | `"openai"`；当前唯一支持值，OpenAI-compatible 服务也使用它 |
| `models.<id>.name` | 必填非空；服务商实际模型名 |
| `models.<id>.base_url` | 必填非空；API 根地址，是否带 `/v1` 按服务商要求，不填到 `/chat/completions` |
| `models.<id>.api_key` | 必填非空；建议引用 `"$env{LLM_API_KEY}"` |
| `models.<id>.timeout_seconds` | `300`（5 分钟），模型 SDK 的 HTTP 请求超时。REST/AG-UI 和入站 A2A 的执行还受 `server.run_timeout_seconds` 约束。直接用 Python SDK 时，由调用方控制整轮时限 |
| `models.<id>.max_retries` | `2`；非负整数，模型 SDK 单次请求的最大重试次数（首次请求不计）；`0` 禁用 |
| `plugins.enabled` | 默认 `[]`；本示例为 `["common"]`，需先把 `examples/plugins/common` 完整复制到 `<home>/plugins/common`；按顺序装配，不允许重复 ID；`[]` 不禁用独立 Skills/Hooks 和宿主工具 |
| `plugins.paths` | `[]`；填写每个插件自身目录，不是插件集合父目录；添加路径不等于启用 |
| `server.host` | `"127.0.0.1"`；默认本地监听，无个人登录或租户隔离 |
| `server.port` | `8790`；1–65535，被占用则报错，不复用未知服务 |

多个模型可放在 `models` 中，修改 `dataagent.model` 后重启切换；没有自动 fallback 或动态切换接口。
启动时只展开默认模型的环境引用；工具通过 `runtime.context.get_model("模型ID")` 首次获取其他模型时，
再使用启动时捕获的环境值解析该模型。未使用模型的变量可以暂不定义，实际使用时缺失则报错。
工具的完整示例见 [llm-utils](plugins/llm-utils/README.md)；该机制不增加 `/model` 命令。

## 示例 Hook

[config.yaml](config.yaml) 从同目录的 `hooks/` 注册两个示例函数：

```yaml
dataagent:
  hooks:
    before_model:
    - entrypoint: hooks/check_input.py:handle
      params:
        max_chars: 4000
    before_tool:
    - entrypoint: hooks/check_tool.py:handle
      matcher: common__summarize_numbers
      params:
        blocked_tools: []
```

复制配置时请一起复制 `hooks/`。按[Hook 指南](../docs/zh/reference/2.5-Hooks.md#hook-signatures)选择事件和函数签名，声明字段见[扩展参考](../docs/zh/administration/1.5-extension-schema.md)。

## 插件、路径和内部状态

插件目录名、`.plugin.yaml` 的 `id`、`plugins.enabled` 中的 ID 必须一致。
候选目录来自内置插件、Home `plugins/<id>` 和显式 `plugins.paths`。
同一真实目录只计一次，同一启用 ID 对应多个不同目录时报错，不做隐式覆盖。

配置中的 `plugins.paths` / workspace `path` 以该配置文件目录为基准，支持绝对路径和 `~/`。
workspace 条目为 `{"name": "inputs", "path": "./data", "read_only": true}`：`name` 为展示/标识名称，必须唯一；`path` 必须存在且可读；当前只允许 `read_only: true`。
CLI 相对路径仍以启动 cwd 为基准。

默认输入目录来自 Home 或显式选择的 YAML 中的 `dataagent.input_workspaces`。未声明时列表为空。
默认 user 是 `default`。显式 workspace 不追加用户/session 子目录；恢复 session 使用已保存的输入绑定。
Home 由进程 `DATAAGENT_HOME` 指定，默认 `~/.dataagent`；它同时决定配置、扩展和运行状态根。cwd 只解析相对参数，cwd 和输入目录都不提供自动配置层。

模型直接使用 workspace 的真实绝对路径读取输入，产出写入 `<home>/outputs/<user>/<session>/`。
文件工具和 shell 使用相同的真实路径；shell 的 cwd 是当前 session 的 outputs，无虚拟路径转换。
检查点、会话索引和后端日志留在 Home runtime；控制面会话目录只保留 `traces/`，用于保存运行轨迹。
`--user` 仅选择本地资源 profile，不是登录。A2A JSON-RPC 可用共享 Bearer 令牌，REST 不受该令牌保护。

独立 Skills 仅自动发现于 Home；任意 `--config` 旁的 `skills/` 不会自动发现。
Tools、SubAgents 和 Prompts 在插件 `.plugin.yaml` 中声明，不是顶层产品字段。
模型固定使用 Chat Completions，`max_retries` 默认 `2`。仅使用 SDK 原生连接/超时和可重试 HTTP 错误的退避，
不重跑 Agent、Hook 或工具；已建立流式响应后的读取失败不自动重放。主/子 Agent 共用模型配置。
REST 的 Agent 事件迭代时限包含其中的模型请求、重试等待和工具耗时；并非 HTTP 从接收到结束的总耗时。SDK 直接调用由调用方控制整轮时限。
模型调用限额统计 Agent 循环次数，不统计同一次模型请求内部的 HTTP 重试。重试可能增加等待和服务端费用。
模型支持 `temperature`、`max_tokens`、`extra_body`，省略时保留提供者默认行为；没有独立的 `response_format`、`memory`、任意 backend 或 sandbox 配置入口。

## MCP

格式与语义见 [MCP 配置](../docs/zh/administration/1.6-mcp-configuration.md)。可运行本地示例见
[mcp/.mcp.yaml](mcp/.mcp.yaml) 与 [math_server.py](mcp/math_server.py)。
MCP 服务声明不写入产品 `config.yaml` 或插件 `.plugin.yaml`。
覆盖 stdio、HTTP、SSE 全部支持字段的模板见 [mcp/mcp.full.yaml](mcp/mcp.full.yaml)，
字段、路径及凭证配置见 [MCP 示例说明](mcp/README.md)。完整模板包含占位远程地址，使用前需替换或删除。

## 场景插件的完整副本

主配置已升级为 v5，插件参数不再放在 `plugins.config` 中。每个场景的完整 `.plugin.yaml` 都在它自己的 `plugins/` 下；首次使用前显式复制实现代码，复制脚本不会合并或覆盖目标清单：

| 场景主配置 | 复制实现的命令 |
| --- | --- |
| `nl2sql-entry/config.yaml` | `uv run python examples/copy_plugin.py nl2sql examples/nl2sql-entry/plugins/nl2sql-entry` |
| `nl2sql-bird-workflow/config.yaml` | `uv run python examples/copy_plugin.py nl2sql examples/nl2sql-bird-workflow/plugins/nl2sql-bird` |
| `udn/config.yaml` | `uv run python examples/copy_plugin.py nl2sql examples/udn/plugins/nl2sql-udn` |
| `nl2sql-react/config.yaml` | `uv run python examples/copy_plugin.py nl2sql-react examples/nl2sql-react/plugins/nl2sql-react-example` |
| `sqlite-tutorial/config.yaml` | `uv run python examples/copy_plugin.py nl2sql examples/sqlite-tutorial/plugins/nl2sql-tutorial` |
| `sqlite-tutorial/parent/config.yaml` | `uv run python examples/copy_plugin.py nl2sql examples/sqlite-tutorial/parent/plugins/nl2sql-parent` |
| `semantic-service/config.yaml` | 无需复制，直接引用随附的 `examples/plugins/semantic-service` |

SQLite 的 `run.py` / `run_parent.py` 会为运行生成独立副本；手动指定其配置时按表中命令先准备。不要把生成目录中的同 ID 插件再次复制到另一个候选来源，否则加载器会报告歧义。详见[配置迁移](../docs/zh/administration/2.5-pkg-northbound-migration.md)。
