"""MCP server exposing deterministic checks and read-only IR access.

Server name: ``checks``.  No semantic-service or DataOps credentials are
available here: ``check_sql`` reads evidence written by the ``metadata`` server
and runs pure-Python rules only.
"""

from __future__ import annotations

import sys
import time
from functools import lru_cache
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mcp.server.fastmcp import FastMCP

from servers.common.checks import ir_session, lifecycle
from servers.common.checks.hitl_state import mark_ready as _mark_hitl_ready
from servers.common.checks.ir_queue import reconcile_pending_answers, sync_queue
from servers.common.checks.ir_render import render_fields
from servers.common.checks.ir_schema import (
    EMPTY_DRAFT,
    has_content,
    prepare_submission,
    schema_status,
    validate_fields,
)
from servers.common.checks.ir_semantic import collect_ir_semantic_warnings
from servers.common.checks.ir_state import (
    FIELD_IDS,
    normalize_fields,
    read_fields,
    read_merged_state,
    read_state,
    write_fields,
)
from servers.common.checks.sql_rules import pair_digest, run_static_checks, write_report
from servers.common.checks.word_roots import validate_word_roots as _validate_roots
from servers.common.config import PluginConfig, load_config, plugin_root
from servers.common.session_paths import (
    ensure_task_workspace,
    register_artifact,
    register_staging,
    start_named_task,
    task_context,
    write_json,
)
from servers.common.session_paths import read_artifacts as _read_artifacts
from servers.common.session_paths import retire_artifact as _retire_artifact
from servers.common.validation.plan import PlanError, build_plan

mcp = FastMCP("checks")


@lru_cache(maxsize=1)
def _config() -> PluginConfig:
    return load_config()


def _workspace() -> Path:
    return ensure_task_workspace(_config())


def _rules_path() -> Path:
    return plugin_root() / "skills" / "sql-rules" / "references"


def _artifact(value: str, workspace: Path) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = workspace / path
    path = path.resolve()
    if not path.is_relative_to(workspace):
        raise ValueError(f"artifact must remain inside the workspace: {path}")
    return path


def _failure(kind: str, exc: Exception) -> dict:
    return {"ok": False, "error": str(exc), "error_kind": kind}


def _user_query(workspace: Path) -> str:
    """Read the cached user prompt so semantic checks can cite user evidence."""
    try:
        return (workspace / "state" / "last_user_prompt.txt").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _semantic_warnings(workspace: Path, fields: dict) -> list[str]:
    try:
        return collect_ir_semantic_warnings(fields, user_query=_user_query(workspace))
    except (TypeError, ValueError):
        return []


@mcp.tool()
def get_task_context(prompt: str = "") -> dict:
    """Read current/recent task prompts and deterministic relation signals.

    Call this before ``start_task``.  The model should judge whether the
    current query is the same task (continue) or a different one (new); when
    the signals are ambiguous, ask the user before choosing.
    """
    return task_context(_config(), prompt=prompt or None)


@mcp.tool()
def start_task(title: str, new_task: bool | None = None, relation: str = "") -> dict:
    """Name the current task with a short model-generated title.

    ``new_task`` is the caller's task-relation verdict: ``true`` starts a new
    folder (even in the same session), ``false`` continues the current task
    (even across sessions), and ``null`` uses the marker/table heuristic.

    The prompt hook creates a provisional timestamp-only folder.  Calling this
    tool before writing artifacts renames it to ``<timestamp>-<title>`` and
    returns the final workspace path.
    """
    try:
        cfg = _config()
        current = _workspace()
        entry = lifecycle.turn(current)
        if not entry:
            entry = lifecycle.begin(current, {}, task_context(cfg).get("cached_prompt", ""))
        decision = relation or ("new" if new_task else "continue")
        if decision not in {"inspect", "uncertain", "new", "continue"}:
            raise ValueError("relation: inspect, uncertain, new, continue")
        if entry["relation"] in ("new", "continue") and decision in ("new", "continue"):
            workspace = current
        else:
            workspace = (
                current
                if decision in ("inspect", "uncertain")
                else start_named_task(cfg, title, new_task=decision == "new")
            )
            lifecycle.bind(workspace, entry, decision)
    except ValueError as exc:
        return _failure("invalid_argument", exc)
    except OSError as exc:
        return _failure("io_error", exc)
    return {
        "ok": True,
        "workspace": str(workspace),
        "name": workspace.name,
        "title": title,
        "turn": lifecycle.turn(workspace),
        "context": ir_session.context(workspace)
        if decision in ("new", "continue")
        else ir_session.read_session(workspace),
    }


