"""Session graph reuse and next-turn extension refresh through the real HTTP host."""

import asyncio
import json
from unittest.mock import AsyncMock, patch

from conftest import ScriptedModel, call
from langchain_core.messages import AIMessage, HumanMessage
from test_api import client_for, query, sse, terminal
from test_home_resources import skill
from test_launch import MODEL, config
from test_mcp import stdio
from test_multi_agent_api import YAML_HEADERS, host

from dataagent import LaunchOptions, prepare_runtime
from dataagent.host import extension_revision, refresh_extensions
from dataagent.server import agents


def home_config(runtime, value):
    """Patch the selected Home file. Models and untouched sections stay in that file."""
    path = runtime.paths.home / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    current = json.loads(path.read_text()) if path.is_file() else {}
    current.update(value)
    path.write_text(json.dumps(current))


async def ask(client, text="hello", thread="thread-1"):
    response = await client.post("/api/v1/runs", json=query(text, thread))
    assert terminal(sse(response)) == ["RUN_FINISHED"]
    return response


async def test_same_yaml_inherits_home_tools_and_skills_only_for_ordinary_agent(tmp_path):
    home = tmp_path / "home"
    source = config(
        home / "config.yaml",
        {
            **MODEL,
            "dataagent": {"entry": None},
            "server": {"host": "127.0.0.1", "port": 8790, "run_timeout_seconds": 60},
        },
    )
    installed = skill(home / "skills", "home-skill")
    mcp = config(home / ".mcp.yaml", {"mcpServers": {"calc": stdio()}})
    package = home / "plugins/worker"
    config(package / ".plugin.yaml", {"id": "worker", "system_prompt_file": "role.md"})
    (package / "role.md").write_text("Independent worker role.")
    add = "mcp__user__calc__add"
    model = ScriptedModel(responses=[AIMessage(content="ok")] * 4)
    async with client_for(prepare_runtime(LaunchOptions(config=source)), model) as (client, _):
        await ask(client)
        expected = (await client.get("/ready")).json()["data"]["conversation"]
        assert add in model.tool_schemas[0]
        assert "home-skill" in model.requests[0][0].text

    async with host(home, model=model) as client:
        response = await client.post(
            "/api/v1/agents", content=source.read_bytes(), headers=YAML_HEADERS
        )
        assert response.status_code == 201, response.text
        agent_id = response.json()["data"]["agentId"]
        client.headers["X-Agent-Id"] = agent_id
        observed = (await client.get("/ready")).json()["data"]["conversation"]
        for key in ("model", "plugins", "entry", "timeoutSeconds"):
            assert observed[key] == expected[key]
        await ask(client)
        assert model.tool_schemas[1] == model.tool_schemas[0]
        prompt = model.requests[1][0].text.replace(str(home / "instances" / agent_id), str(home))
        assert prompt == model.requests[0][0].text

        worker = config(
            tmp_path / "worker.yaml",
            {**MODEL, "dataagent": {"entry": "worker"}, "plugins": {"enabled": ["worker"]}},
        )
        response = await client.post(
            "/api/v1/agents", content=worker.read_bytes(), headers=YAML_HEADERS
        )
        assert response.status_code == 201, response.text
        client.headers["X-Agent-Id"] = response.json()["data"]["agentId"]
        await ask(client, thread="worker-thread")
        assert "Independent worker role." in model.requests[2][0].text
        assert "home-skill" not in model.requests[2][0].text
        assert add not in model.tool_schemas[2]

        installed.unlink()
        mcp.unlink()
        client.headers["X-Agent-Id"] = agent_id
        await ask(client, "after removal")
        assert "home-skill" not in model.requests[3][0].text
        assert add not in model.tool_schemas[3]


async def test_same_session_reuses_graph_and_history_other_sessions_do_not(runtime):
    model = ScriptedModel(responses=[AIMessage(content="done")] * 3)
    with patch.object(agents, "create_agent", wraps=agents.create_agent) as build:
        async with client_for(runtime, model) as (client, app):
            await ask(client, "first")
            await ask(client, "second")
            assert build.call_count == 1
            assert [m.content for m in model.requests[1] if isinstance(m, HumanMessage)] == [
                "first",
                "second",
            ]
            assert (await client.get("/api/v1/sessions/thread-1")).status_code == 200
            assert build.call_count == 1
            await ask(client, "isolated", "thread-2")
            assert build.call_count == 2
            assert len(app.state.agents.cache) == 2
            assert [m.content for m in model.requests[2] if isinstance(m, HumanMessage)] == [
                "isolated"
            ]


