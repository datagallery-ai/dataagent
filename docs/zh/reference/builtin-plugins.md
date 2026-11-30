<a name="builtin-plugins"></a>

# 内置插件与参数

本页帮助选择随 DataAgent 提供的插件，并区分 SQL 方言、实际连接引擎和插件自身的限制。安装包带有插件不等于已启用；使用方法见[插件安装、启用与配置](../guides/plugins.md)，参数写在 `plugins.config.<id>`，插件选择写在 `plugins.enabled`。

<a name="choose-plugin"></a>

## 按任务选择插件

| 插件 ID | 适用任务与执行入口 | 模型、元数据和恢复前提 | 参数与示例 |
| --- | --- | --- | --- |
| `nl2sql` | 编译型 SQL 工作流；可设 `dataagent.entry: nl2sql` 直接运行，也可保留根 Agent 用 `task` 委派 | `plugins.config.nl2sql.model` 必须引用有效模型；schema 可由 `perceptor.user_schema` 提供，或使用根级 `semantic`。ICL 检索仍需相应语义服务 | [插件参数与工作流](../../../dataagent/plugins/nl2sql/README.md)、[用自然语言查订单并导出 CSV](../guides/sqlite-tutorial.md)、[比较各地区销售额并生成报告](../guides/nl2sql-parent.md) |
| `nl2sql-react` | 根 Agent 委派的标准子代理，带探索、审查和结果选择控制；保留根入口 | 当前数据库工具只支持本地 SQLite。Local、reviewer 与探索复用宿主 `dataagent.model`；不要求 SemanticLayer。不能把它设为编译型 `dataagent.entry` | [插件行为与参数入口](../../../dataagent/plugins/nl2sql-react/README.md)、[完整配置](../../../examples/nl2sql-react/config.example.yaml) |
| `de-agent` | 根 Agent 编排的数据工程流程，召回元数据、生成 DDL/INSERT 交付物；自动依赖 `nl2sql` | 模型别名需可解析，元数据流程需要根级 `semantic`。内置 NL2SQL 链只生成 SQL；DataOps 等外部执行路径另受配置控制 | [插件配置与交付契约](../../../dataagent/plugins/de-agent/README.md)、[完整示例](../../../examples/de-agent.yaml)、[示例：为 de-agent 的 SQL 任务加入人工复核](../guides/integrate/extensions/de-agent-hitl.md) |
| `data-qa` | 为主 Agent 提供 ontology 描述和人工澄清工具；本身不是 SQL 执行引擎 | ontology 工具需要非空 `database` 和宿主语义客户端；反馈工具不需要数据库参数，但等待/恢复需要 checkpointer 和对应协议。问数路由还需显式启用 `nl2sql` | [插件配置与工具](../../../dataagent/plugins/data-qa/README.md)、[实现人工交互与恢复](../guides/integrate/extensions/hitl.md) |

根 Agent 委派和工具交互流程还要求模型服务支持工具调用。完整参数及默认值由各插件的 README、清单和配置模型维护，本页不再复制一份长参数表。通用字段和声明格式见[配置字段速查](configuration.md)、[插件与扩展配置参考](extension-schema.md)；加载顺序与默认参数覆盖见[配置加载顺序与覆盖规则](../guides/configuration-merge.md)。

`nl2sql-react` 不是“主 Agent 调用 `nl2sql`”的别名。它有独立的 `review_query`、`update_query_state`、`finish_query` 和根级 `select_result` 协议；多个成功结果需要根 Agent 选择。不要把其返回字段或工具调用参数套到 `nl2sql` 的 JSON 结果上。

<a name="dialect-and-engine"></a>

## SQL 方言与执行引擎分别是什么

- `database.dialect`：生成提示及 SQLGlot 解析使用的 SQL 方言。
- `database.engine`：创建数据库连接、执行查询或 `EXPLAIN` 的实现。
- 方言能被解析或模型能生成 SQL，不等于已经有对应数据库的直连驱动与端到端适配。

例如 GaussVector 使用 `dialect: postgres`、`engine: gaussvector`。当前工厂没有单独的 `postgres` 执行引擎；不能只写 `dialect: postgres` 再依赖省略的 engine 自动连接。基础依赖包含 `psycopg2`，也不代表所有 PostgreSQL 兼容产品或专有语法已经验收。

