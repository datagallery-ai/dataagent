<a name="_1"></a>

<a name="context-and-prompts"></a>

# Context and prompts

Conversation state is stored in LangGraph's message list. The following rules apply to the default Deep Agents graph. Compiled entries run their plugin's own graph.

<a name="摘要"></a>

<a name="工具结果和长消息"></a>

<a name="_2"></a>

<a name="压缩与文件卸载"></a>

<a name="compression-and-file-offloading"></a>

## Compression and file offloading

The default graph uses filesystem and summarization middleware to control model input size. Long tool results and long user text can be written to session output files first, leaving previews and read paths in messages. Historical tool arguments are trimmed by window, and older conversation content is summarized after the threshold is reached. Model requests use the summary and recent messages; private summarization events are saved with graph state.

See [context compression](context-compression.md) for trigger thresholds, retention rules, input budgets, overflow recovery, and file locations.

<a name="skill"></a>

<a name="skill-与提示"></a>

<a name="skills-and-prompts"></a>

## Skills and prompts

Skill middleware caches metadata and places names and descriptions in the system prompt. When the Agent needs complete instructions, it reads them through `read_file`; the tool result is saved with conversation messages or offloaded by size. See [extension lifecycle](extension-lifecycle.md#refresh-and-cache) for metadata update timing.

Host templates live in `dataagent/assembly/prompts/`. At graph construction, `filesystem.md` first renders this session's filesystem instructions, listing read-only input directories and writable `outputs/`. The main Agent's `agent.md` receives those instructions and enabled plugin instructions. A standard subagent's `subagent.md` receives the same filesystem instructions and its own role instructions. [Graph assembly](../../../../dataagent/assembly/graph.py) · [File permissions](security-boundaries.md)

A plugin's `system_prompt_file` resolves against its root directory. For example, the `common` manifest uses `prompts/agent.md`. [Example manifest](../../../../examples/plugins/common/.plugin.yaml) · [Plugin prompt](../../../../examples/plugins/common/prompts/agent.md)

<a name="_3"></a>

<a name="调用参数"></a>

<a name="invocation-context"></a>

## Invocation context

`AgentContext`, semantic clients, and API keys are passed through invocation parameters and held in Pydantic private attributes. These objects are not saved as messages or checkpoint fields.
