# Capabilities

Only a configured model is required for the first conversation. Choose capabilities for your business task below, then follow the relevant setup or case. Installing or writing every extension is not a prerequisite.

<a name="business-capabilities"></a>

## Business capabilities and prerequisites

| Task | Capability and prerequisites | Configuration and verification |
| --- | --- | --- |
| Read local files and produce outputs | Default root Agent, readable inputs, and a session output directory | [Data inputs](../guides/inputs.md), [sessions and outputs](../guides/sessions-and-outputs.md) |
| Use repeatable instructions | An installed Skill and any tools its instructions require | [Install and use Skills](../guides/skills.md) |
| Query a database in natural language and obtain CSV | `nl2sql`, a model, and a reachable database; provide schema directly or through a semantic service | [Dedicated queries](../guides/sqlite-tutorial.md), [parent/subagent analysis](../guides/nl2sql-parent.md) |
| Query SQLite through a tool loop | `nl2sql-react`, a tool-capable root model, and SQLite configuration | [Built-in plugin parameters](../reference/builtin-plugins.md) |
| Generate new-table or add-column SQL | `de-agent`, semantic metadata, and business rules; prepare validation services when enabled | [de-agent case](../guides/de-agent-tutorial.md) |
| Use semantic-layer data question answering | `data-qa` and its semantic/ontology configuration | [Built-in plugin parameters](../reference/builtin-plugins.md) |
| Invoke existing remote tools | A reachable MCP service and its credentials | [MCP integration](../guides/integrate/extensions/mcp.md) |

See [built-in plugins and parameters](../reference/builtin-plugins.md) for business settings and connection engines. A SQL dialect name does not establish support for the corresponding connection driver.

<a name="client-capabilities"></a>

## Client operations

Web and TUI share the Server's conversations, configuration, and outputs. The table shows what each client can do and where an integration can find the corresponding contract.

| Capability | Web | TUI | Server |
| --- | --- | --- | --- |
| Conversation | Ask from `/data-tasks` | Type in the terminal | `POST /api/v1/runs` |
| Sessions and human feedback | Reopen a session or answer a pending prompt in the workbench | Use `/resume` to reopen a session and answer pending feedback in chat | [Session details](../reference/rest-api.md#session-detail) and [AG-UI human feedback](../reference/events.md#hitl) |
| Outputs | View the current session's outputs | `/outputs` | [List and preview files](../reference/rest-api.md#outputs) |
| Cancel a turn | Stop the active turn | `/stop` calls the cancel endpoint and then closes the local stream | `POST /api/v1/runs/{runId}/cancel` |
| Model and data inputs | Use the Server's configuration and the session's bound input directories | Same as Web | [Configuration](../guides/configuration.md) and [Data inputs](../guides/inputs.md) |
| Skills, plugins, and MCP | Use the Server's loaded capabilities | Same as Web | [Skills](../guides/skills.md), [plugins](../guides/plugins.md), and [MCP integration](../guides/integrate/extensions/mcp.md) |
| Health and readiness | Check the Server address directly | The source launcher probes the configured Server | `GET /healthz`, `GET /ready` |
| Identity | Displays the Server's local user | Uses the same local user when attached | `GET /api/v1/me` returns the Server's local user, selected by `--user` |

For the machine-readable fields and values, see [health, identity, and capabilities](../reference/rest-api.md#health-and-identity).

The Server has no REST endpoints for datasource registration, knowledge bases, workspace configuration, model profile creation or testing, session renaming, deletion or branching, or a trace DAG. Database questions require an enabled plugin configured for the data source. See [Data inputs](../guides/inputs.md#supported-inputs).