@mcp.tool()
def check_sql(
    ddl_path: str,
    dml_path: str,
    stage: str = "authoring",
    disabled_rules: list[str] | None = None,
) -> dict:
    """Run deterministic static checks on a DDL/INSERT pair.

    Only static rules, syntax, DDL/DML structure and the delivery contract run.
    This tool never rewrites SQL, calls a model or a remote service. Repair is
    handled by the sql-fix subagent, semantic review by quality-review, and data
    validation by dataops_validate_data.
    """
    try:
        workspace = _workspace()
        config = _config()
        ir = lifecycle.refresh(workspace, config)
        if not ir["ok"]:
            return ir
        if stage == "delivery" and config.dataops_enabled and config.sql_dataops_validation_enabled:
            return sql_candidate("prepare", ddl_path=ddl_path, dml_path=dml_path)
        ddl_file = _artifact(ddl_path, workspace)
        dml_file = _artifact(dml_path, workspace)
        if ddl_file == dml_file:
            raise ValueError("DDL and DML must be separate files")
        if not ddl_file.is_file() or not dml_file.is_file():
            raise ValueError("Both DDL and DML artifacts must exist")
        ddl = ddl_file.read_text(encoding="utf-8")
        dml = dml_file.read_text(encoding="utf-8")
        outcome = run_static_checks(
            ddl,
            dml,
            workspace=workspace,
            rules_path=_rules_path(),
            stage=stage,
            disabled_rules=disabled_rules,
        )
        report = None
        entry: dict = {}
        if stage == "delivery" and outcome.status == "PASS":
            # Only delivery evidence must outlive the conversation, because the
            # Stop hook runs in a separate process. Authoring results are
            # returned to the caller and need no report file.
            outcome.checks["ir_revision"] = ir.get("revision")
            report = write_report(workspace, outcome, {"ddl": ddl, "dml": dml})
            entry = register_artifact(
                workspace,
                ddl_file,
                dml_file,
                stage=stage,
                report_path=report,
                content_hash=pair_digest(ddl, dml),
            )
        elif ddl_file.is_relative_to(workspace / "state" / "nl2sql") or dml_file.is_relative_to(
            workspace / "state" / "nl2sql"
        ):
            register_staging(workspace, dml_file)
    except ValueError as exc:
        return _failure("invalid_argument", exc)
    except OSError as exc:
        return _failure("io_error", exc)
    config = _config()
    return {
        "ok": True,
        **outcome.to_dict(),
        "passed": outcome.status == "PASS",
        "artifact_id": entry.get("id"),
        "ddl_path": str(ddl_file),
        "dml_path": str(dml_file),
        "report_path": str(report) if report is not None else None,
        # Bounds for the check-and-repair-sql subagent.  The MCP server never
        # calls a model; it only tells the subagent how many repair rounds /
        # model calls it may spend and whether the DataOps phase is enabled.
        "repair_rounds": config.sql_max_model_calls or config.sql_repair_max_rounds,
        "repair_attempts": config.sql_repair_attempts,
        "dataops_validation_enabled": config.dataops_enabled
        and config.sql_dataops_validation_enabled,
        "disabled_rules": list(config.sql_disabled_rules),
    }


