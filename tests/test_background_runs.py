"""Browser runs are owned by Runtime and replayed without re-executing tools."""

import asyncio

from conftest import ScriptedModel
from langchain_core.messages import AIMessage
from test_api import client_for, query, sse, terminal


async def test_background_replay_is_idempotent_and_survives_restart(runtime):
    body = query("hello", background=True)
    model = ScriptedModel(responses=[AIMessage(content="only once")])
    async with client_for(runtime, model) as (client, _):
        result = await client.post("/api/v1/runs", json=body)
        assert terminal(sse(result)) == ["RUN_FINISHED"]
        assert "id: 1" in result.text
        assert terminal(sse(await client.post("/api/v1/runs", json=body))) == ["RUN_FINISHED"]
        assert model.cursor == 1
        different = {**body, "messages": query("different")["messages"]}
        assert (await client.post("/api/v1/runs", json=different)).status_code == 409
        run = (await client.get("/api/v1/runs/" + body["runId"])).json()["data"]
        assert run["status"] == "completed"
        frames = await client.get("/api/v1/runs/" + body["runId"] + "/events?after=1")
        assert "id: 1\n" not in frames.text
        assert terminal(sse(frames)) == ["RUN_FINISHED"]
    async with client_for(runtime, ScriptedModel(responses=[])) as (client, _):
        assert terminal(sse(await client.post("/api/v1/runs", json=body))) == ["RUN_FINISHED"]


async def test_disconnecting_subscriber_does_not_cancel_producer(runtime):
    # Exercise the actual producer and subscriber separately: ASGITransport buffers
    # a response and cannot simulate an in-flight socket disconnect.
    from dataagent.server.app import QueryInput

    async with client_for(runtime, ScriptedModel(responses=[])) as (_, app):
        streams = app.state.run_streams
        gate = asyncio.Event()
        released = asyncio.Event()

        async def events():
            yield 'data: {"type":"RUN_STARTED"}\n\n'
            await gate.wait()
            yield 'data: {"type":"RUN_FINISHED"}\n\n'

        body = QueryInput(**query(background=True))
        await streams.start(
            body,
            runtime.paths.user_id,
            None,
            events(),
            lambda: release(released),
        )
        response = await streams.response(body.run_id, runtime.paths.user_id, None)
        await anext(response.body_iterator)
        await response.body_iterator.aclose()
        assert not released.is_set()
        assert (await streams.row(body.run_id, runtime.paths.user_id, None))["status"] == "running"
        gate.set()
        await asyncio.wait_for(released.wait(), 2)
        response = await streams.response(body.run_id, runtime.paths.user_id, None)
        output = "".join([chunk async for chunk in response.body_iterator])
        assert "RUN_FINISHED" in output


async def release(event):
    event.set()


async def test_real_socket_disconnect_parallel_sessions_resume_and_cancel(runtime):
    import json
    import socket

    import httpx
    import uvicorn
    from langchain_core.messages import AIMessageChunk
    from langchain_core.outputs import ChatGenerationChunk

    from dataagent.server.app import create_app

    gates = {name: asyncio.Event() for name in ("first", "second", "stop")}
    calls = []

    class WaitingStream(ScriptedModel):
        async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
            question = messages[-1].content
            calls.append(question)
            yield ChatGenerationChunk(message=AIMessageChunk(content="partial " + question))
            await gates[question].wait()
            yield ChatGenerationChunk(message=AIMessageChunk(content=" complete"))

    app = create_app(runtime, model=WaitingStream(responses=[]))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(5)
        listener.setblocking(False)
        server = uvicorn.Server(
            uvicorn.Config(app, log_config=None, access_log=False, timeout_graceful_shutdown=2)
        )
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    await asyncio.sleep(0.01)
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{listener.getsockname()[1]}", timeout=10
            ) as client:
                bodies = {name: query(name, thread=name, background=True) for name in gates}
                cursors = {}
                for name, body in bodies.items():
                    cursor = 0
                    async with client.stream("POST", "/api/v1/runs", json=body) as response:
                        assert response.status_code == 200
                        async for line in response.aiter_lines():
                            if line.startswith("id:"):
                                cursor = int(line[3:])
                            if "partial " + name in line:
                                break
                    cursors[name] = cursor
                assert calls == list(gates)
                for name, body in bodies.items():
                    status = (await client.get("/api/v1/runs/" + body["runId"])).json()["data"][
                        "status"
                    ]
                    assert status == "running"
                # Editing or a second task in the same busy session must be rejected.
                assert (
                    await client.post(
                        "/api/v1/runs",
                        json=query(
                            "blocked",
                            thread="first",
                            background=True,
                            editMessageId=bodies["first"]["messages"][0]["id"],
                        ),
                    )
                ).status_code == 409
                gates["second"].set()
                second = await client.get(
                    f"/api/v1/runs/{bodies['second']['runId']}/events",
                    params={"after": cursors["second"]},
                )
                assert terminal(sse(second)) == ["RUN_FINISHED"]
                assert not any(e.get("delta") == "partial second" for e in sse(second))
                assert (
                    await client.post(f"/api/v1/runs/{bodies['stop']['runId']}/cancel")
                ).status_code == 204
                stopped = await client.get(f"/api/v1/runs/{bodies['stop']['runId']}/events")
                assert any(e.get("code") == "CANCELLED" for e in sse(stopped))
                assert (await client.get(f"/api/v1/runs/{bodies['stop']['runId']}")).json()["data"][
                    "status"
                ] == "cancelled"
                gates["first"].set()
                # Same POST after disconnection subscribes; it cannot call the model again.
                again = await client.post("/api/v1/runs", json=bodies["first"])
                assert terminal(sse(again)) == ["RUN_FINISHED"]
                assert calls == list(gates)
                saved = (await client.get("/api/v1/sessions/first")).json()["data"]["messages"]
                assert saved[-1]["content"] == "partial first complete"
                assert len(saved) == 2
                frames = [
                    int(line[3:]) for line in again.text.splitlines() if line.startswith("id:")
                ]
                assert frames == list(range(1, len(frames) + 1))
                assert all(
                    json.loads(line[5:])
                    for line in again.text.splitlines()
                    if line.startswith("data:")
                )
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, 10)


