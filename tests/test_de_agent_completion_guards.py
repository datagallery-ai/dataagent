"""Legacy completion guards, exercised with native model nodes and checkpoints."""

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import ScriptedModel, call, de_agent_middleware
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.types import Command

from dataagent.config.strict_yaml import read_yaml
from dataagent.core.graph import create_deep_agent
from dataagent.extensions.hitl import HITLContext
from dataagent.extensions.loading import PythonLoader

ROOT = Path(__file__).resolve().parents[1] / "dataagent/plugins/de-agent"


def sql_turn(identity="user"):
    return [
        HumanMessage(content="开发 SQL", id=identity),
        call(
            "write_file",
            {"file_path": "create_result.sql", "content": "CREATE TABLE db.result (id STRING)"},
            f"write-{identity}",
        ),
        ToolMessage(content="File created", tool_call_id=f"write-{identity}"),
    ]


def handler(name):
    return PythonLoader().load(ROOT, f"hitl/completion_guards.py:{name}")()


def context(message, options=None, state=None):
    host = SimpleNamespace(get_plugin_config=lambda _: {"hitl": options or {}})
    return HITLContext(
        state or {"messages": [HumanMessage(content="SQL", id="user"), message]},
        SimpleNamespace(context=host),
        None,
        "de-agent/guard",
        event="after_model",
    )


@pytest.mark.parametrize(
    "text,expected",
    [
        ("请选择源表。\n请确认使用哪个源表？", True),
        ("请您确认输出列清单。", True),
        ("您倾向 user_id 吗？", True),
        ("交付已完成。", False),
        ("说明中的问题？", False),
        ("", False),
    ],
)
def test_text_question_legacy_detection(text, expected):
    guard = handler("TextQuestionGuard")
    ctx = context(AIMessage(content=text))
    result = guard.trigger_policy(ctx, params={})
    assert result.triggered is expected


@pytest.mark.parametrize(
    "name,options",
    [
        ("TextQuestionGuard", {}),
        ("HumanFeedbackGuard", {}),
    ],
)
def test_tool_calls_never_trigger_completion_guards(name, options):
    assert not handler(name).trigger_policy(context(call("task", {}), options), params={}).triggered


@pytest.mark.parametrize(
    "name,options,cap",
    [
        ("TextQuestionGuard", {}, 2),
        ("HumanFeedbackGuard", {}, 1),
    ],
)
async def test_guard_caps_replay_and_new_user_turn(tmp_path, name, options, cap):
    content = "SQL 已保存。" if name == "HumanFeedbackGuard" else "请确认使用哪个源表？"
    spec = {
        "policies": [
            {
                "id": "guard",
                "at": "after_model",
                "handler": f"hitl/completion_guards.py:{name}",
                "params": options,
            }
        ]
    }
    config = {"configurable": {"thread_id": "guards"}}
    path = str(tmp_path / "checkpoint.sqlite")
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        graph = create_deep_agent(
            model=ScriptedModel(responses=[AIMessage(content=content)]),
            middleware=de_agent_middleware(ROOT, spec),
            checkpointer=saver,
        )
        result = await graph.ainvoke({"messages": sql_turn("first")}, config)
        assert result["__interrupt__"]
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        graph = create_deep_agent(
            model=ScriptedModel(responses=[AIMessage(content=content)] * (cap + 2)),
            middleware=de_agent_middleware(ROOT, spec),
            checkpointer=saver,
        )
        for _ in range(cap):
            result = await graph.ainvoke(
                Command(resume={result["__interrupt__"][0].id: "主键改为user_id，其余不变"}), config
            )
        assert not result.get("__interrupt__")
        state = (await graph.aget_state(config)).values
        assert state["plugin_de-agent"]["completion_guards"]["de-agent/guard"]["count"] == cap
        result = await graph.ainvoke({"messages": sql_turn("second")}, config)
        assert result["__interrupt__"]