@mcp.tool()
def check_sql_plan(
    stage: str = "authoring",
    disabled_rules: list[str] | None = None,
    unit_ids: list[str] | None = None,
) -> dict:
    """Check every DDL/INSERT pair in the workspace in dependency order.

    Pairs are discovered by target table and ordered so an upstream unit runs
    before the unit that reads it.  This is the multi-table entry point: calling
    ``check_sql`` on one pair fails when the downstream reads a table the
    upstream has not created yet.

    ``unit_ids`` narrows the run to those units plus their transitive
    dependencies.  With ``stage="delivery"`` every passing unit is registered
    for the Stop gate.
    """
    try:
        workspace = _workspace()
        config = _config()
        ir = lifecycle.refresh(workspace, config)
        if not ir["ok"]:
            return ir
        if stage == "delivery" and config.dataops_enabled and config.sql_dataops_validation_enabled:
            return sql_candidate(
                "prepare",
            )
        plan = build_plan(workspace, explicit_units=unit_ids)
    except PlanError as exc:
        return _failure("invalid_argument", exc)
    except OSError as exc:
        return _failure("io_error", exc)
    if not plan.units:
        return {
            "ok": True,
            "status": "NOT_EXECUTED",
            "passed": False,
            "units": [],
            "message": "工作区没有发现 create_*.sql / insert_*.sql 交付单元。",
        }

    units: list[dict] = []
    for unit_id in plan.order:
        unit = plan.unit(unit_id)
        base = {
            "id": unit.id,
            "target_table": unit.target_table,
            "upstream": list(unit.upstream),
            "ddl_path": str(unit.ddl_path) if unit.ddl_path.name else "",
            "dml_path": str(unit.dml_path) if unit.dml_path is not None else "",
        }
        if not unit.is_complete:
            units.append(
                {
                    **base,
                    "status": "NOT_EXECUTED",
                    "passed": False,
                    "issues": [unit.note] if unit.note else [],
                }
            )
            continue
        try:
            outcome = run_static_checks(
                unit.ddl_sql,
                unit.dml_sql or "",
                workspace=workspace,
                rules_path=_rules_path(),
                stage=stage,
                disabled_rules=disabled_rules,
            )
        except (ValueError, OSError) as exc:
            units.append(
                {
                    **base,
                    "status": "ERROR",
                    "passed": False,
                    "issues": [str(exc)],
                }
            )
            continue
        entry: dict = {}
        report = None
        if stage == "delivery" and outcome.status == "PASS":
            outcome.checks["ir_revision"] = ir.get("revision")
            report = write_report(
                workspace, outcome, {"ddl": unit.ddl_sql, "dml": unit.dml_sql or ""}
            )
            entry = register_artifact(
                workspace,
                unit.ddl_path,
                unit.dml_path,
                stage=stage,
                report_path=report,
                content_hash=pair_digest(unit.ddl_sql, unit.dml_sql or ""),
            )
        units.append(
            {
                **base,
                "status": outcome.status,
                "passed": outcome.status == "PASS",
                "issues": list(outcome.issues),
                "artifact_id": entry.get("id"),
                "report_path": str(report) if report is not None else None,
            }
        )

    passed = all(item["status"] == "PASS" for item in units)
    config = _config()
    return {
        "ok": True,
        "status": "PASS" if passed else "BLOCKED",
        "passed": passed,
        "units": units,
        "order": list(plan.order),
        "repair_rounds": config.sql_max_model_calls or config.sql_repair_max_rounds,
        "repair_attempts": config.sql_repair_attempts,
        "dataops_validation_enabled": config.dataops_enabled
        and config.sql_dataops_validation_enabled,
        "disabled_rules": list(config.sql_disabled_rules),
    }


@mcp.tool()
def mark_hitl_ready(stage: str, reason: str = "") -> dict:
    """Record that a HITL stage is complete.

    ``stage="caliber"`` unlocks the pre-SQL gate after the caliber review;
    ``stage="final"`` records the user's final confirmation.  Call this after
    ``AskUserQuestion``, or with a reason when no question was needed.
    """
    if stage not in {"caliber", "final"}:
        return _failure("invalid_argument", ValueError("stage must be 'caliber' or 'final'"))
    try:
        workspace = _workspace()
        from servers.common.checks.hitl_state import is_confirmed

        if stage == "final" and not is_confirmed(workspace, stage):
            return {"ok": False, "reason": "请先通过【最终确认】收到用户明确确认"}
        _mark_hitl_ready(workspace, stage, reason)
    except OSError as exc:
        return _failure("io_error", exc)
    return {"ok": True, "stage": stage, "workspace": str(workspace)}


