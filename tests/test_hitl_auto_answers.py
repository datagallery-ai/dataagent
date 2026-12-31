"""Human/auto parity, all entrypoints, budgets and checkpoint replay."""

import pytest
from conftest import ScriptedModel, call
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.types import interrupt
from test_hitl import build, resume

from dataagent import format_hitl_question
from dataagent.core.graph import create_deep_agent
from dataagent.extensions.hitl import HITLHandler, HITLMiddleware, HITLPolicy, HITLPolicySpec
from dataagent.extensions.hitl_answers import FALLBACK, normalize_question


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


def auto(service, policies=()):
    return HITLMiddleware(
        list(policies),
        model_feedback=True,
        answer_mode="auto",
        answer_service=service,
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
    record = (await graph.aget_state(config)).values["hitl_history"]["feedback"]
    assert record["source"] == "auto" and record["reason"] == "需要口径"
    assert record["auto_resolve"]["reply_mode"] == "fallback"
    assert record["auto_resolve"]["reason"] == (
        "RuntimeError" if isinstance(response, Exception) else "reply_generation_failed"
    )


async def test_resolver_receives_typed_requests_and_owns_dedup_and_budget():
    service = Service("答复")
    model = ScriptedModel(
        responses=[
            *[call("request_human_feedback", {"question": "同一个问题"}, str(i)) for i in range(3)],
            AIMessage(content="done"),
        ]
    )
    graph = create_deep_agent(model=model, middleware=[auto(service)], checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "budget"}}
    await graph.ainvoke({"messages": [("user", "query")]}, config)
    assert len(service.calls) == 3
    for count, request in enumerate(service.calls):
        assert set(request) == {
            "interrupt",
            "question",
            "question_norm",
            "query",
            "metadata",
            "history",
            "messages",
        }
        assert request["interrupt"]["at"] == "model_request"
        assert "policy_id" not in request["interrupt"]
        assert len(request["history"]) == count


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
        middleware = auto(service, [policy(Handler())])
        graph = build(middleware, saver, [])
        with pytest.raises(RuntimeError, match="crash"):
            await graph.ainvoke({"messages": [("user", "query")]}, config)
        batch = middleware._answer_batches["restart"]
        assert not batch["lock"].locked()
        assert not batch["records"]
        assert not (await graph.aget_state(config)).values.get("hitl_history")
    async with AsyncSqliteSaver.from_conn_string(db) as saver:
        # The original tool call is already checkpointed. The next model
        # response should finish the turn, not request a second invocation.
        executed = []
        graph = build(
            auto(service, [policy(Handler())]),
            saver,
            executed,
            responses=[AIMessage(content="done")],
        )
        result = await graph.ainvoke(None, config)
    assert "__interrupt__" not in result and len(service.calls) == 1
    assert len(executed) == 1
    assert len(calls) >= 2 and set(calls) == {"同意"}


async def test_reused_call_id_in_a_new_model_response_asks_resolver_again():
    service = Service()
    graph = build(
        auto(service, [policy()]),
        InMemorySaver(),
        [],
        responses=[
            call("consume", {}, "same"),
            call("consume", {}, "same"),
            AIMessage(content="done"),
        ],
    )
    config = {"configurable": {"thread_id": "reuse"}}
    await graph.ainvoke({"messages": [("user", "query")]}, config)
    first, second = service.calls
    assert first["interrupt"]["interaction_id"] != second["interrupt"]["interaction_id"]
    assert len(second["history"]) == 1


async def test_independent_evaluation_sessions_do_not_share_answer_cache():
    service = Service()
    middleware = auto(service)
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
                    item.get("policy", {}).get("id") == context.policy_id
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

    sibling_history = {}

    class Budgeted(Service):
        async def answer(self, request, context):
            if request["history"]:
                sibling_history.update(request["history"])
                return {"answer": "预算耗尽", "action": "BUDGET_EXHAUSTED"}
            return await super().answer(request, context)

    service = Budgeted()
    message = AIMessage(
        content="",
        tool_calls=[
            call("consume", {}, "one").tool_calls[0],
            call("consume", {}, "two").tool_calls[0],
        ],
    )
    middleware = auto(service, [policy(Handler())])
    graph = build(
        middleware,
        InMemorySaver(),
        [],
        responses=[message, AIMessage(content="done")],
    )
    result = await graph.ainvoke(
        {"messages": [("user", "query")]}, {"configurable": {"thread_id": "parallel"}}
    )
    assert "__interrupt__" not in result and len(service.calls) == 1
    history = (await graph.aget_state({"configurable": {"thread_id": "parallel"}})).values[
        "hitl_history"
    ]
    assert len(history) == 2
    (first_id,) = sibling_history
    batch = middleware._answer_batches["parallel"]
    assert not batch["lock"].locked()
    assert next(iter(batch["records"])) == first_id
    assert batch["records"] == history
    assert sibling_history[first_id] == history[first_id]
    assert all(item["policy"]["resume"]["action"] == "continue" for item in history.values())
    assert any(
        item.get("auto_resolve", {}).get("action") == "BUDGET_EXHAUSTED"
        for item in history.values()
    )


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


