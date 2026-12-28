"""Main-based rebuild: reload identity, independent admission and committed reads."""

import asyncio
import json
import sqlite3
from hashlib import sha256

import pytest
import yaml
from test_multi_agent_api import automatic_yaml, create_native, host, message

from dataagent.server.run_streams import RunStreams
from dataagent.server.sessions import Sessions


@pytest.fixture(autouse=True)
def model_environment(monkeypatch):
    monkeypatch.setenv("TEST_MODEL_KEY", "offline-test")


@pytest.mark.parametrize("changed", [False, True])
async def test_legacy_load_requires_original_build_digest_and_keeps_binding(tmp_path, changed):
    home = tmp_path / "home"
    async with host(home) as client:
        agent = await create_native(client)
        headers = {"X-Agent-Id": agent}
        response = await client.post("/api/v1/runs", json=message("preserved"), headers=headers)
        assert '"RUN_FINISHED"' in response.text
        previous = (await client.get("/api/v1/sessions/preserved", headers=headers)).json()["data"]
    path = home / "instances" / agent / "config.yaml"
    original = path.read_text()
    document = yaml.safe_load(original)
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":"))
    fingerprint = sha256(canonical.encode()).hexdigest()
    with sqlite3.connect(home / "runtime/multi-agent/sessions.sqlite") as db:
        db.execute("UPDATE agent_instances SET digest=NULL WHERE agent_id=?", (agent,))
    if changed:
        path.write_text(automatic_yaml(dataagent={"model": "primary", "name": "changed"}))
    async with host(home, replies=0) as client:
        route = f"/api/v1/agents/{agent}/load"
        assert (await client.post(route)).status_code == 409
        assert (
            await client.post(route, json={"expectedConfigDigest": "0" * 64})
        ).status_code == 409
        loaded = await client.post(route, json={"expectedConfigDigest": fingerprint})
        assert loaded.status_code == (409 if changed else 200), loaded.text
        if changed:
            path.write_text(original)
            assert (
                await client.post(route, json={"expectedConfigDigest": fingerprint})
            ).status_code == 200
        current = (await client.get("/api/v1/sessions/preserved", headers=headers)).json()["data"]
        assert current["messages"] == previous["messages"]
        assert (await client.get("/api/v1/agents")).json()["data"]["agents"][0]["agentId"] == agent
    # Confirmation is persisted: a second restart needs no migration body.
    async with host(home, replies=0) as client:
        assert (await client.post(route)).status_code == 200


async def test_automatic_instance_rejects_changed_configuration_on_reload(tmp_path):
    home = tmp_path / "home"
    async with host(home) as client:
        agent = await create_native(client)
    path = home / "instances" / agent / "config.yaml"
    original = path.read_text()
    path.write_text(original + "\nserver: {run_timeout_seconds: 99}\n")
    async with host(home, replies=0) as client:
        assert (await client.post(f"/api/v1/agents/{agent}/load")).status_code == 409
        path.write_text(original)
        assert (await client.post(f"/api/v1/agents/{agent}/load")).status_code == 200


async def test_admission_is_per_run_and_cancellation_does_not_leak_locks(tmp_path):
    async with Sessions(tmp_path / "sessions.db") as sessions:
        streams = await RunStreams(sessions).open()
        entered = asyncio.Event()

        async def duplicate():
            async with streams.admission("slow"):
                entered.set()

        async with streams.admission("slow"):
            waiting = asyncio.create_task(duplicate())
            await asyncio.sleep(0.01)
            async with asyncio.timeout(1), streams.admission("independent"):
                assert not entered.is_set()
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
        assert streams._admissions == {}
        await duplicate()
        assert entered.is_set()
        assert streams._admissions == {}


async def test_session_snapshot_never_observes_uncommitted_turn(tmp_path):
    async with Sessions(tmp_path / "sessions.db") as sessions:
        reading = None
        with pytest.raises(RuntimeError):
            async with sessions.transaction():
                await sessions.start("user", "thread", "run", "hello")
                assert await sessions.get("user", "thread")
                reading = asyncio.create_task(sessions.get("user", "thread"))
                await asyncio.sleep(0.02)
                assert not reading.done()
                raise RuntimeError("rollback")
        assert await asyncio.wait_for(reading, 1) is None


