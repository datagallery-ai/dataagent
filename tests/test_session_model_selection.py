from dataclasses import replace

from conftest import ScriptedModel
from langchain_core.messages import AIMessage
from test_api import client_for, query, sse


def choices(runtime):
    primary = runtime.settings.models[runtime.settings.dataagent.model]
    models = {
        **runtime.settings.models,
        "other": primary.model_copy(update={"name": "second-model"}),
    }
    return replace(runtime, settings=runtime.settings.model_copy(update={"models": models}))


async def test_selected_model_is_applied_and_survives_history_read(runtime):
    runtime = choices(runtime)
    model = ScriptedModel(responses=[AIMessage(content="one"), AIMessage(content="two")])
    async with client_for(runtime, model) as (client, app):
        first = await client.post("/api/v1/runs", json=query(modelAlias="other"))
        assert sse(first)[-1]["type"] == "RUN_FINISHED"
        detail = (await client.get("/api/v1/sessions/thread-1")).json()["data"]
        assert detail["model"] == "second-model"
        assert app.state.agents.runtime.settings.dataagent.model != "other"
        second = await client.post("/api/v1/runs", json=query("new", "thread-2"))
        assert sse(second)[-1]["type"] == "RUN_FINISHED"
        detail = (await client.get("/api/v1/sessions/thread-2")).json()["data"]
        assert detail["model"] == runtime.model_name
        assert (await client.get("/api/v1/sessions/thread-1")).json()["data"][
            "model"
        ] == "second-model"


async def test_unknown_model_is_rejected_without_binding_or_session(runtime):
    async with client_for(runtime, ScriptedModel(responses=[])) as (client, app):
        response = await client.post("/api/v1/runs", json=query(modelAlias="undeclared"))
        assert response.status_code == 409
        assert await app.state.sessions.get(runtime.paths.user_id, "thread-1") is None
        assert await app.state.sessions.choice(runtime.paths.user_id, "thread-1") == {}
        assert await app.state.agents.get("thread-1", create=False) is None


async def test_selected_model_participates_in_idempotency(runtime):
    runtime = choices(runtime)
    async with client_for(runtime, ScriptedModel(responses=[AIMessage(content="ok")])) as (
        client,
        _,
    ):
        body = query(background=True, modelAlias="other")
        assert (await client.post("/api/v1/runs", json=body)).status_code == 200
        assert (await client.post("/api/v1/runs", json=body)).status_code == 200
        assert (
            await client.post("/api/v1/runs", json={**body, "modelAlias": "primary"})
        ).status_code == 409
