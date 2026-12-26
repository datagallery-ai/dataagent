"""Deterministic DataOps mock used until the real transport is wired.

Every response carries ``mock: true`` so callers never mistake it for a real
DataOps run.  Input validation (partition filter, identifiers, columns) mirrors
the real tool contract so the mock still catches argument mistakes.
"""

from __future__ import annotations

import re
from datetime import date, timedelta

from servers.common.checks.dataops_quality import (
    DEFAULT_CHECKS,
    QualityCheckConfig,
    build_check_context,
    build_quality_check_sqls,
    parse_ddl_column_types,
)

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_FULL_TABLE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*$")
_PARTITION = re.compile(r"^\s*pt_d\s*=\s*'(?P<day>\d{8})'\s*$")
_TARGET = re.compile(
    r"(?:CREATE\s+(?:EXTERNAL\s+)?TABLE(?:\s+IF\s+NOT\s+EXISTS)?|"
    r"INSERT\s+(?:OVERWRITE|INTO)\s+(?:TABLE\s+)?)\s*(?P<table>[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*)",
    re.IGNORECASE,
)
_DDL_BODY = re.compile(
    r"CREATE\s+(?:EXTERNAL\s+)?TABLE(?:\s+IF\s+NOT\s+EXISTS)?\s*"
    r"[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*\s*\((?P<body>.*?)\)",
    re.IGNORECASE | re.DOTALL,
)
_DDL_COLUMN = re.compile(r"^`?(?P<name>[A-Za-z_][A-Za-z0-9_]*)`?\s+[A-Za-z]")

MOCK_NOTE = "DataOps mock 模式：未连接真实服务，结果不代表数据正确或 SQL 可执行。"


def default_partition() -> str:
    """Return the default probe partition (seven days ago, ``pt_d``)."""
    day = date.today() - timedelta(days=7)
    return f"pt_d = '{day:%Y%m%d}'"


def _partition_error(value: str) -> str | None:
    match = _PARTITION.match(value)
    if not match:
        return "invalid_partition_filter"
    day = match.group("day")
    try:
        date(int(day[:4]), int(day[4:6]), int(day[6:]))
    except ValueError:
        return "invalid_partition_filter"
    return None


def _target_from_sql(sql: str) -> str:
    match = _TARGET.search(sql or "")
    return match.group("table") if match else ""


def _ddl_fields(sql: str) -> list[str]:
    """Parse column names from the CREATE TABLE body, ignoring nested types."""
    match = _DDL_BODY.search(sql or "")
    if not match:
        return []
    body = match.group("body")
    parts: list[str] = []
    depth = start = 0
    for index, char in enumerate(body):
        if char in "(<":
            depth += 1
        elif char in ")>":
            depth = max(0, depth - 1)
        elif char == "," and depth == 0:
            parts.append(body[start:index])
            start = index + 1
    parts.append(body[start:])
    fields = []
    for part in parts:
        column = _DDL_COLUMN.match(part.strip())
        if column:
            fields.append(column.group("name"))
    return fields


def probe_table(
    table: str,
    columns: list[str] | None,
    *,
    partition_filter: str | None = None,
    sample_size: int = 5,
) -> dict:
    """Return a mocked sample-row response after validating the arguments."""
    name = str(table or "").strip()
    if not name:
        return {"ok": False, "skipped": True, "reason": "empty_table", "table": table}
    if not _FULL_TABLE.match(name):
        return {"ok": False, "skipped": True, "reason": "invalid_table_name", "table": name}
    selected = [str(item or "").strip() for item in (columns or [])]
    selected = [item for item in selected if item]
    if not selected or any(not _IDENTIFIER.match(item) for item in selected):
        return {"ok": False, "skipped": True, "reason": "invalid_columns", "table": name}
    if partition_filter is not None:
        reason = _partition_error(partition_filter)
        if reason:
            return {"ok": False, "skipped": True, "reason": reason, "table": name}
        effective = partition_filter
        auto = None
    else:
        effective = default_partition()
        auto = effective
    try:
        requested = int(sample_size)
    except (TypeError, ValueError):
        requested = 5
    limit = max(1, min(requested, 50))
    quoted = ", ".join(f"`{item}`" for item in selected)
    return {
        "ok": True,
        "mock": True,
        "table": name,
        "rows": [{item: f"mock_{item}" for item in selected}],
        "row_count": 1,
        "job_id": "mock-probe",
        "sql": f"SELECT {quoted} FROM `{name.split('.')[0]}`.`{name.split('.')[1]}` "
        f"WHERE {effective} LIMIT {limit}",
        "elapsed_sec": 0.0,
        "auto_partition_filter": auto,
        "note": MOCK_NOTE,
    }


