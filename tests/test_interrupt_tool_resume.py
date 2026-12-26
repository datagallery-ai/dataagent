"""Interrupt guarantees when a run is cancelled while a tool executes.

Pins the LangGraph semantics the interrupt feature relies on:
- the cancelled tool is NOT re-executed by the follow-up turn,
- the dangling tool call is answered by a synthesized placeholder ToolMessage,
- the follow-up model context is well formed (no dangling tool_calls),
- the session row records status ``interrupted`` with ``last_error_code`` CANCELLED.
"""

import asyncio
import json
from uuid import uuid4

import httpx
from conftest import ScriptedModel, call
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk
from pydantic import Field

from dataagent.bootstrap import LaunchOptions, prepare_runtime
from dataagent.server.app import create_app


def query(text="hello", thread="thread-1", **kwargs):
    return {
        "threadId": thread,
        "runId": str(uuid4()),
        "state": {},
        "messages": [{"id": str(uuid4()), "role": "user", "content": text}],
        "tools": [],
        "context": [],
        "forwardedProps": {},
        **kwargs,
    }


def _hanging_tool_runtime(tmp_path, monkeypatch):
    """Runtime whose ``slow_probe`` tool blocks until the test releases it.

    The tool blocks until the release file appears, so a cancel lands strictly
    inside the tools node; the release keeps no thread waiting at teardown.
    """
    monkeypatch.setenv("DATAAGENT_HOME", str(tmp_path / "home"))
    for name in ("LLM_MODEL", "LLM_BASE_URL", "LLM_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    home = tmp_path / "home"
    plugin = home / "plugins" / "hang"
    (plugin / "tools").mkdir(parents=True)
    (plugin / "tools" / "slow.py").write_text(
        "import os\n"
        "import time\n"
        "from pathlib import Path\n"
        "from langchain_core.tools import tool\n"
        "calls = 0\n"
        "@tool\n"
        "def slow_probe(x: str) -> str:\n"
        '    """A probe tool that blocks until the test releases it."""\n'
        "    global calls\n"
        "    calls += 1\n"
        "    probe = Path(os.environ['PROBE_DIR'])\n"
        "    (probe / 'calls').write_text(str(calls))\n"
        "    release = probe / 'release'\n"
        "    for _ in range(400):\n"
        "        if release.exists():\n"
        "            break\n"
        "        time.sleep(0.05)\n"
        "    return f'done-{calls}'\n"
    )
    (plugin / ".plugin.yaml").write_text(
        json.dumps(
            {
                "schema_version": 3,
                "id": "hang",
                "tools": {"slow_probe": {"entrypoint": "tools/slow.py:slow_probe"}},
            }
        )
    )
    (home / "config.yaml").write_text(
        json.dumps(
            {
                "models": {
                    "primary": {
                        "name": "test-model",
                        "base_url": "https://example.invalid/v1",
                        "api_key": "test-secret",
                    }
                },
                "plugins": {"enabled": ["hang"]},
            }
        )
    )
    probe_dir = tmp_path / "probe"
    probe_dir.mkdir()
    monkeypatch.setenv("PROBE_DIR", str(probe_dir))
    return prepare_runtime(LaunchOptions(cwd=tmp_path)), probe_dir


class StreamingScriptedModel(ScriptedModel):
    """Stream each scripted message as one chunk.

    The default single-shot ``_astream`` never emits TEXT_MESSAGE events —
    non-streamed text reaches the client only via the final snapshot and
    never fills the server's partial-text buffer — so the chunk path is what
    makes the client actually see (and the server buffer) the text.
    """

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        result = ScriptedModel._generate(self, messages, stop, run_manager, **kwargs)
        message = result.generations[0].message
        tool_call_chunks = [
            {
                "name": tool_call["name"],
                "args": json.dumps(tool_call["args"]),
                "id": tool_call["id"],
                "type": "tool_call_chunk",
                "index": index,
            }
            for index, tool_call in enumerate(message.tool_calls or [])
        ]
        yield ChatGenerationChunk(
            message=AIMessageChunk(
                content=message.content if isinstance(message.content, str) else "",
                id=message.id,
                tool_call_chunks=tool_call_chunks,
            )
        )


class PausedStreamModel(ScriptedModel):
    """Stream each scripted message, pausing mid-text for gated responses.

    The pause is where a cancel lands with the model node mid-execution:
    nothing has committed yet and the server's partial-text buffer holds only
    the chunks emitted so far. Each gate is a ``(reached, release)`` pair of
    events consumed by one response; responses without a gate stream whole.
    """

    gates: list = Field(default_factory=list)

    def __init__(self, responses, gates=()):
        super().__init__(responses=responses, gates=list(gates))

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        result = ScriptedModel._generate(self, messages, stop, run_manager, **kwargs)
        message = result.generations[0].message
        content = message.content if isinstance(message.content, str) else ""
        tool_call_chunks = [
            {
                "name": tool_call["name"],
                "args": json.dumps(tool_call["args"]),
                "id": tool_call["id"],
                "type": "tool_call_chunk",
                "index": index,
            }
            for index, tool_call in enumerate(message.tool_calls or [])
        ]
        gate = self.gates.pop(0) if self.gates else None
        if gate is None or not content:
            yield ChatGenerationChunk(
                message=AIMessageChunk(
                    content=content, id=message.id, tool_call_chunks=tool_call_chunks
                )
            )
            return
        reached, release = gate
        half = content[: (len(content) + 1) // 2]
        yield ChatGenerationChunk(
            message=AIMessageChunk(content=half, id=message.id, tool_call_chunks=tool_call_chunks)
        )
        reached.set()
        await release.wait()
        yield ChatGenerationChunk(
            message=AIMessageChunk(
                content=content[len(half) :], id=message.id, tool_call_chunks=tool_call_chunks
            )
        )


async def test_persist_partial_text_skips_a_prefix_of_a_committed_message(tmp_path, monkeypatch):
    from dataagent.server.app import _persist_partial_text

    runtime, probe_dir = _hanging_tool_runtime(tmp_path, monkeypatch)
    # The model message commits with the tools node pending; a slow consumer
    # has seen only "First" of it. The persist buffer under the same stream id
    # — a strict prefix of committed text — must not be written: the spurious
    # message displaced pending interactions, and answering them 409'd.
    model = StreamingScriptedModel(
        responses=[
            AIMessage(
                content="First second",
                tool_calls=[{"name": "hang__slow_probe", "args": {"x": "probe"}, "id": "c1"}],
            ),
            AIMessage(content="final answer"),
        ]
    )
    app = create_app(runtime, model=model)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8787"
        ) as client:
            body = query("question-1")
            running = asyncio.create_task(client.post("/api/v1/runs", json=body))
            opened = await app.state.agents.get("thread-1", create=True)
            _session, agent, _runtime = opened
            graph = agent.graph
            state = None
            for _ in range(200):
                state = await graph.aget_state({"configurable": {"thread_id": "thread-1"}})
                # Editable first turns now have an explicit empty checkpoint.
                # Wait for the actual tool boundary, not the first pending node.
                if state.next == ("tools",) and (probe_dir / "calls").exists():
                    break
                await asyncio.sleep(0.05)
            assert state.next == ("tools",), "the probe tool must be pending"
            committed = [
                message
                for message in state.values.get("messages", [])
                if isinstance(message, AIMessage)
            ]
            stream_id = committed[0].id
            assert stream_id, "the scripted model assigns a stream id"

            # Both a prefix buffer and the full text under the committed
            # stream id must be recognized as already persisted.
            await _persist_partial_text(graph, "thread-1", {stream_id: ["First"]})
            await _persist_partial_text(graph, "thread-1", {stream_id: ["First second"]})

            (probe_dir / "release").write_text("go")
            await asyncio.wait_for(running, 10)
            messages = (
                await graph.aget_state({"configurable": {"thread_id": "thread-1"}})
            ).values.get("messages", [])
            contents = [m.content for m in messages if isinstance(m, AIMessage)]
            assert contents == ["First second", "final answer"], (
                "a buffer whose stream id is committed must not be persisted"
            )


async def test_cancel_during_tool_does_not_reexecute_and_fills_placeholder(tmp_path, monkeypatch):
    runtime, probe_dir = _hanging_tool_runtime(tmp_path, monkeypatch)
    model = ScriptedModel(
        responses=[call("hang__slow_probe", {"x": "probe"}), AIMessage(content="final answer")]
    )
    app = create_app(runtime, model=model)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8787"
        ) as client:
            body = query("question-1")
            running = asyncio.create_task(client.post("/api/v1/runs", json=body))
            opened = await app.state.agents.get("thread-1", create=True)
            _session, agent, _runtime = opened
            graph = agent.graph
            state = None
            for _ in range(200):
                state = await graph.aget_state({"configurable": {"thread_id": "thread-1"}})
                # Editable first turns now have an explicit empty checkpoint.
                # Wait for the actual tool boundary, not the first pending node.
                if state.next == ("tools",) and (probe_dir / "calls").exists():
                    break
                await asyncio.sleep(0.05)
            assert state.next == ("tools",), "the probe tool must be pending when we cancel"

            cancel = await client.post(f"/api/v1/runs/{body['runId']}/cancel")
            assert cancel.status_code == 204
            await asyncio.wait_for(running, 5)
            (probe_dir / "release").write_text("go")
            row = await app.state.sessions.get(runtime.paths.user_id, "thread-1")
            assert row["status"] == "interrupted"
            assert row["last_error_code"] == "CANCELLED"

            follow = await asyncio.wait_for(
                client.post("/api/v1/runs", json=query("question-2")), 15
            )
            assert follow.status_code == 200
            events = [
                json.loads(line[6:])
                for line in follow.text.splitlines()
                if line.startswith("data: ")
            ]
            assert events[-1]["type"] == "RUN_FINISHED"

            # The cancelled tool ran exactly once: no re-execution on resume.
            assert (probe_dir / "calls").read_text() == "1"

            # The follow-up model context is well formed: the dangling tool call
            # is answered by a placeholder, so no provider can reject the history.
            seen = model.requests[-1]
            tool_messages = [message for message in seen if type(message).__name__ == "ToolMessage"]
            assert len(tool_messages) == 1
            assert "did not complete" in tool_messages[0].content
            assert any(getattr(message, "tool_calls", None) for message in seen), (
                "the interrupted tool call stays in history"
            )


