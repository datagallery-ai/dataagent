<a name="用-trace-做评测"></a>
<a name="trace"></a>
<a name="trace-evaluation"></a>

# 用执行轨迹对接评测框架

一轮执行结束后，先从本地 Trace 看 Agent 做了哪些步骤、用了什么工具、哪一步失败及耗时，再结合实际产物判断业务结果。本页说明 DataAgent 输出的文件、字段与读取方法，用于为自有评测框架准备数据。评测框架位于本仓库之外，其导入接口、题集和评分规则不在本文中假定。

<a name="find-run-trace"></a>

## 找到本轮轨迹

后端或 SDK 使用的 Home 中，每次根执行保存一份文件：

```text
<home>/runtime/users/<user>/sessions/<thread>/traces/<native-root-run-id>.json
```

`<thread>` 是会话 ID，文件名是原生图根运行 UUID。同一会话多轮运行会产生多个文件。AG-UI 请求的 `runId` 使用根 Span 属性 `langsmith.metadata.dataagent_root_run_id` 关联，不能直接当作文件名；A2A 还可按 Task ID 和 `a2a.trace.saved` 日志定位。成功、失败和正常取消均可生成文件，进入图之前被拒绝、关闭追踪或进程被强制终止时可能没有文件。详见[执行轨迹与 OTLP 文件格式 · 本地文件](../../development/architecture/execution-traces.md#local-files)。

<a name="otlp-json"></a>

## 先理解 OTLP JSON

OpenTelemetry（OTel）是观测数据的标准与工具体系；OTLP 是其数据交换协议。DataAgent 本地文件是一次 `ExportTraceServiceRequest` 的 JSON 请求体，保存的是 Trace，不是日志文本、Checkpoint 或业务评分。Trace 由有起止时间的 Span 组成，Span 的父 ID 记录调用关系。[OTLP 规范](https://opentelemetry.io/docs/specs/otlp/)

```text
resourceSpans[]                  资源分组，service.name 为 dataagent
  resource.attributes[]         资源属性
  scopeSpans[]                  产生观测数据的 instrumentation scope
    scope                       scope 的名称、版本等
    spans[]                     该 scope 里的执行步骤
      traceId / spanId / parentSpanId
      name / startTimeUnixNano / endTimeUnixNano / status
      attributes[]              带类型的键值列表
```

| 字段 | 读取规则 |
| --- | --- |
| `traceId` | 32 位十六进制字符串；本地文件使用原生根 UUID 去掉连字符的形式 |
| `spanId`、`parentSpanId` | 16 位十六进制字符串；按父 ID 还原调用树，根 Span 没有 `parentSpanId` |
| `startTimeUnixNano`、`endTimeUnixNano` | Unix 纳秒时间的十进制字符串；先转为整数，差值除以 `1_000_000` 得到毫秒 |
| `status.code` | `0`/省略为 UNSET，`1` 为 OK，`2` 为 ERROR；错误可带 `status.message`，均不是业务正确率 |
| `attributes[]` | 形如 `{"key":"langsmith.span.kind","value":{"stringValue":"tool"}}`；不是普通字典 |
| 属性值 | `stringValue`、`intValue`、`doubleValue`、`boolValue`、`arrayValue` 等；`intValue` 也可能是十进制字符串，`bytesValue` 保持 Base64 |
| `langsmith.span.kind` | 用于区分 `llm`、`tool` 等调用；顶层 `kind` 是 OTLP SpanKind 枚举，不能拿它筛模型或工具 |
| `gen_ai.prompt`、`gen_ai.completion` | 输入输出的 JSON 字符串，通常放在属性的 `stringValue` 中；需要二次解析 |

数组顺序不表示执行顺序，也不能把第一个 Span 当作根。遍历全部资源与 scope，用 ID 连树，再按开始时间查看。完整 JSON 示例和宿主关联属性见[执行轨迹与 OTLP 文件格式 · JSON 结构与字段](../../development/architecture/execution-traces.md#trace-shape)。

<a name="read-trace-details"></a>

## 读输入、输出和失败位置

输入输出字段不局限于模型 Span。先按 `langsmith.span.kind` 和节点名称选择目标，再解释二次解析后的内容：

| 查看对象 | 重点读取 |
| --- | --- |
| 一整轮 | 无父 ID 的根 Span；输入中的用户消息、输出中的最终消息，以及开始结束时间 |
| 子代理 | 子代理名称和父 ID；委派任务、子代理回复及内部步骤 |
| 模型调用 | `llm` Span；实际请求消息与模型生成结果。消息可能使用 LangChain 序列化结构，不能统一假设是 `messages[].role/content` |
| 工具调用 | `tool` Span；输入参数、返回结果和错误。输出可能是 `{"output": ...}` 包装，按实际结构读取 |
| 用量 | 模型 Span 可用的 `gen_ai.usage.input_tokens`、`gen_ai.usage.output_tokens`、`gen_ai.usage.total_tokens`；未记录时保留未知，不能补成零 |

输入输出可能包含系统提示、历史消息和业务数据。内部非 Agent 的中间件步骤可能只有时间、没有内容；普通工具内部直接调用的模型不另列 Span；文件不保存逐 token 事件。超时或取消时，模型 Span 可标记 `interrupted locally`，表示本地停止等待，服务端最终结果仍未知。详见[执行轨迹与 OTLP 文件格式 · 数据范围与留存](../../development/architecture/execution-traces.md#trace-data-boundaries)。

根 Span 为 OK 只说明图执行的状态。SQL 可以执行成功但答错；A2A 也可能在图结束后的 Checkpoint 保存阶段失败。最终结论应同时核对协议结果、[故障排查](troubleshooting.md)和[查找会话产物与恢复会话](sessions-and-outputs.md)。

<a name="_1"></a>
<a name="_2"></a>
<a name="从本地文件提取样本"></a>
<a name="从文件提取逐步记录"></a>

<a name="接入评测平台"></a>
<a name="connect-an-evaluation-platform"></a>
<a name="evaluation-framework"></a>

## 将记录交给自有评测框架

对接时，先确定框架要评测整轮、单次模型调用，还是一个工具步骤，再从文件中选择对应 Span。文件提供运行证据；导入格式、案例关联和评分项由框架实际接口决定。

| 框架需要的数据 | DataAgent 可提供的依据 | 适配时需要补充的内容 |
| --- | --- | --- |
| 案例与运行的对应关系 | 会话 ID、宿主轮次号、原生运行 ID、Trace/Span ID | 框架的案例 ID，以及一次案例有多次尝试时的版本或尝试号 |
| 整轮问题与回答 | 根 Agent 输入输出中可用的消息 | 最终答案的业务字段提取规则；不能把历史消息或工具中间结果当作答案 |
| 模型或工具步骤 | `langsmith.span.kind`、节点名称、父子关系、输入输出 | 选择步骤的规则和框架所需的字段映射 |
| 时延与失败信息 | 时间戳、`status`、可用错误消息 | 超时/取消/未知状态的归类；协议失败还需关联日志和响应 |
| 模型用量 | 已记录的 `gen_ai.usage.*` | 缺失值、去重和统计边界；单价与费用计算由框架定义 |
| 业务正确性 | 轨迹中的执行证据和会话产物线索 | 参考答案、数据库快照或实际产物，以及场景对应的评分器 |

推荐先用一轮已知结果验证适配：定位根 Span，核对问题与最终输出，沿父 ID 找到一次模型和工具调用，再确认时间、错误和缺失值的处理与框架约定一致。保留原文件，将提取记录与框架的案例 ID 一起归档；分数写入框架自己的结果记录，并保留 Trace/Span ID 以便回查。

同一文件重复导入按 `traceId`、`spanId` 去重；实时导出和本地文件合并时还需按原生运行 ID 关联，不能假定两路 OTLP ID 完全相同。评测跨版本比较时，应同时固定题目、参考答案、配置与相关数据快照。例如 [用自然语言查订单并导出 CSV](sqlite-tutorial.md)要核对实际 CSV 的三条汇总值，不能只检查工具是否成功。

这些是 DataAgent 输出端的对接依据。本仓库不定义仓外评测框架的 API、鉴权、上传命令或评分规则；接入实现应使用该框架已有契约。

<a name="把历史-trace-文件导入接收端"></a>
<a name="trace_1"></a>
<a name="collect-traces"></a>

## 需要统一收集时

离线评测直接读文件即可。需要实时集中采集或传送历史 OTLP 文件时，按[实时导出执行轨迹](trace-export.md)配置；这只负责传输，评分仍由自有框架执行。