<a name="engine-matrix"></a>

## 当前实际执行适配

下表对应 [build_sql_service](../../../dataagent/data_gateway/sql_service.py) 的工厂分支。它列出连接实现；具体插件可能只开放其中一部分。

| `database.engine` | 连接或执行实现 | 需要的依赖与配置 | 当前边界 |
| --- | --- | --- | --- |
| `sqlite` | Python 标准库 `sqlite3`，只读连接 | 业务库 `path`；不需要额外 extra | 工厂也接受 `sqlite3` 别名；元数据读取、显式时限与取消支持集中在 SQLite 路径 |
| `mysql` | `pymysql` | 基础运行依赖；主机、端口、用户、口令和数据库 | 驱动存在不代表任意 MySQL 兼容产品都已联调 |
| `gaussvector` | `psycopg2` | 基础运行依赖；方言通常设为 `postgres`，提供实际连接参数 | 没有独立 `postgres` 工厂分支；目标 GV 版本与业务语法需实测 |
| `hive`、`spark` | `pyspark.sql.SparkSession`，启用 Hive 支持 | `spark` extra、Java 及对应 Spark/Hive 环境 | 通过 Spark 会话执行，不是独立 HiveServer2/JDBC 通用连接器 |
| `mcp` | MCP Streamable HTTP SQL 工具 | HTTP(S) `path`、`read_tool`、超时与 `explain_prefix`；后端数据库由服务提供 | 独立于宿主工具 `.mcp.yaml`；实际 SQL 执行能力取决于该 MCP 服务 |

SQLite、MySQL、GaussVector、Hive/Spark 和 MCP 之外的引擎名会被当前工厂拒绝。不要根据 SQL 方言、数据库图标或已安装某个驱动来扩展这张支持清单。`nl2sql-react` 即使共用该网关，也仍只允许 SQLite。

<a name="execution-dependencies"></a>

## 什么时候需要 Spark 等执行依赖

NL2SQL 在选择了执行节点，或启用 `validator.db_explain` 时检查对应引擎驱动。只生成 SQL、没有执行节点且不请求数据库 `EXPLAIN` 的流程，不因使用 Hive 方言就需要 PySpark。

`de-agent` 的[默认配置](../../../dataagent/plugins/de-agent/config.yaml)使用 `perceptor → generator → validator → reflector`，省略执行节点并设置 `db_explain: false`，因此这条 SQL 生成链不需要 Spark extra。它的 DataOps 工具和校验路径由其他参数控制；清单的 `dataops.enabled` 默认是 `true`，只验收文件生成时应显式设置 `plugins.config.de-agent.dataops.enabled: false`，不要把“不执行 NL2SQL”理解为所有外部动作都被禁用。

真正要用 Spark/Hive 查询或 `EXPLAIN` 时，按[独立包部署 · 可选依赖](../guides/deploy-packages.md#optional-dependencies)安装 `spark` extra，例如源码环境：

```bash
uv sync --extra spark
```

Java、服务发现、仓库目录和实际数据访问仍需在目标环境配置；extra 只安装 Python 依赖。MCP SQL 工具和 SemanticLayer 也是不同能力：前者执行 SQL，后者提供元数据，不能互相代替。细节分别见 [连接 MCP 服务 · 区分 NL2SQL 的 MCP 数据库连接](../guides/integrate/extensions/mcp.md#nl2sql-mcp)和 [连接语义层服务](../guides/integrate/extensions/semantic-service.md)。

<a name="verify-support"></a>

## 如何验证选型

先用小规模、已知结果的业务库验证配置和实际 CSV，再检查日志、错误字段与截断标记。需要生成 DDL/INSERT 时核对交付文件和元数据证据；需要真实 DataOps 时单独验收其执行范围。代码和离线契约测试证明实现边界，不代替目标数据库、模型与服务环境的联调。

实现依据：[服务工厂](../../../dataagent/data_gateway/sql_service.py)、[驱动预检](../../../dataagent/data_gateway/_sql_drivers.py)、[NL2SQL 契约测试](../../../tests/test_nl2sql_plugin.py)、[NL2SQL-react 数据库配置](../../../dataagent/plugins/nl2sql-react/nl2sql_react/tools/database.py)和 [de-agent 配置](../../../dataagent/plugins/de-agent/.plugin.yaml)。
