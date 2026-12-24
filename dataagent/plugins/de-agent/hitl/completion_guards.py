"""Completion guards migrated from planner post-hooks to after_model HITL."""

import hashlib
import json
import re
from pathlib import Path

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from utils.feedback import record_feedback
from utils.sql_artifacts import classify_sql_artifact

from dataagent import (
    HITLHandler,
    InteractionRequest,
    ResumeDecision,
    TriggerDecision,
    read_plugin_state,
    update_plugin_state,
)

_AWAITING = re.compile(
    r"(请问|请确认|请您|您确认|您倾向|您选择|您决定|是否同意|是否确认|是否需要|"
    r"确认一下|帮我确认|您能|告诉我|您指定|吗\s*[？?]|呢\s*[？?])"
)


def _users(messages):
    # Feedback and delivery reminders are synthetic, not new user turns.
    return [
        m
        for m in messages
        if isinstance(m, HumanMessage)
        and not str(m.id or "").startswith(("hitl_feedback_", "delivery_"))
    ]


def _scope(messages):
    users = _users(messages)
    if not users:
        return "no-user"
    last = users[-1]
    # Summarization can remove older users without starting a new turn.
    return hashlib.sha256(f"{last.id}:{last.content}".encode()).hexdigest()


def _awaiting_question(message):
    # Choices can follow the question, while SQL comments and quoted history
    # must not turn a declarative delivery into a fresh clarification.
    text = re.sub(r"```[\s\S]*?```|~~~[\s\S]*?~~~", "", message.text)
    for line in text.splitlines():
        line = line.strip()
        if line.startswith(">"):
            continue
        if _AWAITING.search(line) and (
            line.endswith(("？", "?", "吗", "呢"))
            or any(word in line for word in ("请问", "请确认", "请您"))
        ):
            return True
    return False


def _sql_artifact(path, root: Path) -> str | None:
    if not isinstance(path, str):
        return None
    candidate = Path(path.replace("\\", "/"))
    if classify_sql_artifact(candidate) is None:
        return None
    # NL2SQL reports absolute paths, file tools run relative to session outputs.
    try:
        artifact = (root / candidate).resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    return str(artifact) if root in artifact.parents else None


def _result_payload(message):
    try:
        result = json.loads(message.text)
    except (ValueError, TypeError):
        return {}
    return result if isinstance(result, dict) else {}


def _succeeded(message, result):
    return (
        message.status != "error"
        and not result.get("error")
        and result.get("file_written") is not False
        and result.get("ok") is not False
        and str(result.get("status", "")).upper() not in {"ERROR", "FAILED", "BLOCKED"}
        and not message.text.lstrip().lower().startswith("error:")
    )


def _sql_delivery(messages, outputs):
    """Find SQL artifacts produced during the current user turn."""
    users = _users(messages)
    if not users:
        return []
    root = Path(outputs).resolve()
    calls, paths = {}, set()
    for message in messages[messages.index(users[-1]) + 1 :]:
        if isinstance(message, AIMessage):
            calls.update((call["id"], call) for call in message.tool_calls)
            continue
        if not isinstance(message, ToolMessage):
            continue
        call = calls.get(message.tool_call_id)
        if not call:
            continue
        args = call["args"]
        result = _result_payload(message)
        produced = _succeeded(message, result)
        if call["name"] in {"write_file", "edit_file"}:
            candidates = [args.get("file_path")]
        elif call["name"] == "task" and args.get("subagent_type") == "nl2sql":
            candidates = [result.get("artifact_path")]
        elif call["name"] == "de-agent__check_and_repair_sql":
            # Only a passing checker publishes repairs. Failed checks preserve prior writes.
            candidates = result.get("changed_files")
            if not produced or result.get("status") != "PASS" or not isinstance(candidates, list):
                continue
        else:
            continue
        for path in candidates:
            artifact = _sql_artifact(path, root)
            if artifact is None:
                continue
            if produced:
                paths.add(artifact)
            else:
                paths.discard(artifact)
    return sorted(paths)


