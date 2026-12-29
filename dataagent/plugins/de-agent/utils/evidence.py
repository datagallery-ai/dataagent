"""Session-local, append-only records of semantic service responses."""

import json
import time
from pathlib import Path
from uuid import uuid4

from utils.column_enum_values import schema_columns

_DIAGNOSTIC_KEYS = frozenset({"diagnostic", "diagnostics", "tooltrace", "reasoningtrace"})
_EVIDENCE_CLOCK_SKEW_SECONDS = 5


def evidence_age_is_valid(age_seconds: float, ttl_seconds: float) -> bool:
    """Allow a small backward clock step without accepting distant future dates."""
    return ttl_seconds >= 0 and -_EVIDENCE_CLOCK_SKEW_SECONDS <= age_seconds <= ttl_seconds


def evidence_turn(context) -> dict | None:
    """Capture the owning IR turn before a tool starts blocking I/O."""
    get_state = getattr(context, "get_plugin_state", None)
    if get_state is None:
        return None
    return get_state("de-agent").get("data_task_ir", {}).get("turn")


def evidence_turn_id(context) -> str | None:
    turn = evidence_turn(context)
    return turn["turn_id"] if turn is not None else None


def save_evidence(
    context,
    kind: str,
    query,
    payload,
    *,
    turn_id: str | None = None,
    enum_values_path: Path | None = None,
) -> dict:
    """Persist raw evidence without collapsing equally named tables across databases."""
    folder = context.session.outputs / "metadata"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{kind}_{uuid4().hex}.json"
    record = {"kind": kind, "query": query, "payload": payload, "recorded_at_ns": time.time_ns()}
    if turn_id is not None:
        record["turn_id"] = turn_id
    if enum_values_path is not None:
        record["enum_values_path"] = str(enum_values_path)
    temporary = path.with_suffix(".tmp")
    try:
        temporary.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return {"data": payload, "evidence_path": str(path)}


def read_evidence(
    context,
    *,
    turn_id: str | None = None,
    retrieval_uses: dict[Path, frozenset[str]] | None = None,
) -> list[dict]:
    """Read the current session's complete evidence records in retrieval order."""
    records = []
    directory = (context.session.outputs / "metadata").resolve()
    for path in directory.glob("*.json"):
        record = json.loads(path.read_text(encoding="utf-8"))
        use = retrieval_uses.get(path) if retrieval_uses is not None else None
        if turn_id is not None and record.get("turn_id") != turn_id and use is None:
            continue
        if use is not None and record.get("kind") == "retrieve":
            payload = record["payload"]
            plan = payload.get("dataAccessPlan") if isinstance(payload, dict) else None
            if not isinstance(plan, dict):
                continue
            tables = [
                item
                for item in plan.get("tables") or []
                if isinstance(item, dict) and f"{item.get('db')}.{item.get('table')}" in use
            ]
            if tables != (plan.get("tables") or []):
                # Raw schema and SQL examples have no per-table ownership.
                record = {**record, "payload": {"dataAccessPlan": {"tables": tables}}}
        # Filesystems can give consecutive writes identical mtimes; persist the write time.
        timestamp = record["recorded_at_ns"]
        records.append((timestamp, path.name, record))
    records.sort(key=lambda item: (item[0], item[1]))
    return [record for _, _, record in records]


def retrieval_tables(payload: dict) -> list[dict]:
    """Project coarse retrieval to the legacy table names, descriptions and retention periods."""
    tables = []
    seen = set()
    plan = payload.get("dataAccessPlan") if isinstance(payload, dict) else None
    if not isinstance(plan, dict):
        return tables
    for table in plan.get("tables") or []:
        if not isinstance(table, dict):
            continue
        database, name = table.get("db"), table.get("table")
        if not database or not name or (database, name) in seen:
            continue
        seen.add((database, name))
        tables.append(
            {
                "table": f"{database}.{name}",
                "description": table.get("description", ""),
                "dataRetentionPeriodDays": table.get("dataRetentionPeriodDays"),
            }
        )
    return tables


def model_evidence(context) -> list[dict]:
    """Return deduplicated business evidence, keeping complete raw responses only on disk."""
    records = []
    seen = set()
    # Keep the latest occurrence: A -> B -> A must still leave A as the latest schema.
    for record in reversed(read_evidence(context)):
        payload = record.get("payload")
        if record.get("kind") == "retrieve":
            payload = {"tables": retrieval_tables(payload)}
        elif record.get("kind") == "schema" and record.get("enum_values_path"):
            payload = schema_columns(payload, inline=False)
        projected = {
            "kind": record.get("kind"),
            "query": record.get("query"),
            "payload": _without_diagnostics(payload),
        }
        key = json.dumps(projected, ensure_ascii=False, sort_keys=True)
        if key not in seen:
            seen.add(key)
            records.append(projected)
    return list(reversed(records))


class ArtifactPathError(ValueError):
    """An artifact path escapes the current session's outputs directory."""


def output_file(context, value: str) -> Path:
    """Resolve one artifact under the current session's output directory."""
    root = context.session.outputs.resolve()
    candidate = Path(value)
    path = (candidate if candidate.is_absolute() else root / candidate).resolve()
    if not path.is_relative_to(root):
        raise ArtifactPathError(
            f"Artifact must be inside this session's outputs directory: {root}. "
            f"Received: {value}; resolved: {path}. Use a path under {root}."
        )
    return path


def _without_diagnostics(value):
    if isinstance(value, dict):
        return {
            key: _without_diagnostics(item)
            for key, item in value.items()
            if key.replace("_", "").casefold() not in _DIAGNOSTIC_KEYS
        }
    if isinstance(value, list):
        return [_without_diagnostics(item) for item in value]
    return value