async def test_background_feedback_checks_origin_before_resuming(runtime, common_plugin):
    from conftest import ScriptedModel, call
    from langchain_core.messages import AIMessage
    from test_api import client_for, query, sse
    from test_api_hitl import enable_hitl, pending_event

    from dataagent.bootstrap.startup import refresh_extensions

    enable_hitl(common_plugin)
    runtime = refresh_extensions(runtime)
    model = ScriptedModel(
        responses=[
            call(
                "request_human_feedback", {"question": "选择", "options": ["同意", "拒绝"]}, "ask"
            ),
            AIMessage(content="已确认"),
        ]
    )
    async with client_for(runtime, model) as (client, _):
        first = query(background=True)
        events = sse(await client.post("/api/v1/runs", json=first))
        item = pending_event(events)[0]
        body = query(background=True, messages=[], answers={item["interruptId"]: "同意"})
        assert (await client.post("/api/v1/runs", json=body)).status_code == 422
        assert (
            await client.post("/api/v1/runs", json={**body, "resumeRunId": "stale-run"})
        ).status_code == 409
        detail = (await client.get("/api/v1/sessions/thread-1")).json()["data"]
        assert detail["pendingInteractions"]
        accepted = await client.post("/api/v1/runs", json={**body, "resumeRunId": first["runId"]})
        assert sse(accepted)[-1]["metadata"]["status"] == "completed"


async def test_disconnect_during_admission_commit_still_starts_producer(runtime, monkeypatch):
    from conftest import ScriptedModel
    from langchain_core.messages import AIMessage
    from test_api import client_for, query

    async with client_for(runtime, ScriptedModel(responses=[AIMessage(content="finished")])) as (
        client,
        app,
    ):
        committed = asyncio.Event()
        proceed = asyncio.Event()
        original = app.state.sessions.db.commit

        async def delayed_commit():
            await original()
            committed.set()
            await proceed.wait()

        monkeypatch.setattr(app.state.sessions.db, "commit", delayed_commit)
        body = query(background=True)
        request = asyncio.create_task(client.post("/api/v1/runs", json=body))
        await asyncio.wait_for(committed.wait(), 5)
        request.cancel()
        proceed.set()
        with pytest.raises(asyncio.CancelledError):
            await request
        async with asyncio.timeout(5):
            while True:
                status = (await client.get("/api/v1/runs/" + body["runId"])).json()["data"][
                    "status"
                ]
                if status != "running":
                    break
                await asyncio.sleep(0.01)
        assert status == "completed"
        detail = (await client.get("/api/v1/sessions/thread-1")).json()["data"]
        assert detail["messages"][-1]["content"] == "finished"


async def test_session_snapshot_identifies_run_and_rejects_mixed_turns(runtime, monkeypatch):
    from conftest import ScriptedModel
    from langchain_core.messages import AIMessage
    from test_api import client_for, query

    import dataagent.server.app as module

    async with client_for(runtime, ScriptedModel(responses=[AIMessage(content="answer")])) as (
        client,
        app,
    ):
        body = query()
        assert (await client.post("/api/v1/runs", json=body)).status_code == 200
        snapshot = (await client.get("/api/v1/sessions/thread-1")).json()["data"]
        assert snapshot["lastRunId"] == body["runId"]
        assert snapshot["messages"][-1]["content"] == "answer"
        original = module.load_session_checkpoint

        async def advancing(*args, **kwargs):
            result = await original(*args, **kwargs)
            await app.state.sessions.start(runtime.paths.user_id, "thread-1", "newer", "next")
            return result

        monkeypatch.setattr(module, "load_session_checkpoint", advancing)
        assert (await client.get("/api/v1/sessions/thread-1")).status_code == 409