def test_registered_final_confirmation_triggers_without_an_extra_flag_and_formats_conditions():
    guard = handler("HumanFeedbackGuard")
    ctx = context(None, state={"messages": [*sql_turn(), AIMessage(content="SQL 已保存。")]})
    assert guard.trigger_policy(ctx, params={}).triggered
    request = guard.interaction_builder(ctx, params={"conditions": ["列数", "口径"]})
    assert "• 列数" in request.question and "• 口径" in request.question
    assert request.options == ["确认交付"]


@pytest.mark.parametrize(
    "enabled,include_policy,expected",
    [
        (True, True, True),
        (True, False, False),
        (False, True, False),
    ],
)
@pytest.mark.parametrize(
    "name,content",
    [
        ("HumanFeedbackGuard", "done"),
        ("TextQuestionGuard", "请确认使用哪个源表？"),
    ],
)
async def test_completion_guards_are_controlled_by_policy_registration(
    enabled, include_policy, expected, name, content
):
    from langgraph.checkpoint.memory import InMemorySaver

    policy = {"id": "guard", "at": "after_model", "handler": f"hitl/completion_guards.py:{name}"}
    middleware = de_agent_middleware(
        ROOT, {"policies": [policy] if include_policy else []}, enabled=enabled
    )
    graph = create_deep_agent(
        model=ScriptedModel(responses=[AIMessage(content=content)]),
        middleware=middleware,
        checkpointer=InMemorySaver(),
    )
    result = await graph.ainvoke(
        {"messages": sql_turn()},
        {"configurable": {"thread_id": "policy-switch"}},
    )
    assert bool(result.get("__interrupt__")) is expected


def test_text_question_limit_remains_effective_without_a_separate_enable_flag():
    guard = handler("TextQuestionGuard")
    ctx = context(AIMessage(content="请确认使用哪个源表？"))
    assert guard.trigger_policy(ctx, params={}).triggered
    assert not guard.trigger_policy(ctx, params={"text_question_max_fires": 0}).triggered


def test_text_question_limit_is_not_read_from_business_config():
    guard = handler("TextQuestionGuard")
    ctx = context(AIMessage(content="请确认使用哪个源表？"), {"text_question_max_fires": 0})
    assert guard.trigger_policy(ctx, params={}).triggered
    assert not guard.trigger_policy(ctx, params={"text_question_max_fires": 0}).triggered


@pytest.mark.parametrize("answer", ["确认", " 确认。 ", "确认交付", "可以结束", "符合需求", "同意"])
async def test_explicit_sql_confirmation_ends_without_another_model_call(answer):
    mw = de_agent_middleware(
        ROOT,
        {
            "policies": [
                {
                    "id": "guard",
                    "at": "after_model",
                    "handler": "hitl/completion_guards.py:HumanFeedbackGuard",
                }
            ]
        },
    )
    model = ScriptedModel(
        responses=[AIMessage(content="SQL 已保存。"), AIMessage(content="术语解释")]
    )
    graph = create_deep_agent(model=model, middleware=mw, checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "accept"}}
    result = await graph.ainvoke({"messages": sql_turn()}, config)
    result = await graph.ainvoke(Command(resume={result["__interrupt__"][0].id: answer}), config)
    assert not result.get("__interrupt__")
    assert model.cursor == 1
    assert result["messages"][-1].content == "SQL 已保存。"
    prompt = "任务 B，请只解释术语。"
    result = await graph.ainvoke({"messages": [HumanMessage(content=prompt)]}, config)
    assert not result.get("__interrupt__")
    delivery, feedback, request = model.requests[-1][-3:]
    assert delivery.content == "SQL 已保存。"
    assert feedback.additional_kwargs.get("hitl_feedback")
    assert f"用户回答：\n{answer}" in feedback.content
    assert request.content == prompt


