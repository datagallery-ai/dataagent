"""IR unanswered-question queue.

The hook process turns ``state/ir_fields.json`` (written by the MCP tool) into a
bounded queue of questions.  Answers are not pushed by the resolver directly:
they are absorbed from ``state/hitl.json`` by ``seq`` on the next sync, so the
two writers never race and a non-IR answer can never clear an IR question.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import hitl_state
from .ir_state import (
    FIELD_IDS,
    read_fields,
    read_last_good,
    read_merged_state,
    read_state,
    write_last_good,
    write_state,
)

IR_HITL_USER_TITLES = {
    "identity": "统计主键",
    "sources": "数据来源与关联",
    "time_context": "时间范围",
    "output_features": "输出指标",
    "pipeline": "计算步骤",
    "sequence": "排序与截断",
}
IR_QUESTION_MARKERS = ("DataTaskIR", "待确认业务口径", "未确认口径")
IR_FIELD_PRIORITY = ("identity", "sources", "time_context", "output_features")
WILDCARD_FIELD = "*"
DEFAULT_QUEUE_MAX_ITEMS = 2
PENDING_KEY = "pending_answer_fields"
PENDING_COUNT_KEY = "pending_answer_counts"


@dataclass
class IrView:
    fields: dict = field(default_factory=dict)
    queue: list[dict] = field(default_factory=list)
    cleared_fields: dict[str, str] = field(default_factory=dict)
    best_effort: bool = False
    best_effort_reason: str = ""
    degraded: bool = False
    answered_fields: set[str] = field(default_factory=set)
    pending_answers: dict[str, dict] = field(default_factory=dict)
    fingerprint: str = ""
    changed: bool = False


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def question_hash(question: str) -> str:
    return _sha(question.strip())[:16]


def _field_apply_digest(entry: dict) -> str:
    """Digest of the parts an answer must change when it is written back.

    ``rationale`` is deliberately excluded: rewording an explanation is not a
    field update.  ``value`` / ``unresolved`` / ``question`` are what the gate
    consumes.
    """
    payload = {
        "value": entry.get("value"),
        "unresolved": list(entry.get("unresolved") or []),
        "question": str(entry.get("question") or "").strip(),
    }
    return _sha(json.dumps(payload, ensure_ascii=False, sort_keys=True))[:16]


def _answer_text(ask: dict) -> str:
    answer = ask.get("answers")
    if isinstance(answer, list):
        return "\n".join(str(item) for item in answer if str(item).strip())
    return str(answer or "").strip()


def field_ids_from_question(question: str) -> set[str]:
    """Map ``【标题】`` markers back to field_ids; ``*`` means IR without a title."""
    text = question or ""
    found: set[str] = set()
    for field_id, title in IR_HITL_USER_TITLES.items():
        if f"【{title}】" in text or f"【{field_id}】" in text:
            found.add(field_id)
    if found:
        return found
    if any(marker in text for marker in IR_QUESTION_MARKERS):
        return {WILDCARD_FIELD}
    return set()


def is_ir_question(question: str) -> bool:
    return bool(field_ids_from_question(question))


def collect_questions(fields: dict, blocking_fields: tuple[str, ...], max_items: int) -> list[dict]:
    """Collect blocking fields that still have an unresolved question."""
    items: list[dict] = []
    ordered = list(IR_FIELD_PRIORITY) + [
        field_id for field_id in FIELD_IDS if field_id not in IR_FIELD_PRIORITY
    ]
    for field_id in ordered:
        if blocking_fields and field_id not in blocking_fields:
            continue
        entry = fields.get(field_id)
        if not isinstance(entry, dict):
            continue
        unresolved = entry.get("unresolved") or []
        question = str(entry.get("question") or "").strip()
        if not unresolved or not question:
            continue
        items.append(
            {
                "field_id": field_id,
                "title": IR_HITL_USER_TITLES.get(field_id, field_id),
                "question": question,
                "unresolved": [str(item) for item in unresolved],
            }
        )
    if max_items > 0:
        items = items[:max_items]
    return items


def _ir_config(config) -> object:
    hitl = getattr(config, "hitl", None)
    return getattr(hitl, "ir_question", None)


def _int_attr(obj, name: str, default: int) -> int:
    value = getattr(obj, name, default)
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _queue_fingerprint(queue: list[dict]) -> str:
    payload = "\n".join(f"{item['field_id']}::{item['question']}" for item in queue)
    return "sha256:" + _sha(payload)[:16] if payload else ""


def _new_asks(state: dict, processed: int) -> list[dict]:
    asks = state.get("asks")
    if not isinstance(asks, list):
        return []
    result = []
    for item in asks:
        if not isinstance(item, dict):
            continue
        try:
            seq = int(item.get("seq", 0) or 0)
        except (TypeError, ValueError):
            seq = 0
        if seq > processed:
            result.append({**item, "seq": seq})
    return sorted(result, key=lambda item: item["seq"])


def _ask_text(ask: dict) -> str:
    questions = ask.get("questions")
    if isinstance(questions, list):
        text = "\n".join(str(item) for item in questions)
    else:
        text = str(questions or "")
    return text or str(ask.get("question_norm") or "")


def sync_queue(workspace: Path, config) -> IrView:
    """Recompute the IR question queue and persist the outcome to ``ir.json``."""
    merged = read_merged_state(workspace)
    raw = read_state(workspace) or {}
    fields = merged.get("fields") or {}
    degraded = bool(merged.get("degraded"))
    ir_cfg = _ir_config(config)
    blocking = tuple(
        getattr(ir_cfg, "blocking_fields", None)
        or ("identity", "sources", "time_context", "output_features")
    )
    max_items = _int_attr(ir_cfg, "queue_max_items", DEFAULT_QUEUE_MAX_ITEMS)
    max_field = _int_attr(ir_cfg, "max_same_field_asks", 2)
    max_fp = _int_attr(ir_cfg, "max_same_fingerprint_asks", 2)

    processed = int(raw.get("processed_ask_seq", 0) or 0)
    hitl = hitl_state.read_state(workspace)
    new_asks = _new_asks(hitl, processed)
    max_seq = max([processed, *[item["seq"] for item in new_asks]])

    max_unapplied = _int_attr(ir_cfg, "max_unapplied_answer_asks", 2)
    cleared = dict(raw.get("cleared_fields") or {})
    pending = dict(raw.get(PENDING_KEY) or {})
    pending_counts = dict(raw.get(PENDING_COUNT_KEY) or {})

    # A pending answer is applied once the field's value/unresolved/question
    # actually changes (or the field disappears).  Rationale-only edits do not
    # count, so the model cannot clear the gate by re-wording.
    for field_id in list(pending):
        entry = fields.get(field_id)
        if not isinstance(entry, dict) or (
            _field_apply_digest(entry) != pending[field_id].get("field_digest")
        ):
            pending.pop(field_id, None)
            pending_counts.pop(field_id, None)

    blocking_set = set(blocking)
    answered: set[str] = set()
    last_ir: dict | None = None
    for ask in new_asks:
        text = _ask_text(ask)
        ids = field_ids_from_question(text)
        if not ids:
            continue
        last_ir = ask
        if WILDCARD_FIELD in ids:
            ids = {
                item["field_id"] for item in raw.get("hitl_queue") or [] if isinstance(item, dict)
            }
            ids = ids or set(FIELD_IDS)
        for field_id in ids:
            answered.add(field_id)
            entry = fields.get(field_id)
            entry = entry if isinstance(entry, dict) else {}
            # Pin the exact question text that was answered so a *different*
            # later question on the same field can re-enter the queue.
            cleared[field_id] = question_hash(str(entry.get("question") or "") or text)
            if (
                field_id in blocking_set
                and entry.get("unresolved")
                and str(entry.get("question") or "").strip()
            ):
                pending[field_id] = {
                    "field_id": field_id,
                    "title": IR_HITL_USER_TITLES.get(field_id, field_id),
                    "question": str(entry.get("question") or ""),
                    "answer": _answer_text(ask),
                    "seq": ask.get("seq"),
                    "field_digest": _field_apply_digest(entry),
                }
            else:
                # The answer arrived after the field was already updated.
                pending.pop(field_id, None)
                pending_counts.pop(field_id, None)

    # Bounded write-back window: after N denials stop blocking on the same
    # unapplied answer, otherwise a non-compliant model would deadlock.
    if max_unapplied > 0:
        for field_id in list(pending):
            if int(pending_counts.get(field_id, 0) or 0) >= max_unapplied:
                pending.pop(field_id, None)
                pending_counts.pop(field_id, None)

    field_counts = dict(raw.get("field_ask_counts") or {})
    fp_counts = dict(raw.get("fingerprint_ask_counts") or {})
    best_effort = bool(raw.get("best_effort"))
    best_reason = str(raw.get("best_effort_reason") or "")

    queue: list[dict] = []
    if not degraded and not best_effort:
        for item in collect_questions(fields, blocking, max_items):
            field_id = item["field_id"]
            digest = question_hash(item["question"])
            if cleared.get(field_id) == digest:
                continue
            if field_id in answered:
                continue
            if max_field > 0 and int(field_counts.get(field_id, 0) or 0) >= max_field:
                continue
            queue.append(item)
        fingerprint = _queue_fingerprint(queue)
        if queue and max_fp > 0 and int(fp_counts.get(fingerprint, 0) or 0) >= max_fp:
            best_effort = True
            best_reason = "best_effort: repeated IR question fingerprint"
            queue = []
    else:
        fingerprint = ""

    if best_effort:
        pending = {}
        pending_counts = {}

    digest = str(raw.get("ir_feedback_digest") or "")
    if last_ir is not None:
        digest = (
            "sha256:"
            + _sha(f"{last_ir['seq']}\n{_ask_text(last_ir)}\n{last_ir.get('answers', '')}")[:16]
        )

    payload = dict(raw)
    payload["version"] = 1
    payload["tasks"] = list(raw.get("tasks", []))
    payload["hitl_queue"] = queue
    payload["hitl_fingerprint"] = fingerprint or str(raw.get("hitl_fingerprint") or "")
    payload["cleared_fields"] = cleared
    payload[PENDING_KEY] = pending
    payload[PENDING_COUNT_KEY] = pending_counts
    payload["field_ask_counts"] = field_counts
    payload["fingerprint_ask_counts"] = fp_counts
    payload["processed_ask_seq"] = max_seq
    payload["ir_feedback_digest"] = digest
    payload["best_effort"] = best_effort
    payload["best_effort_reason"] = best_reason
    payload["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    write_state(workspace, payload)
    if not degraded:
        last_good = read_last_good(workspace)
        if last_good is None or last_good.get("fields") != fields:
            write_last_good(workspace, fields, queue)

    old_queue = raw.get("hitl_queue")
    pending_answers = {} if degraded else pending
    changed = (
        old_queue != queue
        or raw.get("hitl_fingerprint") != payload["hitl_fingerprint"]
        or raw.get(PENDING_KEY) != pending
        or processed != max_seq
    )
    return IrView(
        fields=fields,
        queue=queue,
        cleared_fields=cleared,
        best_effort=best_effort,
        best_effort_reason=best_reason,
        degraded=degraded,
        answered_fields=answered,
        pending_answers=pending_answers,
        fingerprint=payload["hitl_fingerprint"],
        changed=changed,
    )


def reconcile_pending_answers(workspace: Path) -> list[str]:
    """Drop pending answers whose fields changed; returns applied field_ids."""
    state = read_state(workspace)
    if state is None:
        return []
    pending = dict(state.get(PENDING_KEY) or {})
    if not pending:
        return []
    fields = read_fields(workspace) or {}
    counts = dict(state.get(PENDING_COUNT_KEY) or {})
    applied: list[str] = []
    for field_id in list(pending):
        entry = fields.get(field_id)
        if isinstance(entry, dict) and (
            _field_apply_digest(entry) == pending[field_id].get("field_digest")
        ):
            continue
        pending.pop(field_id, None)
        counts.pop(field_id, None)
        if isinstance(entry, dict):
            applied.append(field_id)
    state[PENDING_KEY] = pending
    state[PENDING_COUNT_KEY] = counts
    state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    write_state(workspace, state)
    return applied


def record_gate_denial(workspace: Path, view: IrView) -> int:
    """Bump fingerprint/field counters; returns total fingerprint denials."""
    state = read_state(workspace) or {}
    fp_counts = dict(state.get("fingerprint_ask_counts") or {})
    field_counts = dict(state.get("field_ask_counts") or {})
    pending_counts = dict(state.get(PENDING_COUNT_KEY) or {})
    if view.fingerprint:
        fp_counts[view.fingerprint] = int(fp_counts.get(view.fingerprint, 0) or 0) + 1
    for item in view.queue:
        field_id = item["field_id"]
        field_counts[field_id] = int(field_counts.get(field_id, 0) or 0) + 1
    for field_id in view.pending_answers:
        pending_counts[field_id] = int(pending_counts.get(field_id, 0) or 0) + 1
    state["fingerprint_ask_counts"] = fp_counts
    state["field_ask_counts"] = field_counts
    state[PENDING_COUNT_KEY] = pending_counts
    state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    write_state(workspace, state)
    return int(fp_counts.get(view.fingerprint, 0) or 0)


def record_pending_denial(workspace: Path, view: IrView) -> None:
    """Bump only the unapplied-answer counters (Stop gate must not spend ask budget)."""
    state = read_state(workspace) or {}
    counts = dict(state.get(PENDING_COUNT_KEY) or {})
    for field_id in view.pending_answers:
        counts[field_id] = int(counts.get(field_id, 0) or 0) + 1
    state[PENDING_COUNT_KEY] = counts
    state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    write_state(workspace, state)


def mark_best_effort(workspace: Path, reason: str) -> None:
    state = read_state(workspace) or {}
    state["best_effort"] = True
    state["best_effort_reason"] = reason
    state["hitl_queue"] = []
    state[PENDING_KEY] = {}
    state[PENDING_COUNT_KEY] = {}
    state["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    write_state(workspace, state)


def gate_reason(view: IrView, best_effort_note: str = "") -> str:
    lines = ["DataTaskIR 未确认口径，暂不允许继续："]
    for item in view.queue:
        lines.append(f"- 【{item['title']}】{item['question']}")
        for detail in item.get("unresolved") or []:
            lines.append(f"  - {detail}")
    if view.pending_answers:
        if view.queue:
            lines.append("")
        lines.append("以下口径已收到答复，但尚未写回 DataTaskIR：")
        for item in view.pending_answers.values():
            lines.append(f"- 【{item['title']}】{item['question']}")
            answer = str(item.get("answer") or "").strip()
            if answer:
                lines.append(f"  答复：{answer}")
        lines.append(
            "请先调用 update_ir_fields 写入 value、清空对应 unresolved 并更新 question，"
            "再继续；只改 rationale 不算写回。"
        )
    if best_effort_note:
        lines.append(best_effort_note)
    lines.append(
        "请调用 AskUserQuestion 逐项澄清，禁止直接调用 nl2sql / check-and-repair-sql "
        "或写入交付 SQL。拿到答复后调用 update_ir_fields 把结论写回 IR 字段。"
    )
    return "\n".join(lines)