async def test_mixed_history_matches_checkpoint_and_preserves_both_decisions():
    class Resolver(Service):
        async def answer(self, request, context):
            self.calls.append(request)
            return {"answer": "同意", "action": "DEDUP_HIT", "reason": "历史命中"}

    service = Resolver()
    graph = build(
        auto(service, [policy()]),
        InMemorySaver(),
        [],
        responses=[
            call("request_human_feedback", {"question": "口径？", "options": ["A", "B"]}, "ask"),
            call("consume", {}, "run"),
            call("request_human_feedback", {"question": "确认？"}, "confirm"),
            AIMessage(content="done"),
        ],
    )
    config = {"configurable": {"thread_id": "mixed-history"}}
    await graph.ainvoke({"messages": [("user", "query")]}, config)
    saved = (await graph.aget_state(config)).values["hitl_history"]
    history = service.calls[-1]["history"]
    assert history == {key: saved[key] for key in ("ask", "run:main/gate")}
    assert history["ask"]["question"] == "口径？"
    assert history["ask"]["options"] == ["A", "B"]
    assert format_hitl_question(history["ask"]) == service.calls[0]["question"]
    assert history["ask"]["question_norm"] == normalize_question(service.calls[0]["question"])
    gate = history["run:main/gate"]
    assert gate["policy"]["resume"]["action"] == "replan"
    assert gate["policy"]["resume"]["message"]
    assert gate["policy"]["tool_call"]["id"] == gate["tool_call_id"] == "run"
    assert gate["auto_resolve"] == {"action": "DEDUP_HIT", "reason": "历史命中"}
    assert gate["reason"] == ""


async def test_resolver_keeps_checkpoint_order_and_appends_cached_answers():
    service = Service("缓存答复")
    middleware = auto(service)
    graph = build(
        middleware,
        InMemorySaver(),
        [],
        responses=[
            call("request_human_feedback", {"question": "源表？"}, "first"),
            AIMessage(content="done"),
            call("request_human_feedback", {"question": "口径？"}, "second"),
            AIMessage(content="done"),
        ],
    )
    config = {"configurable": {"thread_id": "history-order"}}
    await graph.ainvoke({"messages": [("user", "query")]}, config)
    saved = (await graph.aget_state(config)).values["hitl_history"]["first"]
    await graph.aupdate_state(
        config,
        {
            "hitl_history": {
                "first": {**saved, "answer": "已修正"},
                "external": {**saved, "tool_call_id": "external", "source": "external"},
            }
        },
    )
    # A sibling completed its answer before the graph committed the batch.
    cached = middleware._answer_batches["history-order"]["records"]
    cached["sibling"] = {**saved, "tool_call_id": "sibling", "answer": "并行答复"}
    await graph.ainvoke({"messages": [("user", "follow-up")]}, config)
    history = service.calls[-1]["history"]
    assert list(history) == ["first", "external", "sibling"]
    assert history["first"]["answer"] == "已修正"


async def test_interrupted_auto_resume_releases_lock_and_only_publishes_on_success():
    class Handler(HITLHandler):
        def resume_handler(self, context, *, params):
            assert interrupt("confirm") == "yes"
            return (
                super()
                .resume_handler(context, params=params)
                .model_copy(update={"action": "continue"})
            )

    service = Service()
    middleware = auto(service, [policy(Handler())])
    executed = []
    graph = build(middleware, InMemorySaver(), executed)
    config = {"configurable": {"thread_id": "paused"}}
    result = await graph.ainvoke({"messages": [("user", "query")]}, config)
    assert result["__interrupt__"][0].value == "confirm"
    batch = middleware._answer_batches["paused"]
    assert not batch["lock"].locked()
    assert not batch["records"] and not executed

    result = await graph.ainvoke(resume(result, "yes"), config)
    assert not result.get("__interrupt__")
    assert not batch["lock"].locked()
    assert len(service.calls) == 1 and len(executed) == 1
    assert batch["records"] == (await graph.aget_state(config)).values["hitl_history"]
    assert batch["records"]["original:main/gate"]["policy"]["resume"]["action"] == "continue"


def test_feedback_tool_schema_exposes_metadata_property():
    mw = auto(Service())
    (feedback_tool,) = mw.tools
    assert feedback_tool.name == "request_human_feedback"
    metadata = feedback_tool.tool_call_schema.model_json_schema()["properties"]["metadata"]
    variants = metadata.get("anyOf") or [metadata]
    assert any(
        variant.get("type") == "object"
        and variant.get("additionalProperties") == {"type": "string"}
        for variant in variants
    )


@pytest.mark.parametrize(
    ("declared", "expected"),
    [
        ("TABLE_SELECTION", "TABLE_SELECTION"),
        ("FINAL_REVIEW", "FINAL_REVIEW"),
        ("OTHER", "OTHER"),
    ],
)
async def test_question_type_reaches_service_request(declared, expected):
    service = Service()
    graph = create_deep_agent(
        model=ScriptedModel(
            responses=[
                call(
                    "request_human_feedback",
                    {
                        "question": "选A表还是B表？",
                        "metadata": {"question_type": declared},
                    },
                    "choice",
                ),
                AIMessage(content="done"),
            ]
        ),
        middleware=[auto(service)],
        checkpointer=InMemorySaver(),
    )
    await graph.ainvoke(
        {"messages": [("user", "query")]}, {"configurable": {"thread_id": f"qtype-{declared}"}}
    )
    assert service.calls[0]["metadata"] == {"question_type": expected}
    assert service.calls[0]["interrupt"]["metadata"] == {"question_type": expected}


async def test_metadata_defaults_to_empty_without_declaration():
    service = Service()
    graph = create_deep_agent(
        model=ScriptedModel(
            responses=[
                call("request_human_feedback", {"question": "确认口径？"}, "feedback"),
                AIMessage(content="done"),
            ]
        ),
        middleware=[auto(service)],
        checkpointer=InMemorySaver(),
    )
    await graph.ainvoke(
        {"messages": [("user", "query")]}, {"configurable": {"thread_id": "qtype-default"}}
    )
    assert service.calls[0]["metadata"] == {}