def _quality_payload(
    table: str,
    ddl_sql: str,
    *,
    sample_size: int,
    checks: list[str] | None,
) -> dict:
    """Build the metric SQL that a real run would execute.

    The mock cannot query data, so metrics stay ``None`` and
    ``metrics_computed`` is ``False``.  Returning the generated SQL makes the
    migration verifiable without pretending the numbers are real.
    """
    column_types = parse_ddl_column_types(ddl_sql)
    fields = list(column_types)
    config = QualityCheckConfig(
        sample_size=sample_size,
        checks=tuple(checks) if checks else DEFAULT_CHECKS,
    )
    statements: list[tuple[str, str]] = []
    if table and fields:
        ctx = build_check_context(
            table,
            fields,
            config=config,
            partition_filter_expr=default_partition(),
            column_types=column_types,
        )
        statements = build_quality_check_sqls(ctx)
    return {
        "ok": None,
        "mock": True,
        "metrics_computed": False,
        "warnings": [],
        "details": {},
        "table_metrics": {"row_count": None},
        "sampled": False,
        "sample_size": sample_size,
        "checks": [name for name, _ in statements],
        "sqls": {name: sql for name, sql in statements},
        "note": f"{MOCK_NOTE} 质量指标未执行（metrics_computed=false）。",
    }


def trial_compute(
    target_table: str = "",
    *,
    dml_path: str | None = None,
    query: str = "",
    ddl_sql: str = "",
    sample_size: int = 10000,
    checks: list[str] | None = None,
) -> dict:
    """Return a mocked scratch-table trial without executing anything."""
    if not dml_path and not str(query or "").strip():
        return {"passed": False, "skipped": True, "reason": "no_dml_path", "mock": True}
    table = target_table or _target_from_sql(query) or _target_from_sql(ddl_sql)
    return {
        "passed": True,
        "skipped": False,
        "reason": "mock_mode",
        "mock": True,
        "target_table": table,
        "dml_path": dml_path,
        "quality_check": _quality_payload(table, ddl_sql, sample_size=sample_size, checks=checks),
        "note": MOCK_NOTE,
    }


def validate_data(
    sql: str = "",
    *,
    sql_file_path: str | None = None,
    target_table: str = "",
    partition_filter: str = "",
    sample_size: int = 10000,
    checks: list[str] | None = None,
) -> dict:
    """Return a mocked read-only data validation result."""
    text = str(sql or "").strip()
    if not text and not sql_file_path and not str(target_table or "").strip():
        return {"ok": False, "skipped": True, "reason": "no_sql", "mock": True}
    table = str(target_table or "").strip() or _target_from_sql(text)
    if not table:
        return {"ok": False, "skipped": True, "reason": "no_target_table", "mock": True}
    if not _FULL_TABLE.match(table):
        return {"ok": False, "skipped": True, "reason": "invalid_table_name", "mock": True}
    if partition_filter:
        reason = _partition_error(partition_filter)
        if reason:
            return {"ok": False, "skipped": True, "reason": reason, "mock": True}
    if text.upper().startswith("CREATE"):
        field_source = "ddl"
    elif text.upper().startswith("INSERT"):
        field_source = "dml"
    else:
        field_source = "target_table"
    fields = _ddl_fields(text) if field_source == "ddl" else []
    quality = _quality_payload(
        table,
        text if field_source == "ddl" else "",
        sample_size=sample_size,
        checks=checks,
    )
    return {
        "ok": None,
        "mock": True,
        "skipped": False,
        "reason": None,
        "target_table": table,
        "field_source": field_source,
        "fields": fields,
        "warnings": [],
        "details": {},
        "table_metrics": {"row_count": None},
        "checks": quality["checks"],
        "sqls": quality["sqls"],
        "metrics_computed": False,
        "markdown": "（mock 模式未执行指标 SQL，无真实指标）",
        "note": quality["note"],
    }
