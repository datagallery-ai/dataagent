"""Native translation contracts: scope, order, validation and per-compilation isolation."""

import json
from types import SimpleNamespace

import pytest
from conftest import ScriptedModel, call
from langchain_core.messages import AIMessage, HumanMessage

from dataagent.config.declarations import HookSpec, PluginSpec
from dataagent.core.backends import StateBackend
from dataagent.core.graph import create_deep_agent
from dataagent.extensions import compile_extensions, select_plugins

EXTENSIONS = '''from langchain_core.tools import tool

trace = []

@tool
def increment(value: int) -> int:
    """Increment an integer."""
    return value + 1

async def agent_hook(state, runtime, *, params):
    trace.append(("hook", params["label"], params["event"], params["agent"], None))

async def before_tool(request, *, params):
    trace.append(("hook", params["label"], params["event"], params["agent"],
                  request.tool_call["name"]))

async def after_tool(request, result, *, params):
    trace.append(("hook", params["label"], params["event"], params["agent"],
                  request.tool_call["name"]))
'''


def write_skill(source, name):
    path = source / name / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(f"---\nname: {name}\ndescription: Contract skill\n---\nUse the tool.\n")


def hook(event, label, agent="dataagent"):
    handler = event if event in {"before_tool", "after_tool"} else "agent_hook"
    return {
        "event": event,
        "entrypoint": f"extensions.py:{handler}",
        "params": {"label": label, "event": event, "agent": agent},
    }


@pytest.fixture
def contract(tmp_path):
    root = tmp_path / "contract"
    root.mkdir()
    (root / "extensions.py").write_text(EXTENSIONS)
    (root / "root.md").write_text("Root plugin prompt.\n")
    write_skill(root / "skills", "shared")
    write_skill(root / "child-skills", "shared")
    write_skill(tmp_path / "loose", "personal")
    children = []
    for name in ("first", "second"):
        (root / f"{name}.md").write_text(f"Prompt for {name}.\n")
        (root / f"{name}.yaml").write_text(
            json.dumps(
                {
                    "name": name,
                    "description": f"Delegate {name}",
                    "system_prompt_file": f"{name}.md",
                    "tools": ["increment"],
                    "skills": ["child-skills"],
                    "hooks": [
                        hook(event, "child", agent=name)
                        for event in (
                            "before_agent",
                            "before_model",
                            "after_model",
                            "before_tool",
                            "after_tool",
                            "after_agent",
                        )
                    ],
                }
            )
        )
        children.append(f"{name}.yaml")
    spec = PluginSpec.model_validate(
        {
            "id": "contract",
            "system_prompt_file": "root.md",
            "skills": ["skills"],
            "tools": {"increment": {"entrypoint": "extensions.py:increment"}},
            "subagents": children,
            "hooks": [hook("before_agent", "plugin"), hook("after_agent", "plugin")],
        }
    )
    return SimpleNamespace(
        root=root,
        selected=[(root, spec)],
        skill_sources=((str(tmp_path / "loose"), "User"),),
        hook_entries=((root, HookSpec.model_validate(hook("before_agent", "product"))),),
    )


def compile_contract(contract, *, hook_entries=None):
    kwargs = compile_extensions(
        contract.selected,
        skill_sources=contract.skill_sources,
        hook_entries=contract.hook_entries if hook_entries is None else hook_entries,
    )
    return kwargs, kwargs["tools"][0].func.__globals__


