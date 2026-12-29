"""Pkg configuration boundary: prepared manifests, isolation and plugin HITL."""

import json
from pathlib import Path

import pytest
from conftest import ScriptedModel
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver

from dataagent import LaunchOptions, create_agent, prepare_runtime
from dataagent.assembly.context import AgentContext
from dataagent.bootstrap.startup import refresh_extensions


def prepare(tmp_path, plugins=None, **sections):
    path = tmp_path / "config.yaml"
    path.write_text(
        json.dumps(
            {
                "schema_version": 5,
                "models": {
                    "primary": {
                        "name": "unused",
                        "base_url": "http://localhost/v1",
                        "api_key": "test",
                    }
                },
                "plugins": plugins or {},
                **sections,
            }
        )
    )
    return prepare_runtime(LaunchOptions(config=path))


def manifest(tmp_path, name="custom", **values):
    root = tmp_path / "home/plugins" / name
    root.mkdir(parents=True, exist_ok=True)
    path = root / ".plugin.yaml"
    path.write_text(json.dumps({"id": name, **values}))
    return path


def test_plugin_snapshot_refresh_and_isolated_context(tmp_path, monkeypatch):
    monkeypatch.setenv("ENDPOINT", "original")
    path = manifest(tmp_path, params={"endpoint": "$env{ENDPOINT}", "nested": {"list": [1]}})
    runtime = prepare(tmp_path, {"enabled": ["custom"]})
    context = AgentContext(runtime)
    context.get_plugin_config("custom")["nested"]["list"].append(2)
    assert context.get_plugin_config("custom")["nested"]["list"] == [1]
    monkeypatch.setenv("ENDPOINT", "updated")
    path.write_text(json.dumps({"id": "custom", "params": {"endpoint": "$env{ENDPOINT}"}}))
    assert AgentContext(runtime).get_plugin_config("custom")["endpoint"] == "original"
    updated = refresh_extensions(runtime)
    assert AgentContext(updated).get_plugin_config("custom")["endpoint"] == "updated"
    assert context.get_plugin_config("custom")["endpoint"] == "original"


def test_all_manifest_fields_expand_before_validation(tmp_path, monkeypatch):
    monkeypatch.setenv("PROMPT_FILE", "prompt.md")
    monkeypatch.setenv("HOOK_SECRET", "do-not-print")
    path = manifest(
        tmp_path,
        system_prompt_file="$env{PROMPT_FILE}",
        hooks={
            "before_model": [
                {"entrypoint": "hook.py:handle", "params": {"api_key": "$env{HOOK_SECRET}"}}
            ]
        },
    )
    runtime = prepare(tmp_path, {"enabled": ["custom"]})
    _, spec = runtime.selected_plugins()[0]
    assert spec.system_prompt_file == "prompt.md"
    assert spec.hooks[0].params["api_key"] == "do-not-print"
    assert "do-not-print" in runtime.redaction_secrets
    assert "do-not-print" not in repr(runtime)
    path.write_text(json.dumps({"id": "custom", "params": {"secret": "$env{MISSING_PLUGIN_VAR}"}}))
    with pytest.raises(
        ValueError,
        match=r"\.plugin.yaml: missing environment variable MISSING_PLUGIN_VAR for params.secret",
    ):
        prepare(tmp_path, {"enabled": ["custom"]})


def test_dependencies_cannot_override_each_other_and_bind_hooks(tmp_path):
    manifest(
        tmp_path,
        "dep",
        params={"value": 1, "run_hooks": {"before_run": [{"entrypoint": "hooks.py:prepare"}]}},
    )
    manifest(tmp_path, "custom", requires=["dep"], params={"dep": {"value": 9}})
    runtime = prepare(tmp_path, {"enabled": ["custom"]})
    assert runtime.settings.plugins.enabled == ("dep", "custom")
    assert AgentContext(runtime).get_plugin_config("dep") == {
        "value": 1,
        "run_hooks": {"before_run": [{"entrypoint": "hooks.py:prepare"}]},
    }
    (binding,) = runtime.extensions.run_hooks["dep"]
    assert binding.base_dir == tmp_path / "home/plugins/dep"
    assert len(refresh_extensions(runtime).extensions.run_hooks["dep"]) == 1


def test_dependency_diamond_loads_once_in_declared_order(tmp_path):
    manifest(tmp_path, "base", params={"value": 1})
    manifest(tmp_path, "left", requires=["base"], params={"value": 2})
    manifest(tmp_path, "right", requires=["base"])
    manifest(tmp_path, "app", requires=["left", "right"])
    runtime = prepare(tmp_path, {"enabled": ["app"]})
    assert runtime.settings.plugins.enabled == ("base", "left", "right", "app")
    assert runtime.plugin_params()["base"] == {"value": 1}
    assert len(runtime.selected_plugins()) == 4