@mcp.tool()
def write_check_report(ddl_path: str, dml_path: str, result: dict) -> dict:
    """Persist a check-and-repair-sql run report under ``reports/``.

    The subagent owns the model-driven repair loop; this tool only writes the
    structured result (status / issues / rounds / DataOps outcome) so the run
    is auditable after the conversation ends.
    """
    try:
        workspace = _workspace()
        ddl_file = _artifact(ddl_path, workspace)
        dml_file = _artifact(dml_path, workspace)
        if not ddl_file.is_file() or not dml_file.is_file():
            raise ValueError("Both DDL and DML artifacts must exist")
        digest = pair_digest(
            ddl_file.read_text(encoding="utf-8"),
            dml_file.read_text(encoding="utf-8"),
        )
        report_path = workspace / "reports" / f"check_and_repair_{digest}.json"
        write_json(
            report_path,
            {
                "ddl_path": str(ddl_file),
                "dml_path": str(dml_file),
                "result": result,
                "written_at": time.time(),
            },
        )
    except ValueError as exc:
        return _failure("invalid_argument", exc)
    except OSError as exc:
        return _failure("io_error", exc)
    return {"ok": True, "report_path": str(report_path)}


@mcp.tool()
def write_quality_review(
    ddl_path: str,
    dml_path: str,
    passed: bool,
    warnings: list[str] | None = None,
    suggestions: list[str] | None = None,
) -> dict:
    """Persist one review keyed by the DDL/DML content hash.

    Keying by content means multiple delivered pairs each keep their own review
    instead of overwriting one shared ``quality_review.json``.
    """
    try:
        workspace = _workspace()
        ddl_file = _artifact(ddl_path, workspace)
        dml_file = _artifact(dml_path, workspace)
        if not ddl_file.is_file() or not dml_file.is_file():
            raise ValueError("Both DDL and DML artifacts must exist")
        digest = pair_digest(
            ddl_file.read_text(encoding="utf-8"),
            dml_file.read_text(encoding="utf-8"),
        )
        path = write_json(
            workspace / "state" / "quality_reviews" / f"{digest}.json",
            {
                "passed": bool(passed),
                "ddl_path": str(ddl_file),
                "dml_path": str(dml_file),
                "warnings": warnings or [],
                "suggestions": suggestions or [],
                "reviewed_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            },
        )
    except ValueError as exc:
        return _failure("invalid_argument", exc)
    except OSError as exc:
        return _failure("io_error", exc)
    return {"ok": True, "passed": bool(passed), "pair_hash": digest, "review_path": str(path)}


@mcp.tool()
def read_artifacts() -> dict:
    """Return this task's registered artifacts without scanning the directory."""
    data = _read_artifacts(_workspace())
    artifacts = data.get("artifacts", [])
    return {
        "ok": True,
        "active": [
            item
            for item in artifacts
            if item.get("stage") == "delivery" and item.get("status") == "active"
        ],
        "drafts": [item for item in artifacts if item.get("status") == "draft"],
        "retired": [item for item in artifacts if item.get("status") == "retired"],
        "staging": data.get("staging", []),
    }


@mcp.tool()
def retire_artifact(ddl_path: str, dml_path: str) -> dict:
    """Stop gating one registered pair, e.g. after the task switched target tables."""
    try:
        workspace = _workspace()
        ddl_file = _artifact(ddl_path, workspace)
        dml_file = _artifact(dml_path, workspace)
    except ValueError as exc:
        return _failure("invalid_argument", exc)
    return {
        "ok": True,
        "retired": _retire_artifact(workspace, ddl_file, dml_file),
    }


@mcp.tool()
def validate_word_roots(items: list[dict[str, str | None]], k: int = 5) -> dict:
    """Validate proposed roots against the configured CSV (exact/regex only).

    Split full table/column names on underscores before calling and omit database
    names. Unmatched items are returned with ``found=false``; ranking candidates
    is the caller's job. A missing CSV returns ``validation_status=skipped``,
    which is not evidence of a match.
    """
    try:
        return {
            "ok": True,
            **_validate_roots(items, _config().word_roots_csv, k),
        }
    except ValueError as exc:
        return _failure("invalid_argument", exc)
    except OSError as exc:
        return _failure("io_error", exc)


@mcp.tool()
def update_ir_fields(
    fields: dict,
    replace: bool = False,
    source: str = "",
    strict: bool = False,
    operation_id: str = "",
) -> dict:
    """Submit DataTaskIR fields. With IR enabled, pass the extraction or repair
    operation_id from read_ir. A review step is required before consumption.

    Pass fields as {"identity": {"value": {"components": [...], "uniqueness_scope": ...}}}.
    Cover identity, sources, time_context, output_features, pipeline and sequence.
    For inapplicable fields pass value=null with a specific rationale. For questions
    include unresolved and question. An extract response after a partial submission
    means continue missing_fields with the new operation_id and replace=false.
    A review response means the draft is ready for independent review.
    replace clears omitted fields during extraction. Enabled IR validates
    the draft schema before review. The legacy manual writer uses strict to
    control schema errors.
    """
    if not isinstance(fields, dict) or not fields:
        return _failure("invalid_argument", ValueError("fields must be a non-empty object"))
    unknown = sorted(set(fields) - set(FIELD_IDS))
    if unknown:
        return {
            "ok": False,
            "error": "unknown_field_id",
            "message": f"未知 IR 字段：{', '.join(unknown)}；允许：{', '.join(FIELD_IDS)}",
            "allowed_fields": list(FIELD_IDS),
        }
    if _config().ir_enabled:
        return lifecycle.refresh(
            _workspace(),
            _config(),
            operation=operation_id,
            fields=fields,
            source=source,
            replace=replace,
        )
    fields, errors = prepare_submission(fields)
    if errors:
        return {"ok": False, "error": "schema_invalid", "errors": errors}
    workspace = _workspace()
    merged = {} if replace else (read_fields(workspace) or {})
    merged.update(normalize_fields(fields))
    if not has_content(merged, _config()):
        return {"ok": False, "error": "schema_invalid", "errors": {"fields": [EMPTY_DRAFT]}}
    by_field = validate_fields(fields)
    warnings = [f"{field_id}: {error}" for field_id, errors in by_field.items() for error in errors]
    if strict and warnings:
        return {
            "ok": False,
            "error": "schema_invalid",
            "message": "IR 字段结构不符合模板；请按 data_task_ir_schema.md 修正后重试。",
            "schema_warnings": warnings,
            "by_field": by_field,
        }
    try:
        written = write_fields(workspace, fields, replace=replace, source=str(source or ""))
        applied = reconcile_pending_answers(workspace)
    except OSError as exc:
        return _failure("io_error", exc)
    semantic = _semantic_warnings(workspace, written)
    return {
        "ok": True,
        "fields": written,
        "replace": bool(replace),
        "schema_ok": not warnings,
        "schema_warnings": warnings,
        "semantic_ok": not semantic,
        "semantic_warnings": semantic,
        "applied_answers": applied,
    }


@mcp.tool()
def review_ir(operation_id: str, issues: list[dict], error: str = "") -> dict:
    """Commit an independent review. issues=[{field,reason}], [] if clean. Report extraction/review failure via error."""
    return lifecycle.refresh(
        _workspace(), _config(), operation=operation_id, review=issues, error=error
    )


@mcp.tool()
def render_ir(constraints: bool = False) -> dict:
    """Render the confirmed DataTaskIR into the consumer contract text.

    ``constraints=True`` appends the SQL constraint rules; the default is the
    compact field summary suitable for a SQL-generation prompt.
    """
    config = _config()
    if not config.ir_enabled:
        return {"ok": True, "status": "disabled", "rendered": ""}
    root = _workspace()
    status = lifecycle.refresh(root, config)
    if status["status"] != "committed":
        return status
    merged = read_merged_state(root)
    fields = merged.get("fields") or {}
    rendered = render_fields(fields, constraints=bool(constraints))
    return {
        "ok": True,
        "status": "loaded" if fields else "missing",
        "rendered": rendered,
        "fields": fields,
        "hitl_queue": merged.get("hitl_queue") or [],
        "best_effort": bool(merged.get("best_effort")),
        "best_effort_reason": str(merged.get("best_effort_reason") or ""),
        "degraded": bool(merged.get("degraded")),
    }


@mcp.tool()
def read_ir() -> dict:
    """Read the merged DataTaskIR state: tasks, structured fields and queue."""
    config = _config()
    if not config.ir_enabled:
        return {
            "ok": True,
            "status": "disabled",
            "message": "DataTaskIR is disabled; use user requirements and source evidence directly.",
        }
    root = _workspace()
    status = lifecycle.refresh(root, config)
    if status["status"] != "committed":
        return status
    if read_state(root) is None and not (root / "state" / "ir_fields.json").is_file():
        return {
            "ok": True,
            "status": "missing",
            "message": "DataTaskIR has not been written yet; initialize the task plan first.",
        }
    try:
        # Sync the queue on read so answers recorded since the last gate are
        # absorbed and answered-but-unapplied fields become visible.
        view = sync_queue(root, config)
        merged = read_merged_state(root)
        fields = merged.get("fields") or {}
        schema = schema_status(fields)
        semantic = _semantic_warnings(root, fields)
        return {
            "ok": True,
            "status": "loaded",
            "revision": status["revision"],
            "warnings": status.get("warnings", []),
            "ir": merged,
            "fields": fields,
            "hitl_queue": view.queue,
            "pending_answers": view.pending_answers,
            "best_effort": view.best_effort,
            "best_effort_reason": view.best_effort_reason,
            "degraded": view.degraded,
            "state_source": str(merged.get("state_source") or "workspace"),
            "schema_status": schema["status"],
            "schema_warnings": schema["warnings"],
            "semantic_status": "warnings" if semantic else "ok",
            "semantic_warnings": semantic,
            "rendered_context": render_fields(fields),
            "template_version": schema["template_version"],
            "session": ir_session.describe(root),
        }
    except (OSError, ValueError) as exc:
        return _failure("invalid_response", exc)


@mcp.tool()
def sql_candidate(
    action: str,
    operation_id: str = "",
    ddl_path: str = "",
    dml_path: str = "",
    patch: dict | None = None,
    unit_id: str = "",
) -> dict:
    """prepare a pair (omit both paths for the whole plan), status, patch or publish a verified candidate."""
    from sqlglot.errors import SqlglotError

    from servers.common.validation.candidates import transact

    try:
        if action == "verify":
            raise ValueError("use DataOps verify_candidate")
        return transact(
            _workspace(), _config(), action, operation_id, ddl_path, dml_path, patch, unit_id
        )
    except (ValueError, KeyError, OSError, SqlglotError) as exc:
        return _failure("candidate_failed", exc)


@mcp.tool()
def rename_file(source: str, destination: str) -> dict:
    """Move workspace deliverables without overwriting an existing path or moving internal state."""
    from servers.common.session_paths import artifacts_manifest_path, update_json

    root = _workspace().resolve()

    def resolve(value):
        raw = root / value
        path = raw.resolve()
        if (
            raw.is_symlink()
            or path == root
            or not path.is_relative_to(root)
            or path.relative_to(root).parts[0] in {"state", ".runtime", ".git"}
        ):
            raise ValueError("invalid workspace path")
        return path

    try:
        src, dst = resolve(source), resolve(destination)

        def moved(value):
            if value and (root / value).is_relative_to(src):
                return (dst / (root / value).relative_to(src)).relative_to(root).as_posix()
            return value

        moved_ok = False

        def change(data):
            nonlocal moved_ok
            if dst.exists() or dst.is_relative_to(src):
                raise ValueError("destination exists or inside source")
            for item in data.get("artifacts", []):
                for key in ("ddl", "dml", "report_path"):
                    if item.get(key):
                        item[key] = moved(item[key])
            dst.parent.mkdir(parents=True, exist_ok=True)
            src.rename(dst)
            moved_ok = True

        try:
            update_json(artifacts_manifest_path(root), {}, change)
        except OSError:
            if moved_ok and not src.exists() and dst.exists():
                dst.rename(src)
            raise
        return dict(ok=True, path=str(dst))
    except (ValueError, OSError) as exc:
        return _failure("rename_failed", exc)


if __name__ == "__main__":
    mcp.run(transport="stdio")
