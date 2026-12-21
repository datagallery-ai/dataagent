"""Normalize subagent receipts in memory before acceptance."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_RECEIPT_CANDIDATE_DIRS = (Path("."), Path("OUTPUT_DIR"), Path("work"))
_MODEL_TRAINING_STEP_ID = "model_training"
_MODEL_TRAINING_OWNER_ID = "model_training_subagent"
MODEL_RECEIPT_GENERATOR = "write_step3_receipt.py"
RECEIPT_PLACEMENT_HINT = (
    "Write receipt.json only at the subagent workspace root; "
    "do not write it under OUTPUT_DIR/ or work/."
)
_WAREHOUSE_TABLE_KINDS = frozenset({"warehouse_table", "clickhouse_table"})


def receipt_dispatch_lines(workspace_dir: str | Path) -> list[str]:
    """Return the task lines that name the only accepted receipt path."""
    workspace = Path(workspace_dir).expanduser().resolve()
    receipt_path = workspace / "receipt.json"
    return [
        "",
        "Write artifacts in the current subagent workspace.",
        "Write a receipt.json file in the current subagent workspace.",
        f"Receipt absolute path: {receipt_path}",
        "Do not write receipt.json under OUTPUT_DIR/ or work/.",
        "Export OUTPUT_DIR to the current subagent workspace root, not a child directory named OUTPUT_DIR.",
        f'export OUTPUT_DIR="{workspace}"',
        f'export RECEIPT_PATH="{receipt_path}"',
    ]


def merge_retry_reason(caller_reason: str, diagnostic: str) -> str:
    """Keep the caller's retry reason and append receipt diagnostics when they are new."""
    base = str(caller_reason or "").strip()
    extra = str(diagnostic or "").strip()
    if not extra or extra in base:
        return base
    if not base:
        return extra
    return f"{base} {extra}"


def retry_reason_for_phase(phase: str, reason: str) -> str:
    """Attach the receipt placement hint to acceptance failures."""
    text = str(reason or "").strip()
    if phase not in {"receipt_validation", "artifact_archive"}:
        return text
    if RECEIPT_PLACEMENT_HINT in text:
        return text
    return f"{text} {RECEIPT_PLACEMENT_HINT}".strip()


