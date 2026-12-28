# ask-metrics builtin plugin

把一个自然语言指标问题交给语义层（semantic-service）编译成 SQL 并执行的插件。插件以两种
方式接入主 Agent：

- **子代理**（默认途径）：一次任务里完成意图拆分、SQL 编译和执行。
- **分步工具**：`understand_metrics`、`compile_metrics`、`execute_metrics` 三个工具，只在需要
  检查或修改查询条件时由主 Agent 逐步调用，见「分步工具」。

插件内不调用模型，也不生成 SQL：意图拆分和 SQL 编译由语义层完成。子代理使用
`POST metrics/query/retrieve`：问题中的每个子问题都编译成功时算命中，插件执行
这些 SQL、组装结果并写会话结果文件，处理方式与 `nl2sql` 子代理一致；其余情况子代理都不执行
SQL，把语义层的响应返回给主 Agent，由主 Agent 决定下一步。

子代理以 `kind="compiled"` SubAgent 形式接入：宿主编译插件时调用工厂
`subagents/ask_metrics.py:build_subagent`，注入 `ask-metrics/.plugin.yaml params` 参数和
宿主持有的语义层客户端（根配置 `semantic` 段，经 `services.semantic_client` 注入）。
数据库连接来自 Agent 配置。设计说明见 [docs/design.md](docs/design.md)。

## 结构

```
ask-metrics/                   插件根
├── .plugin.yaml               插件清单（id=ask-metrics，声明分步工具、子代理与主代理路由提示）
├── prompts/routing.md         注入主代理系统提示：指标类问题先调用 ask-metrics 子代理，
│                              需要检查或修改查询条件时才用分步工具；不搜文件、不用 shell
│                              查它配置的库
├── tools/                     主 Agent 的分步工具，一个工具一个文件，不带 __init__.py
│   ├── understand_metrics.py  understand_metrics（意图理解）
│   ├── compile_metrics.py     compile_metrics（查询编译）及入参模型 QueryToCompile
│   └── execute_metrics.py     execute_metrics（SQL 执行）及入参模型 StatementToRun
├── subagents/
│   ├── ask-metrics.yaml       SubAgentSpec（kind=compiled，指向工厂与描述文件）
│   ├── ask-metrics.description.md 子代理描述（主代理在 task 工具中看到的契约）
│   └── ask_metrics.py         build_subagent 工厂：参数校验、语义客户端注入、
│                              任务协议适配（messages→question，JSON AIMessage 出参）、
│                              before_run/after_run Hook、会话结果文件、
│                              向描述追加已绑定数据库摘要（db_id/dialect/engine，不含连接参数）
├── docs/design.md             设计文档
└── ask_metrics/               Python 包
    ├── config.py              AskMetricsConfig（ask-metrics/.plugin.yaml params 参数校验）
    ├── dialects.py            方言映射，以及每种执行引擎能运行的方言
    ├── settings.py            分步工具共用的部分：从运行时读取插件参数和语义层客户端，
    │                          把异常转成 {error, source, component}
    ├── intent.py              调用语义层 understand，校验响应（分步工具的意图理解）
    ├── compile.py             调用语义层 compile，内联绑定参数（分步工具的查询编译）
    ├── retrieve.py            调用语义层 retrieve，校验响应，得出命中、未命中或请求失败；
    │                          三个接口共用的响应读取和错误构造也在这里
    ├── bind.py                绑定参数内联和结构校验
    ├── executor.py            入参检查、只读检查、执行、截断判定、预览（子代理与
    │                              execute_metrics 共用）
    ├── result_file.py         CSV 和 meta 写入
    ├── payload.py             回复组装、after_run 结果校验
    └── constants.py
```

## 启用与调用

ask-metrics 随 DataAgent 安装在 `dataagent/plugins/ask-metrics/`。

1. 在 Agent 配置中填写根级 `semantic` 段。宿主据此创建语义层客户端并注入插件；
   没有这一段时，启用 ask-metrics 会在装配时报配置错误。
2. `plugins.enabled` 加入 `ask-metrics`。
3. 业务参数写入本插件 `.plugin.yaml` 的顶层 `params`（见下）。
4. 主代理通过 `task` 工具把一个完整的指标问题委派给子代理 `ask-metrics`，
   子代理返回一条 JSON `AIMessage`（见「回复」）。
