"""Trace record endpoints: per-run summary, detail steps, usage and ownership."""

import json
from uuid import uuid4

from conftest import ScriptedModel, call
from langchain_core.messages import AIMessage
from test_api import _entry_runtime, client_for, query, sse, terminal
from test_api_hitl import enable_hitl

from dataagent import find_run_record, list_run_records
from dataagent.bootstrap.startup import refresh_extensions

USAGE_ONE = {
    "input_tokens": 10,
    "output_tokens": 4,
    "total_tokens": 14,
    "input_token_details": {"cache_read": 3},
    "output_token_details": {"reasoning": 1},
}
USAGE_TWO = {
    "input_tokens": 20,
    "output_tokens": 6,
    "total_tokens": 26,
    "input_token_details": {"cache_read": 0},
    "output_token_details": {"reasoning": 2},
}


def usage_message(text, usage):
    return AIMessage(content=text, usage_metadata=usage)


SUBAGENT_SCRIPT = [
    call("task", {"subagent_type": "general-purpose", "description": "Compute statistics"}),
    call("common__summarize_numbers", {"numbers": [1, 2, 3]}),
    AIMessage(content="mean 2"),
    AIMessage(content="answer"),
]


async def test_trace_list_and_detail_for_subagent_run(runtime):
    async with client_for(runtime, ScriptedModel(responses=SUBAGENT_SCRIPT)) as (client, _):
        body = query("trace api scenario", thread="trace-api")
        events = sse(await client.post("/api/v1/runs", json=body))
        assert terminal(events) == ["RUN_FINISHED"]

        listing = await client.get("/api/v1/sessions/trace-api/traces")
        assert listing.status_code == 200
        data = listing.json()["data"]
        assert data["threadId"] == "trace-api"
        (run,) = data["runs"]
        assert run["runId"] == body["runId"]
        assert run["threadId"] == "trace-api"
        assert run["status"] == "completed"
        assert run["errorMessage"] is None
        assert run["startedAt"] and run["endedAt"]
        assert run["durationMs"] >= 0
        assert run["usage"] is None  # ScriptedModel carries no usage_metadata
        assert run["totals"] == {
            "modelCalls": 4,  # main 2 + subagent 2
            "modelRounds": 2,  # main loop only
            "toolCalls": 2,  # task (main) + summarize_numbers (subagent)
            "toolRounds": 1,  # main loop only: the task call
            "subagentRuns": 1,
        }
        assert "steps" not in run

        detail = await client.get(f"/api/v1/sessions/trace-api/traces/{body['runId']}")
        assert detail.status_code == 200
        record = detail.json()["data"]
        assert record["runId"] == body["runId"]
        kinds = [step["kind"] for step in record["steps"]]
        assert kinds == ["model", "tools", "model"]

        task_step = record["steps"][1]
        assert [entry["name"] for entry in task_step["calls"]] == ["task"]
        task_call = task_step["calls"][0]
        subagent = task_call["subagent"]
        assert subagent["name"] == "general-purpose"
        assert subagent["modelCalls"] == 2
        assert subagent["toolCalls"] == 1
        assert subagent["toolRounds"] == 1
        assert subagent["status"] == "ok"
        assert subagent["usage"] is None
        assert "input" not in task_call and "output" not in task_call

        model_steps = [record["steps"][0], record["steps"][2]]
        for step in model_steps:
            assert step["status"] == "ok"
            assert step["calls"]
            assert step["calls"][0]["usage"] is None
            assert step["calls"][0]["model"] is None  # ScriptedModel reports no model name


async def test_trace_detail_includes_tool_io_on_request(runtime):
    async with client_for(runtime, ScriptedModel(responses=SUBAGENT_SCRIPT)) as (client, _):
        body = query("trace io scenario", thread="trace-io")
        events = sse(await client.post("/api/v1/runs", json=body))
        assert terminal(events) == ["RUN_FINISHED"]

        detail = await client.get(
            f"/api/v1/sessions/trace-io/traces/{body['runId']}", params={"include": "io"}
        )
        assert detail.status_code == 200
        record = detail.json()["data"]
        task_call = record["steps"][1]["calls"][0]
        assert task_call["input"]["truncated"] is False
        assert task_call["output"]["truncated"] is False
        assert "description" in task_call["input"]["content"]
        # The subagent section stays free of raw tool IO.
        assert "input" not in task_call["subagent"]

        without_io = await client.get(f"/api/v1/sessions/trace-io/traces/{body['runId']}")
        assert without_io.status_code == 200
        plain_call = without_io.json()["data"]["steps"][1]["calls"][0]
        assert "input" not in plain_call and "output" not in plain_call


