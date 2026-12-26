"""Structured data-correctness violations.

``warnings: list[str]`` is human-facing prose.  Self-correction needs "which
rule, which field, what evidence, how to fix", which a string cannot carry
reliably.  ``CorrectnessViolation`` is that structure; ``warnings`` are derived
from it so the two never drift.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

SEVERITY_ERROR = "error"
SEVERITY_WARNING = "warning"


@dataclass(frozen=True)
class CorrectnessViolation:
    """One structured correctness violation.

    ``rule`` is one of ``pk_duplicate_rate`` / ``negative_count`` /
    ``common_sense`` / ``source_reconciliation``.  Only ``error`` severity
    triggers self-correction.
    """

    rule: str
    field: str
    severity: str
    message: str
    evidence: dict[str, Any] = field(default_factory=dict)
    suggestion: str = ""
    #: Pre-finalized warning text.  Legacy checkers keep their exact wording so
    #: the frontend's ``'field'``-quote parsing keeps working.
    warning_text: str = ""

    def to_warning_text(self) -> str:
        if self.warning_text:
            return self.warning_text
        prefix = f"[{self.rule}]"
        if self.field:
            return f"{prefix} 字段 '{self.field}' {self.message}"
        return f"{prefix} {self.message}"

    @property
    def is_error(self) -> bool:
        return self.severity == SEVERITY_ERROR

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule": self.rule,
            "field": self.field,
            "severity": self.severity,
            "message": self.message,
            "evidence": dict(self.evidence or {}),
            "suggestion": self.suggestion,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "CorrectnessViolation":
        return cls(
            rule=str(raw.get("rule") or ""),
            field=str(raw.get("field") or ""),
            severity=str(raw.get("severity") or SEVERITY_WARNING),
            message=str(raw.get("message") or ""),
            evidence=dict(raw.get("evidence") or {}),
            suggestion=str(raw.get("suggestion") or ""),
        )


def violations_from_dicts(raw: Any) -> list[CorrectnessViolation]:
    if not isinstance(raw, list):
        return []
    result: list[CorrectnessViolation] = []
    for item in raw:
        if isinstance(item, CorrectnessViolation):
            result.append(item)
        elif isinstance(item, dict):
            result.append(CorrectnessViolation.from_dict(item))
    return result
