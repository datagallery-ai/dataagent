# Python API

Import `dataagent` after installation. Read `dataagent.__version__` for the package version. Model and graph modules load lazily. See the [SDK guide](../guides/integrate/sdk.md) for examples.

| Layer | Module | Audience and stability |
| --- | --- | --- |
| Public SDK | `dataagent` | Python callers and extension authors. Public contract |
| Host API | `dataagent.host` | Persistent services such as `dataagent serve`. Host-facing public contract |
| Low-level API | `dataagent.lowlevel` | Native LangGraph callers. May change with LangGraph |

Exports are defined by `__all__` in [dataagent](../../../dataagent/__init__.py), [host](../../../dataagent/host.py), and [lowlevel](../../../dataagent/lowlevel.py).

<a name="public-sdk"></a>

## Public SDK

| Name | Purpose |
| --- | --- |
| `LaunchOptions` | Frozen startup inputs |
| `prepare_runtime` | Validate settings and return `PreparedRuntime` without creating an agent |
| `PreparedRuntime` | Read-only settings, resolved paths, and extension locations |
| `create_agent` | Construct an `Agent` from a prepared runtime |
| `Agent` | Returned agent type, useful for annotations |
| `load_mcp_tools` | Load configured tools asynchronously. No configuration yields an empty list. See [MCP](../guides/integrate/extensions/mcp.md) |
| `AgentContext` | Tool context with models, semantic client, and plugin settings |
| [`SemanticServiceClient`](#semantic-client) | SemanticLayer HTTP client for metadata, semantic retrieval, and entity search |
| `collect_model_stream(model, messages, **kwargs)` | Stream and collect a complete model message, retaining tool calls, reasoning, and usage |
| `SubagentServices` | Compiled factory services `get_model`, `semantic_client`, `outputs_dir`, and `run_hooks` |
| `ConfigurationLoadError` | Missing, malformed, or invalid YAML. A `ValueError` |
| `DataAgentError` | Diagnostic base with `source`, `component`, `fact`, and `trace_id`. Includes configuration, loop, A2A, and semantic client errors. Subclasses retain their built-in error bases |
| `LoopDetectedError` | Terminated turn with `kind` identifying repeated text or tool loops |
| `safe_error` | Redacted `{"code", "message"}` with terminal escapes removed and a 1,500-character message limit. See [events](events.md) |
| `read_yaml` | Read strict YAML from a path |
| `HITLHandler`, `HITLContext`, `HITLState`, `InteractionRequest`, `TriggerDecision`, `ResumeDecision` | [Human interaction API](#hitl-api); see [human interaction and recovery](../guides/integrate/extensions/hitl.md) for implementation steps |
| `MCPConfig`, `MCPInfrastructureError` | SQL-over-MCP connection type and infrastructure error. See [MCP SQL](../guides/integrate/extensions/mcp.md#nl2sql-mcp) |
| `build_sql_service`, `check_engine_driver`, `check_read_only_sql`, `check_sql` | Data gateway services and validation |
| `recall_database`, `RecallOptions`, `RecallError` | Async SQLite exploration and its options and errors |

<a name="launch-options"></a>

### `LaunchOptions`

| Field | Default | Meaning |
| --- | --- | --- |
| `config` | `None` | Product YAML, default Home `config.yaml` |
| `env_file` | `None` | Overrides Home `.env` |
| `user_id` | `"default"` | Local user for `runtime/users/<user>/` |
| `cwd` | `Path.cwd()` | Base for relative paths |
| `init_home` | `False` | True creates missing templates |
| `session_id` | `None` | Verify an existing session belongs to this user. Invocations still select their session through `configurable.thread_id` |

YAML `dataagent.input_workspaces` provides defaults. Hosts can override at creation. See [host API](#host-api) and [environment precedence](cli-and-environment.md#environment-variables).

<a name="create-agent"></a>

### `create_agent`

```text
create_agent(runtime, *, model=None, checkpointer=None, session=None,
             input_workspaces=None, mcp_tools=None, extension_revision=None,
             semantic_client=None)
```

| Argument | Meaning |
| --- | --- |
| `checkpointer` | LangGraph checkpointer. Supply a persistent implementation for cross-process history |
| `mcp_tools` | Required when configured, from `await load_mcp_tools(runtime)` |
| `semantic_client` | Optional host-owned client. If omitted and configured, the agent creates and owns its client |
| `model` | Default model override, mainly for tests |

Creation checks entry, plugin declarations, MCP, hooks, and semantic client. Preflight reads declarations and instruction files. Plugin Python loads at graph build. Standard SDK use builds on first session use. An explicit host `session` is opened and built during creation. Unknown keywords cause `TypeError`. See [host arguments](#host-api).

<a name="agent"></a>

### `Agent`

| Member | Behavior |
| --- | --- |
| `invoke`, `ainvoke`, `stream`, `astream`, `astream_events` | LangGraph arguments plus `output_dir`. Select by `config["configurable"]["thread_id"]`, default `sdk` or the explicit session. Create on first use |
| `close`, `aclose` | Close agent-owned semantic clients |
| Context managers | `with` closes synchronously; `async with` awaits close |

Different threads can run concurrently. Overlapping calls on one thread fail. `stream()` validates the path during preparation. Sync and async iteration hold the session until completion, failure, or close. See [close streams early](../guides/integrate/sdk.md#close-stream). The first call binds `output_dir`; subsequent calls reuse it. See [sessions and outputs](../guides/sessions-and-outputs.md).

Each session caches its own graph and context. Models are shared within the agent. The graph cache targets 32 entries and evicts the least recently used idle graphs. Active graphs can temporarily push the count above 32. The checkpointer owns history and each graph records turn traces.

<a name="agent-context"></a>

### `AgentContext`

Access through `runtime.context`.

| Member | Meaning |
| --- | --- |
| `get_model(name=None)` | Configured model, default `dataagent.model`; unknown aliases raise `ValueError` |
| `semantic_client` | Configured client or `None` |
| `session.outputs` | Current session output directory |
| `home` | Resolved Home for shared resources |
| `get_plugin_config(plugin_id)` | Copy of effective plugin config. Disabled plugins raise `ValueError` |
| `get_plugin_state(plugin_id)` | Private in-memory dictionary for an enabled plugin within the session graph. Not checkpointed; plugin owns concurrency |

<a name="host-api"></a>

## Host API

For a long-lived service exposing an agent:

| Name | Purpose |
| --- | --- |
| `refresh_extensions(runtime)` | Reread plugin, Hook, and MCP declarations into a new prepared runtime, keeping the model, paths, and startup policy. Swap after successful compilation. In-flight requests retain their graphs |
| `extension_revision(runtime)` | SHA-256 source fingerprint, excluding business inputs and session state |
| `server_listen(options=None)` | Read YAML `server`, expand variables using normal runtime precedence, and return `(host, port)`. Default `127.0.0.1:8790` without a selected file. Raise on selected file load, expansion, or validation errors. Usable even if preparation fails |
| `error_code(error)` | Map an exception to a fixed code |
| `configure_logging(runtime=None)` | Configure `backend.log`, including early errors |
| `register_log_secrets(values)` | Add redactions after extension or credential refresh and retain old ones |
| `diagnostic_traceback(error, secrets=())` | Full sanitized stack for logs |
| `log_context` | Bind correlation fields via ContextVar and reset on exit |
| `OPAQUE_ID_PATTERN` | `[A-Za-z0-9][A-Za-z0-9_-]{0,127}` |
| `ERROR_CODES` | Valid [AG-UI error codes](events.md#errors) for safe errors and exception overrides |
| `ServerSettings` | Bind-address and port validation |
| `opaque_id(value, label)` | Validate and return an ID |
| `log_event(...)`, `safe_interrupt_fields(...)` | Structured logging and recursive feedback redaction |

Host use also includes:

- `create_agent(..., session=, input_workspaces=, extension_revision=)`. The default `session` must be its normal path under the current Home and user. With `input_workspaces=None`, new sessions use YAML defaults and existing ones retain bindings. An explicit tuple, including `()`, must match the existing path order. Names are ignored for that comparison. The revision updates the Skill cache.
- `runtime.paths.open_session(thread_id, *, create, output_dir=None, input_workspaces=None)` registers or resumes, returning `(SessionPaths, workspaces)`. A missing session with `create=False` yields `None`. See [directory rules](../guides/sessions-and-outputs.md).
- `agent.as_agui(name="dataagent", **kwargs)` creates an adapter whose `run(input)` selects by `input.thread_id`. Use a new adapter per request.
- `agent.graph_for(thread_id)` retrieves the native graph for an existing session, for example to call `aget_state(config)`. A missing session raises `ValueError`. `agent.graph` creates the default session on first access.

<a name="lowlevel-api"></a>

## Low-level API

`build_graph` opens one session and returns its native `CompiledStateGraph`. The caller passes context on invocation and owns the semantic client lifecycle. Use `create_agent` for thread routing and multiple cached graphs.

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

- Without a session or context, use session `sdk`.
- Configured MCP requires `mcp_tools`; configured semantics require the context's client.
- `dataagent.entry` selects only that compiled entry.
- Pass additional LangChain callbacks in `config["callbacks"]` or `graph.with_config(callbacks=[...])`.

<a name="semantic-client"></a>

## SemanticLayer client

Import `SemanticServiceClient` from `dataagent`. It is a standalone synchronous HTTP client, separate from the host and low-level graph APIs. For connection setup, certificates, and natural-language verification, see [SemanticLayer integration](../guides/integrate/extensions/semantic-service.md).

### Construction and ownership

| Usage | Creation and cleanup |
| --- | --- |
| REST Server | Creates one shared client from `semantic` for the process lifespan, injects it into each Agent's `AgentContext`, and owns cleanup |
| `create_agent(runtime)` | The SDK creates a client when `semantic` is configured and no `semantic_client` is supplied; `Agent.close()` / `aclose()` closes it |
| `create_agent(runtime, semantic_client=client)` | Borrows the caller's client; closing the Agent leaves it open. The caller owns cleanup |
| `runtime.context.semantic_client` in a tool | Borrows the host client, or is `None` when unconfigured. The tool does not create or close it |
| `SemanticServiceClient.from_settings(runtime.settings.semantic)` or direct construction | The caller owns `close()`, or uses a `with` block |

`from_settings` accepts resolved `SemanticSettings` and uses its URL, Basic authentication, timeout, TLS, and scenario settings. Direct `SemanticServiceClient(base_url, ...)` construction enables server certificate verification by default (`verify=True`); `from_settings` follows the configured `tls` policy.

Configuration `tls.verify_server` defaults to `false`. Without a client certificate or `ciphers`, verification stays disabled. When `true`, the default SSL context is used, or the CA from `ca_file` when supplied. Provide `client_cert` and `client_key` together. Nonempty `ciphers` is passed to `SSLContext.set_ciphers`. See [semantic configuration](configuration.md#semantic) for field constraints.

The client uses synchronous `httpx.Client`. Offload async tool calls with `asyncio.to_thread` to avoid blocking the event loop. The owning client's `close()` rejects new requests and waits for synchronous requests in flight before closing its pool. Diagnostics redact Basic credentials and their Base64 representation; logs should not print raw secrets.

### Methods and routes

Paths use the `/api/semantic/v1/` prefix. Retrieval-table endpoints inspect the semantic service's own metadata tables; business-table endpoints inspect tables and columns in connected business databases.

| Method | HTTP method and route suffix |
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
| `search_basic` | `POST search/basic`, with search criteria |
| `search_dsl` | `GET search/dsl` |
| `search_entities(type_name, *, limit=200, offset=0)` | `GET search/basic`, paginated enumeration by type |
| `get_entity_by_guid` | `GET entity/guid/{guid}` |
| `get_entity_by_unique_attribute` | `GET entity/uniqueAttribute/type/{type_name}` |
| `list_retrieval_tables` | `GET retrieval/tables`, the semantic retrieval-table list |
| `get_retrieval_table_schema` | `GET retrieval/tables/{table}/schema`, a retrieval-table schema |
| `hybrid_table_columns(tables)` | `POST hybrid/table-columns`, physical columns for business tables in bulk |

### Parameter conventions

Positional arguments go from broad to narrow, such as database, table, and keywords or query. Counts use keyword `limit`, sent as `topK` or `limit` according to the endpoint. `max_depth` and `sample_count` are also keyword-only.

Column identifiers use `db.table.column`. In `get_columns_sample_values(column_ids, *, sample_count=3)`, `sample_count` ranges from 0 to 100. `search_entities` requires `limit` from 1 to 200 and a nonnegative `offset`, and returns a list of entities.

`semantic_retrieve(query, *, db_name=None, evidence=None)` accepts natural-language input. Supplying the optional arguments adds `db_name` and `evidence` to the request body; omitting them retains the service's default retrieval workflow. POST criteria through `search_basic` and GET enumeration through `search_entities` are distinct operations.

### Scenario views

Configured `semantic_scenario`, or `scenario=` during direct construction, sets `X-Semantic-Scenario` on requests except health. `with_scenario(scenario)` returns a client view sharing the same connection pool with a different header value.

Closing a view does not close the pool. The original owning client still owns cleanup and waits for requests made through its views. Reuse the existing client without creating a connection for each scenario.

<a name="hitl-api"></a>

## Human interaction API

See [Human interaction and recovery](../guides/integrate/extensions/hitl.md) for the task flow and [HITL declarations](extension-schema.md#hitl-configuration) for manifest fields and defaults. This section defines handlers, context, middleware, and resume actions. Host request formats are specified in [AG-UI](events.md#hitl) and [A2A](a2a.md#a2a-hitl).

<a name="hitl-handler"></a>

### `HITLHandler`, context, and decisions

Import `HITLHandler`, `HITLContext`, `HITLState`, `TriggerDecision`, `InteractionRequest`, and `ResumeDecision` from `dataagent`. A handler must support parameterless construction. Instances are shared across calls; keep interaction state in graph state and checkpoints, and make methods idempotent for replay.

| Method | Returns | Default behavior |
| --- | --- | --- |
| `trigger_policy(context, *, params)` | `TriggerDecision` | Trigger on every matching phase or tool call |
| `interaction_builder(context, *, params)` | `InteractionRequest` | Use `params.question` and `params.options`, with a generic question as fallback |
| `resume_handler(context, *, params)` | `ResumeDecision` | Give the answer to the model with `replan`, without changing business state |

Override with `def` or `async def` while retaining keyword-only `params`. Generators are unsupported. Return the corresponding decision object, not an equivalent dictionary.

`HITLContext` is a frozen dataclass with these fields:

| Field | Meaning |
| --- | --- |
| `state` | Detached graph-state preview; direct mutations do not commit |
| `runtime` | Native runtime; borrow host services through `runtime.context` |
| `policy_id` | Full namespaced ID, such as `my-plugin/clarification` |
| `event` | Current phase, one of the six below |
| `tool_call` | Original tool call (`id`, `name`, `args`) during tool phases; otherwise `None` |
| `tool_result` | Native `ToolMessage` or `Command` at `after_tool`; the state preview includes the tool's business updates |
| `decision` | Trigger decision available while building the question and resuming |
| `interaction` | Saved question available while resuming |
| `answer` | User text available while resuming |

| Type | Fields and defaults |
| --- | --- |
| `TriggerDecision` | `triggered=True`, `reason=""`, `payload={}`; an untriggered decision does not build a question |
| `InteractionRequest` | Required nonblank `question`; `options=[]` |
| `ResumeDecision` | `action="replan"`, `message=None`, `state_update={}`; actions are `continue`, `replan`, and `reject` |

Answers must be nonblank text. Blank or structured values pause again with `validation_error`. Options do not enforce enum validation; `resume_handler` owns domain checks. `state_update` accepts serializable business updates and cannot write `messages`, `hitl_history`, `hitl_replans`, or `jump_to`.

A handler can declare a `state_schema`, typically extending `HITLState` with business fields. The middleware combines compatible fields and rejects conflicting annotations for the same name. To commit an update:

```python
return ResumeDecision(
    action="continue",
    state_update={"selected_key": context.answer},
)
```

Declare `selected_key` in the state schema first. Before-tool updates are visible through the tool's `ToolRuntime.state`. When the tool executes, changes commit in before-tool, tool, and after-tool order, applying each field's reducer. Explicit updates also commit on `replan` and `reject`.

<a name="hitl-middleware"></a>

### `HITLMiddleware` and explicit assembly

The middleware lives in `dataagent.extensions.hitl`. It saves pending interactions, interrupts, collects answers, and commits updates. Use async `ainvoke` or `astream`.

| Interface | Behavior |
| --- | --- |
| `HITLMiddleware(policies, *, model_feedback=False)` | Accepts a list of `HITLPolicy`. Full IDs must be unique. `model_feedback=True` adds the shared feedback tool |
| `HITLMiddleware.from_config(config, *, root, namespace="main", loader=None, settings=None)` | Accepts `HITLConfig` or a dictionary. `root` anchors handler paths and `namespace` prefixes IDs. When enabled, constructs handlers and adds feedback; disabled configuration returns empty middleware |
| `HITLPolicy(spec, handler, namespace="main")` | Binds a validated `HITLPolicySpec` and `HITLHandler`; the full ID is `<namespace>/<spec.id>` |

Standard plugin assembly combines policies into one middleware on the default root graph and loads `instructions`. Main configuration `hitl.enabled: false` skips all plugin HITL handlers, services and prompts. Plugin manifests declare capabilities; runtime parameters use `HITLSettings`, passed through `settings` for explicit assembly. Explicit `from_config` does not load or pass a prompt to the graph.

| Phase | Timing |
| --- | --- |
| `before_agent` | Once per invocation before the first model call |
| `before_model` | Before each model call |
| `after_model` | After the model responds, before planned tools |
| `before_tool` | Before an individual tool, including `task` |
| `after_tool` | After the tool returns, before the parent graph commits the result |
| `after_agent` | On the ending path; replanning can enter the model loop and reach review again |

`matcher` is supported only at tool phases. To target a subagent, use `matcher: task` and inspect `tool_call.args.subagent_type` in the trigger. There is no automatic answer or interaction timeout.

`request_human_feedback(question, reason="", options=None)` is the model-visible shared tool; the framework injects `ToolRuntime`. It returns the raw answer in a successful `ToolMessage`. Only the first feedback call in a model response executes; other tool calls in that response are ignored, then the model replans. That response bypasses deterministic `after_model` policies, and the feedback tool itself bypasses `before_tool` and `after_tool` policies.

For explicit assembly, the caller supplies `model`, `tools`, `subagents`, and the checkpointer:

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

Pass a system prompt separately when assembling explicitly. For recovery after a process restart, replace the in-memory saver with a persistent checkpointer and keep the same thread and compatible policies. See [execution and recovery](../development/architecture/execution.md#hitl-recovery).

<a name="hitl-resume-actions"></a>

### Resume actions across six phases

| Phase | `continue` | `replan` | `reject` |
| --- | --- | --- | --- |
| `before_agent` | Carry feedback into the model flow | Continue with feedback without looping | Follow the ending path with the reason |
| `before_model` | Carry feedback into the model flow | Continue with feedback without looping | Follow the ending path with the reason |
| `after_model` | Keep the plan | Skip planned tools and return to the model | Skip planned tools and follow the ending path |
| `before_tool` | Execute after all matching policies continue | Skip the call and give feedback to the model | Decline the call and give the reason to the model |
| `after_tool` | Keep the actual result | Keep the actual result and give feedback to the model | Report rejection after the call has executed |
| `after_agent` | Finish normally | Return to the model loop with feedback | Finish with the rejection reason |

Rejecting one tool call leaves the conversation usable. Enforce continuing restrictions in triggers or execution checks. Ending paths from state phases still pass native `after_agent`. Skipped plans receive error `ToolMessage`s for their call IDs. Before-tool arguments remain unchanged. A `return_direct` tool returns directly on `continue` and returns to the model on `replan` or `reject`. Default triggers can ask again after replanning; one-time questions require a custom condition.

Pending interactions retain policy IDs, versions, phases, questions, and parameters, which must remain compatible when resuming. Resuming after a completed tool reuses its result. Handlers and interrupted tools can still replay; make external effects idempotent.

<a name="a2a-api"></a>

## A2A

Client classes import from `dataagent.extensions.a2a`. Server factories import from `dataagent.server.a2a`. Importing the SDK or A2A client does not load the server.

| Name | Purpose |
| --- | --- |
| `A2ACaller(base_url, *, auth_token=None, timeout=180, context_id=None, http_client=None)` | Call an A2A 1.0 agent. `await send(text, *, thread_id=None)` returns `A2AResult` |
| `A2AResult` | `text`, `context_id`, `task_id`, `state`, plus optional `request_id` and `root_run_id` |
| `A2ACallError` | Remote failure, cancellation, or rejection. Local code `TOOL_ERROR`; optional remote and correlation fields `remote_code`, `request_id`, `task_id`, `context_id`, `root_run_id` |
| `create_a2a_server(runtime, *, host, port, auth_token=None, model=None, task_store=None, executor=None)` | Build a standalone Starlette app with replaceable model, TaskStore, or executor |
| `run_a2a_server(runtime, *, host, port, auth_token=None)` | Run it in uvicorn, as with `dataagent serve-a2a` |

The caller retains remote context from either a Message or Task response. Calls without `thread_id` share its default context, which can be initialized with `context_id`. A caller-supplied `http_client` stays open. The caller sends text and waits for the response. Use [direct JSON-RPC](a2a.md#a2a-hitl) for structured human feedback. If a peer omits DataAgent diagnostic metadata, task and context IDs still come from the protocol result. To register a remote as an agent tool, follow the [integration guide](../guides/integrate/a2a.md#outbound).
