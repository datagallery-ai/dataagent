"""Failure-injection regressions for durable browser admission and replay."""

import asyncio
import sqlite3

import anyio
import pytest
from conftest import ScriptedModel
from langchain_core.messages import AIMessage
from test_api import client_for, query, sse

from dataagent.bootstrap.paths import _sqlite_write_lock, async_sqlite_write_lock
from dataagent.server.app import QueryInput
from dataagent.server.run_streams import RunStreams
from dataagent.server.sessions import Sessions


async def test_cancelled_anyio_lock_waiter_never_acquires_abandoned_lock(tmp_path):
    path = tmp_path / "sessions.db"
    lock = _sqlite_write_lock(path)
    lock.acquire()
    started = asyncio.Event()

    async def waiter():
        started.set()
        async with async_sqlite_write_lock(path):
            pytest.fail("cancelled waiter entered")

    async with anyio.create_task_group() as group:
        group.start_soon(waiter)
        await started.wait()
        await asyncio.sleep(0.03)
        group.cancel_scope.cancel()
    lock.release()
    await asyncio.sleep(0.03)
    assert lock.acquire(False)
    lock.release()
    async with async_sqlite_write_lock(path):
        pass


async def test_admission_failure_rolls_back_every_record_and_same_id_can_retry(
    runtime, monkeypatch
):
    body = query("first", background=True)
    async with client_for(runtime, ScriptedModel(responses=[AIMessage(content="ok")])) as (
        client,
        app,
    ):
        sessions = app.state.sessions
        original = sessions.save_turn_origin

        async def fail(*args):
            raise sqlite3.OperationalError("injected origin failure")

        monkeypatch.setattr(sessions, "save_turn_origin", fail)
        with pytest.raises(sqlite3.OperationalError):
            await client.post("/api/v1/runs", json=body)
        assert await sessions.get(runtime.paths.user_id, body["threadId"]) is None
        for table in ("submitted_runs", "turn_origins", "browser_runs"):
            assert (await sessions.committed_rows(f"SELECT COUNT(*) FROM {table}"))[0][0] == 0
        monkeypatch.setattr(sessions, "save_turn_origin", original)
        response = await client.post("/api/v1/runs", json=body)
        assert response.status_code == 200
        assert any(e["type"] == "RUN_FINISHED" for e in sse(response))


async def test_reader_waits_for_commit_and_never_observes_rolled_back_terminal(tmp_path):
    async with Sessions(tmp_path / "sessions.db") as sessions:
        streams = await RunStreams(sessions).open()
        body = QueryInput(**query(background=True))
        await streams.register(body, "user", None)
        read = None
        with pytest.raises(sqlite3.OperationalError):
            async with sessions.transaction():
                await sessions.db.execute(
                    "INSERT INTO browser_events VALUES(?,?,?)",
                    (body.run_id, 1, 'data: {"type":"RUN_FINISHED"}\n\n'),
                )
                read = asyncio.create_task(
                    sessions.committed_rows("SELECT data FROM browser_events")
                )
                await asyncio.sleep(0.03)
                assert not read.done()
                raise sqlite3.OperationalError("commit failed")
        assert await asyncio.wait_for(read, 1) == []


async def test_replay_retention_uses_completion_order(tmp_path, monkeypatch):
    import dataagent.server.run_streams as module

    monkeypatch.setattr(module, "MAX_FINISHED_RUNS", 1)
    async with Sessions(tmp_path / "sessions.db") as sessions:
        streams = await RunStreams(sessions).open()
        for name in ("long", "short"):
            body = QueryInput(**query(runId=name, threadId=name, background=True))
            await streams.register(body, "user", None)
            async with sessions.transaction():
                await sessions.db.execute(
                    "INSERT INTO browser_events VALUES(?,?,?)",
                    (name, 1, 'data: {"type":"RUN_FINISHED"}\n\n'),
                )
        await streams.persist_terminal("short", "completed")
        await streams.persist_terminal("long", "completed")
        rows = await sessions.committed_rows("SELECT run FROM browser_events")
        assert [row[0] for row in rows] == ["long"]
        assert (await streams.response("long", "user", None)).status_code == 200


async def test_unicode_line_separators_are_text_not_sse_frame_boundaries(runtime):
    model = ScriptedModel(responses=[AIMessage(content="a\u2028b\u2029c")])
    async with client_for(runtime, model) as (client, _):
        body = query("unicode", background=True)
        response = await client.post("/api/v1/runs", json=body)
        assert response.status_code == 200
        status = (await client.get("/api/v1/runs/" + body["runId"])).json()["data"]["status"]
        assert status == "completed"
        assert "RUN_INTERRUPTED" not in response.text


def test_digest_is_recursive_object_order_independent_but_value_sensitive():
    body = query(answers={"a": "yes", "b": "no"}, messages=[])
    left = QueryInput(**body)
    right = QueryInput(**{**body, "answers": {"b": "no", "a": "yes"}})
    changed = QueryInput(**{**body, "answers": {"b": "yes", "a": "yes"}})
    assert RunStreams.digest(left) == RunStreams.digest(right)
    assert RunStreams.digest(left) != RunStreams.digest(changed)


async def test_nonexistent_edit_leaves_no_binding(runtime):
    async with client_for(runtime, ScriptedModel(responses=[])) as (client, app):
        result = await client.post(
            "/api/v1/runs", json=query(editMessageId="missing", background=True)
        )
        assert result.status_code == 409
        assert await app.state.sessions.binding_agent(runtime.paths.user_id, "thread-1") is None
        assert await app.state.sessions.get(runtime.paths.user_id, "thread-1") is None


