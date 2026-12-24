from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import ScriptedModel, call, de_agent_middleware
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.runnables import RunnableLambda
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from dataagent.config.declarations import HITLConfig, HookSpec
from dataagent.core.graph import create_deep_agent
from dataagent.extensions.hitl import HITLContext
from dataagent.extensions.hooks import compile_hook
from dataagent.extensions.loading import PythonLoader
from dataagent.extensions.plugin_state import _make_reducer

ROOT = Path(__file__).resolve().parents[1] / "dataagent/plugins/de-agent"


def host(tmp_path, config, *, hitl_enabled=True, auto=False):
    cache = {}
    return SimpleNamespace(
        session=SimpleNamespace(outputs=tmp_path),
        get_plugin_config=lambda _: config,
        get_plugin_hitl_config=lambda _: HITLConfig(enabled=hitl_enabled, hitl_auto_resolve=auto),
        get_plugin_state=lambda _: cache,
    )


async def test_delivery_guard_replans_twice_on_native_graph(tmp_path):
    fn = PythonLoader().load(ROOT, "hooks/delivery.py:delivery_guard")
    mw = compile_hook(
        HookSpec(event="after_model", entrypoint="hooks/delivery.py:delivery_guard"),
        fn,
        name="delivery",
    )
    model = ScriptedModel(
        responses=[
            AIMessage(content="done"),
            AIMessage(content="retry"),
            AIMessage(content="cannot deliver"),
        ]
    )
    graph = create_deep_agent(model=model, middleware=[mw])
    result = await graph.ainvoke(
        {"messages": [HumanMessage(content="开发特征")]},
        context=host(tmp_path, {}, auto=True),
    )
    assert model.cursor == 3
    assert result["messages"][-1].content == "cannot deliver"


def test_deadline_injects_once_per_task(tmp_path):
    fn = PythonLoader().load(ROOT, "hooks/delivery.py:deadline")
    ctx = host(tmp_path, {"delivery": {"max_model_calls": 2}})
    state = {"messages": [HumanMessage(content="开发特征")]}
    result = fn(state, SimpleNamespace(context=ctx), params={})
    assert "create_*.sql" in result["messages"][0].content
    assert fn(state, SimpleNamespace(context=ctx), params={}) is None


def test_rejected_sources_are_session_scoped(tmp_path):
    loader = PythonLoader()
    record = loader.load(ROOT, "utils/feedback.py:record_feedback")
    filter_ = record.__globals__["filter_candidates"]
    ctx = host(tmp_path, {})
    record(ctx, "不要使用 db.old，它不是累计次数口径")
    assert filter_(ctx, [{"table": "db.old"}, {"table": "db.new"}]) == [{"table": "db.new"}]
    other = tmp_path / "other"
    other.mkdir()
    assert filter_(host(other, {}), [{"table": "db.old"}]) == [{"table": "db.old"}]


