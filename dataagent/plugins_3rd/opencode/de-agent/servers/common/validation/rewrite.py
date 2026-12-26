"""Rewrite a downstream statement to read the upstream unit's scratch table.

The rewrite is a text splice, not an AST re-serialization: re-serializing
would change the statement's shape and the submitted bytes must stay close to
what the agent wrote.

Nothing in this module calls a model. The submit path has to be deterministic
so that a repeated run produces the same SQL.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import sqlglot
from sqlglot import exp

from servers.common.dataops.rewrite import is_adhoctemp_temp_table
from servers.common.validation.plan import last_segment, read_tables

#: Matches a partition predicate on one column.
PARTITION_PREDICATE = re.compile(
    r"(?P<column>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*'(?P<value>[^']*)'", re.IGNORECASE
)


class RewriteError(ValueError):
    """The statement cannot be rewritten safely."""


@dataclass(frozen=True)
class Rewrite:
    """One source reference that was replaced."""

    original: str
    replacement: str
    upstream_id: str


def rewrite_source_references(
    sql: str,
    *,
    replacements: dict[str, str],
) -> tuple[str, list[Rewrite]]:
    """Replace the source tables named in ``replacements`` with scratch names.

    ``replacements`` maps a table's last segment to the scratch table name it
    should read. Returns the rewritten SQL and the list of applied rewrites.
    """
    if not sql or not sql.strip() or not replacements:
        return sql, []

    try:
        statements = [
            item
            for item in sqlglot.parse(sql, read="spark")
            if item is not None and not isinstance(item, exp.Semicolon)
        ]
    except sqlglot.errors.SqlglotError:
        return sql, []

    spans: list[tuple[int, int, str, str]] = []
    for statement in statements:
        for table in read_tables(statement):
            name = last_segment(table.name)
            if name not in replacements:
                continue
            span = _table_span(table)
            if span is None:
                continue
            start, end = span
            spans.append((start, end, name, replacements[name]))

    if not spans:
        return sql, []

    spans.sort(key=lambda item: item[0])
    pieces: list[str] = []
    applied: list[Rewrite] = []
    cursor = 0
    for start, end, name, replacement in spans:
        if start < cursor:
            continue
        pieces.append(sql[cursor:start])
        pieces.append(replacement)
        applied.append(Rewrite(original=name, replacement=replacement, upstream_id=name))
        cursor = end
    pieces.append(sql[cursor:])
    return "".join(pieces), applied


def _table_span(table: exp.Table) -> tuple[int, int] | None:
    """Return the source span of a table reference.

    sqlglot keeps the position on the identifier, not on the table node.

    ``meta["end"]`` is **inclusive** — ``biads.ads_x`` ends at the index of
    ``x``. Slicing with it as an exclusive bound drops the last character and
    yields ``..._ads_x`` for ``..._ads_xx``, which then does not resolve to the
    scratch table on the DataOps side.
    """
    parts = table.parts
    if not parts:
        return None
    first = parts[0].meta.get("start")
    last = parts[-1].meta.get("end")
    if first is None or last is None:
        return None
    return int(first), int(last) + 1


def partition_predicates(sql: str, table_name: str) -> dict[str, str]:
    """Return the partition values a statement filters ``table_name`` on.

    Only equality predicates inside a WHERE clause count. The statement's own
    PARTITION specification describes what it writes, not what it reads, so it
    is not a filter on the source table.
    """
    if not sql or not sql.strip():
        return {}
    try:
        statements = [
            item
            for item in sqlglot.parse(sql, read="spark")
            if item is not None and not isinstance(item, exp.Semicolon)
        ]
    except sqlglot.errors.SqlglotError:
        return {}

    values: dict[str, str] = {}
    for statement in statements:
        query = statement.expression if isinstance(statement, exp.Insert) else statement
        if not isinstance(query, exp.Query):
            continue
        where = query.args.get("where")
        if where is None:
            continue
        for table in read_tables(statement):
            if last_segment(table.name) != table_name:
                continue
            alias = table.alias_or_name
            for predicate in where.find_all(exp.EQ):
                column = predicate.this
                value = predicate.expression
                if not isinstance(column, exp.Column) or not isinstance(value, exp.Literal):
                    continue
                if column.table and column.table != alias:
                    continue
                values[column.name.lower()] = str(value.this)
    return values


#: Scheduler placeholders that stand for the run's own partition date.
#:
#: ``$date`` is substituted with the same partition date on both sides of a
#: dependency: the upstream writes ``pt_d = '$date'`` and the downstream reads
#: ``pt_d = '$date'``. They denote the same day, so comparing them must not
#: report a mismatch.
_SCHEDULER_DATE_MACROS = frozenset({"$date", "${date}"})


def is_scheduler_date_macro(value: str) -> bool:
    """Whether a partition value is the run's own date placeholder."""
    return (value or "").strip().lower() in _SCHEDULER_DATE_MACROS


