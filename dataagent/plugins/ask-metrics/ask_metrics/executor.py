# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
# ============================================================================
"""Execute SQL statements in order, each on its own term.

The sub-agent hands over what the semantic layer compiled: each statement first
gets its bind parameters written into its SQL. The SQL execution tool hands over
SQL text that is final. Either way a statement must pass the checks before the
Data Gateway runs it, and one that fails a step, or whose execution the database
rejects, is reported in its own result; the other statements still run. A
failure of the execution service itself (an MCP connection or result-contract
failure) stops the whole run, as it does in ``nl2sql``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from ask_metrics.bind import BindError, has_placeholder, inline_bind_params
from ask_metrics.config import AskMetricsConfig
from ask_metrics.constants import (
    COMPONENT,
    DEFAULT_ASK_METRICS_CELL_TRUNCATE_LENGTH,
    MAX_SQL_LENGTH,
)
from ask_metrics.retrieve import CompiledQuery
from dataagent import (
    DataAgentError,
    MCPInfrastructureError,
    build_sql_service,
    check_read_only_sql,
)


@dataclass(frozen=True)
class QueryResult:
    """The outcome of one compiled sub-question."""

    question: str
    sql: str
    """The SQL that was handed to the checks, its bind parameters written in.

    Only a statement whose parameters could not be written in is reported with
    the semantic layer's SQL as it came back.
    """

    bind_params: tuple[Any, ...]
    columns: list[str] | None = None
    rows: list[tuple[Any, ...]] | None = None
    row_count: int = 0
    total_known: bool = False
    truncated: bool = False
    rows_preview: list[list[Any]] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def executed(self) -> bool:
        """Whether the database returned a result for this statement."""
        return self.columns is not None


@dataclass(frozen=True)
class Statement:
    """One SQL statement as the Data Gateway receives it, with what to report about it.

    ``sql`` is final: bind parameters, where there were any, are written into it
    as literals already. They are kept in ``bind_params`` for the result file
    only; ``warnings`` are what the semantic layer reported about the statement.
    """

    question: str
    sql: str
    bind_params: tuple[Any, ...] = ()
    warnings: tuple[str, ...] = ()


def build_service(config: AskMetricsConfig):
    """Build the Data Gateway service for the configured engine.

    Building opens no connection, so the factory also calls it to reject an
    invalid connection configuration when the Agent is created.

    Raises:
        DataAgentError: With this plugin's ``component`` when the engine
            rejects the configuration (``source="config"``) or when the MCP
            service cannot be set up (``source="tool"``).
    """
    try:
        return build_sql_service(config.engine, config.connection_config())
    except MCPInfrastructureError as error:
        # The host labels this failure "nl2sql"; it belongs to whoever called.
        raise component_error(error) from error
    except (TypeError, ValueError) as error:
        raise DataAgentError(
            source="config",
            component=COMPONENT,
            fact=f"ask-metrics 的 database 连接参数无效：{error}",
        ) from error


def run_queries(config: AskMetricsConfig, compiled: Sequence[CompiledQuery]) -> list[QueryResult]:
    """Execute every statement the semantic layer compiled, in order, sharing one connection.

    Each statement first gets its bind parameters written into its SQL. One whose
    parameters do not fit is reported with the SQL the semantic layer returned
    and is not handed to the gateway.
    """
    inlined = (_inlined(query, config.dialect.sqlglot) for query in compiled)
    with build_service(config) as connection:
        return [_run(connection, statement, config, rejected=error) for statement, error in inlined]


def run_statements(config: AskMetricsConfig, statements: Sequence[Statement]) -> list[QueryResult]:
    """Execute statements whose SQL text is final, in order, sharing one connection.

    The caller supplies the SQL, so a statement may be blank, longer than the
    gateway accepts or still parameterized; such a statement is reported and
    not handed to the gateway.
    """
    with build_service(config) as connection:
        return [
            _run(connection, statement, config, rejected=_input_error(statement.sql))
            for statement in statements
        ]


def _inlined(query: CompiledQuery, dialect: str) -> tuple[Statement, str | None]:
    """Write the bind parameters into the statement, or say why they do not fit it."""
    statement = Statement(query.question, query.sql, query.bind_params, query.warnings)
    try:
        sql = inline_bind_params(query.sql, query.bind_params, dialect=dialect)
    except BindError as error:
        return statement, str(error)
    return Statement(query.question, sql, query.bind_params, query.warnings), None


def _input_error(sql: str) -> str | None:
    """Why SQL from the execution tool's caller is not handed to the gateway as it stands."""
    if not sql.strip():
        return "SQL 不能为空"
    if len(sql) > MAX_SQL_LENGTH:
        return f"SQL 超过 {MAX_SQL_LENGTH} 个字符"
    return None


