"""Deterministic row comparison for source reconciliation.

The main flow generates the read-only reconciliation SELECT; this module only
checks that the SQL is safe to run and compares the returned values with the
feature table's sampled rows.  Keeping the comparison deterministic means the
"matches / does not match" conclusion never depends on model wording.
"""

from __future__ import annotations

import re
from typing import Any

_READ_ONLY_RE = re.compile(r"^\s*(?:SELECT|WITH)\b", re.IGNORECASE)
_WRITE_KEYWORDS = re.compile(
    r"\b(?:INSERT|UPDATE|DELETE|DROP|CREATE|ALTER|TRUNCATE|MERGE|GRANT|REVOKE|"
    r"OVERWRITE|LOAD|REPLACE)\b",
    re.IGNORECASE,
)
_NUMERIC_RE = re.compile(r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?")


def is_read_only_sql(sql: str) -> bool:
    """Whether ``sql`` is a single read-only SELECT/WITH statement."""
    text = (sql or "").strip()
    if not text or not _READ_ONLY_RE.match(text):
        return False
    # A single trailing semicolon is fine; an interior one means multiple
    # statements, which is not allowed.
    body = text.rstrip().rstrip(";")
    if ";" in body:
        return False
    return not _WRITE_KEYWORDS.search(body)


def extract_numeric_candidates(value: Any) -> list[float]:
    """Pull numeric values out of a cell (``"3.0"`` / ``"3 (2)"`` / ``3``)."""
    if isinstance(value, bool):
        return []
    if isinstance(value, (int, float)):
        return [float(value)]
    text = str(value or "").strip()
    if not text:
        return []
    return [float(match) for match in _NUMERIC_RE.findall(text)]


def matches_with_rounding(
    left: Any,
    right: Any,
    tolerance: float = 1e-3,
    *,
    relative_tolerance: float | None = None,
    absolute_tolerance: float | None = None,
) -> bool:
    """Compare two cells, allowing rounding differences for numerics.

    With ``relative_tolerance`` / ``absolute_tolerance`` the usual
    ``|a-b| <= atol + rtol*|b|`` rule applies; otherwise ``tolerance`` is an
    absolute bound.
    """
    if left is None and right is None:
        return True
    if left is None or right is None:
        return False
    if str(left).strip() == str(right).strip():
        return True
    left_numbers = extract_numeric_candidates(left)
    right_numbers = extract_numeric_candidates(right)
    if left_numbers and right_numbers:
        a, b = left_numbers[0], right_numbers[0]
        if relative_tolerance is not None or absolute_tolerance is not None:
            rtol = relative_tolerance or 0.0
            atol = absolute_tolerance or 0.0
            return abs(a - b) <= atol + rtol * abs(b)
        return abs(a - b) <= tolerance
    return False


def _normalize_key(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def compare_rows(
    feature_rows: list[dict[str, Any]],
    source_rows: list[dict[str, Any]],
    *,
    fields: list[str],
    key_columns: tuple[str, ...] = (),
    tolerance: float = 1e-3,
    relative_tolerance: float | None = None,
    absolute_tolerance: float | None = None,
) -> list[dict[str, Any]]:
    """Compare feature rows with source rows, keyed by ``key_columns``.

    Returns one comparison dict per feature row:
    ``{"key": ..., "matched": bool, "fields": {name: {"feature": ..., "source": ..., "match": bool}}}``
    """
    source_by_key: dict[tuple[str, ...], dict[str, Any]] = {}
    for row in source_rows:
        key = tuple(_normalize_key(row.get(column)) for column in key_columns)
        source_by_key[key] = row

    comparisons: list[dict[str, Any]] = []
    for index, feature_row in enumerate(feature_rows):
        key = tuple(_normalize_key(feature_row.get(column)) for column in key_columns)
        source_row = source_by_key.get(key) if key_columns else None
        if source_row is None and not key_columns and index < len(source_rows):
            source_row = source_rows[index]
        field_results: dict[str, Any] = {}
        all_match = source_row is not None
        for name in fields:
            feature_value = feature_row.get(name)
            source_value = source_row.get(name) if source_row is not None else None
            matched = (
                source_row is not None
                and name in source_row
                and name in feature_row
                and matches_with_rounding(
                    feature_value,
                    source_value,
                    tolerance,
                    relative_tolerance=relative_tolerance,
                    absolute_tolerance=absolute_tolerance,
                )
            )
            field_results[name] = {
                "missing": source_row is None or name not in source_row or name not in feature_row,
                "feature": feature_value,
                "source": source_value,
                "match": matched,
            }
            all_match = all_match and matched
        comparisons.append(
            {
                "key": "|".join(key) if key else str(index),
                "matched": all_match,
                "fields": field_results,
            }
        )
    return comparisons
