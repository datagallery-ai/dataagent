<a name="sqlite-csv"></a>

<a name="nl2sql-direct"></a>

# 用自然语言查订单并导出 CSV

用自然语言汇总订单的地区销售额，让 DataAgent 生成 SQL、执行查询并保存 CSV。本篇按正常 Server/TUI 使用流程运行；查数后还要读文件、分析和写报告时，使用[比较各地区销售额并生成报告](nl2sql-parent.md)。

<a name="execution-path"></a>

## 执行路径

```text
TUI 提问 → Server 的 NL2SQL 编译型入口
  → 表结构感知、SQL 生成、校验与必要的修正、执行、结果选择
  → 查询结果 JSON、CSV 与元数据文件
```

`dataagent.entry: nl2sql` 直接运行已启用插件的编译型工作流，没有负责规划与总结的根 Agent，也不通过 `task` 委派。节点访问顺序由插件路由决定，不保证每轮都完整经过所有节点。本例直接提供本地表结构，不需要 SemanticLayer。

<a name="_1"></a>

<a name="prepare-environment"></a>

## 准备环境

在源码仓库根目录操作。按[完成第一次提问](../quick-start.md)或[手动源码部署](deploy-source-manual.md)准备 Python、uv 和已构建的 TUI；首次准备 Python 环境可以运行：

```bash
uv sync --python 3.12
```

在仓库根 `.env` 中提供模型连接：

```dotenv
LLM_MODEL=your-model-name
LLM_BASE_URL=https://your-openai-compatible-host/v1
LLM_API_KEY=replace-with-your-key
```