async def test_long_message_id_can_be_edited(runtime):
    model = ScriptedModel(responses=[AIMessage(content="first"), AIMessage(content="second")])
    async with client_for(runtime, model) as (client, _):
        body = query("original", background=True)
        body["messages"][0]["id"] = "m" * 129
        assert (await client.post("/api/v1/runs", json=body)).status_code == 200
        detail = (await client.get("/api/v1/sessions/thread-1")).json()["data"]
        assert detail["editableMessageId"] == "m" * 129
        result = await client.post(
            "/api/v1/runs",
            json=query("edited", runId="edit", editMessageId="m" * 129, background=True),
        )
        assert result.status_code == 200, result.text


async def test_model_catalog_resolves_all_public_names_and_rejects_secret(tmp_path, monkeypatch):
    import httpx

    from dataagent.server.app import create_runtime_app

    monkeypatch.setenv("LLM_MODEL", "public-primary")
    monkeypatch.setenv("PUBLIC_SECONDARY", "public-secondary")
    monkeypatch.setenv("PRIVATE_TEST_SECRET", "do-not-return-this")
    monkeypatch.setenv("DATAAGENT_PUBLIC_MODEL_ENV", "PUBLIC_SECONDARY")
    app = create_runtime_app(host_home=tmp_path / "home")
    text = "models:\n  primary: {name: '$env{LLM_MODEL}'}\n  secondary: {name: '$env{PUBLIC_SECONDARY}'}\n"
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            result = await client.post("/api/v1/runtime/resolve-models", json={"yaml": text})
            assert result.status_code == 200
            assert [m["name"] for m in result.json()["data"]["models"]] == [
                "public-primary",
                "public-secondary",
            ]
            bad = await client.post(
                "/api/v1/runtime/resolve-models",
                json={"yaml": text.replace("PUBLIC_SECONDARY", "PRIVATE_TEST_SECRET")},
            )
            assert bad.status_code == 422
            assert "do-not-return-this" not in bad.text


async def test_model_catalog_uses_only_declared_models_and_returns_422_for_bad_section(
    tmp_path, monkeypatch
):
    from test_multi_agent_api import host

    monkeypatch.delenv("LLM_MODEL", raising=False)
    yaml = "dataagent:\n  model: fast\nmodels:\n  fast: {name: local-fast}\n"
    async with host(tmp_path / "home") as client:
        path = "/api/v1/runtime/resolve-models"
        expected = {
            "selected": "fast",
            "models": [{"id": "fast", "name": "local-fast"}],
            "modelSelectable": True,
            "compiledEntry": None,
        }
        first = await client.post(path, json={"yaml": yaml})
        assert first.json()["data"] == expected
        monkeypatch.setenv("LLM_MODEL", "unused-template-name")
        assert (await client.post(path, json={"yaml": yaml})).json()["data"] == expected
        for invalid in ["null", "[]", "wrong"]:
            result = await client.post(
                path,
                json={"yaml": yaml.replace("dataagent:\n  model: fast", f"dataagent: {invalid}")},
            )
            assert result.status_code == 422


async def test_compiled_model_choice_is_rejected_at_admission(tmp_path, monkeypatch):
    from test_multi_agent_api import MODELS, config, host, message

    monkeypatch.setenv("TEST_MODEL_KEY", "local-test")
    home = tmp_path / "home"
    # Declarative compiled fixture echoes without contacting an LLM.
    package = home / "plugins" / "worker"
    package.mkdir(parents=True)
    (package / ".plugin.yaml").write_text("id: worker\nsubagents: [worker.yaml]\n")
    (package / "worker.yaml").write_text(
        "kind: compiled\nname: worker\ndescription: Offline workflow\nentrypoint: worker.py:build\n"
    )
    (package / "worker.py").write_text(
        "from langchain_core.messages import AIMessage\n"
        "from langgraph.graph import END, START, MessagesState, StateGraph\n"
        "def build(params, services):\n"
        "    graph = StateGraph(MessagesState)\n"
        "    graph.add_node('answer', lambda state: {'messages': [AIMessage(content='ok')]})\n"
        "    graph.add_edge(START, 'answer')\n"
        "    graph.add_edge('answer', END)\n"
        "    return graph.compile()\n"
    )
    yaml = config(
        "fixed",
        dataagent={"entry": "worker"},
        plugins={"enabled": ["worker"]},
        models={**MODELS, "secondary": {**MODELS["primary"], "name": "other"}},
    )
    async with host(home) as client:
        models = (await client.post("/api/v1/runtime/resolve-models", json={"yaml": yaml})).json()[
            "data"
        ]
        assert models["modelSelectable"] is False
        assert models["compiledEntry"] == "worker"
        created = await client.post(
            "/api/v1/agents", content=yaml, headers={"Content-Type": "application/yaml"}
        )
        assert created.status_code == 201, created.text
        headers = {"X-Agent-Id": "fixed"}
        for override in (
            {"modelAlias": "secondary"},
            {"modelAlias": "primary"},
            {"extensionSelection": {"plugins": []}},
            {"extensionSelection": {"plugins": ["worker"]}},
            {"extensionSelection": {"skills": []}},
            {"extensionSelection": {"skills": ["unused"]}},
        ):
            rejected = await client.post(
                "/api/v1/runs", json={**message("one"), **override}, headers=headers
            )
            assert rejected.status_code == 409
            assert "does not support changing" in rejected.text
        missing = await client.get("/api/v1/sessions/one", headers=headers)
        assert missing.status_code == 404
        accepted = await client.post("/api/v1/runs", json=message("one"), headers=headers)
        assert sse(accepted)[-1]["type"] == "RUN_FINISHED", accepted.text