async def test_replay_window_and_owner_checks(runtime, monkeypatch):
    import pytest
    from fastapi import HTTPException

    from dataagent.server import run_streams
    from dataagent.server.app import QueryInput

    monkeypatch.setattr(run_streams, "MAX_EVENTS", 2)
    async with client_for(runtime, ScriptedModel(responses=[])) as (_, app):
        streams = app.state.run_streams
        done = asyncio.Event()

        async def events():
            for i in range(5):
                yield 'data: {"type":"CUSTOM","name":"tick","value":' + str(i) + "}\n\n"
            yield 'data: {"type":"RUN_FINISHED"}\n\n'

        body = QueryInput(**query(background=True))
        await streams.start(body, runtime.paths.user_id, None, events(), lambda: release(done))
        await asyncio.wait_for(done.wait(), 5)
        with pytest.raises(HTTPException) as error:
            await streams.response(body.run_id, runtime.paths.user_id, None, 0)
        assert error.value.status_code == 410
        with pytest.raises(HTTPException) as error:
            await streams.response(body.run_id, "another-user", None, 4)
        assert error.value.status_code == 404
        response = await streams.response(body.run_id, runtime.paths.user_id, None, 4)
        assert "RUN_FINISHED" in "".join([part async for part in response.body_iterator])


async def test_background_human_feedback_resume_and_download(runtime, common_plugin):
    from conftest import call
    from test_api_hitl import enable_hitl, pending_event

    enable_hitl(common_plugin)
    model = ScriptedModel(
        responses=[
            call(
                "request_human_feedback",
                {"question": "选择地区", "options": ["华东", "华南"]},
                "ask",
            ),
            AIMessage(content="已选择华东"),
        ]
    )
    async with client_for(runtime, model) as (client, _):
        events = sse(await client.post("/api/v1/runs", json=query(background=True)))
        assert events[-1]["metadata"]["status"] == "waiting_for_input"
        item = pending_event(events)[0]
        response = await client.post(
            "/api/v1/runs",
            json=query(background=True, messages=[], answers={item["interruptId"]: "华东"}),
        )
        assert sse(response)[-1]["metadata"]["status"] == "completed"
        detail = (await client.get("/api/v1/sessions/thread-1")).json()["data"]
        assert not detail["pendingInteractions"]
        root = runtime.paths.for_session("thread-1").outputs
        (root / "报告.md").write_text("# 华东销售额\n300")
        download = await client.get(
            "/api/v1/sessions/thread-1/outputs/download", params={"path": "报告.md"}
        )
        assert download.status_code == 200 and download.text == "# 华东销售额\n300"
        assert "attachment" in download.headers["content-disposition"]


async def test_title_failure_does_not_create_a_conversation(runtime, monkeypatch):
    import importlib

    module = importlib.import_module("dataagent.server.app")

    async def title(*args):
        return "销售额汇总"

    monkeypatch.setattr(module, "summarize_session_title", title)
    async with client_for(runtime, ScriptedModel(responses=[])) as (client, _):
        result = await client.post("/api/v1/session-title", json={"question": "按地区汇总销售额"})
        assert result.json()["data"]["title"] == "销售额汇总"

        async def unavailable(*args):
            raise RuntimeError("provider failure with private details")

        monkeypatch.setattr(module, "summarize_session_title", unavailable)
        result = await client.post("/api/v1/session-title", json={"question": "分析"})
        assert result.status_code == 503 and "private details" not in result.text
        assert (await client.get("/api/v1/sessions")).json()["data"]["sessions"] == []


async def test_shutdown_marks_detached_run_interrupted_and_keeps_history(runtime):
    from langchain_core.messages import AIMessageChunk
    from langchain_core.outputs import ChatGenerationChunk

    from dataagent.server.app import QueryInput

    entered = asyncio.Event()

    class WaitingModel(ScriptedModel):
        async def _astream(self, messages, **kwargs):
            yield ChatGenerationChunk(message=AIMessageChunk(content="partial"))
            entered.set()
            await asyncio.Event().wait()

    # Start via the route endpoint to avoid ASGITransport buffering until completion.
    body = query(background=True)
    async with client_for(runtime, WaitingModel(responses=[])) as (_, app):
        route = next(
            r
            for r in app.routes
            if getattr(r, "path", None) == "/api/v1/runs" and "POST" in r.methods
        )
        await route.endpoint(QueryInput(**body), None)
        await asyncio.wait_for(entered.wait(), 5)
    async with client_for(runtime, ScriptedModel(responses=[])) as (client, _):
        assert (await client.get("/api/v1/runs/" + body["runId"])).json()["data"][
            "status"
        ] == "interrupted"
        replay = await client.get("/api/v1/runs/" + body["runId"] + "/events")
        assert any(e.get("code") == "RUNTIME_RESTARTED" for e in sse(replay))
        detail = (await client.get("/api/v1/sessions/thread-1")).json()["data"]
        assert detail["messages"][0]["content"] == "hello"
