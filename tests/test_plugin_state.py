"""Exercise manifest loading, native Hook/tool writes and real SQLite recovery."""

import operator

import pytest
from conftest import ScriptedModel, call
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.types import Command
from typing_extensions import Annotated, NotRequired, Required, TypedDict

from dataagent import (
    LaunchOptions,
    create_agent,
    prepare_runtime,
    read_plugin_state,
    update_plugin_state,
)
from dataagent.config.declarations import PluginSpec
from dataagent.core.graph import create_deep_agent
from dataagent.extensions.compiler import compile_extensions
from dataagent.extensions.plugin_state import PluginStateMiddleware, _make_reducer

SCHEMA = """
from typing_extensions import TypedDict

class Selection(TypedDict, total=False):
    database: str
    selected_tables: list[str]
    options: dict
    turn_count: int
"""

HOOK = """
from langgraph.types import Command
from dataagent import read_plugin_state, reset_plugin_state, update_plugin_state

def on_turn(state, runtime, *, params):
    plugin = "sales-query"
    previous = read_plugin_state(state, plugin)
    action = state["messages"][-1].text
    if action == "reset":
        return reset_plugin_state(plugin)
    if action == "missing":
        return update_plugin_state("missing", {})
    if action == "invalid":
        return update_plugin_state(plugin, {"turn_count": "bad"})
    if action == "invalid-command":
        return Command(update={"plugin_sales-query": {"turn_count": "bad"}})
    runtime.context.get_plugin_state(plugin)["client"] = object()
    patch = {"turn_count": previous.get("turn_count", 0) + 1}
    if action == "initialize":
        patch.update(database="sales", selected_tables=["orders"], options={"limit": 1})
    return update_plugin_state(plugin, patch)

def dependency(state, runtime, *, params):
    return update_plugin_state("sales_query", {"turn_count": 42})
"""

TOOL = '''
from langchain.tools import ToolRuntime
from langchain_core.messages import ToolMessage
from langgraph.types import Command
from dataagent import AgentContext, read_plugin_state, update_plugin_state

def select_tables(tables: list[str], runtime: ToolRuntime[AgentContext]):
    """Remember the current selection."""
    previous = read_plugin_state(runtime.state, "sales-query")
    return Command(update={
        **update_plugin_state("sales-query", {"selected_tables": tables, "options": {"sort": True}}),
        "messages": [ToolMessage(content=previous["database"], tool_call_id=runtime.tool_call_id)],
    })

def choose_database(name: str, runtime: ToolRuntime[AgentContext]):
    """Change the current database."""
    patch = {"turn_count": "bad"} if name == "invalid" else {"database": name}
    return Command(update={
        **update_plugin_state("sales-query", patch),
        "messages": [ToolMessage(content="ok", tool_call_id=runtime.tool_call_id)],
    })
'''


@pytest.fixture
def state_runtime(tmp_path):
    root = tmp_path / "home/plugins/sales-query"
    dependency = root.with_name("sales_query")
    for directory in (root, dependency):
        directory.mkdir(parents=True)
        (directory / "state.py").write_text(SCHEMA)
        (directory / "hooks.py").write_text(HOOK)
    (dependency / ".plugin.yaml").write_text(
        "id: sales_query\nstate: {schema: state.py:Selection}\n"
        "hooks:\n  before_agent:\n    - entrypoint: hooks.py:dependency\n"
    )
    (root / ".plugin.yaml").write_text(
        "schema_version: 3\nid: sales-query\nrequires: [sales_query]\n"
        "state:\n  schema: state.py:Selection\n"
        "hooks:\n  before_agent:\n    - entrypoint: hooks.py:on_turn\n"
        "tools:\n  select_tables:\n    entrypoint: tools.py:select_tables\n"
        "  choose_database:\n    entrypoint: tools.py:choose_database\n"
    )
    (root / "tools.py").write_text(TOOL)
    (tmp_path / "home/config.yaml").write_text(
        "models:\n  primary: {name: test, base_url: 'https://example.invalid/v1', api_key: unused}\n"
        "plugins:\n  enabled: [sales-query]\n"
    )
    return prepare_runtime(LaunchOptions(cwd=tmp_path))


