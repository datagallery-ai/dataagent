"""Preload metadata at the native task boundary, where the original query is available."""

import json

import httpx
from langchain_core.messages import HumanMessage, ToolMessage
from utils.evidence import evidence_turn
from utils.feedback import load_rejections, sync_selection
from utils.recall import recall_candidates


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
