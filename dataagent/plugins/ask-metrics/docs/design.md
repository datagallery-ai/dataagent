# ask-metrics 插件设计

状态：已实现（子代理与三个分步工具）。本文描述的文件和接口与 `dataagent/plugins/ask-metrics/` 下的实现一致；使用说明见 [README](../README.md)。

## 1. 目标与范围

新增内置插件 `ask-metrics`。它把一个自然语言问题交给 semantic-service 的
`POST /v1/metrics/query/retrieve`，由语义层完成「意图拆分 → QueryRequest → 参数化 SQL」。
问题中的每个子问题都编译成功时算命中：插件执行这些 SQL、组装结果、写会话结果文件，
处理方式与 `nl2sql` 子代理一致。其余情况子代理都不执行 SQL，把语义层的响应返回给主 Agent，
由主 Agent 决定下一步。

插件另外为主 Agent 提供三个分步工具：`understand_metrics`、`compile_metrics`、
`execute_metrics`，分别对应语义层的 `POST /v1/metrics/query/understand`、
`POST /v1/metrics/query/compile` 和本插件的 SQL 执行。它们用于编译之前必须检查或修改
查询条件的场景；子代理仍是默认途径。

不包含在本次范围内：

- 插件内不做 NL → SQL，也不调用模型。意图理解由 semantic-service 完成。
- 不修改 `nl2sql` 的工作流、节点和 Data Gateway 的执行接口。
- 不改动语义层服务。

## 2. 设计决定

| 编号 | 决定 | 说明 |
| --- | --- | --- |
| D1 | `compiledQueries` 非空且 `missedQueries` 为空才算命中 | 部分编译、全部未编译、请求失败都算未命中，此时不执行任何 SQL |
| D2 | 插件内把 `bindParams` 转义后内联进 SQL，消除 `?` 占位符 | Data Gateway 的 `execute(sql, limit=)` 不接受绑定参数，MCP 读取工具只接受 SQL 文本。内联后可以直接复用现有执行路径，所有执行引擎都能用 |
| D3 | 命中时按顺序执行全部 SQL | 回复是 `results` 列表，每个子问题各写一个结果文件 |
| D4 | 两个插件同时启用时，指标类问题先调用 `ask-metrics` | 由 `ask-metrics` 的路由提示规定；`nl2sql` 路由提示中「唯一途径」一句做最小措辞调整 |
| D5 | 插件参数中没有 `model` | 插件不调用模型 |
| D6 | 插件自包含，不引用 `nl2sql` 的代码 | 插件模块按插件根目录隔离命名空间。任务协议适配和结果文件写入在插件内实现，文件格式与 `nl2sql` 保持一致 |
| D7 | 宿主代码只增加 `SemanticServiceClient` 的三个薄方法：`metric_retrieve`、`metric_understand`、`metric_compile` | 与 `semantic_retrieve` 同级，已按此实现。如果希望完全不改动宿主，也可以让插件直接调用客户端已有的 `post()`，其余设计不变 |
| D8 | 分步工具各自独立，不保存状态，只通过入参和出参衔接 | 主 Agent 在三次调用之间传递 QueryRequest 和 SQL；没有句柄，宿主里也不保存工具之间的状态 |
| D9 | `execute_metrics` 只接收内联后的 SQL 文本，每条可带 `question` 标注 | 绑定参数在 `compile_metrics` 里写入 SQL。执行前逐条检查：非空、不超过 64000 个字符、不含 `?` 占位符、通过只读检查；不通过的条目不执行，其余照常执行 |
| D10 | `execute_metrics` 原样执行收到的只读 SQL，不与编译结果比对 | 无法检测主 Agent 转写时的改动。实际执行的 SQL 写入回复和结果文件 meta，路由提示要求改动时告知用户 |
| D11 | 分步工具不经过 `run_hooks` | Hook 的入参和出参是子代理的任务输入和整份回复，与工具的入参和出参不是同一种结构 |
| D12 | 子代理是默认途径 | 每次工具调用各占一个模型回合，路由提示只在需要检查或修改查询条件时要求分步 |

## 3. 调用链路

```text
主 Agent ── task(description = 问题) ──▶ ask-metrics 子代理
  1  取任务问题（任务 state 中最后一条用户消息），执行 before_run Hook
  2  调用 semantic-service
       POST metrics/query/retrieve  {query, dialect, business_context?}
  3  判定
     ├─ 未命中 ──▶ {hit: false, compiled, missed, error} ──▶ after_run Hook ──▶ JSON AIMessage
     └─ 命中   ──▶ 对 compiledQueries 中的每一条，按顺序：
            a  校验条目，内联 bindParams
            b  只读检查 check_read_only_sql
            c  build_sql_service(engine, …).execute(sql, limit)
            d  判定截断，生成 rows_preview
            e  写 CSV 和 meta
       ──▶ {hit: true, results: […]} ──▶ after_run Hook ──▶ JSON AIMessage
```

