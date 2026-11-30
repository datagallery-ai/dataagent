# Python API 参考

安装 DataAgent 后使用 `import dataagent`。包版本可查 `dataagent.__version__`。模型和图相关的模块按需导入。调用示例见 [用 Python SDK 调用 Agent](../guides/integrate/sdk.md)。

接口分三层。先用公开 SDK；只有在写宿主服务或需要原生 LangGraph 图时，才用后两层。

| 层 | 模块 | 给谁 | 稳定性 |
| --- | --- | --- | --- |
| 公开 SDK | `dataagent` | 在 Python 里调用 Agent 的人、写工具的人 | 对外契约 |
| 宿主接口 | `dataagent.host` | 把 Agent 提供给其他客户端的服务，例如 `dataagent serve` | 对外契约，面向宿主 |
| 低层接口 | `dataagent.lowlevel` | 需要自己管理 LangGraph 图和上下文的人 | 跟随 LangGraph 变化，可能调整 |

各层的导出以 [dataagent](../../../dataagent/__init__.py)、[dataagent.host](../../../dataagent/host.py)和 [dataagent.lowlevel](../../../dataagent/lowlevel.py) 中的 `__all__` 为准。

<a name="public-sdk"></a>

## 公开 SDK（`dataagent`）

| 名称 | 作用 |
| --- | --- |
| `LaunchOptions` | 启动输入，包括配置文件、环境文件和用户。冻结数据类 |
| `prepare_runtime` | `LaunchOptions` → `PreparedRuntime`。读取配置并校验，不创建 Agent |
| `PreparedRuntime` | `prepare_runtime` 的结果：设置、路径和扩展位置。只读，不要自己构造 |
| `create_agent` | 由 `PreparedRuntime` 创建 `Agent`。唯一推荐的创建方式 |
| `Agent` | `create_agent` 的返回类型。用于类型标注，不要自己构造 |
| `load_mcp_tools` | 加载已配置的 MCP 服务工具。无配置时返回空列表，使用方法见 [连接 MCP 服务](../guides/integrate/extensions/mcp.md) |
| `AgentContext` | 工具里 `ToolRuntime[AgentContext]` 的上下文类型：配置的模型、语义客户端、插件配置 |
| [`SemanticServiceClient`](#semantic-client) | SemanticLayer HTTP 客户端：元数据查询、语义召回与实体检索 |
| `collect_model_stream(model, messages, **kwargs)` | 以流式调用模型并合成一条完整消息，保留工具调用、推理和用量。插件里调用 `AgentContext.get_model()` 返回的模型时用它 |
| `SubagentServices` | 编译子代理工厂 `factory(params, services)` 的第二个参数：`get_model`、`semantic_client`、`outputs_dir`、`run_hooks` |
| `ConfigurationLoadError` | 配置文件不存在、不是合法 YAML 或校验失败。`ValueError` 的子类 |
| `DataAgentError` | DataAgent 诊断异常的基类，字段包括 `source`、`component`、`fact`、`trace_id`。`ConfigurationLoadError`、`LoopDetectedError`、`A2ACallError` 都继承它，并保留各自的内置基类（`ValueError`、`RuntimeError`）。语义服务客户端也抛出它 |
| `LoopDetectedError` | 循环检测终止本轮。`kind` 说明是文本复读还是工具循环 |
| `safe_error` | 把异常渲染成 `{"code", "message"}`：去掉已知密钥和终端控制符，消息截断到 1500。`code` 的取值见 [AG-UI 事件与运行契约](events.md) |
| `read_yaml` | 从指定路径读取严格 YAML 配置 |
| `HITLHandler`、`HITLContext`、`HITLState`、`InteractionRequest`、`TriggerDecision`、`ResumeDecision` | 人工反馈的扩展接口，见[人工交互 API](#hitl-api)；使用步骤见[实现人工交互与恢复](../guides/integrate/extensions/hitl.md) |
| `MCPConfig`、`MCPInfrastructureError` | 数据网关的 MCP SQL 连接参数类型和基础设施异常，见 [连接 MCP 服务 · 区分 NL2SQL 的 MCP 数据库连接](../guides/integrate/extensions/mcp.md#nl2sql-mcp) |
| `build_sql_service`、`check_engine_driver`、`check_read_only_sql`、`check_sql` | 构建 SQL 服务、检查引擎依赖和 SQL 的数据网关接口 |
| `recall_database`、`RecallOptions`、`RecallError` | SQLite 数据库探索的异步入口、选项和错误类型 |

<a name="launch-options"></a>

### `LaunchOptions`

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `config` | `None` | 配置文件。省略时读 Home `config.yaml` |
| `env_file` | `None` | 环境文件。设置后用这一份代替 Home `.env` |
| `user_id` | `"default"` | 本地用户 ID，决定 `runtime/users/<user>/` |
| `cwd` | `Path.cwd()` | 相对路径的基准 |
| `init_home` | `False` | `True` 时创建 Home 模板，不覆盖已有文件 |
| `session_id` | `None` | 验证指定会话已存在且属于当前用户。Agent 的调用仍使用 `configurable.thread_id` 选会话 |

输入目录从所选 YAML 的 `dataagent.input_workspaces` 读取。宿主可在创建 Agent 时显式指定，见[宿主接口](#host-api)。环境取值见[命令与环境变量 · 环境变量](cli-and-environment.md#environment-variables)。

<a name="create-agent"></a>

### `create_agent`

```text
create_agent(runtime, *, model=None, checkpointer=None, session=None,
             input_workspaces=None, mcp_tools=None, extension_revision=None,
             semantic_client=None)
```

| 参数 | 说明 |
| --- | --- |
| `checkpointer` | LangGraph checkpointer。要跨进程保留对话历史时传持久化实现 |
| `mcp_tools` | 配置了 MCP 时必传，值来自 `await load_mcp_tools(runtime)`。未配置 MCP 服务时可省略 |
| `semantic_client` | 宿主已有语义客户端时传入，Agent 不关闭它。省略时，配置了 `semantic` 就由 Agent 创建并拥有 |
| `model` | 覆盖默认模型对象，主要用于测试 |

`create_agent` 先校验入口、插件声明、MCP、Hook 和语义客户端。在预检阶段只读取声明和说明文件，插件 Python 在构图时加载。普通 SDK 调用在首次使用会话时构图。宿主传入 `session` 时，创建 Agent 的过程中会打开该会话并构图。未知关键字会触发 `TypeError`。宿主参数详见[宿主接口](#host-api)。

<a name="agent"></a>

### `Agent`

| 成员 | 行为 |
| --- | --- |
| `invoke` / `ainvoke` / `stream` / `astream` / `astream_events` | 参数同 LangGraph，另加调用级 `output_dir`。按 `config["configurable"]["thread_id"]` 选择会话，默认是 `sdk` 或创建 Agent 时显式指定的会话。首次使用时创建 |
| `close` / `aclose` | 关闭本 Agent 创建的语义客户端。传入的客户端保持打开 |
| 上下文管理器 | `with` 退出时调用 `close`，`async with` 退出时等待 `aclose` |

- 不同 `thread_id` 可以并发。同一 `thread_id` 上的重叠调用会报错。
- `stream()` 在调用时准备会话并校验路径。同步和异步流都在迭代时持续占用会话，流结束、出错或关闭时释放。提前停止见[用 Python SDK 调用 Agent · 提前结束事件流](../guides/integrate/sdk.md#close-stream)。
- `output_dir` 在首次绑定会话时生效。之后沿用原目录，路径约束见[查找会话产物与恢复会话](../guides/sessions-and-outputs.md)。
- 每个会话缓存独立的图和上下文，本 Agent 实例共享模型客户端。图缓存目标大小为 32，只淘汰空闲图，优先淘汰最久未用的图。若活跃会话较多，缓存可暂时超过该值。对话历史由 checkpointer 保存，Trace 由会话图按轮记录。

<a name="agent-context"></a>

### `AgentContext`

工具通过 `runtime.context` 拿到它，SDK 用户不需要自己构造。

| 成员 | 说明 |
| --- | --- |
| `get_model(name=None)` | 返回配置的模型。省略别名时用 `dataagent.model`。未知别名抛出 `ValueError` |
| `semantic_client` | 语义客户端，没有配置 `semantic` 时为 `None` |
| `session.outputs` | 本轮产物目录 |
| `home` | 已解析的 Home 路径，用于跨会话共享的资源 |
| `get_plugin_config(plugin_id)` | `plugins.config.<plugin_id>` 的副本。插件未启用时抛出 `ValueError` |
| `get_plugin_state(plugin_id)` | 当前会话图上下文中该插件的私有内存字典。只有已启用插件可以访问，字典随进程内上下文保存。Checkpoint 不含该状态，插件自己负责并发同步 |

<a name="host-api"></a>

## 宿主接口（`dataagent.host`）

宿主是把 Agent 提供给其他客户端的长驻服务，例如 `dataagent serve`。只调用 Agent 的程序不需要这一节。

| 名称 | 作用 |
| --- | --- |
| `refresh_extensions(runtime)` | 重读插件、Hook 和 MCP 声明，返回新的 `PreparedRuntime`。保留模型、路径和启动策略。先编译成功再替换正在使用的 PreparedRuntime；进行中的调用继续用旧图 |
| `extension_revision(runtime)` | 扩展来源的 SHA-256 指纹，用来判断是否需要刷新。不含业务输入和会话状态 |
| `server_listen(options=None)` | 读所选配置的 `server` 段，按 `prepare_runtime` 的环境规则展开 `$env{NAME}`（含 `options.env_file`），返回 `(host, port)`。没有 Home 配置文件且未显式指定配置时使用默认 `127.0.0.1:8790`。所选配置读取、环境展开或校验失败时抛出异常。`prepare_runtime` 失败时也能用 |
| `error_code(error)` | 把异常映射为固定错误码 |
| `configure_logging(runtime=None)` | 宿主启动时配置统一的 `backend.log`。无 runtime 时也能记录早期启动错误 |
| `register_log_secrets(values)` | 扩展或凭据刷新后追加脱敏值，保留旧运行凭据的脱敏能力 |
| `diagnostic_traceback(error, secrets=())` | 返回完整的脱敏堆栈，用于诊断日志，不作为公开错误响应 |
| `log_context` | 宿主用 ContextVar 绑定 `requestId`、`threadId`、`runId` 等关联字段，结束后重置 token |
| `OPAQUE_ID_PATTERN` | 客户端给的 ID（`threadId`、`runId`、用户）的正则：`[A-Za-z0-9][A-Za-z0-9_-]{0,127}`。宿主校验请求时用它 |
| `ERROR_CODES` | 用于 `safe_error` 和 [AG-UI 事件与运行契约 · 失败](events.md#errors) 的固定错误码。异常类可通过 `error_code` 指定集合内的值 |
| `ServerSettings` | 监听地址和端口的校验模型 |
| `opaque_id(value, label)` | 校验并返回符合 `OPAQUE_ID_PATTERN` 的 ID |
| `log_event(...)` / `safe_interrupt_fields(...)` | 记录结构化事件，或对人工交互字段递归脱敏 |

宿主另外使用这些成员：

- `create_agent(..., session=, input_workspaces=, extension_revision=)`：
  - `session` 指定默认会话，必须是当前 Home 和用户下的标准会话路径，否则立即报错。
  - `input_workspaces=None` 时，新会话用配置默认值，已有会话沿用保存值；显式元组（包括 `()`）必须和已有绑定的路径及顺序一致。名称不参与比较。
  - `extension_revision` 是上面 `extension_revision(runtime)` 的值，用来让 Skill 缓存跟随扩展刷新。
- `runtime.paths.open_session(thread_id, *, create, output_dir=None, input_workspaces=None)`：登记或恢复会话，返回 `(SessionPaths, workspaces)`，可传给上面两个参数。`create=False` 时会话不存在返回 `None`。目录规则见 [查找会话产物与恢复会话](../guides/sessions-and-outputs.md)。
- `agent.as_agui(name="dataagent", **kwargs)`：创建 AG-UI 适配器，执行 `run(input)` 时按 `input.thread_id` 选择会话。每个请求用新的适配器。
- `agent.graph_for(thread_id)`：取得已有会话的原生图，例如读状态 `graph_for(t).aget_state(config)`。会话不存在时抛出 `ValueError`。`agent.graph` 是默认会话的图，首次访问会创建默认会话。

<a name="lowlevel-api"></a>

## 低层接口（`dataagent.lowlevel`）

`build_graph` 打开一个会话并返回绑定该会话的原生 LangGraph `CompiledStateGraph`。构建时校验已有路径或按该会话登记路径。调用方在调用图时传递上下文，负责语义客户端的生命周期。需要按线程路由和复用多个会话图时，使用 `create_agent`。

```python
from dataagent import AgentContext, load_mcp_tools
from dataagent.lowlevel import build_graph

context = AgentContext(runtime, semantic_client=client)
graph = build_graph(
    runtime,
    context=context,
    checkpointer=checkpointer,
    mcp_tools=await load_mcp_tools(runtime),
)
result = await graph.ainvoke(inputs, config, context=context)
```

```text
build_graph(runtime, *, checkpointer=None, model=None, session=None,
            input_workspaces=None, mcp_tools=None, extension_revision=None, context=None)
```

- 省略 `session` 和 `context` 时用名为 `sdk` 的会话。
- 配置了 MCP 却没传 `mcp_tools` 时失败。配置了语义服务、而 `context` 没有语义客户端时失败。
- `dataagent.entry` 有值时只挂该编译型入口。
- 额外的 LangChain callback 放在调用的 `config["callbacks"]`，或用 `graph.with_config(callbacks=[...])`。

<a name="semantic-client"></a>

## SemanticLayer 客户端

`SemanticServiceClient` 从 `dataagent` 导入，是独立的同步 HTTP 客户端，不属于宿主或低层图接口。配置连接、证书并用自然语言验证服务，见 [连接语义层服务](../guides/integrate/extensions/semantic-service.md)。

### 构造与所有权

| 使用方式 | 创建与关闭 |
| --- | --- |
| REST Server | 按 `semantic` 配置在进程生命周期内创建一个共享客户端，注入每个 Agent 的 `AgentContext`，由宿主关闭 |
| `create_agent(runtime)` | 未传 `semantic_client` 且配置了 `semantic` 时，由 SDK 创建；`Agent.close()` / `aclose()` 关闭它 |
| `create_agent(runtime, semantic_client=client)` | 借用调用方客户端，Agent 关闭时不关闭该连接；调用方负责关闭 |
| 工具中的 `runtime.context.semantic_client` | 借用宿主提供的客户端，未配置时为 `None`；工具不自行创建或关闭它 |
| `SemanticServiceClient.from_settings(runtime.settings.semantic)` 或直接构造 | 调用方持有客户端，负责 `close()`，也可用 `with` 管理 |

`from_settings` 接收已解析的 `SemanticSettings`，使用其中的地址、Basic 认证、超时、TLS 和场景配置。直接调用 `SemanticServiceClient(base_url, ...)` 时，服务端证书校验默认开启（`verify=True`）；通过 `from_settings` 构造时由配置的 `tls` 决定。

配置的 `tls.verify_server` 默认 `false`。此时没有客户端证书和 `ciphers` 时不校验服务端证书。设为 `true` 时使用默认 SSL 上下文，提供 `ca_file` 时用该 CA。`client_cert` 与 `client_key` 必须成对，非空 `ciphers` 传给 `SSLContext.set_ciphers`。字段约束见[配置字段速查 · semantic](configuration.md#semantic)。

客户端使用同步 `httpx.Client`。异步工具应将调用放入 `asyncio.to_thread`，避免堵住事件循环。拥有连接的客户端在 `close()` 时拒绝新请求，并等待进行中的同步请求结束再关闭连接池。Basic 凭据及其 Base64 形式进入诊断脱敏列表，日志不应输出原始密钥。

### 方法与路径

请求路径以 `/api/semantic/v1/` 为前缀。检索表接口查询语义服务自身的元数据表；业务表接口查询已接入业务库中的表和列。

| 方法 | HTTP 与路径后缀 |
| --- | --- |
| `semantic_retrieve` | `POST semantic/retrieve` |
| `get_table_list` | `GET advanced-search/table-list` |
| `get_table_columns_info` | `GET advanced-search/table-columns-info` |
| `get_columns_sample_values` | `GET advanced-search/column-value-info` |
| `semantic_search_columns` | `GET advanced-search/semantic-search-columns` |
| `get_joinable_tables` | `GET advanced-search/joinable-tables` |
| `get_table_relations_path` | `GET advanced-search/table-relations-path` |
| `vector_search_table_desc` | `GET advanced-search/vector-search-table-desc` |
| `vector_search_column_value` | `GET advanced-search/vector-search-column-value` |
| `sql_few_shots` | `GET advanced-search/sql-few-shots` |
| `search_fulltext` | `GET search/fulltext` |
| `search_basic` | `POST search/basic`，提交检索条件 |
| `search_dsl` | `GET search/dsl` |
| `search_entities(type_name, *, limit=200, offset=0)` | `GET search/basic`，按类型分页列出实体 |
| `get_entity_by_guid` | `GET entity/guid/{guid}` |
| `get_entity_by_unique_attribute` | `GET entity/uniqueAttribute/type/{type_name}` |
| `list_retrieval_tables` | `GET retrieval/tables`，语义层检索表清单 |
| `get_retrieval_table_schema` | `GET retrieval/tables/{table}/schema`，检索表结构 |
| `hybrid_table_columns(tables)` | `POST hybrid/table-columns`，批量取业务表的物理列 |

### 参数约定

定位参数从大到小排列，如库、表、关键词或查询。条数使用关键字参数 `limit`，实际 HTTP 参数按接口发送为 `topK` 或 `limit`；`max_depth`、`sample_count` 也只能按关键字传。

列标识采用 `db.table.column`。`get_columns_sample_values(column_ids, *, sample_count=3)` 的 `sample_count` 范围为 0 到 100。`search_entities` 的 `limit` 范围为 1 到 200，`offset` 必须非负；返回实体列表。

`semantic_retrieve(query, *, db_name=None, evidence=None)` 接收自然语言查询。提供可选参数时将 `db_name`、`evidence` 加入请求体，省略时保留服务的默认召回流程。`search_basic` 的 POST 条件检索与 `search_entities` 的 GET 按类型枚举是两种不同调用。

### 场景视图

配置 `semantic_scenario`，或直接构造时传入 `scenario=`，会在除 health 外的请求中设置 `X-Semantic-Scenario`。`with_scenario(scenario)` 返回共享同一连接池的客户端视图，用于临时切换该请求头。

关闭场景视图不关闭连接池；拥有连接的原客户端仍负责关闭，并等待视图中进行的请求结束。继续使用现有客户端查询即可，无需为每个场景创建连接。

<a name="hitl-api"></a>

## 人工交互 API

使用步骤见[实现人工交互与恢复](../guides/integrate/extensions/hitl.md)，插件清单的字段与默认值见[插件与扩展配置参考 · 人工交互配置](extension-schema.md#hitl-configuration)。本节定义处理器、上下文、中间件与恢复动作，不重复宿主的请求格式；协议入口见 [AG-UI 事件与运行契约 · 等待用户回答](events.md#hitl) 和 [A2A 参考 · 原生 HITL 暂停与恢复](a2a.md#a2a-hitl)。

<a name="hitl-handler"></a>

### `HITLHandler`、上下文与决策

从 `dataagent` 导入 `HITLHandler`、`HITLContext`、`HITLState`、`TriggerDecision`、`InteractionRequest` 和 `ResumeDecision`。处理器可无参构造，实例跨调用共享；交互状态应存入图状态和 Checkpoint，方法应保持幂等以支持重放。

| 方法 | 返回类型 | 默认行为 |
| --- | --- | --- |
| `trigger_policy(context, *, params)` | `TriggerDecision` | 每次匹配阶段或工具调用都会触发 |
| `interaction_builder(context, *, params)` | `InteractionRequest` | 使用 `params.question` 和 `params.options`，缺少问题时用通用问题 |
| `resume_handler(context, *, params)` | `ResumeDecision` | 把回答作为反馈交给模型，动作是 `replan`，不修改业务状态 |

方法可用 `def` 或 `async def`，签名必须保留关键字参数 `params`，不支持生成器。返回值必须是对应的决策对象，不接受等价字典。

`HITLContext` 是冻结数据类，其字段如下：

| 字段 | 含义 |
| --- | --- |
| `state` | 分离的图状态预览；直接修改不会提交 |
| `runtime` | 原生运行时；从 `runtime.context` 借用宿主服务 |
| `policy_id` | 带命名空间的完整策略 ID，如 `my-plugin/clarification` |
| `event` | 当前六阶段之一 |
| `tool_call` | 工具阶段的原始调用（`id`、`name`、`args`），其他阶段为 `None` |
| `tool_result` | `after_tool` 的原生 `ToolMessage` 或 `Command`；状态预览含工具业务更新 |
| `decision` | 问题构建及恢复时可读的触发判定 |
| `interaction` | 恢复时可读的已保存问题 |
| `answer` | 恢复时的用户文本回答 |

| 类型 | 字段与默认值 |
| --- | --- |
| `TriggerDecision` | `triggered=True`、`reason=""`、`payload={}`；未触发时不构建问题 |
| `InteractionRequest` | 必填非空白 `question`；`options=[]` |
| `ResumeDecision` | `action="replan"`、`message=None`、`state_update={}`；动作只接受 `continue`、`replan`、`reject` |

回答必须是非空文本，空白或结构化值会再次暂停并返回 `validation_error`。选项不自动强制枚举校验，业务校验由 `resume_handler` 完成。`state_update` 只接受可序列化业务更新，不能写入 `messages`、`hitl_history`、`hitl_replans` 或 `jump_to`。

处理器可声明 `state_schema`，通常继承 `HITLState` 并增加业务字段。中间件合并兼容的状态字段；同名字段注解不一致时装配失败。提交示例：

```python
return ResumeDecision(
    action="continue",
    state_update={"selected_key": context.answer},
)
```

`selected_key` 需要预先在状态 schema 中声明。工具前的更新可被工具的 `ToolRuntime.state` 读取。实际执行工具时，更新按 before-tool、工具、after-tool 的顺序提交，并遵循字段 reducer。返回 `replan` 或 `reject` 时也提交显式更新。

<a name="hitl-middleware"></a>

### `HITLMiddleware` 与显式装配

中间件位于 `dataagent.extensions.hitl`，负责保存交互、调用 interrupt、接收回答及提交状态。使用异步 `ainvoke` 或 `astream`。

| 接口 | 行为 |
| --- | --- |
| `HITLMiddleware(policies, *, model_feedback=False)` | 接收 `HITLPolicy` 列表；完整策略 ID 必须唯一。`model_feedback=True` 时提供共享反馈工具 |
| `HITLMiddleware.from_config(config, *, root, namespace="main", loader=None)` | 接收 `HITLConfig` 或字典；`root` 是处理器路径基准，`namespace` 用于策略 ID。启用时创建 handler 并提供反馈工具；禁用时返回空中间件 |
| `HITLPolicy(spec, handler, namespace="main")` | 绑定已校验的 `HITLPolicySpec` 和 `HITLHandler`，完整 ID 为 `<namespace>/<spec.id>` |

标准插件装配把已启用来源的策略汇集到默认根图上的一个中间件，并读取 `instructions` 提示词。关闭某个插件的 HITL 会跳过其处理器和提示词，其他来源仍可使用。显式 `from_config` 不负责读取或传入图的提示词。

| 阶段 | 时机 |
| --- | --- |
| `before_agent` | 每次执行开始时，在首次模型调用前运行一次 |
| `before_model` | 每次模型调用前 |
| `after_model` | 模型响应后，执行计划中的工具前 |
| `before_tool` | 单个工具执行前，包括 `task` |
| `after_tool` | 单个工具返回后，父图提交结果前 |
| `after_agent` | 沿结束路径返回前；重新规划可回到模型循环，再次接受复审 |

`matcher` 只支持工具阶段。要匹配特定子代理，设置 `matcher: task`，再由触发器检查 `tool_call.args.subagent_type`。当前没有自动回答或交互超时。

`request_human_feedback(question, reason="", options=None)` 是模型可见的共享工具；`ToolRuntime` 由框架注入。它返回包含原始回答的成功 `ToolMessage`。同一次模型响应中只执行第一条反馈调用，忽略其他工具调用；回答后由模型重新规划。该响应跳过确定性的 `after_model` 策略，反馈工具本身跳过 `before_tool` 和 `after_tool` 策略。

自行装配图时，由调用方准备 `model`、`tools`、`subagents` 和 checkpointer：

```python
from pathlib import Path

from langgraph.checkpoint.memory import InMemorySaver

from dataagent import read_yaml
from dataagent.core.graph import create_deep_agent
from dataagent.extensions.hitl import HITLMiddleware

path = Path("/path/to/plugin/.plugin.yaml")
middleware = HITLMiddleware.from_config(read_yaml(path)["hitl"], root=path.parent, namespace="main")
graph = create_deep_agent(
    model=model,
    tools=tools,
    subagents=subagents,
    middleware=[middleware],
    checkpointer=InMemorySaver(),
)
```

显式装配需要调用方另行传入系统提示词。跨进程恢复时改用持久化 checkpointer，以同一线程和兼容策略恢复，见[一轮任务如何执行 · 人工反馈的执行与恢复](../../development/architecture/execution.md#hitl-recovery)。

<a name="hitl-resume-actions"></a>

### 六阶段恢复动作

| 阶段 | `continue` | `replan` | `reject` |
| --- | --- | --- | --- |
| `before_agent` | 携带反馈进入后续模型流程 | 携带反馈继续且不自循环 | 转入结束路径并给出原因 |
| `before_model` | 携带反馈进入后续模型流程 | 携带反馈继续且不自循环 | 转入结束路径并给出原因 |
| `after_model` | 保留当前计划 | 跳过计划中的工具并返回模型 | 跳过计划中的工具并转入结束路径 |
| `before_tool` | 所有匹配策略通过后执行 | 跳过本次调用并将反馈交给模型 | 拒绝本次调用并将原因交给模型 |
| `after_tool` | 保留实际结果 | 保留实际结果并将反馈交给模型 | 调用已执行，将拒绝原因交给模型 |
| `after_agent` | 正常结束 | 携带反馈重新进入模型循环 | 带着拒绝原因结束 |

拒绝单次工具调用后，会话仍可继续；持续限制应由触发器或执行检查保证。状态阶段进入结束路径后仍会经过原生 `after_agent`。跳过计划时为相应调用 ID 生成错误 `ToolMessage`。before-tool 保留原调用参数。`return_direct` 工具在 `continue` 时直接返回，在 `replan` 或 `reject` 时转回模型。默认触发器可能在重新规划后再次提问；只问一次需要自定义条件。

待回答交互保存策略 ID、版本、阶段、问题和参数，恢复时必须兼容。工具完成后从 after-tool 恢复会复用实际结果；处理器和中断中的工具仍可能重放，外部副作用必须幂等。

<a name="a2a-api"></a>

## A2A

客户端接口 `A2ACaller`、`A2AResult` 和 `A2ACallError` 从 `dataagent.extensions.a2a` 导入。协议行为见 [A2A 参考 · 调用其他 Agent](a2a.md#outbound)。服务端工厂从 `dataagent.server.a2a` 导入。导入 SDK 或 A2A 客户端不会加载服务端。

| 名称 | 给谁 | 作用 |
| --- | --- | --- |
| `A2ACaller(base_url, *, auth_token=None, timeout=None, context_id=None, http_client=None)` | 调用方 | 调用另一个 A2A 1.0 Agent。`await send(text, *, thread_id=None)` 返回 `A2AResult`。省略 `timeout` 时 HTTP 默认超时为 900 秒 |
| `A2AResult` | 调用方 | 结果：`text`、`context_id`、`task_id`、`state`，以及可选的 `request_id`、`root_run_id` |
| `A2ACallError` | 调用方 | 远端任务失败、取消或拒绝；本地 `error_code` 为 `TOOL_ERROR`，可选的 `remote_code`、`request_id`、`task_id`、`context_id`、`root_run_id` 用于远端诊断 |
| `create_a2a_server(runtime, *, host, port, auth_token=None, model=None, task_store=None, executor=None)` | 宿主 | 创建独立的 Starlette 应用。可替换模型、任务存储或执行器 |
| `run_a2a_server(runtime, *, host, port, auth_token=None)` | 宿主 | 用 uvicorn 运行上面的应用。命令行入口是 `dataagent serve-a2a` |

客户端从 Message 或 Task 响应中保留远端会话。不传 `thread_id` 时沿用调用实例的默认会话，可以用 `context_id` 初始化它。显式传入的 `http_client` 仍由调用方关闭。该接口发送文本并等待响应。结构化人工反馈通过[A2A 参考 · 原生 HITL 暂停与恢复](a2a.md#a2a-hitl)提交。远端没有 DataAgent 诊断 metadata 时，任务与会话 ID 仍取自协议结果。将远端注册为 Agent 工具的步骤见[用 A2A 连接 Agent 并管理任务 · 让 DataAgent 调用其他 Agent](../guides/integrate/a2a.md#outbound)。
