<a name="_1"></a>

# 上下文与提示

对话状态保存在 LangGraph 的消息列表里。以下是默认 Deep Agents 图的上下文规则。编译型入口运行插件自己的图。

<a id="摘要"></a>
<a id="工具结果和长消息"></a>

## 压缩与文件卸载

默认图通过文件系统和摘要中间件控制模型输入的大小。长工具结果和长用户文本可以先写入会话产物文件，消息中保留预览及读取路径。历史工具参数按窗口裁剪，较早的对话在达到阈值时概括为摘要。模型请求使用摘要与近期消息，私有摘要事件随图状态保存。

触发阈值、保留规则、输入预算、溢出恢复和文件位置集中见[上下文压缩机制](context-compression.md)。

## Skill 与提示

Skill 中间件缓存元数据，把名称和描述写进系统提示。Agent 需要完整说明时通过 `read_file` 读取，工具结果随对话消息保存或按大小卸载。元数据更新的时机见[扩展生命周期 · 缓存与一致性](extension-lifecycle.md#refresh-and-cache)。

宿主模板位于 `dataagent/assembly/prompts/`。建图时，`filesystem.md` 先生成本次会话的文件系统说明，列出只读输入目录和可写的 `outputs/`。主 Agent 的 `agent.md` 接收这份说明和已启用插件的指令。标准子 Agent 的 `subagent.md` 接收同一份文件系统说明和该子 Agent 自己的角色指令。[建图实现](../../../dataagent/assembly/graph.py) · [安全边界实现](security-boundaries.md)

插件的 `system_prompt_file` 相对插件根目录解析。例如，`common` 插件的清单使用 `prompts/agent.md`。[示例清单](../../../examples/plugins/common/.plugin.yaml) · [插件提示词](../../../examples/plugins/common/prompts/agent.md)

## 调用参数

`AgentContext`、语义客户端和 API 密钥通过调用参数传递，并放在 Pydantic 私有属性中。这些对象不作为消息或 Checkpoint 字段保存。
