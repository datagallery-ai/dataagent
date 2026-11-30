<a name="trace"></a>
<a name="otlp"></a>
<a name="execution-traces"></a>

# 执行轨迹与 OTLP 文件格式

一条 Trace 记录一次 Agent 根执行。它按父子关系组织 Agent、子代理、模型、工具和可导出的中间件执行情况。查找恢复对话所需的数据时，请看[状态与存储](state-and-storage.md)。

<a name="local-files"></a>

## 本地文件

已运行的图在根执行结束时写入一个 OTLP JSON 请求体：

```text
<home>/runtime/users/<user>/sessions/<thread>/traces/<native-root-run-id>.json
```

成功、失败和正常取消均可触发导出。请求在进入图之前被拒绝、主动关闭追踪或进程被强制终止时，可能没有文件。导出器收齐当前根执行的已结束 span，在同目录写临时文件，再用硬链接发布完整 JSON。目标文件已存在时保留原文件。文件模式为 `0600`，保存失败记录 `TRACE_SAVE_ERROR`，Agent 结果保持原有状态。并发轮次分别导出。当前没有自动清理策略。

默认图由 `build_graph` 绑定 `LocalLangChainTracer`。LangChain 回调经 LangSmith SDK 的 OTEL 模式写入独立的 `TracerProvider`。进程也可同时启用[实时导出执行轨迹](../../zh/guides/trace-export.md)，根执行结束仍会写本地文件。SDK 调用方可用 `tracing_context(enabled=False)` 关闭单次追踪。

<a name="trace-shape"></a>

## JSON 结构与字段