def test_sqlite_recovery_namespaces_reset_and_public_schema(tmp_path, state_runtime):
    path = str(tmp_path / "checkpoints.sqlite")
    config = {"configurable": {"thread_id": "first"}}
    key = "plugin_sales-query"
    model = ScriptedModel(responses=[AIMessage(content="ok")] * 4)
    with SqliteSaver.from_conn_string(path) as saver:
        with create_agent(state_runtime, model=model, checkpointer=saver) as agent:
            result = agent.invoke(
                {"messages": [("user", "initialize")], key: {"turn_count": 100}}, config
            )
            graph = agent.graph_for("first")
            assert key not in graph.get_input_jsonschema()["properties"]
            assert key not in graph.get_output_jsonschema()["properties"]
            assert key not in result
            values = graph.get_state(config).values
            assert values[key] == {
                "database": "sales",
                "selected_tables": ["orders"],
                "options": {"limit": 1},
                "turn_count": 1,
            }
            assert values["plugin_sales_query"] == {"turn_count": 42}

    # Reopen the database and compile the plugin modules again with a fresh context.
    with SqliteSaver.from_conn_string(path) as saver:
        with create_agent(state_runtime, model=model, checkpointer=saver) as agent:
            agent.invoke({"messages": [("user", "next")]}, config)
            graph = agent.graph_for("first")
            assert graph.get_state(config).values[key] == {**values[key], "turn_count": 2}

            other = {"configurable": {"thread_id": "second"}}
            agent.invoke({"messages": [("user", "next")]}, other)
            assert agent.graph_for("second").get_state(other).values[key] == {"turn_count": 1}

            agent.invoke({"messages": [("user", "reset")]}, config)
            snapshot = graph.get_state(config).values
            assert snapshot[key] == {}
            assert snapshot["plugin_sales_query"] == {"turn_count": 42}


async def test_parallel_tool_commands_read_hook_state_and_replace_nested_values(state_runtime):
    batch = call("sales-query__select_tables", {"tables": ["items"]}, id="selection")
    batch.tool_calls.extend(call("sales-query__choose_database", {"name": "archive"}).tool_calls)
    model = ScriptedModel(responses=[batch, AIMessage(content="done")])
    config = {"configurable": {"thread_id": "tools"}}
    async with create_agent(state_runtime, model=model, checkpointer=InMemorySaver()) as agent:
        result = await agent.ainvoke({"messages": [("user", "initialize")]}, config)
        messages = {msg.tool_call_id: msg.content for msg in result["messages"][-3:-1]}
        assert messages["selection"] == "sales"
        state = (await agent.graph_for("tools").aget_state(config)).values
        assert read_plugin_state(state, "sales-query") == {
            "database": "archive",
            "turn_count": 1,
            "selected_tables": ["items"],
            "options": {"sort": True},
        }


async def test_runtime_turns_keep_plugin_state_in_checkpoints(state_runtime, monkeypatch):
    from test_api import sse, terminal
    from test_multi_agent_api import create_native, host, message

    monkeypatch.setenv("TEST_MODEL_KEY", "unused")
    model = ScriptedModel(
        responses=[
            AIMessage(content="Initialized"),
            call("sales-query__select_tables", {"tables": ["items"]}, id="selection"),
            AIMessage(content="Finished"),
        ]
    )
    async with host(state_runtime.paths.home, model=model) as client:
        agent_id = await create_native(client, plugins={"enabled": ["sales-query"]})
        headers = {"X-Agent-Id": agent_id}
        for text in ("initialize", "next"):
            response = await client.post(
                "/api/v1/runs", headers=headers, json=message("stateful", text)
            )
            assert terminal(sse(response)) == ["RUN_FINISHED"], response.text
        detail = (await client.get("/api/v1/sessions/stateful", headers=headers)).json()["data"]
        assert "plugin_sales-query" not in detail
    selected = next(
        m for m in model.requests[-1] if getattr(m, "tool_call_id", None) == "selection"
    )
    assert selected.content == "sales"


def test_undeclared_write_fails_instead_of_being_dropped(state_runtime):
    with create_agent(state_runtime, model=ScriptedModel(responses=[])) as agent:
        with pytest.raises(ValueError, match="missing.*state.schema"):
            agent.invoke({"messages": [("user", "missing")]})


