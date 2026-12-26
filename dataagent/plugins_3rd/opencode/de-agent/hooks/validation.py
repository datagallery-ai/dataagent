"""PostToolUse reminder: tell the agent which delivery units still need checking.

The checker's own state is not trusted here: a unit that was validated and
then edited has an invalid result, and a unit that was never validated has no
result at all.  Both are reported so the agent knows what to call the checker
for.

This hook only reads files.  It never runs DataOps, so it stays cheap enough to
run after every SQL write.
"""

from __future__ import annotations

import json
from pathlib import Path

from servers.common.hook_io import additional_context, artifact_path, workspace
from servers.common.session_paths import write_json
from servers.common.validation.plan import PlanError, build_plan
from servers.common.validation.state import Ledger, digest_text

#: File holding the last reminder signature, so an unchanged workspace does not
#: repeat the same reminder after every edit.
_REMINDER_NAME = "validation_reminder.json"


def _reminder_path(root: Path) -> Path:
    return root / "state" / _REMINDER_NAME


def _load_signature(root: Path) -> list[str]:
    try:
        payload = json.loads(_reminder_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    value = payload.get("needs_check") if isinstance(payload, dict) else None
    return [str(item) for item in value] if isinstance(value, list) else []


def _dependency_chain(plan) -> str:
    """Render the dependency order of the units for the reminder."""
    return "->".join(plan.order) if plan.order else "无"


def remind_plan(payload: dict) -> dict | None:
    """Remind the agent to run ``check_sql_plan`` after a SQL write."""
    if payload.get("tool_name") not in {"Write", "Edit"}:
        return None
    root = workspace(payload, create=False)
    if not root.is_dir():
        return None
    path, outside = artifact_path(payload, root)
    if (
        path is None
        or outside
        or path.suffix.lower() != ".sql"
        or not path.name.lower().startswith(("create_", "insert_"))
    ):
        return None

    try:
        plan = build_plan(root)
    except (PlanError, OSError):
        return None
    complete = {unit_id: unit for unit_id, unit in plan.units.items() if unit.is_complete}
    # A single independent pair is covered by check_sql; this reminder exists
    # for the chain case where checking pairs one by one fails on dependencies.
    if len(complete) < 2:
        return None

    ledger = Ledger.load(root, turn=0)
    needs_check: list[str] = []
    for unit_id, unit in complete.items():
        digest = {
            "ddl": digest_text(unit.ddl_sql),
            "dml": digest_text(unit.dml_sql or ""),
        }
        entry = ledger.entry(unit_id)
        if entry is None or not entry.last_validated_digest:
            needs_check.append(f"单元 `{unit_id}` 尚未校验")
            continue
        if entry.last_validated_digest != digest:
            needs_check.append(f"单元 `{unit_id}` 在上次校验后被修改，结论已失效")
            continue
        if ledger.upstream_changed(unit_id):
            needs_check.append(f"单元 `{unit_id}` 的上游已变更，结论已失效")
    if not needs_check:
        return None

    signature = sorted(needs_check)
    if _load_signature(root) == signature:
        return None
    try:
        write_json(_reminder_path(root), {"needs_check": signature})
    except OSError:
        pass

    chain = _dependency_chain(plan)
    return additional_context(
        f"交付检查：检测到 {len(complete)} 个交付单元（{chain}）。"
        + "；".join(needs_check)
        + "。请调用 check_sql_plan() 完成静态校验，"
        "并用 trial_compute_plan() 按依赖顺序做 DataOps 试算；"
        "这两个工具会自动发现全部单元，不要逐对调用 check_sql / trial_compute_table。"
    )
