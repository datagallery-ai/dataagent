"""Failures at the persistence and replay boundaries of browser-owned runs."""

import asyncio
import sqlite3
from dataclasses import replace

import pytest
from conftest import ScriptedModel
from fastapi import HTTPException
from langchain_core.messages import AIMessage
from test_api import client_for, query, sse, terminal

from dataagent.server import run_streams
from dataagent.server.app import QueryInput
from dataagent.server.run_streams import RunStreams, _Terminal
from dataagent.server.sessions import Sessions


async def test_terminal_frame_and_statuses_roll_back_and_recover_together(tmp_path, monkeypatch):
    path = tmp_path / "sessions.sqlite"
    async with Sessions(path) as sessions:
        streams = await RunStreams(sessions).open()
        body = QueryInput(**query(background=True))
        run = body.run_id
        await sessions.start("owner", body.thread_id, run, "question")
        await streams.register(body, "owner", None)
        result = _Terminal(
            "completed", (1, 'data: {"type":"RUN_FINISHED"}\n\n', 0), checkpoint="final"
        )

        async def fail():
            raise sqlite3.OperationalError("injected terminal commit failure")

        with monkeypatch.context() as fault:
            fault.setattr(sessions.db, "commit", fail)
            with pytest.raises(sqlite3.OperationalError):
                await streams._commit_terminal(run, result)
        assert await sessions.committed_rows("SELECT data FROM browser_events") == []
        assert (await streams.row(run, "owner", None))["status"] == "running"
        previous = await sessions.get("owner", body.thread_id)
        assert previous["status"] == "running"
        assert previous["last_checkpoint_id"] is None

        await streams._commit_terminal(run, result)
    async with Sessions(path) as restarted:
        streams = await RunStreams(restarted).open()
        assert (await streams.row(run, "owner", None))["status"] == "completed"
        saved = await restarted.get("owner", body.thread_id)
        assert (saved["status"], saved["last_checkpoint_id"]) == ("completed", "final")
        response = await streams.response(run, "owner", None)
        assert [frame async for frame in response.body_iterator] == ["id: 1\n" + result.frame[1]]


@pytest.mark.parametrize("first_background", [True, False])
async def test_foreground_and_background_cannot_share_a_run_id(runtime, first_background):
    model = ScriptedModel(responses=[AIMessage(content="one")])
    async with client_for(runtime, model) as (client, _):
        first = query(thread="first", background=first_background)
        assert terminal(sse(await client.post("/api/v1/runs", json=first))) == ["RUN_FINISHED"]
        second = query(thread="second", runId=first["runId"], background=not first_background)
        assert (await client.post("/api/v1/runs", json=second)).status_code == 409
        assert model.cursor == 1


@pytest.mark.parametrize("status", ["completed", "interrupted"])
async def test_replay_window_expires_while_subscribed_and_for_new_readers(
    tmp_path, monkeypatch, status
):
    monkeypatch.setattr(run_streams, "MAX_FINISHED_RUNS", 1)
    async with Sessions(tmp_path / "sessions.sqlite") as sessions:
        streams = await RunStreams(sessions).open()
        for key in ["old", "new"]:
            await streams.register(QueryInput(**query(runId=key, background=True)), "owner", None)
        async with sessions.transaction() as db:
            for seq in range(1, 152):
                await streams._write_frame(
                    db, "old", (seq, 'data: {"type":"TEXT_MESSAGE_CONTENT"}\n\n', 0)
                )
        await streams.persist_terminal("old", status)
        replay = (await streams.response("old", "owner", None)).body_iterator
        for seq in range(1, 129):
            assert (await anext(replay)).startswith(f"id: {seq}\n")
        await streams.persist_terminal("new", "completed")
        remaining = [chunk async for chunk in replay]
        assert len(remaining) == 1 and "EVENT_WINDOW_EXPIRED" in remaining[0]
        for cursor in [0, 128]:
            with pytest.raises(HTTPException) as error:
                await streams.response("old", "owner", None, cursor)
            assert error.value.status_code == 410
        with pytest.raises(HTTPException) as error:
            await streams.response("old", "owner", None, 152)
        assert error.value.status_code == 409


async def test_timeout_during_event_write_preserves_timeout_semantics(runtime, monkeypatch):
    settings = runtime.settings.model_copy(
        update={"server": runtime.settings.server.model_copy(update={"run_timeout_seconds": 2})}
    )
    async with client_for(
        replace(runtime, settings=settings), ScriptedModel(responses=[AIMessage(content="answer")])
    ) as (client, app):
        db = app.state.sessions.db
        execute = db.execute
        writes = []

        async def persist_after_deadline(sql, params):
            await asyncio.sleep(2.1)
            writes.append(params[1])
            return await execute(sql, params)

        def delay_one_frame(sql, parameters=()):
            if sql == "INSERT INTO browser_events VALUES (?,?,?)" and parameters[1] == 2:
                return persist_after_deadline(sql, parameters)
            return execute(sql, parameters)

        monkeypatch.setattr(db, "execute", delay_one_frame)
        body = query(background=True)
        result = await asyncio.wait_for(client.post("/api/v1/runs", json=body), 8)
        assert [event.get("code") for event in sse(result) if event["type"] == "RUN_ERROR"] == [
            "TIMEOUT"
        ]
        assert writes == [2]
        run = (await client.get("/api/v1/runs/" + body["runId"])).json()["data"]
        assert run["status"] == "error"
        session = await app.state.sessions.get(runtime.paths.user_id, body["threadId"])
        assert (session["status"], session["last_error_code"]) == ("error", "TIMEOUT")


async def test_cancellation_fallback_repairs_the_session_with_its_own_enum(tmp_path):
    async with Sessions(tmp_path / "sessions.sqlite") as sessions:
        streams = await RunStreams(sessions).open()
        body = QueryInput(**query(background=True))
        await sessions.start("owner", body.thread_id, body.run_id, "question")
        await streams.register(body, "owner", None)
        await streams.persist_terminal(body.run_id, "cancelled")
        saved = await sessions.get("owner", body.thread_id)
        assert (saved["status"], saved["last_error_code"]) == ("interrupted", "CANCELLED")
        assert (await streams.row(body.run_id, "owner", None))["status"] == "cancelled"