def test_sync_partial_write_uses_existing_required_fields(tmp_path, state_runtime):
    root = tmp_path / "home/plugins/sales-query"
    (root / "state.py").write_text(
        "from typing_extensions import Required\n"
        + SCHEMA.replace("database: str", "database: Required[str]")
    )
    model = ScriptedModel(
        responses=[
            AIMessage(content="initialized"),
            call("sales-query__choose_database", {"name": "invalid"}),
            AIMessage(content="recovered"),
        ]
    )
    config = {"configurable": {"thread_id": "sync"}}
    with SqliteSaver.from_conn_string(":memory:") as saver:
        with create_agent(state_runtime, model=model, checkpointer=saver) as agent:
            agent.invoke({"messages": [("user", "initialize")]}, config)
            with pytest.raises(ValueError, match="turn_count.*int_type"):
                agent.invoke({"messages": [("user", "next")]}, config)
            graph = agent.graph_for("sync")
            previous = read_plugin_state(graph.get_state(config).values, "sales-query")
            assert previous["database"] == "sales"
            assert previous["turn_count"] == 2
            agent.invoke({"messages": [("user", "next")]}, config)
            assert read_plugin_state(graph.get_state(config).values, "sales-query") == {
                **previous,
                "turn_count": 3,
            }


@pytest.mark.parametrize("source", ["invalid", "invalid-command", "tool"])
async def test_rejected_write_leaves_first_sqlite_checkpoint_readable(
    tmp_path, state_runtime, source
):
    path = str(tmp_path / "recovery.sqlite")
    config = {"configurable": {"thread_id": "recover"}}
    calls = [call("sales-query__choose_database", {"name": "invalid"})] if source == "tool" else []
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        async with create_agent(
            state_runtime, model=ScriptedModel(responses=calls), checkpointer=saver
        ) as agent:
            with pytest.raises(ValueError, match="turn_count.*int_type"):
                await agent.ainvoke({"messages": [("user", source)]}, config)
            graph = agent.graph_for("recover")
            snapshot = await graph.aget_state(config)
            # The successful before_agent write survives a later tool failure.
            previous = {"turn_count": 1} if source == "tool" else {}
            assert read_plugin_state(snapshot.values, "sales-query") == previous
            assert read_plugin_state(snapshot.values, "sales_query") == {"turn_count": 42}

    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        model = ScriptedModel(responses=[AIMessage(content="recovered")])
        async with create_agent(state_runtime, model=model, checkpointer=saver) as agent:
            result = await agent.ainvoke({"messages": [("user", "next")]}, config)
            assert result["messages"][-1].content == "recovered"
            snapshot = await agent.graph_for("recover").aget_state(config)
            assert read_plugin_state(snapshot.values, "sales-query") == {
                "turn_count": previous.get("turn_count", 0) + 1
            }


async def test_invalid_hitl_resume_leaves_checkpoint_readable(tmp_path):
    (tmp_path / "state.py").write_text(
        SCHEMA
        + """
from dataagent import HITLHandler, ResumeDecision

class Handler(HITLHandler):
    def resume_handler(self, context, *, params):
        return ResumeDecision(action="continue", state_update={"plugin_sample": {"turn_count": "bad"}})
"""
    )
    spec = PluginSpec.model_validate(
        {
            "id": "sample",
            "state": {"schema": "state.py:Selection"},
            "hitl": {
                "policies": [{"id": "gate", "at": "before_model", "handler": "state.py:Handler"}]
            },
        }
    )
    graph = create_deep_agent(
        model=ScriptedModel(responses=[]),
        checkpointer=InMemorySaver(),
        **compile_extensions([(tmp_path, spec)]),
    )
    config = {"configurable": {"thread_id": "hitl"}}
    result = await graph.ainvoke({"messages": [("user", "go")]}, config)
    with pytest.raises(ValueError, match="turn_count.*int_type"):
        await graph.ainvoke(Command(resume={result["__interrupt__"][0].id: "yes"}), config)
    snapshot = await graph.aget_state(config)
    assert read_plugin_state(snapshot.values, "sample") == {}


def test_helper_snapshots_detach_nested_data():
    patch = {"selected_tables": ["orders"]}
    update = update_plugin_state("sales-query", patch)
    patch["selected_tables"].clear()
    read_plugin_state(update, "sales-query")["selected_tables"].append("items")
    assert read_plugin_state(update, "sales-query") == {"selected_tables": ["orders"]}
    assert read_plugin_state({}, "sales-query") == {}