class _CompletionGuard(HITLHandler):
    def _prepare(self, context):
        messages = context.state.get("messages", [])
        last = messages[-1] if messages else None
        if context.event != "after_model" or not isinstance(last, AIMessage):
            return None
        if last.tool_calls or last.invalid_tool_calls:
            return None
        scope = _scope(messages)
        saved = (
            read_plugin_state(context.state, "de-agent")
            .get("completion_guards", {})
            .get(context.policy_id, {})
        )
        count = saved.get("count", 0) if saved.get("scope") == scope else 0
        return last, scope, count

    def resume_handler(self, context, *, params):
        record_feedback(context.runtime.context, context.answer)
        payload = context.decision.payload
        reply = {
            "scope": payload["scope"],
            "count": payload["count"] + 1,
            "answer": context.answer,
            "question": (
                context.interaction.question
                if context.interaction is not None
                else payload.get("question", "")
            ),
            "options": context.interaction.options if context.interaction else [],
            "query": str(_users(context.state["messages"])[-1].content)
            if _users(context.state["messages"])
            else "",
            "reply_id": f"{context.policy_id}:{payload['scope']}:{payload['count'] + 1}",
        }
        return ResumeDecision(
            action="replan",
            message=f"用户反馈：{context.answer}\n请据此调整或完成交付，不要重复询问已回答的问题。",
            state_update=update_plugin_state(
                "de-agent", {"completion_guards": {context.policy_id: reply}}
            ),
        )


class TextQuestionGuard(_CompletionGuard):
    def trigger_policy(self, context, *, params):
        prepared = self._prepare(context)
        if prepared is None:
            return TriggerDecision(triggered=False)
        last, scope, count = prepared
        limit = params.get("text_question_max_fires", 2)
        if type(limit) is not int or limit < 0:
            raise ValueError("text_question_max_fires must be a nonnegative integer")
        if count >= limit:
            return TriggerDecision(triggered=False)
        return TriggerDecision(
            triggered=_awaiting_question(last),
            reason="普通回复正在等待用户答复，转入正式交互",
            payload={"scope": scope, "count": count, "question": last.text.strip()[:2000]},
        )

    def interaction_builder(self, context, *, params):
        return InteractionRequest(question=context.decision.payload["question"])


class HumanFeedbackGuard(_CompletionGuard):
    def trigger_policy(self, context, *, params):
        prepared = self._prepare(context)
        if prepared is None:
            return TriggerDecision(triggered=False)
        last, scope, count = prepared
        if count or _awaiting_question(last):
            return TriggerDecision(triggered=False)
        session = getattr(context.runtime.context, "session", None)
        artifacts = _sql_delivery(
            context.state.get("messages", []), session.outputs if session else ""
        )
        return TriggerDecision(
            triggered=bool(artifacts),
            reason="本轮已产出 SQL 交付文件，需要最终确认",
            payload={"scope": scope, "count": count, "artifacts": artifacts},
        )

    def interaction_builder(self, context, *, params):
        conditions = params.get("conditions")
        if isinstance(conditions, list):
            conditions = "\n".join(
                f"• {str(item).strip()}" for item in conditions if str(item).strip()
            )
        if conditions is not None and not isinstance(conditions, str):
            raise ValueError("Final feedback conditions must be a string or list")
        question = (
            "本轮 SQL 已生成，请确认交付结果是否满足需求。"
            "选择“确认交付”即可结束；如需调整，请在输入框说明需要修改的部分。"
        )
        if conditions and conditions.strip():
            question += "\n" + conditions.strip()
        return InteractionRequest(question=question, options=["确认交付"])

    def resume_handler(self, context, *, params):
        decision = super().resume_handler(context, params=params)
        answer = context.answer.strip().strip("。.!！")
        if answer in {
            "确认",
            "确认交付",
            "确认完成",
            "符合需求",
            "结果符合需求",
            "可以结束",
            "同意",
        }:
            return decision.model_copy(update={"action": "continue"})
        return decision