async def test_trace_usage_aggregation(runtime):
    responses = [
        AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "common__summarize_numbers",
                    "args": {"numbers": [1, 2, 3]},
                    "id": str(uuid4()),
                    "type": "tool_call",
                }
            ],
            usage_metadata=USAGE_ONE,
        ),
        usage_message("done", USAGE_TWO),
    ]
    async with client_for(runtime, ScriptedModel(responses=responses)) as (client, _):
        body = query("trace usage scenario", thread="trace-usage")
        events = sse(await client.post("/api/v1/runs", json=body))
        assert terminal(events) == ["RUN_FINISHED"]

        # Per-call usage reaches the stream as CUSTOM token_usage events, in
        # call order, for the client's live estimate before reconciliation.
        usage_events = [
            event["value"]
            for event in events
            if event["type"] == "CUSTOM" and event.get("name") == "token_usage"
        ]
        assert [item["input_tokens"] for item in usage_events] == [10, 20]
        assert [item["step_number"] for item in usage_events] == [1, 2]

        listing = await client.get("/api/v1/sessions/trace-usage/traces")
        (run,) = listing.json()["data"]["runs"]
        usage = run["usage"]
        assert usage["inputTokens"] == 30
        assert usage["outputTokens"] == 10
        assert usage["totalTokens"] == 40
        assert usage["reasoningTokens"] == 3
        assert usage["cacheReadTokens"] == 3
        assert usage["modelCalls"] == 2
        assert usage["modelCallsWithUsage"] == 2

        detail = await client.get(f"/api/v1/sessions/trace-usage/traces/{body['runId']}")
        record = detail.json()["data"]
        per_call = [
            call["usage"]
            for step in record["steps"]
            if step["kind"] == "model"
            for call in step["calls"]
        ]
        assert [item["totalTokens"] for item in per_call] == [14, 26]
        assert per_call[0]["reasoningTokens"] == 1


async def test_token_usage_step_numbers_are_per_event(monkeypatch):
    """One call returning several usage messages emits one event per message,
    each with a distinct step_number: the frontend dedup key
    (step_number|input|output) would otherwise drop same-valued messages."""
    from dataagent.extensions import usage_reporting

    emitted: list[dict] = []

    def capture_sync(name, payload):
        emitted.append({"name": name, "value": payload})

    async def capture_async(name, payload):
        capture_sync(name, payload)

    monkeypatch.setattr(usage_reporting, "dispatch_custom_event", capture_sync)
    monkeypatch.setattr(usage_reporting, "adispatch_custom_event", capture_async)

    middleware = usage_reporting.UsageReportingMiddleware()

    class Response:
        result = [
            usage_message("first", USAGE_ONE),
            AIMessage(content="no usage"),
            usage_message("second", USAGE_ONE),
        ]

    def handler(request):
        return Response()

    async def ahandler(request):
        return Response()

    middleware.wrap_model_call(None, handler)
    assert [event["name"] for event in emitted] == ["token_usage"] * 2
    assert [event["value"]["step_number"] for event in emitted] == [1, 2]
    assert [event["value"]["input_tokens"] for event in emitted] == [10, 10]

    # A later call continues the per-event sequence across calls.
    emitted.clear()
    await middleware.awrap_model_call(None, ahandler)
    assert [event["value"]["step_number"] for event in emitted] == [3, 4]


def _trace_json(span_id, *, start_ns, attributes=()):
    """Minimal OTLP trace: one root span with attributes in OTLP typed form."""
    return {
        "resourceSpans": [
            {
                "scopeSpans": [
                    {
                        "spans": [
                            {
                                "spanId": span_id,
                                "name": "root",
                                "startTimeUnixNano": start_ns,
                                "endTimeUnixNano": start_ns + 1_000_000_000,
                                "attributes": [
                                    {"key": key, "value": value} for key, value in attributes
                                ],
                            }
                        ]
                    }
                ]
            }
        ]
    }


