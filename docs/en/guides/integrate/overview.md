<a id="python-sdk-and-extensions"></a>

<a name="choose-an-integration-path"></a>

<a name="integration-guide"></a>

# Application integration

Connect DataAgent to an existing application: call it in the same Python process, or use HTTP / AG-UI or A2A with an independent service. Choose the calling interface first, then consult its request, session, and result contracts.

<a name="service-connections"></a>

<a name="configuration"></a>

## Prepare the Agent being called

Complete [basic configuration](../configuration.md) and verify the model. Load existing resources through [Use Skills](../skills.md) and [Use plugins](../plugins.md); prepare [optional services](../configuration.md#optional-services) only when the task needs external tools or semantic metadata. For network calls, start the appropriate Server and check that `/ready` returns 200.

<a name="application-integration"></a>

<a name="choose-an-interface"></a>

## Choose the calling interface

| Application task | Interface | Guide |
| --- | --- | --- |
| Run in your Python process and select input/output directories | `prepare_runtime`, `create_agent`; caller-managed persistence and resources | [Python SDK](sdk.md) |
| Send conversations from another process and consume text, tool, and human-interaction events | HTTP `POST /api/v1/runs` and AG-UI SSE | [HTTP / AG-UI integration](../../reference/agent-runtime.md) |
| Let other Agents discover and call DataAgent, submit/query/cancel tasks | Agent Card and A2A JSON-RPC | [A2A integration](a2a.md) |

SDK use does not require a separate Server. Network callers use configuration and sessions owned by the service; client settings are not an API for changing an already running Server's configuration.

<a name="conversation-and-results"></a>

## Continue conversations and read results

SDK conversations reuse a `thread_id` and checkpointer. HTTP reads server-owned sessions by thread, while A2A follows remote context and Task contracts. Each guide owns its parameters. See [sessions and outputs](../sessions-and-outputs.md) for file locations and bindings, and [logs](../logs.md) and [traces](../trace-evaluation.md) for execution evidence.

<a name="api-and-configuration-reference"></a>

<a name="reference"></a>

## Look up interface contracts

| Information | Reference |
| --- | --- |
| HTTP routes, sessions, outputs, and errors | [REST API](../../reference/rest-api.md) |
| AG-UI request fields, events, and human-interaction answers | [AG-UI protocol](../../reference/events.md) |
| A2A messages, tasks, authentication, and resumption | [A2A protocol](../../reference/a2a.md) |
| SDK arguments, resource ownership, and concurrency | [Python API](../../reference/python-api.md) |
| Configuration selection, commands, and environment variables | [Configuration fields](../../reference/configuration.md), [CLI and environment](../../reference/cli-and-environment.md) |

<a name="extension-development"></a>

## Develop new capabilities

To write Skills, plugins, tools, hooks, or subagents, start with [extension development in the developer docs](extensions/overview.md). Runtime implementation changes start in the [developer docs](../../development/index.md). This page selects application interfaces; author guides and the [extension reference](../../reference/extension-schema.md) own extension declarations.
