<a name="hitlhandler-hitlmiddleware"></a>
<a name="hitlhandler-与-hitlmiddleware"></a>

# 实现人工交互与恢复

需要用户澄清需求、确认工具调用或复审结果时，用 HITL（Human-in-the-loop）暂停执行，收到回答后继续。本文完成一个最小流程：在执行前询问去重标识，再把回答交给模型处理任务。

先按 [用 Python SDK 调用 Agent](../sdk.md)准备可用模型。下面新增一个独立插件，在已选择的产品配置中启用它。示例使用默认根 Agent，保持 `dataagent.entry` 未设置；自定义编译型入口不自动获得这套根图中间件。

<a id="_1" name="_1"></a>
<a id="启用和交互提示词" name="启用和交互提示词"></a>
<a name="enable-and-supply-instructions"></a>

## 准备最小插件

在 DataAgent Home 下建立：

```text
<home>/plugins/clarification/
  .plugin.yaml
  hitl/
    clarification.py
```

在当前使用的 `config.yaml` 中合入下面的插件配置，保留原有 `models` 等字段：

```yaml
plugins:
  enabled:
  - clarification
```

插件目录名和清单的 `id` 要一致。需要从仓库外加载时可用 `plugins.paths` 指定插件自身目录，见[编写插件](plugins.md)。

<a id="_2" name="_2"></a>
<a id="三个方法及默认实现" name="三个方法及默认实现"></a>
<a name="handler-methods"></a>

## 定制澄清问题

将下面的类保存到 `hitl/clarification.py`，自定义需要向用户提的问题。其余方法沿用默认实现：匹配时提问，收到回答后交给模型继续推理。

```python
from dataagent import HITLHandler, InteractionRequest


class ClarificationHandler(HITLHandler):
    def interaction_builder(self, context, *, params):
        return InteractionRequest(
            question="活跃用户应该按哪个标识去重？",
            options=["user_id", "device_id"],
        )
```

默认处理器每次匹配都会提问。只在特定业务条件下询问时，覆盖 `trigger_policy`；需要保存业务状态时，通过 `resume_handler` 返回更新。方法签名、上下文字段和状态提交契约见 [Python API 参考 · HITLHandler、上下文与决策](../../../reference/python-api.md#hitl-handler)。

<a id="yaml" name="yaml"></a>
<a id="yaml-及显式装配" name="yaml-及显式装配"></a>
<a name="manifest-and-explicit-assembly"></a>

## 注册策略并启用

保存下面的完整清单为 `.plugin.yaml`：

```yaml
schema_version: 3
id: clarification
hitl:
  enabled: true
  policies:
  - id: choose_key
    version: '1'
    at: before_agent
    handler: hitl/clarification.py:ClarificationHandler
    params: {}
```

路径相对于插件根目录，处理器必须能无参构造。该策略的完整 ID 是 `clarification/choose_key`；在首次模型调用前触发，不依赖模型是否决定调用工具。改为工具前确认时，可选择 `before_tool` 并配置对应工具的 `matcher`，字段约束见[插件与扩展配置参考 · 人工交互配置](../../../reference/extension-schema.md#hitl-configuration)。

需要模型主动发现信息不足并提问时，可以在 `hitl.instructions` 指定非空提示词文件，引导它调用共享的 `request_human_feedback` 工具；也可只启用 HITL、设置 `policies: []` 使用模型主动提问。确定性策略与模型提问的区别、手动构图方式见[Python API 参考 · HITLMiddleware 与显式装配](../../../reference/python-api.md#hitl-middleware)。

<a id="_3" name="_3"></a>
<a id="回答与恢复" name="回答与恢复"></a>
<a name="answer-and-resume"></a>

## 发起、回答和恢复验证

终端客户端已按[在终端使用 DataAgent](../../tui.md)准备好后，从仓库根目录运行，将路径替换成已配置模型并启用本插件的产品文件：

```bash
npm run start:tui -- --config /absolute/path/to/config.yaml
```

1. 输入“请说明活跃用户统计会使用哪个去重标识”。
2. 首次模型调用前应出现“活跃用户应该按哪个标识去重？”及两个选项。
3. 输入 `user_id`，确认执行恢复，模型结合该回答继续处理任务，而不是重新开始一条无关对话。

这份策略每次执行前都会询问。需要一个会话只问一次时，由 `trigger_policy` 检查已持久化的业务状态。

嵌入式调用使用同一 Agent、checkpointer 和 `thread_id`，通过 interrupt ID 回答。下面接续[用 Python SDK 调用 Agent · 调用 Agent](../sdk.md#without-file-logging)，在异步调用中执行：

```python
from langgraph.types import Command

config = {"configurable": {"thread_id": "clarification-example"}}
result = await agent.ainvoke(
    {"messages": [("user", "请说明活跃用户统计会使用哪个去重标识。")]}, config
)
pending = result["__interrupt__"][0]
print(pending.value["message"])
result = await agent.ainvoke(Command(resume={pending.id: "user_id"}), config)
```

回答必须是非空文本；空白或结构化回答会再次暂停并返回 `validation_error`。`options` 是提示，不自动强制枚举校验；更严格的业务验证由处理器负责。并行中断应按各自的 interrupt ID 提交，不能只按展示顺序猜测。中间件使用异步 `ainvoke` 或 `astream`，当前没有自动回答或交互超时。

已有客户端不需要执行这段 SDK 脚本：TUI 在问题出现后输入回答，`/resume <threadId>` 可重新打开会话；协议客户端按 [AG-UI 事件与运行契约 · 等待用户回答](../../../reference/events.md#hitl)或 [A2A 参考 · 原生 HITL 暂停与恢复](../../../reference/a2a.md#a2a-hitl)提交答案和 interrupt ID。

<a name="resume-actions"></a>
<a name="恢复动作与状态更新"></a>

### 调整恢复后的行为

默认处理器返回 `replan`，在本例的 `before_agent` 阶段携带反馈进入模型，不会自行循环。自定义处理器也可返回 `continue` 或 `reject`；它们在不同阶段有不同后果，特别是 `after_tool` 无法撤销已经发生的执行。完整六阶段行为和状态合并规则见[Python API 参考 · 六阶段恢复动作](../../../reference/python-api.md#hitl-resume-actions)。

<a name="recovery"></a>
<a name="checkpoint-与恢复"></a>

## 持久化恢复须知

SDK 示例常用的 `InMemorySaver` 只在当前进程内保留状态。要在重启后回答原问题，需复用持久化 checkpointer、同一 `thread_id` 和兼容的插件配置，不能新建一个会话代替恢复。

存在待回答项时，保留策略 ID、阶段和版本。处理器可能重放，中断中的工具也可能重试；有外部副作用时应做到幂等。工具已完成、停在 `after_tool` 时，恢复会复用已完成的结果。持久化边界与重放机制见[一轮任务如何执行 · 人工反馈的执行与恢复](../../../../development/architecture/execution.md#hitl-recovery)。

<a id="ir" name="ir"></a>
<a id="guard" name="guard"></a>
<a id="ir-子代理示例与恢复范围" name="ir-子代理示例与恢复范围"></a>
<a id="结束前的两个-guard" name="结束前的两个-guard"></a>

<a name="scenario-examples"></a>

## 场景示例

内置 SQL 与 IR 任务如何选择交互时机、确认业务口径及结束前复审，见 [示例：为 de-agent 的 SQL 任务加入人工复核](de-agent-hitl.md)。这类策略属于场景插件，通用处理器 API 见[Python API 参考 · 人工交互 API](../../../reference/python-api.md#hitl-api)。
