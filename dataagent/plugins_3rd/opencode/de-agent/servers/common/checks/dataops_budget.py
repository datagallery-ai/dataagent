"""Per-SQL DataOps validation budget shared by ``checks`` and ``dataops``.

The budget is keyed by the DDL/DML content hash, not by file path or tool call,
so editing SQL starts a new budget while re-checking the same SQL does not.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

DEFAULT_MAX_ATTEMPTS = 5


class BudgetExhausted(RuntimeError):
    """No DataOps attempts remain for this SQL pair."""


def identity(ddl: str, dml: str) -> str:
    """Return the content hash used as the budget key."""
    payload = json.dumps({"ddl": ddl, "dml": dml}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _path(workspace: Path) -> Path:
    folder = workspace / "state"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "dataops_budget.json"


def _load(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _save(path: Path, payload: dict) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def read_budget(workspace: Path, key: str) -> dict:
    """Return the stored budget entry for one SQL pair."""
    return _load(_path(workspace)).get(key, {})


def reserve_attempt(
    workspace: Path,
    key: str,
    kind: str,
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> int:
    """Increment and return the attempt number, or raise when the budget is spent."""
    if kind not in {"ddl", "dml"}:
        raise ValueError("kind must be ddl or dml")
    limit = max(1, min(20, int(max_attempts)))
    path = _path(workspace)
    payload = _load(path)
    entry = payload.setdefault(key, {})
    attempts = entry.setdefault(kind, {"attempt": 0, "records": []})
    attempt = int(attempts.get("attempt", 0)) + 1
    if attempt > limit:
        raise BudgetExhausted(f"DataOps {kind}: {limit} attempts exhausted")
    attempts["attempt"] = attempt
    _save(path, payload)
    return attempt


def record_result(workspace: Path, key: str, kind: str, record: dict) -> None:
    """Append one attempt result and remember whether the pair already passed."""
    path = _path(workspace)
    payload = _load(path)
    entry = payload.setdefault(key, {})
    attempts = entry.setdefault(kind, {"attempt": 0, "records": []})
    attempts.setdefault("records", []).append(record)
    if record.get("status") == "PASS":
        entry["passed"] = True
    _save(path, payload)


def passed(workspace: Path, key: str) -> bool:
    """Return whether this exact SQL pair already passed DataOps validation."""
    return bool(_load(_path(workspace)).get(key, {}).get("passed"))