def test_native_contract_order_and_repeat_isolation(contract):
    kwargs, namespace = compile_contract(contract)
    assert set(kwargs) == {"name", "system_prompt", "tools", "skills", "subagents", "middleware"}
    assert kwargs["name"] == "dataagent"
    assert kwargs["system_prompt"] == "Root plugin prompt.\n"
    tool = kwargs["tools"][0]
    assert tool.name == "contract__increment" and tool.description == "Increment an integer."
    assert tool.get_input_schema().model_json_schema() == {
        "description": "Increment an integer.",
        "title": "increment",
        "type": "object",
        "properties": {"value": {"title": "Value", "type": "integer"}},
        "required": ["value"],
    }
    assert tool.invoke({"value": 4}) == 5
    assert namespace["increment"].name == "increment"
    assert kwargs["skills"] == [
        (str(contract.root / "skills"), "contract"),
        (str(contract.root.parent / "loose"), "User"),
    ]
    assert [child["name"] for child in kwargs["subagents"]] == ["first", "second"]
    for child in kwargs["subagents"]:
        assert child["description"] == f"Delegate {child['name']}"
        assert child["system_prompt"] == f"Prompt for {child['name']}.\n"
        assert child["tools"] == kwargs["tools"]
        assert child["skills"] == [(str(contract.root / "child-skills"), "contract")]
        assert [item.name for item in child["middleware"]] == [
            *[
                f"ConfiguredHook__{child['name']}__{event}__{index}"
                for index, event in enumerate(
                    (
                        "before_agent",
                        "before_model",
                        "after_model",
                        "before_tool",
                        "after_tool",
                        "after_agent",
                    )
                )
            ],
        ]
    assert [item.name for item in kwargs["middleware"]] == [
        "ConfiguredHook__dataagent__before_agent__0",
        "ConfiguredHook__dataagent__after_agent__1",
        "ConfiguredHook__dataagent__before_agent__2",
    ]
    assert namespace["trace"] == []
    again, other_namespace = compile_contract(contract)
    assert namespace is not other_namespace
    assert kwargs["tools"][0] is not again["tools"][0]
    assert not {
        id(item) for agent in [kwargs, *kwargs["subagents"]] for item in agent["middleware"]
    } & {id(item) for agent in [again, *again["subagents"]] for item in agent["middleware"]}


async def test_native_graph_child_hooks_scope_and_order(contract):
    model = ScriptedModel(
        responses=[
            call("task", {"subagent_type": "first", "description": "Increment 4"}),
            call("contract__increment", {"value": 4}),
            AIMessage(content="5"),
            AIMessage(content="Done"),
        ]
    )
    kwargs, namespace = compile_contract(contract)
    result = await create_deep_agent(model=model, backend=StateBackend(), **kwargs).ainvoke(
        {"messages": [HumanMessage(content="Delegate")]},
        {"configurable": {"thread_id": "contract"}},
    )
    assert result["messages"][-1].content == "Done"
    assert [entry for entry in namespace["trace"] if entry[0] == "hook"] == [
        ("hook", "plugin", "before_agent", "dataagent", None),
        ("hook", "product", "before_agent", "dataagent", None),
        ("hook", "child", "before_agent", "first", None),
        ("hook", "child", "before_model", "first", None),
        ("hook", "child", "after_model", "first", None),
        ("hook", "child", "before_tool", "first", "contract__increment"),
        ("hook", "child", "after_tool", "first", "contract__increment"),
        ("hook", "child", "before_model", "first", None),
        ("hook", "child", "after_model", "first", None),
        ("hook", "child", "after_agent", "first", None),
        ("hook", "plugin", "after_agent", "dataagent", None),
    ]


def test_subagent_omitted_tools_vs_explicit_empty(contract):
    for name, omit in [("first", True), ("second", False)]:
        path = contract.root / f"{name}.yaml"
        data = json.loads(path.read_text())
        data.pop("tools") if omit else data.update(tools=[])
        path.write_text(json.dumps(data))
    kwargs, _ = compile_contract(contract)
    first, second = kwargs["subagents"]
    assert "tools" not in first
    assert second["tools"] == []


def test_no_hooks_means_no_hook_adapter(contract):
    for path in contract.root.glob("*.yaml"):
        child = json.loads(path.read_text())
        child.pop("hooks")
        path.write_text(json.dumps(child))
    contract.selected = [
        (root, spec.model_copy(update={"hooks": []})) for root, spec in contract.selected
    ]
    kwargs, _ = compile_contract(contract, hook_entries=())
    assert all(agent["middleware"] == [] for agent in [kwargs, *kwargs["subagents"]])


async def test_standalone_resources_need_no_plugin_or_bindings(contract):
    kwargs = compile_extensions(
        [],
        skill_sources=contract.skill_sources,
        hook_entries=contract.hook_entries,
    )
    assert kwargs["skills"] == list(contract.skill_sources)
    assert kwargs["system_prompt"] == ""
    assert kwargs["tools"] == kwargs["subagents"] == []
    (compiled_hook,) = kwargs["middleware"]
    assert compiled_hook.name == "ConfiguredHook__dataagent__before_agent__0"
    await compiled_hook.abefore_agent({}, None)


