"""Legacy Golden SQL answer rules, adapted to the unified answer collector.

The rules/assets come from main_legacy@7b2abeff. They never update graph messages
or decide how a HITL handler resumes; the framework owns those operations.
"""

import asyncio
from pathlib import Path

from langchain_core.messages import ToolMessage
from utils.golden_answers import (
    _ACTION_PROMPTS,
    _IR_CALIBER_REVIEW_MARKERS,
    _match_golden_sql_by_path,
    classify_hitl_action,
    generate_answer,
)


class GoldenSQLAnswerService:
    def __init__(self, config):
        self.index_path = str(config.get("hitl_task_index_path") or "")
        if not self.index_path or not Path(self.index_path).is_file():
            raise ValueError("auto HITL requires an existing hitl_task_index_path JSON file")

    def reserved_review(self, request):
        return any(marker in request["question"] for marker in _IR_CALIBER_REVIEW_MARKERS)

    async def answer(self, request, context):
        return await asyncio.to_thread(self._answer, request, context)

    def _answer(self, request, context):
        if not request["query"]:
            return {"reason": "no_original_query"}
        action = classify_hitl_action(request["question"])
        if action == "UNA":
            return {
                "answer": _ACTION_PROMPTS["UNA"],
                "action": action,
                "reply_mode": "programmatic",
            }
        sql, task = _match_golden_sql_by_path(request["query"], self.index_path)
        if not sql or not task:
            return {"reason": "golden_match_failed"}
        task = {**task, "golden_sql": sql, "_task_index_path": self.index_path}
        messages = list(request["messages"])
        existing = {m.tool_call_id for m in messages if isinstance(m, ToolMessage)}
        # Policy answers are HumanMessages in the native graph. Reconstruct only
        # the resolver's historical view for the unchanged legacy rejection rules.
        messages.extend(
            ToolMessage(
                content=record["answer"], tool_call_id=identity, name="request_human_feedback"
            )
            for identity, record in request.get("history", {}).items()
            if identity not in existing
        )
        result = generate_answer(
            messages,
            request["query"],
            task,
            request["question"],
            action,
            {},
            context,
        )
        if result is None:
            return None
        answer, info = result
        # Do not copy golden paths/SQL into graph history or agent-visible messages.
        return {"answer": answer, "action": action, "reply_mode": info["reply_mode"]}
