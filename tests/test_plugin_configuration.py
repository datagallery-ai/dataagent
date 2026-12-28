"""Configuration and Hook contracts without invoking an Agent or substituting a model."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.messages import ToolMessage
from langgraph.types import Command

from dataagent import LaunchOptions, prepare_runtime
from dataagent.assembly.context import AgentContext
from dataagent.bootstrap.startup import refresh_extensions
from dataagent.config.declarations import HookSpec
from dataagent.extensions.hooks import compile_hook
from dataagent.extensions.run_hooks import RunHook


def _plugin(home, name, *, requires=(), config=None):
    path = home / "plugins" / name
    path.mkdir(parents=True, exist_ok=True)
    manifest = {"id": name, "requires": list(requires)}
    if config is not None:
        manifest["params"] = config.get(name, {})
    (path / ".plugin.yaml").write_text(json.dumps(manifest))
    return path


def _runtime(tmp_path, enabled, config=None):
    path = tmp_path / "config.yaml"
    path.write_text(
        json.dumps(
            {
                "models": {
                    "primary": {
                        "name": "unused",
                        "base_url": "http://localhost/v1",
                        "api_key": "unused",
                    }
                },
                "plugins": {"enabled": enabled},
            }
        )
    )
    return prepare_runtime(LaunchOptions(cwd=tmp_path, config=path))


def test_context_exposes_copied_config_and_bound_session(tmp_path):
    """Plugin writes to returned config cannot affect another invocation or session."""
    _plugin(tmp_path / "home", "a", config={"a": {"nested": {"value": 1}}})
    runtime = _runtime(tmp_path, ["a"])
    a = AgentContext(runtime, session=runtime.paths.for_session("a"))
    b = AgentContext(runtime, session=runtime.paths.for_session("b"))
    a.get_plugin_config("a").get("nested").update(value=9)
    assert b.get_plugin_config("a").get("nested").get("value") == 1
    assert a.session.outputs != b.session.outputs
    assert a.model_dump() == {}


async def test_run_hook_updates_replace_results_and_cannot_erase_failure():
    """Updates preserve unrelated input; after_run replaces success but cannot hide errors."""

    def before(state, runtime, *, params):
        state.get("nested").append(2)
        return {"schema_str": ""}

    def after(state, runtime, *, params):
        return {"artifact": "result.sql"}

    value = {"question": "q", "nested": [1]}
    updated = await RunHook("before_run", before, {}, None).ainvoke(value)
    assert value.get("nested") == updated.get("nested") == [1]
    assert updated.get("schema_str") == ""
    hook = RunHook("after_run", after, {}, None)
    assert await hook.ainvoke({"sql": "select 1"}) == {"artifact": "result.sql"}
    with pytest.raises(ValueError, match="failed"):
        await hook.ainvoke({"error": "backend failed"})


async def test_native_tool_hook_replaces_request_and_preserves_command_state():
    """Native replacement reaches execution while correlated state updates survive."""
    request = ToolCallRequest(
        tool_call={"name": "write_file", "id": "one", "args": {}},
        tool=None,
        state={},
        runtime=SimpleNamespace(),
    )

    def before(request, *, params):
        return request.override(tool_call={**request.tool_call, "args": {"content": "changed"}})

    def after(request, result, *, params):
        return Command(
            update={
                **result.update,
                "messages": [ToolMessage(content="checked", tool_call_id="one")],
            }
        )

    async def execute(request):
        assert request.tool_call.get("args").get("content") == "changed"
        return Command(
            update={"extra": 7, "messages": [ToolMessage(content="written", tool_call_id="one")]}
        )

    pre = compile_hook(
        HookSpec(event="before_tool", entrypoint="test.py:before"), before, name="pre"
    )
    post = compile_hook(
        HookSpec(event="after_tool", entrypoint="test.py:after"), after, name="post"
    )

    async def invoke(request):
        return await pre.awrap_tool_call(request, execute)

    result = await post.awrap_tool_call(request, invoke)
    assert result.update.get("extra") == 7
    assert result.update.get("messages")[0].content == "checked"


async def test_before_tool_can_return_a_correctable_error_without_executing():
    """A guard can stop a file write without aborting the Agent or fabricating success."""

    def reject(request, *, params):
        return ToolMessage(content="Use the NL2SQL task", tool_call_id="one", status="error")

    async def unexpected(request):
        raise AssertionError("Blocked tool must not execute")

    request = ToolCallRequest(
        tool_call={"name": "write_file", "id": "one", "args": {}},
        tool=None,
        state={},
        runtime=SimpleNamespace(),
    )
    hook = compile_hook(
        HookSpec(event="before_tool", entrypoint="test.py:reject"), reject, name="guard"
    )
    result = await hook.awrap_tool_call(request, unexpected)
    assert result.status == "error" and result.tool_call_id == "one"


async def test_nl2sql_perceptor_preserves_explicit_context_including_empty_values():
    """Task fields take precedence without semantic calls or configured-file fallback."""
    from dataagent.extensions.loading import PythonLoader

    root = Path(__file__).resolve().parents[1] / "dataagent/plugins/nl2sql"
    loader = PythonLoader()
    config_type = loader.load(root, "nl2sql/config_manager.py:NL2SQLConfig")
    perceptor = loader.load(root, "nl2sql/nodes/perceptor.py:PerceptorNode")
    default_state = loader.load(root, "nl2sql/state.py:get_default_state")
    config = config_type(
        {
            "model": "primary",
            "database": {"dialect": "hive"},
            "nodes": ["perceptor", "generator", "validator", "reflector"],
            "executor": {},
        }
    )
    assert "executor" not in config.enabled_nodes
    node = perceptor(config=config, user_schema="missing.md", user_evidence="missing.md")
    state = default_state(
        question="q",
        schema_str="",
        evidence="",
        sql_rules="from hook",
        context_overrides=["schema_str", "evidence", "sql_rules"],
    )
    result = await node.run(state)
    assert result.get("schema_str") == result.get("evidence") == ""
    assert result.get("sql_rules") == "from hook"


def test_subagent_services_expose_only_factory_inputs():
    from dataclasses import fields

    from dataagent import SubagentServices

    assert [field.name for field in fields(SubagentServices)] == [
        "get_model",
        "semantic_client",
        "outputs_dir",
        "run_hooks",
    ]


def _inline_params(plugin, params):
    path = plugin / ".plugin.yaml"
    manifest = json.loads(path.read_text())
    manifest["params"] = params
    path.write_text(json.dumps(manifest))


def test_inline_params_bind_run_hooks_to_plugin_root(tmp_path):
    plugin = _plugin(tmp_path / "home", "a")
    _inline_params(
        plugin,
        {
            "run_hooks": {"before_run": [{"entrypoint": "hooks.py:prepare"}]},
        },
    )
    runtime = _runtime(tmp_path, ["a"])
    (binding,) = runtime.extensions.run_hooks["a"]
    assert binding.base_dir == plugin.resolve()
    assert binding.spec.entrypoint == "hooks.py:prepare"
    assert binding.spec.event == "before_run"
    refreshed = refresh_extensions(runtime)
    assert len(refreshed.extensions.run_hooks["a"]) == 1


@pytest.mark.parametrize(
    "section",
    [None, {"enabled": False}, {"enabled": True}, {"enabled": True, "hitl_auto_resolve": True}],
)
def test_context_exposes_selected_plugin_hitl_snapshot(tmp_path, section):
    plugin = _plugin(tmp_path / "home", "a")
    manifest = {"id": "a"}
    if section is not None:
        manifest["hitl"] = section
    (plugin / ".plugin.yaml").write_text(json.dumps(manifest))
    runtime = _runtime(tmp_path, ["a"])
    context = AgentContext(runtime)
    hitl = context.get_plugin_hitl_config("a")
    assert hitl.enabled is (section is not None and section.get("enabled", True))
    assert hitl.hitl_auto_resolve is bool(section and section.get("hitl_auto_resolve", False))
    hitl.policies.clear()
    (plugin / ".plugin.yaml").write_text(
        json.dumps({"id": "a", "hitl": {"enabled": not hitl.enabled}})
    )
    assert context.get_plugin_hitl_config("a").enabled is hitl.enabled
    with pytest.raises(ValueError, match="not enabled"):
        context.get_plugin_hitl_config("missing")
