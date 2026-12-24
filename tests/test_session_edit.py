"""Editing the latest question uses server-owned checkpoints in the same session."""

from conftest import ScriptedModel
from langchain_core.messages import AIMessage
from test_api import client_for, query, sse, terminal


async def test_edit_latest_keeps_prior_context_and_survives_restart(runtime):
    model = ScriptedModel(
        responses=[AIMessage(content=x) for x in ["one", "obsolete", "replacement"]]
    )
    async with client_for(runtime, model) as (client, _):
        first, last = query("first"), query("second")
        for body in (first, last):
            assert terminal(sse(await client.post("/api/v1/runs", json=body))) == ["RUN_FINISHED"]
        assert (await client.get("/api/v1/sessions/thread-1")).json()["data"][
            "editableMessageId"
        ] == last["messages"][0]["id"]
        edit = query("corrected", editMessageId=last["messages"][0]["id"])
        assert terminal(sse(await client.post("/api/v1/runs", json=edit))) == ["RUN_FINISHED"]
        messages = (await client.get("/api/v1/sessions/thread-1")).json()["data"]["messages"]
        assert [m["content"] for m in messages] == ["first", "one", "corrected", "replacement"]
        assert len((await client.get("/api/v1/sessions")).json()["data"]["sessions"]) == 1
        rejected = await client.post(
            "/api/v1/runs", json=query("bad", editMessageId=first["messages"][0]["id"])
        )
        assert rejected.status_code == 409
    async with client_for(
        runtime, ScriptedModel(responses=[AIMessage(content="after restart")])
    ) as (client, _):
        response = await client.post(
            "/api/v1/runs", json=query("revised again", editMessageId=edit["messages"][0]["id"])
        )
        assert terminal(sse(response)) == ["RUN_FINISHED"]
        messages = (await client.get("/api/v1/sessions/thread-1")).json()["data"]["messages"]
        assert [m["content"] for m in messages] == [
            "first",
            "one",
            "revised again",
            "after restart",
        ]


async def test_edit_first_question_removes_old_answer(runtime):
    async with client_for(
        runtime, ScriptedModel(responses=[AIMessage(content="old"), AIMessage(content="new")])
    ) as (client, _):
        first = query("original")
        sse(await client.post("/api/v1/runs", json=first))
        result = await client.post(
            "/api/v1/runs", json=query("replacement", editMessageId=first["messages"][0]["id"])
        )
        assert terminal(sse(result)) == ["RUN_FINISHED"]
        messages = (await client.get("/api/v1/sessions/thread-1")).json()["data"]["messages"]
        assert [m["content"] for m in messages] == ["replacement", "new"]
