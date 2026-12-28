import asyncio
from pathlib import Path

import pytest
from conftest import ScriptedModel, call
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver

from dataagent.assembly.graph import build_graph
from dataagent.core.graph import create_deep_agent
from dataagent.core.middleware import FilesystemMiddleware
from dataagent.core.middleware.summarization import (
    SUMMARIZATION_EVENT_KEY,
    SUMMARIZATION_SESSION_ID_KEY,
)
from dataagent.extensions.filesystem_backend import build_filesystem_backend


def backend_for(runtime):
    return build_filesystem_backend(runtime, runtime.paths.for_session("context-test"))


def summary_graph(runtime, model):
    session = runtime.paths.for_session("context-test")
    graph = build_graph(runtime, model=model, session=session, checkpointer=InMemorySaver())
    return graph, session.artifacts / "conversation_history"


def summary_input():
    # Cross the profile's 85% trigger without evicting a long user message.
    return {
        "messages": [
            HumanMessage(
                content=[
                    {"type": "text", "text": "I like apples. " * 6000},
                    {"type": "image", "base64": "bWVkaWE=", "mime_type": "image/png"},
                ]
            ),
            AIMessage(content="Noted"),
            HumanMessage(content="Continue"),
        ],
    }


class SummaryModel(ScriptedModel):
    profile: dict = {"max_input_tokens": 20_000, "image_inputs": True}

    def with_retry(self, **kwargs):
        return super().with_retry(wait_exponential_jitter=False, **kwargs)


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_exhausted_summary_retries_leave_existing_archive_unchanged(runtime, asynchronous):
    model = SummaryModel(responses=[])
    graph, history = summary_graph(runtime, model)
    history.mkdir(parents=True)
    previous = history / "session_previous.md"
    previous.write_bytes(b"previous history")
    config = {"configurable": {"thread_id": "failed-summary"}}
    graph.update_state(config, {SUMMARIZATION_SESSION_ID_KEY: previous.stem})

    with pytest.raises(RuntimeError, match="Scripted model ran out of responses"):
        if asynchronous:
            await graph.ainvoke(summary_input(), config)
        else:
            graph.invoke(summary_input(), config)

    saved = await graph.aget_state(config) if asynchronous else graph.get_state(config)
    assert len(model.requests) == 3
    assert SUMMARIZATION_EVENT_KEY not in saved.values
    assert list(history.iterdir()) == [previous]
    assert previous.read_bytes() == b"previous history"


@pytest.mark.parametrize("timeout", [False, True])
async def test_interrupted_summary_creates_no_archive(runtime, timeout):
    started = asyncio.Event()

    class WaitingSummary(SummaryModel):
        async def _agenerate(self, *args, **kwargs):
            started.set()
            await asyncio.Future()

    graph, history = summary_graph(runtime, WaitingSummary(responses=[]))
    config = {"configurable": {"thread_id": "interrupted-summary"}}
    deadline = asyncio.timeout(None)

    async def invoke():
        async with deadline:
            await graph.ainvoke(summary_input(), config)

    task = asyncio.create_task(invoke())
    try:
        await asyncio.wait_for(started.wait(), 5)
        assert not list(history.rglob("*"))
        if timeout:
            deadline.reschedule(asyncio.get_running_loop().time())
        else:
            task.cancel()
        with pytest.raises(TimeoutError if timeout else asyncio.CancelledError):
            await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    assert SUMMARIZATION_EVENT_KEY not in (await graph.aget_state(config)).values
    assert not list(history.rglob("*"))


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_runtime_auto_summary_archives_only_text_and_continues(runtime, asynchronous):
    model = SummaryModel(
        responses=[
            AIMessage(content="The earlier messages discussed apples."),
            AIMessage(content="Continuing from the summary."),
        ],
    )
    graph, history = summary_graph(runtime, model)
    config = {"configurable": {"thread_id": "successful-summary"}}
    state = summary_input()
    result = await graph.ainvoke(state, config) if asynchronous else graph.invoke(state, config)
    assert result["messages"][-1].text == "Continuing from the summary."
    assert len(model.requests) == 2

    (archive,) = list(history.rglob("*"))
    assert archive.suffix == ".md"
    archived = archive.read_text()
    summary_prompt = model.requests[0][0].text
    for text in (archived, summary_prompt):
        assert "I like apples" in text
        assert "bWVkaWE=" not in text
        assert "<image" not in text
    assert "The earlier messages discussed apples." in model.requests[-1][1].text
    assert isinstance(result["messages"][0].content, list)


async def test_successful_summary_is_archived_if_the_main_model_fails(runtime):
    model = SummaryModel(responses=[AIMessage(content="Discussed apples.")])
    graph, history = summary_graph(runtime, model)
    config = {"configurable": {"thread_id": "main-model-error"}}

    with pytest.raises(RuntimeError, match="Scripted model ran out of responses"):
        await graph.ainvoke(summary_input(), config)

    (archive,) = list(history.rglob("*"))
    assert archive.suffix == ".md"
    assert "I like apples" in archive.read_text()
    assert len(model.requests) == 2
    assert SUMMARIZATION_EVENT_KEY not in (await graph.aget_state(config)).values


async def test_native_large_tool_result_offload_is_readable(runtime):
    @tool
    def big_result() -> str:
        """Return a long deterministic tool result."""
        return "statistics evidence " * 1000

    backend = backend_for(runtime)
    artifacts = runtime.paths.for_session("context-test").artifacts
    model = ScriptedModel(
        responses=[
            call("big_result", {}, id="large-result"),
            AIMessage(content="Saved the evidence."),
        ]
    )
    graph = create_deep_agent(
        model=model,
        backend=backend,
        tools=[big_result],
        middleware=[FilesystemMiddleware(backend=backend, tool_token_limit_before_evict=20)],
    )
    result = await graph.ainvoke({"messages": [HumanMessage(content="Get evidence")]})
    files = [path for path in (artifacts / "large_tool_results").rglob("*") if path.is_file()]
    assert files and all(path.resolve().is_relative_to(artifacts) for path in files)
    assert any("statistics evidence" in path.read_text() for path in files)
    tool_message = next(
        message for message in result["messages"] if isinstance(message, ToolMessage)
    )
    assert str(artifacts) in str(tool_message.content)
    reader = ScriptedModel(
        responses=[
            call("read_file", {"file_path": str(files[0])}),
            AIMessage(content="Read saved evidence."),
        ]
    )
    read_result = await create_deep_agent(model=reader, backend=backend).ainvoke(
        {
            "messages": [HumanMessage(content="Read the saved tool output")],
        }
    )
    restored = next(
        message for message in read_result["messages"] if isinstance(message, ToolMessage)
    )
    assert "statistics evidence" in restored.content
    assert Path(files[0]).is_absolute()