def _run(
    connection, statement: Statement, config: AskMetricsConfig, *, rejected: str | None = None
) -> QueryResult:
    error = rejected if rejected is not None else _checks(statement.sql, config.dialect.sqlglot)
    columns = rows = None
    if error is None:
        try:
            columns, rows, error = connection.execute(statement.sql, limit=config.limit)
        except MCPInfrastructureError as failure:
            # The MCP connection or its result contract failed: no statement can
            # run on it, so the whole run reports the failure.
            raise component_error(failure) from failure
        except Exception as failure:
            columns, rows = None, None
            error = _error_text(failure)
    return _result(statement, columns, rows, error, config)


def _checks(sql: str, dialect: str) -> str | None:
    """Why the gateway must not run ``sql``; ``None`` when it may."""
    if has_placeholder(sql, dialect=dialect):
        return "SQL 仍含有 ? 占位符，而执行时不传入绑定参数；请使用已写入绑定参数的 SQL"
    try:
        violations = check_read_only_sql(sql, dialect=dialect).violations
    except Exception as error:  # never run SQL that could not be checked
        return f"只读检查失败：{error}"
    if violations:
        return "只读检查未通过：" + "；".join(
            f"{violation.rule_id} {violation.message}" for violation in violations
        )
    return None


def _result(
    statement: Statement,
    columns: list[str] | None,
    rows: list[tuple[Any, ...]] | None,
    error: str | None,
    config: AskMetricsConfig,
) -> QueryResult:
    """Assemble one result; a result without columns did not execute."""
    base = {
        "question": statement.question,
        "sql": statement.sql,
        "bind_params": statement.bind_params,
        "issues": list(statement.warnings),
    }
    if columns is None or rows is None:
        return QueryResult(**base, error=error or "数据库没有返回查询结果")

    limit, preview_limit = config.limit, config.preview_limit
    # The service fetches at most limit+1 rows, so one extra row flags truncation.
    truncated = limit >= 0 and len(rows) > limit
    kept = rows[:limit] if limit >= 0 else rows
    previewed = kept[:preview_limit] if preview_limit >= 0 else kept
    return QueryResult(
        **base,
        columns=list(columns),
        rows=[tuple(row) for row in kept],
        row_count=len(kept),
        # Within the fetch cap the result is complete; only truncation makes it partial.
        total_known=not truncated,
        truncated=truncated,
        rows_preview=[[_preview_cell(cell) for cell in row] for row in previewed],
    )


def _preview_cell(value: Any) -> Any:
    """Shorten a long cell value for the reply; the result file keeps the raw value."""
    text = str(value)
    if len(text) > DEFAULT_ASK_METRICS_CELL_TRUNCATE_LENGTH:
        return text[:DEFAULT_ASK_METRICS_CELL_TRUNCATE_LENGTH] + "..."
    return value


def component_error(error: Exception) -> DataAgentError:
    """Report a gateway failure under this plugin's component, keeping its fact."""
    return DataAgentError(
        source=error.source if isinstance(error, DataAgentError) else "tool",
        component=COMPONENT,
        fact=error.fact if isinstance(error, DataAgentError) else str(error),
        trace_id=error.trace_id if isinstance(error, DataAgentError) else None,
    )


def _error_text(error: Exception) -> str:
    """The message of a failed statement, as the host would report it."""
    return error.fact if isinstance(error, DataAgentError) else str(error)