- 回复是一条 JSON `AIMessage`，与 `nl2sql` 的任务协议一致。任务内部抛出的异常也转成 JSON 回复，不会抛给主 Agent。
- 语义层客户端是同步的，请求、SQL 执行和文件写入都通过 `asyncio.to_thread` 执行。
- 同一次任务的多个子问题共用一个 `SqlService` 连接，按顺序执行。

### 3.1 分步工具

```text
主 Agent
  1  ask-metrics__understand_metrics(question)
       POST metrics/query/understand  {query, business_context?}
       校验响应
     ──▶ {question, queries: [{question, note, request}], missed: […], error}
  2  需要时修改某个 request，再调用 ask-metrics__compile_metrics(queries)
       对每一项：补上 dataSource.dialect ──▶ POST metrics/query/compile
                 ──▶ 校验响应 ──▶ 内联 bindParams
     ──▶ {dialect, compiled: [{question, sql | error, bind_params, column_lineage, warnings}], error}
  3  ask-metrics__execute_metrics(queries = compiled)
       对每一条：非空、长度不超过 64000、不含 ? 占位符
                 ──▶ 只读检查 ──▶ execute(sql, limit) ──▶ 判定截断、生成预览 ──▶ 写 CSV 和 meta
     ──▶ {dialect, results: […], error}
```

- 三个工具不共享状态：每一步的输出由主 Agent 交给下一步。
- 每个工具从运行时读取 `ask-metrics/.plugin.yaml params`（去掉 `run_hooks`）和宿主注入的语义层客户端；结果文件写到会话输出目录的 `ask-metrics/` 下，与子代理相同。
- 工具不向主 Agent 抛出异常：参数错误、请求失败和执行服务的错误都写成回复里的 `error`、`source`、`component`，文字经过宿主的脱敏处理。
- `compile_metrics` 为每条 QueryRequest 写上配置的方言。`request` 自带的 `dataSource.dialect` 与配置一致时被替换；是另一种方言时只有这一项失败，其余项照常编译。

## 4. 命中判定

| 情况 | 服务响应 | `hit` | 是否执行 |
| --- | --- | --- | --- |
| 全部编译 | `compiledQueries` 至少 1 条，`missedQueries` 为 `[]` | `true` | 执行全部 |
| 部分编译 | 两个数组都非空 | `false` | 不执行。`compiled` 回传已编译子问题的原文，`missed` 回传未编译的原因 |
| 全部未编译 | `compiledQueries` 为 `[]` 或省略，`missedQueries` 非空 | `false` | 不执行。`missed` 回传每个子问题和未编译的原因 |
| 请求失败 | HTTP 4xx/5xx、超时、连接错误、响应结构不符合约定 | `false` | 不执行，`error` 说明原因 |

`missedQueries` 缺失或为 `null` 属于「响应结构不符合约定」：命中需要服务明确返回一个空数组，仅凭 `compiledQueries` 非空不能确认所有子问题都已编译。

`compiledQueries` 和 `missedQueries` 同时为空（包括 `compiledQueries` 省略）也属于「响应结构不符合约定」。语义层约定每个子问题必然出现在两者之一，意图拆分没有得出任何子问题且未自报遗漏时，服务应让整个请求失败。这样的 200 响应没有说明任何子问题的结果，作为未命中回复时 `compiled` 和 `missed` 都是空的，无法说明为什么没有执行，所以插件回复 `hit: false` 加 `error`，不执行 SQL。

部分编译时，主 Agent 可以把 `compiled` 中的某个子问题原文单独再派发给 `ask-metrics`。

## 5. 绑定参数内联

语义层返回的 SQL 用 `?` 占位，用户输入的过滤值、时间范围、`LIMIT` 和 `OFFSET` 都在 `bindParams` 里。
`ask_metrics/bind.py` 的 `inline_bind_params(sql, bind_params, *, dialect)` 负责消除占位符。

### 5.1 步骤

1. 用 sqlglot 的方言分词器切分 SQL。只有字符串字面量、引号标识符和注释之外的 `?` 才是占位符，分词结果带有字符偏移。
2. 占位符数量必须等于 `bindParams` 的长度，否则这个子问题报错，不执行。
3. 按第 5.2 节的规则把每个参数渲染成字面量。
4. 按字符偏移从右向左替换。
5. 结构校验，任何一条不满足就拒绝执行：
   - 每个字面量单独分词后，只能是一个字面量 token（字符串、数字、`TRUE`/`FALSE`，或带括号的负数）。
   - 内联后的整条 SQL 重新分词，token 序列必须等于「原 token 序列中，每个占位符被对应字面量的 token 替换」。
