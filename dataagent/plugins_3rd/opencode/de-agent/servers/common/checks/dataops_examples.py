"""Capture concrete sample rows for the data-quality report.

A "0 violations" conclusion is only credible if the report shows the actual
values the checks ran on.  These helpers issue small read-only queries against
the validated table and return plain dicts; the caller decides how to render
them.
"""

from __future__ import annotations

from typing import Any

from servers.common.dataops.identifiers import quote_column, quote_table

MAX_DUPLICATE_GROUPS = 10


def _where(partition_filter: str, extra: str = "") -> str:
    parts = [part for part in (partition_filter, extra) if part]
    return f" WHERE {' AND '.join(parts)}" if parts else ""


def capture_sample_rows(
    client: Any,
    table: str,
    fields: list[str],
    *,
    partition_filter: str = "",
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Read up to ``limit`` rows of the validated columns."""
    columns = [name for name in fields if name]
    if not columns:
        return []
    try:
        select = ", ".join(quote_column(name) for name in columns)
        sql = (
            f"SELECT {select} FROM {quote_table(table)}"
            f"{_where(partition_filter)} LIMIT {max(1, int(limit))}"
        )
        rows = client.query(sql)
    except Exception:  # noqa: BLE001 - examples are best-effort evidence
        return []
    return [row for row in rows if isinstance(row, dict)]


def capture_duplicate_keys(
    client: Any,
    table: str,
    primary_key_columns: tuple[str, ...],
    *,
    partition_filter: str = "",
    limit: int = MAX_DUPLICATE_GROUPS,
) -> list[dict[str, Any]]:
    """Return duplicate primary-key groups with their row counts."""
    if not primary_key_columns:
        return []
    try:
        columns = ", ".join(quote_column(name) for name in primary_key_columns)
        not_null = " AND ".join(f"{quote_column(name)} IS NOT NULL" for name in primary_key_columns)
        sql = (
            f"SELECT {columns}, COUNT(1) AS dup_rows FROM {quote_table(table)}"
            f"{_where(partition_filter, not_null)}"
            f" GROUP BY {columns} HAVING COUNT(1) > 1"
            f" ORDER BY dup_rows DESC LIMIT {max(1, int(limit))}"
        )
        rows = client.query(sql)
    except Exception:  # noqa: BLE001
        return []
    return [row for row in rows if isinstance(row, dict)]


def format_row(row: dict[str, Any], limit: int = 8) -> str:
    """Render one sample row as ``k=v, k=v`` (bounded number of columns)."""
    parts = [f"{key}={value}" for key, value in list(row.items())[:limit]]
    return "，".join(parts) if parts else "（空行）"