5. 子代理描述末尾带有已绑定数据库摘要（`db_id`、`dialect`、`engine`，不含连接参数）。
   连接是否正常只由实际查询结果说明。

### 主代理提示放在哪里

主代理从五处读到 ask-metrics 的说明：

| 位置 | 何时可见 | 内容 |
| --- | --- | --- |
| `subagents/ask-metrics.description.md` + 数据库摘要 | `task` 工具描述，常驻 | 任务怎么写（一个完整的问题、保留用户原词、不写 SQL）、回复怎么读、`result_file` 的用途、已绑定哪个库 |
| `tools/*.py` 里三个工具的文档字符串 | 各工具的描述，常驻 | 何时用分步工具、每个工具的入参和回复怎么读 |
| 回复里的 `missed`、`compiled`、`error` | 只在未命中时 | 哪些子问题没有编译、原因是什么 |
| 回复里的 `rows_note` | 只在预览不完整时 | 缺多少行、其余行在哪里 |
| `prompts/routing.md` | 根系统提示，常驻 | 指标类问题先调用 ask-metrics 子代理，需要检查或修改查询条件时才用分步工具；不搜文件、不用 shell 查它配置的库 |

这几处都写英文，与主代理系统提示保持一致。

### 命中与未命中

下表是子代理的规则；分步工具按条目执行，见「分步工具」。

| 情况 | 语义层响应 | `hit` | 是否执行 SQL |
| --- | --- | --- | --- |
| 全部编译 | `compiledQueries` 至少一条，`missedQueries` 是空数组 | `true` | 按顺序执行全部 |
| 部分编译 | `compiledQueries` 和 `missedQueries` 都非空 | `false` | 不执行 |
| 全部未编译 | `compiledQueries` 是空数组（或省略），`missedQueries` 列出每个未编译的子问题 | `false` | 不执行 |
| 请求失败 | HTTP 4xx/5xx、超时、连接错误，或响应不符合约定 | `false` | 不执行，`error` 说明原因 |

- 命中需要语义层**明确**返回空的 `missedQueries`。这个字段缺失或为 `null` 时，无法确认
  所有子问题都已编译，按「响应不符合约定」处理：不执行 SQL，`error` 指出该字段。
- `compiledQueries` 和 `missedQueries` 同时为空（包括 `compiledQueries` 省略）时也按
  「响应不符合约定」处理。语义层约定每个子问题必然出现在两者之一，这样的回复没有说明
  任何一个子问题的结果；插件不执行 SQL，`error` 写明两个字段同时为空。
- 部分编译时回复带 `compiled`（已编译子问题的原文）和 `missed`（未编译的子问题和原因），
  两者都不会执行。主 Agent 可以把 `compiled` 中的某个子问题原文单独再派发给
  `ask-metrics`，也可以改写问题或询问用户；需要检查或修改查询条件时可以改用分步工具。

### 回复

每次回复都带 `hit`、`question`、`error` 三个字段。

命中时：

```json
{
  "hit": true,
  "question": "各区域的订单收入",
  "dialect": "sqlite",
  "results": [
    {
      "question": "各区域的订单收入",
      "sql": "SELECT region, SUM(amount) AS revenue FROM orders GROUP BY region LIMIT 10 OFFSET 0",
      "columns": ["region", "revenue"],
      "rows_preview": [
        ["华南", 4500.0],
        ["华东", 4200.0],
        ["华北", 3900.0],
        ["西南", 2100.0],
        ["华中", 1800.0]
      ],
      "row_count": 8,
      "total_known": true,
      "truncated": false,
      "issues": [],
      "error": null,
      "executed": true,
      "query_id": "20261210-101010-a1b2c3",
      "result_file": "<session>/outputs/ask-metrics/20261210-101010-a1b2c3.csv",
      "rows_note": "The result has 8 rows; rows_preview holds the first 5. All 8 fetched rows are in result_file (CSV). Read that file for the full data; do not dispatch the question again."
    }
  ],
  "error": null
}
```

`results` 的每个条目对应一个子问题，顺序与语义层返回的顺序相同：