@pytest.mark.parametrize(
    "answer",
    ["交付", "不确认", "确认，但主键还要改为user_id", "先不要结束", "确认后还要改统计窗口"],
)
def test_ambiguous_or_modified_confirmation_replans(answer):
    guard = handler("HumanFeedbackGuard")
    ctx = context(None, state={"messages": [*sql_turn(), AIMessage(content="SQL 已保存。")]})
    decision = guard.trigger_policy(ctx, params={})
    resumed = guard.resume_handler(replace(ctx, decision=decision, answer=answer), params={})
    assert resumed.action == "replan"


@pytest.mark.parametrize(
    "name,args,result,status,expected",
    [
        (
            "de-agent__validate_word_roots",
            {"table_name": "ads_user"},
            '{"pass": true}',
            "success",
            False,
        ),
        ("de-agent__read_ir", {}, "DataTaskIR", "success", False),
        (
            "read_file",
            {"file_path": "insert_old.sql"},
            "INSERT INTO db.result SELECT 1",
            "success",
            False,
        ),
        ("write_file", {"file_path": "create_result.sql"}, "failed", "error", False),
        ("write_file", {"file_path": "report.md"}, "saved", "success", False),
        ("edit_file", {"file_path": "sql/insert_result.sql"}, "updated", "success", True),
        (
            "write_file",
            {
                "file_path": "modified_insert_sales.sql",
                "content": "WITH t AS (SELECT 1 AS id) INSERT OVERWRITE TABLE sales SELECT id FROM t",
            },
            "saved",
            "success",
            True,
        ),
        (
            "task",
            {"subagent_type": "metadata-recall"},
            '{"artifact_path": "insert_result.sql"}',
            "success",
            False,
        ),
        (
            "task",
            {"subagent_type": "nl2sql"},
            '{"artifact_path": "sql/insert_result.sql"}',
            "success",
            True,
        ),
        (
            "task",
            {"subagent_type": "nl2sql"},
            '{"error": "failed", "artifact_path": "sql/insert_result.sql"}',
            "success",
            False,
        ),
    ],
)
def test_final_confirmation_requires_current_turn_sql_production(
    name, args, result, status, expected
):
    guard = handler("HumanFeedbackGuard")
    messages = [
        HumanMessage(content="处理当前请求", id="user"),
        call(name, args, "work"),
        ToolMessage(content=result, tool_call_id="work", status=status),
        AIMessage(content="本次操作已完成。"),
    ]
    assert (
        guard.trigger_policy(context(None, state={"messages": messages}), params={}).triggered
        is expected
    )


@pytest.mark.parametrize(
    "ddl,dml,expected",
    [
        ("create_sales.sql", "insert_sales.sql", True),
        ("alter_sales.sql", "modified_insert_sales.sql", True),
        ("alter_sales.md", "modified_insert_sales.txt", False),
    ],
)
def test_final_confirmation_classifies_both_delivery_files(tmp_path, ddl, dml, expected):
    definition = (
        "CREATE TABLE sales (id INT)"
        if ddl.startswith("create_")
        else "ALTER TABLE sales ADD COLUMNS (id INT)"
    )
    messages = [HumanMessage(content="开发 SQL", id="user")]
    for name, content in [(ddl, definition), (dml, "INSERT INTO sales SELECT 1")]:
        messages.extend(
            [
                call("write_file", {"file_path": f"sql/{name}", "content": content}, name),
                ToolMessage(content="File created", tool_call_id=name),
            ]
        )
    messages.append(AIMessage(content="已保存文件。"))
    ctx = context(None, state={"messages": messages})
    ctx.runtime.context.session = SimpleNamespace(outputs=tmp_path)
    decision = handler("HumanFeedbackGuard").trigger_policy(ctx, params={})
    assert decision.triggered is expected
    paths = [str(tmp_path.resolve() / "sql" / name) for name in (ddl, dml)]
    assert decision.payload["artifacts"] == (paths if expected else [])


