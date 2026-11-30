# 查找 Home 目录与运行文件

Home 保存实例配置、个人扩展、默认产物和运行状态。查配置、找一轮运行的文件，或准备备份时，先确认对应进程使用的是哪个 Home。

<a name="locate-home"></a>

## 先确认 Home

默认位置是 `~/.dataagent`。在**启动进程的环境**中设置 `DATAAGENT_HOME` 可选择其他位置；相对路径按该进程的启动目录解析。不能通过 Home `.env` 或 `--env-file` 切换 Home。配置和环境文件分别由 `--config`、`--env-file` 选择，详见[配置模型并验证首次调用](configuration.md)。

后端、Web 和 TUI 分开运行时，Home 可以不同。连接远程后端的 TUI 只在本机写自己的日志，会话与轨迹应到后端机器查找；可用[REST API 参考 · 健康与身份](../reference/rest-api.md#health-and-identity)核对后端的 `home`。要同时运行多个独立后端，为它们选择不同的 Home 和监听端口。

<a name="home-layout"></a>

## 目录总览

下面是使用相关能力后可能出现的布局，**并非初始化后立即全部存在**。

```text
<home>/
  config.yaml
  .env
  .mcp.yaml
  skills/<name>/SKILL.md
  hooks/
  plugins/<id>/.plugin.yaml
  history_sql/                         按需：历史 SQL 语料
  outputs/<user>/<thread>/             默认会话产物
    artifacts/
      conversation_history/
      large_tool_results/
  runtime/
    backend.lock
    sessions.sqlite
    checkpoints.sqlite
    logs/
      backend.log
      web.log
      tui.log
    users/<user>/sessions/<thread>/traces/
      <native-root-run-id>.json
```

`dataagent serve`、`serve-a2a` 启动时会创建缺少的 `skills/`、`hooks/`、`plugins/`、`runtime/` 和配置模板，保留已有文件；显式指定 `--config` 时不创建 Home `config.yaml`。`history-sql` 命令不初始化整套模板。SDK 需用 `LaunchOptions(init_home=True)` 请求初始化。`.mcp.yaml` 由使用者提供；会话、日志和插件数据随后按需产生。

<a name="configuration-and-extensions"></a>

## 配置与扩展：需要时修改

| 位置 | 用途与写入方 | 什么时候查或改 |
| --- | --- | --- |
| `config.yaml` | 使用者维护的默认产品配置：模型、输入目录、服务监听和启用的插件 | 首次运行或调整实例。`--config` 替代这份文件，不与它叠加 |
| `.env` | 使用者维护的默认环境文件，提供模型名、地址、密钥等引用值 | 修改连接或凭据；`--env-file` 可选另一份文件，进程环境中的非空同名值优先 |
| `.mcp.yaml` | 使用者声明的 Home 级 MCP 连接 | 需要调用 MCP 工具时配置；见 [连接 MCP 服务](integrate/extensions/mcp.md) |
| `skills/<name>/SKILL.md` | 使用者安装的独立 Skill，供模型按需读取 | 添加或修改操作说明，不需要为独立 Skill 启用插件 |
| `hooks/` | 使用者放置的 Python Hook 源码 | 配合配置中的 `entrypoint` 登记；只放文件不会注册 |
| `plugins/<id>/.plugin.yaml` | 使用者安装的插件及其资源清单 | 安装后显式启用。包内插件和 `plugins.paths` 指向的插件不一定在 Home 中 |
| `history_sql/` | `dataagent history-sql` 下载器生成的 SQL 文件与 `.history_sql_manifest.json` | de-agent 历史 SQL 召回需要时准备；可配置到 Home 外，见[命令与环境变量 · dataagent history-sql](../reference/cli-and-environment.md#dataagent-history-sql) |

模型等基础设置通常需要重启；扩展能否在下一轮刷新，见[扩展生命周期](../../development/architecture/extension-lifecycle.md)。这里的配置文件与下面的运行记录用途不同，不通过改数据库来修改配置。

<a name="session-outputs"></a>

## 业务产物：按会话查看

| 位置 | 用途与写入方 | 什么时候查看 |
| --- | --- | --- |
| `outputs/<user>/<thread>/` | Agent、工具或插件生成的 CSV、SQL、报告等文件；`user` 默认是 `default`，`thread` 是会话 ID | 用 TUI `/outputs` 或产物接口查看；实际输出目录可由配置或 SDK 指到 Home 外 |
| `artifacts/` | 运行时在会话产物目录下管理的上下文辅助文件 | 诊断压缩或大结果卸载；它不是另一套完整聊天记录 |
| `artifacts/conversation_history/` | 上下文中间件按需卸载的历史消息文件 | 模型需要回读历史，或排查[上下文压缩机制](../../development/architecture/context-compression.md)时查看 |
| `artifacts/large_tool_results/` | 文件系统与上下文中间件卸载的较大工具返回内容 | 跟随消息中的路径查看完整内容；普通产物列表会跳过这处与历史卸载目录 |

会话绑定会记住实际输入和产物路径。恢复时沿用绑定；Checkpoint 可能引用卸载文件，因此不能把它们当可随意删除的缓存。目录选择与文件预览见[查找会话产物与恢复会话](sessions-and-outputs.md)，输入目录见[选择数据来源](inputs.md)。

<a name="runtime-files"></a>

## 运行状态：用于定位和恢复

| 位置 | 用途与写入方 | 什么时候查看 |
| --- | --- | --- |
| `runtime/backend.lock` | 后端启动时取得的同 Home 排他锁 | 排查重复启动。文件存在不代表进程仍在运行 |
| `runtime/sessions.sqlite` | 后端维护会话索引与轮次去重，后端和 SDK 登记输入、产物绑定 | 查会话归属、状态及恢复指针；它不保存每轮完整输入输出 |
| `runtime/checkpoints.sqlite` | 默认后端的 LangGraph checkpointer 保存消息、图状态与恢复位置 | 恢复对话或人工交互；SDK 使用调用方的 checkpointer，不保证生成这个文件 |
| `runtime/logs/backend.log` | 后端或拉起后端的启动器写入的运行诊断 | 启动、配置、模型或工具失败时先查 |
| `runtime/logs/web.log` | Web 进程或其启动器写入、采集的构建、进程与代理诊断 | 使用 Web 且遇到构建或连接问题时查；不使用 Web 时可能没有 |
| `runtime/logs/tui.log` | TUI 进程写入的客户端诊断 | 终端连接或显示异常时查，位置取 TUI 自己的 Home |
| `runtime/users/<user>/sessions/<thread>/traces/*.json` | tracer 在每次根执行结束时保存的 OTLP JSON | 看一次运行的 Agent、模型和工具步骤；文件名是原生根运行 ID，不是 AG-UI `runId` |

SQLite 的表与消息读取方式见[用 SQLite 检查会话记录](session-storage.md)。日志格式与轮转见[查看日志并定位请求](logs.md)，故障入口见[故障排查](troubleshooting.md)，轨迹字段见[用执行轨迹对接评测框架](trace-evaluation.md)。

Linux 受管部署还在**仓库** `storage/run/` 保存 `deployment.json` 和 `datagallery.pid`；它们属于部署进程管理，不在 Home 目录树中。用 `./deploy.sh status` 检查，详见[Linux 一键部署](deploy-source-linux.md)。

<a name="backup-and-cleanup"></a>

## 备份与清理边界

数据库、日志和轨迹由运行时维护。查看会话消息优先用[REST API 参考 · 读取会话](../reference/rest-api.md#session-detail)，不要直接编辑数据库行或把 Checkpoint 当作聊天记录完整导出。

SQLite 使用 WAL 时，同目录可能出现 `*.sqlite-wal` 与 `*.sqlite-shm`：前者可包含尚未合入主库的已提交数据，后者协助并发访问。它们由 SQLite 管理，运行中只复制主库文件不能保证备份完整。

两份 SQLite 也不是同一个跨库事务。要备份可恢复的会话，先停止对应后端并确认 SDK 等其他写入方已停写，再协调保存两库、绑定的产物与需要的输入文件；在线备份须用支持 SQLite 快照的方式，并另外协调跨库业务一致性。保留原路径引用与配置，具体操作边界见[用 SQLite 检查会话记录](session-storage.md)。

清理旧产物前先确认是否仍需恢复对应会话，清理日志与轨迹前先完成归档；仅保留数据库不能补回已删除的业务文件。目录定位和初始化的实现约定见[路径解析与会话绑定](../../development/architecture/home-layout.md)。