async def test_cancel_during_tool_keeps_one_copy_of_the_committed_model_text(tmp_path, monkeypatch):
    runtime, probe_dir = _hanging_tool_runtime(tmp_path, monkeypatch)
    # The first response streams (TEXT_MESSAGE_END) and its model node
    # commits; the cancel then lands inside the tool node, so the buffered
    # text is already durable. The settle-time dedupe must not append the
    # buffered copy a second time.
    model = StreamingScriptedModel(
        responses=[
            AIMessage(
                content="analysis before tool",
                tool_calls=[{"name": "hang__slow_probe", "args": {"x": "probe"}, "id": "c1"}],
            ),
            AIMessage(content="final answer"),
        ]
    )
    app = create_app(runtime, model=model)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8787"
        ) as client:
            body = query("question-1")
            running = asyncio.create_task(client.post("/api/v1/runs", json=body))
            opened = await app.state.agents.get("thread-1", create=True)
            _session, agent, _runtime = opened
            graph = agent.graph
            state = None
            for _ in range(200):
                state = await graph.aget_state({"configurable": {"thread_id": "thread-1"}})
                # Editable first turns now have an explicit empty checkpoint.
                # Wait for the actual tool boundary, not the first pending node.
                if state.next == ("tools",) and (probe_dir / "calls").exists():
                    break
                await asyncio.sleep(0.05)
            assert state.next == ("tools",), "the probe tool must be pending when we cancel"

            cancel = await client.post(f"/api/v1/runs/{body['runId']}/cancel")
            assert cancel.status_code == 204
            await asyncio.wait_for(running, 5)
            (probe_dir / "release").write_text("go")
            row = await app.state.sessions.get(runtime.paths.user_id, "thread-1")
            assert row["status"] == "interrupted"

            messages = (
                await graph.aget_state({"configurable": {"thread_id": "thread-1"}})
            ).values.get("messages", [])
            texts = [message.content for message in messages if isinstance(message, AIMessage)]
            assert texts.count("analysis before tool") == 1, (
                "the streamed text already committed with its model node; the "
                "settle-time persist must not duplicate it"
            )