@pytest.mark.parametrize(
    "invalid",
    [
        {"options": {"client": object()}},
        {"options": {1: "numeric key"}},
        {"options": [float("nan")]},
        {"options": float("inf")},
        {"__overwrite__": {"turn_count": "invalid"}},
        {"type": "__overwrite__", "value": {"turn_count": "invalid"}},
    ],
)
def test_helper_rejects_non_json_and_overwrite_bypasses(invalid):
    with pytest.raises(ValueError):
        update_plugin_state("sample", invalid)


def test_native_commands_preserve_order_and_cannot_bypass_validation():
    from langgraph.types import Overwrite
    from typing_extensions import NotRequired, TypedDict

    class Selection(TypedDict):
        database: str
        turn_count: NotRequired[int]

    middleware = PluginStateMiddleware({"sample": Selection})
    key = "plugin_sample"
    first = Command(update={key: {"database": "sales"}})
    second = Command(update={key: {"turn_count": 1}})
    middleware.validate_update({}, [first, second])
    assert second.update == {key: {"turn_count": 1}}
    with pytest.raises(ValueError, match="database.*missing"):
        middleware.validate_update({}, [second, first])
    with pytest.raises(ValueError, match="Reserved Overwrite"):
        middleware.validate_update({}, Command(update={key: {"__overwrite__": {"database": 1}}}))
    with pytest.raises(ValueError, match="single Overwrite"):
        middleware.validate_update({}, Command(update=[(key, Overwrite({})), (key, {})]))


@pytest.mark.parametrize("state", [{}, {"schema": ""}, {"schema": "x.py:X", "scope": "global"}])
def test_strict_manifest(state):
    with pytest.raises(ValueError):
        PluginSpec.model_validate({"id": "sample", "state": state})


def test_legacy_plugin_skips_state_loader_and_middleware(tmp_path):
    (tmp_path / "state.py").write_text("raise AssertionError('unexpected import')")
    compiled = compile_extensions([(tmp_path, PluginSpec(id="legacy"))])
    assert not any(isinstance(m, PluginStateMiddleware) for m in compiled["middleware"])


def test_handler_state_schema_requires_manifest_migration(tmp_path):
    (tmp_path / "state.py").write_text(
        SCHEMA
        + """
from dataagent import HITLHandler, HITLState

class Review(HITLState):
    plugin_sample: str

class Handler(HITLHandler):
    state_schema = Review
"""
    )
    spec = PluginSpec.model_validate(
        {
            "id": "sample",
            "state": {"schema": "state.py:Selection"},
            "hitl": {"policies": [{"id": "review", "handler": "state.py:Handler"}]},
        }
    )
    with pytest.raises(TypeError, match="HITLHandler.state_schema.*plugin state.schema"):
        compile_extensions([(tmp_path, spec)])


@pytest.mark.parametrize(
    "ref,error",
    [
        ("state.py:Invalid", TypeError),
        ("state.py:Missing", AttributeError),
        ("missing.py:Selection", FileNotFoundError),
        ("../outside.py:Selection", ValueError),
        ("state.py", ValueError),
    ],
)
def test_invalid_schema_fails_at_compile_time(tmp_path, ref, error):
    root = tmp_path / "sample"
    root.mkdir()
    (tmp_path / "outside.py").write_text(SCHEMA)
    (root / "state.py").write_text(SCHEMA + "\nInvalid = dict\n")
    spec = PluginSpec.model_validate({"id": "sample", "state": {"schema": ref}})
    with pytest.raises(error):
        compile_extensions([(root, spec)])


@pytest.mark.parametrize(
    "patch,error",
    [
        ({"undeclared": "rejected-value"}, "undeclared.*extra_forbidden"),
        ({"turn_count": "rejected-value"}, "turn_count.*int_type"),
        ({"selected_tables": [123]}, "selected_tables.0.*string_type"),
    ],
)
def test_reducer_rejects_unknown_or_invalid_fields(tmp_path, state_runtime, patch, error):
    root = tmp_path / "home/plugins/sales-query"
    (root / "hooks.py").write_text(
        "from dataagent import update_plugin_state\n"
        "def on_turn(state, runtime, *, params):\n"
        f"    return update_plugin_state('sales-query', {patch!r})\n"
    )
    with create_agent(state_runtime, model=ScriptedModel(responses=[])) as agent:
        with pytest.raises(ValueError, match=error) as caught:
            agent.invoke({"messages": [("user", "invalid")]})
        assert "rejected-value" not in str(caught.value)