def test_missing_and_cyclic_dependencies_fail_before_compilation(tmp_path):
    manifest(tmp_path, "custom", requires=["dependency"])
    with pytest.raises(ValueError, match="not found"):
        prepare(tmp_path, {"enabled": ["custom"]})
    manifest(tmp_path, "dependency", requires=["custom"])
    with pytest.raises(ValueError, match="custom -> dependency -> custom"):
        prepare(tmp_path, {"enabled": ["custom"]})


@pytest.mark.parametrize("local_on", [False, True])
def test_plugin_hitl_switch_controls_assembly(tmp_path, local_on):
    from dataagent.assembly.graph import load_extensions
    from dataagent.extensions.hitl import HITLMiddleware

    path = manifest(tmp_path, hitl={"enabled": local_on, "instructions": "instructions.md"})
    if local_on:
        (path.parent / "instructions.md").write_text("Ask before executing.")
    runtime = prepare(tmp_path, {"enabled": ["custom"]})
    context = AgentContext(runtime)
    assert context.get_plugin_hitl_config("custom").enabled is local_on
    extensions = load_extensions(runtime, model_resolver=lambda _: ScriptedModel(responses=[]))
    assert any(isinstance(m, HITLMiddleware) for m in extensions["middleware"]) is local_on
    assert ("Ask before executing." in extensions["system_prompt"]) is local_on
    assert runtime.selected_plugins()[0][1].hitl.enabled is local_on


@pytest.mark.parametrize("enabled", [False, True])
def test_product_hitl_switch_is_not_accepted(tmp_path, enabled):
    with pytest.raises(ValueError, match="hitl"):
        prepare(tmp_path, hitl={"enabled": enabled})


def test_removed_product_override_and_manifest_defaults_diagnose(tmp_path):
    with pytest.raises(ValueError, match=r"plugins.config was removed"):
        prepare(tmp_path, {"config": {}})
    manifest(tmp_path, defaults_file="old.yaml")
    with pytest.raises(ValueError, match="defaults_file was removed"):
        prepare(tmp_path, {"enabled": ["custom"]})


def test_multiple_paths_relative_to_product_file_and_duplicate_rejection(tmp_path):
    a = tmp_path / "extra/one"
    b = tmp_path / "extra/two"
    for root in (a, b):
        root.mkdir(parents=True)
        (root / ".plugin.yaml").write_text(json.dumps({"id": root.name}))
    runtime = prepare(tmp_path, {"enabled": ["one", "two"], "paths": ["extra/one", "extra/two"]})
    assert runtime.settings.plugins.paths == (a, b)
    assert [spec.id for _, spec in runtime.selected_plugins()] == ["one", "two"]
    manifest(tmp_path, "one")
    with pytest.raises(ValueError, match="exactly one directory"):
        prepare(tmp_path, {"enabled": ["one"], "paths": ["extra/one"]})


def test_sdk_sync_multiturn_with_new_configuration(tmp_path):
    runtime = prepare(tmp_path)
    model = ScriptedModel(responses=[AIMessage(content="first"), AIMessage(content="second")])
    config = {"configurable": {"thread_id": "conversation"}}
    with create_agent(runtime, model=model, checkpointer=InMemorySaver()) as agent:
        agent.invoke({"messages": [{"role": "user", "content": "hello"}]}, config)
        result = agent.invoke({"messages": [{"role": "user", "content": "continue"}]}, config)
        assert result["messages"][-1].content == "second"
        assert len(model.requests[-1]) > len(model.requests[0])
        assert agent.graph_for("conversation") is not None


def test_builtin_de_agent_owns_only_its_parameters(tmp_path):
    runtime = prepare(tmp_path, {"enabled": ["de-agent"]})
    params = runtime.plugin_params()
    assert set(params) == {"nl2sql", "de-agent"}
    assert "run_hooks" not in params["nl2sql"]
    assert params["de-agent"]["model"] == "primary"
    assert runtime.extensions.run_hooks == {}
    assert not (Path(__file__).parents[1] / "dataagent/plugins/de-agent/config.yaml").exists()


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("length", [8, 80_001, 200_001])
async def test_builtin_feedback_interrupts_and_resumes(tmp_path, monkeypatch, asynchronous, length):
    from conftest import call
    from langgraph.types import Command

    monkeypatch.setenv("SEMANTIC_DATABASE", "unused")
    runtime = prepare(tmp_path, {"enabled": ["data-qa"]})
    model = ScriptedModel(
        responses=[
            call("data-qa__request_human_feedback", {"question": "Approve?"}),
            AIMessage(content="Confirmation received."),
        ]
    )
    config = {"configurable": {"thread_id": "feedback"}}
    with create_agent(runtime, model=model, checkpointer=InMemorySaver()) as agent:
        inputs = {"messages": [("user", "Ask for approval.")]}
        result = (
            await agent.ainvoke(inputs, config) if asynchronous else agent.invoke(inputs, config)
        )
        item = result["__interrupt__"][0]
        assert item.value["kind"] == "human_feedback"
        assert item.value["question"] == "Approve?"
        assert len(model.requests) == 1
        answer = "字" * length
        command = Command(resume={item.id: answer})
        result = (
            await agent.ainvoke(command, config) if asynchronous else agent.invoke(command, config)
        )
    assert not result.get("__interrupt__")
    reply = next(m for m in result["messages"] if m.type == "tool")
    assert reply.name == "data-qa__request_human_feedback"
    assert reply.status == "success"
    archive = runtime.paths.for_session("feedback").artifacts / "large_tool_results"
    if length <= 200_000:
        assert len(reply.text) == length
        assert reply.text == answer
        assert not archive.exists()
    else:
        (saved,) = archive.iterdir()
        assert saved.as_posix() in reply.text
        assert saved.read_text(encoding="utf-8") == answer
    assert reply.tool_call_id == item.value["tool_call_id"]
    assert reply in model.requests[-1]


