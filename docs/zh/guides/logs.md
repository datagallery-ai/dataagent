# 查看日志并定位请求

先确定失败发生在哪个进程，再用失败时间和请求、会话或轮次 ID 查日志。日志用于定位启动、连接和运行错误；需要看完整调用树、模型与工具步骤时，再关联[用执行轨迹对接评测框架](trace-evaluation.md)。按具体报错处理见[故障排查](troubleshooting.md)。

<a name="log-files"></a>

## 找到对应进程的日志

日志位于该进程的 `<home>/runtime/logs/`。Home 取进程环境的 `DATAAGENT_HOME`，默认 `~/.dataagent`。Server、TUI 和 Web 分开部署时，应分别到各自机器、各自 Home 查看；本地 TUI 的 Home 不一定是远端 Server 的 Home。

| 文件 | 优先用来定位 |
| --- | --- |
| `backend.log` | 后端启动、模型、工具、插件、公共依赖准备与整体启停 |
| `tui.log` | 终端客户端构建、启动、连接、传输和交互错误 |
| `web.log` | Web 构建、Next.js 服务端、代理错误和浏览器错误上报 |

TUI 连接失败先查 `tui.log`；Server 已接受请求但执行失败，再查 Server 的 `backend.log`。浏览器上报可能因网络故障未送达，不能因为 `web.log` 没记录就认定页面没有出错。目录归属见 [查找 Home 目录与运行文件](home-layout.md)。

<a name="view-logs"></a>

## 跟随最新日志

在目标进程所在机器执行。将路径改为该进程实际使用的 Home；下例默认使用当前终端的 `DATAAGENT_HOME`。若它是相对路径或字面量 `~/...`，请将 `agent_home` 改为目标进程解析后的绝对目录：

```bash
agent_home="${DATAAGENT_HOME:-$HOME/.dataagent}"
ls -lh "$agent_home/runtime/logs/"
tail -n 100 -F "$agent_home/runtime/logs/backend.log"
```

`-F` 会在日志轮转后重新跟随文件名。查看客户端时，将文件名换成 `tui.log` 或 `web.log`。尚未启动过的组件可能没有对应文件。

Linux 受管部署还可以在仓库根目录运行 `./deploy.sh logs`，同时跟随三个文件。当前不再另外生成独立的部署日志或进程输出汇总文件。

<a name="log-fields"></a>

## 读懂一条记录

每行是一个 JSON 对象。下面是后端异常记录的**格式示意**，ID、时间、消息和堆栈均为示例，不是实际运行日志：

```json
{"timestamp":"2026-11-27T10:00:00+00:00","level":"ERROR","component":"dataagent.api","requestId":"req-example","threadId":"thread-example","runId":"run-example","stage":"run","code":"INTERNAL_ERROR","message":"Agent execution failed","stack":"Traceback ...\nValueError: example failure"}
```

| 字段 | 看什么 |
| --- | --- |
| `timestamp` | 带时区的事件时间，先缩小故障窗口 |
| `level` | 严重程度；Python 使用 `WARNING`，Node 使用 `WARN`，检索时都要考虑 |
| `component` | 发出记录的模块或组件，不等同于日志文件名 |
| `message` | 当前事件或错误说明 |
| `stage`、`code` | 有记录时，用于区分准备、启动、流式执行等阶段与错误类型 |
| `stack`、`error.stack` | Python 或 Node 异常的完整堆栈；不是每条记录都有 |

JSON 中的 `\n` 表示内容里的换行，一条多行堆栈仍只占日志文件的一行。界面展示的错误摘要可能被截短，定位根因时应看日志中的诊断内容。

<a name="correlation"></a>

## 用请求、会话和轮次 ID 串起记录

| 入口 | 常用关联字段 |
| --- | --- |
| REST / AG-UI | `requestId` 对应请求关联号，响应头可取 `X-Request-ID`；`threadId` 是会话，`runId` 是本轮运行 |
| A2A 审计 | `request_id`、`context_id`、`task_id`、`root_run_id`，分别定位请求、会话、Task 和宿主轮次；还有 `rpc_id`、`message_id` 等辅助字段 |

