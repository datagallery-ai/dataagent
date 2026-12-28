"""Run the example on a real graph with scripted LLMs and no external services."""

import csv
from pathlib import Path

import pytest
from conftest import ScriptedModel, call
from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from dataagent import AgentContext, LaunchOptions, prepare_runtime
from dataagent.config.plugins import resolve_plugins
from dataagent.core.graph import create_deep_agent
from dataagent.extensions.compiler import compile_extensions

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/hitl"
PROFILE = "data-analysis__profile_orders"
QUERY = "data-analysis__query_orders"
REPORT = "data-analysis__write_report"
CONFIG = {"configurable": {"thread_id": "demo"}}


@pytest.fixture
def demo(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "demo")
    monkeypatch.setenv("LLM_API_KEY", "test")
    monkeypatch.setenv("LLM_BASE_URL", "https://example.invalid/v1")
    host = prepare_runtime(LaunchOptions(cwd=tmp_path, config=EXAMPLE / "config.example.yaml"))
    plugins = resolve_plugins(host.settings.plugins, host.extensions.plugin_roots)
    assert [spec.id for _, spec in plugins] == ["general-guard", "data-analysis"]
    helper = ScriptedModel(responses=[AIMessage(content="你希望按哪种口径处理？")] * 15)
    context = AgentContext(host, model=helper)

    def build(responses, *, tools=(), only=None):
        selected = [(root, spec) for root, spec in plugins if not only or spec.id == only]
        return create_deep_agent(
            model=ScriptedModel(responses=responses),
            checkpointer=InMemorySaver(),
            context_schema=AgentContext,
            **compile_extensions(selected, mcp_tools=tools),
        )

    return build, context


def answer(result, **answers):
    pending = result["__interrupt__"]
    keys = [item.value.get("policy_id", "model_request").split("/")[-1] for item in pending]
    assert sorted(keys) == sorted(answers)
    return Command(resume={item.id: answers[key] for item, key in zip(pending, keys)})


def parallel_profiles():
    return AIMessage(
        content="",
        tool_calls=[
            call(PROFILE, {"source": source}).tool_calls[0] for source in ("online", "offline")
        ],
    )


async def test_combined_clarification_accepts_one_free_text_reply(demo):
    build, context = demo
    question = "1. 销售额采用什么口径？\n2. 是否单列退款？\n请逐项回答。"
    graph = build(
        [
            call("request_human_feedback", {"question": question}),
            AIMessage(content="已确认统计口径。"),
        ]
    )
    result = await graph.ainvoke(
        {"messages": [("user", "分析线上销售额")]}, CONFIG, context=context
    )
    (pending,) = result["__interrupt__"]
    assert pending.value["message"] == question
    assert pending.value["options"] == []
    reply = "1. 按实付扣除退款计算。\n2. 单列退款。"
    result = await graph.ainvoke(answer(result, model_request=reply), CONFIG, context=context)
    assert result["messages"][-2].content == reply


async def test_analysis_workflow(demo):
    build, context = demo
    sql = "SELECT source, count(*) AS n FROM orders GROUP BY source ORDER BY source"
    graph = build(
        [
            call("request_human_feedback", {"question": "统计笔数还是金额？"}),
            parallel_profiles(),
            call(QUERY, {"sql": sql}),
            call(REPORT, {"analysis": "两个渠道的订单笔数。"}),
            AIMessage(content="报告已生成。"),
            call(
                QUERY,
                {"sql": "SELECT count(*), sum(is_outlier) FROM orders", "include_outliers": True},
            ),
            call(REPORT, {"analysis": "补充了大额订单差异说明。"}),
            AIMessage(content="报告已更新。"),
            AIMessage(content="SQL 是一种查询语言。"),
        ]
    )

    async def run(data):
        return await graph.ainvoke(data, CONFIG, context=context)

    result = await run({"messages": [("user", "按地区分析订单，导出报告")]})
    result = await run(answer(result, **{"data-source": "合并两个来源"}))
    result = await run(answer(result, model_request="统计笔数"))
    assert all("你希望按哪种口径处理" in item.value["message"] for item in result["__interrupt__"])
    result = await run(
        answer(result, duplicates="保留最新版本，去除 4 条旧记录", outliers="排除这 3 笔大额订单")
    )
    assert "仍有 3 笔" in result["__interrupt__"][0].value["message"]
    result = await run(answer(result, **{"missing-region": "补全 2 笔，其余归入未知地区"}))
    result = await run(answer(result, **{"region-definition": "保留原口径并注明差异"}))
    assert sql in result["__interrupt__"][0].value["message"]
    result = await run(answer(result, **{"query-plan": "执行当前查询"}))
    outputs = context.session.outputs
    (csv_file,) = outputs.glob("orders-*.csv")
    with csv_file.open(encoding="utf-8-sig") as file:
        assert list(csv.reader(file)) == [["source", "n"], ["offline", "57"], ["online", "60"]]
    assert "其中 1 条地区未知" in result["__interrupt__"][0].value["message"]
    result = await run(answer(result, delivery="把排除的大额订单加回来对比"))
    assert "重新纳入大额订单" in result["__interrupt__"][0].value["message"]
    result = await run(answer(result, **{"query-plan": "执行当前查询"}))
    (update,) = set(outputs.glob("orders-*.csv")) - {csv_file}
    with update.open(encoding="utf-8-sig") as file:
        assert list(csv.reader(file))[1] == ["120", "3"]
    result = await run(answer(result, delivery="确认交付"))
    assert not result.get("__interrupt__")
    assert len(list(outputs.glob("report-*.md"))) == 2
    result = await run({"messages": [("user", "解释一下 SQL")]})
    assert not result.get("__interrupt__")
    assert not (await graph.aget_state(CONFIG)).values["plugin_data-analysis"]


