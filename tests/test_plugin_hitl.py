"""Plugin HITL declarations compile into one root middleware with contributed state."""

import pytest
from conftest import ScriptedModel, call
from langchain.tools import ToolRuntime
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.types import Command

from dataagent import read_plugin_state, reset_plugin_state, update_plugin_state
from dataagent.config.declarations import PluginSpec
from dataagent.core.graph import create_deep_agent
from dataagent.extensions.compiler import compile_extensions
from dataagent.extensions.hitl import HITLMiddleware


async def test_plugin_handler_state_and_namespaces_are_automatically_assembled(tmp_path):
    (tmp_path / "handler.py").write_text(
        "from dataagent import HITLHandler, ResumeDecision, update_plugin_state\n"
        "from typing_extensions import TypedDict\n"
        "class State(TypedDict):\n"
        "    choice: str\n"
        "class Handler(HITLHandler):\n"
        "    def resume_handler(self, context, *, params):\n"
        "        return ResumeDecision(action='continue', state_update=update_plugin_state('sample', {'choice': context.answer}))\n"
    )
    spec = PluginSpec.model_validate(
        {
            "id": "sample",
            "state": {"schema": "handler.py:State"},
            "hitl": {
                "policies": [
                    {
                        "id": "approval",
                        "matcher": "consume",
                        "handler": "handler.py:Handler",
                    }
                ]
            },
        }
    )

    @tool
    def consume(runtime: ToolRuntime) -> str:
        """Read the state contributed by the handler."""
        return runtime.state["plugin_sample"]["choice"]

    kwargs = compile_extensions([(tmp_path, spec)], mcp_tools=[consume])
    assert sum(isinstance(m, HITLMiddleware) for m in kwargs["middleware"]) == 1
    graph = create_deep_agent(
        model=ScriptedModel(responses=[call("consume", {}), AIMessage(content="done")]),
        checkpointer=InMemorySaver(),
        **kwargs,
    )
    config = {"configurable": {"thread_id": "plugin"}}
    result = await graph.ainvoke({"messages": [("user", "execute")]}, config)
    item = result["__interrupt__"][0]
    assert item.value["policy_id"] == "sample/approval"
    result = await graph.ainvoke(Command(resume={item.id: "confirmed"}), config)
    assert "plugin_sample" not in result
    assert (await graph.aget_state(config)).values["plugin_sample"]["choice"] == "confirmed"
    assert any(isinstance(m, ToolMessage) and m.content == "confirmed" for m in result["messages"])


def test_plugin_schema_rejects_invalid_hitl():
    with pytest.raises(ValueError):
        PluginSpec.model_validate(
            {
                "id": "sample",
                "hitl": {
                    "policies": [
                        {
                            "id": "bad",
                            "at": "after_model",
                            "matcher": "task",
                        }
                    ]
                },
            }
        )


def test_disabled_hitl_skips_files_and_python_imports(tmp_path):
    spec = PluginSpec.model_validate(
        {
            "id": "off",
            "hitl": {
                "enabled": False,
                "instructions": "missing.md",
                "policies": [
                    {
                        "id": "unused",
                        "handler": "missing.py:Missing",
                    }
                ],
            },
        }
    )
    result = compile_extensions([(tmp_path, spec)])
    assert not any(isinstance(m, HITLMiddleware) for m in result["middleware"])
    assert not result["system_prompt"]


@pytest.mark.parametrize("path", ["missing.md", "../outside.md"])
def test_enabled_instructions_reject_missing_or_escaping_files(tmp_path, path):
    spec = PluginSpec.model_validate({"id": "sample", "hitl": {"instructions": path}})
    with pytest.raises((ValueError, FileNotFoundError)):
        compile_extensions([(tmp_path, spec)])


@pytest.mark.parametrize("content", ["", "  \n"])
def test_blank_instructions_are_ignored_without_disabling_hitl(tmp_path, content):
    (tmp_path / "empty.md").write_text(content)
    spec = PluginSpec.model_validate({"id": "sample", "hitl": {"instructions": "empty.md"}})
    compiled = compile_extensions([(tmp_path, spec)])
    assert compiled["system_prompt"] == ""
    middleware = next(m for m in compiled["middleware"] if isinstance(m, HITLMiddleware))
    assert [tool.name for tool in middleware.tools] == ["request_human_feedback"]