def load_normalized_receipt(job_workspace: Path, workflow: dict[str, Any] | None = None) -> dict[str, Any]:
    """Read a receipt from the root, ``OUTPUT_DIR/``, or ``work/``, then rewrite paths in memory.

    Acceptance reads the published snapshot, which must stay immutable: this function
    never writes ``receipt.json`` or ``receipt.generator`` back into ``job_workspace``.
    """
    receipt_path = _select_receipt_file(job_workspace, workflow=workflow)
    try:
        payload = json.loads(receipt_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        notes = _describe_receipt_candidates(_receipt_candidate_paths(job_workspace))
        raise ValueError(f"receipt.json must contain valid JSON. {notes}") from exc
    if not isinstance(payload, dict):
        raise ValueError("receipt.json must contain a JSON object")
    return _normalize_receipt_payload(payload, receipt_path=receipt_path, workspace_root=job_workspace)


def precheck_receipt_artifacts(receipt: dict[str, Any], *, job_workspace: Path) -> None:
    """Report every missing file artifact in one error before archiving starts."""
    missing: list[str] = []
    for artifact in receipt.get("artifacts", []):
        if not isinstance(artifact, dict):
            continue
        kind = str(artifact.get("kind") or "file").strip().lower()
        if kind in _WAREHOUSE_TABLE_KINDS:
            continue
        raw_path = str(artifact.get("path") or "").strip()
        try:
            resolve_job_artifact_source(raw_path, job_workspace=job_workspace)
        except ValueError as exc:
            message = str(exc)
            if message.startswith("artifact file not found") or message.startswith("artifact path is required"):
                missing.append(raw_path or "<empty>")
                continue
            raise
    if missing:
        raise ValueError("artifact files not found: " + ", ".join(missing))


def resolve_job_artifact_source(raw_path: str, *, job_workspace: Path) -> Path:
    """Resolve one receipt artifact path and require it to be a file inside the job workspace."""
    text = str(raw_path or "").strip()
    if not text:
        raise ValueError("artifact path is required")
    path = Path(text)
    root = job_workspace.resolve()
    candidate = path.resolve() if path.is_absolute() else (root / path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"artifact path is outside job workspace: {raw_path}") from exc
    if not candidate.is_file():
        raise ValueError(f"artifact file not found: {raw_path}")
    return candidate


def _is_model_training_step(workflow: dict[str, Any] | None) -> bool:
    if not isinstance(workflow, dict):
        return False
    step_id = str(workflow.get("current_step_id") or "").strip()
    if step_id == _MODEL_TRAINING_STEP_ID:
        return True
    for step in workflow.get("steps", []):
        if not isinstance(step, dict) or step.get("id") != step_id:
            continue
        return str(step.get("owner_id") or "").strip() == _MODEL_TRAINING_OWNER_ID
    return False


def _receipt_candidate_paths(job_workspace: Path) -> list[Path]:
    root = job_workspace.resolve()
    paths: list[Path] = []
    for relative in _RECEIPT_CANDIDATE_DIRS:
        candidate = (root / relative / "receipt.json").resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            continue
        paths.append(candidate)
    return paths


def _read_generator_marker(receipt_path: Path) -> str:
    marker = receipt_path.with_name("receipt.generator")
    if not marker.is_file():
        return ""
    try:
        return marker.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _describe_receipt_candidates(paths: list[Path]) -> str:
    notes: list[str] = []
    for path in paths:
        if not path.is_file():
            notes.append(f"{path} (missing)")
            continue
        marker = _read_generator_marker(path)
        suffix = f", generator={marker}" if marker else ""
        notes.append(f"{path} (found{suffix})")
    return "Receipt candidates: " + "; ".join(notes)


def _select_receipt_file(job_workspace: Path, *, workflow: dict[str, Any] | None) -> Path:
    paths = _receipt_candidate_paths(job_workspace)
    notes = _describe_receipt_candidates(paths)
    existing = [path for path in paths if path.is_file()]
    if _is_model_training_step(workflow):
        generated = [path for path in existing if _read_generator_marker(path) == MODEL_RECEIPT_GENERATOR]
        if not generated:
            raise ValueError(
                "model_training receipt must be generated by write_step3_receipt.py; "
                f"handwritten receipt.json is not accepted. {notes}"
            )
        return generated[0]
    if not existing:
        expected = paths[0] if paths else job_workspace / "receipt.json"
        raise ValueError(f"receipt.json not found in current subagent job workspace: {expected}. {notes}")
    return existing[0]


def _rewrite_artifact_path(raw_path: str, *, receipt_dir: Path, workspace_root: Path) -> str:
    text = str(raw_path or "").strip()
    path = Path(text)
    if not text or path.is_absolute():
        return text
    root = workspace_root.resolve()
    directory = receipt_dir.resolve()
    direct = (root / path).resolve()
    nested = (directory / path).resolve()
    try:
        direct.relative_to(root)
        direct_inside = True
    except ValueError:
        direct_inside = False
    if direct_inside and direct.is_file():
        return path.as_posix()
    try:
        return nested.relative_to(root).as_posix()
    except ValueError:
        if directory == root:
            return path.as_posix()
        return (directory.relative_to(root) / path).as_posix()


def _normalize_receipt_payload(
    payload: dict[str, Any],
    *,
    receipt_path: Path,
    workspace_root: Path,
) -> dict[str, Any]:
    receipt_dir = receipt_path.parent.resolve()
    root = workspace_root.resolve()
    artifacts = payload.get("artifacts")
    if not isinstance(artifacts, list) or receipt_dir == root:
        normalized = dict(payload)
    else:
        rewritten: list[Any] = []
        for artifact in artifacts:
            if not isinstance(artifact, dict):
                rewritten.append(artifact)
                continue
            kind = str(artifact.get("kind") or "file").strip().lower()
            raw_path = str(artifact.get("path") or "").strip()
            if kind in _WAREHOUSE_TABLE_KINDS or not raw_path:
                rewritten.append(artifact)
                continue
            updated = dict(artifact)
            updated["path"] = _rewrite_artifact_path(raw_path, receipt_dir=receipt_dir, workspace_root=root)
            rewritten.append(updated)
        normalized = dict(payload)
        normalized["artifacts"] = rewritten
    return normalized
