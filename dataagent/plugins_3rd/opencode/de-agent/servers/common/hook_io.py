"""Helpers shared by hook entry points (stdin JSON, workspace paths, output)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from servers.common.config import load_config
from servers.common.session_paths import prepare_task_workspace, resolve_workspace


def workspace(payload: dict, *, create: bool = True) -> Path:
    """Resolve the shared workspace exactly like the MCP servers do.

    Hooks and servers must agree on one directory, otherwise the Stop gate
    looks for reports and state files in a different place than the tools
    wrote them.  The hook payload's ``cwd`` is only used for the final
    ``<cwd>/outputs`` fallback.  ``create=False`` is for intent gating.
    """
    return resolve_workspace(load_config(), cwd=payload.get("cwd"), create=create)


def prepare_workspace(
    payload: dict,
    prompt: str,
    *,
    provisional: bool = False,
    session_id: str | None = None,
) -> Path:
    """Resolve (and create) the task folder for a data-engineering prompt."""
    return prepare_task_workspace(
        load_config(),
        payload.get("cwd"),
        prompt,
        provisional=provisional,
        session_id=session_id or payload.get("session_id"),
    )


def artifact_path(payload: dict, root: Path) -> tuple[Path | None, bool]:
    """Return ``(path, outside_workspace)`` for a Write/Edit tool call."""
    value = (payload.get("tool_input") or {}).get("file_path")
    if not isinstance(value, str) or not value.strip():
        return None, False
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = Path(payload.get("cwd") or Path.cwd()) / path
    path = path.resolve()
    return path, not path.is_relative_to(root)


def deny(reason: str) -> dict:
    """Build a PreToolUse denial payload."""
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def updated_input(tool_input: dict, event: str = "PreToolUse") -> dict:
    """Rewrite a PreToolUse call; the complete input must be returned."""
    return {
        "hookSpecificOutput": {
            "hookEventName": event,
            "updatedInput": dict(tool_input),
        }
    }


def additional_context(text: str, event: str = "PostToolUse") -> dict:
    """Build an additional-context payload without replacing the tool output."""
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


def block(reason: str) -> dict:
    """Build a PostToolUse blocking decision."""
    return {"decision": "block", "reason": reason}


def as_text(value: Any) -> str:
    """Render structured hook output as compact JSON text."""
    import json

    return json.dumps(value, ensure_ascii=False)
