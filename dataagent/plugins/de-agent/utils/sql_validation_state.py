# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
# ============================================================================
"""Track which delivery units were validated, and whether the result still holds.

The ledger lives in the session's output directory so it survives across
turns. It answers two questions the checker needs every time it runs:

* is this unit's current SQL the same SQL that passed before?
* did an upstream change, which invalidates this unit's result?

The syntax-check chain reads a partition one year ahead and therefore never
sees rows, so a unit's result depends only on SQL text - never on data. That
makes reuse across turns safe as long as the digests match.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: File name of the ledger inside the session's ``.runtime`` directory.
LEDGER_NAME = "sql_validation_ledger.json"

#: Ledger format version.
LEDGER_VERSION = 1


def digest_text(text: str | None) -> str:
    """Return a stable digest of one SQL text."""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON so a reader never sees a half-written file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(prefix=".ledger-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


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
        ledger = cls(Path(workspace) / ".runtime" / LEDGER_NAME, turn)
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
        saved_turn = payload.get("turn")
        if turn == 0 and isinstance(saved_turn, int):
            ledger.turn = saved_turn
        return ledger

    def save(self) -> None:
        """Persist the ledger."""
        atomic_write_json(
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

        A schema change always invalidates the consumer. A DML change only
        invalidates it when the upstream ran fully, because a schema-only
        upstream does not decide the scratch table's column names.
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
            if upstream.mode == "full" and upstream.digest.get("dml") != validated.get("dml"):
                return True
        return False