async def test_quality_only_keep_large_orders(demo):
    build, context = demo
    graph = build([parallel_profiles(), AIMessage(content="质量检查完成")], only="data-analysis")
    result = await graph.ainvoke(
        {"messages": [("user", "检查线上和线下订单质量")]}, CONFIG, context=context
    )
    resume = answer(result, duplicates="保留全部版本", outliers="保留并标记大额订单")
    result = await graph.ainvoke(resume, CONFIG, context=context)
    assert "仍有 5 笔" in result["__interrupt__"][0].value["message"]
    result = await graph.ainvoke(
        answer(result, **{"missing-region": "排除这 5 笔"}), CONFIG, context=context
    )
    assert not result.get("__interrupt__")
    state = (await graph.aget_state(CONFIG)).values["plugin_data-analysis"]
    assert state["choices"] == {
        "online:duplicates": "keep",
        "offline:outliers": "flag",
        "offline:missing": "drop",
    }


@pytest.mark.parametrize(
    "first,second,allowed",
    [
        ("拒绝执行", None, False),
        ("改成只读", None, False),
        ("允许执行", "改用新文件名", False),
        ("允许执行", "允许覆盖", True),
    ],
)
async def test_shell_approval(demo, first, second, allowed):
    build, context = demo
    executed = []

    @tool
    def execute(command: str):
        """Record a command without running it."""
        executed.append(command)
        return "done"

    context.session.outputs.mkdir(parents=True, exist_ok=True)
    (context.session.outputs / "notes.txt").write_text("original")
    command = "printf hello > notes.txt"
    graph = build(
        [call("execute", {"command": command}), AIMessage(content="done")],
        tools=[execute],
        only="general-guard",
    )
    result = await graph.ainvoke({"messages": [("user", command)]}, CONFIG, context=context)
    result = await graph.ainvoke(
        answer(result, **{"execute-approval": first}), CONFIG, context=context
    )
    if second:
        assert not executed
        result = await graph.ainvoke(
            answer(result, **{"overwrite-approval": second}), CONFIG, context=context
        )
    assert not result.get("__interrupt__")
    assert executed == ([command] if allowed else [])


@pytest.mark.parametrize("approval", ["取消本轮分析", "先抽样查看"])
async def test_rejected_or_replanned_query_does_not_run(demo, approval):
    build, context = demo
    context.get_model().responses = []  # 辅助模型不可用，回退到数据事实和按钮。
    graph = build(
        [
            call(PROFILE, {"source": "online"}),
            call(QUERY, {"sql": "SELECT region, sum(paid) FROM orders GROUP BY region"}),
            AIMessage(content="准备重新规划。"),
        ]
    )
    result = await graph.ainvoke({"messages": [("user", "统计线上订单")]}, CONFIG, context=context)
    assert "你希望如何处理？" in result["__interrupt__"][0].value["message"]
    result = await graph.ainvoke(answer(result, duplicates="保留最早版本"), CONFIG, context=context)
    result = await graph.ainvoke(
        answer(result, **{"query-plan": approval}), CONFIG, context=context
    )
    state = (await graph.aget_state(CONFIG)).values["plugin_data-analysis"]
    assert "query" not in state
    assert (result["messages"][-1].text == "准备重新规划。") == (approval == "先抽样查看")


async def test_free_text_and_read_only_sql(demo):
    build, context = demo
    context.get_model().responses[1] = AIMessage(content="保留最早版本")
    graph = build(
        [
            call(PROFILE, {"source": "online"}),
            call(QUERY, {"sql": "DELETE FROM orders"}),
            AIMessage(content="未执行删除。"),
        ]
    )
    result = await graph.ainvoke({"messages": [("user", "检查线上订单")]}, CONFIG, context=context)
    result = await graph.ainvoke(
        answer(result, duplicates="每单只留第一版吧"), CONFIG, context=context
    )
    state = (await graph.aget_state(CONFIG)).values["plugin_data-analysis"]
    assert state["choices"]["online:duplicates"] == "earliest"
    assert not state["query"]
    assert "仅允许一条 SQLite SELECT" in result["messages"][-2].text


async def test_terminal_collects_answers_in_batches(demo, monkeypatch, capsys):
    import runpy

    from dataagent import create_agent

    # 用 SDK 的完整装配路径运行终端示例，模型和键盘输入均离线。
    model = ScriptedModel(
        responses=[
            parallel_profiles(),
            AIMessage(content="如何去重？"),
            AIMessage(content="如何处理大额订单？"),
            AIMessage(content="如何处理缺失？"),
            AIMessage(content="分析结束"),
        ]
    )
    monkeypatch.setattr(
        "dataagent.create_agent",
        lambda runtime, **kwargs: create_agent(runtime, model=model, **kwargs),
    )
    runner = runpy.run_path(str(EXAMPLE / "run.py"))
    replies = iter(["1", "1", "1"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(replies))
    await runner["main"](runner["DEFAULT_TASK"], None)
    output = capsys.readouterr().out
    assert "[1/2] after_tool" in output
    assert "[2/2] after_tool" in output
    assert "[1/1] after_tool" in output
    assert "分析结束" in output
