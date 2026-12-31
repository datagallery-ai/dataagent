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
    _classify_action_with_llm,
    _is_table_choice_ask,
    _match_golden_sql_by_path,
    classify_hitl_action,
    generate_answer,
)

from dataagent import AgentContext, AnswerRequest, AnswerResult, format_hitl_question

# Agent 经 request_human_feedback 的 metadata={"question_type": ...} 声明的类型 → action
# 直映射：声明即路由，绕开关键词分类链（含 override 链）的误判面。未声明/OTHER
# 保持关键词链快路径，回放语义不变。
QUESTION_TYPE_ACTION = {
    "TABLE_SELECTION": "TABLE_CONFIRM",
    "CALIBER_CHOICE": "AMBIGUITY_CLARIFY",
    "OUTPUT_SCHEMA": "OUTPUT_SCHEMA_PREVIEW",
    "FINAL_REVIEW": "AMBIGUITY_CLARIFY",  # generate_answer 里 FINAL_REVIEW 走口径检视 prompt
}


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

    @staticmethod
    def _declared_type(entry: dict) -> str:
        return (entry.get("metadata") or {}).get("question_type") or "OTHER"

    async def answer(self, request: AnswerRequest, context: AgentContext) -> AnswerResult | None:
        history = list(request.get("history", {}).values())
        if len(history) >= self.budget and (
            not (
                self._declared_type(request) == "FINAL_REVIEW"
                or self._is_review(request["question"])
            )
            or any(
                self._declared_type(record) == "FINAL_REVIEW"
                or self._is_review(format_hitl_question(record))
                for record in history
            )
        ):
            return {
                "answer": "已达交互预算上限，请基于已有信息完成最终 SQL，不再询问。",
                "action": "BUDGET_EXHAUSTED",
                "reply_mode": "fallback",
            }
        if normalized := request.get("question_norm"):
            declared = self._declared_type(request)
            for record in reversed(history):
                if (
                    record.get("question_norm") == normalized
                    and record.get("query") == request["query"]
                    and self._declared_type(record) == declared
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
        question_type = self._declared_type(request)
        if question_type in QUESTION_TYPE_ACTION:
            action = QUESTION_TYPE_ACTION[question_type]
            action_source = "declared"
        else:
            action = classify_hitl_action(request["question"])
            action_source = "keyword"
            # 兜底层：关键词链落 UNA（拒答白耗一轮）或表选择问疑似误路由
            # （≥2 候选表但 action 不是 TABLE_CONFIRM——列数/口径词抢占或混合
            # 问降级的逃逸带）时，用 LLM 只对问题文本做分类改判。改判失败
            # 回落关键词结果；改判成功后回复仍走程序化模板。
            needs_llm_reclassification = action == "UNA" or (
                action != "TABLE_CONFIRM" and _is_table_choice_ask(request["question"])
            )
            if needs_llm_reclassification:
                reclassified = _classify_action_with_llm(request["question"], context)
                if reclassified:
                    action = reclassified
                    action_source = "llm_classified"
            if action == "UNA":
                return {
                    "answer": _ACTION_PROMPTS["UNA"],
                    "action": action,
                    "reply_mode": "programmatic",
                    "action_source": action_source,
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
            question_type=question_type,
        )
        if result is None:
            return None
        answer, info = result
        # Do not copy golden paths/SQL into graph history or agent-visible messages.
        return {
            "answer": answer,
            "action": action,
            "reply_mode": info["reply_mode"],
            "action_source": action_source,
        }