def has_range_partition_filter(sql: str, table_name: str) -> bool:
    """Whether a statement filters a table's partition by a range.

    A range filter cannot be reduced to a single partition value, so the
    upstream's partition cannot be injected as an equality.
    """
    if not sql or not sql.strip():
        return False
    try:
        statements = [
            item
            for item in sqlglot.parse(sql, read="spark")
            if item is not None and not isinstance(item, exp.Semicolon)
        ]
    except sqlglot.errors.SqlglotError:
        return False

    for statement in statements:
        for table in statement.find_all(exp.Table):
            if last_segment(table.name) != table_name:
                continue
            alias = table.alias_or_name
            for node in statement.walk():
                if not isinstance(node, (exp.LT, exp.LTE, exp.GT, exp.GTE, exp.Between)):
                    continue
                column = node.find(exp.Column)
                if column is None:
                    continue
                if column.table and column.table != alias:
                    continue
                return True
    return False


def inject_partition_filter(
    sql: str,
    *,
    table_name: str,
    column: str,
    value: str,
) -> str:
    """Add an equality filter on one partition column of one table.

    The filter is added to the statement's outermost WHERE clause. When the
    statement has no WHERE clause, one is added to the top-level query.
    """
    if not sql or not sql.strip():
        return sql
    try:
        statements = [
            item
            for item in sqlglot.parse(sql, read="spark")
            if item is not None and not isinstance(item, exp.Semicolon)
        ]
    except sqlglot.errors.SqlglotError:
        return sql
    if len(statements) != 1:
        return sql

    statement = statements[0]
    target = None
    for table in read_tables(statement):
        if last_segment(table.name) == table_name:
            target = table
            break
    if target is None:
        return sql

    alias = target.alias_or_name
    predicate = exp.EQ(
        this=exp.column(column, table=alias or None),
        expression=exp.Literal.string(value),
    )

    query = statement.expression if isinstance(statement, exp.Insert) else statement
    if not isinstance(query, exp.Query):
        return sql

    where = query.args.get("where")
    if where is not None:
        where.set("this", exp.and_(where.this, predicate))
    else:
        query.set("where", exp.Where(this=predicate))
    try:
        return statement.sql(pretty=False)
    except Exception:  # noqa: BLE001
        return sql


def check_rewrite_complete(
    sql: str,
    *,
    forbidden_sources: set[str],
) -> list[str]:
    """Verify that every planned source was rewritten away.

    The submit path must fail closed: a source reference that was not
    rewritten would read the production table instead of the unit's scratch
    table, and the unit's own DDL would write into a table that never gets
    cleaned up.

    The statement's own target is not checked here. The submit side rewrites
    it into the scratch namespace, and it is the submit side that also owns
    the safety gate for DDL shapes it cannot rewrite.
    """
    problems: list[str] = []
    if not sql or not sql.strip():
        return problems

    try:
        statements = [
            item
            for item in sqlglot.parse(sql, read="spark")
            if item is not None and not isinstance(item, exp.Semicolon)
        ]
    except sqlglot.errors.SqlglotError as exc:
        return [f"SQL 无法解析，无法确认改写完整性：{exc}"]

    for statement in statements:
        for table in read_tables(statement):
            name = table.name
            if not name:
                continue
            qualified = ".".join(part.name for part in table.parts)
            if is_adhoctemp_temp_table(qualified):
                continue
            if name in forbidden_sources or last_segment(name) in forbidden_sources:
                problems.append(f"源表 `{name}` 未被改写为临时表，仍会读到生产表")
    return problems
