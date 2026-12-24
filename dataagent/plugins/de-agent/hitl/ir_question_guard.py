"""Legacy IR-question guard as a subclassable HITL policy.

IR extraction owns field confirmation. This handler only records explicit replies
and bounded asking state; it never rewrites model messages or confirms guessed IR.
"""

import hashlib
import json

from langchain_core.messages import AIMessage
from utils.data_task_ir import core
from utils.data_task_ir.render import collect_ir_hitl_questions, format_ir_hitl_pending_action
from utils.data_task_ir.runtime import ir_hitl_enabled, ir_state
from utils.feedback import record_feedback

from dataagent import (
    HITLHandler,
    InteractionRequest,
    ResumeDecision,
    TriggerDecision,
    read_plugin_state,
    update_plugin_state,
)


def pending_questions(fields, blocking_fields):
    return collect_ir_hitl_questions(fields, blocking_fields=blocking_fields, max_items=0)


def asking_state(state, task_id):
    current = read_plugin_state(state, "de-agent").get("ir_clarification", {})
    return (
        current
        if current.get("task_id") == task_id
        else {
            "task_id": task_id,
            "turns": 0,
            "fingerprints": {},
            "fields": {},
            "answers": [],
        }
    )


def limits(params):
    result = {
        "budget": params.get("budget", 8),
        "fingerprint": params.get("hitl_max_same_fingerprint_asks", 2),
        "field": params.get("hitl_max_same_field_asks", 2),
        "fires": params.get("hitl_question_guard_max_fires", 2),
    }
    if any(type(value) is not int or value < 0 for value in result.values()):
        raise ValueError("IR HITL limits must be nonnegative integers")
    return result


class IRQuestionGuard(HITLHandler):
    async def trigger_policy(self, context, *, params):
        host = context.runtime.context
        if not ir_hitl_enabled(host):
            return TriggerDecision(triggered=False)
        call = context.tool_call

        def consumer(call):
            return (
                call["name"] == "task" and call["args"].get("subagent_type") == "nl2sql"
            ) or call["name"] in params.get("consumerTools", ["de-agent__check_and_repair_sql"])

        if context.event == "before_tool":
            if not (call and consumer(call)):
                return TriggerDecision(triggered=False)
        elif context.event == "after_model":
            last = context.state["messages"][-1]
            if not isinstance(last, AIMessage) or (
                last.tool_calls and not any(consumer(c) for c in last.tool_calls)
            ):
                return TriggerDecision(triggered=False)
        else:
            return TriggerDecision(triggered=False)

        await core.ensure_ir_ready(host, context.state)
        cache = ir_state(host)
        session = cache.get("session") or {}
        snapshot = session.get("snapshot") or {}
        if (
            cache.get("ir_turn_suppressed")
            or cache.get("ir_fallback")
            or not snapshot.get("task_id")
        ):
            return TriggerDecision(triggered=False)
        queue = pending_questions(
            cache.get("ir_field_values", []),
            params.get(
                "hitl_blocking_fields",
                ["identity", "sources", "time_context", "output_features"],
            ),
        )
        counters = asking_state(context.state, snapshot["task_id"])
        cap = limits(params)
        # A refreshed field still unresolved after an explicit reply is not asked
        # again. Preserve the legacy confirmed-only escape hatch.
        original = queue
        queue = [q for q in queue if not counters["fields"].get(q["field_id"])][:1]
        fingerprint = hashlib.sha256(
            json.dumps(queue, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
        exhausted = (
            counters["turns"] >= min(cap["budget"], cap["fires"])
            or counters["fingerprints"].get(fingerprint, 0) >= cap["fingerprint"]
            or any(counters["fields"].get(q["field_id"], 0) >= cap["field"] for q in queue)
        )
        cache["ir_hitl_best_effort"] = bool(original and (exhausted or not queue))
        cache["ir_hitl_pending"] = bool(queue and not exhausted)
        if not queue or exhausted:
            return TriggerDecision(triggered=False)
        return TriggerDecision(
            reason="DataTaskIR 关键口径尚未确认",
            payload={
                "queue": queue,
                "fingerprint": fingerprint,
                "task_id": snapshot["task_id"],
                "query": session["query"],
                "query_index": len(snapshot.get("queries", [])),
            },
        )

    def interaction_builder(self, context, *, params):
        return InteractionRequest(
            question=format_ir_hitl_pending_action(context.decision.payload["queue"])
        )

    def resume_handler(self, context, *, params):
        record_feedback(context.runtime.context, context.answer)
        payload = context.decision.payload
        current = asking_state(context.state, payload["task_id"])
        current["query"] = payload["query"]
        current["turns"] += 1
        fingerprint = payload["fingerprint"]
        current["fingerprints"][fingerprint] = current["fingerprints"].get(fingerprint, 0) + 1
        for item in payload["queue"]:
            name = item["field_id"]
            current["fields"][name] = current["fields"].get(name, 0) + 1
        current["answers"].append(
            {
                "id": f"{payload['task_id']}:{fingerprint}:{current['turns']}",
                "content": context.answer,
                "question": (
                    context.interaction.question
                    if context.interaction
                    else format_ir_hitl_pending_action(payload["queue"])
                ),
                "options": context.interaction.options if context.interaction else [],
                "query_index": payload["query_index"],
            }
        )
        return ResumeDecision(
            action="replan",
            state_update=update_plugin_state("de-agent", {"ir_clarification": current}),
            message=f"用户澄清：{context.answer}\n请重新提取并检查 IR，再决定后续操作。"
            "若仍有未决项，基于已确认口径生成 SQL，并在交付说明中列出缺口。",
        )
