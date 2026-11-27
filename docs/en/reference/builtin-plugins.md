<a name="builtin-plugins"></a>

# Built-in plugins and database engines

Choose a plugin supplied with DataAgent while distinguishing SQL dialects, actual connection engines, and plugin-specific limits. Shipping a plugin does not enable it. See [install and configure plugins](../guides/plugins.md); put parameters in `plugins.config.<id>` and selections in `plugins.enabled`.

<a name="choose-plugin"></a>

## Choose a plugin for the task

| Plugin ID | Task and execution entry | Model, metadata, and recovery requirements | Parameters and examples |
| --- | --- | --- | --- |
| `nl2sql` | Compiled SQL workflow; run directly with `dataagent.entry: nl2sql` or retain the root Agent to delegate through `task` | `plugins.config.nl2sql.model` must reference a valid model. Supply schema through `perceptor.user_schema` or root `semantic`; ICL retrieval still needs its semantic service | [Parameters and workflows](../../../dataagent/plugins/nl2sql/README.md), [dedicated-query example](../guides/sqlite-tutorial.md), [parent/subagent example](../guides/nl2sql-parent.md) |
| `nl2sql-react` | Standard subagent delegated by the root Agent, with exploration, review, and result-selection control; retain the root entry | Current database tools support local SQLite only. Local, reviewer, and exploration reuse host `dataagent.model`; SemanticLayer is unnecessary. It cannot be selected as a compiled `dataagent.entry` | [Behavior and parameter sources](../../../dataagent/plugins/nl2sql-react/README.md), [complete configuration](../../../examples/nl2sql-react/config.example.yaml) |
| `de-agent` | Root-Agent data-engineering workflow: recall metadata and generate DDL/INSERT deliverables; automatically depends on `nl2sql` | Model aliases must resolve; metadata workflows require root `semantic`. The built-in NL2SQL chain only generates SQL; configuration separately controls DataOps and other external execution | [Configuration and delivery contract](../../../dataagent/plugins/de-agent/README.md), [complete example](../../../examples/de-agent.yaml), [human feedback](../guides/integrate/extensions/de-agent-hitl.md) |
| `data-qa` | Ontology-description and human-clarification tools for the main Agent; not a SQL execution engine itself | Ontology needs a nonempty `database` and host semantic client. Feedback needs no database parameter, but pause/resume requires a checkpointer and corresponding protocol. Query routing also requires explicitly enabling `nl2sql` | [Configuration and tools](../../../dataagent/plugins/data-qa/README.md), [HITL integration](../guides/integrate/extensions/hitl.md) |

Root-Agent delegation and tool-interaction workflows also require model-service tool-calling support. Plugin READMEs, manifests, and configuration models own complete parameters and defaults; this index does not duplicate their long tables. See [product configuration](configuration.md), [extension declarations](extension-schema.md), and [merging rules](../guides/configuration-merge.md) for common fields, declarations, load order, and overrides.

`nl2sql-react` is not an alias for a parent Agent calling `nl2sql`. It has separate `review_query`, `update_query_state`, `finish_query`, and root `select_result` protocols; the root selects between multiple successful results. Do not apply its fields or tool arguments to `nl2sql` JSON results.

<a name="dialect-and-engine"></a>

## SQL dialect versus execution engine

- `database.dialect` selects the SQL dialect for generation prompts and SQLGlot parsing.
- `database.engine` selects the implementation that connects, executes queries, or runs `EXPLAIN`.
- A parsed dialect or model-generated SQL does not establish direct-driver and end-to-end database support.

For example, GaussVector uses `dialect: postgres` and `engine: gaussvector`. The factory has no standalone `postgres` execution engine. Do not set only `dialect: postgres` and expect an omitted engine to connect automatically. The base `psycopg2` dependency does not establish verification of every PostgreSQL-compatible product or proprietary syntax.

<a name="engine-matrix"></a>

## Current execution adapters

This table follows the branches of [build_sql_service](../../../dataagent/data_gateway/sql_service.py). It describes connection implementations; individual plugins can expose only a subset.

| `database.engine` | Connection or execution implementation | Dependencies and settings | Current boundary |
| --- | --- | --- | --- |
| `sqlite` | Python standard-library `sqlite3` with a read-only connection | Business database `path`; no extra required | The factory also accepts alias `sqlite3`. Metadata reads and explicit deadlines/cancellation are implemented on the SQLite path |
| `mysql` | `pymysql` | Base runtime dependency; host, port, user, password, and database | An installed driver does not verify every MySQL-compatible product |
| `gaussvector` | `psycopg2` | Base runtime dependency; commonly `dialect: postgres` with actual connection settings | No standalone `postgres` factory branch; verify the target GV version and business SQL |
| `hive`, `spark` | `pyspark.sql.SparkSession` with Hive support enabled | `spark` extra, Java, and the required Spark/Hive environment | Executes through a Spark session, not a generic standalone HiveServer2/JDBC connector |
| `mcp` | MCP Streamable HTTP SQL tool | HTTP(S) `path`, `read_tool`, timeout, and `explain_prefix`; the service supplies database access | Separate from host-tool `.mcp.yaml`; actual SQL capability depends on the MCP service |

Other engine names are rejected by the current factory. Do not extend this list based on SQL dialects, database icons, or an installed driver. `nl2sql-react` remains SQLite-only even though it shares this gateway.

<a name="execution-dependencies"></a>

## When execution dependencies are needed

NL2SQL checks the engine driver when an execution node is selected or `validator.db_explain` is enabled. SQL-only generation with neither execution nor database `EXPLAIN` does not require PySpark merely because it uses Hive dialect.

The [de-agent defaults](../../../dataagent/plugins/de-agent/config.yaml) select `perceptor → generator → validator → reflector`, omitting execution nodes and setting `db_explain: false`. That generation chain needs no Spark extra. Other parameters control DataOps tools and validation; manifest `dataops.enabled` defaults to `true`. To verify file generation alone, explicitly set `plugins.config.de-agent.dataops.enabled: false`. Disabling NL2SQL execution does not disable all external actions.

For actual Spark/Hive queries or `EXPLAIN`, install the `spark` extra using [optional-dependency instructions](../guides/deploy-packages.md#optional-dependencies), for example in the source environment:

```bash
uv sync --extra spark
```

Configure Java, service discovery, warehouse paths, and actual data access in the target environment; the extra only installs Python dependencies. MCP SQL tools and SemanticLayer also serve different purposes: SQL execution versus metadata. See [NL2SQL MCP](../guides/integrate/extensions/mcp.md#nl2sql-mcp) and [SemanticLayer integration](../guides/integrate/extensions/semantic-service.md).

<a name="verify-support"></a>

## Verify the selected path

Start with a small business database and known results. Verify settings and actual CSV, then inspect logs, error fields, and truncation flags. For DDL/INSERT generation, inspect deliverables and metadata evidence. Verify real DataOps execution scope separately. Code and offline contract tests establish implementation boundaries; target databases, models, and services still need integration verification.

Implementation evidence: [service factory](../../../dataagent/data_gateway/sql_service.py), [driver preflight](../../../dataagent/data_gateway/_sql_drivers.py), [NL2SQL contract tests](../../../tests/test_nl2sql_plugin.py), [NL2SQL-react database configuration](../../../dataagent/plugins/nl2sql-react/nl2sql_react/tools/database.py), and [de-agent configuration](../../../dataagent/plugins/de-agent/.plugin.yaml).