async def test_cancel_during_tool_dedupes_committed_text_with_surrounding_whitespace(
    tmp_path,
    monkeypatch,
):
    runtime, probe_dir = _hanging_tool_runtime(tmp_path, monkeypatch)
    # Committed model text keeps its surrounding whitespace (a trailing
    # newline is typical). The settle-time dedupe compares the buffered delta
    # join against that raw content: an asymmetrical strip on the buffered
    # side would fail the exact match and append a trimmed duplicate.
    model = StreamingScriptedModel(
        responses=[
            AIMessage(
                content="analysis before tool\n",
                tool_calls=[{"name": "hang__slow_probe", "args": {"x": "probe"}, "id": "c1"}],
            ),
            AIMessage(content="final answer"),
        ]
    )
    app = create_app(runtime, model=model)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8787"
        ) as client:
            body = query("question-1")
            running = asyncio.create_task(client.post("/api/v1/runs", json=body))
            opened = await app.state.agents.get("thread-1", create=True)
            _session, agent, _runtime = opened
            graph = agent.graph
            state = None
            for _ in range(200):
                state = await graph.aget_state({"configurable": {"thread_id": "thread-1"}})
                # Editable first turns now have an explicit empty checkpoint.
                # Wait for the actual tool boundary, not the first pending node.
                if state.next == ("tools",) and (probe_dir / "calls").exists():
                    break
                await asyncio.sleep(0.05)
            assert state.next == ("tools",), "the probe tool must be pending when we cancel"

            cancel = await client.post(f"/api/v1/runs/{body['runId']}/cancel")
            assert cancel.status_code == 204
            await asyncio.wait_for(running, 5)
            (probe_dir / "release").write_text("go")
            row = await app.state.sessions.get(runtime.paths.user_id, "thread-1")
            assert row["status"] == "interrupted"

            messages = (
                await graph.aget_state({"configurable": {"thread_id": "thread-1"}})
            ).values.get("messages", [])
            texts = [message.content for message in messages if isinstance(message, AIMessage)]
            assert texts.count("analysis before tool\n") == 1, (
                "the committed copy keeps its whitespace; the settle-time "
                "persist must not append a second copy"
            )
            assert "analysis before tool" not in texts, (
                "a whitespace-trimmed duplicate of already-committed text must not be appended"
            )


