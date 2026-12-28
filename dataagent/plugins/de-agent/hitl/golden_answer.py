"""Legacy Golden SQL answer rules, adapted to the unified answer collector.

The rules/assets come from main_legacy@7b2abeff. They never update graph messages
or decide how a HITL handler resumes; the framework owns those operations.
"""

import asyncio
from pathlib import Path

from langchain_core.messages import ToolMessage
from utils.feedback import feedback_id
from utils.golden_answers import (
    _ACTION_PROMPTS,
    _IR_CALIBER_REVIEW_MARKERS,
    _match_golden_sql_by_path,
    classify_hitl_action,
    generate_answer,
)

from dataagent import AgentContext, AnswerRequest, AnswerResult, format_hitl_question


class GoldenSQLAnswerService:
    def __init__(self, params):
        self.index_path = str(params.get("hitl_task_index_path") or "")
        if not self.index_path or not Path(self.index_path).is_file():
            raise ValueError(
                "de-agent Auto Resolver requires an existing hitl_task_index_path JSON file"
            )
        self.budget = params.get("hitl_budget", 4)
        if type(self.budget) is not int or self.budget < 0:
            raise ValueError("de-agent Auto Resolver budget must be a nonnegative integer")

    @staticmethod
    def _is_review(question: str) -> bool:
        return any(marker in question for marker in _IR_CALIBER_REVIEW_MARKERS)

    async def answer(self, request: AnswerRequest, context: AgentContext) -> AnswerResult | None:
        history = list(request.get("history", {}).values())
        if len(history) >= self.budget and (
            not self._is_review(request["question"])
            or any(self._is_review(format_hitl_question(record)) for record in history)
        ):
            return {
                "answer": "已达交互预算上限，请基于已有信息完成最终 SQL，不再询问。",
                "action": "BUDGET_EXHAUSTED",
                "reply_mode": "fallback",
            }
        if normalized := request.get("question_norm"):
            for record in reversed(history):
                if (
                    record.get("question_norm") == normalized
                    and record.get("query") == request["query"]
                ):
                    return {
                        "answer": record["answer"],
                        "action": "DEDUP_HIT",
                        "reply_mode": "reused",
                    }
        return await asyncio.to_thread(self._answer, request, context)

    def _answer(self, request, context):
        if not request["query"]:
            return None
        action = classify_hitl_action(request["question"])
        if action == "UNA":
            return {
                "answer": _ACTION_PROMPTS["UNA"],
                "action": action,
                "reply_mode": "programmatic",
            }
        sql, task = _match_golden_sql_by_path(request["query"], self.index_path)
        if not sql or not task:
            return None
        task = {**task, "golden_sql": sql, "_task_index_path": self.index_path}
        messages = []
        for message in request["messages"]:
            if isinstance(message, ToolMessage) and message.name == "request_human_feedback":
                artifact = message.artifact
                answer = artifact.get("hitl_answer") if isinstance(artifact, dict) else None
                if isinstance(answer, str):
                    message = message.model_copy(update={"content": answer})
            messages.append(message)
        existing = {feedback_id(m) for m in messages if isinstance(m, ToolMessage)}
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
