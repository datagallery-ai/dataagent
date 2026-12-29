"""Preload metadata for recall and retain cited source rows for DataTaskIR."""

import json
from collections import defaultdict
from pathlib import Path

import httpx
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from utils.column_enum_values import enum_entry_json, enum_values_limit, observed_enums
from utils.data_task_ir.inputs import successful_reads
from utils.data_task_ir.runtime import ir_enabled, ir_state
from utils.evidence import evidence_turn, evidence_turn_id, read_evidence
from utils.feedback import load_rejections, sync_selection
from utils.recall import recall_candidates


def _citation_key(line):
    citation = line.strip().removeprefix("- ").strip("`")
    name, _, entry = citation.partition(" ")
    try:
        return f"{name} {enum_entry_json(json.loads(entry.strip('`')))}"
    except (ValueError, RecursionError):
        return citation


def record_enum_evidence(state, runtime, *, params):
    """Retain only source row references before task discards the child's tool history."""
    context = runtime.context
    messages = state.get("messages", [])
    if not messages or not ir_enabled(context) or not enum_values_limit(context):
        return
    reply = messages[-1]
    if not isinstance(reply, AIMessage) or reply.tool_calls:
        return

    pages = defaultdict(dict)
    root = context.session.outputs.resolve()
    for args, message in successful_reads(state):
        path = (root / args["file_path"]).resolve()
        if path.parent != root / "metadata" or path.suffix != ".txt":
            continue
        lines = message.text.split("\n")
        if lines[0].startswith("@@ lines "):
            lines = lines[1:]
        offset = args.get("offset", 0)
        if isinstance(offset, int):
            pages[path].update(enumerate(lines, start=max(0, offset)))
    if not pages:
        return

    # Unqualified citations are safe only when the observed rows identify a single source.
    candidates = defaultdict(set)
    for record in read_evidence(context, turn_id=evidence_turn_id(context)):
        path = record.get("enum_values_path")
        if record.get("kind") != "schema" or not path:
            continue
        observed = pages.get(Path(path).resolve())
        if not observed:
            continue
        table = record["query"]
        for name, key, entry in observed_enums(table, record["payload"], observed):
            source = (table, name, key)
            candidates[f"{name} {key}"].add(source)
            # Accept earlier value = description citations only for actual mappings.
            if isinstance(entry, dict) and "value" in entry and entry.get("description"):
                citation = f"{entry['value']} = {entry['description']}"
                candidates[f"{name} {citation}"].add(source)
                candidates[citation].add(source)

    selections = ir_state(context).setdefault("enum_selections", {})
    for line in reply.text.splitlines():
        matches = candidates.get(_citation_key(line))
        if matches and len(matches) == 1:
            table, name, key = next(iter(matches))
            selections.setdefault(table, {}).setdefault(name, set()).add(key)


def prepare_recall(request, *, params):
    """Inject cached semantic candidates before delegating metadata recall to its native child."""
    arguments = request.tool_call.get("args", {})
    if arguments.get("subagent_type") != "metadata-recall":
        return None
    context = request.runtime.context
    turn = evidence_turn(context)
    query = _original_query(request.state.get("messages", []))
    try:
        if not query:
            raise ValueError("The original user query is required for metadata recall")
        sync_selection(request.runtime.context, request.state)
        result = recall_candidates(context, query, arguments.get("description", ""), turn=turn)
    except (httpx.HTTPError, ValueError) as exc:
        return ToolMessage(
            content=(
                f"Metadata preloading failed ({type(exc).__name__}); metadata-recall was not started. "
                "No source tables have been established by this call."
            ),
            tool_call_id=request.tool_call.get("id", ""),
            name=request.tool_call.get("name"),
            status="error",
        )
    rejected = load_rejections(context)
    context_text = json.dumps(result.get("tables"), ensure_ascii=False)
    description = (
        arguments.get("description", "")
        + "\n\n原始用户问题（只作为检索背景）：\n"
        + query
        + "\n\n<semantic_retrieve_context>\n"
        + context_text
        + "\n</semantic_retrieve_context>\n"
        + "以上候选表已由前置 Hook 按原始用户问题召回并缓存。"
        + "直接使用以上清单，不要翻页扫描 metadata/retrieve_*.json。按需补充 schema、UDF、Join 证据；只查清单或任务、用户明确给出的完整表名，禁止修改后缀试探。单表失败继续，逐表查完相关候选，最后统一汇报。用户已拒绝的数据源不得再次提案。"
        + "\n"
        + result.get("caliber_note", "")
        + ("\n用户拒绝口径：" + str(rejected.get("feedback")) if rejected else "")
    )
    return request.override(
        tool_call={**request.tool_call, "args": {**arguments, "description": description}}
    )


def _original_query(messages):
    for message in reversed(messages):
        if isinstance(message, HumanMessage):
            if str(message.id or "").startswith(("hitl_feedback_", "delivery_")):
                continue
            return message.text.strip()
        if isinstance(message, dict) and message.get("role", message.get("type")) in {
            "user",
            "human",
        }:
            content = message.get("content")
            if isinstance(content, str):
                return content.strip()
    return ""
