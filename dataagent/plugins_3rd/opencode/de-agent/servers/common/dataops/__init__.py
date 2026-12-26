"""Deterministic DataOps platform adaptation (no model access).

This package owns everything that composes SQL and talks to DataOps:
transport, SQL rewriting, schema resolution, execution and the quality-check
engine.  Model-driven steps (common-sense judgement, reconciliation SQL
generation, self-correction) stay in the plugin's main flow — this package only
returns structured evidence for them.
"""

from __future__ import annotations

from .contracts import (
    SEVERITY_ERROR,
    SEVERITY_WARNING,
    CorrectnessViolation,
    violations_from_dicts,
)
from .identifiers import (
    UnsafeIdentifierError,
    is_safe_column_name,
    is_safe_identifier,
    is_safe_table_name,
    quote_column,
    quote_table,
    validate_partition_filter,
)
from .log_utils import (
    bound_error_excerpt,
    bound_error_fields,
    bound_text,
    describe_exception,
)

__all__ = [
    "SEVERITY_ERROR",
    "SEVERITY_WARNING",
    "CorrectnessViolation",
    "UnsafeIdentifierError",
    "bound_error_excerpt",
    "bound_error_fields",
    "bound_text",
    "describe_exception",
    "is_safe_column_name",
    "is_safe_identifier",
    "is_safe_table_name",
    "quote_column",
    "quote_table",
    "validate_partition_filter",
    "violations_from_dicts",
]
