"""策略交互与模型主动提问共用的答案收集逻辑。

本模块负责 human/auto 分流、自动回答预算和问题去重；持久化与恢复路由
由 HITLMiddleware 处理。Handler 只接收答案，不需要感知答案来源。
"""

import re
from copy import deepcopy
from typing import Protocol

from langchain_core.messages import HumanMessage
from langgraph.types import interrupt

FALLBACK = "请基于已有元数据和题意自主判断并继续，无需再就此事询问。"
CONVERGENCE = "已达交互预算上限，请基于已有信息完成最终 SQL，不再询问。"


class AnswerService(Protocol):
    """自动回答服务协议；具体业务规则由插件实现。"""

    async def answer(self, request: dict, context) -> dict | None:
        """返回含非空 answer 的字典；无法回答时返回 None，由框架兜底。"""
        ...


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


def automatic_answer(request, history, budget, service):
    """尝试用预算收敛或历史答案直接回答；返回 None 才需要调用服务。

    每个评测任务独立运行，直接使用当前运行的回答历史。沿用旧版顺序：
    先检查预算，再检查重复问题；预算按历史交互条数计算，不是模型调用次数。
    """
    history = list(history.values())
    reserved = callable(getattr(service, "reserved_review", None)) and service.reserved_review(
        request
    )
    if len(history) >= budget and not reserved:
        return {"answer": CONVERGENCE, "action": "BUDGET_EXHAUSTED", "reply_mode": "fallback"}
    # 服务可声明最终复核豁免；预算耗尽后最多保留一次这类交互，避免无限提问。
    if len(history) >= budget and reserved and any(item.get("reserved") for item in history):
        return {"answer": CONVERGENCE, "action": "BUDGET_EXHAUSTED", "reply_mode": "fallback"}
    for item in history:
        if item.get("question_norm") == request["question_norm"]:
            return {"answer": item["answer"], "action": "DEDUP_HIT", "reply_mode": "reused"}
    return None


async def collect_answer(request, *, mode, budget, service, history, context):
    """统一取得人工或自动答案，返回带来源信息的记录供中间件保存。

    human 通过 interrupt 暂停并等待非空文本；auto 先检查预算和历史答案，
    再调用服务，失败则返回兜底答案，不切换人工。Handler 最终只接收 answer。
    """
    if mode == "human":
        validation_error = None
        while True:
            answer = interrupt({**request["interrupt"], "validation_error": validation_error})
            if isinstance(answer, str) and answer.strip():
                return {"answer": answer, "source": "external"}
            # 无效输入再次暂停，将校验提示一并返回给交互端。
            validation_error = "请输入非空文本回答。"
    if service is None:
        raise ValueError("auto HITL has no configured answer service")
    result = automatic_answer(request, history, budget, service)
    if result is None:
        try:
            # 隔离请求数据，避免插件服务修改调用方持有的请求。
            result = await service.answer(deepcopy(request), context)
        except Exception as exc:
            # 只兜底普通服务异常；图中断和任务取消继承 BaseException，应继续向外传播。
            result = {"answer": FALLBACK, "reply_mode": "fallback", "reason": type(exc).__name__}
    # 同时校验服务及历史复用结果，确保交给 handler 的答案是非空文本。
    if (
        not isinstance(result, dict)
        or not isinstance(result.get("answer"), str)
        or not result["answer"].strip()
    ):
        result = {
            "answer": FALLBACK,
            "reply_mode": "fallback",
            "reason": result.get("reason", "reply_generation_failed")
            if isinstance(result, dict)
            else "reply_generation_failed",
        }
    # 来源等元数据仅用于框架记录，不作为 handler 的独立输入。
    return {
        **result,
        "source": "auto",
        "question_norm": request["question_norm"],
        "reserved": bool(
            callable(getattr(service, "reserved_review", None)) and service.reserved_review(request)
        ),
    }
