"""Policy questions/options must accompany answers in actual resumed model inputs."""

import pytest
from conftest import ScriptedModel, call
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from test_hitl import IRState, resume
from test_hitl_stages import STAGES, ReviewOnce, assert_tool_pairs

from dataagent.core.graph import create_deep_agent
from dataagent.extensions.hitl import (
    HITLHandler,
    HITLMiddleware,
    HITLPolicy,
    HITLPolicySpec,
    ResumeDecision,
)


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize("with_options", [False, True])
@pytest.mark.parametrize("action", ["continue", "replan", "reject"])
async def test_every_decision_preserves_the_complete_feedback(stage, with_options, action):
    question = "主键方案 A 使用 imei_sha256，方案 B 使用 imei。请选择方案，或补充其他规则。"
    options = ["方案 A：使用 imei_sha256", "方案 B：使用 imei"] if with_options else []

    @tool
    def consume() -> str:
        """Perform the feature check."""
        return "checked"

    mw = HITLMiddleware(
        [
            HITLPolicy(
                HITLPolicySpec(
                    id="key", at=stage, params={"question": question, "options": options}
                ),
                ReviewOnce(action),
            )
        ]
    )
    model = ScriptedModel(
        responses=[
            call("consume", {}, "original"),
            AIMessage(content="done"),
            AIMessage(content="revised"),
        ]
    )
    graph = create_deep_agent(
        model=model,
        tools=[consume],
        middleware=[mw],
        state_schema=IRState,
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": "context"}}
    result = await graph.ainvoke({"messages": [("user", "开发用户下载序列特征")], "ir": {}}, config)
    original = result["__interrupt__"][0].value
    assert original["message"] == question and original["options"] == options
    requests_before = len(model.requests)
    result = await graph.ainvoke(resume(result, "方案 A"), config)
    assert not result.get("__interrupt__")
    saved = (await graph.aget_state(config)).values
    record = saved["hitl_history"][original["interaction_id"]]
    assert record["question"] == question and record["options"] == options
    assert record["answer"] == "方案 A"
    assert record["policy"]["resume"]["action"] == action
    assert record["policy"]["id"] == original["policy_id"]
    assert "hitl_answers" not in saved
    if action == "continue" and len(model.requests) == requests_before:
        # An ending confirmation must not invent a model call. Its full
        # feedback is forwarded if the conversation later invokes the model.
        assert (await graph.aget_state(config)).values["hitl_feedback"]
        result = await graph.ainvoke({"messages": [("user", "解释上次的选择")]}, config)
        assert not result.get("__interrupt__")
    messages = model.requests[-1] if len(model.requests) > requests_before else result["messages"]
    feedback = next(
        message
        for message in messages
        if isinstance(message, HumanMessage) and message.additional_kwargs.get("hitl_feedback")
    )
    assert f"问题：\n{question}" in feedback.content
    assert f"Review {stage}: 方案 A" in feedback.content  # Custom resume.message is retained.
    assert "用户回答：\n方案 A" in feedback.content
    assert feedback.content.startswith("问题：")
    assert "恢复决定" not in feedback.content and "工具调用 ID" not in feedback.content
    assert original["policy_id"] not in feedback.content
    assert all(
        question not in m.content
        for m in saved["messages"]
        if isinstance(m, (AIMessage, ToolMessage))
    )
    assert ("候选选项：" in feedback.content) is with_options
    for option in options:
        assert option in feedback.content
    assert_tool_pairs(messages)
    if stage == "before_tool" and action != "continue":
        assert any(
            isinstance(m, ToolMessage) and m.tool_call_id == "original" and m.status == "error"
            for m in messages
        )
    if stage == "after_tool":
        assert any(isinstance(m, ToolMessage) and m.content == "checked" for m in messages)
    if action == "continue":
        assert not (await graph.aget_state(config)).values.get("hitl_feedback")


@pytest.mark.parametrize("second_stage", ["before_tool", "after_tool"])
async def test_tool_replan_keeps_earlier_continue_answers(second_stage):
    class Decision(HITLHandler):
        def resume_handler(self, context, *, params):
            return ResumeDecision(action=params["action"], message="按用户选择处理。")

    @tool
    def consume() -> str:
        """Perform the feature check."""
        return "checked"

    mw = HITLMiddleware(
        [
            HITLPolicy(
                HITLPolicySpec(
                    id="key",
                    at="before_tool",
                    params={
                        "question": "主键选什么？",
                        "options": ["方案 A：imei_sha256", "方案 B：imei"],
                        "action": "continue",
                    },
                ),
                Decision(),
            ),
            HITLPolicy(
                HITLPolicySpec(
                    id="window",
                    at=second_stage,
                    params={
                        "question": "时间窗口选什么？",
                        "options": ["方案 A：365天", "方案 B：31天"],
                        "action": "replan",
                    },
                ),
                Decision(),
            ),
        ]
    )
    model = ScriptedModel(
        responses=[call("consume", {}, "original"), AIMessage(content="replanned")]
    )
    graph = create_deep_agent(
        model=model, tools=[consume], middleware=[mw], checkpointer=InMemorySaver()
    )
    config = {"configurable": {"thread_id": "two-answers"}}
    result = await graph.ainvoke({"messages": [("user", "开发序列特征")]}, config)
    result = await graph.ainvoke(resume(result, "方案 A"), config)
    result = await graph.ainvoke(resume(result, "方案 B"), config)
    assert not result.get("__interrupt__")
    feedback = "\n".join(
        m.content for m in model.requests[-1] if isinstance(m, (HumanMessage, ToolMessage))
    )
    assert (
        "主键选什么？" in feedback
        and "方案 A：imei_sha256" in feedback
        and "用户回答：\n方案 A" in feedback
    )
    assert (
        "时间窗口选什么？" in feedback
        and "方案 B：31天" in feedback
        and "用户回答：\n方案 B" in feedback
    )
    assert_tool_pairs(model.requests[-1])


@pytest.mark.parametrize("with_options", [False, True])
async def test_model_requested_feedback_keeps_raw_answer_and_original_tool_call(with_options):
    question = "主键选哪个方案？"
    options = ["方案 A：imei_sha256", "方案 B：imei"] if with_options else []
    model = ScriptedModel(
        responses=[
            call("request_human_feedback", {"question": question, "options": options}, "ask"),
            AIMessage(content="done"),
        ]
    )
    graph = create_deep_agent(
        model=model,
        middleware=[HITLMiddleware([], model_feedback=True)],
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": "model-request"}}
    result = await graph.ainvoke({"messages": [("user", "开发序列特征")]}, config)
    result = await graph.ainvoke(resume(result, "方案 A"), config)
    feedback = next(m for m in model.requests[-1] if isinstance(m, ToolMessage))
    assert feedback.content == "方案 A"
    call_message = next(m for m in model.requests[-1] if isinstance(m, AIMessage) and m.tool_calls)
    assert call_message.tool_calls[0]["args"] == {"question": question, "options": options}
    record = (await graph.aget_state(config)).values["hitl_history"]["ask"]
    assert record["at"] == "model_request" and "policy" not in record
    assert record["answer"] == "方案 A"
    assert record["question"] == question and record["options"] == options
    assert_tool_pairs(model.requests[-1])


@pytest.mark.parametrize("stage", ["after_model", "after_agent"])
async def test_completed_confirmation_survives_restart_and_is_forwarded_once(tmp_path, stage):
    def build(model, saver):
        return create_deep_agent(
            model=model,
            middleware=[
                HITLMiddleware(
                    [
                        HITLPolicy(
                            HITLPolicySpec(
                                id="review",
                                at=stage,
                                params={
                                    "question": "确认哪个主键？",
                                    "options": ["方案 A：imei_sha256"],
                                },
                            ),
                            ReviewOnce("continue"),
                        ),
                    ]
                )
            ],
            state_schema=IRState,
            checkpointer=saver,
        )

    config = {"configurable": {"thread_id": "deferred"}}
    path = str(tmp_path / "feedback.sqlite")
    first = ScriptedModel(responses=[AIMessage(content="done")])
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        graph = build(first, saver)
        result = await graph.ainvoke({"messages": [("user", "开发序列特征")], "ir": {}}, config)
        result = await graph.ainvoke(resume(result, "方案 A"), config)
        assert first.cursor == 1 and result["messages"][-1].content == "done"
        (pending_id,) = (await graph.aget_state(config)).values["hitl_feedback"]
    model = ScriptedModel(responses=[AIMessage(content="解释"), AIMessage(content="进一步解释")])
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        graph = build(model, saver)
        for prompt, expected in (("解释之前的选择", [pending_id]), ("继续解释", [])):
            # Inspect writes before the messages reducer can deduplicate equal IDs.
            writes = []
            async for update in graph.astream(
                {"messages": [("user", prompt)]}, config, stream_mode="updates"
            ):
                for node in ("HITLMiddleware.before_agent", "HITLMiddleware.before_model"):
                    delta = update.get(node) or {}
                    writes.extend(
                        message.id
                        for patch in (delta if isinstance(delta, list) else [delta])
                        for message in patch.get("messages", [])
                        if message.additional_kwargs.get("hitl_feedback")
                    )
            assert writes == expected
            feedback = [
                m
                for m in model.requests[-1]
                if isinstance(m, HumanMessage) and str(m.id).startswith("hitl_feedback_")
            ]
            assert len(feedback) == 1
            assert "方案 A：imei_sha256" in feedback[0].content
            assert "用户回答：\n方案 A" in feedback[0].content
            assert model.requests[-1][-1].content == prompt
            if expected:
                assert model.requests[-1][-3].content == "done"
                assert model.requests[-1][-2].id == pending_id
            assert not (await graph.aget_state(config)).values["hitl_feedback"]
