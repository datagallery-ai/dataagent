<a name="_1"></a>

<a name="security-boundary-implementation"></a>

# Security boundary implementation

See [security](../../concepts/security.md) for the deployer's network, identity, and file-permission contracts. This page records where the control plane and runtime enforce those boundaries.

<a name="request-and-session"></a>

## Requests and sessions

When the engine is ready, [product routes](../../../../dataagent/server/product.py) expose Home, enabled plugins, model name, `dataagent.entry`, and user ID through `/healthz`. See [REST API](../../reference/rest-api.md#health-and-identity) for request and response fields.

`--user` and `LaunchOptions.user_id` select the host-local session scope. IDs follow `OPAQUE_ID_PATTERN`: an ASCII letter or digit first, with 1–128 characters overall. The session index and directory bindings both validate ownership. A2A Bearer checks apply only to the JSON-RPC path. [Session-isolation tests](../../../../tests/test_session_isolation.py) · [A2A authentication tests](../../../../tests/test_a2a_server.py)

<a name="credentials-and-diagnostics"></a>

## Credentials and diagnostics

Model keys and semantic-service passwords use `SecretStr`. `AgentContext` holds model and semantic clients through private attributes. See [observability](observability.md) for credential-field matching, replacement of known secrets, and the data boundaries of logs and traces.

<a name="files-and-processes"></a>

## Files and processes

[Filesystem assembly](../../../../dataagent/extensions/filesystem_backend.py) uses `LocalShellBackend(virtual_mode=False, inherit_env=True)`. The shell runs in the session output directory and inherits the backend process environment. File tools and shell rely on host OS permissions; read-only input intent is expressed in the system prompt. [File-access boundary tests](../../../../tests/test_agent.py)

[Output routes](../../../../dataagent/server/outputs.py) list regular files only, skipping symbolic links and `artifacts/large_tool_results` / `artifacts/conversation_history`. Preview requests also validate paths, rejecting absolute paths, `..`, NUL, and paths traversing symbolic links. These checks apply to HTTP output reads. [Output API tests](../../../../tests/test_outputs.py)

See [path resolution and session bindings](home-layout.md) and [state and storage](state-and-storage.md) for Home permissions, overlapping-output checks, and session binding.

<a name="extension-execution"></a>

## Extension execution

Plugin and Hook Python code runs in the host process. The host launches MCP stdio services as subprocesses according to `.mcp.yaml`. [MCP configuration reference](../../reference/mcp-configuration.md)

Tool Hooks can replace requests, short-circuit calls, or replace tool results. See [Hook function signatures](../../guides/integrate/extensions/hooks.md#hook-signatures) for correlation-ID rules. Once a synchronous Hook or synchronous tool starts, cancelling its HTTP request cannot forcibly stop it inside the thread.
