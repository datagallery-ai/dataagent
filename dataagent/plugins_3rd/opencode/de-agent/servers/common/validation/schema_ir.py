"""Read a session's own CREATE TABLE files into metadata-shaped schema IR.

A table this session just created is not in the metadata service yet, so the
DDL file is the only place its columns are written down.  Without this, a
downstream unit cannot reference an upstream unit's table at all.

The shape matches what the metadata tools return::

    {"db.table": {"column": {"value_type": ..., "description": ..., "example_values": ...}}}
"""

from __future__ import annotations

from pathlib import Path

import sqlglot
from sqlglot import exp

#: Columns of the CREATE TABLE itself; partition columns are kept out so a
#: downstream statement does not select them as ordinary fields.
PARTITION_PROPERTY = exp.PartitionedByProperty


def ddl_to_schema_ir(ddl_sql: str) -> dict[str, dict]:
    """Read a CREATE TABLE statement into the same shape the metadata uses.

    Returns an empty mapping when the SQL is not a CREATE TABLE or cannot be
    parsed, so a broken file never masks the real "missing schema" error.
    """
    try:
        statement = sqlglot.parse_one(ddl_sql, read="hive")
    except (sqlglot.errors.SqlglotError, ValueError):
        return {}
    if not isinstance(statement, exp.Create) or statement.kind.upper() != "TABLE":
        return {}

    target = statement.this
    if isinstance(target, exp.Schema):
        target = target.this
    if not isinstance(target, exp.Table) or not target.parts:
        return {}

    partition = _partition_column_names(statement)
    columns: dict[str, dict] = {}
    for column in statement.find_all(exp.ColumnDef):
        name = column.name
        if name.lower() in partition:
            continue
        columns[name] = {
            "value_type": _column_type(column),
            "description": _column_comment(column),
            "example_values": None,
        }
    return {".".join(part.name for part in target.parts): columns}


def _column_type(column: exp.ColumnDef) -> str:
    """Return a column's declared type."""
    kind = column.args.get("kind")
    if kind is None:
        return "STRING"
    try:
        return kind.sql(dialect="hive")
    except Exception:  # noqa: BLE001
        return "STRING"


def _column_comment(column: exp.ColumnDef) -> str:
    """Return a column's comment, if it has one."""
    for constraint in column.args.get("constraints") or []:
        kind = constraint.args.get("kind")
        if kind is None:
            continue
        literal = kind.this if hasattr(kind, "this") else None
        if isinstance(literal, exp.Literal):
            return str(literal.this)
    return ""


def _partition_column_names(statement: exp.Expression) -> set[str]:
    """Return the partition column names of a CREATE TABLE."""
    for prop in statement.find_all(PARTITION_PROPERTY):
        return {item.name.lower() for item in prop.find_all(exp.ColumnDef)}
    return set()


def session_ddl_schemas(workspace: Path, tables: list[str]) -> dict[str, dict]:
    """Read the schema of tables this session created from their DDL files.

    ``tables`` may be bare names or ``db.table``; matching is case-insensitive
    on the last segment so a caller that only knows ``ads_x`` still finds
    ``biads.ads_x``.
    """
    wanted = {str(table).lower() for table in tables}
    wanted_last = {name.rsplit(".", 1)[-1] for name in wanted}
    schemas: dict[str, dict] = {}
    root = Path(workspace).resolve()
    for path in sorted(root.rglob("create_*.sql")):
        try:
            if not path.resolve().is_relative_to(root):
                continue
            sql = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for table, columns in ddl_to_schema_ir(sql).items():
            lowered = table.lower()
            if lowered in wanted or lowered.rsplit(".", 1)[-1] in wanted_last:
                schemas[table] = columns
    return schemas
