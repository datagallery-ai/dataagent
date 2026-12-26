"""Structured pre-SQL caliber review built from confirmed DataTaskIR fields.

The legacy ``ir_caliber_review_guard`` rendered a structured summary of the
confirmed IR and a separate list of pending questions.  The plugin keeps that
shape, but only as text inside the existing ``guard_caliber_review`` denial: a
hook cannot open an interaction, it can only tell the model what to ask.
"""

from __future__ import annotations

from pathlib import Path

from ..config import load_config
from .ir_queue import sync_queue
from .ir_render import (
    IR_CALIBER_REVIEW_MARKER,
    IR_CALIBER_REVIEW_USER_MARKER,
    format_pending_action,
    render_review_summary,
)
from .ir_state import read_merged_state


def _view(workspace: Path) -> dict:
    """Sync the queue once so answered questions do not reappear in the review."""
    try:
        view = sync_queue(workspace, load_config())
    except (OSError, ValueError):
        return read_merged_state(workspace)
    return {
        "fields": view.fields,
        "hitl_queue": view.queue,
        "pending_answer_fields": view.pending_answers,
        "best_effort": view.best_effort,
        "best_effort_reason": view.best_effort_reason,
        "degraded": view.degraded,
    }


def review_context(workspace: Path, *, max_items: int = 2) -> dict:
    """Return the confirmed summary plus pending questions for one review."""
    merged = _view(workspace)
    fields = merged.get("fields") or {}
    summary = render_review_summary(fields)
    questions = list(merged.get("hitl_queue") or [])
    if max_items > 0:
        questions = questions[:max_items]
    pending_answers = dict(merged.get("pending_answer_fields") or {})
    best_effort = bool(merged.get("best_effort"))
    return {
        "summary": summary,
        "questions": questions,
        "pending_action": format_pending_action(questions),
        "pending_answers": pending_answers,
        "best_effort": best_effort,
        "best_effort_reason": str(merged.get("best_effort_reason") or ""),
        "degraded": bool(merged.get("degraded")),
    }


def review_reason(workspace: Path, *, base_reason: str = "") -> str:
    """Compose the denial reason with the structured review summary."""
    context = review_context(workspace)
    lines = [f"{IR_CALIBER_REVIEW_MARKER}：请在写 SQL 前核对以下已确认口径。"]
    if context["summary"]:
        lines.append("")
        lines.append(f"【已确认口径摘要（{IR_CALIBER_REVIEW_USER_MARKER}）】")
        lines.append(context["summary"])
    else:
        lines.append("当前 DataTaskIR 尚无已确认字段；请先完成口径提取，或说明无需业务口径。")
    if context["pending_action"]:
        lines.append("")
        lines.append("【待确认业务口径】")
        lines.append(context["pending_action"])
    if context["pending_answers"]:
        lines.append("")
        lines.append("【已答复但尚未写回 DataTaskIR】")
        for item in context["pending_answers"].values():
            lines.append(f"- 【{item.get('title', '')}】{item.get('question', '')}")
            answer = str(item.get("answer") or "").strip()
            if answer:
                lines.append(f"  答复：{answer}")
        lines.append("请先调用 update_ir_fields 写回 value 并清空 unresolved。")
    if context["best_effort"]:
        lines.append("")
        lines.append(
            "IR 追问预算已耗尽，可按已确认口径 best-effort 继续；"
            f"原因：{context['best_effort_reason'] or 'best_effort'}。"
        )
    if base_reason:
        lines.append("")
        lines.append(base_reason)
    lines.append("")
    lines.append(
        "请调用 AskUserQuestion 一次问完上述业务口径；确认后调用 "
        'mcp__plugin_de-agent_checks__mark_hitl_ready(stage="caliber", '
        'reason="已确认口径")。若无需澄清，也调用该工具并写明理由。'
    )
    return "\n".join(lines).strip()
