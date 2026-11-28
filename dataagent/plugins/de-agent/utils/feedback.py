"""Session-scoped evidence of explicitly rejected source tables."""

import json
import re

from utils.data_task_ir.session_store import atomic_json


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
    if rejected:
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
    rejected = set(load_rejections(context).get("rejected_tables", []))
    return [t for t in tables if str(t.get("table", "")).lower() not in rejected]
