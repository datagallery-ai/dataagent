"""Data-validation orchestration: trial path and direct-table fallback.

Two paths, chosen by the caller:

* **trial** — a workspace deliverable exists.  Build a temp table, run the
  delivered INSERT (truncated), check the produced data, drop the temp table.
* **direct_table** — no deliverable, only a table name.  Read the real table
  read-only; never create, insert or modify anything.

Both paths return the same shape: ``quality_check`` + ``evidence`` + a fixed
Markdown ``markdown`` report.  Model-driven steps (common sense, reconciliation,
self-correction) are left to the main flow.
"""

from __future__ import annotations

from typing import Any

from servers.common.checks.dataops_report import render_fixed_report

from .evidence import build_evidence, extract_source_tables
from .identifiers import (
    UnsafeIdentifierError,
    is_safe_column_name,
    is_safe_table_name,
    validate_partition_filter,
)
from .rewrite import extract_insert_target_table, partition_date_for_quality
from .schema import (
    DEFAULT_EXCLUDE_FIELDS,
    SchemaResolutionError,
    UserFieldError,
    exclude_columns,
    extract_ddl_target_table,
    resolve_columns,
)


def _default_partition(partition_col: str, partition_date: str) -> str:
    return f"{partition_col} = '{partition_date}'"


def run_direct_validation(
    client: Any,
    *,
    target_table: str = "",
    sql: str = "",
    ddl_sql: str = "",
    fields: Any = None,
    partition_filter: str = "",
    partition_col: str = "pt_d",
    partition_date: str = "",
    sample_size: int = 10_000,
    checks: list[str] | None = None,
    correctness_checks: list[str] | None = None,
    primary_key_columns: tuple[str, ...] = (),
    count_fields: frozenset[str] = frozenset(),
    exclude_fields: tuple[str, ...] | None = None,
    thresholds: dict[str, float] | None = None,
    ratio_fields: frozenset[str] = frozenset(),
    ratio_field_patterns: tuple[str, ...] | None = None,
    count_field_patterns: tuple[str, ...] | None = None,
    negative_exclude_patterns: tuple[str, ...] | None = None,
    quality_enabled: bool = True,
    semantic_client: Any = None,
) -> dict[str, Any]:
    """Read-only validation of a real target table."""
    table = (
        target_table or extract_ddl_target_table(ddl_sql) or extract_insert_target_table(sql) or ""
    )
    if not table:
        return {
            "ok": False,
            "skipped": True,
            "reason": "missing_target_table",
            "mode": "direct_table",
            "mock": False,
        }

    if not is_safe_table_name(table) or not is_safe_column_name(partition_col):
        return dict(
            ok=False, skipped=True, reason="invalid_identifier", mode="direct_table", mock=False
        )
    try:
        resolved_fields, column_types, resolved_pk, source = resolve_columns(
            target_table=table,
            user_fields=fields,
            ddl_sql=ddl_sql,
            client=semantic_client,
        )
    except UserFieldError as exc:
        return {
            "ok": False,
            "skipped": True,
            "reason": "invalid_fields",
            "error": str(exc),
            "mode": "direct_table",
            "mock": False,
        }
    except SchemaResolutionError as exc:
        return {
            "ok": False,
            "skipped": True,
            "reason": "schema_unavailable",
            "error": str(exc),
            "mode": "direct_table",
            "mock": False,
        }

    try:
        effective_filter = validate_partition_filter(partition_filter)
    except UnsafeIdentifierError as exc:
        return {
            "ok": False,
            "skipped": True,
            "reason": "invalid_partition_filter",
            "error": str(exc),
            "mode": "direct_table",
            "mock": False,
        }
    if not effective_filter:
        import re

        match = re.search(r"(?i)PARTITIONED\s+BY\s*\(\s*[^\w]?(\w+)", ddl_sql)
        if match:
            partition_col = match[1]
        effective_filter = _default_partition(
            partition_col, partition_date or partition_date_for_quality()
        )

    if not all(is_safe_column_name(name) for name in resolved_fields):
        return dict(
            ok=False, skipped=True, reason="invalid_columns", mode="direct_table", mock=False
        )
    pk = tuple(primary_key_columns) or resolved_pk
    if hasattr(client, "resolve_keys"):
        pk = client.resolve_keys(resolved_fields, pk) or client.resolve_keys(
            resolved_fields, resolved_pk
        )
    coverage_fields = exclude_columns(
        resolved_fields,
        frozenset(exclude_fields) if exclude_fields is not None else DEFAULT_EXCLUDE_FIELDS,
    )
    coverage_types = {name: column_types.get(name, "") for name in coverage_fields}

    quality = client.run_quality(
        table,
        coverage_types,
        partition_col=partition_col,
        partition_date=partition_date or partition_date_for_quality(),
        partition_filter_expr=effective_filter,
        sample_size=sample_size,
        checks=list(checks or []),
        correctness_checks=correctness_checks,
        primary_key_columns=pk,
        count_fields=count_fields,
        thresholds=thresholds,
        ratio_fields=ratio_fields,
        ratio_field_patterns=ratio_field_patterns,
        count_field_patterns=count_field_patterns,
        negative_exclude_patterns=negative_exclude_patterns,
        quality_enabled=quality_enabled,
    )

    from servers.common.checks.dataops_examples import (
        capture_duplicate_keys,
        capture_sample_rows,
    )

    sample_fields = list(dict.fromkeys([*coverage_fields, *pk]))
    sample_rows = capture_sample_rows(
        client,
        table,
        sample_fields,
        partition_filter=effective_filter,
        limit=getattr(client, "sample_rows", 20),
    )
    duplicate_keys = capture_duplicate_keys(client, table, pk, partition_filter=effective_filter)
    evidence = build_evidence(
        quality_check=quality,
        sample_rows=sample_rows,
        duplicate_keys=duplicate_keys,
        source_tables=extract_source_tables(sql, target_table=table),
        primary_key_columns=pk,
        checks=list(checks or []),
        correctness_checks=correctness_checks,
    )

    data = {
        "mode": "direct_table",
        "target_table": table,
        "partition_filter": effective_filter,
        "sample_size": sample_size,
        "primary_key_columns": list(pk),
        "checks": list(checks or []),
        "correctness_checks": list(correctness_checks or []),
        "quality_check": quality,
        "evidence": evidence,
        "field_source": source,
        "fields": resolved_fields,
        "ok": quality.get("ok"),
        "skipped": False,
        "mock": False,
    }
    quality.update(
        sample_rows=data["evidence"].get("sample_rows", []),
        duplicate_keys=data["evidence"].get("duplicate_keys", []),
    )
    data["markdown"] = render_fixed_report(data)
    return data


