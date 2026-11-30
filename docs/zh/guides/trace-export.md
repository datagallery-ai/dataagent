<a name="导出-trace-到-opentelemetry"></a>
<a name="trace-opentelemetry"></a>
<a name="otlp-live-export"></a>

# 实时导出执行轨迹

DataAgent 默认在根执行结束后保存本地 OTLP JSON。读取文件、查看调用树和准备评测数据的方法见[用执行轨迹对接评测框架](trace-evaluation.md)。需要统一收集多个进程或机器的运行记录时，再配置本页的实时出口；开启后仍会保存本地文件。

<a name="otlp"></a>
<a name="otlp-overview"></a>

## OTLP 是什么

OpenTelemetry（简称 OTel）定义观测数据的采集与交换方式。OTLP 是 OpenTelemetry Protocol，即传输这些数据的协议。DataAgent 使用其中的 Trace 数据模型：一条 Trace 描述一次根执行，每个 Span 描述一个有起止时间的步骤，父 ID 将步骤组成调用树。协议本身不提供业务评分。[OTLP 规范](https://opentelemetry.io/docs/specs/otlp/)

| 出口 | 何时产生 | 数据格式 |
| --- | --- | --- |
| 本地文件 | 根执行结束、tracer 完成收尾后 | 一份完整的 OTLP `ExportTraceServiceRequest` JSON 请求体 |
| 实时导出 | 配置接收地址后，各 Span 结束时 | HTTP POST，二进制 Protobuf，`Content-Type: application/x-protobuf` |

这两个出口传送执行轨迹，`backend.log` 和 `tui.log` 仍按[故障排查](troubleshooting.md)写入本地日志目录。只消费本地文件时，不需要额外部署接收服务。

<a name="platform-receivers"></a>
<a name="configure-dataagent"></a>
<a name="选择评测平台的接收地址"></a>
<a name="配置-dataagent"></a>

## 配置自有 OTLP 接收端

如果自有采集服务提供 **OTLP/HTTP Protobuf 的 Trace 接口**，可以在启动 DataAgent 后端的进程环境中设置其完整 URL，再启动或重启后端。下例是本机接收地址的写法，不代表评测框架已提供此接口：

```bash
export DATAAGENT_OTLP_TRACES_ENDPOINT='http://127.0.0.1:4318/v1/traces'
dataagent serve
```

需要认证时，使用逗号分隔的 `key=value` 请求头：

```bash
export DATAAGENT_OTLP_HEADERS='authorization=Bearer replace-with-your-token'
```

| 配置 | 规则 |
| --- | --- |
| `DATAAGENT_OTLP_TRACES_ENDPOINT` | 完整 Trace URL，原样使用，不自动补 `/v1/traces`；不设置则不启用实时导出 |
| `DATAAGENT_OTLP_HEADERS` | 可选，形如 `key=value,key2=value2`；逗号是条目分隔符 |
| `OTEL_EXPORTER_OTLP_ENDPOINT`、`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` | 仅设置这两个标准变量不会启用 DataAgent 的导出器 |

`4318` 通常是 OTLP HTTP 端口，`4317` 通常用于 gRPC，当前出口使用 HTTP。

直接启动 Server 时，这些变量必须进入后端进程环境。后端 Home `.env` 和 `dataagent serve --env-file` 的配置加载不会将值写入进程环境。源码启动器 `npm run start` 或 `./deploy.sh` 可从仓库根 `.env` 加载；TUI 连接已有 Server 时，应在那个 Server 上设置。详见[命令与环境变量](../reference/cli-and-environment.md)。

<a name="local-collector"></a>
<a name="启动本机-collector"></a>

## 用本地 Collector 检查接收链路

已有自有接收端时可直接用它验证。需要临时观察请求时，可用 OpenTelemetry Collector，按[官方安装说明](https://opentelemetry.io/docs/collector/installation/)安装并加载下面的最小配置：

```yaml
receivers:
  otlp:
    protocols:
      http:
        endpoint: 127.0.0.1:4318
exporters:
  debug:
    verbosity: detailed
service:
  pipelines:
    traces:
      receivers: [otlp]
      exporters: [debug]
```

这份配置将收到的 Span 打印到 Collector 输出中，只用于确认传输，不执行评测。容器运行时接收器需监听容器可达的地址，并单独配置宿主端口映射。

<a name="verify"></a>

## 验证和排查

1. 发起一轮简短问题，等待结束。在接收端确认资源 `service.name=dataagent` 的 Span 到达；`OTLP live export enabled` 只代表导出器初始化成功。
2. 找到同一轮本地 JSON，以 `langsmith.metadata.dataagent_trace_id` 和 `langsmith.metadata.dataagent_run_id` 对照两端。文件会按原生运行 ID 统一 Trace ID、父子关系和最终错误状态；实时数据没有这一步整理，两端 OTLP ID 或父子关系可能不同。
3. 只有本地文件时，核对后端进程环境、完整 URL、HTTP 协议、认证和网络。看到 `OTLP_EXPORTER_INIT_ERROR` 时先查导出器配置；传输报错查后端日志和接收端记录。

本地文件名、AG-UI 轮次号与 A2A Task ID 的对应关系见[执行轨迹与 OTLP 文件格式 · 如何关联到一次请求](../../development/architecture/execution-traces.md#trace-correlation)。

<a name="import-json"></a>
<a name="把历史-trace-文件导入接收端"></a>

## 将历史文件发送到接收端

自有接收端支持 **OTLP/HTTP JSON** 时，可以直接上传整个文件：

```bash
curl --fail-with-body --silent --show-error \
  -H 'Content-Type: application/json' \
  --data-binary '@/path/to/run.json' \
  http://127.0.0.1:4318/v1/traces
```

本地文件是 JSON，实时出口是 Protobuf；不能仅修改 `Content-Type` 就互换。只接收 Protobuf 的服务需要先做格式转换，或由支持 HTTP JSON 接收的 Collector 转发。协议要求见 [OTLP JSON 编码](https://opentelemetry.io/docs/specs/otlp/#json-protobuf-encoding)。

接收后检查响应是否报告部分拒收，再按文件中的 Trace ID 和原时间范围确认记录完整。批量导入按 `traceId`、`spanId` 去重；与实时数据合并时用原生运行标识关联，避免重复计入同一轮。上传只传送已记录的轨迹，不会重跑 Agent、执行工具或自动生成分数。
