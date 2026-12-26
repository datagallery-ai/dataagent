"""Whitelist validation and quoting for DataOps SQL identifiers.

DataOps validation SQL is assembled from table names, column names and
partition filters.  Some of those values come from the user/agent
(``dataops_validate_data(fields=..., ddl=..., partition_filter=...)``), so an
unchecked value is an injection point.

Two kinds of values, two whitelists:

1. **Identifiers** (table/column) — a single segment ``[A-Za-z_][A-Za-z0-9_]*``.
   Table names may have multiple segments (``db.tbl``) and every segment must
   pass; column names are single-segment only.  ``*`` is always rejected.
2. **Partition filters** — only ``column = 'literal'``.  The DataOps backend
   does not expand ``$date``-style placeholders, and the tool rejects them.

Quoting is per segment: ``db.tbl`` becomes ``` `db`.`tbl` ``` — quoting the
whole reference would make Hive treat it as one identifier.
"""

from __future__ import annotations

import re

__all__ = [
    "UnsafeIdentifierError",
    "is_safe_identifier",
    "is_safe_column_name",
    "is_safe_table_name",
    "quote_column",
    "quote_table",
    "validate_partition_filter",
]


class UnsafeIdentifierError(ValueError):
    """An identifier or filter failed the whitelist; the message is user-facing."""


_SAFE_ID_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PARTITION_FILTER_RE = re.compile(r"^\s*(?P<col>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*'(?P<val>[^']*)'\s*$")


def is_safe_identifier(value: str) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    return bool(_SAFE_ID_RE.match(value.strip()))


def is_safe_column_name(value: str) -> bool:
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    if not stripped or "." in stripped or "*" in stripped:
        return False
    return bool(_SAFE_ID_RE.match(stripped))


def is_safe_table_name(value: str) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    parts = value.strip().split(".")
    if any(not part for part in parts):
        return False
    return all(_SAFE_ID_RE.match(part) for part in parts)


def quote_column(name: str) -> str:
    if not is_safe_column_name(name):
        raise UnsafeIdentifierError(
            f"非法列名 {name!r} —— 列名只允许单段 [A-Za-z_][A-Za-z0-9_]*，"
            "不能带库/表前缀（如 'db.tbl.col'），也不能是 '*'。"
        )
    return f"`{name.strip()}`"


def quote_table(name: str) -> str:
    if not is_safe_table_name(name):
        raise UnsafeIdentifierError(
            f"非法表名 {name!r} —— 表名只允许 [A-Za-z_][A-Za-z0-9_]*，"
            "多段时用 '.' 分隔（如 'db.tbl'），每段都必须是合法标识符。"
        )
    return ".".join(f"`{part}`" for part in name.strip().split("."))


def validate_partition_filter(value: str) -> str:
    """Validate a partition filter and return its normalized form.

    An empty string is allowed and means "explicitly no filter".
    """
    if value is None:
        return ""
    if not isinstance(value, str):
        raise UnsafeIdentifierError(
            f"partition_filter 必须是字符串，实际是 {type(value).__name__}。"
        )
    text = value.strip()
    if not text:
        return ""

    match = _PARTITION_FILTER_RE.match(text)
    if not match:
        raise UnsafeIdentifierError(
            f"partition_filter={value!r} 不符合白名单 —— 只接受 \"列名 = '字面量'\" "
            "这一种形状（如 pt_d = '20261020'）；不接受函数调用、占位符"
            "（$date 等）、多条件拼接或分号。"
        )
    literal = match.group("val")
    if not literal or not re.fullmatch(r"[0-9A-Za-z_:+\-./ ]*", literal):
        raise UnsafeIdentifierError(f"partition_filter={value!r} 的字面量 {literal!r} 含非法字符。")
    return f"{match.group('col')} = '{literal}'"
