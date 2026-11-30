<a name="nl2sql-parent"></a>

# 比较各地区销售额并生成报告

让主 Agent 把查询交给 `nl2sql`，读取实际 CSV 后继续分析并生成 `regional-sales.md`。SQL 插件和五笔订单数据与[用自然语言查订单并导出 CSV](sqlite-tutorial.md)相同，区别是根 Agent 的任务编排和后续处理。

<a name="scenario"></a>

## 场景与任务分工

```text
TUI 的业务问题 → 主 Agent 规划
  → task 委派 nl2sql → 生成、校验、执行并保存 CSV
  → 主 Agent 读取 CSV、比较地区销售额、写 Markdown 报告
```

案例要证明实际发生委派与文件读取，不能用主 Agent 直接通过 shell 查 SQLite 来代替。预期汇总是 `north=4500`、`south=2300`、`east=800` 分，总额 `7600` 分。

<a name="prerequisites"></a>

## 先准备环境与公共数据

按[用自然语言查订单并导出 CSV · 准备环境](sqlite-tutorial.md#prepare-environment)准备依赖与根目录 `.env`。模型服务需支持工具调用。执行[选择案例并准备示例数据 · 不调用模型，先准备公共数据](scenarios.md#prepare-sample-data)，在同一终端保留 Home、数据库和 schema 三个变量。本例不依赖 SemanticLayer 或 MCP。

如果已经启动专用查询 Server，先停止它，再重新执行公共准备创建另一个 Home；不要恢复直接入口的旧 Checkpoint。

<a name="configuration"></a>

## 配置如何组织

完整配置见 [config.parent.yaml](../../../examples/sqlite-tutorial/config.parent.yaml)。与直接入口最关键的差异是 `dataagent.entry`：

```yaml
schema_version: 4
dataagent:
  model: primary
  entry: null
models:
  primary:
    provider: openai
    name: $env{LLM_MODEL}
    base_url: $env{LLM_BASE_URL}
    api_key: $env{LLM_API_KEY}
plugins:
  enabled: [nl2sql]
  config:
    nl2sql:
      model: primary
      database:
        db_id: orders
        dialect: sqlite
        engine: sqlite
        path: $env{DATAAGENT_TUTORIAL_SQLITE}
      nodes: [perceptor, generator, validator, reflector, executor, selector]
      perceptor:
        user_schema: $env{DATAAGENT_TUTORIAL_SCHEMA}
      generator:
        strategies: [prompt]
        num_workers: 1
        num_samples: 1
      validator:
        semantic_check: false
        db_explain: true
        read_only: true
      selector:
        shortcut: 1
```

| 配置 | 本案例取值与含义 | 省略时 |
| --- | --- | --- |
| `dataagent.entry` | `null`：创建主 Agent，由它选择子代理；改成 `nl2sql` 则直接运行编译型入口 | 创建主 Agent |
| `dataagent.model` | `primary`：主 Agent 使用的模型别名 | `primary` |
| `plugins.enabled` | `[nl2sql]`：加载插件声明与编译型子代理 | `[]`，不会因填写 `plugins.config` 自动启用 |
| `plugins.config.nl2sql.model` | `primary`：SQL 工作流使用的模型别名 | 必填，不自动沿用主 Agent 的别名 |
| `database` | 业务数据库身份、方言、引擎及连接；路径由公共数据准备步骤设置 | 该插件必需数据库声明 |
| `perceptor.user_schema` | 公共准备步骤生成的表结构文件，避免依赖外部元数据服务 | 需要按插件的元数据获取路径提供相应能力 |
| `nodes` | 表结构感知、候选生成、校验、反思、执行、最终选择的有序工作流 | 未写任何节点段时使用完整链；否则已配置的节点段必须构成连续前缀 |
| `generator.num_workers`、`num_samples` | 各为 `1`，减少示例的候选生成量 | 各为 `1` |
| `validator.semantic_check` | `false`：跳过模型语义校验，仍执行其他配置的检查 | `true` |
| `validator.db_explain`、`read_only` | 均为 `true`：启用数据库执行计划检查，限制只读 SQL | 分别为 `false`、`true` |
| `selector.shortcut` | `1`：允许一个一致执行结果触发快捷选择，减少选择阶段模型调用 | `-1`，关闭快捷选择 |
| `result_files` | 本例省略，执行结果仍写入 CSV | `true` |
| `model_call_budget` | 本例省略，限制每次 NL2SQL 任务的模型调用数 | `64` |

`models` 定义连接，`dataagent` 选择主 Agent 行为，`plugins.enabled` 决定加载哪些插件，`plugins.config.nl2sql` 决定 SQL 工作流的业务参数。启动时用 `--config` 显式选择这份配置；Home `config.yaml` 不会另行叠加。模型连接的环境引用与插件参数的合并规则见[配置加载顺序与覆盖规则 · 先确定读取哪些文件](configuration-merge.md#select-participating-files)。

<a name="run"></a>

<a name="server-and-tui"></a>

## 启动 Server、连接 TUI 并提问

在保留公共数据环境变量的同一个终端，从仓库根运行：

```bash
uv run --no-sync dataagent serve \
  --config examples/sqlite-tutorial/config.parent.yaml --env-file .env
```

YAML 未写 `server`，默认监听 `127.0.0.1:8790`。端口已占用时，复制这份 YAML 到独立 Home，设置空闲的 `server.port`，再把 `--config` 和客户端 URL 一起改到对应值。单独换 Home 不会换监听端口。

另开终端连接已启动的 Server，客户端准备见 [在终端使用 DataAgent · 连接已有 Server](tui.md#connect-server)：

```bash
npm run start:tui -- --runtime-url http://127.0.0.1:8790
```

此时不要同时向 TUI 传 `--config`、`--env-file`。在新会话发送：

```text
通过 task 委派 nl2sql 查询 orders，按 region 汇总 amount_cents。
列顺序为 region、total_cents，按 total_cents 降序、region 升序排列。
读取子代理生成的实际 CSV，比较各地区销售额并将分析保存为 regional-sales.md。
金额单位全程使用分；不要通过 shell 直接查库或自行写一份替代 CSV。
请给出实际 CSV 和报告的路径。
```

<a name="verify-outputs"></a>

## 核对当前会话的 CSV 和报告

用 TUI `/outputs` 与回复中的绝对路径查找真实文件。默认布局为：

```text
<home>/outputs/default/<thread>/
  nl2sql/<query_id>.csv
  nl2sql/<query_id>.meta.json
  regional-sales.md
```

这里的 `<thread>` 是当前 Server/TUI 会话的实际 ID，不是下面 SDK 示例固定使用的 `sqlite-parent-tutorial`。核对 CSV 为：

```csv
region,total_cents
north,4500
south,2300
east,800
```

相邻的 `.meta.json` 提供实际 SQL 和查询元数据。报告应基于这个 CSV，正确说明 `north` 最高、总额 `7600` 分。文件存在或报告非空都不能代替业务内容核对；自然语言可以使用不同表述。

<a name="inspect-delegation"></a>

## 查证主子协作、日志与轨迹

正式 Server 自动写 `<home>/runtime/logs/backend.log`。当前会话的 Trace 位于 `runtime/users/default/sessions/<thread>/traces/*.json`。用真实线程与关联 ID 定位，不使用 SDK 的固定目录。具体检索与字段见[查看日志并定位请求](logs.md)、[用执行轨迹对接评测框架](trace-evaluation.md)。

正常完成时根执行名为 `dataagent`，重点核对：

1. 主 Agent 的 `task` 调用选择 `nl2sql`，任务与地区汇总问题一致。
2. `nl2sql` / `nl2sql.workflow` 返回实际 SQL、结果信息和 CSV 路径，没有被忽略的 `error` 或 `result_file_error`。
3. 主 Agent 后续的 `read_file` 读取该 CSV，`write_file` 写出报告；输入输出与路径能对应。
4. CSV 数值正确；根 Span 为 OK 只代表执行状态，不能证明分析结果正确。

按 `traceId`、`spanId`、`parentSpanId` 连起调用，不按数组顺序推断。内部非 Agent 节点可能只记录时间；输入输出重点查模型与工具 Span。Server 使用持久化检查点，相关文件见[用 SQLite 检查会话记录](session-storage.md)。

<a name="troubleshooting"></a>

## 失败时先查什么

| 现象 | 先核对 |
| --- | --- |
| 数据库或 schema 不可用 | 是否执行公共准备、是否在同一终端保留变量、实际路径是否存在 |
| 没有 `task` 就返回答案 | `--config` 是否为 `config.parent.yaml`、`entry` 是否为空、模型是否支持工具调用 |
| CSV 与预期不同 | 子代理错误、实际 SQL、列名、排序和金额单位 |
| CSV 正确但没有报告 | 主 Agent 是否继续读文件，是否遇到写文件错误或调用限额 |
| 找不到日志或轨迹 | 当前 Server Home 和真实线程，是否在进入图之前失败 |

完整排查见[故障排查](troubleshooting.md)。保留所需产物与诊断后再清理临时目录。

<a name="sdk"></a>

<a name="sdk-verification"></a>

## 可选：用 SDK 快捷自动验证

如果只想自动完成并验证固定问题，保留以下独立脚本入口：

```bash
uv run --no-sync python examples/sqlite-tutorial/run_parent.py --env-file .env
```

脚本会另建临时数据和 Home，并实际运行模型、委派、CSV 读取和报告生成；它不是正常 Server/TUI 使用的数据准备前置步骤。脚本核对真实 CSV 的表头、排序和数值，并要求报告非空，成功打印 `Verified: 3 region totals` 和 `Verified: analysis report is nonempty`。报告的业务含义仍需人工核对。

SDK 固定线程为 `sqlite-parent-tutorial`，产物在它打印的 Home 下 `outputs/default/sqlite-parent-tutorial/`，并打印 SQL、CSV、元数据、报告和 Trace 路径。脚本沿用宿主的 Python 日志配置。如需写入 `backend.log`，见 [用 Python SDK 调用 Agent · 写入统一 backend.log](integrate/sdk.md#backend-log)。脚本未传入持久化 checkpointer。

找不到生成的文件？请看[查找会话产物与恢复会话](sessions-and-outputs.md)。