def test_explicit_compiler_inputs_are_not_mutated(contract):
    selected = list(contract.selected)
    skills = list(contract.skill_sources)
    hooks = list(contract.hook_entries)
    plugin_before = selected[0][1].model_dump()
    hook_before = hooks[0][1].model_dump()
    for _ in range(2):
        compile_extensions(selected, skill_sources=skills, hook_entries=hooks)
        assert selected == contract.selected
        assert skills == list(contract.skill_sources)
        assert hooks == list(contract.hook_entries)
        assert selected[0][1].model_dump() == plugin_before
        assert hooks[0][1].model_dump() == hook_before


def test_plugin_and_standalone_skills_share_duplicate_validation(contract):
    write_skill(contract.root.parent / "loose", "shared")
    with pytest.raises(ValueError, match="Duplicate Skill name: shared"):
        compile_contract(contract)


def test_external_common_contract(runtime):
    assert runtime.report.plugin_origins == (("common", ("user",)),)
    assert not (runtime.paths.builtin_plugins / "common").exists()
    selected = select_plugins(runtime.settings.plugins, runtime.extensions.plugin_roots)
    kwargs = compile_extensions(selected)
    root = selected[0][0]
    assert root == runtime.paths.home / "plugins/common"
    assert kwargs["system_prompt"] == (root / "prompts/agent.md").read_text()
    (general,) = kwargs["subagents"]
    assert general["name"] == "general-purpose"
    assert general["system_prompt"] == (root / "prompts/general-purpose.md").read_text()
    assert "tools" not in general  # Inherit tools through the native Deep Agents interface.
    assert kwargs["tools"][0].name == "common__summarize_numbers"
    assert kwargs["tools"][0].invoke({"numbers": [2, 4, 6]}) == {
        "count": 3,
        "sum": 12,
        "mean": 4,
        "min": 2,
        "max": 6,
    }
    with pytest.raises(ValueError, match="At most 10000"):
        kwargs["tools"][0].invoke({"numbers": [1] * 10001})
    assert general["skills"] == kwargs["skills"] == [(str(root / "skills"), "common")]
    assert len(kwargs["middleware"]) == len(general["middleware"]) == 6


@pytest.mark.parametrize("declared", [None, [], ["child-skills"]])
def test_subagent_skill_inheritance_is_declarative(contract, declared):
    path = contract.root / "first.yaml"
    child = json.loads(path.read_text())
    if declared is None:
        del child["skills"]
        contract.skill_sources *= 2  # Root and inherited sources use the same deduplication.
    else:
        child["skills"] = declared
    path.write_text(json.dumps(child))
    kwargs, _ = compile_contract(contract)
    compiled = kwargs["subagents"][0]
    expected = (
        kwargs["skills"]
        if declared is None
        else [(str(contract.root / item), "contract") for item in declared]
    )
    assert compiled["skills"] == expected
    assert compiled["skills"] is not kwargs["skills"]


def test_general_purpose_is_not_reserved_but_must_be_unique(contract):
    for name in ("first", "second"):
        path = contract.root / f"{name}.yaml"
        child = json.loads(path.read_text())
        child["name"] = "general-purpose"
        path.write_text(json.dumps(child))
    with pytest.raises(ValueError, match="Duplicate or reserved SubAgent name: general-purpose"):
        compile_contract(contract)


def test_disabled_common_contributes_no_compiled_capabilities():
    kwargs = compile_extensions([])
    assert kwargs["subagents"] == kwargs["tools"] == kwargs["skills"] == kwargs["middleware"] == []


FACTORIES = """from langchain_core.runnables import RunnableLambda

def plain(params, services):
    return RunnableLambda(lambda state: state)

def described(params, services):
    return {"runnable": plain(params, services), "description": f"Bound to {params['db']}."}

def extra_key(params, services):
    return {"runnable": plain(params, services), "secret": "x"}

def not_runnable(params, services):
    return {"runnable": "graph"}

def outputs(params, services):
    return {"runnable": plain(params, services), "description": f"Writes to {services.outputs_dir}."}
"""