@pytest.mark.parametrize(
    "status,changed_files,tool_status,expected",
    [
        (
            "PASS",
            ["create_sales.sql", "report.json", "../insert_other.sql", "insert_sales.sql"],
            "success",
            ["create_sales.sql", "insert_sales.sql"],
        ),
        ("PASS", [], "success", []),
        ("BLOCKED", ["insert_sales.sql"], "success", []),
        ("ERROR", ["insert_sales.sql"], "success", []),
        ("PASS", ["insert_sales.sql"], "error", []),
        ("PASS", ["report.json", "../insert_other.sql"], "success", []),
    ],
)
def test_checker_only_counts_published_sql(tmp_path, status, changed_files, tool_status, expected):
    paths = [str(tmp_path / name) for name in changed_files]
    result = {"status": status, "changed_files": paths}
    messages = [
        *sql_turn(),
        AIMessage(content="交付完毕"),
        HumanMessage(content="检查并修复之前的 SQL", id="repair"),
        call("de-agent__check_and_repair_sql", {}, "check"),
        ToolMessage(content=json.dumps(result), tool_call_id="check", status=tool_status),
        AIMessage(content="检查结束。"),
    ]
    ctx = context(None, state={"messages": messages})
    ctx.runtime.context.session = SimpleNamespace(outputs=tmp_path)
    decision = handler("HumanFeedbackGuard").trigger_policy(ctx, params={})
    assert decision.triggered is bool(expected)
    assert decision.payload["artifacts"] == [str(tmp_path.resolve() / name) for name in expected]


def test_prior_sql_delivery_does_not_trigger_word_root_or_explanation_turn():
    guard = handler("HumanFeedbackGuard")
    messages = [
        *sql_turn(),
        AIMessage(content="交付完毕"),
        HumanMessage(content="帮我校验ads_user的词根", id="new"),
        AIMessage(content="词根校验通过。"),
    ]
    assert not guard.trigger_policy(
        context(None, state={"messages": messages}), params={}
    ).triggered
    messages[-1] = AIMessage(content="SQL 的含义是：\n```sql\nSELECT 1\n```")
    assert not guard.trigger_policy(
        context(None, state={"messages": messages}), params={}
    ).triggered


def test_intermediate_question_does_not_also_prepare_final_confirmation():
    messages = [*sql_turn(), AIMessage(content="请确认主键使用user_id还是imei？")]
    assert (
        not handler("HumanFeedbackGuard")
        .trigger_policy(context(None, state={"messages": messages}), params={})
        .triggered
    )


def test_reminders_and_history_compaction_do_not_reset_the_confirmation_cap():
    guard = handler("HumanFeedbackGuard")
    messages = [
        HumanMessage(content="上一个任务", id="old"),
        *sql_turn(),
        AIMessage(content="SQL 已保存。"),
    ]
    ctx = context(None, state={"messages": messages})
    decision = guard.trigger_policy(ctx, params={})
    resumed = guard.resume_handler(
        replace(ctx, decision=decision, answer="主键改为user_id"), params={}
    )
    messages = [
        *messages[1:-1],
        HumanMessage(content="请尽快完成 SQL", id="delivery_deadline_test"),
        AIMessage(content="修改已完成。"),
    ]
    state = {"messages": messages, **resumed.state_update}
    assert not guard.trigger_policy(context(None, state=state), params={}).triggered


