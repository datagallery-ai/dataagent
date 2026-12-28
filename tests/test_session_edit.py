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


async def test_edit_uses_submitted_question_instead_of_internal_human_messages(runtime):
    from langchain_core.messages import HumanMessage

    model = ScriptedModel(responses=[AIMessage(content="old"), AIMessage(content="revised")])
    async with client_for(runtime, model) as (client, app):
        first = query("original")
        assert terminal(sse(await client.post("/api/v1/runs", json=first))) == ["RUN_FINISHED"]
        user, thread = runtime.paths.user_id, first["threadId"]
        (_, agent, _) = await app.state.agents.get(thread, create=False)
        checkpoint = await agent.graph.aupdate_state(
            {"configurable": {"thread_id": thread}},
            {"messages": [HumanMessage(content="Internal reminder")]},
        )
        await app.state.sessions.finish(
            user, thread, "completed", checkpoint["configurable"]["checkpoint_id"]
        )

        detail = (await client.get("/api/v1/sessions/" + thread)).json()["data"]
        original_id = first["messages"][0]["id"]
        assert detail["messages"][-1]["content"] == "Internal reminder"
        assert detail["editableMessageId"] == original_id
        edit = query("new question", editMessageId=original_id)
        reused = {**edit, "messages": [{**edit["messages"][0], "id": original_id}]}
        assert (await client.post("/api/v1/runs", json=reused)).status_code == 409
        assert terminal(sse(await client.post("/api/v1/runs", json=edit))) == ["RUN_FINISHED"]
        assert (
            await client.post("/api/v1/runs", json=query("stale", editMessageId=original_id))
        ).status_code == 409
        recycled = query(
            "recycled", messages=[{"id": original_id, "role": "user", "content": "recycled"}]
        )
        assert (await client.post("/api/v1/runs", json=recycled)).status_code == 409
        assert model.cursor == 2


async def test_edit_refuses_to_reuse_persistent_task_context(runtime):
    # Fixture uses an inert manifest with the same plugin identity. This verifies
    # the admission boundary without running the real business-context hooks.
    from dataclasses import replace

    from plugin_fixtures import bind_test_plugins

    from dataagent.bootstrap.discovery import ExtensionLocations

    plugins = runtime.paths.home / "plugins"
    de_agent = plugins / "de-agent"
    de_agent.mkdir()
    (de_agent / ".plugin.yaml").write_text("schema_version: 3\nid: de-agent\n")
    settings = runtime.settings.model_copy(
        update={"plugins": runtime.settings.plugins.model_copy(update={"enabled": ("de-agent",)})}
    )
    candidate = replace(
        runtime, settings=settings, extensions=ExtensionLocations(plugin_roots=(de_agent,))
    )
    model = ScriptedModel(responses=[AIMessage(content="old")])
    async with client_for(bind_test_plugins(candidate), model) as (client, _):
        first = query("original")
        response = await client.post("/api/v1/runs", json=first)
        assert terminal(sse(response)) == ["RUN_FINISHED"], response.text
        detail = (await client.get("/api/v1/sessions/thread-1")).json()["data"]
        assert detail["editableMessageId"] is None
        replacement = query(
            "new", editMessageId=first["messages"][0]["id"], extensionSelection={"plugins": []}
        )
        rejected = await client.post("/api/v1/runs", json=replacement)
        assert rejected.status_code == 409
        assert "business context" in rejected.text
        assert model.cursor == 1