async def test_model_feedback_waits_before_parallel_work_and_returns_raw_reply(tmp_path):
    (tmp_path / "hitl.md").write_text("Ask the user when identity is ambiguous.")
    specs = [
        PluginSpec.model_validate(
            {
                "id": name,
                "hitl": {
                    "instructions": "hitl.md",
                },
            }
        )
        for name in ("first", "second")
    ]
    executed = []

    @tool
    def consume() -> str:
        """Do work after clarification."""
        executed.append(True)
        return "SQL"

    kwargs = compile_extensions([(tmp_path, s) for s in specs], mcp_tools=[consume])
    mw = next(m for m in kwargs["middleware"] if isinstance(m, HITLMiddleware))
    assert [t.name for t in mw.tools] == ["request_human_feedback"]
    assert "Ask the user" in kwargs["system_prompt"]
    message = AIMessage(
        content="",
        tool_calls=[
            call("consume", {}, "premature").tool_calls[0],
            call(
                "request_human_feedback",
                {"question": "Which identity?", "options": ["user_id"]},
                "ask",
            ).tool_calls[0],
        ],
    )
    model = ScriptedModel(
        responses=[message, call("consume", {}, "approved"), AIMessage(content="done")]
    )
    saver = InMemorySaver()
    graph = create_deep_agent(model=model, checkpointer=saver, **kwargs)
    config = {"configurable": {"thread_id": "ask"}}
    result = await graph.ainvoke({"messages": [("user", "SQL")]}, config)
    assert not executed and result["__interrupt__"][0].value["message"] == "Which identity?"
    result = await graph.ainvoke(Command(resume={result["__interrupt__"][0].id: " "}), config)
    assert result["__interrupt__"][0].value["validation_error"] and not executed
    # Rebuild the graph: question/tool arguments survive in the native checkpoint.
    graph = create_deep_agent(model=model, checkpointer=saver, **kwargs)
    result = await graph.ainvoke(Command(resume={result["__interrupt__"][0].id: "user_id"}), config)
    assert executed == [True]
    feedback = next(
        m for m in result["messages"] if getattr(m, "name", None) == "request_human_feedback"
    )
    assert feedback.content == "user_id" and feedback.tool_call_id == "ask"
    assert not any(
        c["id"] == "premature"
        for m in result["messages"]
        if isinstance(m, AIMessage)
        for c in m.tool_calls
    )


async def test_parallel_hitl_deltas_survive_resume_and_tool_preview(tmp_path):
    (tmp_path / "plugin.py").write_text("""
import operator
from typing_extensions import Annotated, TypedDict
from dataagent import HITLHandler, ResumeDecision, update_plugin_state

class State(TypedDict, total=False):
    choices: Annotated[dict[str, str], operator.or_]
    count: Annotated[int, operator.add]

class Approve(HITLHandler):
    def resume_handler(self, context, *, params):
        return ResumeDecision(action="continue", state_update=update_plugin_state(
            "sample", {"choices": {context.tool_call["id"]: context.answer}, "count": 1}
        ))
""")
    spec = PluginSpec.model_validate(
        {
            "id": "sample",
            "state": {"schema": "plugin.py:State"},
            "hitl": {
                "policies": [
                    {"id": "approve", "matcher": "consume", "handler": "plugin.py:Approve"}
                ]
            },
        }
    )
    seen = {}

    @tool
    def consume(runtime: ToolRuntime) -> Command:
        """Read the local approval and contribute a second counter delta."""
        key = runtime.tool_call_id
        seen[key] = read_plugin_state(runtime.state, "sample")
        return Command(
            update={
                **update_plugin_state("sample", {"count": 1}),
                "messages": [ToolMessage(content="ok", tool_call_id=key)],
            }
        )

    def build(saver, responses):
        return create_deep_agent(
            model=ScriptedModel(responses=responses),
            checkpointer=saver,
            **compile_extensions([(tmp_path, spec)], mcp_tools=[consume]),
        )

    path = str(tmp_path / "state.sqlite")
    config = {"configurable": {"thread_id": "parallel"}}
    message = AIMessage(
        content="", tool_calls=[call("consume", {}, k).tool_calls[0] for k in ("a", "b")]
    )
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        graph = build(saver, [message])
        pending = await graph.ainvoke({"messages": [("user", "go")]}, config)
        answers = {i.id: i.value["tool_call_id"].upper() for i in pending["__interrupt__"]}
        assert len(answers) == 2 and not seen
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        graph = build(saver, [AIMessage(content="done")])
        result = await graph.ainvoke(Command(resume=answers), config)
        assert "plugin_sample" not in result
        assert seen == {key: {"choices": {key: key.upper()}, "count": 1} for key in ("a", "b")}
        snapshot = await graph.aget_state(config)
        assert snapshot.values["plugin_sample"] == {"choices": {"a": "A", "b": "B"}, "count": 4}
        await graph.aupdate_state(config, reset_plugin_state("sample"), as_node="model")
        assert (await graph.aget_state(config)).values["plugin_sample"] == {}
