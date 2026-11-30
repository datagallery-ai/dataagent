<a name="_1"></a>

<a name="extension-development-guide"></a>

# 选择扩展开发方式

本页面向新增或修改 Agent 能力的开发者。先确定交付的是说明、Python 函数、执行策略还是独立工作流，再选最小机制。使用已有 Skill、插件或服务连接时，直接阅读[Skill 安装与使用](../../skills.md)、[插件安装、启用与配置](../../plugins.md)和[配置模型并验证首次调用 · 按需添加已有能力](../../configuration.md#optional-services)。

<a name="choose-a-mechanism"></a>

## 按开发任务选择机制

| 要开发的能力 | 从这里开始 | 主要交付物 |
| --- | --- | --- |
| 模型按需读取的一组操作说明 | [编写 Skill](skills.md) | `SKILL.md` 与配套资源 |
| 模型可调用的 Python 函数 | [编写可供 Agent 调用的工具](tools.md) | Python 实现与插件清单 `tools` 声明 |
| 模型或工具前后的检查、状态更新或拒绝 | [编写 Hook](hooks.md) | Python 处理器与事件声明 |
| 可一起启停的一组提示、工具、Skill 和 Hook | [编写插件](plugins.md) | `.plugin.yaml` 与资源目录 |
| 具有独立提示和工具范围的子任务，或已有执行图 | [开发子代理](subagents.md) | 标准子代理 YAML，或 compiled 工厂与声明 |
| 暂停执行、请求人工反馈并根据回答恢复 | [实现人工交互与恢复](hitl.md) | HITL 处理器、策略和提示词 |

字段与默认值统一见[插件与扩展配置参考](../../../reference/extension-schema.md)，Python 类型与接口见 [Python API 参考](../../../reference/python-api.md)。应用调用已有 Agent 时，回到[选择调用方式：Python、HTTP 或 A2A](../index.md)；修改运行时实现则从[开发者导读：从扩展到源码](../../../../development/index.md)进入。

<a name="_2"></a>

<a name="combine-extensions"></a>

## 组合方式与边界

- 独立 Skill 不需要插件，Home Skill 会和已启用插件的 Skill 一起编译。
- 工具、子代理和插件级 Hook 通过 `.plugin.yaml` 声明；只放入源码不会注册。
- 根 Agent 的 Hook 只作用于根；子代理在自己的 YAML 中声明 Hook。
- `plugins.enabled: []` 只禁用插件，独立 Skill 和产品配置中的 Hook 仍可生效。
- 声明一个工具名称不会赋予实现或访问权限。现有 MCP 服务通过连接配置提供工具，无需重写成 Python 插件函数。

内置人工反馈场景见 [示例：为 de-agent 的 SQL 任务加入人工复核](de-agent-hitl.md)；它复用通用 HITL 处理器和恢复契约。

<a name="_3"></a>

<a name="examples"></a>

## 开发示例

| 示例 | 路径 |
| --- | --- |
| 工具、Skill、子代理和 Hook 的组合 | [common](../../../../../examples/plugins/common/README.md) |
| 在工具里调用另一个已配置模型 | [llm-utils](../../../../../examples/plugins/llm-utils/README.md) |
| 产品配置中的 Python Hook | [check_input.py](../../../../../examples/hooks/check_input.py)、[check_tool.py](../../../../../examples/hooks/check_tool.py) |

这些示例用于理解声明与实现的对应关系。安装与启用使用[插件安装、启用与配置](../../plugins.md)，开发期变更验证使用[扩展生命周期](../../../../development/architecture/extension-lifecycle.md)。

<a name="连接已有服务"></a>

<a name="existing-capabilities"></a>

## 使用现成能力的入口

已有 MCP 服务的配置、发现和调用见 [连接 MCP 服务](mcp.md)，已有语义服务的地址、认证和交互验证见 [连接语义层服务](semantic-service.md)。这些是使用者的连接配置，不要求开发新的工具或 MCP 服务。完整的可运行业务路径见[选择案例并准备示例数据](../../scenarios.md)。