def run_trial_validation(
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
    checks: list[str] | None = None,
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
    """Trial path: temp table + delivered INSERT + all checks."""
    result = client.trial_compute(
        target_table=target_table,
        ddl_sql=ddl_sql,
        dml_sql=dml_sql,
        temp_schema=temp_schema,
        partition_col=partition_col,
        partition_date=partition_date,
        row_limit=row_limit,
        sample_size=sample_size,
        checks=list(checks or []),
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
    quality = result.get("quality_check") or {}
    data = {
        "mode": "trial",
        "target_table": target_table,
        "temp_table": result.get("temp_table"),
        "partition_filter": quality.get("partition_filter", ""),
        "jobs": result.get("jobs", []),
        "sample_size": sample_size,
        "primary_key_columns": quality.get("primary_key_columns", list(primary_key_columns)),
        "checks": list(checks or []),
        "correctness_checks": list(correctness_checks or []),
        "quality_check": quality,
        "evidence": result.get("evidence") or {},
        "ok": quality.get("ok"),
        "passed": result.get("passed"),
        "skipped": result.get("skipped", False),
        "mock": result.get("mock", False),
    }
    quality.update(
        sample_rows=data["evidence"].get("sample_rows", []),
        duplicate_keys=data["evidence"].get("duplicate_keys", []),
    )
    data["markdown"] = render_fixed_report(data)
    return data