| 字段 | 说明 |
| --- | --- |
| `question` | 这个子问题的原文，来自 `compiledQueries[].question` |
| `sql` | 实际执行的 SQL，绑定参数已经写成字面量。参数无法内联时是语义层编译出的原始 SQL；只读检查未通过或数据库报错时仍是内联后的 SQL |
| `columns`、`rows_preview`、`row_count` | 结果列、预览行、已取行数。没有取到结果时 `columns` 为 `null`，`rows_preview` 为空，`row_count` 为 0 |
| `total_known`、`truncated` | 已取行是否是全部结果、取数是否被 `limit` 截断 |
| `issues` | 语义层的编译告警，来自 `compiledQueries[].warnings` |
| `executed` | 是否取到了结果 |
| `error` | 这条 SQL 没有执行成功时的原因，成功时为 `null` |
| `query_id`、`result_file` | 写了结果文件时才有 |
| `result_file_error` | 结果文件写入失败时才有，此时不带 `query_id` 和 `result_file` |
| `rows_note` | 预览不是完整结果时才有，说明其余行在哪里 |

`hit` 为 `true` 只说明全部子问题都编译成功，不表示每条 SQL 都取到了数据。没有执行成功的
条目是 `executed: false`，带 `error`，没有 `result_file`。主代理只使用 `executed` 为 `true`
的条目的数据。

与 `nl2sql` 的回复相比：没有 `confidence`，多了 `executed`；一个任务可以有多个结果，
所以它们放在 `results` 列表里。

未命中时：

```json
{
  "hit": false,
  "question": "上月的库存周转率和毛利率各是多少",
  "compiled": ["上月库存周转率"],
  "missed": [
    {"question": "上月毛利率", "stage": "COMPILE", "reason": "unknown metric: gross_margin"}
  ],
  "error": null
}
```

| 字段 | 说明 |
| --- | --- |
| `compiled` | 已编译的子问题原文列表 |
| `missed` | 未编译的子问题：`question`、`stage`（`INTENT` 或 `COMPILE`）和 `reason` |
| `error` | 请求本身失败时才有值，此时 `compiled` 和 `missed` 都是空数组，并附带 `source` 和 `component` |

`hit` 为 `false` 时没有任何 SQL 被执行。主 Agent 读取 `missed`、`compiled` 和 `error`，
决定改写后重新派发、询问用户，还是改派 `nl2sql`（启用时）。

### 作为 Agent 入口

设置 `dataagent.entry` 为 `ask-metrics` 时，不再经主代理的 `task` 工具委派，用户消息直接
进入这个子代理，回复仍是一条 JSON `AIMessage`，结果文件写到当前会话的 `outputs/ask-metrics/`。

```yaml
dataagent:
  entry: ask-metrics
```