@pytest.mark.parametrize("limit", ["default", 1, 3, "2", 0, -1, "invalid", None])
async def test_caliber_review_is_once_per_ir_task(tmp_path, monkeypatch, limit):
    cls = PythonLoader().load(ROOT, "hitl/caliber_review.py:CaliberReview")
    module = cls.trigger_policy.__globals__
    fields = [
        {
            "field_id": "identity",
            "value": {"components": [{"field_ref": "user_id"}]},
            "unresolved": [],
        }
    ]
    cache = {"session": {"snapshot": {"task_id": "task1"}}, "ir_field_values": fields}
    options = {"enabled": True, "enable_ir_caliber_review": True}
    if limit != "default":
        options["hitl_caliber_review_max_fires"] = limit
    ctx = host(tmp_path, {"data_task_ir": options})
    ctx.get_plugin_state = lambda _: {"data_task_ir": cache}

    refreshes = []

    async def ready(*args):
        refreshes.append(True)

    monkeypatch.setattr(module["core"], "ensure_ir_ready", ready)
    state = {
        "messages": [
            AIMessage(
                content="",
                tool_calls=[{"name": "task", "args": {"subagent_type": "nl2sql"}, "id": "sql"}],
            )
        ]
    }
    context = HITLContext(
        state, SimpleNamespace(context=ctx), None, "de-agent/review", event="after_model"
    )
    guard = cls()
    options["enable_ir_hitl"] = False
    assert not (await guard.trigger_policy(context, params={})).triggered
    assert not refreshes
    options.pop("enable_ir_hitl")  # Default remains enabled for existing configurations.
    cap = int(limit) if limit in (1, 3, "2") else 1
    state["plugin_de-agent"] = {"ir_caliber_review_fires": {"task1": cap, "other": 99}}
    assert not (await guard.trigger_policy(context, params={})).triggered
    if cap > 1:
        state["plugin_de-agent"]["ir_caliber_review_fires"]["task1"] = cap - 1
        assert (await guard.trigger_policy(context, params={})).payload["fire_count"] == cap
    # Another task's exhausted budget must not prevent this task's review.
    state["plugin_de-agent"]["ir_caliber_review_fires"] = {"other": 99}
    decision = await guard.trigger_policy(context, params={})
    assert decision.triggered
    assert decision.payload["fire_count"] == 1
    context = replace(context, decision=decision, answer="按 user_id")
    resume = guard.resume_handler(context, params={})
    assert resume.state_update["plugin_de-agent"]["ir_caliber_review_fires"] == {
        "task1": 1,
    }
    merge = _make_reducer("de-agent", PythonLoader().load(ROOT, "state.py:DeAgentState"))
    state["plugin_de-agent"] = merge(
        state["plugin_de-agent"], resume.state_update["plugin_de-agent"]
    )
    assert guard.resume_handler(context, params={}).state_update == resume.state_update
    assert not (await guard.trigger_policy(context, params={})).triggered
    cache["session"]["snapshot"]["task_id"] = "task2"
    next_task = await guard.trigger_policy(context, params={})
    assert next_task.triggered and next_task.payload["fire_count"] == 1
    next_reply = guard.resume_handler(
        replace(context, decision=next_task, answer="按 device_id"), params={}
    )
    updated = merge(state["plugin_de-agent"], next_reply.state_update["plugin_de-agent"])
    assert updated["ir_caliber_reviews"] == {"task1": True, "task2": True}
    assert updated["ir_caliber_review_fires"] == {"other": 99, "task1": 1, "task2": 1}
    assert updated["ir_caliber_feedback"]["task1"]["content"] == "按 user_id"
    assert updated["ir_caliber_feedback"]["task2"]["content"] == "按 device_id"


