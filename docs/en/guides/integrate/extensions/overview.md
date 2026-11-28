<a name="choose-an-extension"></a>

<a name="extension-development-guide"></a>

# Choose an extension development mechanism

This page is for developers adding or changing Agent capabilities. Decide whether the deliverable is instructions, a Python function, execution policy, or an independent workflow, then choose the smallest mechanism. To use existing resources instead, read [Use Skills](../../skills.md), [Use plugins](../../plugins.md), or [optional service configuration](../../configuration.md#optional-services).

<a name="choose-a-mechanism"></a>

## Choose by development task

| Capability to develop | Start here | Main deliverable |
| --- | --- | --- |
| Instructions read by the model on demand | [Write a Skill](skills.md) | `SKILL.md` and related resources |
| A Python function the model can call | [Tools](tools.md) | Python implementation and manifest `tools` declaration |
| Checks, state updates, or rejection around model/tool calls | [Hooks](hooks.md) | Python handlers and event declarations |
| A group of prompts, tools, Skills, and hooks enabled together | [Write a plugin](plugins.md) | `.plugin.yaml` and a resource directory |
| A focused task with its own prompt/tool scope, or an existing graph | [Subagents](subagents.md) | Standard YAML, or a compiled factory and declaration |
| Pause execution, ask a human, and resume using the answer | [Human interaction and recovery](hitl.md) | HITL handlers, policies, and instructions |

See the [plugin and extension configuration reference](../../../reference/extension-schema.md) for fields and defaults, and [Python API](../../../reference/python-api.md) for types and interfaces. Applications calling an existing Agent use [application integration](../index.md); runtime implementation changes start in the [developer docs](../../../development/index.md).

<a name="combine-extensions"></a>

## Combine mechanisms and respect boundaries

- Standalone Skills need no plugin. Home Skills compile alongside enabled-plugin Skills.
- Register tools, subagents, and plugin hooks in `.plugin.yaml`; copying source files alone does not register them.
- Root Agent hooks apply to the root. Subagents declare their own hooks.
- `plugins.enabled: []` disables plugins, while standalone Skills and product-level hooks can remain active.
- Naming a tool supplies neither its implementation nor access rights. Existing MCP services provide tools through connection configuration without being rewritten as Python plugin functions.

[de-agent human feedback](de-agent-hitl.md) is a built-in example of the common HITL handlers and recovery contracts.

<a name="examples"></a>

## Development examples

| Example | Location |
| --- | --- |
| Combined tools, Skills, subagent, and hooks | [common](../../../../../examples/plugins/common/README.md) |
| Another configured model called from a tool | [llm-utils](../../../../../examples/plugins/llm-utils/README.md) |
| Python hooks in product configuration | [check_input.py](../../../../../examples/hooks/check_input.py), [check_tool.py](../../../../../examples/hooks/check_tool.py) |

Use these examples to connect declarations with implementations. Follow [Use plugins](../../plugins.md) for installation and enabling, and [extension lifecycle](../../../development/architecture/extension-lifecycle.md) for development-time verification.

<a name="connect-existing-services"></a>

<a name="existing-capabilities"></a>

## Use existing capabilities

[MCP integration](mcp.md) covers connection settings, discovery, and invocation. [SemanticLayer integration](semantic-service.md) covers endpoints, authentication, and interactive checks for an existing semantic service. These user settings do not require a new tool or MCP service. See [scenario examples](../../scenarios.md) for runnable business tasks.
