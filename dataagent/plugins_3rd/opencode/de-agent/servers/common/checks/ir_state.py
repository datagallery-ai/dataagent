"""File-backed DataTaskIR state.

Two processes own two different files so they never race on the same document:

* ``state/ir.json`` is written by the ``update_ir`` hook (tasks, queue, counters);
* ``state/ir_fields.json`` is written by the ``update_ir_fields`` MCP tool.

Readers merge both, and fall back to ``state/ir_last_good.json`` when either
document is corrupted.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from ..session_paths import ir_path

FIELD_IDS = (
    "identity",
    "sources",
    "time_context",
    "output_features",
    "pipeline",
    "sequence",
)
LAST_GOOD_FILE = "ir_last_good.json"
FIELDS_FILE = "ir_fields.json"


def _read_json(path: Path) -> tuple[dict | None, bool]:
    """Return ``(payload, degraded)``; ``degraded`` means the file is corrupt."""
    if not path.is_file():
        return None, False
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, True
    return (payload if isinstance(payload, dict) else None), False


def _write_json(path: Path, payload: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)
    return path


def fields_path(workspace: Path) -> Path:
    return workspace / "state" / FIELDS_FILE


def last_good_path(workspace: Path) -> Path:
    return workspace / "state" / LAST_GOOD_FILE


def read_state(workspace: Path) -> dict | None:
    """Return the stored IR document, or ``None`` when it has not been written."""
    return _read_json(ir_path(workspace))[0]


read_raw_state = read_state


def write_state(workspace: Path, payload: dict) -> Path:
    """Atomically replace the IR document."""
    return _write_json(ir_path(workspace), payload)


def _normalize_entry(value: object) -> dict:
    entry = value if isinstance(value, dict) else {"value": value}
    unresolved = entry.get("unresolved")
    if isinstance(unresolved, str):
        unresolved = [unresolved]
    elif not isinstance(unresolved, list):
        unresolved = []
    return {
        "value": entry.get("value"),
        "unresolved": [str(item).strip() for item in unresolved if str(item).strip()],
        "question": str(entry.get("question") or "").strip(),
        "rationale": str(entry.get("rationale") or "").strip(),
        "provenance": str(entry.get("provenance") or "").strip(),
    }


def normalize_fields(fields: dict) -> dict:
    """Keep only known field_ids and normalize their shape."""
    return {
        field_id: _normalize_entry(fields[field_id]) for field_id in FIELD_IDS if field_id in fields
    }


def read_fields(workspace: Path) -> dict | None:
    payload, _ = _read_json(fields_path(workspace))
    if payload is None:
        return None
    fields = payload.get("fields")
    return normalize_fields(fields) if isinstance(fields, dict) else {}


def write_fields(workspace: Path, fields: dict, *, replace: bool = False, source: str = "") -> dict:
    """Merge or replace ``state/ir_fields.json``; returns the written fields."""
    normalized = normalize_fields(fields)
    if source:
        for entry in normalized.values():
            if not entry["provenance"]:
                entry["provenance"] = source
    current = {} if replace else (read_fields(workspace) or {})
    current.update(normalized)
    payload = {
        "version": 1,
        "fields": current,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    _write_json(fields_path(workspace), payload)
    return current


def read_last_good(workspace: Path) -> dict | None:
    payload, _ = _read_json(last_good_path(workspace))
    return payload


def write_last_good(workspace: Path, fields: dict, queue: list[dict]) -> Path:
    return _write_json(
        last_good_path(workspace),
        {
            "fields": fields,
            "hitl_queue": queue,
            "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        },
    )


def read_merged_state(workspace: Path) -> dict:
    """Merge raw IR, structured fields and the last-good snapshot.

    The returned document always has ``tasks``, ``fields`` and ``degraded``;
    callers can write ``hitl_queue``/counters back through ``write_state``.
    """
    raw, raw_degraded = _read_json(ir_path(workspace))
    fields_doc, fields_degraded = _read_json(fields_path(workspace))
    fields: dict | None = None
    if fields_doc is not None and isinstance(fields_doc.get("fields"), dict):
        fields = normalize_fields(fields_doc["fields"])
    degraded = raw_degraded or fields_degraded
    source = "workspace"
    if (raw is None and raw_degraded) or (fields is None and fields_degraded):
        last_good = read_last_good(workspace)
        if last_good is not None:
            degraded = True
            source = "last_good"
            if fields is None and isinstance(last_good.get("fields"), dict):
                fields = normalize_fields(last_good["fields"])
    merged = dict(raw or {})
    merged["tasks"] = list(merged.get("tasks", []))
    merged["fields"] = fields or {}
    merged["degraded"] = degraded
    merged["state_source"] = source
    return merged


def record_task(existing: dict | None, payload: dict) -> dict:
    """Merge one TaskCreate/TaskUpdate event into the IR document."""
    state = dict(existing or {})
    # ``fields`` lives in ir_fields.json; never persist it into ir.json.
    state.pop("fields", None)
    state.pop("degraded", None)
    state.pop("state_source", None)
    tasks = list(state.get("tasks", []))
    args = payload.get("tool_input") or {}
    if payload.get("tool_name") == "TaskCreate":
        tasks.append(
            {
                "subject": args.get("subject", ""),
                "description": args.get("description", ""),
                "status": "pending",
            }
        )
    elif payload.get("tool_name") == "TaskUpdate":
        task_id = str(args.get("taskId", ""))
        state["last_update"] = {"task_id": task_id, "status": args.get("status", "")}
        for key in ("subject", "description"):
            if key in args:
                state["last_update"][key] = args[key]
    state["tasks"] = tasks
    return state