async def test_agent_assembly_does_not_need_another_write_lock(runtime):
    async with client_for(runtime, ScriptedModel(responses=[])) as (client, app):
        await asyncio.to_thread(runtime.paths.open_session, "new-task", create=True)
        # Keep another request's write reservation for the entire assembly.
        # The saved binding can be read without waiting for that request to commit.
        await app.state.sessions.db.execute("BEGIN IMMEDIATE")
        try:
            result = await asyncio.wait_for(app.state.agents.get("new-task", create=True), 2)
            assert result is not None
            assert (await client.get("/healthz")).status_code == 200
        finally:
            await app.state.sessions.db.rollback()


async def test_skill_install_and_remove_refresh_checkpointed_metadata(runtime):
    model = ScriptedModel(responses=[AIMessage(content="done")] * 3)
    with patch.object(agents, "create_agent", wraps=agents.create_agent) as build:
        async with client_for(runtime, model) as (client, app):
            await ask(client, "before installation")
            installed = skill(runtime.paths.home / "skills", "new-skill", "New skill evidence.")
            await ask(client, "after installation")
            assert "new-skill" in str(model.requests[1][0].content)
            installed.unlink()
            await ask(client, "after removal")
            assert "new-skill" not in str(model.requests[2][0].content)
            assert build.call_count == 3
            graph = next(iter(app.state.agents.cache.values()))
            state = await graph.graph.aget_state({"configurable": {"thread_id": "thread-1"}})
            assert len([m for m in state.values["messages"] if isinstance(m, HumanMessage)]) == 3
            assert state.values["extension_revision"] == app.state.agents.revision


async def test_register_then_edit_python_hook_without_restart(runtime, tmp_path):
    model = ScriptedModel(responses=[AIMessage(content="done")] * 3)
    output = tmp_path / "audit.txt"
    hook = runtime.paths.home / "hooks/audit.py"

    def source(marker):
        return (
            "from pathlib import Path\n"
            "def handle(state, runtime, *, params):\n"
            f"    with Path(params['output']).open('a') as stream: stream.write('{marker}')\n"
        )

    async with client_for(runtime, model) as (client, app):
        await ask(client)
        hook.parent.mkdir(parents=True)
        hook.write_text(source("A"))
        home_config(
            runtime,
            {
                "dataagent": {
                    "hooks": {
                        "before_agent": [
                            {
                                "entrypoint": "hooks/audit.py:handle",
                                "params": {"output": str(output)},
                            }
                        ]
                    }
                }
            },
        )
        await ask(client)
        hook.write_text(source("B"))  # Same-size, potentially same-second Python source edit.
        await ask(client)
        assert output.read_text() == "AB"


async def test_install_enabled_plugin_and_remove_its_tools(runtime):
    model = ScriptedModel(
        responses=[
            AIMessage(content="initial"),
            call("extra__ping", {}),
            AIMessage(content="installed"),
            AIMessage(content="removed"),
        ]
    )
    async with client_for(runtime, model) as (client, app):
        await ask(client)
        plugin = runtime.paths.home / "plugins/extra"
        plugin.mkdir(parents=True)
        (plugin / "tools.py").write_text(
            'def ping() -> str:\n    """Return plugin evidence."""\n    return "pong"\n'
        )
        (plugin / ".plugin.yaml").write_text(
            json.dumps(
                {
                    "id": "extra",
                    "tools": {"ping": {"entrypoint": "tools.py:ping"}},
                }
            )
        )
        home_config(runtime, {"plugins": {"enabled": ["common", "extra"]}})
        await ask(client)
        assert "extra__ping" in model.tool_schemas[-1]
        conversation = (await client.get("/healthz")).json()["data"]["conversation"]
        assert conversation["plugins"] == ["common", "extra"]
        home_config(runtime, {"plugins": {"enabled": ["common"]}})
        await ask(client)
        assert "extra__ping" not in model.tool_schemas[-1]


