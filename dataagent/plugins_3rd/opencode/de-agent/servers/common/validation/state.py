"""Track which delivery units were validated, and whether the result still holds.

The ledger lives in the session's ``state/`` directory so it survives across
turns.  In this port the ledger is advisory only: every chain run re-executes
all units, so a stale verdict can never make a consumer read a scratch table
the producer did not create.  The ledger answers two questions for the reminder
hook and the final report:

* is this unit's current SQL the same SQL that passed before?
* did an upstream change, which invalidates this unit's result?
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from servers.common.session_paths import state_dir, write_json

#: File name of the ledger inside the session's ``state`` directory.
LEDGER_NAME = "sql_validation_ledger.json"

#: Ledger format version.
LEDGER_VERSION = 1


def digest_text(text: str | None) -> str:
    """Return a stable digest of one SQL text."""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def ledger_path(workspace: Path) -> Path:
    """Path of the cross-turn validation ledger."""
    return state_dir(workspace) / LEDGER_NAME


@dataclass
class UnitLedger:
    """What is known about one delivery unit across turns."""

    id: str
    target_table: str
    ddl: str = ""
    dml: str = ""
    digest: dict[str, str] = field(default_factory=dict)
    last_validated_turn: int = 0
    last_validated_digest: dict[str, str] = field(default_factory=dict)
    status: str = "NEW"
    mode: str = "full"
    upstream: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize for the ledger file."""
        return {
            "id": self.id,
            "target_table": self.target_table,
            "ddl": self.ddl,
            "dml": self.dml,
            "digest": dict(self.digest),
            "last_validated_turn": self.last_validated_turn,
            "last_validated_digest": dict(self.last_validated_digest),
            "status": self.status,
            "mode": self.mode,
            "upstream": list(self.upstream),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> UnitLedger:
        """Read one entry from the ledger file."""
        return cls(
            id=str(payload.get("id") or ""),
            target_table=str(payload.get("target_table") or ""),
            ddl=str(payload.get("ddl") or ""),
            dml=str(payload.get("dml") or ""),
            digest=dict(payload.get("digest") or {}),
            last_validated_turn=int(payload.get("last_validated_turn") or 0),
            last_validated_digest=dict(payload.get("last_validated_digest") or {}),
            status=str(payload.get("status") or "NEW"),
            mode=str(payload.get("mode") or "full"),
            upstream=list(payload.get("upstream") or []),
        )


class Ledger:
    """The cross-turn record of every delivery unit."""

    def __init__(self, path: Path, turn: int) -> None:
        self.path = Path(path)
        self.turn = turn
        self.units: dict[str, UnitLedger] = {}

    @classmethod
    def load(cls, workspace: Path, *, turn: int) -> Ledger:
        """Read the ledger, or start an empty one."""
        ledger = cls(ledger_path(workspace), turn)
        if not ledger.path.is_file():
            return ledger
        try:
            payload = json.loads(ledger.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ledger
        if not isinstance(payload, dict) or payload.get("version") != LEDGER_VERSION:
            return ledger
        entries = payload.get("units")
        if not isinstance(entries, dict):
            return ledger
        for unit_id, entry in entries.items():
            if isinstance(entry, dict):
                ledger.units[str(unit_id)] = UnitLedger.from_dict(entry)
        return ledger

    def save(self) -> None:
        """Persist the ledger."""
        write_json(
            self.path,
            {
                "version": LEDGER_VERSION,
                "turn": self.turn,
                "units": {unit_id: entry.to_dict() for unit_id, entry in self.units.items()},
            },
        )

    def entry(self, unit_id: str) -> UnitLedger | None:
        """Return one unit's record."""
        return self.units.get(unit_id)

    def record(self, entry: UnitLedger) -> None:
        """Store one unit's record."""
        self.units[entry.id] = entry

    def is_validated(self, unit_id: str, digest: dict[str, str]) -> bool:
        """Whether the current SQL is exactly what passed before."""
        entry = self.units.get(unit_id)
        if entry is None or not entry.last_validated_digest:
            return False
        return entry.last_validated_digest == digest

    def upstream_changed(self, unit_id: str) -> bool:
        """Whether any upstream unit's SQL changed since this unit passed.

        Every unit in this port runs fully, so a change to either half of an
        upstream unit invalidates the consumer.
        """
        entry = self.units.get(unit_id)
        if entry is None:
            return False
        for upstream_id in entry.upstream:
            upstream = self.units.get(upstream_id)
            if upstream is None:
                continue
            validated = upstream.last_validated_digest
            if not validated:
                continue
            if upstream.digest.get("ddl") != validated.get("ddl"):
                return True
            if upstream.digest.get("dml") != validated.get("dml"):
                return True
        return False