def test_field_reducers_preserve_unmodified_fields_and_validate_each_delta():
    class State(TypedDict, total=False):
        count: Required[Annotated[int, operator.add]]
        items: NotRequired[Annotated[list[str], operator.add]]
        mapping: Annotated[dict[str, str], operator.or_]
        replace: dict[str, str]

    merge = _make_reducer("sample", State)
    with pytest.raises(ValueError, match="count.*missing"):
        merge({}, {"items": []})
    first = merge({}, {"count": 0, "items": ["a"], "mapping": {"a": "A"}, "replace": {"a": "A"}})
    delta = {"count": 2, "items": ["b"], "mapping": {"b": "B"}, "replace": {"b": "B"}}
    second = merge(first, delta)
    assert second == {
        "count": 2,
        "items": ["a", "b"],
        "mapping": {"a": "A", "b": "B"},
        "replace": {"b": "B"},
    }
    assert merge(second, {"count": 1}) == {**second, "count": 3}
    assert first["items"] == ["a"] and delta["items"] == ["b"]
    with pytest.raises(ValueError, match="count.*int_type"):
        merge(first, {"count": True})


@pytest.mark.parametrize(
    "definition,reason",
    [
        ("async def reduce(a, b): return a", "synchronous"),
        ("def reduce(a, b): yield b", "synchronous"),
        ("async def reduce(a, b): yield b", "synchronous"),
        ("def reduce(a): return a", "two positional"),
        ("def reduce(*args): return 1", "two positional"),
        ("def reduce(a, *, b): return a", "two positional"),
        ("def reduce(a, b, c): return a", "two positional"),
    ],
)
def test_invalid_reducer_fails_at_assembly(tmp_path, definition, reason):
    (tmp_path / "state.py").write_text(
        "from typing_extensions import Annotated, TypedDict\n"
        f"{definition}\n"
        "class State(TypedDict):\n    count: Annotated[int, reduce]\n"
    )
    spec = PluginSpec.model_validate({"id": "sample", "state": {"schema": "state.py:State"}})
    with pytest.raises(TypeError, match=f"sample.*count.*{reason}"):
        compile_extensions([(tmp_path, spec)])


def test_field_reducer_rejects_ambiguous_metadata():
    class State(TypedDict):
        n: Annotated[int, operator.add, operator.mul]

    with pytest.raises(TypeError, match="multiple reducers"):
        _make_reducer("sample", State)


def test_reducer_output_validation_does_not_change_inputs():
    def invalid(current, delta):
        current.clear()
        delta.clear()
        return ["bad"]

    class State(TypedDict):
        values: Annotated[list[int], invalid]

    merge = _make_reducer("sample", State)
    current = merge({}, {"values": [1]})
    delta = {"values": [2]}
    with pytest.raises(ValueError, match="values.0.*int_type"):
        merge(current, delta)
    assert current == {"values": [1]}
    assert delta == {"values": [2]}


def test_field_reducer_failure_does_not_expose_input():
    def fail(a, b):
        raise RuntimeError(b)

    class State(TypedDict):
        text: Annotated[str, fail]

    merge = _make_reducer("sample", State)
    with pytest.raises(ValueError, match="sample.*text") as caught:
        merge({"text": "first"}, {"text": "private-value"})
    assert "private-value" not in str(caught.value)


def test_mapping_union_revalidates_combined_size():
    from pydantic import Field

    class State(TypedDict):
        mapping: Annotated[dict[str, int], Field(max_length=1), operator.or_]

    merge = _make_reducer("sample", State)
    current = merge({}, {"mapping": {"a": 1}})
    assert merge(current, {"mapping": {"a": 2}}) == {"mapping": {"a": 2}}
    # Both operands are valid separately, but their union violates the schema.
    with pytest.raises(ValueError, match="mapping.*too_long"):
        merge(current, {"mapping": {"b": 2}})
    assert current == {"mapping": {"a": 1}}


def test_async_callable_reducer_fails_at_assembly():
    class Reducer:
        async def __call__(self, current, delta):
            return current | delta

    class State(TypedDict):
        mapping: Annotated[dict[str, int], Reducer()]

    with pytest.raises(TypeError, match="sample.*mapping.*synchronous"):
        _make_reducer("sample", State)
