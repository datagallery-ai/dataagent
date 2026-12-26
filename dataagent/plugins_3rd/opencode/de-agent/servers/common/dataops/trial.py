"""Trial-compute orchestration.

A trial run builds the temp table, writes a truncated copy of the delivered
data, runs every deterministic check, captures sample rows and drops the temp
table.  The client owns the transport; this module is the stable seam the MCP
server calls.
"""

from __future__ import annotations

from typing import Any


def run_trial(
    client: Any,
    *,
    target_table: str,
    ddl_sql: str,
    dml_sql: str,
    temp_schema: str,
    partition_col: str,
    partition_date: str,
    row_limit: int,
    sample_size: int,
    checks: list[str],
    correctness_checks: list[str] | None = None,
    primary_key_columns: tuple[str, ...] = (),
    count_fields: frozenset[str] = frozenset(),
    thresholds: dict[str, float] | None = None,
    ratio_fields: frozenset[str] = frozenset(),
    ratio_field_patterns: tuple[str, ...] | None = None,
    count_field_patterns: tuple[str, ...] | None = None,
    negative_exclude_patterns: tuple[str, ...] | None = None,
    quality_enabled: bool = True,
    table_suffix: str = "",
    drop_before_create: bool = True,
    cleanup: bool = True,
) -> dict[str, Any]:
    return client.trial_compute(
        target_table=target_table,
        ddl_sql=ddl_sql,
        dml_sql=dml_sql,
        temp_schema=temp_schema,
        partition_col=partition_col,
        partition_date=partition_date,
        row_limit=row_limit,
        sample_size=sample_size,
        checks=checks,
        correctness_checks=correctness_checks,
        primary_key_columns=primary_key_columns,
        count_fields=count_fields,
        thresholds=thresholds,
        ratio_fields=ratio_fields,
        ratio_field_patterns=ratio_field_patterns,
        count_field_patterns=count_field_patterns,
        negative_exclude_patterns=negative_exclude_patterns,
        quality_enabled=quality_enabled,
        table_suffix=table_suffix,
        drop_before_create=drop_before_create,
        cleanup=cleanup,
    )