async def test_cancel_mid_stream_persists_each_rounds_partial_text(tmp_path, monkeypatch):
    import socket

    import uvicorn

    runtime, probe_dir = _hanging_tool_runtime(tmp_path, monkeypatch)
    # Two rounds stream the identical "Checking..." and pause mid-model; each
    # cancel persists that round's partial. The first round's persisted
    # message must not swallow the second round's identical text — the old
    # no-id text dedupe treated round two's buffer as already committed — and
    # the follow-up model context keeps both partials. Real HTTP (uvicorn) is
    # required: the ASGI transport buffers whole responses, so mid-stream
    # reads and the concurrent cancel POST cannot be expressed with it.
    round1_reached, round1_release = asyncio.Event(), asyncio.Event()
    round2_reached, round2_release = asyncio.Event(), asyncio.Event()
    model = PausedStreamModel(
        responses=[
            AIMessage(content="Checking..."),
            AIMessage(content="Checking..."),
            AIMessage(content="all done"),
        ],
        gates=[
            (round1_reached, round1_release),
            (round2_reached, round2_release),
        ],
    )
    app = create_app(runtime, model=model)
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)
        listener.setblocking(False)
        port = listener.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(app, log_config=None, access_log=False, timeout_graceful_shutdown=2)
        )
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(15):
                while not server.started:
                    await asyncio.sleep(0.01)
            graph = (await app.state.agents.get("thread-1", create=True))[1].graph
            timeout = httpx.Timeout(60)

            async def wait_session_idle():
                # The busy lock frees in the response's background task, one
                # await after the client saw EOF; serialize the rounds on it.
                for _ in range(200):
                    if not app.state.conversation_busy:
                        return
                    await asyncio.sleep(0.05)
                raise AssertionError("session stayed busy between rounds")

            async def cancelled_round(stream_client, api, prompt):
                await wait_session_idle()
                body = query(prompt)
                cancelled = False
                async with stream_client.stream("POST", "/api/v1/runs", json=body) as response:
                    async for line in response.aiter_lines():
                        if not line.startswith("data: "):
                            continue
                        event = json.loads(line[6:])
                        if event.get("type") == "TEXT_MESSAGE_CONTENT" and not cancelled:
                            # The first half of the paused model's text is on
                            # the wire, so the server's partial buffer is
                            # non-empty; cancel now, then read to the terminal.
                            cancelled = True
                            result = await api.post(f"/api/v1/runs/{body['runId']}/cancel")
                            assert result.status_code == 204
                        if event.get("type") == "RUN_ERROR":
                            assert event.get("code") == "CANCELLED"
                assert cancelled, "the paused model must have streamed before the cancel"
                restored = (await api.get("/api/v1/sessions/thread-1")).json()["data"]
                assert restored["status"] == "interrupted"

            async def partial_messages():
                return [
                    message
                    for message in (
                        await graph.aget_state({"configurable": {"thread_id": "thread-1"}})
                    ).values.get("messages", [])
                    if isinstance(message, AIMessage)
                    and message.additional_kwargs.get("dataagent_interrupted_partial")
                ]

            async with (
                httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{port}", timeout=timeout
                ) as stream_client,
                httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=timeout) as api,
            ):
                await cancelled_round(stream_client, api, "question-1")
                round1_release.set()
                partials = await partial_messages()
                assert [message.content for message in partials] == ["Checki"], (
                    "the buffered prefix (half the paused model's text) is persisted"
                )
                assert partials[0].id, "the persisted copy keeps its streaming message id"

                await cancelled_round(stream_client, api, "question-2")
                round2_release.set()
                partials = await partial_messages()
                assert [message.content for message in partials] == [
                    "Checki",
                    "Checki",
                ], (
                    "the second round's identical partial must survive the "
                    "first round's persisted copy"
                )
                assert partials[0].id != partials[1].id

                follow = await asyncio.wait_for(
                    api.post("/api/v1/runs", json=query("question-3")), 15
                )
                assert follow.status_code == 200
                events = [
                    json.loads(line[6:])
                    for line in follow.text.splitlines()
                    if line.startswith("data: ")
                ]
                assert events[-1]["type"] == "RUN_FINISHED"
                seen = [message.content for message in model.requests[-1]]
                assert seen.count("Checki") == 2, (
                    "both interrupted partials stay in the next round's model input"
                )
        finally:
            round1_release.set()
            round2_release.set()
            (probe_dir / "release").write_text("go")
            server.should_exit = True
            await asyncio.wait_for(task, 15)