后面的 `--env-file .env` 选择此文件，启动进程中非空同名变量优先；已有三个模型变量时可省略该参数。字段含义见[配置模型并验证首次调用 · 配好第一个模型](configuration.md#minimum-model)。

<a name="sample-data"></a>

## 先准备公共数据

执行[选择案例并准备示例数据 · 不调用模型，先准备公共数据](scenarios.md#prepare-sample-data)。它只用 Python 标准库创建五笔订单和 schema，不调用模型。完成后在同一个终端保留 `DATAAGENT_HOME`、`DATAAGENT_TUTORIAL_SQLITE`、`DATAAGENT_TUTORIAL_SCHEMA`，继续下方配置和启动步骤。

目标查询是按地区汇总 `amount_cents`，列顺序为 `region`、`total_cents`，按总额降序、地区名升序排列。参考 SQL：

```sql
SELECT region, SUM(amount_cents) AS total_cents
FROM orders
GROUP BY region
ORDER BY total_cents DESC, region ASC;
```

金额单位为分。模型可以生成等价 SQL，最终按实际 CSV 验证，不按 SQL 字符串是否完全相同判断。

<a name="configuration"></a>

## 关键配置怎么配合

完整可运行文件是 [config.example.yaml](../../../examples/sqlite-tutorial/config.example.yaml)。不必把所有产品字段都写进 YAML，关键设置如下：

| 配置 | 本例取值与含义 |
| --- | --- |
| `schema_version` | `4`，产品 YAML 版本 |
| `dataagent.model` | `primary`，宿主默认模型别名；不负责选择执行模式 |
| `dataagent.entry` | `nl2sql`，直接运行编译型入口 |
| `models.primary` | OpenAI 兼容模型名称、地址和密钥，从有效环境解析 |
| `plugins.enabled` | `[nl2sql]`，启用随包安装的 NL2SQL 插件 |
| `plugins.config.nl2sql.model` | `primary`，插件内部节点使用的模型别名 |
| `plugins.config.nl2sql.database` | `db_id: orders` 标识业务库，`dialect: sqlite` 决定 SQL 方言，`engine: sqlite` 决定连接实现，`path` 引用公共准备步骤创建的数据库 |
| `plugins.config.nl2sql.nodes` | 显式选择 `perceptor, generator, validator, reflector, executor, selector` 工作流，失败时按其路由处理 |
| `perceptor.user_schema` | 以下节点字段均位于 `plugins.config.nl2sql` 下。此字段引用公共准备步骤写出的 schema 文件，本例不依赖语义服务取 schema |
| `generator` | `strategies: [prompt]`、`num_workers: 1`、`num_samples: 1`，用一条生成策略和一个样本减少入门开销 |
| `validator` | `semantic_check: false` 跳过模型语义打分；`db_explain: true` 让 SQLite 检查查询；`read_only: true` 启用只读 SQL 检查 |
| `selector.shortcut` | `1`，有效执行结果达到一票即可直接选择；本例只有一个候选，无需额外模型选择 |
| `result_files` | 本例省略，使用插件默认 `true`，成功取数后写 CSV 和元数据文件 |

公共准备步骤已导出 `DATAAGENT_TUTORIAL_SQLITE`、`DATAAGENT_TUTORIAL_SCHEMA`；启动 Server 的终端应保留这两个变量。

后面的 `--config` 显式选择这份产品 YAML，它**替代**Home 的 `config.yaml`，两份不叠加。启用的插件可提供默认参数，再由 `plugins.config.<id>` 中明确写出的值覆盖；当前 `nl2sql` 没有声明 `defaults_file`，省略的 `result_files` 等值来自插件实现。不要套用旧版“主子 YAML 非空字段回填”规则，详细规则见[配置模型并验证首次调用 · 配置合并与优先级](configuration.md#优先级)。

<a name="_2"></a>

<a name="run-task"></a>

<a name="server-and-tui"></a>

## 启动 Server、连接 TUI 并提问

在保留公共数据变量的同一个终端，从仓库根启动：

```bash
uv run --no-sync dataagent serve \
  --config examples/sqlite-tutorial/config.example.yaml --env-file .env
```

这份 YAML 未写 `server`，默认监听 `127.0.0.1:8790`。端口已占用时，把 YAML 复制到独立 Home、配置其中的 `server.port`，并让 `--config` 和下面的客户端地址指向对应文件、端口。不要用另一种图的旧线程恢复；切换入口要重启并使用新会话。

另开终端连接已有 Server，客户端依赖与构建见 [在终端使用 DataAgent · 连接已有 Server](tui.md#connect-server)：

```bash
npm run start:tui -- --runtime-url http://127.0.0.1:8790
```

这里不再同时向 TUI 传 `--config` 或 `--env-file`。在新会话发送：

```text
查询 orders，按 region 汇总 amount_cents。
返回两列 region、total_cents，按 total_cents 降序、region 升序排列。
金额单位使用分，请给出 SQL 和实际 CSV 路径。
```

<a name="_3"></a>

<a name="verify-result"></a>

## 核对当前会话的 CSV 与结果 JSON

最终回复包含查询结果 JSON。先检查 `error` 为空，再检查 `sql`、`columns`、`rows_preview`、`row_count`、`total_known` 和 `truncated`。`result_file` 是实际 CSV 路径，`query_id` 是查询标识；`result_file_error` 表示文件写入失败，不能因 SQL 成功而忽略。

用 TUI `/outputs` 和返回路径找到当前会话产物。默认布局为：

```text
<home>/outputs/default/<thread>/nl2sql/
  <query_id>.csv
  <query_id>.meta.json
```

`<thread>` 是本次服务端会话 ID，不是下面可选 SDK 脚本的 `sqlite-tutorial`。实际 CSV 应为：

```csv
region,total_cents
north,4500
south,2300
east,800
```

相邻的 `.meta.json` 保存问题、SQL、数据库标识、执行时间、列、行数和截断标记。插件默认不单独生成 `.sql` 文件。大结果时预览可能只是部分行，应读取实际 CSV 并检查截断标记。

<a name="logs-and-traces"></a>

## 查看本轮日志与轨迹

正式 Server 自动写 `<home>/runtime/logs/backend.log`。在启动 Server 的终端，用当前会话 ID 替换示例值：

```bash
thread_id='replace-with-current-thread-id'
tail -n 100 "$DATAAGENT_HOME/runtime/logs/backend.log"
find "$DATAAGENT_HOME/runtime/users/default/sessions/$thread_id/traces" \
  -maxdepth 1 -type f -name '*.json' -print
```

Trace 文件名来自原生根运行 ID，不是线程名或 CSV 的 `query_id`。本例根执行名为 `nl2sql`，沿 `nl2sql.workflow` 看生成、校验、执行及模型调用，没有主代理的 `task` 委派。按 `traceId`、`spanId`、`parentSpanId` 关联，不按数组位置推断。详见[查看日志并定位请求](logs.md)、[用执行轨迹对接评测框架](trace-evaluation.md)。

Server 会创建会话索引和持久化检查点；两个数据库的位置见[用 SQLite 检查会话记录](session-storage.md)。

<a name="troubleshooting"></a>

## 常见问题

- 数据库或 schema 不存在：确认已执行公共准备，并在持有其环境变量的同一终端启动 Server。
- 模型连接失败：检查模型地址、名称、密钥及非空进程环境对 `.env` 的覆盖。
- 提示缺少语义服务：确认使用这份配置的 `perceptor.user_schema`，文件非空可读。
- CSV 不正确：核对聚合字段、输出别名、排序、错误字段和截断标记。
- 日志或 Trace 缺失：确认查的是当前 Server Home 和实际线程；进入图前失败可能没有 Trace。

保留需要的产物和诊断后再清理临时目录。完整排障见[故障排查](troubleshooting.md)。

<a name="sdk-verification"></a>

## 可选：用 SDK 快捷自动验证

只想自动验证固定问题时，原命令仍可使用：

```bash
uv run --no-sync python examples/sqlite-tutorial/run.py --env-file .env
```

它会自行准备另一套临时数据和 Home，并实际调用模型；不需要先运行 Server，也不是前面 Server/TUI 流程的数据准备前置步骤。脚本读取实际 CSV 逐行验证，成功打印 `Verified: 3 region totals`，并打印 Home、配置、产物和 Trace 路径。

该 SDK 脚本使用固定线程 `sqlite-tutorial`，默认产物在它自己打印的 Home 下 `outputs/default/sqlite-tutorial/nl2sql/`。脚本沿用宿主的 Python 日志配置。如需写入 `backend.log`，见 [用 Python SDK 调用 Agent · 写入统一 backend.log](integrate/sdk.md#backend-log)。脚本未传入持久化 checkpointer，文件归属以本次脚本打印的 Home 和线程为准。

找不到生成的文件？请看[查找会话产物与恢复会话](sessions-and-outputs.md)。