async def test_caliber_review_count_survives_native_interrupt_replay(tmp_path, monkeypatch):
    cls = PythonLoader().load(ROOT, "hitl/caliber_review.py:CaliberReview")
    cache = {
        "session": {"snapshot": {"task_id": "task1"}},
        "ir_field_values": [
            {"field_id": "identity", "value": {"components": [{"field_ref": "user_id"}]}}
        ],
    }
    context = host(tmp_path, {"data_task_ir": {"enabled": True, "enable_ir_caliber_review": True}})
    context.get_plugin_state = lambda _: {"data_task_ir": cache}

    async def ready(*args):
        pass

    monkeypatch.setattr(cls.trigger_policy.__globals__["core"], "ensure_ir_ready", ready)
    middleware = de_agent_middleware(
        ROOT,
        {
            "policies": [
                {
                    "id": "ir_caliber_review",
                    "at": "after_model",
                    "handler": "hitl/caliber_review.py:CaliberReview",
                }
            ]
        },
    )
    middleware[-1].policies = {
        key: replace(policy, handler=cls()) for key, policy in middleware[-1].policies.items()
    }
    graph = create_deep_agent(
        model=ScriptedModel(
            responses=[
                call("task", {"subagent_type": "nl2sql", "description": "SQL"}, "sql1"),
                call("task", {"subagent_type": "nl2sql", "description": "SQL"}, "sql2"),
                AIMessage(content="done"),
            ]
        ),
        middleware=middleware,
        subagents=[
            {
                "name": "nl2sql",
                "description": "SQL",
                "runnable": RunnableLambda(lambda s: {"messages": [AIMessage(content="SQL")]}),
            }
        ],
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": "review-replay"}}
    result = await graph.ainvoke({"messages": [("user", "SQL")]}, config, context=context)
    interrupt_id = result["__interrupt__"][0].id
    replay = await graph.ainvoke(None, config, context=context)
    assert replay["__interrupt__"][0].id == interrupt_id
    result = await graph.ainvoke(Command(resume={interrupt_id: "确认"}), config, context=context)
    assert not result.get("__interrupt__")
    saved = (await graph.aget_state(config)).values
    assert "ir_caliber_review_fires" not in saved
    assert saved["plugin_de-agent"]["ir_caliber_review_fires"] == {"task1": 1}
    assert saved["plugin_de-agent"]["ir_caliber_reviews"] == {"task1": True}
    records = list(saved["hitl_history"].values())
    assert len(records) == 1 and records[0]["policy"]["payload"]["fire_count"] == 1


async def test_semantic_enforcement_overrides_warn_consistency(tmp_path, monkeypatch):
    core = PythonLoader().load(ROOT, "hooks/ir.py:core")
    options = {
        "data_task_ir": {
            "enabled": True,
            "consistency_policy": "warn",
            "semantic_check_policy": "enforce",
        }
    }
    context = host(tmp_path, options)
    cache = {}
    context.get_plugin_state = lambda _: {"data_task_ir": cache}
    context.get_model = lambda _: None

    async def consistent(*args):
        return {"consistent": True, "warnings": []}, "{}"

    monkeypatch.setattr(core, "ainvoke_json_object", consistent)
    monkeypatch.setattr(
        core, "collect_ir_semantic_warnings", lambda *a, **k: ["关联键不能替代统计主体"]
    )
    warnings, completed = await core._ir_consistency_gate(
        context, user_query="每个应用", tool_evidence="", field_results=[]
    )
    assert completed and "关联键不能替代统计主体" in warnings
    assert core.ir_consistency_policy(context) == "enforce"
    options["data_task_ir"]["semantic_check_policy"] = "warn"
    assert core.ir_consistency_policy(context) == "warn"


async def test_best_effort_review_and_feedback_record(tmp_path, monkeypatch):
    cls = PythonLoader().load(ROOT, "hitl/caliber_review.py:CaliberReview")
    cache = {
        "session": {"snapshot": {"task_id": "task1", "queries": ["SQL"]}},
        "ir_field_values": [
            {
                "field_id": "identity",
                "value": {},
                "unresolved": ["主键未定"],
                "question": "用哪个主键？",
            }
        ],
    }
    host_context = host(
        tmp_path, {"data_task_ir": {"enabled": True, "enable_ir_caliber_review": True}}
    )
    host_context.get_plugin_state = lambda _: {"data_task_ir": cache}

    async def ready(*args):
        pass

    monkeypatch.setattr(cls.trigger_policy.__globals__["core"], "ensure_ir_ready", ready)
    state = {
        "messages": [
            AIMessage(
                content="",
                tool_calls=[{"name": "task", "args": {"subagent_type": "nl2sql"}, "id": "sql"}],
            )
        ]
    }
    context = HITLContext(
        state, SimpleNamespace(context=host_context), None, "de-agent/review", event="after_model"
    )
    guard = cls()
    assert not (await guard.trigger_policy(context, params={})).triggered
    cache["ir_hitl_best_effort"] = True
    decision = await guard.trigger_policy(context, params={})
    assert decision.triggered and "尚有未确认项" in decision.payload["question"]
    resume = guard.resume_handler(
        replace(context, decision=decision, answer="只统计有效事件"), params={}
    )
    assert (
        resume.state_update["plugin_de-agent"]["ir_caliber_feedback"]["task1"]["content"]
        == "只统计有效事件"
    )
    assert (
        resume.state_update["plugin_de-agent"]["ir_caliber_feedback"]["task1"]["query_index"] == 1
    )


@pytest.mark.parametrize(
    "enabled,auto,expected",
    [(False, False, False), (False, True, False), (True, False, False), (True, True, True)],
)
def test_delivery_guard_requires_unattended_hitl(tmp_path, enabled, auto, expected):
    guard = PythonLoader().load(ROOT, "hooks/delivery.py:delivery_guard")
    context = host(tmp_path, {}, hitl_enabled=enabled, auto=auto)
    state = {"messages": [AIMessage(content="done")]}
    result = guard(state, SimpleNamespace(context=context), params={})
    assert (result is not None) is expected
    assert (tmp_path / ".runtime/delivery-guard.json").exists() is expected


@pytest.mark.parametrize(
    "files,issue",
    [
        (
            {
                "create_a.sql": "CREATE TABLE db.a (id INT)",
                "insert_b.sql": "INSERT INTO db.b SELECT 1",
            },
            True,
        ),
        (
            {
                "create_a.sql": "CREATE TABLE db.a (id INT)",
                "insert_other.sql": "INSERT INTO db.a SELECT 1",
            },
            False,
        ),
        (
            {
                "create_a.sql": "CREATE TABLE `db`.`a` (id INT)",
                "insert_a.sql": "INSERT OVERWRITE TABLE db.a SELECT 1",
            },
            False,
        ),
        (
            {
                "alter_a.sql": "ALTER TABLE db.a ADD COLUMNS (id INT)",
                "modified_insert_a.sql": "INSERT INTO db.a SELECT 1",
            },
            False,
        ),
        (
            {
                "alter_a.sql": "ALTER TABLE db.a ADD COLUMNS (id INT)",
                "modified_insert_b.sql": "INSERT INTO db.b SELECT 1",
            },
            True,
        ),
        ({"alter_a.md": "ALTER TABLE db.a ADD COLUMNS (id INT)"}, True),
        (
            {
                "create_a.sql": "CREATE TABLE db.a (id INT)",
                "create_b.sql": "CREATE TABLE db.b (id INT)",
                "insert_a.sql": "INSERT INTO db.a SELECT 1",
            },
            True,
        ),
        (
            {
                "create_a.sql": "-- comment\n/* comment */ ;",
                "insert_a.sql": "INSERT INTO db.a SELECT 1",
            },
            True,
        ),
        ({"create_a.sql": "CREATE TABLE db.a (id INT)", "insert_a.sql": "/* comment */;"}, True),
    ],
)
def test_delivery_guard_legacy_pairing(tmp_path, files, issue):
    guard = PythonLoader().load(ROOT, "hooks/delivery.py:delivery_guard")
    for name, content in files.items():
        (tmp_path / name).write_text(content)
    result = guard(
        {"messages": [AIMessage(content="done")]},
        SimpleNamespace(context=host(tmp_path, {}, auto=True)),
        params={},
    )
    assert (result is not None) is issue


def test_delivery_guard_shares_cap_between_pairing_and_sources_across_contexts(tmp_path):
    guard = PythonLoader().load(ROOT, "hooks/delivery.py:delivery_guard")
    state = {
        "messages": [AIMessage(content="done")],
        "hitl_history": {"one": {"question": "确认 db.source？", "answer": "确认"}},
    }
    assert (
        guard(state, SimpleNamespace(context=host(tmp_path, {}, auto=True)), params={}) is not None
    )
    (tmp_path / "create_a.sql").write_text("CREATE TABLE db.a (id INT)")
    (tmp_path / "insert_a.sql").write_text("INSERT INTO db.a SELECT * FROM db.other")
    result = guard(state, SimpleNamespace(context=host(tmp_path, {}, auto=True)), params={})
    assert "db.source" in result.update["messages"][0].content
    assert "最后一次" in result.update["messages"][0].content
    state["messages"].insert(0, HumanMessage(content="follow up"))
    assert guard(state, SimpleNamespace(context=host(tmp_path, {}, auto=True)), params={}) is None