def test_de_agent_task_hook_passes_evidence_without_mutating_plugin_config(tmp_path):
    from langchain.agents.middleware.types import ToolCallRequest
    from langchain.tools import ToolRuntime

    from dataagent import SubagentServices
    from dataagent.extensions.loading import PythonLoader

    root = Path(__file__).parents[1] / "dataagent/plugins/de-agent"
    loader = PythonLoader()
    hook = loader.load(root, "hooks/nl2sql.py:before_task")
    module = __import__(hook.__module__, fromlist=["prepare_input"])
    original = module.prepare_input
    module.prepare_input = lambda state, runtime, params: {
        "question": "q",
        "schema_str": "table schema",
    }
    try:
        request = ToolCallRequest(
            tool_call={
                "id": "task-1",
                "name": "task",
                "args": {
                    "subagent_type": "nl2sql",
                    "description": "original",
                },
            },
            tool=None,
            state={},
            runtime=ToolRuntime(
                state={},
                context=None,
                config={},
                stream_writer=lambda _: None,
                tool_call_id="task-1",
                store=None,
            ),
        )
        changed = hook(request, params={})
        assert request.tool_call["args"]["description"] == "original"
        assert changed.tool_call == request.tool_call
        assert SubagentServices.read_task_input(changed.state, "nl2sql") == {
            "question": "q",
            "schema_str": "table schema",
        }
        assert SubagentServices.read_task_input(request.runtime.state, "nl2sql") == {}
    finally:
        module.prepare_input = original


def test_session_plugin_selection_uses_snapshot_dependencies_and_isolated_params(tmp_path):
    from dataagent.server.agents import _apply_extension_selection

    manifest(tmp_path, "dep", params={"value": 1})
    path = manifest(tmp_path, "custom", requires=["dep"], params={"value": 2})
    manifest(tmp_path, "unused", params={"value": 3})
    runtime = prepare(tmp_path, {"enabled": ["custom", "unused"]})
    path.write_text("invalid: [")
    selected = _apply_extension_selection(runtime, {"plugins": ["custom"]}, "revision")
    assert selected.settings.plugins.enabled == ("dep", "custom")
    assert selected.plugin_params() == {"dep": {"value": 1}, "custom": {"value": 2}}
    assert set(runtime.plugin_params()) == {"dep", "custom", "unused"}
    with pytest.raises(ValueError, match="Invalid session plugin"):
        _apply_extension_selection(runtime, {"plugins": ["unknown"]}, "revision")


def test_optional_plugin_uses_bound_dependency_and_own_parameters(tmp_path, monkeypatch):
    from dataagent.host import select_session_plugins

    monkeypatch.setenv("OPTIONAL_PARAM", "resolved")
    main = manifest(tmp_path, "main", params={"value": "bound"})
    manifest(
        tmp_path,
        "extra",
        requires=["main"],
        params={
            "value": "$env{OPTIONAL_PARAM}",
            "run_hooks": {"before_run": [{"entrypoint": "hooks.py:before"}]},
        },
    )
    runtime = prepare(tmp_path, {"enabled": ["main"]})
    main.write_text("id: main\\nparams: {value: changed}\\n")
    selected = select_session_plugins(runtime, ["extra"])
    assert selected.settings.plugins.enabled == ("main", "extra")
    assert selected.plugin_params()["main"]["value"] == "bound"
    assert selected.plugin_params()["extra"]["value"] == "resolved"
    assert selected.extensions.run_hooks["extra"][0].base_dir.name == "extra"
    assert runtime.plugin_params() == {"main": {"value": "bound"}}
    assert not runtime.extensions.run_hooks
    assert not select_session_plugins(selected, ["main"]).extensions.run_hooks
