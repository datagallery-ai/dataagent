"""Human/auto parity, all entrypoints, budgets and checkpoint replay."""

import pytest
from conftest import ScriptedModel, call
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from test_hitl import build

from dataagent.core.graph import create_deep_agent
from dataagent.extensions.hitl import HITLHandler, HITLMiddleware, HITLPolicy, HITLPolicySpec
from dataagent.extensions.hitl_answers import CONVERGENCE, FALLBACK, normalize_question


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("", ""),
        (None, ""),
        ("源表 选择，对吗？", "源表选择对吗"),
        ("User ID?", "userid"),
        ("（确认）：数据源；", "确认数据源"),
    ],
)
def test_normalize_question_preserves_legacy_behavior(question, expected):
    assert normalize_question(question) == expected


class Service:
    def __init__(self, answer="同意"):
        self.calls = []
        self.response = answer

    async def answer(self, request, context):
        self.calls.append(request)
        if isinstance(self.response, Exception):
            raise self.response
        return {"answer": self.response}


def auto(service, policies=(), budget=4):
    return HITLMiddleware(
        list(policies),
        model_feedback=True,
        answer_mode="auto",
        answer_service=service,
        answer_budget=budget,
    )


def policy(handler=None, stage="before_tool", id="gate"):
    return HITLPolicy(
        HITLPolicySpec(id=id, at=stage, matcher="consume" if stage == "before_tool" else None),
        handler or HITLHandler(),
    )


async def test_policy_handler_gets_plain_answer_without_source():
    seen = []

    class Handler(HITLHandler):
        def resume_handler(self, context, *, params):
            assert not hasattr(context, "answer_source")
            seen.append(context.answer)
            return replace_result(context)

    def replace_result(context):
        return HITLHandler.resume_handler(Handler(), context, params={}).model_copy(
            update={"action": "continue"}
        )

    service = Service()
    mw = auto(service, [policy(Handler())])
    executed = []
    graph = build(mw, InMemorySaver(), executed)
    config = {"configurable": {"thread_id": "auto"}}
    result = await graph.ainvoke({"messages": [("user", "query")]}, config)
    assert "__interrupt__" not in result and executed == [{}] and seen == ["同意"]
    state = (await graph.aget_state(config)).values
    assert next(iter(state["hitl_history"].values()))["source"] == "auto"
    assert len(service.calls) == 1


@pytest.mark.parametrize("response", [None, "", RuntimeError("offline")])
async def test_model_request_failure_never_interrupts(response):
    service = Service(response)
    mw = auto(service)
    model = ScriptedModel(
        responses=[
            call("request_human_feedback", {"question": "问题", "reason": "需要口径"}, "feedback"),
            AIMessage(content="done"),
        ]
    )
    graph = create_deep_agent(model=model, middleware=[mw], checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "model"}}
    result = await graph.ainvoke({"messages": [HumanMessage(content="query")]}, config)
    assert "__interrupt__" not in result
    assert result["messages"][-2].content == FALLBACK
    assert (await graph.aget_state(config)).values["hitl_answers"]["feedback"]["source"] == "auto"


async def test_model_request_dedup_then_budget_fallback():
    service = Service("答复")
    model = ScriptedModel(
        responses=[
            *[call("request_human_feedback", {"question": "同一个问题"}, str(i)) for i in range(3)],
            AIMessage(content="done"),
        ]
    )
    graph = create_deep_agent(
        model=model, middleware=[auto(service, budget=2)], checkpointer=InMemorySaver()
    )
    config = {"configurable": {"thread_id": "budget"}}
    result = await graph.ainvoke({"messages": [("user", "query")]}, config)
    assert len(service.calls) == 1
    assert result["messages"][-2].content == CONVERGENCE
    history = (await graph.aget_state(config)).values["hitl_answers"]
    assert history["1"]["action"] == "DEDUP_HIT"
    assert history["2"]["action"] == "BUDGET_EXHAUSTED"