async def test_word_root_tool_result_finishes_without_final_delivery_interrupt():
    @tool
    def validate_word_roots(name: str) -> str:
        """Validate an identifier without producing SQL."""
        return json.dumps({"name": name, "pass": True})

    mw = de_agent_middleware(ROOT, read_yaml(ROOT / ".plugin.yaml")["hitl"])
    model = ScriptedModel(
        responses=[
            call("validate_word_roots", {"name": "ads_user"}),
            AIMessage(content="词根校验通过。"),
        ]
    )
    graph = create_deep_agent(
        model=model, tools=[validate_word_roots], middleware=mw, checkpointer=InMemorySaver()
    )
    result = await graph.ainvoke(
        {"messages": [HumanMessage(content="只做词根校验，不开发SQL")]},
        {"configurable": {"thread_id": "word-root"}},
        context=SimpleNamespace(get_plugin_config=lambda _: {"data_task_ir": {"enabled": False}}),
    )
    assert not result.get("__interrupt__")
    assert model.cursor == 2
    assert result["messages"][-1].content == "词根校验通过。"


@pytest.mark.parametrize(
    "content",
    [
        "请确认使用哪个主键？\n- 方案 A：imei_sha256\n- 方案 B：imei",
        "请问过去365天是否包含当天？\n回答后才能继续。",
    ],
)
def test_clarification_followed_by_choices_is_not_a_final_delivery(content):
    ctx = context(None, state={"messages": [*sql_turn(), AIMessage(content=content)]})
    assert handler("TextQuestionGuard").trigger_policy(ctx, params={}).triggered
    assert not handler("HumanFeedbackGuard").trigger_policy(ctx, params={}).triggered


@pytest.mark.parametrize(
    "content",
    [
        "SQL 已生成。\n```sql\n-- 请确认主键使用user_id？\nINSERT INTO db.result SELECT 1\n```",
        "> 上次的问题：请确认主键使用user_id？\nSQL 已生成。",
    ],
)
def test_quoted_questions_and_sql_comments_do_not_block_actual_delivery(content):
    ctx = context(None, state={"messages": [*sql_turn(), AIMessage(content=content)]})
    assert not handler("TextQuestionGuard").trigger_policy(ctx, params={}).triggered
    assert handler("HumanFeedbackGuard").trigger_policy(ctx, params={}).triggered


@pytest.mark.parametrize(
    "content,result,status,expected",
    [
        ("", "saved", "success", True),
        ("-- 暂未生成SQL", "saved", "success", True),
        ("TODO: 待确认主键后生成SQL", "saved", "success", True),
        ("CREATE TABLE db.result (id STRING)", '{"file_written":false}', "success", False),
        ("CREATE TABLE db.result (id STRING)", '{"ok":false,"error":"denied"}', "success", False),
        ("CREATE TABLE db.result (id STRING)", "Error: file exists", "success", False),
        ("CREATE TABLE db.result (id STRING)", '{"status":"BLOCKED"}', "success", False),
        ("CREATE TABLE db.result (id STRING)", "denied", "error", False),
    ],
)
def test_sql_delivery_depends_on_write_success_not_content(content, result, status, expected):
    messages = [
        HumanMessage(content="开发SQL", id="user"),
        call("write_file", {"file_path": "create_result.sql", "content": content}, "write"),
        ToolMessage(content=result, tool_call_id="write", status=status),
        AIMessage(content="处理结束。"),
    ]
    ctx = context(None, state={"messages": messages})
    assert handler("HumanFeedbackGuard").trigger_policy(ctx, params={}).triggered is expected


def test_a_later_failed_edit_invalidates_the_earlier_delivery_candidate():
    messages = [
        *sql_turn(),
        call(
            "edit_file",
            {
                "file_path": "create_result.sql",
                "old_string": "id STRING",
                "new_string": "id UNKNOWN",
            },
            "edit",
        ),
        ToolMessage(content="DDL validation failed", tool_call_id="edit", status="error"),
        AIMessage(content="SQL 修改未通过检查，暂不能交付。"),
    ]
    assert (
        not handler("HumanFeedbackGuard")
        .trigger_policy(context(None, state={"messages": messages}), params={})
        .triggered
    )