async def test_cancel_between_text_end_and_commit_keeps_the_completed_text(tmp_path, monkeypatch):
    import socket

    import uvicorn

    runtime, probe_dir = _hanging_tool_runtime(tmp_path, monkeypatch)
    # TEXT_MESSAGE_END goes out at on_chat_model_end, inside the model node;
    # the message becomes durable only when the node's superstep commits. The
    # gate swallows exactly that checkpoint write, so the cancel below lands
    # with the text seen by the client but not yet in the checkpoint. The
    # checkpoint is matched by content, not by call order: superstep checkpoint
    # writes are background tasks, so an earlier write (e.g. the initial input
    # checkpoint) can still execute after the model has streamed.
    gate = {"swallowed": False}

    model = StreamingScriptedModel(
        responses=[
            AIMessage(
                content="completed answer",
                tool_calls=[
                    {
                        "name": "hang__slow_probe",
                        "args": {"x": "probe"},
                        "id": "call-1",
                        "type": "tool_call",
                    }
                ],
            ),
            AIMessage(content="continued"),
        ]
    )
    app = create_app(runtime, model=model)
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)
        listener.setblocking(False)
        port = listener.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(app, log_config=None, access_log=False, timeout_graceful_shutdown=2)
        )
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            # Generous startup budget: a loaded test run can exceed 5s here.
            async with asyncio.timeout(15):
                while not server.started:
                    await asyncio.sleep(0.01)
            saver = app.state.checkpointer
            original_writes = saver.aput_writes
            body = query("question-1")

            async def swallow_model_text_write(config, writes, *args, **kwargs):
                # The model's message lands in checkpoint storage through this
                # task-write call (the checkpoint blob itself carries no
                # messages). Swallow exactly the live run's write carrying the
                # completed text: matched by content AND by the run's metadata,
                # because the settle-time persist writes the same message with
                # a bare config, and background-write scheduling can execute
                # either order — content alone cannot tell them apart.
                entries = writes if isinstance(writes, list) else []
                meta = (config or {}).get("metadata") or {}
                from_live_run = meta.get("dataagent_root_run_id") == body["runId"]
                carries_text = any(
                    isinstance(entry, tuple)
                    and entry[0] == "messages"
                    and isinstance(entry[1], list)
                    and any(
                        getattr(message, "content", None) == "completed answer"
                        for message in entry[1]
                    )
                    for entry in entries
                )
                if from_live_run and carries_text and not gate["swallowed"]:
                    gate["swallowed"] = True
                    return None
                return await original_writes(config, writes, *args, **kwargs)

            saver.aput_writes = swallow_model_text_write
            # The settle (persist + checkpoint write) runs before the stream
            # closes; under a loaded test run that can exceed httpx's default
            # 5s read timeout, so keep the stream read generous.
            timeout = httpx.Timeout(60)
            async with (
                httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{port}", timeout=timeout
                ) as stream_client,
                httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=timeout) as api,
            ):
                cancelled = False
                streamed_message_id = None
                async with stream_client.stream("POST", "/api/v1/runs", json=body) as response:
                    async for line in response.aiter_lines():
                        if not line.startswith("data: "):
                            continue
                        event = json.loads(line[6:])
                        if event.get("type") == "TEXT_MESSAGE_START":
                            streamed_message_id = event.get("messageId")
                        if not cancelled and event.get("type") == "TEXT_MESSAGE_END":
                            cancelled = True
                            assert (
                                await api.post(
                                    f"/api/v1/runs/{body['runId']}/cancel",
                                    json={"reason": "user-requested"},
                                )
                            ).status_code == 204
                assert cancelled
                (probe_dir / "release").write_text("go")
                restored = (await api.get("/api/v1/sessions/thread-1")).json()["data"]
                assert restored["status"] == "interrupted"
                contents = [message.get("content") for message in restored["messages"]]
                assert contents.count("completed answer") == 1, (
                    "the client saw the completed text; the settle-time persist "
                    "must keep it despite the missing superstep commit"
                )
                # The surviving copy is the persisted one, not a natural
                # superstep commit: the write may have been swallowed OR simply
                # cancelled before it ran, so verify the mechanism through the
                # persist flag instead of the swallow gate's own state.
                opened = await app.state.agents.get("thread-1", create=False)
                graph = opened[1].graph
                messages = (
                    await graph.aget_state({"configurable": {"thread_id": "thread-1"}})
                ).values.get("messages", [])
                completed = [
                    message
                    for message in messages
                    if getattr(message, "content", None) == "completed answer"
                ]
                assert len(completed) == 1
                assert (
                    completed[0].additional_kwargs.get("dataagent_interrupted_partial") is True
                ), (
                    "the message must come from the interrupt persist, not the "
                    "cancelled superstep commit"
                )
                assert completed[0].id == streamed_message_id, (
                    "the persisted copy keeps the stream's message id so the "
                    "next run and the client recognize it"
                )
                follow = await asyncio.wait_for(api.post("/api/v1/runs", json=query("next")), 15)
                events = [
                    json.loads(line[6:])
                    for line in follow.text.splitlines()
                    if line.startswith("data: ")
                ]
                assert events[-1]["type"] == "RUN_FINISHED"
                seen = [message.content for message in model.requests[-1]]
                assert "completed answer" in seen and "next" in seen
        finally:
            (probe_dir / "release").write_text("go")
            server.should_exit = True
            # Graceful shutdown of a loaded run can exceed the 5s default.
            await asyncio.wait_for(task, 15)