OTel 是 OpenTelemetry 的简称，用来采集和表示可观测数据；OTLP 是 OpenTelemetry Protocol，规定这些数据的消息结构和传输方式。Trace 是一次执行的调用链，span 是其中一段有开始、结束时间的操作。文件采用 OTLP 的 `ExportTraceServiceRequest` JSON 格式，即使不部署采集服务，也可以直接读取它。标准定义见 [OTLP 规范](https://opentelemetry.io/docs/specs/otlp/)。

<a name="otlp-envelope"></a>

### 外层结构

```text
resourceSpans[]                         产生数据的服务资源
├── resource.attributes[]              如 service.name=dataagent
└── scopeSpans[]                        采集这些 span 的 instrumentation scope
    ├── scope                          采集代码的名称、版本等信息（按实际文件读取）
    └── spans[]                        具体的 Agent、模型、工具等执行片段
```

这是一份 JSON 对象，不是逐行 JSON 日志，也不是会话检查点。先遍历所有资源和 scope，再处理 `spans`；不要假定只有第一个 scope 有数据，或数组已按调用先后排序。

<a name="span"></a>
<a name="span-fields"></a>

### Span 与属性字段

| 字段 | 用途 |
| --- | --- |
| `traceId`、`spanId`、`parentSpanId` | 十六进制 ID。用前两项定位 span，用父 ID 还原调用关系。根 span 没有父 ID |
| `startTimeUnixNano`、`endTimeUnixNano` | 十进制字符串表示的 Unix 纳秒时间。先转成整数再计算耗时 |
| `name` | 节点或工具的名称。名称可重复，关联时使用 ID |
| `kind` | OTLP 的 span 类型；当前这类内部执行节点通常为 `1`（INTERNAL）。它不能区分模型与工具 |
| `status.code`、`status.message` | `0`/省略表示未设置，`1` 表示 OK，`2` 表示 ERROR。错误说明可能在 `message`。图 span 的状态与最终 HTTP、A2A Task 结果可能不同 |
| `attributes[]` | 每项含 `key` 和带类型的 `value`，不是普通键值对象，解析时先按类型解码 |
| `langsmith.span.kind` | 如 `llm` 或 `tool`，可用于按调用类型筛选 |
| `gen_ai.prompt`、`gen_ai.completion` | Agent、模型或工具可导出的输入和输出，存为 `stringValue` 中的 JSON 字符串，需再次 `json.loads`。结构随节点而异，见下文 |

`value` 使用 OTLP 的带类型表示：`stringValue` 是字符串，`intValue` 是十进制整数字符串，`doubleValue` 是数字，`boolValue` 是布尔值，`arrayValue.values[]` 是带类型元素的数组，`kvlistValue.values[]` 是同形的键值列表，`bytesValue` 是 Base64 字符串。`traceId` / `spanId` 是 OTLP 特定的十六进制 ID，不按 `bytesValue` 解码。

<a name="otlp-example"></a>

### 一段文件示例

以下省略了 scope 元信息和其他属性，仅展示根执行与一个工具的关系。时间和 ID 为示意值，文件中还会有模型、中间件等 span。

```json
{
  "resourceSpans": [
    {
      "resource": {
        "attributes": [
          {"key": "service.name", "value": {"stringValue": "dataagent"}}
        ]
      },
      "scopeSpans": [
        {
          "spans": [
            {
              "traceId": "7adf798a26b54ed888969f20e632c518",
              "spanId": "0000000000000001",
              "name": "dataagent",
              "kind": 1,
              "startTimeUnixNano": "1795737600000000000",
              "endTimeUnixNano": "1795737602000000000",
              "status": {"code": 1},
              "attributes": [
                {"key": "langsmith.span.kind", "value": {"stringValue": "chain"}},
                {"key": "langsmith.metadata.thread_id", "value": {"stringValue": "demo-thread"}},
                {"key": "langsmith.metadata.dataagent_root_run_id", "value": {"stringValue": "demo-run"}}
              ]
            },
            {
              "traceId": "7adf798a26b54ed888969f20e632c518",
              "spanId": "0000000000000002",
              "parentSpanId": "0000000000000001",
              "name": "semantic-service__get_table_schema",
              "kind": 1,
              "startTimeUnixNano": "1795737600100000000",
              "endTimeUnixNano": "1795737600300000000",
              "status": {"code": 1},
              "attributes": [
                {"key": "langsmith.span.kind", "value": {"stringValue": "tool"}},
                {"key": "gen_ai.prompt", "value": {"stringValue": "{\"table_name\": \"demo.orders\"}"}},
                {"key": "gen_ai.completion", "value": {"stringValue": "{\"output\": {\"columns\": []}}"}}
              ]
            }
          ]
        }
      ]
    }
  ]
}
```

这个工具的耗时为 `(1795737600300000000 - 1795737600100000000) / 1e6 = 200` 毫秒。父子 span 的耗时会重叠，不能把所有 span 时长相加当作整轮耗时；整轮看根 span，工具和模型耗时按需要分别统计。

<a name="span-input-output"></a>

### 输入输出如何读

先把 `attributes[]` 转成键值映射，再对 `gen_ai.prompt` / `gen_ai.completion` 的字符串做第二次 JSON 解析。例如上面工具的输入解码后是 `{"table_name": "demo.orders"}`，输出是 `{"output": {"columns": []}}`。这是工具响应结构示意，真实业务字段依相应工具和服务而定。

模型节点的输入可能是 `messages` 的嵌套列表，消息本身可能采用包含 `lc`、`type`、`id`、`kwargs` 的构造器序列化形式；模型输出对象可能含 `generations` 和 `llm_output`，其中 `generations` 的嵌套列表项含 `text`、`message` 等字段。Agent 节点通常含消息状态，但形状与模型节点并不完全相同。因此不能把全部节点统一当作 `messages[].role/content` 来读，也不能假定输出一定是纯字符串。

内部非 Agent chain 节点的输入输出会清空为 `{}`，缺失属性、空对象或中断时缺少输出均应按实际情况处理。自有评测框架可以先按 `langsmith.span.kind` 分别解析 Agent、模型和工具，再提取自己的样本结构；这些属性名是当前序列化契约，不要求使用某个外部平台。框架需要的数据、字段映射与对接边界见[用执行轨迹对接评测框架](../../zh/guides/trace-evaluation.md)。

Trace 文件名使用原生根运行 UUID。文件中的 `traceId` 使用同一根 UUID 的 32 位十六进制表示。REST 客户端传入的 `runId` 和 A2A Task ID 通过属性关联。

<a name="trace-correlation"></a>

## 如何关联到一次请求

| 属性 | 对应标识 |
| --- | --- |
| `langsmith.metadata.dataagent_run_id` | 当前节点的原生运行 ID |
| `langsmith.metadata.dataagent_parent_run_id` | 当前节点的原生父运行 ID |
| `langsmith.metadata.dataagent_root_run_id` | 宿主轮次号。AG-UI 使用请求的 `runId`，A2A 由服务端生成 |
| `langsmith.metadata.thread_id` | 会话 ID |
| `langsmith.metadata.dataagent_request_id` | A2A 创建请求号，对应这次请求的 `X-Request-ID` |
| `langsmith.metadata.dataagent_a2a_task_id` | A2A Task ID |
| `langsmith.metadata.dataagent_a2a_message_id` | A2A Message ID |

AG-UI 调用可在相应会话的文件中按宿主轮次号查根 span。A2A 可从 [可观测性 · A2A 调用关联](observability.md#a2a-correlation)的 `a2a.trace.saved` 查 `native_run_id` 和 `trace_file`。图已成功而 Checkpoint 保存失败时，图 Trace 可以显示成功，Task 仍以阶段 `checkpoint_settle` 报告失败。核对结果时要同时检查协议响应或日志。

<a name="trace-data-boundaries"></a>

## 数据范围与留存

- Trace 可能含系统提示、历史消息和完整工具结果。已知密钥和常见认证格式在本地与实时导出前脱敏。交给评测工具前仍需检查和按需移除业务数据。
- 普通工具内部直接调用的模型不单独导出。工具 span、Agent 和子代理自身的模型调用仍可见。文件不保留逐 token 事件。
- 超时或取消可能中断模型等待。根执行收尾时，tracer 尝试补齐已启动且允许导出的模型 span，标为 `interrupted locally`。结束时间是本地停止等待的时间，缺失的输出或用量保持未知。

DataAgent CLI 当前提供服务、A2A 和历史 SQL 命令。要将文件用于自有评测流程，可用[用执行轨迹对接评测框架](../../zh/guides/trace-evaluation.md)中的方法读取、筛选并映射评测所需的字段。需要由自有采集端实时接收时，按[实时导出执行轨迹](../../zh/guides/trace-export.md)配置 OTLP/HTTP。

本地文件会在根执行收尾时统一 Trace ID、修复可见节点的父子关系并结算错误状态；实时导出发送的是当时已经结束的 span。两者不保证 ID、父子关系和最终状态完全相同，跨两种来源关联时优先使用原生运行 ID 等属性。

实现和验证见[原生 tracer](../../../dataagent/extensions/tracing.py)、[本地导出器](../../../dataagent/extensions/trace_exporter.py)和 [Trace 测试](../../../tests/test_traces.py)。
