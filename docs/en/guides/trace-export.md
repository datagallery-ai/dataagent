<a name="export-traces-to-opentelemetry"></a>

# Live trace export (OTLP)

DataAgent saves a local OTLP JSON file when a root execution ends. See [Trace files and evaluation framework integration](trace-evaluation.md) to read files, inspect the call tree, and prepare evaluation records. Enable the live output described here to collect runs from multiple processes or machines. Local files are still saved.

## What OTLP means

OpenTelemetry (OTel) defines how observability data is collected and exchanged. OTLP, the OpenTelemetry Protocol, transports that data. DataAgent uses its trace model: one trace describes a root execution, each span describes a timed step, and parent IDs form the call tree. The protocol does not score business results. [OTLP specification](https://opentelemetry.io/docs/specs/otlp/)

| Output | When produced | Encoding |
| --- | --- | --- |
| Local file | After the root execution ends and the tracer finishes settling | A complete OTLP `ExportTraceServiceRequest` JSON body |
| Live export | When spans end, if a receiver is configured | HTTP POST with binary Protobuf and `Content-Type: application/x-protobuf` |

Both outputs carry execution traces. `backend.log` and `tui.log` continue to use the local [log files](troubleshooting.md). Reading local traces requires no receiver service.

<a name="platform-receivers"></a>
<a name="configure-dataagent"></a>
<a name="choose-an-evaluation-platform-receiver"></a>

## Configure our OTLP receiver

If your collection service accepts **OTLP/HTTP Protobuf traces**, set its full URL in the DataAgent backend process environment, then start or restart the backend. The local URL below illustrates the configuration; it does not imply the evaluation framework already provides this endpoint:

```bash
export DATAAGENT_OTLP_TRACES_ENDPOINT='http://127.0.0.1:4318/v1/traces'
dataagent serve
```

If authentication is required, supply comma-separated `key=value` headers:

```bash
export DATAAGENT_OTLP_HEADERS='authorization=Bearer replace-with-your-token'
```

| Setting | Rule |
| --- | --- |
| `DATAAGENT_OTLP_TRACES_ENDPOINT` | Full trace URL, used unchanged; `/v1/traces` is not appended. Unset means live export is disabled |
| `DATAAGENT_OTLP_HEADERS` | Optional headers in `key=value,key2=value2` form; commas separate entries |
| `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` | These standard variables alone do not enable the DataAgent exporter |

`4318` is commonly used for OTLP HTTP and `4317` for gRPC. This exporter uses HTTP.

When starting Server directly, put these values in its process environment. The backend Home `.env` and `dataagent serve --env-file` configuration loader do not set process variables. Source launchers `npm run start` and `./deploy.sh` can load the repository root `.env`. If TUI connects to an existing server, configure that server. See [Command-line options and environment variables](../reference/cli-and-environment.md).

<a name="local-collector"></a>
<a name="start-a-local-collector"></a>

## Check transport with a local Collector

Use our existing receiver for verification when available. For temporary inspection, install OpenTelemetry Collector following the [official instructions](https://opentelemetry.io/docs/collector/installation/) and load this minimal configuration:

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

This configuration prints received spans to the Collector output to check delivery; it does not evaluate them. A container receiver needs an address reachable inside the container and a separate host port mapping.

<a name="verify"></a>

## Verify and troubleshoot

1. Run a short question and wait for it to finish. Confirm spans with resource `service.name=dataagent` reached the receiver. `OTLP live export enabled` only confirms exporter initialization.
2. Find the matching local JSON. Compare `langsmith.metadata.dataagent_trace_id` and `langsmith.metadata.dataagent_run_id` between the outputs. The file normalizes trace IDs, parent relationships, and final error status from native runs; live data does not undergo this final reconciliation, so OTLP IDs and parent relationships can differ.
3. If only the local file exists, check the backend process environment, full URL, HTTP protocol, authentication, and network. For `OTLP_EXPORTER_INIT_ERROR`, check exporter configuration. Investigate delivery errors in the backend and receiver logs.

See [Execution traces](../development/architecture/execution-traces.md#trace-correlation) for filenames, AG-UI run IDs, and A2A Task ID correlation.

<a name="import-json"></a>
<a name="import-a-historical-trace-into-a-receiver"></a>

## Send historical files to a receiver

If our receiver accepts **OTLP/HTTP JSON**, upload the entire file:

```bash
curl --fail-with-body --silent --show-error \
  -H 'Content-Type: application/json' \
  --data-binary '@/path/to/run.json' \
  http://127.0.0.1:4318/v1/traces
```

The local file is JSON; live export is Protobuf. Changing `Content-Type` does not convert between them. A Protobuf-only receiver needs encoding conversion or forwarding through a Collector that accepts HTTP JSON. See [OTLP JSON encoding](https://opentelemetry.io/docs/specs/otlp/#json-protobuf-encoding).

Check the response for partial rejection, then locate the complete records by the file's Trace ID and original time range. Deduplicate imports by `traceId` and `spanId`. When combining live and historical data, correlate native run IDs so one execution is not counted twice. Uploading sends recorded telemetry; it does not rerun the Agent, invoke tools, or produce evaluation scores.
