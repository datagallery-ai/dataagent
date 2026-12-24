"""Typed Auto Resolver API and shared human/automatic answer handling."""

import re
from copy import deepcopy
from typing import Final, Literal, NotRequired, Protocol, TypedDict, TypeVar

from langchain_core.messages import AnyMessage, HumanMessage
from langgraph.types import interrupt
from pydantic import JsonValue

from dataagent.config.declarations import HITLStage

FALLBACK = "请基于已有元数据和题意自主判断并继续，无需再就此事询问。"
_Context = TypeVar("_Context", contravariant=True)


class _Question(TypedDict):
    type: Literal["human_feedback"]
    interaction_id: str
    message: str
    options: list[str]
    reason: str


class PolicyRef(TypedDict):
    at: HITLStage
    policy_id: str
    policy_version: str


class PolicyQuestion(_Question, PolicyRef):
    tool_call_id: str | None


class ModelQuestion(_Question):
    at: Literal["model_request"]
    tool_call_id: str


class HITLAutoResolveRecord(TypedDict, total=False):
    action: str
    reply_mode: str
    reason: str


_RESOLVER_FIELDS: Final = ("action", "reply_mode", "reason")


class AnswerResult(HITLAutoResolveRecord):
    answer: str


class HITLResumeRecord(TypedDict):
    action: Literal["continue", "replan", "reject"]
    message: NotRequired[str]


class HITLPolicyRecord(TypedDict):
    id: str
    version: str
    params: dict[str, JsonValue]
    payload: dict[str, JsonValue]
    tool_call: NotRequired[dict[str, JsonValue]]
    resume: HITLResumeRecord


class HITLRecord(TypedDict):
    """One completed interaction, keyed by interaction ID in the thread history."""

    at: HITLStage | Literal["model_request"]
    query: str
    question: str
    options: list[str]
    reason: str
    question_norm: str
    answer: str
    source: Literal["external", "auto"]
    tool_call_id: NotRequired[str]
    policy: NotRequired[HITLPolicyRecord]
    auto_resolve: NotRequired[HITLAutoResolveRecord]


class AnswerRequest(TypedDict):
    interrupt: PolicyQuestion | ModelQuestion
    question: str
    question_norm: str
    query: str
    messages: list[AnyMessage]
    history: dict[str, HITLRecord]


class AnswerService(Protocol[_Context]):
    async def answer(self, request: AnswerRequest, context: _Context) -> AnswerResult | None:
        """Return a nonblank answer, or None to use the framework fallback."""
        ...


def format_hitl_question(item: HITLRecord | PolicyQuestion | ModelQuestion) -> str:
    """Render the same prompt from a pending question or a completed interaction."""
    question = item["message"] if "message" in item else item["question"]
    parts = [part for part in (item.get("reason"), question) if part]
    if options := item.get("options"):
        parts.append("候选选项：" + "、".join(options))
    return "\n".join(parts)


def normalize_question(question: str) -> str:
    """规范化问题文本用于去重比对（去空白/标点/大小写）。"""
    if not question:
        return ""
    # 去除标点和空白，只保留字母数字中文
    return re.sub(r"[\s　，。？！,.?!:：;；()（）\"'“”‘’《》<>\-]+", "", question).lower()


def task_query(state):
    """提取当前任务问题：优先 user_query，否则取最近一条真实用户消息。"""
    if state.get("user_query"):
        return str(state["user_query"])
    # HITL 反馈和交付反馈也使用 HumanMessage，不能将其误当成新的任务问题。
    users = [
        m
        for m in state.get("messages", [])
        if isinstance(m, HumanMessage)
        and not str(m.id or "").startswith(("hitl_feedback_", "delivery_"))
    ]
    return users[-1].text if users else ""


async def collect_answer(
    request: AnswerRequest,
    *,
    mode: Literal["human", "auto"],
    service: AnswerService[_Context] | None,
    context: _Context,
    policy_plan: list[PolicyRef] | None = None,
) -> AnswerResult:
    if mode == "human":
        question = dict(request["interrupt"])
        if policy_plan:
            # Only the checkpoint needs these references, not the resolver or history.
            question["policy_plan"] = policy_plan
        validation_error = None
        while True:
            answer = interrupt({**question, "validation_error": validation_error})
            if isinstance(answer, str) and answer.strip():
                return {"answer": answer}
            validation_error = "请输入非空文本回答。"

    if service is None:
        raise ValueError("auto HITL requires an answer service")
    try:
        result = await service.answer(deepcopy(request), context)
    except Exception as exc:
        return {"answer": FALLBACK, "reply_mode": "fallback", "reason": type(exc).__name__}

    # Only checkpoint supported string fields, never arbitrary resolver data.
    if isinstance(result, dict):
        answer = result.get("answer")
        if isinstance(answer, str) and answer.strip():
            clean: AnswerResult = {"answer": answer}
            for key in _RESOLVER_FIELDS:
                if isinstance(value := result.get(key), str):
                    clean[key] = value
            return clean
    reason = result.get("reason") if isinstance(result, dict) else None
    return {
        "answer": FALLBACK,
        "reply_mode": "fallback",
        "reason": reason if isinstance(reason, str) else "reply_generation_failed",
    }


def build_record(
    request: AnswerRequest, result: AnswerResult, mode: Literal["human", "auto"]
) -> HITLRecord:
    question = request["interrupt"]
    record: HITLRecord = {
        "at": question["at"],
        "query": request["query"],
        "question": question["message"],
        "options": list(question["options"]),
        "reason": question["reason"],
        "question_norm": request["question_norm"],
        "answer": result["answer"],
        "source": "external" if mode == "human" else "auto",
    }
    if question["tool_call_id"] is not None:
        record["tool_call_id"] = question["tool_call_id"]
    if mode == "auto":
        metadata: HITLAutoResolveRecord = {
            key: result[key] for key in _RESOLVER_FIELDS if key in result
        }
        if metadata:
            record["auto_resolve"] = metadata
    return record
