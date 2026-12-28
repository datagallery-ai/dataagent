# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
# ============================================================================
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

from utils.sql_temp_names import is_temp_table, last_identifier_segment

#: Matches a partition predicate on one column.
PARTITION_PREDICATE = re.compile(
    r"(?P<column>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*'(?P<value>[^']*)'", re.IGNORECASE
)

#: Fallback naming convention for partition columns when the upstream DDL is
#: not available. The plan execution path passes the exact set from the DDL.
_DEFAULT_PARTITION_COLUMN_RE = re.compile(
    r"^(?:pt(?:_[a-z0-9_]+)?|dt(?:_[a-z0-9_]+)?|ds(?:_[a-z0-9_]+)?|"
    r"p_?dt|partition(?:_[a-z0-9_]+)?|bizdate)$",
    re.IGNORECASE,
)


def looks_like_partition_column(name: str) -> bool:
    """Whether a column name follows a conventional partition naming rule."""
    return bool(_DEFAULT_PARTITION_COLUMN_RE.match((name or "").strip()))


def _split_table_ref(ref: str) -> tuple[str, ...]:
    parts = []
    for raw in str(ref or "").split("."):
        part = raw.strip().strip("`").strip().strip('"').lower()
        if part:
            parts.append(part)
    return tuple(parts)


def _qualified_table_name(table: exp.Table) -> str:
    return ".".join(part.name.lower() for part in table.parts if part.name)


def _table_matches(table: exp.Table, table_name: str) -> bool:
    """Whether an AST table reference names ``table_name``."""
    ref_parts = tuple(part.name.lower() for part in table.parts if part.name)
    target_parts = _split_table_ref(table_name)
    if not ref_parts or not target_parts:
        return False
    if len(target_parts) == 1:
        return ref_parts[-1] == target_parts[0]
    if len(ref_parts) == 1:
        return ref_parts[0] == target_parts[-1]
    return ref_parts == target_parts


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

    lookup = {
        str(key).strip().strip("`").lower(): value for key, value in replacements.items() if key
    }
    has_qualified_keys = any("." in key for key in lookup)

    def replacement_for(table: exp.Table) -> tuple[str, str] | None:
        ref_parts = tuple(part.name.lower() for part in table.parts if part.name)
        if not ref_parts:
            return None
        last = ref_parts[-1]
        if len(ref_parts) > 1:
            full = ".".join(ref_parts)
            if full in lookup:
                return last, lookup[full]
            # A legacy/bare-only mapping explicitly targets the table by its
            # last segment. A mapping that contains qualified keys must not
            # fall back, or ``dwd.ads_x`` would be rewritten to the scratch
            # table of the session's ``biads.ads_x``.
            if not has_qualified_keys and last in lookup:
                return last, lookup[last]
            return None
        if last in lookup:
            return last, lookup[last]
        return None

    spans: list[tuple[int, int, str, str]] = []
    for statement in statements:
        for table in _read_tables(statement):
            matched = replacement_for(table)
            if matched is None:
                continue
            name, replacement = matched
            span = _table_span(table)
            if span is None:
                continue
            start, end = span
            spans.append((start, end, name, replacement))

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


def rewrite_create_target(sql: str, *, target_table: str) -> tuple[str, list[Rewrite]]:
    """Replace a CREATE TABLE statement's write target with a scratch table.

    The submit side rewrites the target of ``CREATE TABLE x (...)`` itself,
    but it does not recognize CTAS / ``CREATE TABLE ... LIKE`` shapes. The plan
    side knows the exact scratch name for the unit, so it rewrites those
    targets before submitting; the submit side leaves an ``adhoctemp`` target
    untouched. Nothing is rewritten when the statement cannot be parsed, and
    the caller's completeness check fails closed on the remaining SQL.
    """
    if not sql or not sql.strip() or not target_table:
        return sql, []
    try:
        statements = [
            item
            for item in sqlglot.parse(sql, read="spark")
            if item is not None and not isinstance(item, exp.Semicolon)
        ]
    except sqlglot.errors.SqlglotError:
        return sql, []

    spans: list[tuple[int, int, str]] = []
    for statement in statements:
        if not isinstance(statement, exp.Create):
            continue
        if str(getattr(statement, "kind", "") or "").upper() != "TABLE":
            continue
        node = statement.this
        if isinstance(node, exp.Schema):
            node = node.this
        if not isinstance(node, exp.Table):
            continue
        span = _table_span(node)
        if span is None:
            continue
        start, end = span
        spans.append((start, end, sql[start:end]))

    if not spans:
        return sql, []
    spans.sort(key=lambda item: item[0])
    pieces: list[str] = []
    applied: list[Rewrite] = []
    cursor = 0
    for start, end, original in spans:
        if start < cursor:
            continue
        pieces.append(sql[cursor:start])
        pieces.append(target_table)
        applied.append(
            Rewrite(original=original, replacement=target_table, upstream_id=original.lower())
        )
        cursor = end
    pieces.append(sql[cursor:])
    return "".join(pieces), applied


