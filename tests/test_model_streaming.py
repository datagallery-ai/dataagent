# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
# ============================================================================
"""Verify explicit stream collection and caller-controlled native agent streaming."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from conftest import ScriptedModel
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, SystemMessage
from langchain_core.messages.utils import count_tokens_approximately
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.memory import InMemorySaver
from test_api import client_for, query, sse
from test_launch import MODEL, config

from dataagent import LaunchOptions, create_agent, prepare_runtime
from dataagent.assembly.context import build_model
from dataagent.model_stream import collect_model_stream


@pytest.mark.parametrize("value", [True, False, None])
def test_streaming_config_is_not_exposed(tmp_path, value):
    path = config(
        tmp_path / "invalid.yaml",
        {
            "models": {
                "primary": {
                    **MODEL["models"]["primary"],
                    "streaming": value,
                }
            }
        },
    )
    with pytest.raises(ValueError, match="streaming"):
        prepare_runtime(LaunchOptions(config=path))


def response(body, *, tool=False, usage=None):
    if usage is None:
        usage = {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}
    if body["stream"]:
        deltas = (
            [
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "lookup", "arguments": '{"id":'},
                        }
                    ],
                },
                {"tool_calls": [{"index": 0, "function": {"arguments": "42}"}}]},
            ]
            if tool
            else [{"role": "assistant", "content": "complete "}, {"content": "answer"}]
        )
        chunks = [
            {
                "id": "offline",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "test-model",
                "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
            }
            for delta in deltas
        ]
        chunks.append(
            {
                "id": "offline",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "test-model",
                "choices": [
                    {"index": 0, "delta": {}, "finish_reason": "tool_calls" if tool else "stop"}
                ],
            }
        )
        if body.get("stream_options", {}).get("include_usage"):
            chunks.append(
                {
                    "id": "offline",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": "test-model",
                    "choices": [],
                    "usage": usage,
                }
            )
        content = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=content)
    return httpx.Response(
        200,
        json={
            "id": "offline",
            "object": "chat.completion",
            "created": 1,
            "model": "test-model",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "complete answer"},
                    "finish_reason": "stop",
                }
            ],
            "usage": usage,
        },
    )


@pytest.mark.parametrize("mode", ["planner_events", "planner_invoke", "collect", "plain"])
async def test_native_call_modes_use_correct_http_protocol(runtime, mode):
    requests = []
    alias = runtime.settings.dataagent.model
    models = dict(runtime.settings.models)
    extra_body = {"thinking": {"type": "enabled"}, "reasoning_effort": "max"}
    models[alias] = models[alias].model_copy(
        update={"extra_body": extra_body, "stream_usage": True}
    )
    runtime = replace(runtime, settings=runtime.settings.model_copy(update={"models": models}))

    async def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        assert {key: body[key] for key in extra_body} == extra_body
        if body["stream"]:
            assert body["stream_options"] == {"include_usage": True}
        else:
            assert "stream_options" not in body
        return response(body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        model = build_model(runtime)
        # Keep the real configured model; replace only the provider's HTTP transport.
        await model.root_async_client.close()
        model.root_async_client._client = client
        try:
            assert "streaming" not in model.model_fields_set
            messages = [HumanMessage(content="test")]
            if mode.startswith("planner_"):
                async with create_agent(runtime, model=model) as agent:
                    if mode == "planner_events":
                        output = None
                        async for event in agent.astream_events(
                            {"messages": messages}, version="v2"
                        ):
                            if event["event"] == "on_chain_end" and not event.get("parent_ids"):
                                output = event["data"]["output"]
                        result = output["messages"][-1]
                    else:
                        result = (await agent.ainvoke({"messages": messages}))["messages"][-1]
            elif mode == "collect":
                result = await collect_model_stream(model, messages)
            else:
                result = await model.ainvoke(messages)
            assert requests[0]["stream"] is (mode in {"planner_events", "collect"})
            assert result.content == "complete answer"
            assert result.usage_metadata["total_tokens"] == 3
            if mode.startswith("planner_"):
                # Streaming callbacks must not mutate the shared model.
                await model.ainvoke(messages)
                assert requests[-1]["stream"] is False
        finally:
            await model.root_async_client.close()
            model.root_client.close()


@pytest.mark.parametrize(
    "usage", [{"completion_tokens": 3}, {"prompt_tokens": 42, "completion_tokens": 3}]
)
async def test_context_reading_matches_outgoing_request_and_available_usage(runtime, usage):
    captured = []

    async def gateway(request):
        body = json.loads(request.content)
        assert body["stream_options"]["include_usage"]
        captured.append(body)
        return response(body, usage=usage)

    async with httpx.AsyncClient(transport=httpx.MockTransport(gateway)) as http:
        model = ChatOpenAI(
            model="gpt-5.2-codex",
            base_url="https://offline.invalid/v1",
            api_key="test",
            http_async_client=http,
            stream_usage=True,
            use_responses_api=False,
        )
        try:
            async with client_for(runtime, model) as (client, _):
                events = sse(await client.post("/api/v1/runs", json=query("统计订单")))
                assert events[-1]["type"] == "RUN_FINISHED"
                saved = (await client.get("/api/v1/sessions/thread-1")).json()["data"][
                    "contextUsage"
                ]
        finally:
            model.root_client.close()

    (body,) = captured
    system, user = body["messages"]
    assert system["role"] in {"system", "developer"} and user["role"] == "user"
    assert body["tools"]
    # This model's profile appends a todo instruction after the product middleware.
    expected = count_tokens_approximately(
        [SystemMessage(content=system["content"]), HumanMessage(content=user["content"])],
        tools=body["tools"],
    )
    readings = [e["value"] for e in events if e.get("name") == "context_usage"]
    counts = [(r["source"], r["inputTokens"]) for r in readings]
    expected_counts = [("estimated", expected)]
    if "prompt_tokens" in usage:
        expected_counts.append(("reported", usage["prompt_tokens"]))
    assert counts == expected_counts
    assert saved == readings[-1]


@pytest.mark.parametrize(
    "model_options, request_usage",
    [({}, True), ({"stream_usage": True}, True), ({"stream_usage": False}, False)],
    ids=["default_on", "explicit_on", "explicit_off"],
)
async def test_stream_collection_preserves_tool_calls_and_usage(
    tmp_path, model_options, request_usage
):
    primary = {**MODEL["models"]["primary"], **model_options}
    path = config(tmp_path / "config.yaml", {"models": {"primary": primary}})
    runtime = prepare_runtime(LaunchOptions(config=path))

    async def handler(request):
        body = json.loads(request.content)
        assert body["stream"] is True
        if request_usage:
            assert body["stream_options"] == {"include_usage": True}
        else:
            assert "stream_options" not in body
        return response(body, tool=True)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        model = build_model(runtime)
        await model.root_async_client.close()
        model.root_async_client._client = client
        try:
            result = await collect_model_stream(model, [HumanMessage(content="lookup")])
            assert result.tool_calls == [
                {"name": "lookup", "args": {"id": 42}, "id": "call_1", "type": "tool_call"}
            ]
            if request_usage:
                assert result.usage_metadata["input_tokens"] == 2
            else:
                assert result.usage_metadata is None
        finally:
            await model.root_async_client.close()
            model.root_client.close()


@pytest.mark.parametrize("synchronous", [True, False], ids=["invoke", "ainvoke"])
async def test_sdk_checkpoints_each_model_reading(runtime, synchronous):
    model = ScriptedModel(
        responses=[
            AIMessage(
                content="first",
                usage_metadata={"input_tokens": 42, "output_tokens": 1, "total_tokens": 43},
            ),
            AIMessage(content="second"),
        ]
    )
    config = {"configurable": {"thread_id": "sdk-context"}}
    async with create_agent(runtime, model=model, checkpointer=InMemorySaver()) as agent:
        for expected in ("reported", "estimated"):
            inputs = {"messages": [HumanMessage(content="hello")]}
            if synchronous:
                await asyncio.to_thread(agent.invoke, inputs, config)
            else:
                await agent.ainvoke(inputs, config)
            state = await agent.graph_for("sdk-context").aget_state(config)
            sample = state.values["_context_usage"]
            assert sample["source"] == expected
            count = (
                42
                if expected == "reported"
                else count_tokens_approximately(model.requests[-1], use_usage_metadata_scaling=True)
            )
            assert sample["inputTokens"] == count


@pytest.mark.parametrize("partial", [False, True])
async def test_failed_or_empty_stream_does_not_replay_model(partial):
    calls = []

    async def stream(messages):
        calls.append(messages)
        if partial:
            yield AIMessageChunk(content="partial")
            raise RuntimeError("stream interrupted")

    model = SimpleNamespace(astream=stream)
    with pytest.raises(RuntimeError, match="interrupted" if partial else "without a response"):
        await collect_model_stream(model, [HumanMessage(content="test")])
    assert len(calls) == 1