async def test_handler_retry_reuses_durable_answer(tmp_path):
    calls = []

    class Handler(HITLHandler):
        def resume_handler(self, context, *, params):
            calls.append(context.answer)
            if len(calls) == 1:
                raise RuntimeError("crash after resolver")
            return (
                super()
                .resume_handler(context, params=params)
                .model_copy(update={"action": "continue"})
            )

    service = Service()
    config = {"configurable": {"thread_id": "restart"}}
    db = str(tmp_path / "checkpoint.sqlite")
    async with AsyncSqliteSaver.from_conn_string(db) as saver:
        graph = build(auto(service, [policy(Handler())]), saver, [])
        with pytest.raises(RuntimeError, match="crash"):
            await graph.ainvoke({"messages": [("user", "query")]}, config)
    async with AsyncSqliteSaver.from_conn_string(db) as saver:
        graph = build(auto(service, [policy(Handler())]), saver, [])
        result = await graph.ainvoke(None, config)
    assert "__interrupt__" not in result and len(service.calls) == 1
    assert len(calls) >= 2 and set(calls) == {"同意"}


async def test_independent_evaluation_sessions_do_not_share_answer_cache():
    service = Service()
    middleware = auto(service, budget=1)
    for thread in ("evaluation-one", "evaluation-two"):
        graph = create_deep_agent(
            model=ScriptedModel(
                responses=[
                    call("request_human_feedback", {"question": "确认口径？"}, "feedback"),
                    AIMessage(content="done"),
                ]
            ),
            middleware=[middleware],
            checkpointer=InMemorySaver(),
        )
        result = await graph.ainvoke(
            {"messages": [("user", "query")]}, {"configurable": {"thread_id": thread}}
        )
        assert result["messages"][-2].content == "同意"
    assert len(service.calls) == 2


def test_configuration_fails_before_run():
    with pytest.raises(ValueError):
        HITLMiddleware([], answer_mode="auto")
    with pytest.raises(ValueError):
        HITLMiddleware([], answer_mode="auto_then_human")
    with pytest.raises(ValueError):
        auto(Service(), budget=-1)


@pytest.mark.parametrize(
    "stage",
    ["before_agent", "after_agent", "before_model", "after_model", "before_tool", "after_tool"],
)
async def test_all_policy_stages_use_auto_service(stage):
    class Once(HITLHandler):
        def trigger_policy(self, context, *, params):
            from dataagent.extensions.hitl import TriggerDecision

            return TriggerDecision(
                triggered=not any(
                    item["policy_id"] == context.policy_id
                    for item in context.state.get("hitl_history", {}).values()
                )
            )

        def resume_handler(self, context, *, params):
            return (
                super()
                .resume_handler(context, params=params)
                .model_copy(update={"action": "continue"})
            )

    service = Service()
    graph = build(auto(service, [policy(Once(), stage=stage)]), InMemorySaver(), [])
    result = await graph.ainvoke(
        {"messages": [("user", "query")]}, {"configurable": {"thread_id": stage}}
    )
    assert "__interrupt__" not in result and len(service.calls) == 1


async def test_parallel_tools_share_one_remaining_budget_round():
    class Handler(HITLHandler):
        def resume_handler(self, context, *, params):
            return (
                super()
                .resume_handler(context, params=params)
                .model_copy(update={"action": "continue"})
            )

    service = Service()
    message = AIMessage(
        content="",
        tool_calls=[
            call("consume", {}, "one").tool_calls[0],
            call("consume", {}, "two").tool_calls[0],
        ],
    )
    graph = build(
        auto(service, [policy(Handler())], budget=1),
        InMemorySaver(),
        [],
        responses=[message, AIMessage(content="done")],
    )
    result = await graph.ainvoke(
        {"messages": [("user", "query")]}, {"configurable": {"thread_id": "parallel"}}
    )
    assert "__interrupt__" not in result and len(service.calls) == 1
    history = (await graph.aget_state({"configurable": {"thread_id": "parallel"}})).values[
        "hitl_answers"
    ]
    assert any(item.get("action") == "BUDGET_EXHAUSTED" for item in history.values())


async def test_options_are_part_of_automatic_question():
    service = Service()
    graph = create_deep_agent(
        model=ScriptedModel(
            responses=[
                call(
                    "request_human_feedback",
                    {"question": "用户标识选哪个？", "options": ["user_id", "device_id"]},
                    "choice",
                ),
                AIMessage(content="done"),
            ]
        ),
        middleware=[auto(service)],
        checkpointer=InMemorySaver(),
    )
    await graph.ainvoke(
        {"messages": [("user", "query")]}, {"configurable": {"thread_id": "options"}}
    )
    assert "user_id" in service.calls[0]["question"] and "device_id" in service.calls[0]["question"]
