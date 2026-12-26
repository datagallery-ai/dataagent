"""Keep the file-backed DataTaskIR in sync and gate unfinished IR questions.

``state/ir.json`` (tasks/queue) is written here; ``state/ir_fields.json`` is
written by the ``update_ir_fields`` MCP tool.  Gates only *read* the merged state
and absorb answers that the auto-resolver recorded in ``state/hitl.json``.
"""

from __future__ import annotations

from pathlib import Path

from servers.common.checks.ir_queue import (
    IrView,
    gate_reason,
    mark_best_effort,
    record_gate_denial,
    record_pending_denial,
    sync_queue,
)
from servers.common.checks.ir_state import (
    read_raw_state,
    record_task,
    write_state,
)
from servers.common.checks.lifecycle import instruction, refresh, turn
from servers.common.config import load_config
from servers.common.hook_io import additional_context, artifact_path, deny, workspace


def _config():
    """Return config when IR HITL gating is active, else ``None``."""
    config = load_config()
    if not getattr(config, "ir_enabled", False):
        return None
    if not getattr(config, "ir_hitl_enabled", True):
        return None
    hitl = getattr(config, "hitl", None)
    if hitl is None or not getattr(hitl, "enabled", True):
        return None
    ir_question = getattr(hitl, "ir_question", None)
    if ir_question is None or not getattr(ir_question, "enabled", True):
        return None
    if getattr(config, "non_interactive", False) and not getattr(config, "auto_resolve", False):
        return None
    return config


def _agent_target(payload: dict) -> str:
    if payload.get("tool_name") not in {"Agent", "Task"}:
        return ""
    args = payload.get("tool_input") or {}
    if not isinstance(args, dict):
        return ""
    return str(args.get("subagent_type") or "")


def _sql_write(payload: dict, root: Path) -> bool:
    """Return True for a Write/Edit of a delivery SQL file."""
    if payload.get("tool_name") not in {"Write", "Edit"}:
        return False
    path, outside = artifact_path(payload, root)
    if path is None or outside or path.suffix.lower() != ".sql":
        return False
    if not path.name.lower().startswith(("create_", "insert_", "alter_")):
        return False
    return not path.is_relative_to(root / "state" / "nl2sql")


def _capped(root: Path, view: IrView, config) -> bool:
    """Return True when the IR queue must degrade to best-effort."""
    ir_question = config.hitl.ir_question
    state = read_raw_state(root) or {}
    fp_counts = state.get("fingerprint_ask_counts") or {}
    total = sum(int(value or 0) for value in fp_counts.values())
    budget = int(getattr(ir_question, "budget", 0) or 0)
    max_fires = int(getattr(ir_question, "max_fires", 0) or 0)
    max_fp = int(getattr(ir_question, "max_same_fingerprint_asks", 0) or 0)
    reason = ""
    if budget > 0 and total >= budget:
        reason = "best_effort: IR question budget exhausted"
    elif max_fires > 0 and total >= max_fires:
        reason = "best_effort: IR question max_fires exhausted"
    elif max_fp > 0 and (int(fp_counts.get(view.fingerprint, 0) or 0) >= max_fp):
        reason = "best_effort: repeated IR question fingerprint"
    if not reason:
        return False
    mark_best_effort(root, reason)
    return True


def _queue_gate(payload: dict, config) -> dict | None:
    root = workspace(payload, create=False)
    if not root.is_dir():
        return None
    if turn(root).get("relation") in ("pending", "inspect", "uncertain"):
        return None
    out = refresh(root, config)
    if out["status"] == "fallback_without_ir":
        return None
    if not out["ok"]:
        return (
            {"decision": "block", "reason": instruction(out)}
            if payload.get("hook_event_name") == "Stop" or not payload.get("tool_name")
            else deny(instruction(out))
        )
    view = sync_queue(root, config)
    if view.degraded or view.best_effort:
        return None
    if not view.queue and not view.pending_answers:
        return None
    if view.queue and _capped(root, view, config):
        return None
    record_gate_denial(root, view)
    return deny(gate_reason(view))


def update_ir(payload: dict) -> dict | None:
    """Create or update ``state/ir.json`` on TaskCreate/TaskUpdate events."""
    if not load_config().ir_enabled:
        return None
    if payload.get("tool_name") not in {"TaskCreate", "TaskUpdate"}:
        return None
    root = workspace(payload, create=False)
    if not root.is_dir() or turn(root).get("relation") in ("inspect", "uncertain", "pending"):
        return None
    try:
        state = record_task(read_raw_state(root), payload)
        update = state.get("last_update", {})
        key = update.get("task_id", "")
        done = state.setdefault("completed_ids", [])
        fresh = (
            payload["tool_name"] == "TaskUpdate"
            and update.get("status") == "completed"
            and key not in done
        )
        if fresh:
            done.append(key)
            state["ir_dirty"] = True
        elif key in done and update.get("status") != "completed":
            done.remove(key)
        write_state(root, state)
        cfg = load_config()
        if fresh and cfg.ir_policy.get("refresh_policy", "eager") == "eager":
            out = refresh(root, cfg)
            if not out["ok"]:
                return additional_context(instruction(out))
    except OSError:
        return None
    return None


def ensure_ir_ready(payload: dict) -> dict | None:
    """Block an NL2SQL subagent launch when IR is enabled but not initialized."""
    if not load_config().ir_enabled:
        return None
    if payload.get("tool_name") not in {"Agent", "Task"}:
        return None
    args = payload.get("tool_input") or {}
    subagent = str(args.get("subagent_type") or "")
    if subagent.endswith(("nl2sql", "check-and-repair-sql", "sql-fix")):
        out = refresh(workspace(payload, create=False), load_config())
        if not out["ok"]:
            return deny(instruction(out))
    return None


def guard_ir_question(payload: dict) -> dict | None:
    """Block an NL2SQL/repair subagent while the IR question queue is non-empty."""
    config = _config()
    if config is None:
        return None
    target = _agent_target(payload)
    if not target:
        return None
    consumer_tools = tuple(getattr(config.hitl.ir_question, "consumer_tools", ()))
    if not consumer_tools or not target.endswith(consumer_tools):
        return None
    return _queue_gate(payload, config)


def guard_ir_sql_write(payload: dict) -> dict | None:
    """Block writing a delivery SQL file while the IR question queue is non-empty."""
    config = _config()
    if config is None:
        return None
    root = workspace(payload, create=False)
    if not root.is_dir() or not _sql_write(payload, root):
        return None
    return _queue_gate(payload, config)


def guard_ir_stop(payload: dict) -> dict | None:
    """Block stopping while the IR question queue is still unresolved."""
    if payload.get("stop_hook_active"):
        return None
    config = _config()
    if config is None:
        return None
    root = workspace(payload, create=False)
    if not root.is_dir():
        return None
    if turn(root).get("relation") in ("pending", "inspect", "uncertain"):
        return None
    out = refresh(root, config)
    if out["status"] == "fallback_without_ir":
        return None
    if not out["ok"]:
        return (
            {"decision": "block", "reason": instruction(out)}
            if payload.get("hook_event_name") == "Stop" or not payload.get("tool_name")
            else deny(instruction(out))
        )
    view = sync_queue(root, config)
    if view.degraded or view.best_effort:
        return None
    if not view.queue and not view.pending_answers:
        return None
    if view.pending_answers:
        record_pending_denial(root, view)
    return {"decision": "block", "reason": gate_reason(view)}
