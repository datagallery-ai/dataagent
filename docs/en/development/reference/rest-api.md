<a name="http-接口"></a>

<a name="http"></a>

# HTTP implementation and testing

The current control-plane HTTP contract is documented in the [REST API reference](../../reference/rest-api.md).

| Topic | Reference |
| --- | --- |
| <a id="get-healthz"></a><a id="get-ready"></a><a id="apiv1"></a>Health, identity, and capabilities | [Health and identity](../../reference/rest-api.md#health-and-identity) |
| <a id="get-apiv1sessions"></a><a id="get-apiv1sessionsthreadid"></a>Session queries | [List sessions](../../reference/rest-api.md#list-sessions), [session detail](../../reference/rest-api.md#session-detail) |
| <a id="post-apiv1runsrunidcancel"></a>Run cancellation | [Cancel a run](../../reference/rest-api.md#cancel-run) |
| <a id="post-apiv1runs"></a>Conversation requests, human feedback, and events | [AG-UI reference](../../reference/events.md) |
| <a id="get-apiv1sessionsthreadidoutputs"></a><a id="get-apiv1sessionsthreadidoutputspreview"></a>Output listings and previews | [List outputs](../../reference/rest-api.md#list-outputs), [preview text](../../reference/rest-api.md#preview-output) |
| <a name="http-errors"></a>Error handling | [HTTP errors](../../reference/rest-api.md#http-errors) |
| <a id="a2a"></a>A2A discovery and tasks | [A2A reference](../../reference/a2a.md) |

<a name="_1"></a>

<a name="实现和验证入口"></a>

<a name="implementation-and-tests"></a>

## Implementation and verification entry points

- Health, identity, capabilities, and cancellation routes live in [product.py](../../../../dataagent/server/product.py). JSON envelopes and error conversion live in [envelopes.py](../../../../dataagent/server/envelopes.py).
- Sessions, REST execution, and event streams live in [app.py](../../../../dataagent/server/app.py). Output listings and previews live in [outputs.py](../../../../dataagent/server/outputs.py).
- Interface checks cover [product routes](../../../../tests/test_product_api.py), [sessions and runs](../../../../tests/test_api.py), [human feedback](../../../../tests/test_api_hitl.py), and [outputs](../../../../tests/test_outputs.py).

<a name="client-progress"></a>

## Client progress adaptation

TUI recognizes subagent lifecycle events at its parsing boundary. Before CopilotKit validation, Web wraps `SUBAGENT_*` events as `CUSTOM` events named `subagent` and scopes step names by the sub-run ID. The UI continues to display the original `stepName`. See [AG-UI stream scope](../../reference/events.md#stream-scope) for fields and parent-tool correlation.

Web and TUI measure active elapsed time on the client. Web's waiting hint only indicates a period without new progress. Progress records live in the current UI and are not replayed from a Checkpoint. Saved parent-tool results can be read after recovery. For user operations, see [TUI](../../guides/tui.md) and the [Web workbench](../../guides/web.md).