6. 对内联后的 SQL 执行 `check_read_only_sql(sql, dialect=…)`，只允许单条只读 SELECT。

### 5.2 渲染规则

| 参数类型 | 渲染结果 |
| --- | --- |
| 字符串 | `sqlglot.exp.Literal.string(value).sql(dialect=…)`。各方言都用 `''` 转义单引号；MySQL、StarRocks、ClickHouse 另外把 `\` 加倍。规则由 sqlglot 的方言定义提供 |
| 整数 | 十进制文本，负数写成 `(-5)` |
| 浮点数 | `repr()`，负数加括号；非有限值拒绝 |
| 布尔 | `TRUE` / `FALSE` |
| 其他类型 | 拒绝执行这个子问题 |

### 5.3 方言映射

| `database.dialect` | 发给服务的 `dialect` | sqlglot 方言（分词、转义、只读检查） |
| --- | --- | --- |
| `sqlite` | `SQLITE` | `sqlite` |
| `mysql` | `MYSQL` | `mysql` |
| `postgres`（别名 `pg`） | `POSTGRESQL` | `postgres` |
| `gaussdb`（别名 `gauss`、`dws`） | `GAUSSDB` | `postgres`。sqlglot 28.1.0 没有 GaussDB 方言 |
| `clickhouse` | `CLICKHOUSE` | `clickhouse` |
| `trino` | `TRINO` | `trino` |
| `starrocks` | `STARROCKS` | `starrocks` |

### 5.4 安全边界

- 参数值来自语义层对用户问题的解析，内联前按不可信输入处理。
- 即使转义出错，结构校验也会拒绝执行。能通过校验的 SQL 结构与语义层编译的结果完全一致，差别只在字面量的内容。
- 内联后的 SQL 还要经过只读检查。因此最坏的情况是某条只读 SELECT 的结果不对，不会产生写操作，这与 `nl2sql` 当前执行模型生成 SQL 的权限级别相同。

### 5.5 已做的验证

用仓库锁定的 sqlglot 28.1.0 写了原型并验证：

- 上表 7 个配置值对应的 6 种 sqlglot 方言，内联后的 SQL 都能通过 `check_read_only_sql`。
- 在 SQLite 上，内联后的 SQL 与 `?` 参数绑定的执行结果一致。
- 占位符数量不符、参数类型不支持、非有限浮点数都会被拒绝。
- 故意不转义时，类似 `x' OR '1'='1` 的参数值会被结构校验拒绝。
- 字符串字面量和注释里的 `?` 不会被当作占位符。

### 5.6 已知限制

- 转义规则来自 sqlglot。单元测试会固定各方言的转义输出，升级 sqlglot 时可以发现变化。
- MySQL、StarRocks 在 `NO_BACKSLASH_ESCAPES` 模式下，含反斜杠的过滤值会被改写，但不会造成注入。
- GaussDB、openGauss 在 `standard_conforming_strings = off` 的旧配置下，含反斜杠的参数值可能出错。
- 响应中的 JSON 数值按 Python 规则解析：整数保持精确，小数是双精度，有效数字超过约 17 位时会损失精度。
- 字面量与驱动参数绑定在个别类型推断场景下表现可能不同，需要在目标库上实测。

## 6. 回复契约

每次回复都带 `hit`、`question`、`error` 三个字段。

### 6.1 命中

```json
{
  "hit": true,
  "question": "2026年4月深圳和杭州各区域的月度订单收入",
  "dialect": "sqlite",
  "results": [
    {
      "question": "2026年4月深圳各区域的月度订单收入",
      "sql": "SELECT … WHERE \"city\" = '深圳' AND \"d\" >= '2026-04-01' … LIMIT 10 OFFSET 0",
      "columns": ["region", "month", "revenue"],
      "rows_preview": [["南山区", "2026-04", 4500.0]],
      "row_count": 3,
      "total_known": true,
      "truncated": false,
      "issues": [],
      "error": null,
      "executed": true,
      "query_id": "20261210-101010-a1b2c3",
      "result_file": "<session>/outputs/ask-metrics/20261210-101010-a1b2c3.csv"
    }
  ],
  "error": null
}
```

`results[]` 的字段与 `nl2sql` 的回复对应：

| 字段 | 说明 |
| --- | --- |
| `question` | 这个子问题的原文，来自 `compiledQueries[].question` |
| `sql` | 实际执行的 SQL，已经内联参数；参数无法内联时是语义层返回的原始 SQL |
| `columns`、`rows_preview`、`row_count` | 结果列、预览行、已取行数 |
| `total_known`、`truncated` | 已取行是否是全部结果、取数是否被截断 |
| `issues` | 语义层的编译告警，来自 `compiledQueries[].warnings` |
| `error` | 这条 SQL 没有执行成功时的原因 |
| `executed` | 是否取到了结果 |
| `query_id`、`result_file` | 写了结果文件时才有 |
| `result_file_error` | 结果文件写入失败时才有 |
| `rows_note` | 预览不是完整结果时才有，说明其余行在哪里 |

`rows_note` 的三种写法（前半句相同，说明结果有多少行、预览有几行）：

- 有结果文件：`All <row_count> fetched rows are in result_file (CSV). Read that file for the full data; do not dispatch the question again.`
- 没有结果文件：`Dispatching the same question again returns no more rows. For the full data, narrow the scope or aggregate.`
- 预览为空（`preview_limit: 0`）时，前半句写 `rows_preview is empty.`，不写 `holds the first 0`。

`nl2sql` 回复中的 `confidence` 在这里没有对应字段。

### 6.2 未命中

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

这是部分编译的例子：两个子问题分别出现在 `compiled` 和 `missed` 里，都不会执行。

| 字段 | 说明 |
| --- | --- |
| `compiled` | 已编译的子问题原文列表。部分编译时可以把它中的某一条单独再派发 |
| `missed` | 未编译的子问题，包含 `question`、`stage`（`INTENT` 或 `COMPILE`）和脱敏后的 `reason` |
| `error` | 请求本身失败时才有值，同时带 `source` 和 `component` |

### 6.3 分步工具的回复

三个工具的回复都带 `error`，请求本身失败时才有值，同时带 `source` 和 `component`。

| 工具 | 回复字段 |
| --- | --- |
| `understand_metrics` | `question`；`queries[]`（`question`、`note`、`request`）；`missed[]`（`question`、`stage`、`reason`，与 6.2 的 `missed` 相同） |
| `compile_metrics` | `dialect`；`compiled[]`（`question`、`sql`、`error`；编译成功时另带 `bind_params`、`column_lineage`、`warnings`，供参照） |
| `execute_metrics` | `dialect`；`results[]`，条目字段与 6.1 相同 |

- `compile_metrics` 的 `compiled[]` 与入参一一对应、顺序相同。`sql` 是写入了绑定参数的 SQL；这一项没有编译成功时 `sql` 为 `null`，`error` 说明原因，其余项不受影响。
- `execute_metrics` 的 `results[]` 与入参一一对应、顺序相同。条目的 `issues` 恒为空数组；写入的结果文件 meta 里 `question` 是空字符串，`sub_question` 是该条目带的标注，`bind_params` 是空数组。

## 7. 会话结果文件

每条执行成功的 SQL 写一对文件，格式与 `nl2sql` 相同：

```text
<session>/outputs/ask-metrics/
├── <query_id>.csv         表头 + 全部已取行（UTF-8，NULL 写为空串）
└── <query_id>.meta.json   query_id、question、sub_question、sql、bind_params、
                           db_id/dialect/engine、executed_at、columns、row_count、
                           total_known、truncated、file
