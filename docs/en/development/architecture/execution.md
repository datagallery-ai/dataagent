<a name="_1"></a>

<a name="execution"></a>

# Execution

A REST query starts at HTTP ingress and continues until model and tool execution ends.

```mermaid
sequenceDiagram
  participant C as Client
  participant R as REST
  participant S as SessionAgents
  participant A as Agent graph
  participant M as Model
  participant T as Tools
  C->>R: POST /api/v1/runs
  R->>S: Get or create handle by thread
  S->>A: Compiled graph
  R->>C: RUN_STARTED
  A->>M: Model loop
  M-->>A: Tool calls or text
  A->>T: Files, shell, plugins, or MCP
  T-->>A: Tool results
  A-->>R: Graph ends
  R->>C: MESSAGES_SNAPSHOT
  R->>C: RUN_FINISHED
```

<a name="_2"></a>

<a name="会话句柄"></a>

<a name="session-handles"></a>

## Session handles

`SessionAgents` caches at most 32 Agents by `(threadId, input binding)`. Only preparation is locked at any one time. Active streams retain their own graph references.

Extension changes are checked before a new turn. Failed candidate assembly returns HTTP 500 while preserving the previous cache. See [extension lifecycle](extension-lifecycle.md#refresh-and-cache) for refresh and publication stages.

The semantic client is created once in the REST process lifespan, shared with all handles, and closed on process exit.

Checkpoints use `AsyncSqliteSaver` at `<stateDir>/checkpoints.sqlite`. A file lock allows only one backend for a given `stateDir`.

In an embedded SDK host, one `Agent` can reuse model and semantic-service clients while assembling separate session graphs and file backends by `thread_id`. The first invocation determines that session's output directory; resumption retains the binding so files referenced by historical messages remain readable. See [SDK task outputs](../../guides/integrate/sdk.md#task-outputs).

<a name="_3"></a>

<a name="图里有什么"></a>

<a name="graph-contents"></a>

## Graph contents

Without `dataagent.entry`, `build_graph` calls `create_deep_agent`. Product middleware is added in this order:

1. Root Agent `TodoListMiddleware`; absent from subagents.
2. Model-call limit, raising an error when exceeded.
3. Tool-call limit, raising an error when exceeded.
4. Tool-loop detection when enabled.
5. Compiled Hooks.
6. `ToolErrorMiddleware`: only `ToolException` becomes correctable text.
7. Revision-aware Skill middleware when a revision is available.

Core additionally assembles filesystem, subagent, summarization, and tool-call patching middleware, plus other layers required by the profile. Product configuration, plugins, and subagents extend the lifecycle through Hooks.

The default model client is `ChatOpenAI`, using `timeout_seconds` and `max_retries` for timeout and retries. Standard subagents inherit the parent model by default and support model-alias and temperature overrides. Compiled subagents obtain models through factory services. See [subagents](../../guides/integrate/extensions/subagents.md) for declarations.

Session filesystems use real paths, and shell timeout follows `timeout_seconds`. See [security boundaries](security-boundaries.md#files-and-processes) for file access and process permissions, and [context and prompts](context-management.md) for offloading long messages and tool results.

<a name="_4"></a>

<a name="入口图"></a>

<a name="entry-graph"></a>

## Entry graph

When `dataagent.entry` is set, the graph is not a Deep Agents root. It is a `MessagesState` graph with this shape:

```text
START → <entry> → END
```

Its sole node is the Runnable returned by the compiled subagent factory. The plugin's own `StateGraph` remains inside that Runnable; the host does not call the plugin's graph builder. The `compile` name and node name both use the entry name. `with_config` applies the same `recursion_limit` as core, 9999, and a `LocalLangChainTracer` attached to the session directory. The root trace uses the entry name.

The entry node does not set `emit-messages` or `emit-tool-calls`. Its factory receives the original model cached in `AgentContext`, without changing `disable_streaming`. Text tokens, tool calls, and reasoning reach the frontend as model chunks. The node's returned reply remains in the final `MESSAGES_SNAPSHOT`. `STEP_STARTED` and `STEP_FINISHED` are still emitted.

The session `outputs/` directory still reaches the factory, and result files belong to that session. `dataagent.hooks`, call limits, and `input_workspaces` remain in configuration but are not installed into this graph and do not cause an error merely by being present. See [entry mode](../../guides/integrate/extensions/subagents.md#entry-mode). An invalid entry does not fail `/healthz`; its `entry` field still reports the configured value. Names are checked before plugin factories. The first `/api/v1/runs` request returns HTTP 409 for an invalid entry.

<a name="_5"></a>

<a name="一轮的边界"></a>

<a name="turn-boundaries"></a>

## Turn boundaries

REST wraps the entire upstream iteration, including retry waits and tools, in `asyncio.timeout(timeout_seconds)`. Inbound A2A applies its deadline only to Agent `ainvoke`, excluding queuing, session preparation, and checkpoint saving; see [A2A](../../reference/a2a.md#request-diagnostics). SDK `ainvoke` has no host-wide deadline; callers impose one themselves.

The graph's own limit overrides AG-UI's default `recursion_limit=25`; only the graph-configured value is forwarded.

If a graph stops with unfinished nodes, the service returns `RUN_ERROR`. On failure or cancellation, cleanup records the checkpoint containing messages saved by this turn in the session index. The next turn prefers that indexed position, falling back to the latest thread state if none exists. Recovery is not task re-execution or idempotent replay.

<a name="hitl-recovery"></a>

## Human feedback execution and recovery

[Human feedback integration](../../guides/integrate/extensions/hitl.md#answer-and-resume) describes stages, answers, and resume actions. In the standard root graph, the [plugin compiler](../../../../dataagent/extensions/compiler.py) gathers enabled policies, then [HITLMiddleware](../../../../dataagent/extensions/hitl.py) implements interruption and recovery.

- Durable prepare tasks handle matching policies in declaration order at each stage, saving questions, parameters, original tool calls, and policy versions in checkpoints. SQLite recovery reuses prepared results. Policies at the same stage run sequentially; later resume methods can observe earlier explicit state updates. Recovery fails if a pending policy disappears or its stage or version changes.
- Tools cache completed results through durable execute tasks, so resuming from `after_tool` reuses the result. A process exit during tool execution can still cause a retry; external side effects must be idempotent. Middleware preserves reducer increments in before-tool, tool, and after-tool order, submitting one tool message corresponding to the original call. HITL-managed tools support ordinary tool results and `Command(update=dict)` for the current graph.
- Private `hitl_history` merges by interaction ID. A host retaining the checkpoint can inspect it through `graph.aget_state(config)`. `source="external"` means the answer arrived through a resume entry point.

Regression tests cover [SQLite reconstruction and parallel interruptions](../../../../tests/test_hitl.py), [resume actions at different stages](../../../../tests/test_hitl_stages.py), [reducer update order](../../../../tests/test_hitl_reducers.py), and [HTTP](../../../../tests/test_api_hitl.py) / [A2A](../../../../tests/test_a2a_hitl.py) recovery.

<a name="loop-detection"></a>

## Repetition and loop detection

Detection uses local rules only, adds no model calls, and does not change model streaming settings. It lives in `dataagent/extensions/loop_detection.py` beside `extensions/tracing.py` and depends only on public LangChain APIs. The two detectors are installed in different places:

- **Tool loops** are checked by `LoopDetectionMiddleware`. `build_native_middleware()` in `assembly/graph.py` installs it for the main Agent and standard subagents after call limits and before plugin Hooks. Middleware has exact turn boundaries, and model spans have already ended when a loop is detected, avoiding unclosed trace records.
- **Text repetition** is checked by `LoopDetectionCallback`, installed with `with_config(callbacks=...)` during graph assembly. LangChain propagates it into internal model and subagent calls. Only streaming callbacks can stop degraded decoding before the full reply has been consumed, so this detection remains callback-based.

Rules:

- **Streaming text:** inspect 50-character fragments within the latest 5,000 characters. Stop when a fragment appears densely ten times and intervening content also repeats. Text and provider-exposed reasoning are counted separately; tool-argument JSON is excluded. Fenced code and naturally repetitive Markdown structural lines, including tables, lists, headings, quotations, and separators, are skipped to avoid false positives. Only confirmed block markers qualify; bold, emphasis, and inline-code prefixes do not exempt prose. Fences follow CommonMark line-start, matching-character, and length rules. Backtick fence info strings cannot contain backticks, and closing lines permit only spaces or tabs after the fence. LF, CRLF, and CR endings are supported, including endings split across chunks. Non-streaming replies check all content blocks per channel; channels already checked while streaming are not checked twice. Non-streaming models can only be checked after replying.
- **Tool loops:** one assistant reply counts as one step, with the latest 25 steps of this turn considered. Stop when a sequence of 1–5 steps repeats five consecutive times with identical tool names, normalized arguments, results, and statuses. Parallel calls belong to one step and do not inflate counts. Results match their owning reply; reused call IDs and parallel outputs cannot mix. Changed results allow execution to continue. Polling tools can be listed in `ignored_tools`.
- **Tool-loop retry:** the first detection in a turn does not terminate it. Middleware appends a user message whose `name` is `loop_detection`, telling the model that identical calls have repeated five times and asking it to try a different approach or answer from existing information. Execution continues. Earlier steps stop counting; only another full loop after the message terminates the turn, allowing at most one retry per turn. The message remains in conversation history. Retry model calls count toward `model_calls_per_agent` and `server.run_timeout_seconds`.

`before_agent` records the turn start for each invocation. Messages inserted mid-turn by other middleware, such as summaries, scoring reconsideration, or media references, do not reset detection; a new user request does. Text repetition or a second tool loop raises `dataagent.LoopDetectedError` through the SDK and emits REST `RUN_ERROR` with code `LOOP_DETECTED`. It does not automatically replay tasks or completed tools. Inspect completed steps before sending a new request. Exceptions contain no original text or arguments. Changing detector configuration requires restarting or recreating the SDK instance.

Model calls initiated by middleware itself, such as context summarization or Rubric grading, are not Agent output and do not participate in text detection.

These heuristic protections have explicit coverage boundaries:

- With `dataagent.entry`, a compiled entry owns its graph and bypasses `build_native_middleware`. It therefore has **text repetition detection only**, with no tool-loop detection or retry. The entry owns its internal limits, and Server execution still uses `server.run_timeout_seconds`. Even when its implementation catches an exception and returns an ordinary reply, as NL2SQL can, `build_entry_graph()` rethrows any `LoopDetectedError` recorded by that invocation after the entry returns.
- Compiled subagents delegated through `task` also have only text repetition detection. They use the same exception-propagation guard: converting a loop exception to an ordinary internal reply does not prevent the host from raising `LoopDetectedError`, ending the turn without another parent-model call.
- Without a plugin-declared `general-purpose`, the core-generated general subagent does not inherit custom middleware. It therefore has **no tool-loop detection**, only text repetition detection. Declare `general-purpose` explicitly in a plugin when needed.
- Text repetition is not retried. JSON-retry entry points in NL2SQL nodes and UDN scenario packs propagate `LoopDetectedError` rather than treating it as a format error. Detection in validator or selector stops the remaining workflow and produces no final CSV. HTTP interfaces always stream, so repeated text has already reached the frontend; AG-UI has no event invalidating emitted text. Model SDK retries for transient errors such as 429, 5xx, timeout, and disconnection follow `models.<id>.max_retries`, without extra middleware retry.
- Exempting Markdown structural lines allows repetition consisting entirely of identical table rows or list items to escape text detection. This deliberate tradeoff avoids rejecting normal tables. Tool-loop detection, `model_calls_per_agent`, and `tool_calls_per_agent` provide additional limits.
- After summarization rewrites history, the recorded turn start can exceed its new length. Detection then covers less content and can miss a loop, but does not count a previous turn as part of the current one.
- Plugin model calls that suppress callbacks are outside coverage, as is private reasoning unavailable to the runtime. Closing the client stream does not guarantee the provider immediately stops computing; token, call-count, and timeout limits remain necessary.

`enabled: false` disables both detectors for tasks intentionally producing extensive repeated text or repeated tool calls.

The algorithm references [Gemini CLI LoopDetectionService](https://github.com/google-gemini/gemini-cli/blob/main/packages/core/src/services/loopDetectionService.ts) and is independently implemented using DataAgent's native middleware, callback, and error-handling model.

See [configuration fields](../../reference/configuration.md#dataagent) for settings and examples.