def test_corrupt_trace_files_are_skipped(tmp_path):
    """A single bad trace file is skipped: the session's list and detail
    survive it.

    Both corruptions pass JSON parsing and fail at record assembly — a
    timestamp overflow (``_iso`` raises ValueError) and a string-shaped
    token count (``sum`` raises TypeError). The bad files sort before the
    good one so the lookup path also hits them first.
    """
    good = _trace_json("good-root", start_ns=1_700_000_000_000_000_000)
    (tmp_path / "good.json").write_text(json.dumps(good), encoding="utf-8")

    overflow = _trace_json("overflow-root", start_ns=10**25)
    (tmp_path / "bad-overflow.json").write_text(json.dumps(overflow), encoding="utf-8")

    bad_usage = {
        "resourceSpans": [
            {
                "scopeSpans": [
                    {
                        "spans": [
                            {
                                "spanId": "usage-root",
                                "name": "root",
                                "startTimeUnixNano": 1_700_000_000_000_000_000,
                                "endTimeUnixNano": 1_700_000_001_000_000_000,
                            },
                            {
                                "spanId": "usage-llm",
                                "parentSpanId": "usage-root",
                                "name": "chat",
                                "startTimeUnixNano": 1_700_000_000_100_000_000,
                                "endTimeUnixNano": 1_700_000_000_200_000_000,
                                "attributes": [
                                    {
                                        "key": "langsmith.span.kind",
                                        "value": {"stringValue": "llm"},
                                    },
                                    {
                                        "key": "gen_ai.usage.input_tokens",
                                        "value": {"stringValue": "10"},
                                    },
                                ],
                            },
                        ]
                    }
                ]
            }
        ]
    }
    (tmp_path / "bad-usage.json").write_text(json.dumps(bad_usage), encoding="utf-8")

    records = list_run_records(tmp_path, "thread-corrupt", limit=10)
    assert [record["nativeRunId"] for record in records] == ["good"]

    detail = find_run_record(tmp_path, "thread-corrupt", "good", include_io=True)
    assert detail is not None
    assert detail["nativeRunId"] == "good"
    assert detail["steps"] == []


async def test_compiled_entry_reports_live_usage_events(runtime, tmp_path):
    """Entry-mode root executions also emit token_usage events (regression:
    they used to be injected only in build_native_middleware(root=True),
    which the compiled entry never goes through)."""
    runtime = _entry_runtime(runtime, tmp_path)
    responses = [AIMessage(content="visible-reply", usage_metadata=USAGE_ONE)]
    async with client_for(runtime, ScriptedModel(responses=responses)) as (client, _):
        body = query("entry usage scenario", thread="entry-usage")
        events = sse(await client.post("/api/v1/runs", json=body))
        assert terminal(events) == ["RUN_FINISHED"]
        usage_events = [
            event["value"]
            for event in events
            if event["type"] == "CUSTOM" and event.get("name") == "token_usage"
        ]
        assert [item["input_tokens"] for item in usage_events] == [10]
        assert [item["step_number"] for item in usage_events] == [1]


async def test_manifest_entry_middleware_emits_usage_events(runtime, tmp_path):
    """The manifest entry also mounts UsageReportingMiddleware (regression:
    only the default root graph used to have it).

    Assertions run at the graph-level astream_events layer: reaching the SSE
    layer is currently blocked by a pre-existing defect — the ag_ui adapter
    mistakes the manifest root (outer wrapper graph + the deep agent's
    lc_agent_name metadata) for a subagent window, so events get stamped
    subagentRunId and are dropped by the server-side filter (the manifest's
    text deltas are swallowed the same way and replies arrive via the
    terminal snapshot; unrelated to this change). Fixing that defect needs
    no change here — the events then reach the client as-is.
    """
    from dataclasses import replace

    from dataagent.assembly.context import AgentContext
    from dataagent.assembly.graph import build_graph
    from dataagent.bootstrap import prepare_runtime
    from dataagent.bootstrap.runtime import PluginEntry
    from dataagent.cli import LaunchOptions
    from dataagent.extensions import select_plugins

    root = tmp_path / "home" / "plugins" / "role"
    root.mkdir(parents=True)
    (root / ".plugin.yaml").write_text("id: role\nsystem_prompt_file: role.md\n")
    (root / "role.md").write_text("You are the role agent.")
    (tmp_path / "home" / "config.yaml").write_text(
        json.dumps(
            {
                "models": {
                    "primary": {
                        "name": "test-model",
                        "base_url": "https://example.invalid/v1",
                        "api_key": "test-secret",
                    }
                },
                "plugins": {"enabled": ["role"]},
            }
        )
    )
    manifest_runtime = prepare_runtime(LaunchOptions(cwd=tmp_path))
    selected = select_plugins(
        manifest_runtime.settings.plugins, manifest_runtime.extensions.plugin_roots
    )
    manifest_runtime = replace(
        manifest_runtime, plugin_entry=PluginEntry(selected[0][0], selected[0][1], "manifest")
    )

    model = ScriptedModel(responses=[AIMessage(content="done", usage_metadata=USAGE_ONE)])
    context = AgentContext(manifest_runtime, model=model)
    graph = build_graph(manifest_runtime, context=context)

    usage_events = []
    async for event in graph.astream_events(
        {"messages": [("user", "hi")]},
        {"configurable": {"thread_id": "manifest-usage"}},
        context=context,
        version="v2",
    ):
        if event["event"] == "on_custom_event" and event["name"] == "token_usage":
            usage_events.append(event["data"])
    assert [item["input_tokens"] for item in usage_events] == [10]
    assert [item["step_number"] for item in usage_events] == [1]