```

- `question` 是任务问题，`sub_question` 是这条 SQL 对应的子问题。
- `query_id` 的格式与 `nl2sql` 相同（时间加 6 位随机后缀），多个子问题各自生成。
- 输出目录由宿主通过 `services.outputs_dir` 传入。没有会话或 `result_files: false` 时不写文件。
- 执行失败的 SQL 不写文件。写入失败不影响查询结果，回复带 `result_file_error`。
- meta 不含连接参数。

## 8. 插件结构

```text
dataagent/plugins/ask-metrics/
├── .plugin.yaml                     清单：id、路由提示、分步工具、子代理声明
├── prompts/routing.md               注入主代理系统提示
├── tools/                           主 Agent 的分步工具，一个文件一个工具
│   ├── understand_metrics.py        understand_metrics
│   ├── compile_metrics.py           compile_metrics 及入参模型 QueryToCompile
│   └── execute_metrics.py           execute_metrics 及入参模型 StatementToRun
├── subagents/
│   ├── ask-metrics.yaml             kind=compiled，指向工厂和描述文件
│   ├── ask-metrics.description.md   子代理描述（主代理在 task 工具中看到的契约）
│   └── ask_metrics.py               build_subagent：任务协议适配、Hook、回复组装
├── ask_metrics/
│   ├── config.py                    AskMetricsConfig：参数校验
│   ├── dialects.py                  方言映射，以及每种执行引擎能运行的方言
│   ├── settings.py                  分步工具共用：读取插件参数和语义层客户端，封装错误
│   ├── retrieve.py                  调用语义层，校验响应，得出命中、未命中或请求失败；
│   │                                三个接口共用的响应读取和错误构造
│   ├── intent.py                    调用 understand，校验响应
│   ├── compile.py                   调用 compile，内联绑定参数
│   ├── bind.py                      绑定参数内联和结构校验
│   ├── executor.py                  入参检查、只读检查、执行、截断判定、预览
│   ├── result_file.py               CSV 和 meta 写入
│   ├── payload.py                   命中和未命中回复的组装、after_run 结果校验
│   └── constants.py
├── README.md                        中文说明
└── docs/design.md                   本文
```

- 插件只从 `dataagent` 包的公开接口导入：`AgentContext`、`build_sql_service`、`check_engine_driver`、`check_read_only_sql`、`DataAgentError`、`MCPConfig`、`MCPInfrastructureError`。仓库的分层测试要求内置插件只能这样引用宿主。
- 插件自身不调用模型，工厂不使用 `services.get_model`。
- `.plugin.yaml` 不声明 `requires`，`ask-metrics` 可以在不启用 `nl2sql` 时单独使用。

## 9. 配置

```yaml
semantic:
  base_url: http://semantic-service
  timeout_seconds: 120     # 检索请求包含一次模型调用，建议调大，默认值是 30
