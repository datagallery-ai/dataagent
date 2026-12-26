"""File guards: first INSERT must come from NL2SQL, written SQL is re-checked.

CodeAgent cannot replace a tool output, so these hooks return
``additionalContext`` (or ``decision: block`` for hard errors) instead of the
old ToolMessage replacement.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path

from servers.common.checks.sql_rules import check_ddl_text, check_dml_text
from servers.common.hook_io import additional_context, artifact_path, block, deny, workspace
from servers.common.session_paths import staged_insert_paths

_WRITE_COMMANDS = {"cp", "mv", "install", "tee", "copy", "move", "xcopy"}
_REDIRECT = re.compile(r"(?:^|[^>])>{1,2}\s*(\"[^\"]+\"|'[^']+'|[^\s;&|]+)")
_SEGMENT_SPLIT = re.compile(r"&&|\|\||;|\n")


def _staged_by_nl2sql(root: Path, path: Path, content: str) -> bool:
    """Return True when the content was registered by the nl2sql staging area."""
    expected = content.strip()
    for candidate in staged_insert_paths(root):
        if candidate.name == path.name:
            return True
        try:
            if candidate.read_text(encoding="utf-8").strip() == expected:
                return True
        except (OSError, UnicodeError):
            continue
    return False


def guard_insert(payload: dict) -> dict | None:
    """Keep SQL artifacts in the workspace and route first INSERTs via NL2SQL."""
    root = workspace(payload, create=False)
    path, outside = artifact_path(payload, root)
    if (
        path is None
        or path.suffix.lower() != ".sql"
        or not path.name.lower().startswith(("create_", "insert_"))
    ):
        return None
    if path.is_relative_to(root / "state" / "nl2sql"):
        return None
    if outside:
        return deny(
            "SQL artifacts must stay inside the session outputs directory "
            f"(current workspace: {root}); do not write to the working "
            "directory or another de-agent-outputs folder."
        )
    if not path.name.lower().startswith("insert_"):
        return None
    if path.exists():
        return None
    content = str((payload.get("tool_input") or {}).get("content") or "")
    if content and _staged_by_nl2sql(root, path, content):
        return None
    return deny(
        "Create the initial INSERT via the de-agent:nl2sql subagent. It writes the SQL to "
        "state/nl2sql/; copy that content verbatim into insert_*.sql. "
        "Subsequent edits of an existing insert_*.sql are allowed."
    )


def _shell_write_targets(command: str) -> list[str]:
    """Extract likely write destinations from a shell command."""
    targets = [match.group(1) for match in _REDIRECT.finditer(command)]
    for segment in _SEGMENT_SPLIT.split(command):
        try:
            parts = shlex.split(segment, posix=False)
        except ValueError:
            continue
        if not parts or parts[0].strip("\"'").lower() not in _WRITE_COMMANDS:
            continue
        args = [part for part in parts[1:] if not part.startswith("-")]
        if len(args) >= 2:
            targets.append(args[-1])
    return targets


def guard_shell_write(payload: dict) -> dict | None:
    """Warn when Bash copies or redirects SQL outside the task workspace."""
    if payload.get("tool_name") != "Bash":
        return None
    tool_input = payload.get("tool_input") or {}
    command = str(tool_input.get("command") or "") if isinstance(tool_input, dict) else ""
    if not command.strip():
        return None
    root = workspace(payload, create=False)
    if not root.is_dir():
        return None
    base = Path(payload.get("cwd") or Path.cwd())
    outside: list[str] = []
    for raw in _shell_write_targets(command):
        text = raw.strip().strip("\"'")
        if not text:
            continue
        path = Path(text).expanduser()
        if not path.is_absolute():
            path = base / path
        try:
            path = path.resolve()
        except OSError:
            continue
        if path.is_relative_to(root):
            continue
        if path.suffix.lower() == ".sql" or "nl2sql" in path.parts:
            outside.append(str(path))
    if not outside:
        return None
    return additional_context(
        "检测到 Bash 将 SQL/暂存文件写到当前任务 workspace 之外：\n"
        + "\n".join(f"- {item}" for item in outside)
        + f"\n请改写到 `{root}`；最终 SQL 应位于该目录，暂存区为 `{root / 'state' / 'nl2sql'}`。",
        event="PreToolUse",
    )


def _check(payload: dict, prefix: str, checker) -> dict | None:
    path, outside = artifact_path(payload, workspace(payload, create=False))
    if path is None or path.suffix.lower() != ".sql" or not path.name.lower().startswith(prefix):
        return None
    if outside or not path.is_file():
        return None
    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        return additional_context(f"SQL 文件已写入，但读取失败，尚未校验：{exc}")
    outcome = checker(content)
    if outcome.status == "PASS":
        return None
    reason = "\n".join(outcome.errors)
    if not reason:
        return None
    return block(f"{path.name} 静态检查未通过（{outcome.status}）：\n{reason}")


def check_ddl(payload: dict) -> dict | None:
    """Re-check ``create_*.sql`` after a write or edit."""
    return _check(payload, "create_", check_ddl_text)


def check_insert_syntax(payload: dict) -> dict | None:
    """Re-check ``insert_*.sql`` after a write or edit."""
    return _check(payload, "insert_", check_dml_text)