def _manifest_tool_runtime(runtime, tmp_path):
    """A manifest entry with one namespaced tool, mounted as the whole graph."""
    from dataclasses import replace

    from dataagent.bootstrap import prepare_runtime
    from dataagent.bootstrap.runtime import PluginEntry
    from dataagent.cli import LaunchOptions
    from dataagent.extensions import select_plugins

    root = tmp_path / "home" / "plugins" / "role"
    root.mkdir(parents=True)
    (root / "tools").mkdir()
    (root / ".plugin.yaml").write_text(
        "id: role\n"
        "system_prompt_file: role.md\n"
        "tools:\n"
        "  mytool:\n"
        "    entrypoint: tools/tool.py:mytool\n"
    )
    (root / "role.md").write_text("You are the role agent.")
    (root / "tools" / "tool.py").write_text(
        "from langchain_core.tools import tool\n"
        "\n"
        "\n"
        "@tool\n"
        "def mytool(x: int) -> int:\n"
        '    """Add one."""\n'
        "    return x + 1\n"
    )
    (tmp_path / "home" / "config.yaml").write_text(
        json.dumps(
            {
                "models": {
                    "primary": {
                        "name": "test-model",
                        "base_url": "https://example.invalid/v1",
                        "api_key": "test-secret",
                    }
                },
                "plugins": {"enabled": ["role"]},
            }
        )
    )
    manifest_runtime = prepare_runtime(LaunchOptions(cwd=tmp_path))
    selected = select_plugins(
        manifest_runtime.settings.plugins, manifest_runtime.extensions.plugin_roots
    )
    return replace(
        manifest_runtime, plugin_entry=PluginEntry(selected[0][0], selected[0][1], "manifest")
    )


async def _run_graph_and_first_record(runtime, thread_id, responses):
    from dataagent.assembly.context import AgentContext
    from dataagent.assembly.graph import build_graph

    model = ScriptedModel(responses=responses)
    context = AgentContext(runtime, model=model)
    graph = build_graph(runtime, context=context)
    async for _ in graph.astream(
        {"messages": [("user", "hi")]},
        {"configurable": {"thread_id": thread_id}},
        context=context,
    ):
        pass
    records = list_run_records(context.session.traces, thread_id, limit=10)
    (record,) = records
    detail = find_run_record(context.session.traces, thread_id, record["runId"])
    assert detail is not None
    return record, detail


async def test_manifest_entry_trace_steps_and_rounds(runtime, tmp_path):
    """The manifest entry wraps the main loop below extra chain nodes; the
    timeline and round counts must still reflect the real loop (regression:
    they used to scan the root's direct children only, yielding empty steps
    and zero rounds while the call totals were correct)."""
    manifest_runtime = _manifest_tool_runtime(runtime, tmp_path)
    record, detail = await _run_graph_and_first_record(
        manifest_runtime,
        "manifest-steps",
        [call("role__mytool", {"x": 1}), AIMessage(content="done")],
    )
    assert record["totals"] == {
        "modelCalls": 2,
        "modelRounds": 2,
        "toolCalls": 1,
        "toolRounds": 1,
        "subagentRuns": 0,
    }
    assert [step["kind"] for step in detail["steps"]] == ["model", "tools", "model"]
    (tool_step,) = [step for step in detail["steps"] if step["kind"] == "tools"]
    assert [entry["name"] for entry in tool_step["calls"]] == ["role__mytool"]