plugins:
  enabled: [ask-metrics]
  config:
    ask-metrics:
      database:
        dialect: sqlite
        path: /data/app.db
      business_context: "销量 = 已支付订单数"
      limit: 10000
      preview_limit: 5
      result_files: true
```

| 参数 | 说明 |
| --- | --- |
| `database.dialect` | 必填。取值见第 5.3 节，大小写不敏感 |
| `database.engine` | 执行引擎，可选。默认值：`sqlite` 和 `mysql` 方言与自身同名，`postgres` 和 `gaussdb` 方言为 `gaussvector`。`clickhouse`、`trino`、`starrocks` 没有直连驱动，必须显式填写，通常是 `mcp` |
| `database.db_id` | 可选。只用于描述和 meta，不参与连接 |
| `database.*` 其余键 | 引擎连接参数，与 `nl2sql` 的写法相同 |
| `business_context` | 可选。随每次请求发给语义层的业务上下文，不超过 4000 字符；首尾空白被去掉，全是空白时视为未设置 |
| `limit` | 取行上限，默认 10000。引擎最多取 `limit + 1` 行，多出的一行用来判定截断。`-1` 表示不限制 |
| `preview_limit` | `rows_preview` 的行数，默认 5。`-1` 表示不限制 |
| `result_files` | 是否写会话结果文件，默认 `true` |

`limit` 和 `preview_limit` 只接受 `-1` 或非负整数，布尔值被拒绝。`limit` 的默认值等于语义层 `limit` 的默认上限，所以默认配置下不会因为取行上限产生截断。

引擎与方言的对应关系在装配 Agent 时校验：

| `database.engine` | 能执行的 `database.dialect` |
| --- | --- |
| `sqlite` | `sqlite` |
| `mysql` | `mysql` |
| `gaussvector` | `postgres`、`gaussdb` |
| `mcp` | 全部 7 种方言（读取工具原样接收 SQL 文本） |

- 直连引擎只能执行同一方言族的 SQL。方言与引擎不属于同一族时报错，例如 `database.engine 'mysql' cannot run sqlite SQL`。
- `hive`、`spark` 引擎被拒绝，因为检索接口没有对应的方言。
- 连接参数在装配 Agent 时由引擎校验（例如 sqlite 缺少 `path`、MCP 的 `path` 不是 HTTP(S) 地址），引擎驱动也在这时检查。

### 9.1 Hook

`ask-metrics/.plugin.yaml params.run_hooks` 的用法与 `nl2sql` 相同：

- `before_run` 接收 `{question, business_context}`，可以返回其中任意字段的新值。`question` 必须保持为非空字符串，出现其他字段时报错，任务不请求语义层。
- `after_run` 接收完整回复，可以替换它，但不能把失败结果改成成功：未命中或请求失败的回复不能变成命中，没有执行成功的子问题必须继续报告为未执行。

插件把回复的副本交给 `after_run`，并用 Hook 执行前的回复做上述比对，所以这条限制不依赖宿主的 `RunHook` 是否拷贝入参，Hook 原地修改收到的回复也会被拒绝。比对之后才校验回复的结构：`hit` 是布尔值，命中时 `results` 的每个条目都带布尔值 `executed`。返回值不是映射时不做比对，由这项校验报错。

## 10. 与 nl2sql 共存

两个插件可以同时启用，各自连接自己配置的数据库。

### 10.1 ask-metrics 的路由提示

`ask-metrics/prompts/routing.md` 的内容：

> The **`ask-metrics` subagent answers questions about business metrics that the semantic layer defines**: totals, counts, amounts, rates and trends by time, region or other business dimensions. **For such a question, call `ask-metrics` first.** It is also a supported way to query its configured database: do not search files or run `sqlite3`/`mysql` in the shell to query that database.
>
> - `hit` is `true`: every sub-question was compiled and its SQL was run, but a run can still fail. Check each entry of `results`: use only entries with `executed: true`, reading their `result_file` for the data when present. An entry with `executed: false` has no data; its `error` says why.
> - `hit` is `false`: nothing ran. Read `missed` and `error`, then choose the next step yourself: rephrase and dispatch again, go step by step as described below when the query conditions need a change, ask the user, or dispatch the question to `nl2sql` when that subagent is available.
>
> **Go step by step only when you must inspect or change the query conditions before compiling**: call `ask-metrics__understand_metrics`, then `ask-metrics__compile_metrics` with the `queries` it returned (change a `request` first if needed), then `ask-metrics__execute_metrics` with the `compiled` list as it is. Each call is a model turn of its own, so the subagent stays the default. `execute_metrics` runs any read-only SQL it is given: hand over the compiled SQL unchanged, and tell the user when you change it. Read its `results` as you read the subagent's: use only entries with `executed: true`.

前两段规定子代理是默认途径，并说明怎么读它的回复；最后一段规定什么时候改用分步工具（见 3.1 节），以及 `execute_metrics` 原样执行收到的 SQL 这一约定。未命中时的可选步骤里也列出了分步工具：`missed` 说明查询条件需要调整时，主 Agent 可以先看语义层拆出的 QueryRequest 再决定怎么改。

### 10.2 nl2sql 路由提示的调整

`nl2sql/prompts/routing.md` 原来的第一句是：

> The **`nl2sql` subagent is the only way to query the configured database.** Its entry in the `task` tool description names the bound database, says when to use it, and explains how to read its replies.

已改为：

> The **`nl2sql` subagent is the only way to query the configured database**, unless another enabled plugin provides its own subagent for querying a database. That subagent's rule in this prompt decides which one to call first. The `nl2sql` entry in the `task` tool description names the bound database, says when to use it, and explains how to read its replies.

- 这句话不提 `ask-metrics` 的名字，`nl2sql` 不需要知道其他插件。
- 现有测试断言的是子串 `only way to query the configured database`，调整后仍然成立。`tests/test_nl2sql_plugin.py` 另有一条断言覆盖新增的从句。

### 10.3 子代理描述

`ask-metrics.description.md` 的要点：

- 能力：把一个自然语言问题交给语义层编译成 SQL 并执行，不分析、不解释、不总结数据。
- 输入：一个完整的问题，带上时间范围、过滤条件和业务术语，保留用户原词，不写 SQL。
- 回复：`hit` 为 `true` 表示全部子问题编译成功，每条 SQL 是否取到数据要看 `results` 各条目的 `executed`。主 Agent 逐条检查，只使用 `executed` 为 `true` 的条目，有条目带 `result_file` 时读取它继续分析；`hit` 为 `false` 时什么都没有执行，主 Agent 根据 `missed`、`compiled` 和 `error` 决定改写、询问用户，或改派 `nl2sql`。

`hit` 的定义只有「全部子问题编译成功」一个含义。命中之后某条 SQL 可能因为参数无法内联、只读检查不通过或数据库报错而没有执行，所以路由提示和子代理描述都不把 `hit` 为 `true` 表述为「SQL 已执行」「数据已取到」。

工厂向描述追加已绑定数据库的摘要，格式与 `nl2sql` 相同：`db_id`、`dialect`、`engine`，不含连接参数。

## 11. 宿主改动

| 文件 | 改动 |
| --- | --- |
| `dataagent/semantic_client/client.py` | 新增 `metric_retrieve(query, *, business_context=None, dialect=None)`、`metric_understand(query, *, business_context=None)` 和 `metric_compile(request)`，分别发送 `POST metrics/query/retrieve`、`metrics/query/understand`、`metrics/query/compile`。场景请求头由客户端自动携带 |
| `tests/test_semantic_client.py` | 三个方法的请求路径和请求体的用例 |
| `docs/zh|en/reference/3.1.1-python-extension-api.md` | 方法表加三行，补参数约定 |

Data Gateway 和 `dataagent` 包的 `__all__` 不变。

## 12. 错误处理

| 情况 | 表现 |
| --- | --- |
| 没有配置 `semantic` | 构建子代理时报 `DataAgentError`（`source=config`），提示需要配置语义层服务 |
| 引擎驱动缺失、连接参数无效 | 装配 Agent 时报 `DataAgentError`（`source=config`，`component=ask-metrics`），不等到执行 SQL |
| HTTP 4xx/5xx | `hit: false`，`error` 包含状态码和服务返回的 `errorCode`、`errorMessage` |
| 超时、连接错误 | `hit: false`，`error` 说明原因 |
| 响应结构不符合约定（含 `missedQueries` 缺失或为 `null`、两个数组同时为空） | `hit: false`，`error` 说明是哪个字段 |
| 占位符数量不符、参数类型不支持、结构校验失败、只读检查不通过 | 对应的 `results[]` 条目 `executed: false`，`error` 说明原因，其余子问题继续执行 |
| SQL 执行错误 | 对应的条目 `executed: false`，`error` 是数据库返回的信息 |
| MCP 连接或结果格式错误 | 整个任务回复 `hit: false` 加 `error`（`source=tool`、`component=ask-metrics`），与 `nl2sql` 的处理一致 |
| 任务输入中没有用户消息 | 回复 `error` |
| Hook 抛出异常或返回非法结果 | 任务回复 `hit: false` 加 `error`，不抛给主 Agent |
| 分步工具调用时插件参数无效，或没有配置 `semantic` | 工具回复 `error`（`source=config`、`component=ask-metrics`） |
| `understand_metrics` 的问题为空；`compile_metrics` 的 `request` 带了另一种方言 | 回复（或 `compiled[]` 的这一项）`error` 说明原因（`source=tool`、`component=ask-metrics`）；方言冲突只影响这一项 |
| 分步工具的语义层请求失败或响应不符合约定 | `understand_metrics` 的回复 `error` 说明原因；`compile_metrics` 中只有对应的 `compiled[]` 条目失败 |
| `execute_metrics` 收到空 SQL、超过 64000 个字符或仍含 `?` 占位符的语句 | 对应的 `results[]` 条目 `executed: false`，`error` 说明原因，其余语句继续执行 |
| 分步工具遇到执行服务错误（MCP 连接或结果格式错误）或未预期的异常 | 回复 `error`，`results` 或 `compiled` 为空数组；不抛给主 Agent |

语义层返回的错误信息和 Hook 抛出的异常在写入回复前经过宿主的脱敏处理，其中的口令、令牌和 URL 用户信息不会进入对话。

## 13. 测试

新增 `tests/test_ask_metrics_plugin.py`，写法参照 `tests/test_nl2sql_plugin.py`：用 `httpx.MockTransport` 伪造检索接口，用临时文件里的 SQLite 作为业务库，经 `create_deep_agent` 走完整的委派流程，然后断言 `ToolMessage` 里的 JSON。

| 类别 | 用例 |
| --- | --- |
| 命中 | 单条 SQL：回复字段、CSV 和 meta 的内容。多条 SQL：`results` 的顺序和文件数量 |
| 未命中 | 全部未编译、部分编译：`hit` 为 `false`，没有执行 SQL，没有写文件，`compiled` 和 `missed` 回传正确 |
| 请求失败 | 400 带错误码、500、超时、连接错误、响应结构不符（含 `missedQueries` 缺失或为 `null`、两个数组同时为空） |
| 错误脱敏 | 语义层错误信息和 Hook 异常里的口令、令牌在回复中被遮蔽 |
| 内联 | 7 种配置方言下的转义输出。字符串含单引号、反斜杠、`?`、注释起始符。整数、负数、浮点数、布尔值。占位符数量不符、类型不支持、结构校验失败 |
| 只读检查 | 语义层返回写语句时拒绝执行；检查本身出错时也不执行 |
| 执行 | SQL 报错、截断与 `rows_note`、预览覆盖全部结果时没有 `rows_note` |
| 结果文件 | 关闭开关、没有输出目录、写入失败 |
| 配置 | 未知参数、缺少或非法的方言、缺少必填的引擎、引擎与方言不匹配、`limit` 和 `result_files` 的类型、连接参数无效 |
| 描述与路由 | 主代理能看到已绑定数据库和路由规则，看不到连接参数 |
| Hook | `before_run` 替换问题和业务上下文，`after_run` 替换回复且不能抹掉错误（原地修改回复的 Hook 也一样）；返回的内容不是 ask-metrics 回复时报错 |
| MCP | 用伪造的 MCP 后端确认发出的是内联后的 SQL；SQL 错误只影响一条，连接错误终止任务 |
| 入口模式 | `dataagent.entry: ask-metrics` 直接运行并写会话文件 |
| nl2sql | 现有路由断言不变，新增从句有断言；两个插件可以同时启用 |

自动测试只在 SQLite 上真实执行 SQL。其他方言覆盖内联和只读检查，在真实数据库上的执行需要到目标环境验证。

`tests/test_ask_metrics_tools.py` 覆盖分步工具，用 `PythonLoader` 按宿主的方式加载 `tools/` 下的入口，直接调用工具函数：

| 类别 | 用例 |
| --- | --- |
| 加载与路由 | 清单声明三个工具；路由提示保持子代理为默认；工具入口加载后不依赖按插件名登记的模块 |
| 意图理解 | 每个子问题一条 `request`、未拆解的子问题和原因；问题为空；请求失败；响应不符合约定；全部未拆解时 `queries` 可以省略 |
| 查询编译 | 补上方言并返回内联后的 SQL；方言冲突只影响一项；没有得到 SQL 的请求只影响自己 |
| SQL 执行 | 原样执行并写结果文件；`compiled` 列表可以原样传入；不能执行的语句被报告、其余照常执行；关闭结果文件 |
| 配置与宿主 | 插件参数无效、没有语义层服务；经 `create_agent` 走完整的工具调用链路 |

## 14. 文档与示例

| 文件 | 改动 |
| --- | --- |
| `dataagent/plugins/ask-metrics/README.md` | 新增。结构、启用方式（含入口模式）、命中规则、回复契约、分步工具、结果文件、配置表、方言与引擎、Hook、与 `nl2sql` 的分工 |
| `examples/ask-metrics.yaml` | 新增。主 Agent 委派的配置示例，语义层超时设为 120 秒 |
| `examples/README.md` | 配置清单加一行，补运行说明 |
| `docs/zh|en/administration/1.4-builtin-plugins.md` | 插件选择表加一行；说明引擎默认值与 `nl2sql` 不同，以及不支持的引擎 |
| `docs/zh|en/data-analysis/2.2-install-plugins.md` | 插件表加一行 |
| `docs/zh|en/reference/3.1.1-python-extension-api.md` | 方法表加 `metric_retrieve`、`metric_understand`、`metric_compile` 三行，补参数约定 |
| `docs/zh|en/administration/1.5-extension-schema.md`、`docs/zh/reference/2.5-Hooks.md` | 编译工作流 Hook 的内置消费者加上 `ask-metrics` |

README 用中文，路由提示和子代理描述用英文，与 `nl2sql` 的约定一致。

`data-qa` 的路由提示仍然要求把 SQL 任务委派给 `nl2sql`，本次没有改动。它与 `ask-metrics` 同时启用时，两条路由规则同时出现在主代理的系统提示里，先调用哪个由主 Agent 决定。

## 15. 需要到目标环境确认的事项

- 真实 semantic-service 与业务库联通后，按方言逐个验证内联后的 SQL 能否执行。
- 检索请求的耗时，用来确定 `semantic.timeout_seconds` 的建议值。
- `postgres` 方言配合 `gaussvector` 引擎时，语义层返回的 SQL 在目标库上的兼容性。

## 16. 实施步骤

六步均已完成，对应关系如下：

1. 新增 `SemanticServiceClient.metric_retrieve` 及其请求契约测试（`tests/test_semantic_client.py`）。
2. 创建插件骨架：清单、子代理声明、`config.py`、`dialects.py`。
3. 实现 `retrieve.py`、`bind.py`、`executor.py`、`result_file.py`、`payload.py` 和工厂。
4. 编写路由提示和子代理描述，调整 `nl2sql` 的路由提示。
5. 编写测试（`tests/test_ask_metrics_plugin.py`）。
6. 补充 README、示例配置和文档。

实现中对本设计的三处细化：

- 连接参数和引擎驱动在装配 Agent 时校验，不等到第一次执行 SQL。
- `after_run` 的校验分两层：宿主的 `RunHook` 拒绝删除已有的 `error`；插件另外拒绝把未命中的回复改成命中，或去掉没有执行成功的子问题。
- 插件内部的导入全部在模块顶部完成，因为宿主在装配后会从 `sys.modules` 移除按插件名登记的模块，执行时再延迟导入会失败。

分步工具在此基础上实现，复用第 5 节的内联规则、`executor.py` 的检查与执行和第 7 节的结果文件写入：

1. `SemanticServiceClient` 增加 `metric_understand`、`metric_compile` 及其请求契约测试。
2. 新增 `ask_metrics/intent.py`、`compile.py`、`settings.py`；`executor.py` 拆出 `run_statements`，供只接收 SQL 文本的 `execute_metrics` 使用。
3. 新增 `tools/` 下的三个工具入口，在 `.plugin.yaml` 中声明，路由提示补充分步规则。
4. 新增 `tests/test_ask_metrics_tools.py`。
5. 本文和 README 补充分步工具的说明。
