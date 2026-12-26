"""Single deterministic SQL-check implementation shared by MCP and hooks.

``check_sql`` (MCP) and the file hooks must never drift, so both call
:func:`run_static_checks`.  This module is pure Python: no model, no semantic
service, no DataOps, and no SQL rewriting.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .delivery_contract import check_contract, check_static_semantics, load_contract
from .legacy_checks import (
    _validate_ddl_comprehensive,
    _validate_dml,
    validate_sql_syntax,
)
from .sql_query_checks import load_schema_evidence
from .sql_rule_detectors import COVERAGE, SCOPES, RuleDetector

STAGES = ("authoring", "delivery")


@dataclass(frozen=True)
class CheckOutcome:
    """Result of one static check, with everything the caller needs to act."""

    status: str
    issues: list[dict[str, Any]]
    errors: list[str]
    warnings: list[str]
    checks: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "issues": self.issues,
            "errors": self.errors,
            "warnings": self.warnings,
            "checks": self.checks,
        }


def _digest(texts: dict[str, str]) -> str:
    payload = json.dumps(texts, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def pair_digest(ddl: str, dml: str) -> str:
    """Content hash used by reports and the artifact registry."""
    return _digest({"ddl": ddl, "dml": dml})


def _legacy_errors(ddl: str, dml: str) -> list[str]:
    """Run the migrated legacy checks against text without touching user files."""
    errors: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        ddl_path = Path(tmp) / "ddl.sql"
        dml_path = Path(tmp) / "dml.sql"
        ddl_path.write_text(ddl, encoding="utf-8")
        dml_path.write_text(dml, encoding="utf-8")
        errors.extend(_validate_ddl_comprehensive(ddl_path))
        _validate_dml(dml_path, errors)
    return errors


def run_static_checks(
    ddl: str,
    dml: str,
    *,
    workspace: Path,
    rules_path: Path,
    stage: str = "authoring",
    disabled_rules: list[str] | None = None,
) -> CheckOutcome:
    """Run syntax, legacy dialect rules, scoped detectors and the delivery contract."""
    if stage not in STAGES:
        raise ValueError(f"stage must be one of {STAGES}")
    syntax_errors = [f"DDL: {item}" for item in validate_sql_syntax(ddl)]
    syntax_errors += [f"DML: {item}" for item in validate_sql_syntax(dml)]
    if syntax_errors:
        return CheckOutcome("ERROR", [], syntax_errors, [], {"stage": stage})

    schema, schema_evidence = load_schema_evidence(workspace)
    detector = RuleDetector(rules_path, disabled_rules, schema, workspace=workspace)
    findings = [item.to_dict() for item in detector.detect({"ddl": ddl, "dml": dml})]

    errors = _legacy_errors(ddl, dml)
    warnings: list[str] = []
    contract_issues: list[dict[str, str]] = []
    contract = load_contract(workspace) if stage == "delivery" else None
    if stage == "delivery":
        if contract is None:
            warnings.append("未找到 contract.json；交付阶段未执行契约检查。")
        elif contract.get("invalid"):
            contract_issues = [
                {
                    "code": "CONTRACT_INVALID",
                    "field": "contract",
                    "message": "contract.json 无法解析。",
                }
            ]
        else:
            contract_issues = check_contract(ddl, dml, contract)
        contract_issues += check_static_semantics(ddl, dml, workspace)

    issues = findings + [
        {
            "issue_id": f"contract:{index}",
            "rule_id": item.get("code"),
            "scope": "engineering",
            "file": "ddl+dml",
            "start": 0,
            "end": 0,
            "fragment": "",
            "message": item.get("message", ""),
            "evidence": "contract.json",
            "replacement": None,
        }
        for index, item in enumerate(contract_issues)
    ]
    errors.extend(item.get("message", "") for item in contract_issues)

    checks = {
        "stage": stage,
        "coverage": COVERAGE,
        "scopes": list(SCOPES),
        "rules_sha256": detector.rules_hash,
        "rule_sources": list(detector.sources),
        "disabled_rules": sorted(detector.disabled_rules),
        "schema_evidence": schema_evidence,
        "contract": "checked" if stage == "delivery" and contract else "absent",
        "findings": len(findings),
    }
    status = "PASS" if not errors and not issues else "BLOCKED"
    return CheckOutcome(status, issues, errors, warnings, checks)


def check_ddl_text(ddl: str) -> CheckOutcome:
    """Authoring-stage check for a DDL file written by the model."""
    syntax = [f"DDL: {item}" for item in validate_sql_syntax(ddl)]
    if syntax:
        return CheckOutcome("ERROR", [], syntax, [], {"stage": "authoring", "kind": "ddl"})
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "ddl.sql"
        path.write_text(ddl, encoding="utf-8")
        errors = _validate_ddl_comprehensive(path)
    return CheckOutcome(
        "PASS" if not errors else "BLOCKED", [], errors, [], {"stage": "authoring", "kind": "ddl"}
    )


def check_dml_text(dml: str) -> CheckOutcome:
    """Authoring-stage check for an INSERT file written by the model."""
    syntax = [f"DML: {item}" for item in validate_sql_syntax(dml)]
    if syntax:
        return CheckOutcome("ERROR", [], syntax, [], {"stage": "authoring", "kind": "dml"})
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "dml.sql"
        path.write_text(dml, encoding="utf-8")
        errors: list[str] = []
        _validate_dml(path, errors)
    return CheckOutcome(
        "PASS" if not errors else "BLOCKED", [], errors, [], {"stage": "authoring", "kind": "dml"}
    )


def write_report(workspace: Path, outcome: CheckOutcome, texts: dict[str, str]) -> Path:
    """Persist the report under its content hash so delivery can be re-checked."""
    digest = _digest(texts)
    folder = workspace / "reports"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{digest}.json"
    payload = {
        **outcome.to_dict(),
        "artifacts_sha256": digest,
        "ddl_sha256": hashlib.sha256(texts.get("ddl", "").encode()).hexdigest(),
        "dml_sha256": hashlib.sha256(texts.get("dml", "").encode()).hexdigest(),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def latest_delivery_pass(workspace: Path, ddl: str, dml: str) -> dict[str, Any] | None:
    """Return the report proving this exact DDL/DML pair passed delivery checks."""
    digest = _digest({"ddl": ddl, "dml": dml})
    path = workspace / "reports" / f"{digest}.json"
    if not path.is_file():
        return None
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if report.get("checks", {}).get("stage") == "delivery" and report.get("status") == "PASS":
        return report
    return None