async def test_task_delegated_compiled_subagent_is_reported(runtime, tmp_path):
    """A compiled subagent invoked through task inherits the parent's
    lc_agent_name; the subagent flag flip still marks the boundary so the
    section lands in the record (regression: the boundary required a name
    change, so these runs merged into the main agent)."""
    from dataagent.bootstrap import LaunchOptions, prepare_runtime

    runtime = _entry_runtime(runtime, tmp_path)
    (tmp_path / "home" / "config.yaml").write_text(
        json.dumps(
            {
                "models": {
                    "primary": {
                        "name": "test-model",
                        "base_url": "https://example.invalid/v1",
                        "api_key": "test-secret",
                    }
                },
                "plugins": {"enabled": ["direct"]},
            }
        )
    )
    runtime = prepare_runtime(LaunchOptions(cwd=tmp_path))
    record, detail = await _run_graph_and_first_record(
        runtime,
        "task-direct",
        [
            call("task", {"subagent_type": "direct", "description": "do work"}),
            AIMessage(content="subagent internal reply"),
            AIMessage(content="final answer"),
        ],
    )
    assert record["totals"]["subagentRuns"] == 1
    (tools_step,) = [step for step in detail["steps"] if step["kind"] == "tools"]
    (task_call,) = tools_step["calls"]
    subagent = task_call["subagent"]
    assert subagent["name"] == "direct"
    assert subagent["modelCalls"] == 1
    assert subagent["toolCalls"] == 0
    assert subagent["status"] == "ok"


async def test_trace_routes_reject_unknown_sessions_and_runs(runtime):
    responses = [AIMessage(content="ok")]
    async with client_for(runtime, ScriptedModel(responses=responses)) as (client, _):
        body = query("trace 404 scenario", thread="trace-404")
        events = sse(await client.post("/api/v1/runs", json=body))
        assert terminal(events) == ["RUN_FINISHED"]

        unknown_session = await client.get("/api/v1/sessions/never-seen/traces")
        assert unknown_session.status_code == 404
        unknown_run = await client.get("/api/v1/sessions/trace-404/traces/no-such-run")
        assert unknown_run.status_code == 404

        invalid = await client.get("/api/v1/sessions/bad%21id/traces")
        assert invalid.status_code == 400


async def test_hitl_trace_records_waiting_and_preserves_usage(runtime, common_plugin):
    enable_hitl(common_plugin)
    runtime = refresh_extensions(runtime)
    question = call("request_human_feedback", {"question": "Which ID?"}, "ask")
    question.usage_metadata = USAGE_ONE
    model = ScriptedModel(responses=[question])
    async with client_for(runtime, model) as (client, _):
        body = query()
        events = sse(await client.post("/api/v1/runs", json=body))
        assert events[-1]["metadata"]["status"] == "waiting_for_input"
        path = "/api/v1/sessions/thread-1/traces"
        listing = (await client.get(path)).json()["data"]
        (summary,) = listing["runs"]
        assert summary["status"] == "waiting_for_input"
        assert summary["errorMessage"] is None
        assert summary["usage"]["totalTokens"] == 14
        detail = (await client.get(f"{path}/{body['runId']}")).json()["data"]
        assert detail["status"] == "waiting_for_input"
        model_step, tool_step = detail["steps"]
        assert model_step["status"] == "ok"
        (tool,) = tool_step["calls"]
        assert tool["name"] == "request_human_feedback"
        for entry in [tool_step, tool]:
            assert entry["status"] == "waiting_for_input"
            assert entry["errorMessage"] is None
            assert entry["durationMs"] >= 0


async def test_failed_model_still_has_error_trace(runtime):
    async with client_for(runtime, ScriptedModel(responses=[])) as (client, _):
        body = query()
        events = sse(await client.post("/api/v1/runs", json=body))
        assert terminal(events) == ["RUN_ERROR"]
        path = f"/api/v1/sessions/thread-1/traces/{body['runId']}"
        detail = (await client.get(path)).json()["data"]
        assert detail["status"] == "error"
        assert "Scripted model ran out of responses" in detail["errorMessage"]
        (model_step,) = detail["steps"]
        assert model_step["status"] == "error"
        assert model_step["calls"][0]["status"] == "error"
