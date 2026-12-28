import json
from dataclasses import replace

import pytest
from conftest import ScriptedModel, call
from langchain_core.messages import AIMessage
from test_a2a_server import message, rpc, task_of
from test_api import client_for, query, sse
from test_api_hitl import enable_hitl, history_event, pending_event

from dataagent.bootstrap.startup import refresh_extensions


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


async def test_a2a_followup_records_default_choices_with_new_turn(runtime, monkeypatch):
    runtime = choices(runtime)
    model = ScriptedModel(responses=[AIMessage(content="one"), AIMessage(content="two")])
    async with client_for(runtime, model) as (client, app):
        payload = query(modelAlias="other", extensionSelection={"plugins": [], "skills": []})
        assert sse(await client.post("/api/v1/runs", json=payload))[-1]["type"] == "RUN_FINISHED"
        url = "/api/v1/sessions/thread-1"
        first = (await client.get(url)).json()["data"]
        assert first["model"] == "second-model"
        sessions = app.state.sessions
        key = (runtime.paths.user_id, "thread-1")
        previous = await sessions.choice(*key)
        assert json.loads(previous["selection"]) == payload["extensionSelection"]

        async def fail_choice(*args):
            raise RuntimeError("choice write failed")

        with monkeypatch.context() as patch:
            patch.setattr(sessions, "save_choice", fail_choice)
            failed = task_of(await rpc(client, message("not accepted", "thread-1")))
            assert failed["status"]["state"] == "TASK_STATE_FAILED"
        assert await sessions.choice(*key) == previous
        assert (await sessions.get(*key))["last_run_id"] == first["lastRunId"]
        assert (await sessions.get(*key))["status"] == "completed"

        followup = task_of(await rpc(client, message("follow up", "thread-1")))
        assert followup["status"]["state"] == "TASK_STATE_COMPLETED"
        detail = (await client.get(url)).json()["data"]
        assert detail["lastRunId"] != first["lastRunId"]
        assert detail["messages"][-1]["content"] == "two"
        assert detail["model"] == runtime.model_name
        assert await sessions.choice(*key) == {"model_alias": None, "selection": None}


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
    runtime = refresh_extensions(runtime)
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
        history = history_event(events)
        assert [item["answer"] for item in history] == ["user_id"]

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
        detail = (await client.get("/api/v1/sessions/thread-1")).json()["data"]
        assert detail["model"] == runtime.model_name
        assert "request_human_feedback" not in model.tool_schemas[-1]
        assert history_event(events) == detail["hitlHistory"] == history


async def test_policy_history_survives_turn_without_hitl_and_restart(runtime, common_plugin):
    params = {"question": "Approve test-secret?", "options": ["Yes", "No"]}
    enable_hitl(common_plugin, policies=[{"id": "review", "at": "before_model", "params": params}])
    runtime = refresh_extensions(runtime)
    model = ScriptedModel(responses=[AIMessage(content="Reviewed"), AIMessage(content="Next")])
    url = "/api/v1/sessions/thread-1"
    async with client_for(runtime, model) as (client, _):
        first = query()
        (pending,) = pending_event(sse(await client.post("/api/v1/runs", json=first)))
        reply = query(
            messages=[], resumeRunId=first["runId"], answers={pending["interruptId"]: "Yes"}
        )
        history = history_event(sse(await client.post("/api/v1/runs", json=reply)))
        (record,) = history
        assert record["at"] == "before_model"
        assert record["question"] == "Approve [REDACTED]?"
        assert record["answer"] == "Yes"

        next_turn = query("next", extensionSelection={"plugins": []})
        events = sse(await client.post("/api/v1/runs", json=next_turn))
        assert events[-1]["metadata"]["status"] == "completed"
        assert pending_event(events) == []
        assert history_event(events) == history
        assert (await client.get(url)).json()["data"]["hitlHistory"] == history

    async with client_for(runtime, model) as (client, _):
        detail = (await client.get(url)).json()["data"]
        assert detail["hitlHistory"] == history
        assert detail["pendingInteractions"] == []