async def test_disconnect_right_after_the_cancelled_terminal_keeps_partial_text(
    tmp_path, monkeypatch
):
    import socket

    import uvicorn

    runtime, probe_dir = _hanging_tool_runtime(tmp_path, monkeypatch)
    # A client that closes the stream the moment it reads the CANCELLED
    # terminal must not lose the interrupt results: the persist and the
    # checkpoint settle complete before the terminal is emitted, so a
    # terminal-triggered disconnect (which cancels the stream task) cannot
    # cancel the save. The superstep write is swallowed so the persist is the
    # only thing that could keep the text.
    gate = {"swallowed": False}

    model = StreamingScriptedModel(
        responses=[
            AIMessage(
                content="completed answer",
                tool_calls=[
                    {
                        "name": "hang__slow_probe",
                        "args": {"x": "probe"},
                        "id": "call-1",
                        "type": "tool_call",
                    }
                ],
            ),
            AIMessage(content="continued"),
        ]
    )
    app = create_app(runtime, model=model)
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)
        listener.setblocking(False)
        port = listener.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(app, log_config=None, access_log=False, timeout_graceful_shutdown=2)
        )
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(15):
                while not server.started:
                    await asyncio.sleep(0.01)
            saver = app.state.checkpointer
            original_writes = saver.aput_writes
            body = query("question-1")

            async def swallow_model_text_write(config, writes, *args, **kwargs):
                entries = writes if isinstance(writes, list) else []
                meta = (config or {}).get("metadata") or {}
                from_live_run = meta.get("dataagent_root_run_id") == body["runId"]
                carries_text = any(
                    isinstance(entry, tuple)
                    and entry[0] == "messages"
                    and isinstance(entry[1], list)
                    and any(
                        getattr(message, "content", None) == "completed answer"
                        for message in entry[1]
                    )
                    for entry in entries
                )
                if from_live_run and carries_text and not gate["swallowed"]:
                    gate["swallowed"] = True
                    return None
                return await original_writes(config, writes, *args, **kwargs)

            saver.aput_writes = swallow_model_text_write
            timeout = httpx.Timeout(60)
            async with (
                httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{port}", timeout=timeout
                ) as stream_client,
                httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=timeout) as api,
            ):
                cancelled = False
                async with stream_client.stream("POST", "/api/v1/runs", json=body) as response:
                    async for line in response.aiter_lines():
                        if not line.startswith("data: "):
                            continue
                        event = json.loads(line[6:])
                        if not cancelled and event.get("type") == "TEXT_MESSAGE_END":
                            cancelled = True
                            assert (
                                await api.post(
                                    f"/api/v1/runs/{body['runId']}/cancel",
                                    json={"reason": "user-requested"},
                                )
                            ).status_code == 204
                        if event.get("type") == "RUN_ERROR":
                            assert event.get("code") == "CANCELLED"
                            # Close the connection at the terminal instead of
                            # reading to EOF: the terminal is the last thing
                            # this client wants.
                            break
                assert cancelled
                (probe_dir / "release").write_text("go")
                # The settle completed before the terminal; allow for the
                # background response cleanup anyway.
                restored = None
                for _ in range(100):
                    restored = (await api.get("/api/v1/sessions/thread-1")).json()["data"]
                    if any(
                        message.get("content") == "completed answer"
                        for message in restored["messages"]
                    ):
                        break
                    await asyncio.sleep(0.05)
                assert restored is not None and any(
                    message.get("content") == "completed answer" for message in restored["messages"]
                ), "the disconnect at the terminal must not lose the persisted text"
                contents = [message.get("content") for message in restored["messages"]]
                assert contents.count("completed answer") == 1
        finally:
            (probe_dir / "release").write_text("go")
            server.should_exit = True
            await asyncio.wait_for(task, 15)