def rewrite_dml_target(sql: str, *, target_table: str) -> tuple[str, list[Rewrite]]:
    """Replace an INSERT statement's write target with the unit's scratch table.

    The submit side can only derive the scratch name from the configured
    suffix, while the plan side also knows the per-round namespace. Rewriting
    the INSERT target in the plan keeps DDL, DML, downstream references and
    cleanup on the exact same name. The submit side leaves an ``adhoctemp``
    target untouched, just like it does for a rewritten CREATE target.
    """
    if not sql or not sql.strip() or not target_table:
        return sql, []
    try:
        statements = [
            item
            for item in sqlglot.parse(sql, read="spark")
            if item is not None and not isinstance(item, exp.Semicolon)
        ]
    except sqlglot.errors.SqlglotError:
        return sql, []

    spans: list[tuple[int, int, str]] = []
    for statement in statements:
        if not isinstance(statement, exp.Insert):
            continue
        node = statement.this
        if isinstance(node, exp.Schema):
            node = node.this
        if not isinstance(node, exp.Table):
            continue
        span = _table_span(node)
        if span is None:
            continue
        start, end = span
        spans.append((start, end, sql[start:end]))

    if not spans:
        return sql, []
    spans.sort(key=lambda item: item[0])
    pieces: list[str] = []
    applied: list[Rewrite] = []
    cursor = 0
    for start, end, original in spans:
        if start < cursor:
            continue
        pieces.append(sql[cursor:start])
        pieces.append(target_table)
        applied.append(
            Rewrite(original=original, replacement=target_table, upstream_id=original.lower())
        )
        cursor = end
    pieces.append(sql[cursor:])
    return "".join(pieces), applied


def _read_tables(statement: exp.Expression) -> list[exp.Table]:
    """Return the tables a statement reads, leaving out its write target."""
    targets: set[int] = set()
    if isinstance(statement, (exp.Insert, exp.Create)):
        target = statement.this
        if isinstance(target, exp.Schema):
            target = target.this
        if isinstance(target, exp.Table):
            targets.add(id(target))
    return [table for table in statement.find_all(exp.Table) if id(table) not in targets]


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


def partition_predicates(
    sql: str,
    table_name: str,
    *,
    partition_columns: set[str] | None = None,
) -> dict[str, str]:
    """Return the partition values a statement filters ``table_name`` on.

    Only equality predicates inside a WHERE clause count. The statement's own
    PARTITION specification describes what it writes, not what it reads, so it
    is not a filter on the source table.

    ``partition_columns`` names the columns that are actually partitions of
    the upstream table (taken from its DDL). Without it, only columns that
    follow the conventional partition naming rule are considered, so a
    business filter such as ``status = 'A'`` or ``is_deleted = 0`` is never
    mistaken for a partition mismatch.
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

    allowed = (
        {str(name).strip().lower() for name in partition_columns}
        if partition_columns is not None
        else None
    )
    values: dict[str, str] = {}
    for statement in statements:
        query = (
            statement.expression if isinstance(statement, (exp.Insert, exp.Create)) else statement
        )
        if not isinstance(query, exp.Query):
            continue
        where = query.args.get("where")
        if where is None:
            continue
        for table in _read_tables(statement):
            if not _table_matches(table, table_name):
                continue
            alias = (table.alias_or_name or "").lower()
            table_last = last_identifier_segment(table.name).lower()
            qualifiers = {alias, table_last} - {""}
            for predicate in where.find_all(exp.EQ):
                column = predicate.this
                value = predicate.expression
                if not isinstance(column, exp.Column) or not isinstance(value, exp.Literal):
                    continue
                column_qualifier = (column.table or "").lower()
                if column_qualifier and column_qualifier not in qualifiers:
                    continue
                name = column.name.lower()
                if allowed is not None:
                    if name not in allowed:
                        continue
                elif not looks_like_partition_column(name):
                    continue
                values[name] = str(value.this)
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
            if not _table_matches(table, table_name):
                continue
            alias = (table.alias_or_name or "").lower()
            table_last = last_identifier_segment(table.name).lower()
            qualifiers = {alias, table_last} - {""}
            for node in statement.walk():
                if not isinstance(node, (exp.LT, exp.LTE, exp.GT, exp.GTE, exp.Between)):
                    continue
                column = node.find(exp.Column)
                if column is None:
                    continue
                qualifier = (column.table or "").lower()
                if qualifier and qualifier not in qualifiers:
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
    for table in _read_tables(statement):
        if _table_matches(table, table_name):
            target = table
            break
    if target is None:
        return sql

    alias = target.alias_or_name.lower() if target.alias_or_name else ""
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

    forbidden = {str(item).strip().strip("`").lower() for item in forbidden_sources if item}
    bare_only = all("." not in item for item in forbidden)
    forbidden_last = {item.rsplit(".", 1)[-1] for item in forbidden}
    for statement in statements:
        for table in _read_tables(statement):
            name = table.name
            if not name:
                continue
            qualified = _qualified_table_name(table)
            if is_temp_table(qualified):
                continue
            if "." in qualified:
                blocked = qualified in forbidden or (
                    bare_only and qualified.rsplit(".", 1)[-1] in forbidden
                )
            else:
                blocked = qualified in forbidden or qualified in forbidden_last
            if blocked:
                problems.append(f"源表 `{name}` 未被改写为临时表，仍会读到生产表")
    return problems
