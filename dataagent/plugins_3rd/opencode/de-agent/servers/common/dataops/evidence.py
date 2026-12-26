"""Assemble the structured evidence bundle returned to the main flow.

The MCP server never calls a model.  Instead it returns everything the main
flow needs to make the model-driven judgements: sampled rows, source tables,
primary keys, which checks ran / were skipped, and the exact SQL submitted.
"""

from __future__ import annotations

import logging
from typing import Any

import sqlglot
from sqlglot import exp

logger = logging.getLogger(__name__)


def extract_source_tables(sql: str, *, target_table: str = "") -> list[str]:
    """Return physical source tables referenced by an INSERT/SELECT.

    CTE names and the target table are excluded.  Parsing failure returns an
    empty list (the caller records "无法验证" rather than guessing).
    """
    if not sql:
        return []
    try:
        tree = sqlglot.parse_one(sql, read="hive")
    except Exception as exc:  # noqa: BLE001
        logger.debug("[evidence] source-table parse failed: %r", exc)
        return []

    cte_names = set()
    for with_clause in tree.find_all(exp.With):
        for cte in with_clause.expressions:
            alias = cte.alias_or_name
            if alias:
                cte_names.add(alias.lower())

    target = (target_table or "").rsplit(".", 1)[-1].lower()
    tables: list[str] = []
    for table in tree.find_all(exp.Table):
        name = table.name
        if not name:
            continue
        lowered = name.lower()
        if lowered in cte_names or lowered == target:
            continue
        db = table.db
        ref = f"{db}.{name}" if db else name
        if ref not in tables:
            tables.append(ref)
    return tables


def build_evidence(
    *,
    quality_check: dict[str, Any],
    sample_rows: list[dict[str, Any]] | None = None,
    duplicate_keys: list[dict[str, Any]] | None = None,
    source_tables: list[str] | None = None,
    primary_key_columns: tuple[str, ...] = (),
    checks: list[str] | None = None,
    correctness_checks: list[str] | None = None,
) -> dict[str, Any]:
    """Build the evidence dict embedded in tool results."""
    return {
        "ok": quality_check.get("ok"),
        "sample_rows": sample_rows or [],
        "duplicate_keys": duplicate_keys or [],
        "source_tables": source_tables or [],
        "primary_key_columns": list(primary_key_columns),
        "checks": list(checks or []),
        "correctness_checks": list(correctness_checks or []),
        "violations": list(quality_check.get("violations") or []),
        "warnings": list(quality_check.get("warnings") or []),
        "details": dict(quality_check.get("details") or {}),
        "table_metrics": dict(quality_check.get("table_metrics") or {}),
        "check_examples": dict(quality_check.get("check_examples") or {}),
        "sample_size": quality_check.get("sample_size"),
        "skipped_checks": dict(quality_check.get("skipped_checks") or {}),
        "failed_checks": dict(quality_check.get("failed_checks") or {}),
        "metrics_computed": bool(quality_check.get("metrics_computed")),
        "sqls": dict(quality_check.get("sqls") or {}),
    }