async def test_disconnect_right_after_the_cancel_204_keeps_the_cancelled_code(
    tmp_path, monkeypatch
):
    import socket

    import uvicorn

    runtime, probe_dir = _hanging_tool_runtime(tmp_path, monkeypatch)
    # The TUI aborts its SSE stream as soon as the cancel POST returns 204.
    # That task cancellation skips the _RunCancelled branch (which labels the
    # turn CANCELLED); the finally-persist must recover the marker from the
    # still-set cancel event, or the session reads as a plain disconnect.
    round1_reached, round1_release = asyncio.Event(), asyncio.Event()
    model = PausedStreamModel(
        responses=[
            AIMessage(content="partial text"),
            AIMessage(content="continued"),
        ],
        gates=[(round1_reached, round1_release)],
    )
    app = create_app(runtime, model=model)
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)
        listener.setblocking(False)
        port = listener.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(app, log_config=None, access_log=False, timeout_graceful_shutdown=2)
        )
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(15):
                while not server.started:
                    await asyncio.sleep(0.01)
            timeout = httpx.Timeout(60)
            async with (
                httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=timeout) as api,
            ):
                body = query("question-1")
                # Open the SSE stream on a raw task; cancel via the API, then
                # drop the connection immediately (204 received, stream not
                # read to EOF) — mirroring stopActiveRun's abort.
                stream_task = asyncio.create_task(_drain_stream(port, body))
                await asyncio.wait_for(round1_reached.wait(), 15)
                assert (
                    await api.post(
                        f"/api/v1/runs/{body['runId']}/cancel",
                        json={"reason": "user-requested"},
                    )
                ).status_code == 204
                stream_task.cancel()
                await asyncio.gather(stream_task, return_exceptions=True)
                round1_release.set()

                row = await app.state.sessions.get(runtime.paths.user_id, "thread-1")
                for _ in range(100):
                    if row["status"] != "running":
                        break
                    await asyncio.sleep(0.05)
                    row = await app.state.sessions.get(runtime.paths.user_id, "thread-1")
                assert row["status"] == "interrupted"
                assert row["last_error_code"] == "CANCELLED", (
                    "a disconnect right after the 204 must keep the explicit-"
                    "cancel marker, not read as a plain disconnect"
                )
                restored = (await api.get("/api/v1/sessions/thread-1")).json()["data"]
                assert "interrupted. Partial results were kept" in (restored["notice"] or "")
        finally:
            round1_release.set()
            (probe_dir / "release").write_text("go")
            server.should_exit = True
            await asyncio.wait_for(task, 15)


async def _drain_stream(port: int, body: dict) -> None:
    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{port}", timeout=httpx.Timeout(60)
    ) as stream_client:
        async with stream_client.stream("POST", "/api/v1/runs", json=body) as response:
            async for _ in response.aiter_lines():
                pass
