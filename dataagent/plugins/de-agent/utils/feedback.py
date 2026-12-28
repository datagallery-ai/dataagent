"""Session-scoped evidence of explicitly rejected source tables."""

import json
import re

from dataagent import format_hitl_question
from utils.data_task_ir.session_store import atomic_json


def feedback_id(message):
    """Use the history key for model questions even when a provider reuses a call ID."""
    artifact = getattr(message, "artifact", None)
    if isinstance(artifact, dict) and message.name == "request_human_feedback":
        if identity := artifact.get("hitl_interaction_id"):
            return identity
    return getattr(message, "tool_call_id", None)


def load_rejections(context):
    result = {}
    rejected = set()
    for relative in (".memory/hitl_rejected_tables.json", ".runtime/rejected-tables.json"):
        try:
            value = json.loads((context.session.outputs / relative).read_text())
        except (OSError, ValueError):
            continue
        if isinstance(value, dict):
            result.update(value)
            rejected.update(value.get("rejected_tables", []))
    selection = read_selection(context)
    for table, decision in selection.get("tables", {}).items():
        rejected = {t for t in rejected if not tables_match(t, table)}
        if decision == "rejected":
            rejected.add(table)
    if rejected or selection:
        result["rejected_tables"] = sorted(rejected)
    return result


def record_feedback(context, answer):
    clauses = re.split(r"[。；;\n]", str(answer))
    tables = []
    for clause in clauses:
        if re.search(r"拒绝|不使用|不是|不符合|不对|不要(?:再)?使用", clause):
            tables.extend(re.findall(r"\b[a-zA-Z][\w]*\.[a-zA-Z][\w]*\b", clause))
    if not tables:
        return
    ledger = load_rejections(context)
    if ledger.get("feedback") == str(answer) and set(t.lower() for t in tables) <= set(
        ledger.get("rejected_tables", [])
    ):
        return
    ledger["rejected_tables"] = sorted(
        set(ledger.get("rejected_tables", [])) | {t.lower() for t in tables}
    )
    ledger["feedback"] = str(answer)
    ledger["rounds"] = ledger.get("rounds", 0) + 1
    atomic_json(context.session.outputs / ".runtime" / "rejected-tables.json", ledger)


def filter_candidates(context, tables):
    rejected = load_rejections(context).get("rejected_tables", [])
    return [t for t in tables if not any(tables_match(t.get("table", ""), r) for r in rejected)]


def tables_match(a, b):
    a, b = str(a).replace("`", "").lower(), str(b).replace("`", "").lower()
    return bool(a and b) and (a == b or a.endswith("." + b) or b.endswith("." + a))


def read_selection(context):
    try:
        value = json.loads((context.session.outputs / ".runtime/table-selection.json").read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def sync_selection(context, state):
    """Journal explicit table decisions from both human and automatic interactions."""
    ledger = read_selection(context)
    processed = set(ledger.get("processed", []))
    decisions = ledger.setdefault("tables", {})
    changed = False
    for identity, reply in state.get("hitl_history", {}).items():
        if identity in processed:
            continue
        rejected_now = False
        question, answer = (
            format_hitl_question(reply).replace("`", ""),
            reply.get("answer", "").replace("`", ""),
        )
        if re.search(r"输出列|列数|主键|时间窗口", question) and not re.search(
            r"源表|数据源|选表", question
        ):
            processed.add(identity)
            changed = True
            continue
        candidates = list(dict.fromkeys(re.findall(r"\b[a-zA-Z]\w*\.[a-zA-Z]\w*\b", question)))
        # No inferred choice from ambiguous prose; ordinal answers need named candidates.
        for clause in re.split(r"[。，,；;\n]", answer):
            named = re.findall(r"\b[a-zA-Z]\w*\.[a-zA-Z]\w*\b", clause)
            for table in candidates:
                bare = table.rsplit(".", 1)[-1]
                if re.search(r"(?<![\w.])" + re.escape(bare) + r"(?![\w.])", clause):
                    named.append(table)
            ordinal = False
            for i, table in enumerate(candidates, 1):
                if f"第{i}张" in clause or (
                    i <= 9 and f"第{'一二三四五六七八九'[i - 1]}张" in clause
                ):
                    named.append(table)
                    ordinal = True
            negative = bool(re.search(r"拒绝|不使用|不要|不符合|不对|不是|不选|撤回", clause))
            positive = bool(re.search(r"确认|使用|选用|采用|重新|改用|选择|就用|只用", clause))
            positive |= ordinal and not negative
            if not named and re.search(r"全部|都", clause) and (negative or positive):
                named = candidates
            if not named and len(candidates) == 1 and (negative or positive):
                named = candidates
            for table in named:
                canonical = next((t for t in candidates if tables_match(t, table)), table).lower()
                if negative or positive:
                    for existing in list(decisions):
                        if tables_match(existing, canonical):
                            decisions.pop(existing)
                    decisions[canonical] = "rejected" if negative else "confirmed"
                    rejected_now |= negative
                    changed = True
        processed.add(identity)
        ledger["feedback"] = answer
        if rejected_now:
            marker = context.session.outputs / ".semantic/hitl_expand_retrieve_request.json"
            atomic_json(
                marker,
                {
                    "trigger": "table_confirm_rejected",
                    "rejected_tables": [t for t, v in decisions.items() if v == "rejected"],
                },
            )
        changed = True
    if changed:
        ledger["processed"] = sorted(processed)
        atomic_json(context.session.outputs / ".runtime/table-selection.json", ledger)
    return ledger


def confirmed_tables(context):
    try:
        old = json.loads(
            (context.session.outputs / ".memory/hitl_confirmed_tables.json").read_text()
        ).get("confirmed_tables", [])
    except (OSError, ValueError):
        old = []
    selection = read_selection(context).get("tables", {})
    old = [t for t in old if not any(tables_match(t, key) for key in selection)]
    return old + [t for t, value in selection.items() if value == "confirmed"]