async def test_reload_failure_preserves_previous_session_and_retries_after_fix(runtime):
    model = ScriptedModel(responses=[AIMessage(content="done")] * 2)
    async with client_for(runtime, model) as (client, app):
        await ask(client)
        previous = app.state.agents.revision
        graph = next(iter(app.state.agents.cache.values()))
        home_config(runtime, {"plugins": {"enabled": ["missing-plugin"]}})
        response = await client.post("/api/v1/runs", json=query("rejected"))
        assert response.status_code == 500 and "Extension reload failed" in response.text
        assert app.state.agents.revision == previous
        assert next(iter(app.state.agents.cache.values())) is graph
        restored = (await client.get("/api/v1/sessions/thread-1")).json()["data"]
        assert restored["status"] == "completed"
        home_config(runtime, {"plugins": {"enabled": ["common"]}})
        await ask(client, "recovered")
        assert [m.content for m in model.requests[-1] if isinstance(m, HumanMessage)] == [
            "hello",
            "recovered",
        ]


async def test_selection_after_host_change_keeps_baseline_and_client_errors(
    runtime,
):
    model = ScriptedModel(
        responses=[
            AIMessage(content="initial"),
            AIMessage(content="selected"),
            AIMessage(content="baseline"),
        ]
    )
    async with client_for(runtime, model) as (client, app):
        await ask(client)
        skill(runtime.paths.home / "skills", "later")
        selected = await client.post(
            "/api/v1/runs",
            json=query(
                "selected",
                extensionSelection={"plugins": ["common"], "skills": ["later"]},
            ),
        )
        assert selected.status_code == 200, selected.text
        assert "later" in "\n".join(str(m.content) for m in model.requests[1])
        assert app.state.agents.runtime.settings.plugins.enabled == ("common",)
        assert str((runtime.paths.home / "skills").resolve()) in {
            path for path, _ in app.state.agents.runtime.extensions.skill_sources
        }

        skill(runtime.paths.home / "skills", "newer")
        bad = await client.post(
            "/api/v1/runs",
            json=query(
                "invalid",
                extensionSelection={"plugins": ["missing-plugin"]},
            ),
        )
        assert bad.status_code == 409
        assert "Extension reload failed" not in bad.text
        await ask(client, "baseline again")
        assert "newer" in "\n".join(str(m.content) for m in model.requests[2])


async def test_session_plugin_mcp_tools_do_not_change_host_or_other_sessions(tmp_path):
    home = tmp_path / "home"
    for pid in ("first", "second"):
        root = home / "plugins" / pid
        config(root / ".plugin.yaml", {"id": pid})
        config(root / ".mcp.yaml", {"mcpServers": {"calc": stdio()}})
    source = config(home / "config.yaml", {**MODEL, "plugins": {"enabled": ["first"]}})
    model = ScriptedModel(responses=[AIMessage(content="ok")] * 3)
    runtime = prepare_runtime(LaunchOptions(config=source))
    async with client_for(runtime, model) as (client, app):
        for index, choice in enumerate((["second"], [])):
            body = query("test", f"selected-{index}", extensionSelection={"plugins": choice})
            run = await client.post("/api/v1/runs", json=body)
            assert terminal(sse(run)) == ["RUN_FINISHED"], run.text
        await ask(client)
        assert app.state.agents.runtime.settings.plugins.enabled == ("first",)
    assert [
        [name for name in tools if name.startswith("mcp__") and name.endswith("__add")]
        for tools in model.tool_schemas
    ] == [["mcp__second__calc__add"], [], ["mcp__first__calc__add"]]


async def test_mcp_install_reuses_discovery_until_connection_changes(runtime):
    model = ScriptedModel(
        responses=[
            AIMessage(content="initial"),
            call("mcp__user__calc__add", {"a": 1, "b": 2}),
            AIMessage(content="three"),
            AIMessage(content="unchanged"),
            AIMessage(content="removed"),
        ]
    )
    discover = AsyncMock(wraps=agents.load_mcp_tools)
    async with client_for(runtime, model) as (client, app):
        with patch.object(agents, "load_mcp_tools", discover):
            await ask(client)
            discover.assert_not_awaited()
            path = runtime.paths.home / ".mcp.yaml"
            path.write_text(json.dumps({"mcpServers": {"calc": stdio()}}))
            await ask(client)
            assert discover.await_count == 1
            await ask(client)
            assert discover.await_count == 1
            path.write_text('{"mcpServers": {}}')
            await ask(client)
            assert discover.await_count == 2
            assert "mcp__user__calc__add" not in model.tool_schemas[-1]


