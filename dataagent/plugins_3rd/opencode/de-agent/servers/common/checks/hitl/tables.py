"""Confirmed/rejected source-table ledger shared with later gates.

The ledger lives under ``state/`` so another process (hook or MCP) can reuse
the HITL decision without replaying the conversation.
"""

from __future__ import annotations

import json
from pathlib import Path

_CONFIRMED = "confirmed_tables.json"
_REJECTED = "rejected_tables.json"


def _state_path(root: Path, name: str) -> Path:
    return Path(root) / "state" / name


def _read_json(path: Path, default):
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default
    return payload


def _write_json(path: Path, payload) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except OSError:
        return


def read_confirmed(root: Path) -> dict[str, list[str]]:
    """Return ``{"db.table": [columns]}`` from the confirmed ledger."""
    payload = _read_json(_state_path(root, _CONFIRMED), {})
    if not isinstance(payload, dict):
        return {}
    return {
        str(table): [str(column) for column in columns] if isinstance(columns, list) else []
        for table, columns in payload.items()
    }


def read_rejected(root: Path) -> list[str]:
    """Return the rejected source-table list in rejection order."""
    payload = _read_json(_state_path(root, _REJECTED), [])
    if not isinstance(payload, list):
        return []
    return [str(table) for table in payload if str(table).strip()]


def _schema_columns(root: Path, table: str) -> list[str]:
    """Best-effort columns for a confirmed table from metadata evidence."""
    try:
        from ..sql_query_checks import load_schema_evidence
    except ImportError:
        return []
    try:
        schema, _ = load_schema_evidence(root)
    except (ValueError, OSError):
        return []
    columns = schema.get(table, {}).get("columns", {})
    if not columns and "." in table:
        columns = schema.get(table.rsplit(".", 1)[-1], {}).get("columns", {})
    return list(columns) if isinstance(columns, dict) else []


def record_confirmed(root: Path, tables: list[str]) -> dict[str, list[str]]:
    """Merge tables into the confirmed ledger, preserving known columns."""
    ledger = read_confirmed(root)
    for table in tables:
        if table and table not in ledger:
            ledger[table] = _schema_columns(root, table)
    _write_json(_state_path(root, _CONFIRMED), ledger)
    return ledger


def record_rejected(root: Path, tables: list[str]) -> list[str]:
    """Append tables to the rejected ledger without duplicating rows."""
    ledger = read_rejected(root)
    for table in tables:
        if table and table not in ledger:
            ledger.append(table)
    _write_json(_state_path(root, _REJECTED), ledger)
    return ledger


def rejection_count(root: Path, table: str) -> int:
    """Number of times one table was explicitly rejected by HITL."""
    return read_rejected(root).count(table)


def rejected_reflow_hint(root: Path, mentioned: list[str]) -> str:
    """Return an escalation sentence when a rejected table is proposed again."""
    rejected = set(read_rejected(root))
    repeated = [table for table in mentioned if table in rejected]
    if not repeated:
        return ""
    names = "、".join(repeated)
    return (
        f"{names} 之前已被明确拒绝，不能再作为源表；"
        "如确有新证据支持，请升级为人工确认并说明证据差异，否则请换用未拒绝的候选。"
    )