@pytest.mark.parametrize(
    "question",
    [
        "请确认最终 SQL 交付结果是否满足需求？",
        "最终输出表要包含 device_id 吗？",
    ],
)
async def test_model_requested_feedback_does_not_count_as_policy_confirmation(question):
    responses = [
        call(
            "write_file",
            {"file_path": "create_result.sql", "content": "CREATE TABLE db.result (id STRING)"},
            "write",
        ),
        call("request_human_feedback", {"question": question}, "ask"),
    ]
    model = ScriptedModel(responses=[*responses, AIMessage(content="SQL 已保存，交付说明如上。")])
    mw = de_agent_middleware(ROOT, read_yaml(ROOT / ".plugin.yaml")["hitl"])
    graph = create_deep_agent(model=model, middleware=mw, checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "final-review"}}
    host = SimpleNamespace(get_plugin_config=lambda _: {"data_task_ir": {"enabled": False}})
    result = await graph.ainvoke(
        {"messages": [HumanMessage(content="开发SQL")]}, config, context=host
    )
    assert result["__interrupt__"][0].value["at"] == "model_request"
    result = await graph.ainvoke(
        Command(resume={result["__interrupt__"][0].id: "使用user_id，按这个方案交付"}),
        config,
        context=host,
    )
    assert result["__interrupt__"][0].value["policy_id"] == "de-agent/human_feedback_guard"
    assert model.cursor == 3
    result = await graph.ainvoke(
        Command(resume={result["__interrupt__"][0].id: "确认"}), config, context=host
    )
    assert not result.get("__interrupt__")
    assert model.cursor == 3


@pytest.mark.parametrize(
    ("edit_path", "status", "expected_count"),
    [
        ("sql/insert_result.sql", "error", 0),
        ("sql/insert_result.sql", "success", 1),
        ("archive/insert_result.sql", "error", 1),
    ],
)
def test_nl2sql_and_edits_share_session_paths(tmp_path, edit_path, status, expected_count):
    artifact = tmp_path / "sql/insert_result.sql"
    messages = [
        HumanMessage(content="开发 SQL", id="user"),
        call("task", {"subagent_type": "nl2sql"}, "generate"),
        ToolMessage(content=json.dumps({"artifact_path": str(artifact)}), tool_call_id="generate"),
        call("edit_file", {"file_path": edit_path}, "edit"),
        ToolMessage(content="edit result", tool_call_id="edit", status=status),
        AIMessage(content="处理结束。"),
    ]
    ctx = context(None, state={"messages": messages})
    ctx.runtime.context.session = SimpleNamespace(outputs=tmp_path)
    decision = handler("HumanFeedbackGuard").trigger_policy(ctx, params={})
    assert decision.triggered == bool(expected_count)
    assert len(decision.payload["artifacts"]) == expected_count


@pytest.mark.parametrize("kind", ["relative", "absolute", "symlink"])
def test_sql_delivery_ignores_paths_outside_session_outputs(tmp_path, kind):
    outputs = tmp_path / "session" / "outputs"
    outputs.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    artifact = outside / "insert_result.sql"
    artifact.write_text("INSERT INTO db.result SELECT 1")
    if kind == "absolute":
        request = call("task", {"subagent_type": "nl2sql"}, "work")
        result = json.dumps({"artifact_path": str(artifact)})
    else:
        path = "../../outside/insert_result.sql"
        if kind == "symlink":
            (outputs / "link").symlink_to(outside, target_is_directory=True)
            path = "link/insert_result.sql"
        request = call("edit_file", {"file_path": path}, "work")
        result = "updated"
    messages = [
        HumanMessage(content="开发 SQL", id="user"),
        request,
        ToolMessage(content=result, tool_call_id="work"),
        AIMessage(content="处理结束。"),
    ]
    ctx = context(None, state={"messages": messages})
    ctx.runtime.context.session = SimpleNamespace(outputs=outputs)
    decision = handler("HumanFeedbackGuard").trigger_policy(ctx, params={})
    assert not decision.triggered
    assert decision.payload["artifacts"] == []