async def test_explicit_env_file_is_preserved_and_host_settings_are_not_hot_changed(
    runtime, tmp_path
):
    selected = tmp_path / "selected.env"
    selected.write_text("MCP_TEST_TOKEN=first\n")
    runtime = prepare_runtime(
        LaunchOptions(config=runtime.report.configs[-1].path, env_file=selected)
    )
    model = ScriptedModel(responses=[AIMessage(content="done")] * 2)
    discover = AsyncMock(return_value=[])
    with patch.object(agents, "load_mcp_tools", discover):
        async with client_for(runtime, model) as (client, app):
            await ask(client)
            home_config(
                runtime,
                {"server": {"port": 9000, "run_timeout_seconds": 999}},
            )
            (runtime.paths.home / ".mcp.yaml").write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "remote": {
                                "type": "http",
                                "url": "https://example.invalid/mcp",
                                "headers": {"Authorization": "Bearer $env{MCP_TEST_TOKEN}"},
                            }
                        }
                    }
                )
            )
            selected.write_text("MCP_TEST_TOKEN=second\n")
            await ask(client)
            candidate = discover.call_args.args[0]
            assert (
                candidate.extensions.mcp_servers["mcp__user__remote"]["headers"]["Authorization"]
                == "Bearer second"
            )
            assert candidate.settings.server == runtime.settings.server
            assert candidate.paths.home == runtime.paths.home


async def test_active_run_keeps_graph_while_another_session_refreshes(runtime):
    entered, release = asyncio.Event(), asyncio.Event()

    class WaitingModel(ScriptedModel):
        async def _agenerate(self, messages, *args, **kwargs):
            if messages[-1].content == "hold":
                entered.set()
                await release.wait()
            return await super()._agenerate(messages, *args, **kwargs)

    model = WaitingModel(responses=[AIMessage(content="done")] * 2)
    async with client_for(runtime, model) as (client, app):
        running = asyncio.create_task(ask(client, "hold", "old"))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            skill(runtime.paths.home / "skills", "new-skill")
            await ask(client, "new run", "new")
            assert "new-skill" in str(model.requests[0][0].content)
            conflict = await client.post("/api/v1/runs", json=query(thread="old"))
            assert conflict.status_code == 409
        finally:
            release.set()
            await running
        assert "new-skill" not in str(model.requests[1][0].content)


async def test_cache_eviction_keeps_persisted_history(runtime):
    model = ScriptedModel(responses=[AIMessage(content="done")] * 3)
    with patch.object(agents, "create_agent", wraps=agents.create_agent) as build:
        async with client_for(runtime, model) as (client, app):
            app.state.agents.max_cached = 1
            await ask(client, "first", "one")
            await ask(client, "second", "two")
            await ask(client, "third", "one")
            assert len(app.state.agents.cache) == 1 and build.call_count == 3
            assert [m.content for m in model.requests[-1] if isinstance(m, HumanMessage)] == [
                "first",
                "third",
            ]


async def test_restart_refreshes_old_skill_metadata_without_losing_history(runtime):
    async with client_for(runtime, ScriptedModel(responses=[AIMessage(content="done")])) as (
        client,
        _,
    ):
        await ask(client, "before restart")
    skill(runtime.paths.home / "skills", "installed-while-stopped")
    refreshed = prepare_runtime(LaunchOptions(config=runtime.report.configs[-1].path))
    model = ScriptedModel(responses=[AIMessage(content="done")])
    async with client_for(refreshed, model) as (client, _):
        await ask(client, "after restart")
    assert "installed-while-stopped" in str(model.requests[0][0].content)
    assert [m.content for m in model.requests[0] if isinstance(m, HumanMessage)] == [
        "before restart",
        "after restart",
    ]


async def test_mcp_reload_failure_does_not_publish_tools_or_expose_new_credentials(runtime):
    model = ScriptedModel(responses=[AIMessage(content="done")])
    async with client_for(runtime, model) as (client, app):
        await ask(client)
        previous = app.state.agents.runtime
        tools = app.state.agents.mcp_tools
        (runtime.paths.home / ".mcp.yaml").write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "remote": {
                            "type": "http",
                            "url": "https://example.invalid/mcp",
                            "headers": {"Authorization": "synthetic-new-secret"},
                        }
                    }
                }
            )
        )
        with patch.object(
            agents, "load_mcp_tools", AsyncMock(side_effect=ValueError("bad synthetic-new-secret"))
        ):
            response = await client.post("/api/v1/runs", json=query("rejected"))
        assert response.status_code == 500 and "Extension reload failed" in response.text
        assert "synthetic-new-secret" not in response.text
        assert app.state.agents.runtime is previous
        assert app.state.agents.mcp_tools is tools