入口图没有主 Agent，也不调用 Agent 配置里的模型；`prompts/routing.md`、子代理描述和分步
工具都不被使用。`hit` 为 `false` 时没有主 Agent 决定下一步，回复原样交给调用方。
请用 `ainvoke` / `astream`；`run_task` 是 async，同步 `invoke` 可能失败。
入口模式的其余限制见 [子代理 · 入口模式](../../../docs/zh/reference/2.6-Subagents.md#entry-mode)。

## 分步工具

子代理一次任务完成全部步骤，是默认途径。只有在编译之前必须检查或修改查询条件时（例如先看
语义层把问题拆成了哪些子问题、各自的 QueryRequest 是什么，再调整过滤条件或指标），主 Agent
才逐步调用三个工具。这条规则写在 `prompts/routing.md` 里。三个工具随插件启用出现在主 Agent
的工具列表中，名称是 `ask-metrics__<工具名>`。

| 步骤 | 工具 | 调用的语义层接口 | 入参 | 回复 |
| --- | --- | --- | --- | --- |
| 意图理解 | `understand_metrics` | `POST metrics/query/understand` | `question`：一个完整的问题 | `question`、`queries`（每个子问题的 `question`、`note`、`request`）、`missed`（未能转成 QueryRequest 的子问题和原因）、`error` |
| 查询编译 | `compile_metrics` | `POST metrics/query/compile` | `queries`：QueryRequest 列表，每项可带 `question`、`note` 标注 | `dialect`、`compiled`（每项的 `sql`，或 `error`；另带供参照的 `bind_params`、`column_lineage`、`warnings`）、`error` |
| SQL 执行 | `execute_metrics` | 不调用语义层 | `queries`：SQL 列表，每项可带 `question` 标注 | `dialect`、`results`（条目字段与子代理回复的 `results` 相同）、`error` |

每一步的输出就是下一步的入参：`understand_metrics` 的 `queries` 交给 `compile_metrics`
（需要时先改某个 `request`），`compile_metrics` 的 `compiled` 原样交给 `execute_metrics`。

- **意图理解不编译 SQL**。语义层返回的 `request` 不带 `dataSource.dialect`，由查询编译补上。
  响应不符合约定时（`missedQueries` 缺失，或 `queries` 与 `missedQueries` 同时为空）回复
  `error`，判定规则与子代理的检索相同。
- **查询编译不执行 SQL**。每条 QueryRequest 都写上配置的 `database.dialect`。`request` 自带的
  `dataSource.dialect` 与配置一致时被替换为配置值；是另一种方言时这一项的 `sql` 为 `null` 并带
  `error`（`component: ask-metrics`），其余项照常编译。编译得到的 SQL 在这一步完成绑定参数
  内联，返回的 `sql` 可以直接执行；参数无法写入时这一项同样以 `error` 报告。
- **SQL 执行只接收 SQL 文本**，不接收绑定参数。每条语句交给 Data Gateway 之前检查：非空、
  不超过 64000 个字符、不含 `?` 占位符、通过只读检查。没有通过的条目 `executed` 为 `false`
  并带 `error`，其余语句照常执行。`compiled` 里 `sql` 为 `null` 的条目（没有编译成功）也报告
  为未执行。Data Gateway 自身失败（MCP 连接或结果格式错误）时整次调用回复 `error`，
  与子代理一致。
- **工具之间不保存状态**，只通过入参和出参衔接。每个工具调用时读取插件参数和宿主注入的
  语义层客户端；参数无效或没有配置 `semantic` 时回复 `error`（`source: config`）。工具不向
  主 Agent 抛出异常，错误都写在回复的 `error`、`source`、`component` 里，文字经过脱敏。
- **`execute_metrics` 原样执行收到的只读 SQL**，无法核对它是否与编译结果一致。路由提示要求
  主 Agent 原样传递编译得到的 SQL，改动时告知用户；实际执行的 SQL 记录在回复和结果文件的
  meta 里。

与子代理相比，分步工具有以下差别：

| | 子代理 | 分步工具 |
| --- | --- | --- |
| 执行条件 | 每个子问题都编译成功才执行，否则不执行任何 SQL | 每条语句单独判断；没有编译成功或没有通过检查的条目不执行，其余执行 |
| `run_hooks` | `before_run`、`after_run` 生效 | 不经过 Hook |
| `results` 条目的 `issues` | 语义层的编译告警和意图提示 | 恒为空数组；编译告警在 `compile_metrics` 回复的 `warnings` 里，意图提示在 `understand_metrics` 回复的 `note` 里 |
| 结果文件 meta 的 `question` | 任务问题 | 空字符串，工具不知道任务问题 |
| 结果文件 meta 的 `bind_params` | 语义层返回的绑定参数 | 空数组，参数已经写入 SQL |

## 执行

命中的子问题按顺序执行；直连引擎（`sqlite`、`mysql`、`gaussvector`）共用一个数据库连接，
`mcp` 引擎为每条 SQL 建立一次调用。

- **绑定参数内联**：语义层返回的 SQL 用 `?` 占位，参数放在 `bindParams` 里。Data Gateway
  只接受 SQL 文本，所以子代理在执行前把每个参数转义后写成字面量放回 SQL（分步工具在查询
  编译时完成这一步，见「分步工具」）。字符串按目标方言
  转义（单引号写成两个单引号；MySQL、ClickHouse、StarRocks 另外转义反斜杠），整数和小数
  写成数字，布尔写成 `TRUE`/`FALSE`。其他类型的参数（含 `null`）使这个子问题不执行。
- **结构校验**：只有字符串、引号标识符和注释之外的 `?` 是占位符。占位符数量必须等于参数
  数量，内联后的 SQL 分词结果必须与原 SQL 一致（只是占位符换成了字面量），否则这个子问题
  不执行。
- **只读检查**：内联后的 SQL 还要通过 Data Gateway 的 `check_read_only_sql`，只允许单条
  只读 `SELECT`。检查不通过或检查本身出错时都不执行。
- **一条失败不影响其他子问题**：参数无法内联、只读检查不通过或数据库报错，只影响这个
  子问题：它的条目是 `executed: false` 并带 `error`，其余子问题照常执行。
- **分步工具多三项入参检查**：`execute_metrics` 收到的 SQL 由主 Agent 转写，所以还要求非空、
  不超过 64000 个字符、不含 `?` 占位符，不满足的条目不交给 Data Gateway。子代理的 SQL 来自
  语义层，只要求非空。
- **执行服务失败会终止任务**：MCP 连接、初始化或结果格式错误时，没有一条 SQL 能在这个
  连接上运行，整个任务回复 `hit: false` 加 `error`（`source: tool`、
  `component: ask-metrics`），与 `nl2sql` 的处理一致。
- **取行与预览**：引擎最多取 `limit + 1` 行，多出的一行只用来判定截断。`row_count` 是保留
  的行数；`truncated` 为 `true` 表示结果被截断，此时 `total_known` 为 `false`。
  `preview_limit` 限制 `rows_preview` 的行数；预览里超过 500 字符的单元格被截断并以 `...`
  结尾，结果文件保留原值。
- **错误脱敏**：语义层返回的错误信息和 Hook 抛出的异常经过宿主的脱敏处理后才写入回复。

## 会话结果文件

每条取到结果的 SQL 写一对文件，格式与 `nl2sql` 相同：

```
<session>/outputs/ask-metrics/
├── <query_id>.csv         表头 + 全部已取行（UTF-8，NULL 写为空串）
└── <query_id>.meta.json   query_id、question、sub_question、sql、bind_params、
                           db_id/dialect/engine、executed_at、columns、row_count、
                           total_known、truncated、file
```

- `question` 是任务问题，`sub_question` 是这条 SQL 对应的子问题。一个任务有多个子问题时
  各写一对文件。`execute_metrics` 写的文件不知道任务问题：`question` 是空字符串，
  `sub_question` 是该条目带的 `question` 标注，`bind_params` 是空数组。
- 回复里的 `result_file` 是 CSV 的绝对路径。主代理在后续轮次对「刚刚的数据」做计算时
  读取它，不抄对话里的行，也不重新查询；文件是执行当时的快照。
- 输出目录由宿主经 `services.outputs_dir` 传入；没有会话（`outputs_dir` 为空）或
  `result_files: false` 时不写文件，回复不含 `query_id` 和 `result_file`。
- 没有取到结果的 SQL 不写文件。写入失败不影响查询结果，回复带 `result_file_error`。
- 文件随会话目录保留和删除；meta 不含连接参数，但 CSV 含查询到的业务数据。
  可用 `result_files: false` 关闭文件输出，用 `limit` 限制取行数。

## 配置

主配置使用 schema_version 5，只选择插件；业务参数写在 `ask-metrics/.plugin.yaml` 的顶层 `params`。
语义层服务在根级 `semantic` 段配置，由宿主创建客户端并注入，不属于本插件参数：

```yaml
schema_version: 5
models:
  primary:
    provider: openai
    name: $env{LLM_MODEL}
    base_url: $env{LLM_BASE_URL}
    api_key: $env{LLM_API_KEY}
semantic:
  base_url: http://semantic-service
  # 一次检索请求包含语义层内部的一次模型调用，建议调大；默认值是 30
  timeout_seconds: 120
plugins:
  enabled:
  - ask-metrics
```

修改本插件现有清单的 `params`，保留其他声明：

```yaml
params:
  database:
    db_id: mydb
    dialect: sqlite
    path: /data/app.db
  business_context: 销量 = 已支付订单数
```

可复制的产品配置是 [examples/ask-metrics.yaml](../../../examples/ask-metrics.yaml)。内置清单通过 `$env{ASK_METRICS_DATABASE_PATH}` 读取 SQLite 路径；其他数据库连接请直接修改该清单。

| 参数 | 说明 |
| --- | --- |
| `database.dialect` | 必填。语义层编译 SQL 使用的方言，也是内联转义和只读检查使用的方言。取值见下表，大小写不敏感 |
| `database.engine` | 执行引擎，可选。`sqlite`、`mysql`、`gaussvector`、`mcp`；省略时取方言的默认引擎（见下表） |
| `database.db_id` | 可选。只用于子代理描述和结果文件的 meta，不参与连接 |
| `database.*`（其余键） | 引擎连接参数，写法与 `nl2sql` 相同，例如 sqlite 的 `path`、mysql 的 `host/port/user/password/database` |
| `business_context` | 可选。随每次请求发给语义层的业务口径说明，最多 4000 字符；首尾空白会被去掉，全是空白时视为未设置 |
| `limit` | 每条 SQL 的取行上限，默认 10000；`-1` 或非负整数，`-1` 表示不限制 |
| `preview_limit` | `rows_preview` 的行数上限，默认 5；`-1` 或非负整数，`-1` 表示预览全部已取行 |
| `result_files` | 是否为每条成功执行的 SQL 写会话结果文件（默认 `true`，见上文） |

插件不调用模型，所以没有 `model` 参数；写了 `model` 或其他未知参数会在装配 Agent 时报错。

### 方言与引擎

| `database.dialect` | 发给语义层的 `dialect` | 默认引擎 | 需要的依赖 |
| --- | --- | --- | --- |
| `sqlite` | `SQLITE` | `sqlite` | Python 标准库 |
| `mysql` | `MYSQL` | `mysql` | `pymysql` |
| `postgres`（别名 `pg`） | `POSTGRESQL` | `gaussvector` | `psycopg2` |
| `gaussdb`（别名 `gauss`、`dws`） | `GAUSSDB` | `gaussvector` | `psycopg2` |
| `clickhouse` | `CLICKHOUSE` | 无，必须填写 `database.engine` | — |
| `trino` | `TRINO` | 无，必须填写 `database.engine` | — |
| `starrocks` | `STARROCKS` | 无，必须填写 `database.engine` | — |

- **直连引擎只能执行同一方言族的 SQL**：`sqlite` 引擎执行 `sqlite`，`mysql` 引擎执行
  `mysql`，`gaussvector` 引擎执行 `postgres` 和 `gaussdb`。方言与引擎不属于同一族时，
  装配 Agent 时报错，例如 `engine 'mysql' cannot run sqlite SQL`。
- **`mcp` 引擎可以执行以上任意方言**，因为 MCP 读取工具原样接收 SQL 文本。
- **`hive` 和 `spark` 引擎不受支持**：检索接口没有对应的方言，写了会在装配 Agent 时报错。
- 引擎驱动在装配 Agent 时检查。缺少驱动时的报错与 `nl2sql` 相同，例如
  `数据库引擎 mysql 缺少基础运行依赖 pymysql；请在运行环境安装 datagallery-dataagent`。
- `postgres` 和 `gaussdb` 方言默认由 `gaussvector` 引擎连接，需要连接参数
  （`host`、`port`、`user`、`password`、`database`）。只写 `dialect: postgres` 而不带
  连接参数，或 sqlite 不带 `path`，都会在装配时报配置错误。

### 通过 MCP 执行 SQL

在 `ask-metrics/.plugin.yaml params.database` 中设置 `engine: "mcp"`，连接参数直接放在
`database` 下，独立于[宿主工具的 `.mcp.yaml`](../../../docs/zh/administration/1.6-mcp-configuration.md)。
`clickhouse`、`trino`、`starrocks` 没有直连引擎，只能这样执行：

```json
{
  "db_id": "mydb",
  "dialect": "starrocks",
  "engine": "mcp",
  "path": "http://localhost:18080/mcp",
  "read_tool": "dme_read_query",
  "timeout": 180
}
```

- `path` 必填，使用 HTTP(S) Streamable HTTP 地址。`read_tool` 默认是 `dme_read_query`，
  `timeout` 默认是 180 秒，为每次完整 MCP 调用的时限。
- 只调用指定的读取工具，参数为 `{"query": "SQL"}`，不调用写入工具。`dialect` 填写后端
  数据库的 SQL 方言。
- 工具结果优先读取 `structuredContent`，否则读取唯一的文本 JSON。结果须包含 `columns`
  （字符串数组）和 `rows`（对象数组），例如
  `{"columns": ["name"], "rows": [{"name": "Alice"}]}`。
- 工具返回的 SQL 错误只影响对应的子问题；连接、初始化、超时或结果格式错误会终止任务。
  `limit` 限制保留的行数和结果文件大小，不限制 MCP 服务端执行或响应的数据量。

## Hook

`ask-metrics/.plugin.yaml params.run_hooks` 的声明方式与 `nl2sql` 相同，见
[编译工作流 Hook](../../../docs/zh/administration/1.5-extension-schema.md#compiled-workflow-hook)：

```yaml
params:
  database:
    dialect: sqlite
    path: /data/app.db
  run_hooks:
    before_run:
    - entrypoint: hooks/ask_metrics.py:rewrite_question
    after_run:
    - entrypoint: hooks/ask_metrics.py:annotate_reply
```

上面的 `hooks/ask_metrics.py` 是自己的 Hook 文件，路径相对于本插件根
目录；ask-metrics 不自带 Hook 文件。

- `before_run` 接收 `{question, business_context}`，可以返回其中一个或两个字段的新值，
  返回 `None` 时保留原值。`question` 必须保持为非空字符串，不能带其他字段，否则任务
  报错并且不请求语义层。
- `after_run` 接收完整回复，可以替换它，返回 `None` 时保留原回复。替换后的内容必须仍是
  ask-metrics 的回复，并且不能把失败改成成功：未命中或请求失败的回复不能变成命中，
  没有执行成功的子问题必须继续如实报告。这项检查用 Hook 执行前的回复做比对，Hook 原地
  修改收到的回复也会被拒绝。
- Hook 只作用于子代理的任务。分步工具的调用不经过 `before_run` 和 `after_run`。

## 与 nl2sql 共存

两个插件可以同时启用，各自连接自己配置的数据库，参数互不影响。

- 同时启用时，语义层定义的指标类问题（合计、数量、金额、比率，以及按时间、区域等
  业务维度的趋势）先调用 `ask-metrics`。这条规则写在 `ask-metrics` 的
  `prompts/routing.md` 里。
- `ask-metrics` 未命中时，主 Agent 可以改用分步工具检查、修改查询条件，也可以把问题改派给
  `nl2sql`，由它生成 SQL。
- `nl2sql` 的路由提示相应补充了一句：它是查询其已配置数据库的唯一途径，除非另一个启用
  的插件提供了自己的数据库查询子代理。这句话不提 `ask-metrics` 的名字。
- 两者写各自的会话结果目录（`outputs/ask-metrics/` 和 `outputs/nl2sql/`），文件格式相同。

## 常见问题

| 现象 | 先检查 |
| --- | --- |
| 启用后装配报 `ask-metrics 需要语义层服务` | Agent 配置里是否有根级 `semantic` 段（`base_url` 等） |
| 回复 `error` 是 `语义层指标检索的响应不符合约定：…` | 省略号处是出问题的字段：`missedQueries` 缺失，或 `compiledQueries` 与 `missedQueries` 同时为空。检查语义层服务的版本是否与检索接口的约定一致；插件只在服务明确返回空的 `missedQueries` 和至少一条已编译 SQL 时执行 |
| 回复 `error` 是 `语义层指标检索超时` | 一次检索包含语义层内部的模型调用，调大 `semantic.timeout_seconds` |
| 回复 `error` 是 `语义层指标检索失败：HTTP 400 …` | 问题的长度上限（2000 字符）由语义层检查；`error` 里带有服务返回的错误码和说明 |
| 某个子问题 `executed` 为 `false` | 该条目的 `error`：参数无法内联、只读检查未通过，或数据库返回的错误；其余子问题不受影响 |
| `compile_metrics` 某一项的 `error` 提示 `dataSource.dialect` 与配置的方言不一致 | 这一项的 `request` 带了另一种方言。删去 `dataSource.dialect`，或改为配置的方言 |
| `execute_metrics` 的条目 `executed` 为 `false`，`error` 是 `SQL 仍含有 ? 占位符` | 传入了带占位符的 SQL。使用 `compile_metrics` 返回的 `sql`，那里已经写入绑定参数 |
| 主代理没有调用 `ask-metrics` | 子代理描述里绑定的库是否正确；主代理是否支持工具调用 |

## 验证范围

自动测试只在 SQLite 上真实执行 SQL，并覆盖全部 7 个方言的参数内联和只读检查。
MySQL、GaussDB、ClickHouse、Trino、StarRocks 上内联后的 SQL 能否执行、MCP 读取工具的
实际行为，以及检索请求的耗时，都需要接入真实的语义层服务和业务库后验证。
