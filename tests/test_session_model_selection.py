import json
from dataclasses import replace

import pytest
from conftest import ScriptedModel, call
from langchain_core.messages import AIMessage
from test_api import client_for, query, sse
from test_api_hitl import enable_hitl, pending_event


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


@pytest.mark.parametrize(
    "reply_choices", [{}, {"modelAlias": "primary", "extensionSelection": {"plugins": []}}]
)
async def test_hitl_reply_keeps_paused_choices(runtime, common_plugin, reply_choices):
    enable_hitl(common_plugin)
    runtime = choices(runtime)
    model = ScriptedModel(
        responses=[
            call("request_human_feedback", {"question": "Which ID?"}, "ask"),
            AIMessage(content="Resumed"),
            AIMessage(content="Next turn"),
        ]
    )
    selection = {"plugins": ["common"], "skills": []}
    first = query(background=True, modelAlias="other", extensionSelection=selection)
    async with client_for(runtime, model) as (client, app):
        events = sse(await client.post("/api/v1/runs", json=first))
        (pending,) = pending_event(events)
        assert events[-1]["metadata"]["status"] == "waiting_for_input"
        reply = query(
            background=True,
            resumeRunId=first["runId"],
            messages=[],
            answers={pending["interruptId"]: "user_id"},
            **reply_choices,
        )
        events = sse(await client.post("/api/v1/runs", json=reply))
        assert events[-1]["metadata"]["status"] == "completed"

        # An identical retry replays the run. Different request choices still
        # conflict with the run ID even though they do not select the resume graph.
        assert sse(await client.post("/api/v1/runs", json=reply)) == events
        assert (
            await client.post("/api/v1/runs", json={**reply, "modelAlias": "other"})
        ).status_code == 409
        assert (await client.get("/api/v1/sessions/thread-1")).json()["data"]["model"] == (
            "second-model"
        )
        saved = await app.state.sessions.choice(runtime.paths.user_id, "thread-1")
        assert saved["model_alias"] == "other"
        assert json.loads(saved["selection"]) == selection

        next_question = query(modelAlias="primary", extensionSelection={"plugins": []})
        events = sse(await client.post("/api/v1/runs", json=next_question))
        assert events[-1]["metadata"]["status"] == "completed"
        assert (await client.get("/api/v1/sessions/thread-1")).json()["data"]["model"] == (
            runtime.model_name
        )
        assert "request_human_feedback" not in model.tool_schemas[-1]