async def test_cancelling_reload_releases_preparation_lock_and_session_busy_flag(runtime):
    entered = asyncio.Event()

    async def wait_for_discovery(candidate):
        entered.set()
        await asyncio.Event().wait()

    model = ScriptedModel(responses=[AIMessage(content="done")] * 2)
    async with client_for(runtime, model) as (client, app):
        await ask(client)
        previous = app.state.agents.runtime
        path = runtime.paths.home / ".mcp.yaml"
        path.write_text(json.dumps({"mcpServers": {"calc": stdio()}}))
        with patch.object(agents, "load_mcp_tools", wait_for_discovery):
            request = asyncio.create_task(client.post("/api/v1/runs", json=query("cancelled")))
            try:
                await asyncio.wait_for(entered.wait(), 5)
            finally:
                request.cancel()
                await asyncio.gather(request, return_exceptions=True)
        assert app.state.agents.runtime is previous
        assert not app.state.agents.lock.locked()
        path.write_text('{"mcpServers": {}}')
        await ask(client, "recovered")
        assert [m.content for m in model.requests[-1] if isinstance(m, HumanMessage)] == [
            "hello",
            "recovered",
        ]


def _write_direct_entry(root):
    root.mkdir(parents=True)
    (root / "subagents").mkdir()
    (root / ".plugin.yaml").write_text(
        json.dumps(
            {
                "id": "direct",
                "subagents": ["subagents/direct.yaml"],
            }
        )
    )
    (root / "subagents" / "direct.yaml").write_text(
        json.dumps(
            {
                "kind": "compiled",
                "name": "direct",
                "description": "Refresh keeps this entry.",
                "entrypoint": "subagents/direct.py:build",
            }
        )
    )
    (root / "subagents" / "direct.py").write_text(
        "from langchain_core.messages import AIMessage\n"
        "from langchain_core.runnables import RunnableLambda\n"
        "def build(params, services):\n"
        "    return RunnableLambda(lambda state: {'messages': [AIMessage(content='from-entry')]})\n",
        encoding="utf-8",
    )


async def test_refresh_keeps_compiled_entry(runtime, tmp_path):
    _write_direct_entry(runtime.paths.home / "plugins" / "direct")
    home_config(runtime, {"plugins": {"enabled": ["direct"]}, "dataagent": {"entry": "direct"}})
    runtime = prepare_runtime(LaunchOptions(cwd=tmp_path))
    assert runtime.settings.dataagent.entry == "direct"
    model = ScriptedModel(responses=[])
    with patch.object(agents, "create_agent", wraps=agents.create_agent) as build:
        async with client_for(runtime, model) as (client, app):
            first = await client.post("/api/v1/runs", json=query("hello"))
            assert terminal(sse(first)) == ["RUN_FINISHED"] and "from-entry" in first.text
            home_config(
                runtime,
                {
                    "plugins": {"enabled": ["direct"]},
                    "dataagent": {"entry": "switched"},
                },
            )
            second = await client.post("/api/v1/runs", json=query("again"))
            assert terminal(sse(second)) == ["RUN_FINISHED"] and "from-entry" in second.text
            assert build.call_count == 2
            published = app.state.agents.runtime
            assert published.settings.dataagent.entry == "direct"
            graph = next(iter(app.state.agents.cache.values())).graph
            assert "direct" in graph.nodes and "model" not in graph.nodes
    assert refresh_extensions(published).settings.dataagent.entry == "direct"


def test_revision_ignores_business_outputs_and_bytecode(runtime):
    revision = extension_revision(runtime)
    outputs = runtime.paths.for_session("test").outputs
    outputs.mkdir(parents=True)
    (outputs / "report.csv").write_text("generated data")
    assert extension_revision(runtime) == revision
    installed = skill(runtime.paths.home / "skills", "new-skill")
    changed = extension_revision(runtime)
    assert changed != revision
    cache = installed.parent / "__pycache__"
    cache.mkdir()
    (cache / "ignored.pyc").write_bytes(b"bytecode")
    assert extension_revision(runtime) == changed
