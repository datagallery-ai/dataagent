<a id="python-sdk"></a>

<a name="_1"></a>

<a name="integration-guide"></a>

# 选择调用方式：Python、HTTP 或 A2A

把 DataAgent 接入已有应用：在同一 Python 进程内调用，或通过 HTTP / AG-UI、A2A 与独立服务交互。先选择调用方式，再查对应的请求、会话和结果契约。

<a name="服务接入"></a>

<a name="configuration"></a>

## 准备被调用的 Agent

先完成[配置模型并验证首次调用](../configuration.md)并确认模型可用。使用已有 Skill 和插件时，分别按[Skill 安装与使用](../skills.md)和[插件安装、启用与配置](../plugins.md)加载；只有任务确实依赖外部工具或语义元数据时，才需要[配置模型并验证首次调用 · 按需添加已有能力](../configuration.md#optional-services)。通过网络调用时，先启动对应 Server 并确认 `/ready` 返回 200。

<a name="_2"></a>

<a name="choose-an-interface"></a>

## 选择调用方式

| 应用需要做什么 | 调用方式 | 操作指南 |
| --- | --- | --- |
| 在自己的 Python 进程里运行，指定输入和产物目录 | `prepare_runtime`、`create_agent`，由调用方管理持久化与资源 | [用 Python SDK 调用 Agent](sdk.md) |
| 从其他进程发送对话，消费文本、工具和人工交互事件 | HTTP `POST /api/v1/runs` 与 AG-UI SSE | [用 HTTP 发起对话并接收 AG-UI 事件](../../reference/agent-runtime.md) |
| 让其他 Agent 发现并调用 DataAgent，提交、查询和取消 Task | Agent Card 与 A2A JSON-RPC | [用 A2A 连接 Agent 并管理任务](a2a.md) |

SDK 不要求另起 Server；两种网络入口由服务端持有配置与会话。不要把客户端配置当作修改已启动 Server 的配置接口。

<a name="conversation-and-results"></a>

## 续接会话与读取结果

SDK 用同一个 `thread_id` 与 checkpointer 续接对话；HTTP 按线程读取服务端会话，A2A 按远端会话与 Task 协议继续。具体参数留在各接入指南。业务文件的位置和目录绑定见[查找会话产物与恢复会话](../sessions-and-outputs.md)，运行后查证见[查看日志并定位请求](../logs.md)与[用执行轨迹对接评测框架](../trace-evaluation.md)。

<a name="api"></a>

<a name="reference"></a>

## 查询接口契约

| 要查询的内容 | 参考 |
| --- | --- |
| HTTP 路由、会话和产物读取、错误响应 | [REST API 参考](../../reference/rest-api.md) |
| AG-UI 请求字段、事件及人工交互回答 | [AG-UI 事件与运行契约](../../reference/events.md) |
| A2A 消息、Task、鉴权和恢复 | [A2A 参考](../../reference/a2a.md) |
| SDK 参数、资源所有权与并发规则 | [Python API 参考](../../reference/python-api.md) |
| 选择配置、命令和环境变量 | [配置字段速查](../../reference/configuration.md)、[命令与环境变量](../../reference/cli-and-environment.md) |

<a name="_3"></a>

<a name="extension-development"></a>

## 开发新的能力

需要编写 Skill、插件、工具、Hook 或子代理时，从[选择扩展开发方式](extensions/overview.md)开始；修改运行时源码则进入[开发者导读：从扩展到源码](../../../development/index.md)。本页只选择应用调用方式，扩展声明由作者指南和[插件与扩展配置参考](../../reference/extension-schema.md)维护。