A2A 结构化审计使用下划线字段名，不能只按 REST 的字段名筛选。HTTP 成功也不一定意味着 A2A Task 成功，应同时查看 Task 状态和失败阶段。A2A 审计可能只有错误摘要和 `frames`，不一定附带完整堆栈；完整关联约定见 [可观测性 · A2A 调用关联](../../development/architecture/observability.md#a2a-correlation)。

拿到一个实际 ID 后，同时搜索当前文件和轮转备份：

```bash
lookup_id="your-request-thread-or-run-id"
rg -n -F -- "$lookup_id" "$agent_home"/runtime/logs/backend.log*
```

上例使用 `rg`；未安装时可用 `grep -n -F -- "$lookup_id" "$agent_home"/runtime/logs/backend.log*`。先用请求 ID 找失败，再用会话或轮次 ID 补齐上下文；没有 ID 时按失败时间、`component`、`stage` 和错误消息查找。跨文件命中按 `timestamp` 判断先后，不按文件排列顺序推断。

<a name="find-errors"></a>

## 查看异常堆栈

先查最初失败的位置，再看后续清理或取消记录。只有一条简短错误时，沿同一个 ID 找 `stack` 或 `error.stack`。若已安装 `jq`，可将 JSON 中的堆栈换行展开：

```bash
rg --no-filename --no-line-number --color never -F -- "$lookup_id" \
  "$agent_home"/runtime/logs/backend.log* | jq -r '.stack // .error.stack? // empty'
```

命令无输出只表示命中记录没有这两个堆栈字段，仍需查看原始记录里的 `message`、`stage`、`code` 或 A2A 的 `frames`。不要仅凭最后一条记录就认定根因。

<a name="rotation"></a>

## 轮转和保留范围

三个文件均按 `5_000_000` 字节阈值轮转，保留 3 个备份，如 `backend.log.1`、`.2`、`.3`。`.1` 是最近一次轮转，继续轮转会替换较早备份；当前文件和三个备份不是长期归档。文件权限为 `0600`。定位旧问题时先确认覆盖的时间范围，历史版本留下的日志不会自动迁移到新位置。

<a name="entry-points"></a>

## 不同启动入口的区别

| 入口 | 日志如何建立 |
| --- | --- |
| `dataagent serve`、`serve-a2a` | 自动配置统一的后端日志，准备配置前的启动失败也会尝试记录 |
| 正式 TUI、Web 启动入口 | 使用各自日志；启动器拉起时由启动器采集并写入，避免重复落盘 |
| Python SDK | 沿用调用方的 logging 配置，不自动创建 `backend.log`，也不自动捕获调用方异常 |

SDK 要写统一日志时，在 `prepare_runtime(...)` 之后、调用 Agent 之前执行 `from dataagent.host import configure_logging`，再调用 `configure_logging(runtime)`。它会替换 Python 根 logger 的已有 handlers，由宿主统一安排；完整调用示例见 [用 Python SDK 调用 Agent · 写入统一 backend.log](integrate/sdk.md#backend-log)。

<a name="levels-and-failures"></a>

## 级别和写入失败

后端控制台默认显示 INFO 及以上。需要看 DEBUG 时，设置 `DATAAGENT_CONSOLE_LOG_LEVEL=DEBUG` 再启动 Server，例如 `DATAAGENT_CONSOLE_LOG_LEVEL=DEBUG dataagent serve`。`backend.log` 和 `./deploy.sh logs` 仍显示 INFO 及以上。支持的取值见[命令与环境变量](../reference/cli-and-environment.md)。TUI 日志默认 INFO，级别由 TUI 自身管理。

后端无法初始化 `backend.log` 时会降级到格式化的 stderr。运行中写入失败会提示一次；Node 写入器也会在 stderr 提示 `unable to write ...log`，这不保证失败记录已经落盘。此时查看启动终端或进程管理器收集的 stderr，并检查目录可写性、权限和磁盘空间。

<a name="logs-and-traces"></a>

## 从日志转到轨迹和会话

配置校验、端口监听或其他进入图之前的失败可能只有日志，没有 Trace。进入运行后，先用日志定位请求与失败阶段，再查对应会话的[用执行轨迹对接评测框架](trace-evaluation.md)、[用 SQLite 检查会话记录](session-storage.md)和[查找会话产物与恢复会话](sessions-and-outputs.md)。A2A 的 `a2a.trace.saved` 还提供 `native_run_id` 与 `trace_file`；不能把 AG-UI `runId` 当作 Trace 文件名。

脱敏实现、完整审计事件和客户端上报边界见[可观测性](../../development/architecture/observability.md)。