async def test_unavailable_historical_model_does_not_block_reading_checkpoint(runtime):
    model = ScriptedModel(responses=[AIMessage(content="saved answer")])
    async with client_for(choices(runtime), model) as (client, _):
        response = await client.post("/api/v1/runs", json=query(modelAlias="other"))
        assert sse(response)[-1]["type"] == "RUN_FINISHED"

    async with client_for(runtime, ScriptedModel(responses=[AIMessage(content="next answer")])) as (
        client,
        _,
    ):
        detail = (await client.get("/api/v1/sessions/thread-1")).json()["data"]
        assert [m["content"] for m in detail["messages"]] == ["hello", "saved answer"]
        assert "unavailable" in detail["notice"]
        assert detail["editableMessageId"] is None
        assert (
            sse(await client.post("/api/v1/runs", json=query("new question")))[-1]["type"]
            == "RUN_FINISHED"
        )


async def test_unavailable_historical_model_preserves_hitl_history(runtime, common_plugin):
    enable_hitl(common_plugin)
    runtime = refresh_extensions(runtime)
    model = ScriptedModel(
        responses=[
            call("request_human_feedback", {"question": "Which ID?"}, "ask"),
            AIMessage(content="done"),
        ]
    )
    url = "/api/v1/sessions/thread-1"
    async with client_for(choices(runtime), model) as (client, _):
        first = query(modelAlias="other")
        (pending,) = pending_event(sse(await client.post("/api/v1/runs", json=first)))
        reply = query(messages=[], answers={pending["interruptId"]: "user_id"})
        events = sse(await client.post("/api/v1/runs", json=reply))
        assert events[-1]["metadata"]["status"] == "completed"
        before = (await client.get(url)).json()["data"]
        assert before["hitlHistory"][0]["answer"] == "user_id"

    async with client_for(runtime, model) as (client, _):
        restored = (await client.get(url)).json()["data"]
        assert "unavailable" in restored["notice"]
        assert restored["hitlHistory"] == before["hitlHistory"]
        assert restored["messages"] == before["messages"]


async def test_secondary_model_public_name_and_context_profile(runtime, monkeypatch):
    from dataagent.assembly import context

    runtime = choices(runtime)
    models = {
        **runtime.settings.models,
        "other": runtime.settings.models["other"].model_copy(update={"name": "$env{PUBLIC_ALT}"}),
    }
    runtime = replace(
        runtime,
        settings=runtime.settings.model_copy(update={"models": models}),
        model_environment={"PUBLIC_ALT": "gpt-4o"},
    )
    monkeypatch.setenv("DATAAGENT_PUBLIC_MODEL_ENV", "PUBLIC_ALT")
    primary = ScriptedModel(responses=[AIMessage(content="primary response")])
    secondary = ScriptedModel(responses=[AIMessage(content="secondary response")])
    monkeypatch.setattr(
        context, "build_model", lambda runtime, name: {"primary": primary, "other": secondary}[name]
    )
    async with client_for(runtime, None) as (client, _):
        result = await client.post("/api/v1/runs", json=query(modelAlias="other"))
        assert sse(result)[-1]["type"] == "RUN_FINISHED"
        assert (primary.cursor, secondary.cursor) == (0, 1)
        detail = (await client.get("/api/v1/sessions/thread-1")).json()["data"]
        assert detail["messages"][-1]["content"] == "secondary response"
        assert detail["model"] == "gpt-4o"
        assert detail["contextWindow"]["maxInputTokens"] == 128000
        monkeypatch.delenv("DATAAGENT_PUBLIC_MODEL_ENV")
        private = (await client.get("/api/v1/sessions/thread-1")).json()["data"]
        assert private["model"] == "other"