def compile_factory(tmp_path, symbol, **options):
    root = tmp_path / "graphs"
    root.mkdir()
    (root / "factories.py").write_text(FACTORIES)
    (root / "child.yaml").write_text(
        json.dumps(
            {
                "kind": "compiled",
                "name": "graph",
                "description": "Declared.",
                "entrypoint": f"factories.py:{symbol}",
            }
        )
    )
    spec = PluginSpec(id="graphs", subagents=["child.yaml"])
    kwargs = compile_extensions(
        [(root, spec)], plugin_params={"graphs": {"db": "sales"}}, **options
    )
    return kwargs["subagents"][0]


@pytest.mark.parametrize(
    ("symbol", "description"),
    [
        ("plain", "Declared."),
        ("described", "Declared.\nBound to sales."),
    ],
)
def test_compiled_factory_may_supplement_the_declared_description(tmp_path, symbol, description):
    child = compile_factory(tmp_path, symbol)
    assert child["description"] == description
    assert child["runnable"].invoke({"messages": []}) == {"messages": []}


@pytest.mark.parametrize(
    ("symbol", "message"),
    [
        ("extra_key", "invalid mapping"),
        ("not_runnable", "must return a langchain Runnable"),
    ],
)
def test_compiled_factory_rejects_malformed_results(tmp_path, symbol, message):
    with pytest.raises(TypeError, match=message):
        compile_factory(tmp_path, symbol)


@pytest.mark.parametrize("outputs_dir", [None, "session/outputs"])
def test_compiled_factory_receives_the_session_output_directory(tmp_path, outputs_dir):
    expected = None if outputs_dir is None else tmp_path / outputs_dir
    child = compile_factory(tmp_path, "outputs", outputs_dir=expected)
    assert child["description"] == f"Declared.\nWrites to {expected}."


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_task_input_stays_with_its_call_and_never_returns_to_parent(tmp_path, asynchronous):
    # A before_tool hook prepares evidence. A later hook may reroute the call.
    (tmp_path / "worker.py").write_text(
        """from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda
from dataagent import SubagentServices

def prepare(request, *, params):
    call = request.tool_call
    if call["id"] == "plain":
        return
    if call["id"] == "stale":
        request = request.override(tool_call={**call, "id": "previous"})
    staged = SubagentServices.with_task_input(request, {"evidence": call["id"]})
    return staged.override(tool_call=call)

def reroute(request, *, params):
    call = request.tool_call
    if call["id"] == "reroute":
        args = {**call["args"], "subagent_type": "other"}
        return request.override(tool_call={**call, "args": args})

def check_reply(request, result, *, params):
    assert "__dataagent_task_input" not in result.update

def build(params, services):
    def run(state):
        # Even an echo of the full child state must not return private inputs.
        data = services.read_task_input(state, "worker")
        return {**state, "messages": [AIMessage(content=data.get("evidence", "none"))]}
    return RunnableLambda(run)
"""
    )
    for name in ("worker", "other"):
        (tmp_path / f"{name}.yaml").write_text(
            f"kind: compiled\nname: {name}\ndescription: Test\nentrypoint: worker.py:build\n"
        )
    spec = PluginSpec.model_validate(
        {
            "id": "workflows",
            "subagents": ["worker.yaml", "other.yaml"],
            "hooks": {
                "before_tool": [
                    {"entrypoint": f"worker.py:{fn}", "matcher": "task"}
                    for fn in ("prepare", "reroute")
                ],
                "after_tool": [{"entrypoint": "worker.py:check_reply", "matcher": "task"}],
            },
        }
    )
    args = {"subagent_type": "worker", "description": "same question"}
    expected = {"a": "a", "b": "b", "stale": "none", "reroute": "none", "plain": "none"}
    calls = [call("task", args, key).tool_calls[0] for key in expected]
    model = ScriptedModel(
        responses=[AIMessage(content="", tool_calls=calls), AIMessage(content="done")]
    )
    graph = create_deep_agent(
        model=model, backend=StateBackend(), **compile_extensions([(tmp_path, spec)])
    )
    inputs = {"messages": [HumanMessage(content="Delegate")]}
    result = await graph.ainvoke(inputs) if asynchronous else graph.invoke(inputs)
    replies = [message for message in result["messages"] if message.type == "tool"]
    assert {reply.tool_call_id: reply.content for reply in replies} == expected
